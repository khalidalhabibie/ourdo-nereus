"""Read-only Sentinel-1 scene discovery for an immutable AOI snapshot.

The user selects exact source images, not four independently editable date
ranges. No exports, billing-sensitive batch jobs or Ourdo servers are used.
"""
from datetime import datetime, timezone
from .gee_aoi import ee_region, validate_bbox
from .gee_connection import load_ee, validate_project_id
from datetime import date, timedelta

MAX_SCENES = 150
MAX_SEARCH_DAYS = 90


def list_scenes(project, aoi, start, end, polarization='VH', *, ee_module=None):
    project = validate_project_id(project)
    validate_bbox(aoi['bbox'])
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except (ValueError, TypeError) as exc:
        raise ValueError('Choose valid scene-search dates.') from exc
    if a > b or (b - a).days >= MAX_SEARCH_DAYS or b > date.today():
        raise ValueError('Scene search must span at most 90 days and end no later than today.')
    if polarization not in ('VH', 'VV'):
        raise ValueError('Choose VH or VV polarization.')
    ee = ee_module or load_ee()
    ee.Initialize(project=project)
    images = (ee.ImageCollection('COPERNICUS/S1_GRD')
              .filterBounds(ee_region(ee, aoi))
              .filterDate(a.isoformat(), (b + timedelta(days=1)).isoformat())
              .filter(ee.Filter.eq('instrumentMode', 'IW'))
              .filter(ee.Filter.listContains('transmitterReceiverPolarisation', polarization))
              .sort('system:time_start'))
    count = images.size().getInfo()
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise RuntimeError('Unexpected Sentinel-1 scene count.')
    if count > MAX_SCENES:
        raise ValueError('More than 150 scenes found; narrow the search period or AOI.')
    fields = ('system:time_start', 'system:index', 'orbitProperties_pass',
              'relativeOrbitNumber_start')
    values = [images.aggregate_array(field).getInfo() for field in fields]
    if any(not isinstance(v, list) or len(v) != count for v in values):
        raise RuntimeError('Incomplete Sentinel-1 catalogue properties; no scenes were selected.')
    rows = []
    for ms, identifier, direction, relative in zip(*values):
        if not isinstance(ms, (int, float)) or not isinstance(identifier, str):
            continue
        if (not identifier or len(identifier) > 200 or
                not all(c.isalnum() or c == '_' for c in identifier)):
            continue
        if direction not in ('ASCENDING', 'DESCENDING'):
            continue
        try:
            orbit = int(relative)
        except (TypeError, ValueError):
            continue
        if relative != orbit or not 1 <= orbit <= 175:
            continue
        rows.append({
            'id': identifier,
            'date': datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat(),
            'orbit': direction, 'relative_orbit': orbit,
            'polarization': polarization,
        })
    return {'project': project, 'scenes': rows, 'count': count, 'aoi': aoi}


def scene_pair(before, after):
    """Validate exact comparable catalogue items before requesting cloud work."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise ValueError('Choose one Before and one After Sentinel-1 scene.')
    if before['id'] == after['id'] or before['date'] >= after['date']:
        raise ValueError('After scene must be a later acquisition than Before.')
    if (before['orbit'], before['relative_orbit'], before['polarization']) != (
            after['orbit'], after['relative_orbit'], after['polarization']):
        raise ValueError('Choose Before and After from the same orbit and polarization.')
    return {'before_scene_id': before['id'], 'after_scene_id': after['id'],
            'before_start': before['date'], 'before_end': before['date'],
            'after_start': after['date'], 'after_end': after['date'],
            'orbit': before['orbit'], 'relative_orbit': before['relative_orbit'],
            'polarization': before['polarization']}
