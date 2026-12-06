"""Raster classification logic: no dependency on QGIS for straightforward testing."""

import numpy as np


def _aoi_selection(values, aoi):
    if aoi is None:
        return np.ones(values.shape, dtype=bool)
    selected = np.asarray(aoi)
    if selected.shape != values.shape:
        raise ValueError("AOI mask is not aligned with flood raster")
    return selected.astype(bool)


def _valid_pixels(values, nodata):
    valid = np.isfinite(values)
    if nodata is not None and np.isfinite(nodata):
        valid &= values != nodata
    return valid


def extract_mask(values, flood_value=1, nodata=None, permanent_water=None, aoi=None):
    """Flood pixels after NoData, AOI and permanent-water exclusions.

    The input is a pre-classified categorical flood mask, NOT raw SAR imagery.
    """
    values = np.asarray(values)
    if values.ndim != 2:
        raise ValueError("Flood raster must be single-band (2D)")
    selection = _aoi_selection(values, aoi)
    mask = _valid_pixels(values, nodata) & selection & (values == flood_value)
    if permanent_water is not None:
        water = np.asarray(permanent_water)
        if water.shape != values.shape:
            raise ValueError("Permanent-water raster is not aligned with flood raster")
        mask &= ~(np.isfinite(water) & (water == 1))
    return mask


def raster_statistics(values, nodata=None, aoi=None):
    """Measure missing classified pixels inside the selected analysis footprint."""
    values = np.asarray(values)
    if values.ndim != 2:
        raise ValueError("Flood raster must be single-band (2D)")
    selected = _aoi_selection(values, aoi)
    valid = _valid_pixels(values, nodata)
    count = int(np.count_nonzero(selected))
    valid_count = int(np.count_nonzero(valid & selected))
    return {"pixels_in_aoi": count, "valid_pixels": valid_count,
            "nodata_pixels": count - valid_count,
            "nodata_percent": round((count - valid_count) * 100 / count, 2) if count else 0.0}
