"""Local Sentinel-1 backscatter change detection for prepared (RTC/terrain-corrected) GeoTIFF pairs.

ESA SNAP GRD preprocessing can feed this exact same algorithm. No cloud service
and no silent 'SAR raw' interpretation. Results are candidate floods, UNVERIFIED.
"""
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import uuid

import numpy as np

NO_DATA = 255
MAX_PIXELS = 25_000_000
MAX_AOI_DEGREES2 = 4


def validate_pair(before, after, *, polarization, pass_before, pass_after,
                  relative_before, relative_after, before_date, after_date, units, threshold_db):
    """Require analyst attestation of comparable acquisition geometry.

    An entered metadata value is NOT evidence of the satellite's real orbit.
    """
    if Path(before).resolve() == Path(after).resolve():
        raise ValueError('Before and after must be different acquisition files')
    if polarization not in ('VH', 'VV'):
        raise ValueError('Choose VH or VV polarization')
    if pass_before not in ('ASCENDING', 'DESCENDING') or pass_after != pass_before:
        raise ValueError('Before and after must have the same ascending/descending pass')
    if not (isinstance(relative_before, int) and not isinstance(relative_before, bool)
            and isinstance(relative_after, int) and not isinstance(relative_after, bool)
            and 1 <= relative_before <= 175 and relative_before == relative_after):
        raise ValueError('Enter the same verified relative orbit number (1–175) for both acquisitions')
    try:
        left, right = date.fromisoformat(before_date), date.fromisoformat(after_date)
    except (TypeError, ValueError) as exc:
        raise ValueError('Dates must be YYYY-MM-DD') from exc
    if left >= right or right > date.today():
        raise ValueError('Before acquisition date must precede after date and not be in the future')
    if units not in ('db', 'linear'):
        raise ValueError('Backscatter unit must be dB or calibrated linear sigma0')
    if not isinstance(threshold_db, (int, float)) or not np.isfinite(threshold_db) or not -30 <= threshold_db <= -0.1:
        raise ValueError('Flood threshold must be a negative dB change (-30 to -0.1 dB)')
    return {'polarization': polarization, 'pass': pass_before, 'relative_orbit': relative_before,
            'before_date': before_date, 'after_date': after_date, 'input_units': units,
            'threshold_db': float(threshold_db)}


def compute_change_mask(before, after, *, units, threshold_db=-3.0, before_nodata=None, after_nodata=None):
    """Return byte 0=observed non-candidate, 1=candidate flood, 255=NoData.

    Applies an amplitude-independent dB difference only to co-registered,
    calibrated sigma0 BACKSCATTER POWER (not raw amplitude).
    """
    a, b = np.asarray(before), np.asarray(after)
    if a.ndim != 2 or b.shape != a.shape or not np.issubdtype(a.dtype, np.number) or not np.issubdtype(b.dtype, np.number):
        raise ValueError('Before and after must be matching single-band numeric rasters')
    if np.iscomplexobj(a) or np.iscomplexobj(b):
        raise ValueError('Complex SAR measurements cannot be used as calibrated backscatter')
    if units not in ('db', 'linear') or not np.isfinite(threshold_db) or threshold_db >= 0:
        raise ValueError('Units and negative dB change threshold are required')
    valid = np.isfinite(a) & np.isfinite(b)
    if before_nodata is not None and np.isfinite(before_nodata):
        valid &= a != before_nodata
    if after_nodata is not None and np.isfinite(after_nodata):
        valid &= b != after_nodata
    if units == 'linear':
        valid &= (a > 0) & (b > 0)
    result = np.full(a.shape, NO_DATA, dtype=np.uint8)
    if not np.any(valid):
        raise ValueError('No pixels observed in both scenes within this AOI')
    before_vals = a[valid].astype(np.float64)
    after_vals = b[valid].astype(np.float64)
    if units == 'linear':
        change = 10.0 * np.log10(after_vals) - 10.0 * np.log10(before_vals)
    else:
        change = after_vals - before_vals
    result[valid] = (change < threshold_db).astype(np.uint8)
    return result


def validate_bbox(bbox):
    if bbox is None:
        return None
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        raise ValueError('AOI must be west,south,east,north in WGS84')
    a, b, c, d = (float(x) for x in bbox)
    if not all(np.isfinite(x) for x in (a, b, c, d)) or not (-180 <= a < c <= 180 and -90 <= b < d <= 90):
        raise ValueError('Invalid WGS84 AOI bounding box')
    if (c-a)*(d-b) > MAX_AOI_DEGREES2:
        raise ValueError('AOI too large for beta, zoom to 4 square degrees or smaller')
    return (a, b, c, d)


