"""Thread-safe, disk-backed preparation of large raster flood Evidence.

This module deliberately imports NO QGIS or Qt APIs. QGIS UI and layer objects
must only be accessed on the main thread, not in a QgsTask worker.
"""
from pathlib import Path
import hashlib
import os

from .windowed_flood import (
    MAX_WINDOWED_PIXELS, check_large_budget, polygonize_to_gpkg, write_windowed_mask,
)


class EvidenceCancelled(RuntimeError):
    """The user requested a safe stop; temporary files must not be published."""


def _active(cancelled):
    if cancelled is not None and cancelled():
        raise EvidenceCancelled('Large Evidence cancelled; no output was published.')


def rasterize_aoi_wkts(dataset, wkts, destination, *, gdal_module=None, ogr_module=None,
                        cancelled=None, progress=None):
    """Rasterize GUI-thread-captured WKT in the source raster CRS on disk."""
    if not wkts:
        return None
    if gdal_module is None or ogr_module is None:
        from osgeo import gdal, ogr
        gdal_module = gdal_module or gdal
        ogr_module = ogr_module or ogr
    _active(cancelled)
    out = gdal_module.GetDriverByName('GTiff').Create(
        str(destination), dataset.RasterXSize, dataset.RasterYSize, 1,
        gdal_module.GDT_Byte, options=['TILED=YES', 'COMPRESS=LZW',
                                     'SPARSE_OK=YES', 'BIGTIFF=IF_SAFER'])
    if out is None:
        raise RuntimeError('Could not create disk-backed AOI mask.')
    try:
        out.SetGeoTransform(dataset.GetGeoTransform())
        out.SetProjection(dataset.GetProjection())
        out.GetRasterBand(1).Fill(0)
        source = ogr_module.GetDriverByName('Memory').CreateDataSource('aoi')
        layer = source.CreateLayer('aoi', geom_type=ogr_module.wkbUnknown)
        if layer is None:
            raise RuntimeError('Could not stage AOI polygons.')
        added = 0
        for wkt in wkts:
            _active(cancelled)
            if not isinstance(wkt, str) or len(wkt) > 16_000_000:
                raise ValueError('Invalid or oversized AOI geometry snapshot.')
            geom = ogr_module.CreateGeometryFromWkt(wkt)
            if geom is None or geom.IsEmpty():
                raise ValueError('AOI geometry snapshot is not a valid polygon.')
            if ogr_module.GT_Flatten(geom.GetGeometryType()) not in (
                    ogr_module.wkbPolygon, ogr_module.wkbMultiPolygon):
                raise ValueError('AOI snapshot must contain polygon geometry.')
            feature = ogr_module.Feature(layer.GetLayerDefn())
            feature.SetGeometry(geom)
            if layer.CreateFeature(feature) != 0:
                raise RuntimeError('Cannot stage AOI feature.')
            added += 1
        if not added:
            raise ValueError('No valid AOI geometry was captured.')
        _active(cancelled)
        if progress:
            progress('Rasterizing AOI', 3)
        def cb(fraction, message='', data=None):
            return 0 if cancelled is not None and cancelled() else 1
        err = gdal_module.RasterizeLayer(out, [1], layer, burn_values=[1], callback=cb)
        if err != gdal_module.CE_None:
            _active(cancelled)
            raise RuntimeError('AOI rasterization failed.')
        _active(cancelled)
        out.FlushCache()
    finally:
        out = None
    return str(destination)


