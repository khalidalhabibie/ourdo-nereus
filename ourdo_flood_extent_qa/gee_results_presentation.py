"""Compact, user-oriented labels for QGIS GEE result history.

Keep scientific caveats and identifiers accessible through expandable details,
but do not make a completed export look like an automatically imported raster.
This file is deliberately Qt-free for regression testing.
"""
from datetime import datetime, timezone

ACTIVE = frozenset(('SUBMITTED', 'READY', 'RUNNING', 'UNKNOWN'))
STOPPED = frozenset(('FAILED', 'CANCELLED', 'CANCEL_REQUESTED'))


def history_label(job):
    """Brief history label; always keep type and state visible."""
    raw = str(job.get('submitted_utc') or '')
    try:
        parsed = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        when = parsed.astimezone().strftime('%d %b %Y, %H:%M')
    except ValueError:
        when = 'Earlier export'
    kind = 'SAR QA' if job.get('kind') == 'diagnostics' else 'Flood'
    state = str(job.get('state') or 'UNKNOWN')
    friendly = {
        'COMPLETED': 'Cloud complete',
        'LOCAL_READY': 'Downloaded',
        'RUNNING': 'Processing',
        'READY': 'Queued',
        'SUBMITTED': 'Submitted',
        'FAILED': 'Failed',
        'CANCELLED': 'Cancelled',
        'CANCEL_REQUESTED': 'Cancelling',
        'UNKNOWN': 'Checking status',
    }.get(state, state)
    return '{}  ·  {}  ·  {}'.format(when, kind, friendly)


def result_summary(job):
    """Return factual status, guidance and action without exposing raw metadata."""
    if not job:
        return {
            'title': 'No results yet',
            'subtitle': 'Run an analysis to see its export here.',
            'action': 'Import to QGIS',
            'can_import': False,
            'show_refresh': False,
        }
    state = job.get('state')
    is_qa = job.get('kind') == 'diagnostics'
    local_file = job.get('local_path')
    if state == 'LOCAL_READY' and local_file:
        return {
            'title': 'Raster downloaded',
            'subtitle': 'Open the local {} in QGIS.'.format('SAR QA layers' if is_qa else 'flood candidate raster'),
            'action': 'Open in QGIS',
            'can_import': True,
            'show_refresh': False,
        }
    if state == 'LOCAL_READY':
        return {
            'title': 'Local file missing',
            'subtitle': 'The saved raster path is unavailable. Check details before retrying.',
            'action': 'Open in QGIS',
            'can_import': False,
            'show_refresh': False,
        }
    if state == 'COMPLETED':
        if not job.get('file_prefix'):
            return {
                'title': 'Export record incomplete',
                'subtitle': 'The saved Drive filename is missing. Check Run details.',
                'action': 'Import to QGIS',
                'can_import': False,
                'show_refresh': True,
            }
        count = job.get('tile_count_estimate') or 1
        try:
            count = max(1, int(count))
        except (ValueError, TypeError):
            count = 1
        file_note = ('Estimated {} raster tiles'.format(count) if count > 1
                     else 'GeoTIFF export')
        return {
            'title': 'Cloud export complete',
            'subtitle': 'Google Drive · {}. Import to inspect the result in QGIS.'.format(file_note),
            'action': 'Import SAR QA to QGIS' if is_qa else 'Import to QGIS',
            'can_import': True,
            'show_refresh': True,
        }
    if state in ACTIVE:
        title = ('Processing in Earth Engine' if state == 'RUNNING'
                 else 'Waiting for Earth Engine')
        return {
            'title': title,
            'subtitle': 'The export is not ready for download yet.',
            'action': 'Import to QGIS',
            'can_import': False,
            'show_refresh': True,
        }
    if state in STOPPED:
        return {
            'title': 'Export did not complete',
            'subtitle': 'Check the task details before trying a new run.',
            'action': 'Import to QGIS',
            'can_import': False,
            'show_refresh': True,
        }
    return {
        'title': 'Check export status',
        'subtitle': 'Refresh the cloud status to confirm whether the result is available.',
        'action': 'Import to QGIS',
        'can_import': False,
        'show_refresh': True,
    }


def saved_result_label(job):
    """Short, read-only status based on the selected SAVED job only.

    Never use current Area/Analyze controls: those configure a NEW run.
    """
    if not job:
        return ''
    params = job.get('parameters')
    resolution = params.get('scale_m') if isinstance(params, dict) else None
    try:
        resolution = int(resolution)
    except (TypeError, ValueError):
        resolution = None
    info = '{} m resolution'.format(resolution) if resolution in (10, 20, 30) else 'resolution not recorded'
    return ('SAVED RESULT · READ-ONLY · {}. Open in QGIS does not reprocess this raster. '
            'A different resolution requires a new analysis.').format(info)


def result_details(job, qa_status=None):
    """Complete technical provenance remains accessible on demand."""
    if not job:
        return ''
    state = str(job.get('state') or 'UNKNOWN')
    local = state == 'LOCAL_READY'
    source = 'Local raster' if local else 'Google Drive / OurdoFloodQA'
    filename = (job.get('local_path') if local else
                (str(job.get('file_prefix') or 'unknown') + '.tif'))
    lines = [
        'Export status: {}'.format(state),
        'Source: {}'.format(source),
        'File: {}'.format(filename),
        'Earth Engine task: {}'.format(job.get('task_id') or 'unknown'),
        'Validation: analyst review required',
    ]
    coverage = job.get('coverage_preflight')
    if isinstance(coverage, dict):
        try:
            lines.append('Shared observed AOI: {:.2f}% (approx.)'.format(float(coverage['overlap_pct'])))
        except (ValueError, TypeError, KeyError):
            lines.append('Shared observed AOI: not measured')
    else:
        lines.append('Shared observed AOI: not measured')
    tiles = job.get('source_tiles') if local else job.get('tile_count_estimate')
    if tiles is not None:
        lines.append('Tiles: {}{}'.format(tiles, ' downloaded' if local else ' estimated'))
    grid = job.get('mosaic_grid_pixels')
    if isinstance(grid, (list, tuple)) and len(grid) == 2:
        lines.append('Mosaic grid: {} × {} pixels'.format(grid[0], grid[1]))
    if qa_status:
        lines.append('Review: {}'.format(qa_status))
    if job.get('kind') == 'diagnostics':
        lines.append('SAR QA contains Before, After, change, and diagnostic class bands.')
        lines.append('SAR QA is not a flood mask. Do not use it as Evidence flood raster.')
        if job.get('qa_class_counts'):
            counts = job['qa_class_counts']
            lines.append('QA classes 0/1/2/3/4/5/NoData: ' + ', '.join(
                str(counts.get(str(code), counts.get(code, 0)))
                for code in (0, 1, 2, 3, 4, 5, -32768)))
        if job.get('qa_report_folder'):
            lines.append('QA report: {}'.format(job['qa_report_folder']))
    if job.get('parameters'):
        lines.append('Saved job parameters (read-only; resolution changes require a NEW analysis):')
        params = job['parameters']
        for field, label in (
            ('before_start', 'Before start'),
            ('before_end', 'Before end'),
            ('after_start', 'After start'),
            ('after_end', 'After end'),
            ('orbit', 'Orbit'),
            ('relative_orbit', 'Relative orbit'),
            ('polarization', 'Polarization'),
            ('scale_m', 'Resolution (m)'),
        ):
            if isinstance(params, dict) and field in params:
                lines.append('{}: {}'.format(label, params[field]))
    return '\n'.join(lines)