def _close(dataset):
    if dataset is not None:
        method = getattr(dataset, 'Close', None)
        if callable(method):
            method()


def _open_raster(filename, label):
    from osgeo import gdal
    path = Path(filename).expanduser().resolve()
    if path.suffix.lower() not in ('.tif', '.tiff') or not path.is_file():
        raise ValueError(f'{label} must be a local GeoTIFF, not raw GRD or a missing file')
    dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
    if not dataset or dataset.RasterCount != 1 or not dataset.GetProjection():
        raise ValueError(f'{label} must be one calibrated, georeferenced band (VH or VV)')
    return dataset


def _reference_subset(dataset, bbox):
    from osgeo import gdal
    if bbox is None:
        return dataset
    west, south, east, north = bbox
    cropped = gdal.Translate('', dataset, format='MEM', projWin=[west, north, east, south], projWinSRS='EPSG:4326')
    if not cropped or cropped.RasterXSize == 0 or cropped.RasterYSize == 0:
        raise ValueError('AOI does not intersect the before scene')
    return cropped


def _aligned_after(after, before):
    from osgeo import gdal
    transform = before.GetGeoTransform()
    if transform[2] != 0 or transform[4] != 0:
        raise ValueError('Rotated before raster unsupported: warp into a north-up projected grid')
    xmin = transform[0]
    xmax = xmin + before.RasterXSize * transform[1]
    ymax = transform[3]
    ymin = ymax + before.RasterYSize * transform[5]
    if xmin >= xmax or ymin >= ymax:
        raise ValueError('Reference raster must be north-up with positive x and negative y pixel size')
    options = {'format':'MEM', 'outputBounds':[xmin,ymin,xmax,ymax], 'width':before.RasterXSize,
               'height':before.RasterYSize, 'dstSRS':before.GetProjection(), 'resampleAlg':'bilinear',
               'dstNodata':-9999.0, 'outputType':gdal.GDT_Float32}
    nodata=after.GetRasterBand(1).GetNoDataValue()
    if nodata is not None:
        options['srcNodata']=nodata
    warped=gdal.Warp('',after,**options)
    if not warped:
        raise RuntimeError('Could not align after scene to before scene grid')
    return warped


def _sieve_small_flood_regions(mask, min_pixels):
    """GDAL sieve changes only tiny 1-valued groups; respects invalid pixels."""
    if min_pixels <= 1:
        return mask
    from osgeo import gdal
    rows,cols=mask.shape
    driver=gdal.GetDriverByName('MEM')
    source=driver.Create('',cols,rows,1,gdal.GDT_Byte)
    target=driver.Create('',cols,rows,1,gdal.GDT_Byte)
    validity=driver.Create('',cols,rows,1,gdal.GDT_Byte)
    source.GetRasterBand(1).WriteArray(np.where(mask==1,1,0).astype(np.uint8))
    validity.GetRasterBand(1).WriteArray((mask!=NO_DATA).astype(np.uint8))
    target.GetRasterBand(1).WriteArray(np.where(mask==1,1,0).astype(np.uint8))
    code=gdal.SieveFilter(source.GetRasterBand(1),validity.GetRasterBand(1),
                          target.GetRasterBand(1),int(min_pixels),8)
    if code!=gdal.CE_None:
        raise RuntimeError('GDAL connected-pixel sieve failed')
    cleaned=np.where(mask==NO_DATA,NO_DATA,target.GetRasterBand(1).ReadAsArray()).astype(np.uint8)
    source=target=validity=None
    return cleaned


def sar_provenance_path(mask_path):
    return Path(str(mask_path)+'.ourdo-local-sar.json')


def read_sar_provenance(mask_path):
    file=sar_provenance_path(mask_path)
    if not file.is_file():
        return None
    result=json.loads(file.read_text(encoding='utf-8'))
    if result.get('provider') != 'Ourdo local SAR detection' or result.get('qa_status') != 'UNVERIFIED':
        raise ValueError('Unrecognized local SAR provenance sidecar')
    return result


