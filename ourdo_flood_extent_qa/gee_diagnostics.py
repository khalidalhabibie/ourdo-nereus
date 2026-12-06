"""Opt-in radar QA diagnostic export (independent of the flood-class mask).

One additional analyst-approved EE batch task yields a four-band Int16 GeoTIFF.
No backscatter/QA numbers are manufactured from the categorical flood mask.
Before/After/delta are stored in 0.01 dB (centi-dB); QA classes are separate.
Product is preliminary; no ground truth or flood-depth interpretation.
"""
from datetime import datetime, timezone
from math import ceil
from uuid import uuid4

from .gee_aoi import ee_region, aoi_export_plan
from .gee_connection import load_ee
from .gee_cloud_processing import (
    EXPORT_FOLDER, _check_counts, build_candidate_mask, validate_flood_job,
)

QA_PIXELS_LIMIT = 50_000_000
QA_TILE_DIMENSIONS = 2048
QA_NODATA = -32768
QA_METHOD_VERSION = 'qa_mask_contract_v2'
QA_BANDS = ('before_db_x100', 'after_db_x100', 'change_db_x100', 'qa_class')
QA_CLASSES = {0: 'Observed — no flood candidate',
              1: 'Flood candidate — UNVERIFIED',
              2: 'Historical reference water — excluded',
              3: 'Steep terrain — excluded',
              4: 'SAR observed / DEM unavailable — not assessed',
              5: 'SAR observed / flood output excluded — cause unconfirmed',
              QA_NODATA: 'No shared observation / outside AOI'}


def find_blocking_diagnostic(records, parent_task_id):
    """Prevent duplicate current-method or in-flight SAR QA exports.

    Only completed legacy-method runs may be re-exported for a *confirmed*
    parent flood task. The old evidence remains immutable in job history.
    """
    for job in records:
        if job.get('kind') != 'diagnostics' or job.get('parent_task_id') != parent_task_id:
            continue
        if (job.get('qa_method_version') == QA_METHOD_VERSION or
                job.get('state') not in ('COMPLETED', 'LOCAL_READY')):
            return job
    return None


def check_diagnostic_budget(options):
    checked = validate_flood_job(**options)
    plan = aoi_export_plan(checked['bbox'], checked['scale_m'])
    if plan['estimated_pixels'] > QA_PIXELS_LIMIT:
        raise ValueError('SAR diagnostics need {:,} pixels at {} m (UAT max {:,}). '
                         'Use 20/30 m resolution or a smaller AOI; the primary flood export is unaffected.'
                         .format(plan['estimated_pixels'], checked['scale_m'], QA_PIXELS_LIMIT))
    return checked


def _scaled_db(image, region, observed, band_name):
    return (image.multiply(100).round().clamp(-32000, 32000).toInt16()
            .updateMask(observed).clip(region)
            .unmask(value=QA_NODATA, sameFootprint=False).rename(band_name))


def build_diagnostic_image(ee, region, before, after, options):
    """Four explicit bands, preserving separation of observation and exclusions.

    Flood output 0/1/255 is authoritative for candidate and eligibility.
    Exclusion priority: historical water > steep > missing DEM > unresolved.
    Code 5 is intentionally conservative: cause not established at export.
    Code 4 preserves observed SAR backscatter where DEM slope is unavailable.
    Code 0 does NOT certify safe conditions. QA mask reflects exclusion logic,
    not an independently validated water classification.
    """
    pre = before.mosaic().clip(region).focal_median(options['smoothing_radius_m'], 'circle', 'meters')
    post = after.mosaic().clip(region).focal_median(options['smoothing_radius_m'], 'circle', 'meters')
    observed = pre.mask().And(post.mask())
    change = post.subtract(pre)
    candidate = build_candidate_mask(ee, region, before, after, options)
    water = (ee.Image('JRC/GSW1_4/GlobalSurfaceWater')
             .select('seasonality').gte(10).unmask(0))
    slope = ee.Terrain.slope(ee.Image('WWF/HydroSHEDS/03VFDEM'))
    # Missing DEM is not a negative (class 0). Keep SAR signal available
    # in bands 1-3 and distinguish inability to assess in QA class 4.
    missing_slope = slope.mask().unmask(value=0).Not()
    steep = slope.gte(options['slope_threshold']).unmask(value=0)
    # SOURCE OF TRUTH: the same final flood mask exported by the parent job.
    # Starting from 0/1/255 eliminates false QA=0 on flood=255 pixels.
    # An excluded pixel remains code 5 unless its cause is explicitly shown.
    excluded = candidate.eq(255)
    qa = (candidate.toInt16().where(excluded, 5)
          .where(excluded.And(missing_slope), 4)
          .where(excluded.And(steep), 3)
          .where(excluded.And(water), 2)
          .updateMask(observed).clip(region)
          .unmask(value=QA_NODATA, sameFootprint=False).toInt16().rename('qa_class'))
    return ee.Image.cat([
        _scaled_db(pre, region, observed, 'before_db_x100'),
        _scaled_db(post, region, observed, 'after_db_x100'),
        _scaled_db(change, region, observed, 'change_db_x100'),
        qa,
    ])


def submit_diagnostic_job(options, *, ee_module=None, task_id_factory=None):
    checked = check_diagnostic_budget(options)
    ee = ee_module if ee_module is not None else load_ee()
    ee.Initialize(project=checked['project'])
    region = ee_region(ee, checked)
    before, after, bc, ac = _check_counts(ee, checked, region)
    diagnostic = build_diagnostic_image(ee, region, before, after, checked)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    suffix = task_id_factory() if task_id_factory is not None else uuid4().hex[:6]
    prefix = 'ourdo_s1_qa_' + stamp + '_' + suffix
    if not isinstance(suffix, str) or not prefix.replace('_', '').isalnum():
        raise ValueError('Invalid QA export identifier.')
    task = ee.batch.Export.image.toDrive(
        image=diagnostic, description=prefix, folder=EXPORT_FOLDER,
        fileNamePrefix=prefix, region=region,
        scale=checked['scale_m'], maxPixels=QA_PIXELS_LIMIT,
        shardSize=256, fileDimensions=QA_TILE_DIMENSIONS, fileFormat='GeoTIFF',
        formatOptions={'cloudOptimized': True, 'noData': QA_NODATA})
    task.start()
    identifier = getattr(task, 'id', None)
    if not identifier or not isinstance(identifier, str) or not all(
            c.isascii() and (c.isalnum() or c in '-_') for c in identifier):
        raise RuntimeError('Google started QA export but returned no usable task ID. '
                           'Check Earth Engine Tasks before retrying to avoid duplicates.')
    return {'task_id': identifier, 'file_prefix': prefix, 'folder': EXPORT_FOLDER,
            'state': 'SUBMITTED_NOT_YET_POLLED', 'before_count': bc,
            'after_count': ac, 'scale_m': checked['scale_m'],
            'diagnostic_bands': list(QA_BANDS), 'nodata': QA_NODATA,
            'tile_count_estimate': (ceil(aoi_export_plan(checked['bbox'], checked['scale_m'])['cols'] / QA_TILE_DIMENSIONS) *
                                   ceil(aoi_export_plan(checked['bbox'], checked['scale_m'])['rows'] / QA_TILE_DIMENSIONS))}
