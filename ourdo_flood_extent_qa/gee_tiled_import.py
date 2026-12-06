"""Optional, fail-closed GEE Drive multi-file GeoTIFF import and local mosaic.

For one COMPLETED Earth Engine export (not multiple independent EE tasks).
Downloads use the user's own Google Drive OAuth session. Files are kept in a
job-specific hidden staging directory for safe retry after network failures;
no partial mosaic is represented as a completed result.

Native GDAL is needed only at import time. Raster outputs remain UNVERIFIED.
"""
import hashlib
import json
import re
import shutil
from pathlib import Path
from uuid import uuid4

from .gee_connection import validate_project_id
from .gee_cloud_processing import EXPORT_FOLDER, refresh_flood_job
from .gee_diagnostics import QA_NODATA
from .gee_diagnostic_import import verify_diagnostic_geotiff
from .gee_drive_import import (
    DRIVE_API, MAX_BYTES, DriveImportError, _check_drive_response,
    _drive_session, _publish_windows_safe, verify_geotiff,
)

MAX_TILES = 128
MAX_TOTAL_BYTES = 4 * 1024**3
MAX_MOSAIC_PIXELS = 300_000_000
_ID = re.compile(r'^[A-Za-z0-9_-]{5,200}$')
_PREFIX = re.compile(r'^ourdo_s1_(?:flood|qa)_[A-Za-z0-9_]{1,150}$')


def list_export_tiles(session, prefix, folder=EXPORT_FOLDER):
    if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix):
        raise DriveImportError('Invalid export prefix.')
    query={'q':"name = '{}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false".format(folder),
           'fields':'nextPageToken,files(id,name,mimeType)', 'pageSize':100}
    response=session.get(DRIVE_API,params=query,timeout=30)
    _check_drive_response(response)
    payload=response.json()
    folders=payload.get('files', [])
    if payload.get('nextPageToken') or not isinstance(folders,list) or len(folders)!=1 or not _ID.fullmatch(str(folders[0].get('id',''))):
        raise DriveImportError('Expected exactly one OurdoFloodQA Drive folder.')
    parent=folders[0]['id']
    query={'q':"'{}' in parents and name contains '{}' and trashed = false".format(parent,prefix),
           'fields':'nextPageToken,files(id,name,mimeType,size,md5Checksum)', 'pageSize':1000}
    response=session.get(DRIVE_API,params=query,timeout=30)
    _check_drive_response(response)
    payload=response.json()
    files=payload.get('files', [])
    if payload.get('nextPageToken') or not isinstance(files,list) or not 1<=len(files)<=MAX_TILES:
        raise DriveImportError('Incomplete or excessive tiled export file listing.')
    pattern=re.compile(r'^'+re.escape(prefix)+r'(?:-\d{1,12}-\d{1,12})?\.tiff?$',re.IGNORECASE)
    names=set()
    bytes_total=0
    for file in files:
        name=file.get('name','')
        ident=file.get('id','')
        if not isinstance(name,str) or not pattern.fullmatch(name) or name in names:
            raise DriveImportError('Unexpected or duplicate GeoTIFF filename in this Drive export.')
        names.add(name)
        if not isinstance(ident,str) or not _ID.fullmatch(ident):
            raise DriveImportError('Invalid Google Drive export file identifier.')
        if file.get('mimeType') not in ('image/tiff','application/octet-stream','image/geotiff'):
            raise DriveImportError('Drive exported a file that is not a GeoTIFF.')
        try:
            size=int(file.get('size',0))
        except (TypeError,ValueError) as exc:
            raise DriveImportError('Invalid Drive GeoTIFF file size.') from exc
        if not 0<size<=MAX_BYTES:
            raise DriveImportError('One Drive tile is empty or exceeds 256 MiB.')
        digest=file.get('md5Checksum')
        if digest is not None and (not isinstance(digest,str) or not re.fullmatch('[0-9a-fA-F]{32}',digest)):
            raise DriveImportError('Invalid Drive file MD5 metadata.')
        bytes_total+=size
        if bytes_total>MAX_TOTAL_BYTES:
            raise DriveImportError('Tiled export exceeds 4 GiB safe beta download budget.')
    # A complete EE batch export contains either the exact single file OR a
    # series of named tiles, never both.
    if len(files)>1 and any(f['name'] in (prefix+'.tif',prefix+'.tiff') for f in files):
        raise DriveImportError('Drive contains mixed full-raster and tiled export names.')
    return sorted(files,key=lambda item:item['name'])


def _md5(path):
    # Google Drive exposes MD5 for transport checksum compatibility only;
    # this is NOT an authentication signature or security trust boundary.
    digest=hashlib.md5(usedforsecurity=False)
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            digest.update(chunk)
    return digest.hexdigest()


