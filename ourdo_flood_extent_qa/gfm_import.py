"""Single-scene GFM COG import with explicit GDAL closure and Windows-safe staging."""
import gc
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import time
from datetime import datetime, timezone
from uuid import uuid4
from urllib.parse import urlsplit

import numpy as np
from osgeo import gdal

from .gfm_stac import valid_public_https, validate_bbox, public_gfm_asset_url
from .gfm_values import inspect_raster_blocks

MAX_PIXELS = 25_000_000
VALID_VALUES = {0, 1, 255}


class GfmImportCancelled(RuntimeError):
    """Cooperative user cancellation, without publishing a partial raster."""


def _check_cancel(cancel_checker):
    if cancel_checker is not None and cancel_checker():
        raise GfmImportCancelled("GFM import cancelled; no partial raster published")


@contextmanager
def _limited_gdal_http():
    """Bound individual network requests without changing global QGIS settings."""
    settings = {
        'GDAL_HTTP_CONNECTTIMEOUT': '10',
        'GDAL_HTTP_TIMEOUT': '45',
        'GDAL_HTTP_LOW_SPEED_LIMIT': '1024',
        'GDAL_HTTP_LOW_SPEED_TIME': '25',
        'GDAL_HTTP_MAX_RETRY': '1',
        'GDAL_HTTP_RETRY_DELAY': '2',
    }
    setter = getattr(gdal, 'SetThreadLocalConfigOption', None)
    getter = getattr(gdal, 'GetThreadLocalConfigOption', None)
    if not callable(setter) or not callable(getter):
        # Test stubs may not implement thread-local GDAL configuration.
        yield
        return
    previous = {key: getter(key) for key in settings}
    try:
        for key, value in settings.items():
            setter(key, value)
        yield
    finally:
        for key, value in previous.items():
            setter(key, value)


