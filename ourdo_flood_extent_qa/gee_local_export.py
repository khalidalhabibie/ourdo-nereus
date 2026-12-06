"""Small AOI direct GEE download to local GeoTIFF, with fail-closed validation.

No Google Drive, no Ourdo backend, no saved OAuth token. This path invokes
Earth Engine's synchronous getDownloadURL and is bounded below API limits.
"""
import hashlib
import json
import math
import os
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from .gee_aoi import ee_region
from .gee_connection import load_ee
from .gee_cloud_processing import (
    _check_counts, build_candidate_mask, validate_flood_job,
)
from .gee_drive_import import DriveImportError, verify_geotiff
from .gee_aoi import estimate_pixel_grid, MAX_DIRECT_PIXELS, MAX_DIRECT_SIDE

MAX_LOCAL_BYTES = 29 * 1024 * 1024  # below EE getDownloadURL 32-MB request limit
MAX_LOCAL_PIXELS = MAX_DIRECT_PIXELS


def estimate_pixels(options):
    return estimate_pixel_grid(options['bbox'], options['scale_m'])


def safe_download_host(url):
    parsed = urlparse(url)
    hostname = (parsed.hostname or '').lower()
    # URLs are Google-signed URLs returned by getDownloadURL; don't follow
    # arbitrary redirects or HTTP to prevent leaking signed request tokens.
    return parsed.scheme == 'https' and hostname in (
        'earthengine.googleapis.com', 'storage.googleapis.com',
        'earthengine-highvolume.googleapis.com')



def normalize_local_nodata(path, *, gdal_module=None):
    """Retag known GEE byte-class metadata; never convert a pixel class.

    This is ONLY safe for our local download image, whose final Earth Engine
    operation fills all masked pixels with 255 before exporting a bbox grid.
    A 0 nodata *tag* from direct GEE is not evidence that 0 is missing: 0 is
    the legitimate nonflood class. Reject unrecognized values and explicit
    masks rather than silently fabricating nonflood observations.
    """
    if gdal_module is None:
        from osgeo import gdal as gdal_module
    ds = gdal_module.Open(str(path), gdal_module.GA_Update)
    if ds is None or ds.RasterCount != 1 or ds.RasterXSize < 1 or ds.RasterYSize < 1:
        raise DriveImportError('Earth Engine did not return a readable single-band GeoTIFF.')
    band = None
    try:
        band = ds.GetRasterBand(1)
        if band is None or band.DataType != gdal_module.GDT_Byte:
            raise DriveImportError('Earth Engine direct export must be one byte-class band.')
        previous = band.GetNoDataValue()
        if previous not in (None, 0, 255):
            raise DriveImportError('Earth Engine NoData metadata is {}, expected 0, 255 or unset; '
                                   'cannot safely normalize this raster.'.format(previous))
        import numpy as np
        mask_flags = band.GetMaskFlags()
        explicit_mask = mask_flags & (
            getattr(gdal_module, 'GMF_PER_DATASET', 2) |
            getattr(gdal_module, 'GMF_ALPHA', 4))
        mask_band = band.GetMaskBand() if explicit_mask else None
        for y in range(0, ds.RasterYSize, 256):
            height = min(256, ds.RasterYSize - y)
            values = band.ReadAsArray(0, y, ds.RasterXSize, height)
            if values is None or not np.isin(values, (0, 1, 255)).all():
                raise DriveImportError('Earth Engine returned pixels outside 0/1/255; '
                                       'the result was discarded.')
            if mask_band is not None:
                coverage = mask_band.ReadAsArray(0, y, ds.RasterXSize, height)
                if coverage is None or not np.all(coverage == 255):
                    raise DriveImportError('Earth Engine returned an explicit raster mask; '
                                           'cannot safely reinterpret missing pixels.')
        if previous != 255:
            status = band.SetNoDataValue(255)
            if status not in (None, 0) or band.GetNoDataValue() != 255:
                raise DriveImportError('Cannot write NoData 255 in the local GeoTIFF.')
        ds.FlushCache()
        return previous
    finally:
        mask_band = None if 'mask_band' in locals() else None
        band = None
        if callable(getattr(ds, 'Close', None)):
            ds.Close()
        ds = None