def _download_tile(session,file,folder,*,validator):
    result=folder/file['name']
    expected=int(file['size'])
    checksum=file.get('md5Checksum')
    if result.is_symlink():
        raise DriveImportError('Staged tile is a symlink; refusing unsafe reuse.')
    if result.is_file():
        if result.stat().st_size != expected or (checksum and _md5(result)!=checksum.lower()):
            raise DriveImportError('Existing staged tile does not match Google Drive. Resolve before resuming: '+file['name'])
        validator(result,allow_all_nodata=True)
        return result
    partial=folder/('.'+file['name']+'.'+uuid4().hex+'.part')
    response=session.get(DRIVE_API+'/'+file['id'],params={'alt':'media'},stream=True,timeout=90)
    try:
        _check_drive_response(response)
        count=0; digest=hashlib.md5(usedforsecurity=False)
        with partial.open('xb') as stream:
            for chunk in response.iter_content(chunk_size=512*1024):
                if not chunk:continue
                count+=len(chunk)
                if count>MAX_BYTES:
                    raise DriveImportError('GeoTIFF tile response exceeded 256 MiB; partial file discarded.')
                digest.update(chunk);stream.write(chunk)
        if count!=expected or (checksum and checksum.lower()!=digest.hexdigest()):
            raise DriveImportError('GeoTIFF tile size/checksum does not match Drive metadata.')
        validator(partial,allow_all_nodata=True)
        partial.replace(result)
        return result
    finally:
        response.close()
        partial.unlink(missing_ok=True)


def _verify_grid_alignment(gdal,files,*,diagnostics=False):
    """Reject mixed CRS, rotated/shifted grids, duplicates and uncovered gaps."""
    base=None; bounds=[]
    for file in files:
        ds=gdal.Open(str(file),gdal.GA_ReadOnly)
        try:
            if ds is None or ds.RasterCount != (4 if diagnostics else 1):
                raise DriveImportError('Invalid tile: unexpected raster band count for export type.')
            gt=ds.GetGeoTransform()
            projection=ds.GetProjection()
            if not gt or not projection or abs(gt[2])>1e-10 or abs(gt[4])>1e-10 or gt[1]<=0 or gt[5]>=0:
                raise DriveImportError('Mixed/rotated GeoTIFF grids cannot be mosaicked safely.')
            if base is None:
                base=(projection,gt[0],gt[3],gt[1],gt[5])
            else:
                proj,x0,y0,rx,ry=base
                if projection!=proj or abs(gt[1]-rx)>1e-8 or abs(gt[5]-ry)>1e-8:
                    raise DriveImportError('GeoTIFF tiles have incompatible CRS or resolution.')
                dx=(gt[0]-x0)/rx;dy=(gt[3]-y0)/ry
                if abs(dx-round(dx))>1e-5 or abs(dy-round(dy))>1e-5:
                    raise DriveImportError('GeoTIFF tiles are shifted off the common pixel grid.')
            _,x0,y0,rx,ry=base
            left=round((gt[0]-x0)/rx);top=round((gt[3]-y0)/ry)
            bounds.append((left,top,left+ds.RasterXSize,top+ds.RasterYSize))
        finally:
            if ds is not None:
                closer=getattr(ds,'Close',None)
                if callable(closer):closer()
            ds=None
    total=sum((right-left)*(bottom-top) for left,top,right,bottom in bounds)
    left=min(b[0] for b in bounds);top=min(b[1] for b in bounds)
    right=max(b[2] for b in bounds);bottom=max(b[3] for b in bounds)
    if (right-left)*(bottom-top)>MAX_MOSAIC_PIXELS:
        raise DriveImportError('Tiled raster exceeds 300M pixel mosaic beta limit.')
    for i,a in enumerate(bounds):
        for b in bounds[:i]:
            if max(a[0],b[0])<min(a[2],b[2]) and max(a[1],b[1])<min(a[3],b[3]):
                raise DriveImportError('Overlapping/duplicate raster tiles; cannot silently select a winner.')
    if total!=(right-left)*(bottom-top):
        raise DriveImportError('Export tiles contain gaps; confirm Drive batch completeness before mosaic.')
    return right-left,bottom-top


