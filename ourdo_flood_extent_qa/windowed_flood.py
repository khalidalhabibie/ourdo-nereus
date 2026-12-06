"""Disk-backed, exact-grid flood evidence for large *categorical* raster masks.

GDAL/QGIS are loaded by the calling QGIS plugin, never needed at module import.
Unlike manually splitting polygons by tile, we polygonize ONE disk-backed mask:
connected flood regions spanning analysis windows therefore remain connected.
No algorithmic flood-confidence or accuracy claims are made here.
"""

from pathlib import Path
import math
import shutil

import numpy as np

from .mask_ops import extract_mask
from .input_workflows import inspect_classified_values

WINDOW_SIZE = 512
MAX_WINDOWED_PIXELS = 300_000_000  # beta guard: not a guarantee for fragmented scenes
# GDAL may use substantial memory with large numbers of complex polygons.
MAX_DISK_MULTIPLIER = 4


def iter_windows(width, height, size=WINDOW_SIZE):
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise ValueError('Raster dimensions must be positive integers.')
    if not isinstance(size, int) or size <= 0 or size > 2048:
        raise ValueError('Invalid bounded raster window size.')
    for row in range(0, height, size):
        for col in range(0, width, size):
            yield col, row, min(size, width - col), min(size, height - row)


def check_large_budget(dataset, folder, *, free_bytes=None):
    width, height = dataset.RasterXSize, dataset.RasterYSize
    pixels = int(width) * int(height)
    if pixels <= 0 or pixels > MAX_WINDOWED_PIXELS:
        raise ValueError(f'Windowed Evidence supports at most {MAX_WINDOWED_PIXELS:,} grid pixels in beta; clip or resample before polygonization.')
    needed = pixels * MAX_DISK_MULTIPLIER + 256 * 1024 * 1024
    available = free_bytes if free_bytes is not None else shutil.disk_usage(str(folder)).free
    if available < needed:
        raise ValueError(f'Not enough free disk for disk-backed Evidence: require at least {needed / (1024**3):.2f} GiB temporarily.')
    return {'pixels':pixels, 'minimum_free_bytes':needed}


def _numeric_nodata(arr, nodata):
    selected = np.isfinite(arr)
    if nodata is not None and np.isfinite(nodata):
        selected &= arr != nodata
    return selected


def classified_window(values, flood_value, nodata, water=None, aoi=None):
    """Use the exact same exclusions as the legacy small-mask path."""
    values = np.asarray(values)
    if values.ndim != 2:
        raise ValueError('Expected a single-band categorical flood raster.')
    selection = np.ones(values.shape, dtype=bool) if aoi is None else np.asarray(aoi) != 0
    if selection.shape != values.shape:
        raise ValueError('AOI selection window is not aligned with flood mask.')
    valid = _numeric_nodata(values, nodata)
    candidate = extract_mask(values, flood_value, nodata=nodata, permanent_water=water, aoi=selection)
    return candidate.astype(np.uint8), valid & selection, selection


def write_windowed_mask(dataset, flood_value, nodata, output_path, *, water_dataset=None,
                        aoi_dataset=None, gdal_module=None, block=WINDOW_SIZE, progress=None):
    """Scan and classify one window at a time. Output one on-disk 0/1 GeoTIFF.

    The full footprint is never read using ReadAsArray(). Source classes are
    checked *before* AOI filtering as in the legacy Evidence workflow.
    """
    if gdal_module is None:
        from osgeo import gdal as gdal_module
    width, height = dataset.RasterXSize, dataset.RasterYSize
    path = Path(output_path)
    driver = gdal_module.GetDriverByName('GTiff')
    out = driver.Create(str(path), width, height, 1, gdal_module.GDT_Byte,
                        options=['TILED=YES', 'BLOCKXSIZE=512', 'BLOCKYSIZE=512',
                                 'COMPRESS=LZW', 'BIGTIFF=IF_SAFER', 'SPARSE_OK=YES'])
    if out is None:
        raise RuntimeError('Cannot create disk-backed mask GeoTIFF; check disk and permissions.')
    out.SetGeoTransform(dataset.GetGeoTransform())
    out.SetProjection(dataset.GetProjection())
    target = out.GetRasterBand(1)
    target.SetNoDataValue(0)  # Only class 1 participates in GDAL polygonize.
    source = dataset.GetRasterBand(1)
    water_band = water_dataset.GetRasterBand(1) if water_dataset is not None else None
    aoi_band = aoi_dataset.GetRasterBand(1) if aoi_dataset is not None else None
    classes = set()
    # Only fully explicit NoData is a reviewable absence of observations.
    all_explicit_nodata = nodata is not None and np.isfinite(nodata)
    counts = dict(pixels_in_aoi=0, valid_pixels=0, nodata_pixels=0,
                  flood_pixels_after_masks=0)
    total_windows = math.ceil(width / block) * math.ceil(height / block)
    try:
        for index, (col, row, xlen, ylen) in enumerate(iter_windows(width, height, block), 1):
            values = source.ReadAsArray(col, row, xlen, ylen)
            if values is None or values.shape != (ylen, xlen):
                raise RuntimeError(f'Cannot read flood source window at ({col}, {row}).')
            if all_explicit_nodata:
                all_explicit_nodata = bool(np.all(values == nodata))
            unique = inspect_classified_values(values, nodata=nodata) if np.any(_numeric_nodata(values, nodata)) else ()
            classes.update(unique)
            if len(classes) > 64:
                raise ValueError('Flood mask contains too many categorical classes (max 64).')
            water = water_band.ReadAsArray(col, row, xlen, ylen) if water_band else None
            aoi = aoi_band.ReadAsArray(col, row, xlen, ylen) if aoi_band else None
            if water_band and (water is None or water.shape != values.shape):
                raise RuntimeError('Permanent-water window read failed.')
            if aoi_band and (aoi is None or aoi.shape != values.shape):
                raise RuntimeError('AOI window read failed.')
            mask, valid, selected = classified_window(values, flood_value, nodata, water, aoi)
            if target.WriteArray(mask, col, row) != gdal_module.CE_None:
                raise RuntimeError(f'Failed to write flood mask window at ({col}, {row}).')
            inside = int(np.count_nonzero(selected))
            seen = int(np.count_nonzero(valid))
            counts['pixels_in_aoi'] += inside
            counts['valid_pixels'] += seen
            counts['nodata_pixels'] += inside - seen
            counts['flood_pixels_after_masks'] += int(np.count_nonzero(mask))
            if progress is not None and progress(index / total_windows) is False:
                raise RuntimeError('Windowed Evidence cancelled; no partial evidence was published.')
        if not classes and not all_explicit_nodata:
            raise ValueError('No valid classified pixels found; check GeoTIFF NoData and AOI.')
        if counts['pixels_in_aoi'] == 0:
            raise ValueError('Insufficient Evidence: selected AOI contains no pixels.')
        if counts['valid_pixels'] == 0 and not all_explicit_nodata:
            raise ValueError('Insufficient Evidence: selected AOI has no valid classified observation.')
        counts['nodata_percent'] = round(100 * counts['nodata_pixels'] / counts['pixels_in_aoi'], 2)
        counts['observed_raster_classes'] = sorted(classes)
        target.FlushCache()
        out.FlushCache()
    finally:
        target = None
        out = None
    return counts


