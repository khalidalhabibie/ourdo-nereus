"""QGIS-only renderer for vetted 4-band SAR diagnostics, never for flood masks."""
from pathlib import Path

from .gee_diagnostic_import import verify_diagnostic_geotiff


def _zoom_to_diagnostic_extent(iface, project, layer):
    """Zoom using the QGIS canvas CRS, never raw raster-layer coordinates.

    Raster bounds are native to the source dataset. Giving geographic bounds
    directly to an EPSG:3857 canvas can collapse the map to a ~metre-wide view
    or take it to the wrong region. Called only by explicit Open in QGIS;
    automated downloads preserve the operator's current view.
    """
    canvas = iface.mapCanvas()
    source_crs = layer.crs()
    target_crs = canvas.mapSettings().destinationCrs()
    if not source_crs.isValid() or not target_crs.isValid():
        raise ValueError(
            'SAR QA zoom skipped: raster or map CRS is invalid. '
            'Check raster Properties > Information and project CRS.')
    from qgis.core import QgsCoordinateTransform
    try:
        view = QgsCoordinateTransform(
            source_crs, target_crs, project.transformContext()
        ).transformBoundingBox(layer.extent())
    except Exception as exc:
        raise ValueError(
            'SAR QA raster loaded, but its extent could not be transformed '
            'to the map CRS. Check raster and project CRS.'
        ) from exc
    if view.isEmpty() or view.width() <= 0 or view.height() <= 0:
        raise ValueError(
            'SAR QA raster loaded but has an empty transformed extent. '
            'Check the GeoTIFF georeferencing.')
    canvas.setExtent(view)
    canvas.refresh()



def _focus_diagnostic_extent(iface, project, layer):
    """Keep loading the raster successful even if map zoom cannot be completed."""
    from qgis.core import QgsMessageLog, Qgis
    try:
        _zoom_to_diagnostic_extent(iface, project, layer)
    except ValueError as exc:
        QgsMessageLog.logMessage(str(exc), 'Ourdo Nereus', Qgis.Warning)


def add_diagnostics_to_qgis(path, *, project=None, iface=None, zoom=False):
    """Four inspector layers sharing one verified source TIFF. Existing layers reused."""
    from qgis.PyQt.QtGui import QColor
    from qgis.core import (QgsProject, QgsRasterLayer, QgsPalettedRasterRenderer,
                           QgsSingleBandGrayRenderer, QgsContrastEnhancement,
                           QgsRasterBandStats)

    path = str(Path(path).resolve())
    counts = verify_diagnostic_geotiff(path)
    project = project if project is not None else QgsProject.instance()
    root = project.layerTreeRoot()
    previous = [layer for layer in project.mapLayers().values()
                if layer.customProperty('ourdo/sar_diagnostics_source', '') == path]
    if previous:
        # Never recenter on background download. Explicit Open in QGIS may
        # navigate to the result, always using the canvas CRS.
        if zoom and iface is not None:
            _focus_diagnostic_extent(iface, project, previous[0])
        return {'reused':True, 'layers':len(previous), 'qa_classes':counts}

    group = root.addGroup('Ourdo SAR Diagnostics · UNVERIFIED')
    definitions = [
        (4, 'QA: candidate / exclusion / unavailable', True),
        (3, 'Backscatter change · dB ×100', False),
        (2, 'After · dB ×100', False),
        (1, 'Before · dB ×100', False),
    ]
    created = []
    try:
        for band, title, visible in definitions:
            layer = QgsRasterLayer(path, title)
            if not layer.isValid() or layer.bandCount()!=4:
                raise ValueError('QGIS cannot open the full four-band SAR QA raster.')
            if band == 4:
                entries = [
                    QgsPalettedRasterRenderer.Class(0,QColor(0,0,0,0),'Observed: no candidate'),
                    QgsPalettedRasterRenderer.Class(1,QColor(0,174,219,210),'Candidate flood'),
                    QgsPalettedRasterRenderer.Class(2,QColor(33,76,154,170),'Historic reference water'),
                    QgsPalettedRasterRenderer.Class(3,QColor(245,154,35,190),'Slope exclusion'),
                    QgsPalettedRasterRenderer.Class(4,QColor(151,107,179,205),'DEM unavailable — not assessed'),
                    QgsPalettedRasterRenderer.Class(5,QColor(211,111,145,205),'Excluded / unresolved — not assessed'),
                ]
                layer.setRenderer(QgsPalettedRasterRenderer(layer.dataProvider(),band,entries))
            else:
                renderer = QgsSingleBandGrayRenderer(layer.dataProvider(),band)
                enhancement = QgsContrastEnhancement(layer.dataProvider().dataType(band))
                enhancement.setContrastEnhancementAlgorithm(QgsContrastEnhancement.StretchToMinimumMaximum)
                stats = layer.dataProvider().bandStatistics(
                    band,QgsRasterBandStats.Min|QgsRasterBandStats.Max,layer.extent(),10000)
                if stats.minimumValue < stats.maximumValue:
                    enhancement.setMinimumValue(stats.minimumValue)
                    enhancement.setMaximumValue(stats.maximumValue)
                    renderer.setContrastEnhancement(enhancement)
                layer.setRenderer(renderer)
            layer.setCustomProperty('ourdo/sar_diagnostics_source',path)
            project.addMapLayer(layer,False)
            node = group.addLayer(layer)
            node.setItemVisibilityChecked(visible)
            created.append(layer)
        if zoom and iface is not None:
            _focus_diagnostic_extent(iface, project, created[0])
        return {'reused':False,'layers':len(created),'qa_classes':counts}
    except Exception:
        for layer in created:
            project.removeMapLayer(layer.id())
        root.removeChildNode(group)
        raise