def import_tiled_export(project,task_id,prefix,output_dir,*,session=None,
                        status_checker=None,validator=None,gdal_module=None,
                        coverage_preflight=None, diagnostics=False, parent_task_id=None,
                        qa_method_version=None):
    validate_project_id(project)
    if qa_method_version is not None and (not diagnostics or qa_method_version != 'qa_mask_contract_v2'):
        raise DriveImportError('Unexpected SAR QA method version in export provenance.')
    if diagnostics and parent_task_id is not None and (
            not isinstance(parent_task_id, str) or not 1 <= len(parent_task_id) <= 128 or
            not all(c.isascii() and (c.isalnum() or c in '-_') for c in parent_task_id)):
        raise DriveImportError('Invalid parent flood task ID in SAR QA metadata.')
    if not isinstance(prefix,str) or not prefix.startswith('ourdo_s1_qa_' if diagnostics else 'ourdo_s1_flood_'):
        raise DriveImportError('Export type does not match the validated filename prefix.')
    status=(status_checker or refresh_flood_job)(project,task_id)
    if status.get('state')!='COMPLETED' or not status.get('complete'):
        raise DriveImportError('Earth Engine export has not been confirmed COMPLETED.')
    folder=Path(output_dir).expanduser().resolve()
    if not folder.is_dir():
        raise DriveImportError('Choose an existing local folder.')
    source=folder/('.ourdo-tiles-'+prefix)
    if source.is_symlink():
        raise DriveImportError('Temporary mosaic folder must not be a symlink.')
    target=folder/(prefix+'.tif')
    sidecar=folder/(prefix+'.ourdo-gee.json')
    if target.exists() or sidecar.exists():
        raise DriveImportError('Final output already exists. Choose a fresh folder.')
    own_session=session is None
    session=session or _drive_session()
    try:
        remote=list_export_tiles(session,prefix)
        staged_bytes=sum(int(item['size']) for item in remote)
        if shutil.disk_usage(folder).free < staged_bytes*2 + 256*1024*1024:
            raise DriveImportError('Insufficient free disk space for safe tiled download/mosaic.')
        source.mkdir(exist_ok=True)
        verify=validator or (verify_diagnostic_geotiff if diagnostics else verify_geotiff)
        paths=[_download_tile(session,item,source,validator=verify) for item in remote]
        if gdal_module is None:
            from osgeo import gdal as gdal_module
        cols,rows=_verify_grid_alignment(gdal_module,paths,diagnostics=diagnostics)
        vrt=source/'mosaic.vrt'
        tif=source/('.merged-'+uuid4().hex+'.tif')
        ds=None
        try:
            ds=gdal_module.BuildVRT(str(vrt),[str(p) for p in paths],
                options=gdal_module.BuildVRTOptions(srcNodata=QA_NODATA if diagnostics else 255,
                    VRTNodata=QA_NODATA if diagnostics else 255,resampleAlg='nearest'))
            if ds is None:raise DriveImportError('GDAL could not assemble the tile VRT.')
            closer=getattr(ds,'Close',None)
            if callable(closer):closer()
            ds=None
            ds=gdal_module.Translate(str(tif),str(vrt),
                options=gdal_module.TranslateOptions(format='GTiff',noData=QA_NODATA if diagnostics else 255,
                    creationOptions=['TILED=YES','COMPRESS=LZW','BIGTIFF=IF_SAFER']))
            if ds is None:raise DriveImportError('GDAL failed writing the local GeoTIFF mosaic.')
            closer=getattr(ds,'Close',None)
            if callable(closer):closer()
            ds=None
            counts=verify(tif,gdal_module=gdal_module) if validator is None else verify(tif)
            digest=hashlib.sha256()
            with tif.open('rb') as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''):
                    digest.update(chunk)
            record={'schema_version':1,'source':'Google Earth Engine / COPERNICUS/S1_GRD',
                    'task_id':task_id,'cloud_project':project,'filename':target.name,
                    'sha256':digest.hexdigest(),
                    'classes':counts if not diagnostics else None,
                    'qa_class_counts':counts if diagnostics else None,
                    'kind':'diagnostics' if diagnostics else 'flood',
                    'parent_task_id':parent_task_id if diagnostics else None,
                    'qa_method_version':qa_method_version if diagnostics else None,
                    'bands':['before_db_x100','after_db_x100','change_db_x100','qa_class'] if diagnostics else ['flooded'],
                    'band_scaling':0.01 if diagnostics else None,
                    'no_data':QA_NODATA if diagnostics else 255,
                    'validation':'UNVERIFIED',
                    'coverage_preflight':coverage_preflight,
                    'source_tile_count':len(paths),
                    'source_tile_names':[p.name for p in paths],
                    'mosaic_grid_pixels':[cols,rows],
                    'mosaic_qa':'Tiles aligned, no overlaps/gaps; flood science UNVERIFIED'}
            # Preserve downloaded tiles for retry until both final outputs exist.
            _publish_windows_safe(tif,target)
            try:sidecar.write_text(json.dumps(record,indent=2),encoding='utf-8')
            except OSError:
                target.unlink(missing_ok=True)
                raise
            # Remove only our own temporary work on successful publish.
            shutil.rmtree(source)
            return {'path':str(target),'metadata':str(sidecar),
                    'classes':counts if not diagnostics else None,
                    'qa_class_counts':counts if diagnostics else None,
                    'source_tiles':len(paths),
                    'mosaic_grid_pixels':[cols,rows]}
        finally:
            if ds is not None:
                closer=getattr(ds,'Close',None)
                if callable(closer):closer()
            tif.unlink(missing_ok=True)
    finally:
        if own_session and hasattr(session,'close'):
            session.close()
