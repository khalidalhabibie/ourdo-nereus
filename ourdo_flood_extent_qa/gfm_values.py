"""Validate categorical GFM v4 observed-flood raster values without GDAL/QGIS."""
import numpy as np

EXPECTED_CODES = {0, 1, 255}


def inspect_classes(array):
    values = np.asarray(array)
    if values.ndim != 2:
        raise ValueError('GFM observed flood extent must have one raster band')
    if not np.issubdtype(values.dtype, np.integer):
        raise ValueError('GFM observed flood extent must use integer pixel codes')
    classes, counts = np.unique(values, return_counts=True)
    result = {int(code): int(count) for code, count in zip(classes, counts)}
    extras = set(result) - EXPECTED_CODES
    if extras:
        raise ValueError(f'Unexpected GFM flood extent codes {sorted(extras)}; do not guess flood class')
    if not result.get(0) and not result.get(1):
        raise ValueError('Selected scene is only NoData over this AOI; choose another tile or date')
    return result


def inspect_raster_blocks(band, width, height, *, rows_per_block=256,
                          checkpoint=None, on_progress=None):
    """Validate categorical raster in bounded windows, checking cancellation.

    Always read from the *local clipped raster band*, never the remote COG.
    Report only completed rows, not an invented total-import percentage.
    """
    if width <= 0 or height <= 0 or rows_per_block <= 0:
        raise ValueError('GFM raster has invalid dimensions or block size')
    counts = np.zeros(256, dtype=np.int64)
    for row in range(0, height, rows_per_block):
        if checkpoint is not None:
            checkpoint()
        rows = min(rows_per_block, height - row)
        values = band.ReadAsArray(0, row, width, rows)
        if values is None:
            raise RuntimeError('GDAL failed reading local GFM raster block')
        array = np.asarray(values)
        if array.shape != (rows, width) or not np.issubdtype(array.dtype, np.integer):
            raise ValueError('Unexpected GFM raster block shape or pixel data type')
        if array.size and (np.min(array) < 0 or np.max(array) > 255):
            raise ValueError('Unexpected GFM flood extent codes outside byte range')
        counts += np.bincount(array.ravel().astype(np.uint8, copy=False), minlength=256)
        if on_progress is not None:
            on_progress(100.0 * (row + rows) / height)
    if checkpoint is not None:
        checkpoint()
    unexpected = [int(i) for i in np.flatnonzero(counts) if i not in EXPECTED_CODES]
    if unexpected:
        raise ValueError(f'Unexpected GFM flood extent codes {unexpected}; do not guess flood class')
    if counts[0] == 0 and counts[1] == 0:
        raise ValueError('Selected scene is only NoData over this AOI; choose another tile or date')
    return {code: int(counts[code]) for code in (0, 1, 255) if counts[code] > 0}
