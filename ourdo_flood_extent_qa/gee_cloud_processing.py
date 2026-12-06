"""Stage 2: analyst-controlled Sentinel-1 cloud processing from QGIS.

The Earth Engine Python SDK must be connected to a user-owned, registered
Cloud project before invoking any of these methods. No Ourdo backend exists.
The exported mask is a *candidate* flood extent, not a verified hazard map.

Stage 2 exports GeoTIFF to the user's own Google Drive. Stage 3 will add
optional automatic download and QGIS layer ingestion.
"""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from .gee_connection import load_ee, validate_project_id, validate_query
from .gee_aoi import (validate_geometry, ee_region, aoi_export_plan,
                      MAX_BATCH_BBOX_KM2, MAX_BATCH_PIXELS, EXPORT_TILE_DIMENSIONS)

# Drive batch UAT permits county-scale AOIs, bounded by bbox km² AND pixel estimate.
# Direct local GeoTIFF has a separate 6-million-pixel guard.
MAX_WINDOW_DAYS = 32
EXPORT_FOLDER = 'OurdoFloodQA'
TASK_STATES = frozenset({
    'UNSUBMITTED', 'READY', 'RUNNING', 'COMPLETED', 'FAILED',
    'CANCEL_REQUESTED', 'CANCELLED', 'UNKNOWN'
})


def _iso_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Use a valid YYYY-MM-DD acquisition date.') from exc


def validate_flood_job(*, project, bbox, before_start, before_end, after_start,
                       after_end, orbit='DESCENDING', polarization='VH',
                       relative_orbit=None, geometry=None, before_scene_id=None, after_scene_id=None, flood_threshold=-3.0,
                       smoothing_radius_m=50, slope_threshold=5.0,
                       connectivity_pixels=8, scale_m=10):
    """Enforce scientifically comparable inputs and bounded initial exports."""
    project = validate_project_id(project)
    b0, b1 = _iso_date(before_start), _iso_date(before_end)
    a0, a1 = _iso_date(after_start), _iso_date(after_end)
    if b0 > b1 or a0 > a1 or b1 >= a0:
        raise ValueError('Before and after windows must be ordered and must not overlap.')
    if (b1-b0).days >= MAX_WINDOW_DAYS or (a1-a0).days >= MAX_WINDOW_DAYS:
        raise ValueError('Each acquisition window is limited to 32 inclusive days.')
    if a1 > date.today():
        raise ValueError('After period cannot include dates in the future.')
    # Reuse validated WGS84 date/orbit/polarization checks, but NOT its 32-day
    # combined limit (each before/after window has its own 32-day limit).
    check = validate_query(bbox=bbox, start=before_start, end=before_end,
                           orbit=orbit, polarization=polarization)
    check_after = validate_query(bbox=bbox, start=after_start, end=after_end,
                                 orbit=orbit, polarization=polarization)
    west, south, east, north = check['bbox']
    plan = aoi_export_plan(check['bbox'], scale_m)
    if plan['bbox_km2'] > MAX_BATCH_BBOX_KM2:
        raise ValueError('AOI bounding box exceeds {:,} km² for this beta. '
                         'Choose a smaller area; a large kabupaten may need tiling or a later UAT build.'
                         .format(MAX_BATCH_BBOX_KM2))
    if plan['estimated_pixels'] > MAX_BATCH_PIXELS:
        raise ValueError('AOI requires approximately {:,} pixels at {} m; '
                         'batch limit is {:,}. Select 20 m or 30 m, or reduce the AOI.'
                         .format(plan['estimated_pixels'], scale_m, MAX_BATCH_PIXELS))
    geometry = validate_geometry(geometry, check['bbox'])
    for chosen in (before_scene_id, after_scene_id):
        if chosen is not None and (not isinstance(chosen, str) or not chosen or len(chosen) > 200 or
                                   not all(c.isalnum() or c == '_' for c in chosen)):
            raise ValueError('Invalid Sentinel-1 scene ID.')
    if (before_scene_id is None) != (after_scene_id is None):
        raise ValueError('Select both Before and After scenes, or neither.')
    if before_scene_id is not None and before_scene_id == after_scene_id:
        raise ValueError('Before and After must be different scenes.')
    if isinstance(relative_orbit, bool) or not isinstance(relative_orbit, int) or not 1 <= relative_orbit <= 175:
        raise ValueError('Select an explicit same relative orbit (1–175) for before and after scenes.')
    if isinstance(flood_threshold, bool) or not isinstance(flood_threshold, (int, float)) or not -15.0 <= flood_threshold <= -0.1:
        raise ValueError('Flood threshold must be negative, between -15.0 and -0.1 dB.')
    if not isinstance(smoothing_radius_m, (int, float)) or not 10 <= smoothing_radius_m <= 200:
        raise ValueError('Smoothing radius must be 10–200 metres.')
    if not isinstance(slope_threshold, (int, float)) or not 1 <= slope_threshold <= 45:
        raise ValueError('Slope exclusion threshold must be 1–45 degrees.')
    if isinstance(connectivity_pixels, bool) or not isinstance(connectivity_pixels, int) or not 1 <= connectivity_pixels <= 25:
        raise ValueError('Minimum connected pixels must be 1–25.')
    if scale_m not in (10, 20, 30):
        raise ValueError('Export pixel scale must be 10, 20 or 30 metres.')
    return {
        'project': project, 'bbox': check['bbox'], 'geometry': geometry,
        'before_scene_id': before_scene_id, 'after_scene_id': after_scene_id,
        'before_start': b0.isoformat(), 'before_end': b1.isoformat(),
        'before_end_exclusive': check['end_exclusive'],
        'after_start': a0.isoformat(), 'after_end': a1.isoformat(),
        'after_end_exclusive': check_after['end_exclusive'],
        'orbit': orbit, 'polarization': polarization,
        'relative_orbit': relative_orbit,
        'flood_threshold': float(flood_threshold),
        'smoothing_radius_m': float(smoothing_radius_m),
        'slope_threshold': float(slope_threshold),
        'connectivity_pixels': int(connectivity_pixels),
        'scale_m': int(scale_m)
    }