def prepare_large_evidence(*, flood_path, water_path, aoi_wkts, scratch,
                           flood_value, progress=None, cancelled=None,
                           gdal_module=None, ogr_module=None, osr_module=None):
    """Return plain metadata and temp file paths; never return a GDAL/QGIS object.

    This is the ONLY heavy task stage. Input layers/CRS/AOI are captured on
    GUI thread before calling it. Worker can be cancelled at mask windows,
    AOI rasterization, SHA hashing, and GDALPolygonize progress callbacks.
    """
    if gdal_module is None or ogr_module is None or osr_module is None:
        from osgeo import gdal, ogr, osr
        gdal_module = gdal_module or gdal
        ogr_module = ogr_module or ogr
        osr_module = osr_module or osr
    scratch = Path(scratch).resolve()
    if not scratch.is_dir():
        raise ValueError('Background scratch directory does not exist.')
    _active(cancelled)
    signatures = {}
    for path in (flood_path, water_path):
        if path is None:
            continue
        p = Path(path)
        if not p.is_file() or p.is_symlink():
            raise ValueError('Background Evidence needs a regular, local raster file.')
        st = p.stat()
        signatures[str(p)] = (st.st_size, st.st_mtime_ns)
    flood = gdal_module.Open(str(flood_path), gdal_module.GA_ReadOnly)
    if flood is None or flood.RasterCount != 1 or not flood.GetProjection():
        raise ValueError('Invalid one-band georeferenced flood raster.')
    pixels = int(flood.RasterXSize) * int(flood.RasterYSize)
    if not 25_000_000 < pixels <= MAX_WINDOWED_PIXELS:
        raise ValueError('Background large Evidence only supports 25M–300M grid pixels.')
    check_large_budget(flood, scratch)
    nodata = flood.GetRasterBand(1).GetNoDataValue()
    if nodata == flood_value:
        raise ValueError('Flood class equals raster NoData.')
    water = None
    if water_path:
        water = gdal_module.Open(str(water_path), gdal_module.GA_ReadOnly)
        if water is None or water.RasterCount != 1:
            raise ValueError('Invalid single-band permanent water raster.')
        ref_srs = flood.GetSpatialRef()
        water_srs = water.GetSpatialRef()
        if (water.RasterXSize != flood.RasterXSize or
            water.RasterYSize != flood.RasterYSize or
            not ref_srs or not water_srs or ref_srs.IsSame(water_srs) != 1 or
            any(abs(float(x)-float(y)) > 1e-8 for x,y in
                zip(water.GetGeoTransform(),flood.GetGeoTransform()))):
            raise ValueError('Permanent water raster must share the source CRS and grid.')
    if progress:
        progress('Preparing large Evidence', 1)
    _active(cancelled)
    aoi_path = rasterize_aoi_wkts(flood, aoi_wkts, scratch / 'aoi.tif',
                                  gdal_module=gdal_module, ogr_module=ogr_module,
                                  cancelled=cancelled, progress=progress)
    aoi_ds = gdal_module.Open(str(aoi_path), gdal_module.GA_ReadOnly) if aoi_path else None
    if progress:
        progress('Reading raster windows', 5)
    def scan_progress(fraction):
        if progress:
            progress('Reading raster windows', 5 + round(fraction * 45))
        return not (cancelled is not None and cancelled())
    stats = write_windowed_mask(
        flood, flood_value, nodata, scratch/'flood_mask.tif',
        water_dataset=water, aoi_dataset=aoi_ds,
        gdal_module=gdal_module, progress=scan_progress)
    _active(cancelled)
    def polygon_progress(fraction):
        if progress:
            progress('Polygonizing flood mask', 50 + round(fraction * 44))
        return not (cancelled is not None and cancelled())
    polygon_count = polygonize_to_gpkg(
        scratch/'flood_mask.tif', scratch/'raw.gpkg', flood.GetProjection(),
        gdal_module=gdal_module, ogr_module=ogr_module, osr_module=osr_module,
        progress=polygon_progress)
    _active(cancelled)
    if progress:
        progress('Verifying raster integrity', 95)
    sha = hashlib.sha256()
    with Path(flood_path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            _active(cancelled)
            sha.update(block)
    _active(cancelled)
    for path, original in signatures.items():
        latest = Path(path).stat()
        if (latest.st_size, latest.st_mtime_ns) != original:
            raise ValueError('Input raster changed during Evidence processing; report not published.')
    if progress:
        progress('Prepared for evidence report', 99)
    flood = water = aoi_ds = None
    return {
        'scratch': str(scratch), 'stats': stats, 'input_raster_sha256': sha.hexdigest(),
        'raw_polygon_count': polygon_count, 'grid_pixels': pixels,
        'aoi_raster_present': bool(aoi_path),
        'input_file_signatures': signatures,
    }
