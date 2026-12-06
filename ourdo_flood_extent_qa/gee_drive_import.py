"""Stage 3: authenticated, fail-closed import of a COMPLETED GEE Drive export.

No Ourdo server, no persisted Google tokens. Pure API helpers accept injected
sessions/GDAL for offline tests. This does not infer success from an export ID.
"""
import hashlib
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from .gee_connection import load_ee, validate_project_id
from .gee_cloud_processing import refresh_flood_job, EXPORT_FOLDER

MAX_BYTES = 256 * 1024 * 1024
DRIVE_API = 'https://www.googleapis.com/drive/v3/files'
DRIVE_READ_SCOPES = ('https://www.googleapis.com/auth/drive',
                     'https://www.googleapis.com/auth/drive.readonly')

class DriveImportError(ValueError):
    pass


def _drive_session(ee_module=None):
    ee = ee_module or load_ee()
    from google.auth.transport.requests import AuthorizedSession
    credentials = ee.data.get_persistent_credentials()
    if not credentials:
        raise DriveImportError('Google Drive credentials are unavailable. Sign in again in Mode C.')
    # A successful Earth Engine API probe does not prove that the same OAuth
    # credentials can read Google Drive. EE normally requests Drive scope, but
    # an existing restricted token or organizational policy can prevent it.
    granted = set(getattr(credentials, 'granted_scopes', None) or
                  getattr(credentials, 'scopes', None) or ())
    if granted and not granted.intersection(DRIVE_READ_SCOPES):
        raise DriveImportError(
            'Google credentials do not include Drive read permission. Reconnect '
            'your Google account with Drive access, or download the completed TIFF '
            'manually and use Analyze an existing flood mask.')
    return AuthorizedSession(credentials)


def _check_drive_response(response):
    # Never surface Google's complete response body/URL: they can contain
    # account identifiers and authorization details.
    status = getattr(response, 'status_code', None)
    if status in (401, 403):
        raise DriveImportError(
            'Google Drive denied access (HTTP {}). Verify the Earth Engine login '
            'Drive OAuth permission, Cloud project Drive API configuration and '
            'organization policies. Or download the completed TIFF manually and '
            'import it as an existing flood mask.'.format(status))
    if status == 404:
        raise DriveImportError('Google Drive export or API was not found (HTTP 404). '
                               'Confirm the file in your own Google Drive.')
    response.raise_for_status()


def read_gee_provenance(path):
    """Read trusted-format local Ourdo sidecar; never infer date from filename."""
    path = Path(path)
    sidecar = path.with_suffix('.ourdo-gee.json')
    if not sidecar.exists():
        return None
    if sidecar.stat().st_size > 64 * 1024:
        raise DriveImportError('Local GEE provenance metadata is too large.')
    try:
        record = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise DriveImportError('Local GEE provenance cannot be read.') from exc
    if not isinstance(record, dict) or record.get('schema_version') != 1 or \
       record.get('filename') != path.name or record.get('validation') != 'UNVERIFIED' or \
       not record.get('task_id') or not record.get('cloud_project'):
        raise DriveImportError('Local GEE provenance does not match the raster or schema.')
    return record


def find_export_file(session, prefix, folder=EXPORT_FOLDER):
    """Only accept one matching TIFF under a uniquely named Drive folder.

    Fails closed on duplicate named folders or split/tiled exports.
    """
    if not prefix or not prefix.startswith('ourdo_s1_flood_') or not all(
            c.isascii() and (c.isalnum() or c == '_') for c in prefix):
        raise DriveImportError('Invalid Ourdo export filename; no Drive search was made.')
    params = {
        'q': "name = '{}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false".format(folder),
        'fields': 'nextPageToken,files(id,name,mimeType)', 'pageSize': 100,
    }
    response = session.get(DRIVE_API, params=params, timeout=30)
    _check_drive_response(response)
    data = response.json()
    folders = data.get('files', [])
    if data.get('nextPageToken') or len(folders) != 1:
        raise DriveImportError('Expected exactly one Google Drive OurdoFloodQA folder; check duplicates or Drive permissions.')
    folder_id = folders[0].get('id', '')
    if not folder_id:
        raise DriveImportError('Drive folder has no identifier.')
    params = {
        'q': "'{}' in parents and name contains '{}' and trashed = false".format(folder_id, prefix),
        'fields': 'nextPageToken,files(id,name,mimeType,size)', 'pageSize': 100,
    }
    response = session.get(DRIVE_API, params=params, timeout=30)
    _check_drive_response(response)
    data = response.json()
    files = [f for f in data.get('files', []) if f.get('name', '') in (prefix + '.tif', prefix + '.tiff')]
    if data.get('nextPageToken') or len(files) != 1 or len(data.get('files', [])) != 1:
        raise DriveImportError('Expected one exact GeoTIFF export; absent, duplicated or split tiles require manual review.')
    file = files[0]
    if not file.get('id') or file.get('mimeType') not in ('image/tiff', 'application/octet-stream', 'image/geotiff'):
        raise DriveImportError('Unexpected Drive file type; only a GeoTIFF is supported.')
    size = int(file.get('size') or 0)
    if size <= 0 or size > MAX_BYTES:
        raise DriveImportError('Export is empty or exceeds 256 MB beta download limit.')
    return file


