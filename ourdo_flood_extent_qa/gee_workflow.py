"""Generate a GEE Code Editor script based on a professional SAR analyst workflow.

No Earth Engine credentials, login or cloud calls are embedded in QGIS. The
analyst uses their registered Earth Engine Cloud project in the Code Editor.
"""
import json
import math
from datetime import date, timedelta
from pathlib import Path

_TEMPLATE = Path(__file__).with_name('gee_sentinel1.js.tpl')


def bbox_geometry(bbox):
    """Convert a WGS84 QGIS map rectangle to a GeoJSON geometry."""
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        raise ValueError('AOI must be [west, south, east, north] WGS84 coordinates')
    try:
        west, south, east, north = (float(x) for x in bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError('AOI has invalid coordinates') from exc
    if not all(math.isfinite(x) for x in (west, south, east, north)):
        raise ValueError('AOI coordinates must be finite')
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError('AOI coordinates are outside WGS84 or cross the dateline')
    if (east-west) * (north-south) > 4.0:
        raise ValueError('AOI is too large for the tester workflow. Zoom in (max 4 square degrees).')
    return {'type': 'Polygon', 'coordinates': [[[west, south], [east, south], [east, north], [west, north], [west, south]]]}


def validate_geometry(geometry):
    """Accept only an actual GeoJSON Polygon/MultiPolygon (not a private URL or asset ID)."""
    if not isinstance(geometry, dict) or geometry.get('type') not in ('Polygon', 'MultiPolygon'):
        raise ValueError('QGIS AOI must be a Polygon or MultiPolygon')
    coordinates = geometry.get('coordinates')
    if not isinstance(coordinates, list) or not coordinates:
        raise ValueError('AOI polygon is empty')
    encoded = json.dumps(geometry, allow_nan=False, separators=(',', ':'))
    if len(encoded) > 150000:
        raise ValueError('AOI geometry too detailed for a GEE script. Simplify geometry first.')
    # GeoJSON ring validation: reject malformed nesting and unclosed polygons.
    def validate_ring(ring):
        if not isinstance(ring, list) or len(ring) < 4:
            raise ValueError('An AOI ring needs at least 4 closed coordinates')
        for point in ring:
            if not isinstance(point, list) or len(point) != 2:
                raise ValueError('Invalid AOI coordinate nesting')
            x, y = point
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y)):
                raise ValueError('Invalid AOI coordinate value')
            if not (math.isfinite(x) and math.isfinite(y) and -180 <= x <= 180 and -90 <= y <= 90):
                raise ValueError('AOI coordinate outside WGS84')
        if ring[0] != ring[-1]:
            raise ValueError('AOI polygon ring is not closed')
        if len({(x,y) for x,y in ring}) < 3:
            raise ValueError('AOI polygon requires at least three different points')

    polygons = [coordinates] if geometry['type'] == 'Polygon' else coordinates
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise ValueError('AOI polygon needs at least one ring')
        for ring in polygon:
            validate_ring(ring)
    return geometry


def _date_range(start, end):
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError('Use YYYY-MM-DD for acquisition dates') from exc
    if a > b or (b - a).days > 90:
        raise ValueError('Each before/after range must be ordered and at most 91 days')
    if b > date.today():
        raise ValueError('GEE date range cannot end in the future')
    return a, b, (b + timedelta(days=1)).isoformat()  # GEE filterDate end is exclusive


def render_gee_script(*, geometry, before_start, before_end, after_start, after_end,
                      orbit='DESCENDING', flood_threshold=-3.0, slope_threshold=5,
                      connectivity_pixels=8, smoothing_radius_m=50, relative_orbit=0):
    """Return a fully runnable Earth Engine JavaScript script; no dependency on QGIS."""
    validate_geometry(geometry)
    before_a, before_b, before_exclusive = _date_range(before_start, before_end)
    after_a, after_b, after_exclusive = _date_range(after_start, after_end)
    if before_b >= after_a:
        raise ValueError('Before period must finish before the after period starts')
    if orbit not in ('ASCENDING', 'DESCENDING'):
        raise ValueError('Orbit pass must be ASCENDING or DESCENDING')
    for name, value, low, high in (
        ('flood threshold', flood_threshold, -30, 15),
        ('slope threshold', slope_threshold, 0, 90),
        ('speckle smoothing', smoothing_radius_m, 1, 1000)):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f'Invalid {name}')
    if not isinstance(connectivity_pixels, int) or isinstance(connectivity_pixels, bool) or not 1 <= connectivity_pixels <= 25:
        raise ValueError('Connectivity must be an integer from 1 to 25')
    if not isinstance(relative_orbit, int) or isinstance(relative_orbit, bool) or not 0 <= relative_orbit <= 175:
        raise ValueError('Relative orbit must be 0 (any) or 1 to 175')
    substitutions = {
        '__OURDO_AOI_GEOJSON__': json.dumps(geometry, separators=(',', ':')),
        '__OURDO_BEFORE_START__': json.dumps(before_a.isoformat()),
        '__OURDO_BEFORE_END_EXCLUSIVE__': json.dumps(before_exclusive),
        '__OURDO_AFTER_START__': json.dumps(after_a.isoformat()),
        '__OURDO_AFTER_END_EXCLUSIVE__': json.dumps(after_exclusive),
        '__OURDO_ORBIT_PASS__': json.dumps(orbit),
        '__OURDO_RELATIVE_ORBIT__': str(relative_orbit) if relative_orbit else 'null',
        '__OURDO_FLOOD_THRESHOLD__': str(float(flood_threshold)),
        '__OURDO_SLOPE_THRESHOLD__': str(float(slope_threshold)),
        '__OURDO_CONNECTIVITY_THRESHOLD__': str(connectivity_pixels),
        '__OURDO_SMOOTHING_RADIUS__': str(float(smoothing_radius_m)),
    }
    result = _TEMPLATE.read_text(encoding='utf-8')
    for token, value in substitutions.items():
        if result.count(token) != 1:
            raise ValueError(f'Missing or duplicate script template placeholder: {token}')
        result = result.replace(token, value)
    if '__OURDO_' in result:
        raise ValueError('Unresolved Earth Engine script template variable')
    return result
