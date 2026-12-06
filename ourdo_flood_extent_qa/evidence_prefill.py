"""Flood-mask provenance display policy, independent from QGIS widgets.

A recorded search-window end is NOT a satellite acquisition timestamp.
A local before/after date is operator-entered and still needs confirmation.
Never infer imagery provenance or a date from filename or today's date.
"""
from datetime import date


def _day(value):
    """Accept ISO date or UTC timestamp with a valid calendar day."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    value = value[:10]
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def prefill_from_provenance(*, gfm=None, sar=None, gee=None, job=None):
    """Return source/date/hint/date_verified for an existing raster.

    These are suggested fields, not independent scientific validation.
    Only GFM observation_utc is an acquisition date from source metadata.
    Caller must still verify the raster and matching provenance checksum.
    """
    if isinstance(gfm, dict) and gfm.get('item_id'):
        observed = _day(gfm.get('observation_utc'))
        return {
            'source': 'Copernicus GFM Sentinel-1 | ' + str(gfm['item_id']),
            'date': observed,
            'date_verified': bool(observed),
            'hint': 'Observation date from imported GFM metadata. Verify the original record.',
        }
    if isinstance(sar, dict) and isinstance(sar.get('acquisition'), dict):
        acquisition = sar['acquisition']
        demo = acquisition.get('data_kind') == 'synthetic_qa_fixture'
        source = ('Ourdo SYNTHETIC QA fixture | Local SAR ' if demo else
                  'Ourdo local SAR before/after | ') + str(acquisition.get('polarization') or 'unknown')
        return {
            'source': source,
            'date': _day(acquisition.get('after_date')),
            'date_verified': False,  # Saved analyst metadata, not verified sensor acquisition.
            'hint': ('Synthetic fixture date; not an actual flood observation.' if demo else
                     'After-date from processing metadata; verify against the source imagery.'),
        }
    if isinstance(gee, dict) and gee.get('task_id'):
        params = job.get('parameters') if isinstance(job, dict) else None
        after_end = _day(params.get('after_end')) if isinstance(params, dict) else None
        return {
            'source': 'Ourdo Google Earth Engine Sentinel-1 | Task ' + str(gee['task_id']),
            'date': after_end,
            'date_verified': False,  # after_end is WINDOW END, not sensing time.
            'hint': ('The date is the end of the After search window, not a verified '
                     'acquisition date. Confirm the event/observation date.'),
        }
    return {
        'source': '', 'date': None, 'date_verified': False,
        'hint': 'Unknown source/date. Fill in the dataset origin and verify the date.',
    }