def _collection(ee, options, geom, *, fix_relative_orbit=True):
    collection = (ee.ImageCollection('COPERNICUS/S1_GRD')
                  .filterBounds(geom)
                  .filter(ee.Filter.eq('instrumentMode', 'IW'))
                  .filter(ee.Filter.listContains('transmitterReceiverPolarisation', options['polarization']))
                  .filter(ee.Filter.eq('orbitProperties_pass', options['orbit']))
                  .select(options['polarization']))
    if fix_relative_orbit:
        collection = collection.filter(ee.Filter.eq('relativeOrbitNumber_start', options['relative_orbit']))
    return collection


def _check_counts(ee, options, geom):
    base = _collection(ee, options, geom)
    before = base.filterDate(options['before_start'], options['before_end_exclusive'])
    after = base.filterDate(options['after_start'], options['after_end_exclusive'])
    if options.get('before_scene_id'):
        before = before.filter(ee.Filter.eq('system:index', options['before_scene_id']))
        after = after.filter(ee.Filter.eq('system:index', options['after_scene_id']))
    bc, ac = before.size().getInfo(), after.size().getInfo()
    if options.get('before_scene_id') and (bc != 1 or ac != 1):
        raise ValueError('Selected exact scene IDs are unavailable or no longer match the AOI, orbit or dates. Search scenes again.')
    if not isinstance(bc, int) or isinstance(bc, bool) or not isinstance(ac, int) or isinstance(ac, bool):
        raise RuntimeError('Unexpected Google catalogue scene-count response.')
    if bc <= 0 or ac <= 0:
        raise ValueError('No comparable Sentinel-1 scenes for one or both windows on the selected relative orbit. Change dates/orbit; no export was started.')
    return before, after, bc, ac


def _orbit_counts(values):
    """Count valid numeric relative-orbit values returned by Earth Engine.

    aggregate_array gives the raw numeric property values, avoiding
    aggregate_histogram's stringified dictionary keys (e.g. 127 vs 127.0).
    Exclude null, fractional, invalid and out-of-range orbit identifiers.
    """
    if not isinstance(values, list):
        raise RuntimeError('Unexpected Earth Engine orbit list response.')
    counts = Counter()
    for raw in values:
        if raw is None or isinstance(raw, bool):
            continue
        try:
            number = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not number.is_finite() or number != number.to_integral_value():
            continue
        orbit = int(number)
        if 1 <= orbit <= 175:
            counts[orbit] += 1
    return counts


def common_relative_orbits(options, *, ee_module=None):
    """Discover comparable Sentinel-1 tracks via numeric orbit properties.

    No exported map or cloud processing task is submitted. This intentionally
    uses aggregate_array rather than matching histogram *string* keys:
    QGIS UAT found 2 Before + 1 After on orbit 127 but the old code returned
    zero tracks, consistent with a key-format mismatch.
    """
    check = dict(options)
    check['relative_orbit'] = 1  # validated but not used for discovery
    valid = validate_flood_job(**check)
    ee = ee_module if ee_module is not None else load_ee()
    ee.Initialize(project=valid['project'])
    region = ee_region(ee, valid)
    base = _collection(ee, valid, region, fix_relative_orbit=False)
    before = base.filterDate(valid['before_start'], valid['before_end_exclusive'])
    after = base.filterDate(valid['after_start'], valid['after_end_exclusive'])
    first_values = before.aggregate_array('relativeOrbitNumber_start').getInfo()
    second_values = after.aggregate_array('relativeOrbitNumber_start').getInfo()
    first, second = _orbit_counts(first_values), _orbit_counts(second_values)
    tracks = [
        {'orbit': orbit, 'before': first[orbit], 'after': second[orbit]}
        for orbit in (first.keys() & second.keys())
        if first[orbit] > 0 and second[orbit] > 0
    ]
    tracks.sort(key=lambda row: (-(min(row['before'], row['after'])), row['orbit']))
    return {'project': valid['project'], 'tracks': tracks,
            'before_count': len(first_values), 'after_count': len(second_values)}

