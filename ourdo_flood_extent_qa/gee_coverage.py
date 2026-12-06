"""Measured (coarse-scale) Sentinel-1 before/after coverage QA preflight.

Estimates physical observed area within the user AOI at 120-m analysis scale;
not proof that the imagery is cloud-free, scientifically valid, or flood-safe.
No batch export is submitted. Only called with explicit analyst consent.
"""
from math import isfinite

from .gee_aoi import ee_region
from .gee_connection import load_ee
from .gee_cloud_processing import validate_flood_job, _check_counts

PREFLIGHT_SCALE_M = 120


def normalize_coverage(stats):
    if not isinstance(stats, dict):
        raise ValueError('Earth Engine coverage reduction returned no statistics.')
    values = {}
    for key in ('aoi_m2', 'before_m2', 'after_m2', 'overlap_m2'):
        raw = stats.get(key)
        try:
            number = float(raw) if raw is not None else 0.0
        except (ValueError, TypeError) as exc:
            raise ValueError('Invalid Earth Engine coverage statistic: ' + key) from exc
        if not isfinite(number) or number < 0:
            raise ValueError('Invalid Earth Engine coverage statistic: ' + key)
        values[key] = number
    total = values['aoi_m2']
    if total <= 0:
        raise ValueError('AOI has no measurable area at preflight resolution.')
    before = min(100.0, 100.0 * values['before_m2'] / total)
    after = min(100.0, 100.0 * values['after_m2'] / total)
    overlap = min(100.0, 100.0 * values['overlap_m2'] / total)
    if before <= 0 or after <= 0 or overlap <= 0:
        raise ValueError('No shared valid Sentinel-1 observation within this AOI. Change the selected scenes.')
    return dict(before_pct=round(before, 2), after_pct=round(after, 2),
                overlap_pct=round(overlap, 2),
                status=('PARTIAL_COVERAGE' if overlap < 99.9 else 'ESTIMATED_FULL_COVERAGE'),
                sample_scale_m=PREFLIGHT_SCALE_M,
                method='Earth Engine pixelArea and pre/post observed mask reduction; approximate',
                aoi_m2=round(total))


def check_scene_coverage(options, *, ee_module=None):
    validated = validate_flood_job(**options)
    ee = ee_module if ee_module is not None else load_ee()
    ee.Initialize(project=validated['project'])
    region = ee_region(ee, validated)
    before, after, _, _ = _check_counts(ee, validated, region)
    pre_mask = before.mosaic().mask()
    post_mask = after.mosaic().mask()
    area = ee.Image.pixelArea()
    stack = area.rename('aoi_m2')
    stack = stack.addBands(area.updateMask(pre_mask).rename('before_m2'))
    stack = stack.addBands(area.updateMask(post_mask).rename('after_m2'))
    stack = stack.addBands(area.updateMask(pre_mask.And(post_mask)).rename('overlap_m2'))
    stats = stack.reduceRegion(reducer=ee.Reducer.sum(), geometry=region,
                               scale=PREFLIGHT_SCALE_M, maxPixels=6_000_000,
                               tileScale=4, bestEffort=True).getInfo()
    return normalize_coverage(stats)