def verify_geotiff(path, gdal_module=None, *, allow_all_nodata=False):
    """Inspect a finished candidate mask, closing GDAL even after validation fails."""
    if gdal_module is None:
        from osgeo import gdal as gdal_module
    ds = None
    band = None
    try:
        ds = gdal_module.Open(str(path), gdal_module.GA_ReadOnly)
        if ds is None or ds.RasterCount != 1 or ds.RasterXSize < 1 or ds.RasterYSize < 1:
            raise DriveImportError('Downloaded output is not a valid single-band GeoTIFF.')
        band = ds.GetRasterBand(1)
        if band is None or band.GetNoDataValue() != 255:
            raise DriveImportError('Export NoData must equal 255, not flood class 0.')
        if not ds.GetProjection():
            raise DriveImportError('Export missing CRS.')
        counts = {0: 0, 1: 0, 255: 0}
        import numpy as np
        for y in range(0, ds.RasterYSize, 256):
            rows = min(256, ds.RasterYSize - y)
            for x in range(0, ds.RasterXSize, 256):
                cols = min(256, ds.RasterXSize - x)
                block = band.ReadAsArray(x, y, cols, rows)
                if block is None:
                    raise DriveImportError('Cannot read downloaded raster pixels.')
                unique, occurrences = np.unique(block, return_counts=True)
                for value, amount in zip(unique.tolist(), occurrences.tolist()):
                    if value not in counts:
                        raise DriveImportError('Unexpected continuous/raster class in export: {}'.format(value))
                    counts[value] += amount
        if not allow_all_nodata and counts[0] + counts[1] <= 0:
            raise DriveImportError('Export only contains NoData; do not publish as flood analysis.')
        return counts
    finally:
        # GeoTIFF files cannot be renamed/deleted on Windows while their GDAL
        # raster band/dataset handles are still open.
        band = None
        if ds is not None:
            closer = getattr(ds, 'Close', None)
            if callable(closer):
                closer()
        ds = None


def _publish_windows_safe(source, destination, *, attempts=6, pause=time.sleep):
    """Retry only Windows sharing violations; never overwrite existing output."""
    for i in range(attempts):
        if destination.exists():
            raise DriveImportError('Destination already exists; choose a fresh folder.')
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in (32, 33):
                raise
            if i == attempts - 1:
                raise DriveImportError('Windows still holds the temporary GeoTIFF '
                                       '(WinError 32/33). Close raster previews or '
                                       'restart QGIS and retry in a NEW output folder.') from exc
            pause(0.12 * (i + 1))


def _cleanup_stage(path):
    """A failed Windows cleanup must never hide a primary import error."""
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def import_completed_export(project, task_id, prefix, output_dir, *, session=None,
                            status_checker=None, validator=None, coverage_preflight=None):
    """Download, validate and atomically publish one exporter-produced TIFF."""
    validate_project_id(project)
    status = (status_checker or refresh_flood_job)(project, task_id)
    if status.get('state') != 'COMPLETED' or not status.get('complete'):
        raise DriveImportError('Earth Engine task is not COMPLETED. Refresh its status first.')
    folder = Path(output_dir).expanduser().resolve()
    if not folder.is_dir():
        raise DriveImportError('Choose an existing local output folder.')
    own_session = session is None
    session = session or _drive_session()
    part = None
    try:
        file = find_export_file(session, prefix)
        destination = folder / (prefix + '.tif')
        metadata = folder / (prefix + '.ourdo-gee.json')
        if destination.exists() or metadata.exists():
            raise DriveImportError('Output already exists. Choose a new folder; existing evidence will not be overwritten.')
        part = folder / ('.' + prefix + '-' + uuid4().hex + '.part.tif')
        response = session.get(DRIVE_API + '/' + file['id'], params={'alt': 'media'}, stream=True, timeout=60)
        try:
            _check_drive_response(response)
            digest = hashlib.sha256()
            count = 0
            with part.open('xb') as target:
                for chunk in response.iter_content(chunk_size=1024 * 512):
                    if not chunk:
                        continue
                    count += len(chunk)
                    if count > MAX_BYTES:
                        raise DriveImportError('Download exceeded 256 MB; discarded partial result.')
                    digest.update(chunk)
                    target.write(chunk)
        finally:
            response.close()
        if count != int(file['size']):
            raise DriveImportError('Downloaded file size differs from Drive metadata; partial result discarded.')
        classes = (validator or verify_geotiff)(part)
        record = {'schema_version': 1, 'source': 'Google Earth Engine / COPERNICUS/S1_GRD',
                  'task_id': task_id, 'cloud_project': project, 'drive_file_id': file['id'],
                  'filename': destination.name, 'sha256': digest.hexdigest(),
                  'classes': classes, 'validation': 'UNVERIFIED',
                  'coverage_preflight': coverage_preflight}
        # Write sidecar last and roll back output if it fails.
        _publish_windows_safe(part, destination)
        part = None
        try:
            metadata.write_text(json.dumps(record, indent=2), encoding='utf-8')
        except OSError:
            destination.unlink(missing_ok=True)
            raise
        return {'path': str(destination), 'metadata': str(metadata), 'classes': classes}
    finally:
        _cleanup_stage(part)
        if own_session and hasattr(session, 'close'):
            session.close()