def sha256_file(path):
    hash=hashlib.sha256()
    with open(path,'rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):
            hash.update(block)
    return hash.hexdigest()


def process_local_pair(before_path, after_path, destination_dir, *, bbox, units, threshold_db,
                       min_connected_pixels, acquisition_metadata, output_prefix='ourdo_local_sar',
                       cancel_checker=None):
    """GDAL-backed local change detection; no Earth Engine or SNAP required for RTC inputs.

    Never overwrites prior evidence, and final TIFF is paired with SHA sidecar.
    """
    bbox=validate_bbox(bbox)
    if not 1 <= min_connected_pixels <= 25:
        raise ValueError('Minimum connected pixels must be 1–25')
    out=Path(destination_dir).expanduser().resolve()
    if cancel_checker is not None and cancel_checker():
        raise RuntimeError('Local SAR cancelled before GDAL processing.')
    from osgeo import gdal
    out.mkdir(parents=True,exist_ok=True)
    target=out/(output_prefix+'_flood_mask.tif')
    metadata_file=sar_provenance_path(target)
    if target.exists() or metadata_file.exists():
        raise FileExistsError('Output exists; choose a new empty folder to retain evidence')
    def checkpoint():
        if cancel_checker is not None and cancel_checker():
            raise RuntimeError('Local SAR cancellation requested; temporary output discarded.')

    checkpoint()
    before=after=reference=aligned=export=None
    stage=out/(output_prefix+'_'+uuid.uuid4().hex+'.part.tif')
    promoted=False
    try:
        before=_open_raster(before_path,'Before')
        after=_open_raster(after_path,'After')
        reference=_reference_subset(before,bbox)
        count=reference.RasterXSize*reference.RasterYSize
        if count<=0 or count>MAX_PIXELS:
            raise ValueError('Selected AOI exceeds 25 million pixels; zoom into a smaller area')
        aligned=_aligned_after(after,reference)
        checkpoint()
        before_array=reference.GetRasterBand(1).ReadAsArray()
        after_array=aligned.GetRasterBand(1).ReadAsArray()
        values=compute_change_mask(before_array,after_array,units=units,threshold_db=threshold_db,
                                   before_nodata=reference.GetRasterBand(1).GetNoDataValue(),
                                   after_nodata=aligned.GetRasterBand(1).GetNoDataValue())
        values=_sieve_small_flood_regions(values,min_connected_pixels)
        checkpoint()
        driver=gdal.GetDriverByName('GTiff')
        export=driver.Create(str(stage),reference.RasterXSize,reference.RasterYSize,1,gdal.GDT_Byte,
                             options=['COMPRESS=LZW','TILED=YES'])
        if export is None:
            raise OSError('Unable to create GeoTIFF')
        export.SetGeoTransform(reference.GetGeoTransform())
        export.SetProjection(reference.GetProjection())
        band=export.GetRasterBand(1)
        band.WriteArray(values)
        band.SetNoDataValue(NO_DATA)
        band.FlushCache()
        band=None
        export.FlushCache()
        _close(export)
        export=None
        if not stage.is_file() or stage.stat().st_size==0:
            raise OSError('GDAL did not save local flood GeoTIFF')
        digest=sha256_file(stage)
        checkpoint()
        info={'provider':'Ourdo local SAR detection','qa_status':'UNVERIFIED',
              'before_file':Path(before_path).name,'after_file':Path(after_path).name,
              'acquisition':acquisition_metadata,'units':units,'threshold_db':float(threshold_db),
              'min_connected_pixels':min_connected_pixels,'bbox_wgs84':list(bbox) if bbox else None,
              'observed_pixels':int(np.count_nonzero(values!=NO_DATA)),
              'flood_pixels':int(np.count_nonzero(values==1)),
              'nodata_pixels':int(np.count_nonzero(values==NO_DATA)),
              'class_legend':{'0':'flood not detected (observed)','1':'potential flood','255':'NoData'},
              'sha256':digest,'created_utc':datetime.now(timezone.utc).isoformat(),
              'warnings':['SAR intensity change is not field-verified inundation',
                          'Backscatter fall may also indicate wet soil or other surface changes',
                          'Acquisition/orbit metadata is analyst-confirmed, not independently verified',
                          'Requires compatible corrected sigma0 inputs; automatic alignment uses bilinear resampling',
                          'External JRC permanent water and terrain slope exclusion NOT applied']}
        side_stage=Path(str(stage)+'.json')
        side_stage.write_text(json.dumps(info,indent=2),encoding='utf-8')
        checkpoint()
        os.replace(stage,target)
        promoted=True
        checkpoint()
        os.replace(side_stage,metadata_file)
        checkpoint()
        return target,info
    except Exception:
        if promoted and target.exists():
            target.unlink()
        if promoted and metadata_file.exists():
            metadata_file.unlink()
        raise
    finally:
        for dataset in (export,aligned,reference if reference is not before else None,after,before):
            _close(dataset)
        for file in (stage,Path(str(stage)+'.json')):
            try:
                file.unlink(missing_ok=True)
            except OSError:
                pass
