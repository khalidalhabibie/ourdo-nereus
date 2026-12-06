"""Explicit, immutable AOI snapshots for Earth Engine flood analysis.

Pure Python validation: importing this module does not require QGIS or Earth
Engine. Geometry is kept in EPSG:4326, and the bbox is a conservative size
limit even for an irregular polygon.
"""
import json
from math import ceil, cos, isfinite, radians

AOI_SOURCES = frozenset(('map', 'manual', 'polygon'))
MAX_POLYGON_VERTICES = 10000
MAX_GEOJSON_BYTES = 512 * 1024
# UAT guardrails for county-scale processing. These are OURDO policy, not EE limits.
MAX_BATCH_BBOX_KM2 = 30_000
MAX_BATCH_PIXELS = 300_000_000
MAX_DIRECT_PIXELS = 25_000_000
MAX_DIRECT_SIDE = 9500
EXPORT_TILE_DIMENSIONS = 4096  # multiple of EE shardSize=256


def estimate_bbox_km2(bbox):
    west, south, east, north = validate_bbox(bbox)
    latitude = radians((south + north) / 2)
    return (east-west) * (north-south) * 111.32**2 * max(0, cos(latitude))


def estimate_pixel_grid(bbox, scale_m=10):
    if scale_m not in (10, 20, 30):
        raise ValueError('Output resolution must be 10, 20 or 30 metres.')
    west, south, east, north = validate_bbox(bbox)
    latitude = radians((south+north)/2)
    cols = ceil((east-west)*111_320*max(0,cos(latitude))/scale_m)
    rows = ceil((north-south)*111_320/scale_m)
    return cols, rows


def aoi_export_plan(bbox, scale_m=10):
    cols, rows = estimate_pixel_grid(bbox, scale_m)
    count = cols*rows
    km2 = estimate_bbox_km2(bbox)
    return dict(bbox_km2=round(km2,3), scale_m=scale_m, cols=cols,
                rows=rows, estimated_pixels=count,
                estimated_tiles=ceil(cols / EXPORT_TILE_DIMENSIONS) * ceil(rows / EXPORT_TILE_DIMENSIONS),
                direct_eligible=(count>0 and count<=MAX_DIRECT_PIXELS and
                                 max(cols,rows)<=MAX_DIRECT_SIDE),
                drive_eligible=(km2<=MAX_BATCH_BBOX_KM2 and
                                count<=MAX_BATCH_PIXELS))


def validate_bbox(bbox):
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError('AOI requires West, South, East, North coordinates.')
    try:
        values = [float(v) for v in bbox]
    except (ValueError, TypeError) as exc:
        raise ValueError('AOI coordinates must be numbers.') from exc
    if not all(isfinite(v) for v in values):
        raise ValueError('AOI coordinates must be finite.')
    w, s, e, n = values
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise ValueError('AOI coordinates are not a valid WGS84 bounding box.')
    return values


def validate_geometry(geometry, bbox):
    """Validate bounded Polygon/MultiPolygon coordinates; topology via QGIS."""
    if geometry is None:
        return None
    if not isinstance(geometry, dict) or geometry.get('type') not in ('Polygon', 'MultiPolygon'):
        raise ValueError('AOI must be Polygon or MultiPolygon geometry.')
    encoded = json.dumps(geometry, separators=(',', ':'), allow_nan=False)
    if len(encoded.encode('utf-8')) > MAX_GEOJSON_BYTES:
        raise ValueError('AOI polygon geometry is too large for a cloud request.')
    polygons = ([geometry.get('coordinates')]
                if geometry['type'] == 'Polygon'
                else geometry.get('coordinates'))
    if not isinstance(polygons, list) or not polygons:
        raise ValueError('AOI polygon coordinates are empty.')
    west, south, east, north = bbox
    vertex_count = 0
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise ValueError('AOI polygon has no rings.')
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4:
                raise ValueError('AOI polygon ring is invalid.')
            if ring[0] != ring[-1]:
                raise ValueError('AOI polygon ring must be closed.')
            for xy in ring:
                if not isinstance(xy, (list, tuple)) or len(xy) < 2:
                    raise ValueError('AOI polygon coordinate is invalid.')
                try:
                    x, y = float(xy[0]), float(xy[1])
                except (ValueError, TypeError) as exc:
                    raise ValueError('AOI polygon coordinates must be numeric.') from exc
                if (not isfinite(x) or not isfinite(y) or x < west - 1e-6 or
                        x > east + 1e-6 or y < south - 1e-6 or y > north + 1e-6):
                    raise ValueError('AOI polygon coordinates lie outside the bounding box.')
                vertex_count += 1
                if vertex_count > MAX_POLYGON_VERTICES:
                    raise ValueError('AOI polygon has too many vertices for UAT.')
    return geometry


def snapshot_aoi(*, source, bbox, geometry=None, label=None):
    """Construct the one AOI that will be reused through search/export."""
    if source not in AOI_SOURCES:
        raise ValueError('Choose QGIS map, manual coordinates, or polygon layer.')
    bbox = validate_bbox(bbox)
    if source != 'polygon' and geometry is not None:
        raise ValueError('Only polygon-layer AOI may contain polygon geometry.')
    if source == 'polygon' and geometry is None:
        raise ValueError('Polygon-layer AOI requires an actual polygon geometry.')
    geometry = validate_geometry(geometry, bbox)
    deg2 = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    if deg2 > 4.0:
        raise ValueError('AOI exceeds the 4 square-degree scene-search limit.')
    km2 = estimate_bbox_km2(bbox)
    # Return a deep data snapshot; changes to a QGIS layer/canvas cannot mutate it.
    return {'source': source, 'bbox': tuple(bbox),
            'geometry': json.loads(json.dumps(geometry)) if geometry else None,
            'label': str(label or source)[:120],
            'bbox_deg2': round(deg2, 8), 'bbox_km2_approx': round(km2, 3)}


def ee_region(ee, aoi):
    """Use the real polygon when present; never silently substitute its bbox."""
    bbox = validate_bbox(aoi['bbox'])
    if aoi.get('geometry') is not None:
        return ee.Geometry(validate_geometry(aoi['geometry'], bbox))
    return ee.Geometry.Rectangle(bbox)


def format_aoi(aoi):
    w, s, e, n = aoi['bbox']
    return ('{} · W {:.5f}, S {:.5f}, E {:.5f}, N {:.5f} · '
            '{:.5f} deg² (~{:.2f} km² bbox)'.format(
                aoi['label'], w, s, e, n, aoi['bbox_deg2'], aoi['bbox_km2_approx']))