def download_local_export(options, output_dir, *, ee_module=None, session=None,
                           validator=None, coverage_preflight=None):
    valid = validate_flood_job(**options)
    cols, rows = estimate_pixels(valid)
    if not cols or not rows or cols > MAX_DIRECT_SIDE or rows > MAX_DIRECT_SIDE or cols * rows > MAX_LOCAL_PIXELS:
        raise DriveImportError('This AOI is too large for direct local download. '
                               'Choose a smaller AOI or use Google Drive batch export.')
    folder = Path(output_dir).expanduser().resolve()
    if not folder.is_dir():
        raise DriveImportError('Choose an existing local destination folder.')
    ee = ee_module or load_ee()
    ee.Initialize(project=valid['project'])
    region = ee_region(ee, valid)
    before, after, bc, ac = _check_counts(ee, valid, region)
    result = build_candidate_mask(ee, region, before, after, valid)
    # Explicitly use 0/1/255, single-band GeoTIFF; service limits are 32 MB
    # and 10,000 pixels per dimension. Our limits are intentionally lower.
    # Download a rectangular grid. The candidate image already clips the user AOI
    # and fills all outside/unobserved pixels with 255. Using a polygon here may
    # reintroduce a transport mask that wrongly maps to the valid class 0.
    download_region = ee.Geometry.Rectangle(valid['bbox'])
    link = result.getDownloadURL({
        'region': download_region, 'scale': valid['scale_m'],
        'format': 'GEO_TIFF', 'filePerBand': False,
    })
    if not isinstance(link, str) or not safe_download_host(link):
        raise DriveImportError('Earth Engine returned an unexpected download host; blocked.')
    name = 'ourdo_s1_flood_' + uuid4().hex[:12]
    out = folder / (name + '.tif')
    meta = folder / (name + '.ourdo-gee.json')
    part = folder / ('.' + name + '.part.tif')
    if out.exists() or meta.exists():
        raise DriveImportError('Local destination already exists; no overwrite was allowed.')
    own_session = session is None
    if session is None:
        import requests
        session = requests.Session()
    try:
        response = session.get(link, stream=True, timeout=(15, 90), allow_redirects=False)
        # Fail closed on redirects rather than forwarding signed URLs.
        if response.status_code in (301, 302, 303, 307, 308):
            raise DriveImportError('Earth Engine download redirected unexpectedly; blocked.')
        if response.status_code != 200:
            raise DriveImportError('Earth Engine local download failed (HTTP {}).'.format(response.status_code))
        digest = hashlib.sha256()
        size = 0
        try:
            with part.open('xb') as output:
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_LOCAL_BYTES:
                        raise DriveImportError('Direct download exceeded 29 MiB; reduce output resolution or use Google Drive batch export.')
                    digest.update(chunk)
                    output.write(chunk)
        finally:
            response.close()
        if size < 128:
            raise DriveImportError('Downloaded raster is unexpectedly small or empty.')
        # Normalize only the header tag, after verifying raw 0/1/255 values.
        # Never write zero for missing pixels or trust an unknown NoData tag.
        original_nodata = normalize_local_nodata(part) if validator is None else None
        classes = (validator or verify_geotiff)(part)
        os.replace(part, out)
        record = {
            'schema_version': 1, 'source': 'Google Earth Engine / COPERNICUS/S1_GRD',
            'cloud_project': valid['project'], 'task_id': name,
            'filename': out.name, 'sha256': hashlib.sha256(out.read_bytes()).hexdigest(),
            'classes': classes, 'parameters': valid, 'validation': 'UNVERIFIED',
            'source_before_count': bc, 'source_after_count': ac,
            'destination': 'local',
            'download_nodata_original': original_nodata,
            'coverage_preflight': coverage_preflight,
        }
        try:
            meta.write_text(json.dumps(record, indent=2), encoding='utf-8')
        except OSError:
            out.unlink(missing_ok=True)
            raise
        return {'path': str(out), 'metadata': str(meta), 'classes': classes,
                'task_id': name, 'before_count': bc, 'after_count': ac}
    finally:
        part.unlink(missing_ok=True)
        if own_session:
            session.close()
