"""Ourdo Flood Extent QA QGIS plugin."""

def classFactory(iface):
    from .plugin import FloodExtentPlugin
    return FloodExtentPlugin(iface)