def build_candidate_mask(ee, region, before, after, options):
    """Export 0=observed eligible non-candidate, 1=candidate, 255=excluded/unknown."""
    # Mosaics are date-window composites, NOT proof of matching individual scenes.
    pre = before.mosaic().clip(region).focal_median(options['smoothing_radius_m'], 'circle', 'meters')
    post = after.mosaic().clip(region).focal_median(options['smoothing_radius_m'], 'circle', 'meters')
    observed = pre.mask().And(post.mask())
    difference = post.subtract(pre)
    seasonal_water = (ee.Image('JRC/GSW1_4/GlobalSurfaceWater')
                      .select('seasonality'))
    terrain_slope = ee.Terrain.slope(ee.Image('WWF/HydroSHEDS/03VFDEM'))
    # The JRC seasonality band masks land where water was NEVER detected.
    # Those cells must not become NoData just for lacking historical water.
    # Missing JRC water observation means "not known permanent water"; it
    # does NOT prove dry land or validate a flood candidate.
    permanent_water = seasonal_water.gte(10).unmask(value=0)
    # Preserve genuine missing SAR / DEM observations as NoData=255, and
    # conservatively exclude known permanent water and steep terrain.
    eligible = (observed.And(terrain_slope.mask())
                .And(permanent_water.Not())
                .And(terrain_slope.lt(options['slope_threshold'])))
    classified = difference.lt(options['flood_threshold']).updateMask(eligible)
    connected = classified.selfMask().connectedPixelCount(25, True)
    classified = classified.where(connected.lt(options['connectivity_pixels']), 0)
    # Only observed, eligible pixels may become valid 0 or 1.
    # 255 also covers missing ancillary data, permanent water and steep terrain.
    classified = classified.updateMask(eligible).clip(region)
    # Clip BEFORE filling NoData. Clipping after unmask would re-mask pixels
    # and some direct-download GeoTIFFs would incorrectly advertise NoData=0.
    return (classified.unmask(value=255, sameFootprint=False)
            .toByte().rename('flooded'))


def submit_flood_job(options, *, ee_module=None, task_id_factory=None):
    """Submit one real GEE batch export; never invoked without explicit QGIS consent.

    Returns a job identifier after task.start() acknowledges the request. We do
    not call task.status() immediately after submission to avoid losing the ID
    to a transient second network failure.
    """
    validated = validate_flood_job(**options)
    ee = ee_module if ee_module is not None else load_ee()
    ee.Initialize(project=validated['project'])
    region = ee_region(ee, validated)
    before, after, bc, ac = _check_counts(ee, validated, region)
    mask = build_candidate_mask(ee, region, before, after, validated)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    suffix = task_id_factory() if task_id_factory is not None else uuid4().hex[:6]
    prefix = 'ourdo_s1_flood_' + stamp + '_' + suffix
    if not prefix.replace('_', '').isalnum():
        raise ValueError('Invalid export identifier.')
    task = ee.batch.Export.image.toDrive(
        image=mask, description=prefix, folder=EXPORT_FOLDER,
        fileNamePrefix=prefix, region=region,
        scale=validated['scale_m'], maxPixels=MAX_BATCH_PIXELS,
        shardSize=256, fileDimensions=EXPORT_TILE_DIMENSIONS, fileFormat='GeoTIFF',
        formatOptions={'cloudOptimized': True, 'noData': 255})
    task.start()
    identifier = getattr(task, 'id', None)
    if not identifier or not isinstance(identifier, str) or not all(c.isascii() and (c.isalnum() or c in '-_') for c in identifier):
        raise RuntimeError('Google task start returned no usable task ID; check the Earth Engine task list before retrying to avoid a duplicate export.')
    return {
        'task_id': identifier, 'project': validated['project'],
        'file_prefix': prefix, 'folder': EXPORT_FOLDER,
        'before_count': bc, 'after_count': ac,
        'file_dimensions': EXPORT_TILE_DIMENSIONS,
        'tile_count_estimate': aoi_export_plan(validated['bbox'], validated['scale_m'])['estimated_tiles'],
        'state': 'SUBMITTED_NOT_YET_POLLED',
        'note': 'Queued export, not a completed flood map. Refresh task status; data remains UNVERIFIED.'
    }


def refresh_flood_job(project, task_id, *, ee_module=None):
    project = validate_project_id(project)
    if not isinstance(task_id, str) or not task_id or len(task_id) > 200 or not all(c.isalnum() or c in '-_/' for c in task_id):
        raise ValueError('Task ID is missing or invalid.')
    ee = ee_module if ee_module is not None else load_ee()
    ee.Initialize(project=project)
    values = ee.data.getTaskStatus(task_id)
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
        raise RuntimeError('Earth Engine returned an unexpected task status.')
    data = values[0]
    state = data.get('state', 'UNKNOWN')
    if state not in TASK_STATES:
        state = 'UNKNOWN'
    # Avoid exposing server error texts (may contain service information) in UI.
    return {'task_id': task_id, 'state': state, 'project': project,
            'failed': state in ('FAILED', 'CANCELLED'),
            'complete': state == 'COMPLETED'}