def bounded_preview(mask_path, dataset, nodata, *, aoi_dataset=None, gdal_module=None, maximum=480):
    """Bounded, georeferenced subsampling for a report THUMBNAIL, not an area statistic."""
    if gdal_module is None:
        from osgeo import gdal as gdal_module
    raster = gdal_module.Open(str(mask_path), gdal_module.GA_ReadOnly)
    if raster is None:
        raise RuntimeError('Cannot read disk-backed mask preview.')
    width, height = dataset.RasterXSize, dataset.RasterYSize
    scale = min(1.0, maximum / max(width, height))
    x = max(1, int(math.ceil(width * scale)))
    y = max(1, int(math.ceil(height * scale)))
    mask = raster.GetRasterBand(1).ReadAsArray(buf_xsize=x, buf_ysize=y)
    source = dataset.GetRasterBand(1).ReadAsArray(buf_xsize=x, buf_ysize=y)
    if mask is None or source is None or mask.shape != (y, x) or source.shape != (y, x):
        raise RuntimeError('Unable to create bounded preview.')
    valid = _numeric_nodata(source, nodata)
    if aoi_dataset is not None:
        aoi = aoi_dataset.GetRasterBand(1).ReadAsArray(buf_xsize=x, buf_ysize=y)
        if aoi is None or aoi.shape != mask.shape:
            raise RuntimeError('Unable to create AOI preview.')
        valid &= aoi != 0
    raster = None
    return mask == 1, valid


def polygonize_to_gpkg(mask_path, output_path, crs_wkt, *, gdal_module=None,
                       ogr_module=None, osr_module=None, progress=None):
    """Run 8-connected GDALPolygonize once over disk-backed mask, not per tile."""
    if gdal_module is None or ogr_module is None or osr_module is None:
        from osgeo import gdal, ogr, osr
        gdal_module = gdal_module or gdal
        ogr_module = ogr_module or ogr
        osr_module = osr_module or osr
    src = gdal_module.Open(str(mask_path), gdal_module.GA_ReadOnly)
    if src is None:
        raise RuntimeError('Mask GeoTIFF could not be reopened for polygonization.')
    dst = ogr_module.GetDriverByName('GPKG').CreateDataSource(str(output_path))
    if dst is None:
        raise RuntimeError('Cannot create GeoPackage for flood extent.')
    srs = osr_module.SpatialReference()
    if srs.ImportFromWkt(crs_wkt) != 0:
        raise ValueError('Output raster CRS cannot be written to GeoPackage.')
    layer = dst.CreateLayer('flood_extent', srs=srs, geom_type=ogr_module.wkbPolygon,
                            options=['SPATIAL_INDEX=YES'])
    if layer is None:
        raise RuntimeError('Cannot create flood_extent layer in GeoPackage.')
    for name, field_type in [('class', ogr_module.OFTInteger),
                             ('area_ha', ogr_module.OFTReal),
                             ('qa_status', ogr_module.OFTString)]:
        layer.CreateField(ogr_module.FieldDefn(name, field_type))
    source_band = src.GetRasterBand(1)
    # Mask band itself omits 0; class 1 is the sole valid polygonized category.
    def on_progress(fraction, message='', data=None):
        if progress is None:
            return 1
        return 1 if progress(fraction) is not False else 0
    result = gdal_module.Polygonize(source_band, source_band, layer, 0,
                                    ['8CONNECTED=YES'], callback=on_progress)
    if result != gdal_module.CE_None:
        if progress is not None and progress(0) is False:
            raise RuntimeError('GDAL polygonization cancelled; no output was published.')
        raise RuntimeError('GDAL disk-backed polygonization failed.')
    layer.SyncToDisk()
    count = layer.GetFeatureCount()
    layer = None
    dst = None
    src = None
    return count
