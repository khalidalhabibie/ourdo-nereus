"""Present verified Ourdo/GFM categorical flood masks consistently.

Code 0 means NO CANDIDATE according to this algorithm; it does not certify
safe conditions. Code 255 is unobserved/NoData and must stay distinct.
"""


def result_status(counts):
    """Summary with no geographic/accuracy claims, from verified pixel counts."""
    if not isinstance(counts, dict):
        raise ValueError('Raster class counts are missing.')
    clean = {key: int(counts.get(key, counts.get(str(key), 0))) for key in (0, 1, 255)}
    if any(value < 0 for value in clean.values()):
        raise ValueError('Raster counts must be non-negative.')
    if clean[0] + clean[1] == 0:
        return 'INSUFFICIENT_EVIDENCE', 'No valid observed pixels. Do not interpret as no flooding.'
    if clean[1] == 0:
        return 'NO_CANDIDATES', 'No flood candidates detected by this method. This does NOT mean no flooding.'
    return 'CANDIDATES', 'Candidate flood pixels detected. Independent review recommended.'


def apply_flood_style(layer):
    """Style only confirmed categorical Ourdo/GFM 0/1/255 masks in QGIS.

    Prefer alpha per palette class so basemap is visible. Do not attempt this
    on raw continuous Sentinel-1 backscatter rasters.
    """
    from qgis.PyQt.QtGui import QColor
    from qgis.core import QgsPalettedRasterRenderer
    classes = [
        QgsPalettedRasterRenderer.Class(0, QColor(200, 200, 200, 0),
                                       'No candidate detected (not proof of safety)'),
        QgsPalettedRasterRenderer.Class(1, QColor(0, 174, 219, 210),
                                       'Candidate flood · review required'),
    ]
    layer.setRenderer(QgsPalettedRasterRenderer(layer.dataProvider(), 1, classes))
    layer.triggerRepaint()
    return layer