def sha256_file(filename):
    sha = hashlib.sha256()
    with open(filename, 'rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(part)
    return sha.hexdigest()


def provenance_sidecar(path):
    return Path(str(path) + '.ourdo-gfm.json')


def read_provenance(path):
    sidecar = provenance_sidecar(path)
    if not sidecar.is_file():
        return None
    info = json.loads(sidecar.read_text(encoding='utf-8'))
    if info.get('provider') != 'EODC Copernicus GFM' or info.get('asset_key') != 'ensemble_flood_extent':
        raise ValueError('Unexpected GFM provenance metadata; file may be tampered with')
    return info


def _windows_sharing_violation(exc):
    """Only retry actual Windows sharing/locking failures, not access denial."""
    return isinstance(exc, OSError) and getattr(exc, 'winerror', None) in (32, 33)


def _replace_with_windows_retry(source, destination, *, attempts=7, pause=time.sleep):
    """Close GDAL handles before calling this; handle transient external file locks."""
    for attempt in range(attempts):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if not _windows_sharing_violation(exc):
                raise
            if attempt + 1 == attempts:
                raise PermissionError(
                    'Windows still has the temporary GeoTIFF open (WinError 32/33). '
                    'Close any image preview, then restart QGIS and retry in a new empty cache folder. '
                    'The partial file was NOT published as a verified GFM result.'
                ) from exc
            pause(0.12 * (attempt + 1))


def _try_unlink(path):
    """Never replace a primary analysis error with a secondary cleanup failure."""
    try:
        if path.exists():
            path.unlink()
    except OSError:
        # Windows may keep a partial .tif locked briefly even after failure;
        # a new UUID stage on the next run avoids overwriting it.
        pass


def _close_gdal_dataset(dataset):
    """Explicit Close (GDAL >=3.8) or final dereference (older GDAL)."""
    closer = getattr(dataset, 'Close', None)
    if callable(closer):
        closer()
    # Caller MUST set its own dataset reference to None after this call.


def import_gfm_tile(item, bbox, destination_dir, *, translate=None,
                    stage_callback=None, progress_callback=None, cancel_checker=None,
                    validation_progress_callback=None):
    """Clip one EODC GFM scene to a local single-band GeoTIFF with provenance.

    Does not classify raw SAR. Uses a unique staging path on every attempt so an
    orphaned Windows-locked file from a failed import is never reused.
    """
    if not isinstance(item, dict) or item.get('collection') != 'GFM' or item.get('asset_key') != 'ensemble_flood_extent':
        raise ValueError('Selected item must be an official GFM observed flood extent asset')
    url = item.get('href')
    if not valid_public_https(url):
        raise ValueError('GFM asset must have a public HTTPS URL')
    public_asset = public_gfm_asset_url(url)
    west, south, east, north = validate_bbox(bbox)
    if any(not isinstance(item.get(field), str) or not item.get(field) for field in ('id', 'datetime')):
        raise ValueError('STAC item ID and datetime are required')

    _check_cancel(cancel_checker)
    if stage_callback:
        stage_callback('Step 1/4 — Validating GFM selection and output folder')
    out = Path(destination_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r'[^A-Za-z0-9_-]', '_', item['id'])[:48]
    name = f'gfm_{safe_label}_{hashlib.sha256((item["id"] + url).encode()).hexdigest()[:10]}.tif'
    target = out / name
    sidecar = provenance_sidecar(target)
    if target.exists() or sidecar.exists():
        raise FileExistsError('This GFM item is already imported. Choose a new folder or use the existing raster.')

    stage = out / (name + '.' + uuid4().hex + '.part.tif')
    side_stage = Path(str(stage) + '.json')
    gdalfn = translate or gdal.Translate
    promoted_raster = False
    promoted_sidecar = False
    try:
        _check_cancel(cancel_checker)
        source = '/vsicurl/' + url
        if stage_callback:
            stage_callback('Step 2/4 — Connecting to EODC and clipping raster; GDAL progress follows')

        def gdal_progress(fraction, _message, _data):
            if cancel_checker is not None and cancel_checker():
                return 0
            if progress_callback is not None:
                progress_callback(max(0.0, min(100.0, float(fraction) * 100.0)))
            return 1

        options = gdal.TranslateOptions(
            format='GTiff', projWin=[west, north, east, south],
            projWinSRS='EPSG:4326',
            creationOptions=['TILED=YES', 'COMPRESS=LZW'],
            outputType=gdal.GDT_Byte,
            callback=gdal_progress,
        )
        raster = None
        try:
            with _limited_gdal_http():
                raster = gdalfn(str(stage), source, options=options)
            _check_cancel(cancel_checker)
            if raster is None:
                raise RuntimeError('GDAL could not open/clip GFM COG (check HTTPS/Range and QGIS GDAL configuration)')
            if stage_callback:
                stage_callback('Step 3/4 — Checking raster classes, size and coordinate system')
            size = raster.RasterXSize * raster.RasterYSize
            if size == 0 or size > MAX_PIXELS or raster.RasterCount != 1:
                raise ValueError('Clip must contain one band and no more than 25 million pixels')
            band = raster.GetRasterBand(1)
            categories = inspect_raster_blocks(
                band, raster.RasterXSize, raster.RasterYSize,
                checkpoint=lambda: _check_cancel(cancel_checker),
                on_progress=validation_progress_callback)
            try:
                if band.GetNoDataValue() != 255:
                    band.SetNoDataValue(255)
            finally:
                band = None  # no surviving band reference when closing dataset
            if not raster.GetProjection():
                raise ValueError('GFM output raster does not have a CRS')
            raster.FlushCache()
        finally:
            if raster is not None:
                try:
                    _close_gdal_dataset(raster)
                finally:
                    raster = None
                    # GDAL 3.8- (no Dataset.Close) uses Python reference release.
                    # GC also frees temporary SWIG wrappers on Windows.
                    gc.collect()

        _check_cancel(cancel_checker)
        if stage_callback:
            stage_callback('Step 4/4 — Validating output and writing provenance')
        if not stage.is_file() or stage.stat().st_size < 128:
            raise RuntimeError('Downloaded GFM GeoTIFF is missing or truncated')
        digest = sha256_file(stage)
        info = {
            'provider': 'EODC Copernicus GFM', 'source_sensor': 'Sentinel-1 SAR',
            'product': 'Observed Flood Extent (GFM ensemble)',
            'collection': 'GFM', 'asset_key': 'ensemble_flood_extent',
            'item_id': item['id'], 'observation_utc': item['datetime'],
            'source_asset_href': public_asset, 'downloaded_utc': datetime.now(timezone.utc).isoformat(),
            'requested_bbox_wgs84': [west, south, east, north], 'single_tile_only': True,
            'pixels': size, 'pixel_classes': categories, 'flood_class': 1, 'nodata_value': 255,
            'sha256': digest, 'qa_status': 'UNVERIFIED',
            'method': 'GDAL COG bbox clip via HTTP range; not raw SAR classification',
            'warning': 'One tile and one satellite observation only; coverage of full AOI not guaranteed.',
        }
        side_stage.write_text(json.dumps(info, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')
        # Publish only after COG, class and hash validations, with no open GDAL handle.
        # A failure to write metadata must never leave a silently usable TIFF.
        _check_cancel(cancel_checker)
        _replace_with_windows_retry(stage, target)
        promoted_raster = True
        _check_cancel(cancel_checker)
        _replace_with_windows_retry(side_stage, sidecar)
        promoted_sidecar = True
        _check_cancel(cancel_checker)
        return target, info
    except Exception:
        if promoted_raster:
            _try_unlink(target)  # rollback data if metadata publication failed
        if promoted_sidecar:
            _try_unlink(sidecar)  # cancellation after final publication also rolls back
        raise
    finally:
        _try_unlink(stage)
        _try_unlink(side_stage)
