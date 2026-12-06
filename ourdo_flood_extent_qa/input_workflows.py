"""Small, QGIS-independent contract for two different flood-mask sources."""
from pathlib import Path

import numpy as np

LOCAL_MASK = "analyst_classified_mask"
GFM = "copernicus_gfm"


def validate_local_mask_path(filename):
    """Only local single-band GeoTIFFs are selectable in analyst-import UI.

    Band count, raster metadata and categorical values are validated separately
    with QGIS/GDAL after the file is opened.
    """
    if not isinstance(filename, (str, Path)) or not str(filename).strip():
        raise ValueError("Choose a classified flood mask GeoTIFF")
    path = Path(filename).expanduser()
    if path.suffix.lower() not in (".tif", ".tiff"):
        raise ValueError("Expected a local classified GeoTIFF (.tif or .tiff), not raw Sentinel-1 SAFE")
    if not path.is_file():
        raise ValueError("Local flood-mask GeoTIFF file does not exist")
    return path.resolve()


def inspect_classified_values(values, *, nodata=None, max_classes=64, allow_all_nodata=False):
    """Reject obvious continuous SAR backscatter passed as a classified mask.

    Only verifies discrete coding, not scientific flood-class correctness.
    A source-specific legend is still mandatory for professional validation.
    """
    arr = np.asarray(values)
    if arr.ndim != 2 or not np.issubdtype(arr.dtype, np.number) or np.iscomplexobj(arr):
        raise ValueError("Flood mask must be one numeric, non-complex raster band")
    classes = set()
    flat = arr.ravel()
    for offset in range(0, flat.size, 1_000_000):
        chunk = flat[offset:offset + 1_000_000]
        valid = np.isfinite(chunk)
        if nodata is not None and np.isfinite(nodata):
            valid &= chunk != nodata
        if not np.any(valid):
            continue
        unique = np.unique(chunk[valid])
        if not np.all(unique == np.floor(unique)):
            raise ValueError("This raster contains continuous/fractional values (likely SAR intensity or backscatter); classify flood pixels into categorical integer codes first")
        classes.update(int(code) for code in unique)
        if len(classes) > max_classes:
            raise ValueError("This raster contains too many values for a flood classification mask; provide a categorical raster rather than raw SAR")
    if not classes:
        # Permit an evidence-only NO_OBSERVATIONS report only if explicitly
        # requested and every source pixel equals its declared NoData value.
        # Empty and NaN-only rasters still fail closed.
        if (allow_all_nodata and flat.size > 0 and
                nodata is not None and np.isfinite(nodata) and
                np.all(flat == nodata)):
            return ()
        raise ValueError("No valid classified pixels found; check GeoTIFF NoData and AOI")
    return tuple(sorted(classes))
