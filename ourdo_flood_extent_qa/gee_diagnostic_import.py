"""Read-only validation for the optional four-band Sentinel-1 diagnostic product.

This product is NOT a classified flood mask and must never be processed with
single-band flood evidence routines. Band data are centi-dB int16 (x100).
"""

from .gee_diagnostics import QA_BANDS, QA_NODATA
from .gee_drive_import import DriveImportError

QA_VALID_CODES = frozenset((0, 1, 2, 3, 4, 5, QA_NODATA))


def verify_diagnostic_geotiff(path, gdal_module=None, *, allow_all_nodata=False):
    if gdal_module is None:
        from osgeo import gdal as gdal_module
    ds = None
    bands = []
    try:
        ds = gdal_module.Open(str(path), gdal_module.GA_ReadOnly)
        if ds is None or ds.RasterCount != len(QA_BANDS) or ds.RasterXSize < 1 or ds.RasterYSize < 1:
            raise DriveImportError('SAR QA must be a four-band diagnostic GeoTIFF.')
        if not ds.GetProjection():
            raise DriveImportError('SAR QA GeoTIFF is missing CRS.')
        for i in range(1, 5):
            band = ds.GetRasterBand(i)
            if band is None or band.DataType != gdal_module.GDT_Int16 or band.GetNoDataValue() != QA_NODATA:
                raise DriveImportError('SAR QA band {} must be Int16 with NoData -32768.'.format(i))
            bands.append(band)
        import numpy as np
        counts = {0: 0, 1: 0, 2: 0, 3: 0, 4: 0, 5: 0, QA_NODATA: 0}
        for y in range(0, ds.RasterYSize, 256):
            rows = min(256, ds.RasterYSize-y)
            for x in range(0, ds.RasterXSize, 256):
                cols = min(256, ds.RasterXSize-x)
                blocks = [b.ReadAsArray(x, y, cols, rows) for b in bands]
                if any(block is None or block.shape != (rows, cols) for block in blocks):
                    raise DriveImportError('Cannot read one of the SAR diagnostic raster bands.')
                qa = blocks[3]
                unique, occurrences = np.unique(qa, return_counts=True)
                for value, amount in zip(unique.tolist(), occurrences.tolist()):
                    if value not in QA_VALID_CODES:
                        raise DriveImportError('Unexpected QA class code: {}'.format(value))
                    counts[value] += amount
                missing = qa == QA_NODATA
                for block in blocks[:3]:
                    if np.any((block == QA_NODATA) != missing):
                        raise DriveImportError('Radar bands and QA classes have inconsistent NoData coverage.')
                    if np.any((block != QA_NODATA) & ((block < -32000) | (block > 32000))):
                        raise DriveImportError('Radar dB values exceed the diagnostic Int16 range.')
        if not allow_all_nodata and sum(counts[k] for k in (0,1,2,3,4,5)) == 0:
            raise DriveImportError('SAR diagnostics have no observed pixels; do not publish.')
        return counts
    finally:
        bands.clear()
        if ds is not None:
            closer = getattr(ds,'Close',None)
            if callable(closer): closer()
        ds = None
