"""Windowed, auditable SAR QA class statistics for a verified diagnostic GeoTIFF.

Class proportions are over the raster *grid*, not the actual AOI polygon.
Pixels outside the AOI can be NoData; this is NOT an AOI-coverage percentage.
Areas use an ellipsoidal approximation for north-up geographic rasters or
planar pixel area for projected CRSs with known linear units. When unsupported,
area is unavailable rather than silently assuming 10 m by 10 m pixels.
"""
from math import cos, isfinite, pi, radians, sin, sqrt

from .gee_diagnostics import QA_NODATA
from .gee_diagnostic_import import verify_diagnostic_geotiff

CODES = (0, 1, 2, 3, 4, 5, QA_NODATA)
LABELS = {
    0: 'Observed, no candidate',
    1: 'Flood candidate (unverified)',
    2: 'Historical reference water excluded',
    3: 'Slope excluded',
    4: 'DEM unavailable — not assessed',
    5: 'Excluded / unresolved — not assessed',
    QA_NODATA: 'NoData / outside raster AOI',
}


def _area_profile(ds):
    """Return method and m² per pixel row, or an explicit unmeasured reason."""
    transform = ds.GetGeoTransform()
    if not transform or len(transform) != 6 or not all(isfinite(float(x)) for x in transform):
        return 'NOT_MEASURED', None
    spatial = getattr(ds, 'GetSpatialRef', lambda: None)()
    if spatial is None:
        return 'NOT_MEASURED', None
    if spatial.IsProjected():
        factor = spatial.GetLinearUnits()
        determinant = abs(transform[1] * transform[5] - transform[2] * transform[4])
        if not isfinite(factor) or factor <= 0 or determinant <= 0:
            return 'NOT_MEASURED', None
        area_m2 = determinant * factor * factor
        return 'PROJECTED_GRID_PLANAR_APPROX', lambda y: area_m2
    if spatial.IsGeographic():
        # Earth Engine exports generally use north-up geographic grids.
        # Rotation/shear requires geodesic pixel corners and is not approximated.
        if (abs(transform[2]) > 1e-12 or abs(transform[4]) > 1e-12 or
                transform[1] == 0 or transform[5] == 0):
            return 'NOT_MEASURED_GEOGRAPHIC_ROTATED', None
        a, inv_f, angular_unit = (spatial.GetSemiMajor(), spatial.GetInvFlattening(),
                                  spatial.GetAngularUnits())
        if not all(isfinite(v) for v in (a, inv_f, angular_unit)) or a <= 0 or inv_f <= 0 or angular_unit <= 0:
            return 'NOT_MEASURED_GEOGRAPHIC_CRS', None
        eccentricity2 = 2 / inv_f - 1 / (inv_f * inv_f)
        dlon = abs(transform[1] * angular_unit)
        dlat = abs(transform[5] * angular_unit)
        if dlon > 2*pi:
            return 'NOT_MEASURED_GEOGRAPHIC_GRID', None

        def row_area(y):
            center = (transform[3] + (y + 0.5)*transform[5]) * angular_unit
            if abs(center) > pi/2 + 1e-8:
                raise ValueError('SAR QA raster latitudes are outside geographic bounds.')
            center = min(max(center, -pi/2), pi/2)
            sine = sin(center)
            denom = 1 - eccentricity2 * sine*sine
            # WGS84 latitude-dependent meridional and prime-vertical radii.
            n = a / sqrt(denom)
            m = a*(1-eccentricity2) / (denom**1.5)
            return m*n*cos(center)*dlat*dlon
        return 'GEOGRAPHIC_ELLIPSOID_ROW_APPROX', row_area
    return 'NOT_MEASURED_UNSUPPORTED_CRS', None


def compute_sar_qa_statistics(path, *, gdal_module=None, block_size=256):
    """Validate all four bands, then scan QA band in bounded blocks.

    No full-array reads, a bounded 256x256 window is the default. The export
    contract is class 0/1/2/3/4/5/-32768; this function never estimates accuracy.
    """
    if not 1 <= block_size <= 1024:
        raise ValueError('QA statistics block size must be 1..1024.')
    if gdal_module is None:
        from osgeo import gdal as gdal_module
    validated = verify_diagnostic_geotiff(path, gdal_module=gdal_module)
    ds = None
    try:
        ds = gdal_module.Open(str(path), gdal_module.GA_ReadOnly)
        if ds is None:
            raise ValueError('Cannot reopen verified SAR QA GeoTIFF.')
        width, height = ds.RasterXSize, ds.RasterYSize
        area_method, area_per_pixel = _area_profile(ds)
        counts = {code: 0 for code in CODES}
        areas = {code: 0.0 for code in CODES} if area_per_pixel else None
        band = ds.GetRasterBand(4)
        import numpy as np
        for y in range(0, height, block_size):
            rows = min(block_size, height-y)
            for x in range(0, width, block_size):
                cols = min(block_size, width-x)
                qa = band.ReadAsArray(x, y, cols, rows)
                if qa is None or qa.shape != (rows, cols):
                    raise ValueError('Cannot read diagnostic QA class pixels.')
                for offset in range(rows):
                    unique, amounts = np.unique(qa[offset], return_counts=True)
                    m2 = area_per_pixel(y+offset) if area_per_pixel else None
                    for code, amount in zip(unique.tolist(), amounts.tolist()):
                        if code not in counts:
                            raise ValueError('Unexpected QA code during area scan.')
                        count = int(amount)
                        counts[code] += count
                        if areas is not None:
                            areas[code] += m2 * count
        if counts != {code: int(validated.get(code, 0)) for code in CODES}:
            raise ValueError('SAR QA validation and area scan disagree; file may have changed.')
        total = sum(counts.values())
        observed = total - counts[QA_NODATA]
        assessable = counts[0] + counts[1]
        return {
            'grid_width_pixels': width, 'grid_height_pixels': height,
            'grid_pixels': total, 'observed_grid_pixels': observed,
            'assessable_candidate_pixels': assessable,
            'assessable_candidate_percent_of_grid': round(100 * assessable / total, 4),
            'observed_grid_percent': round(100 * observed / total, 4),
            'nodata_grid_percent': round(100 * counts[QA_NODATA] / total, 4),
            'area_method': area_method,
            'area_is_estimate': True,
            'area_denominator': 'Raster grid footprint (NOT AOI polygon)',
            'scientific_validation': 'UNVERIFIED',
            'rows': [
                {'code': code, 'label': LABELS[code], 'pixels': counts[code],
                 'percent_of_observed': round(100*counts[code]/observed, 4)
                   if code != QA_NODATA and observed else None,
                 'percent_of_grid': round(100*counts[code]/total, 4),
                 'percent_of_assessable': round(100*counts[code]/assessable, 4)
                   if code in (0, 1) and assessable else None,
                 'area_ha_approx': round(areas[code]/10000, 6) if areas is not None else None}
                for code in CODES
            ]
        }
    finally:
        if ds is not None:
            closer = getattr(ds, 'Close', None)
            if callable(closer): closer()
        ds = None
