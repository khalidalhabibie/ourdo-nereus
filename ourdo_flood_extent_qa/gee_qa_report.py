"""SAR diagnostic QA report: counts, spatially qualified areas and provenance.

This is NOT the flood polygon Evidence PDF; it is an optional companion product
that identifies why candidate pixels and excluded regions differ.
"""
import csv
import hashlib
import html
import json
from pathlib import Path

from .gee_drive_import import read_gee_provenance, DriveImportError
from .gee_qa_statistics import compute_sar_qa_statistics
from .validation import spreadsheet_safe

REPORT_FILES = ('sar_qa_summary.csv', 'sar_qa_evidence.json', 'sar_qa_report.pdf')


def _esc(value):
    return html.escape(str(value), quote=True)


def prepare_sar_qa_report(path, *, task_id, parent_task_id, cloud_project=None, gdal_module=None):
    """Read-only background stage. A checked result may be rendered to PDF on UI thread."""
    original = Path(path).expanduser()
    if original.is_symlink():
        raise ValueError('Symbolic-link diagnostic raster is not accepted for reporting.')
    raster = original.resolve()
    if not raster.is_file():
        raise ValueError('Choose a verified local SAR QA GeoTIFF.')
    if not isinstance(task_id, str) or not isinstance(parent_task_id, str) or not task_id or not parent_task_id:
        raise ValueError('SAR QA report requires source and parent Earth Engine task IDs.')
    receipt = read_gee_provenance(raster)
    if not receipt or receipt.get('kind') != 'diagnostics' or receipt.get('task_id') != task_id:
        raise ValueError('SAR QA GeoTIFF provenance is missing or does not match the selected diagnostic task.')
    if cloud_project is not None and receipt.get('cloud_project') != cloud_project:
        raise ValueError('SAR QA Cloud Project differs from selected Earth Engine workspace.')
    if receipt.get('parent_task_id') and receipt['parent_task_id'] != parent_task_id:
        raise ValueError('SAR QA parent task does not match the selected flood run.')
    if receipt.get('parent_task_id') is not None and not isinstance(receipt['parent_task_id'], str):
        raise ValueError('Invalid SAR QA parent task in provenance.')
    if receipt.get('bands') != ['before_db_x100', 'after_db_x100', 'change_db_x100', 'qa_class']:
        raise ValueError('SAR QA provenance does not identify the required four diagnostic bands.')
    if receipt.get('no_data') != -32768:
        raise ValueError('SAR QA NoData is incompatible with this report.')
    digest = hashlib.sha256()
    with raster.open('rb') as src:
        for chunk in iter(lambda: src.read(1024*1024), b''):
            digest.update(chunk)
    if digest.hexdigest() != receipt.get('sha256'):
        raise ValueError('SAR QA SHA-256 does not match saved provenance; file may have changed.')
    result = compute_sar_qa_statistics(raster, gdal_module=gdal_module)
    expected = receipt.get('qa_class_counts') or {}
    for row in result['rows']:
        value = expected.get(str(row['code']), expected.get(row['code']))
        if value is not None and int(value) != row['pixels']:
            raise ValueError('SAR QA statistics disagree with the original exported class counts.')
    return {
        'product': 'Ourdo SAR Diagnostic Quality Assessment',
        'validation': 'UNVERIFIED',
        'raster_file': raster.name,
        'raster_sha256': digest.hexdigest(),
        'cloud_project': receipt['cloud_project'],
        'task_id': task_id,
        'parent_flood_task_id': parent_task_id,
        'parent_linkage': 'SIDECAR_VERIFIED' if receipt.get('parent_task_id') else 'HISTORY_ONLY_UNVERIFIED',
        'qa_method_version': receipt.get('qa_method_version') or 'legacy_unspecified',
        'coverage_preflight': receipt.get('coverage_preflight'),
        'band_scaling': {'before': 'centi-dB × 0.01', 'after': 'centi-dB × 0.01',
                         'change': 'centi-dB × 0.01'},
        'methodology': ('QA codes 0 observed/no candidate, 1 candidate, 2 JRC GSW historical '
                        'water exclusion, 3 slope exclusion, 4 DEM unavailable (SAR observed), '
                        '5 excluded/unknown (SAR observed, cause unconfirmed), '
                        '-32768 outside/shared NoData.'),
        'limitations': [
            'NOT a flood warning, field validation, flood depth, damage or forecast.',
            'Not detecting a candidate is NOT proof of no flooding.',
            'Class 2 uses historical reference water (JRC GSW1_4), not an observed current flood.',
            'Class 3 is algorithmically excluded steep terrain, not an assertion of flood safety.',
            'Class 4 has SAR observation but missing DEM slope; do not interpret it as dry land.',
            'Class 5 means flood output 255 while SAR is observed; exclusion cause not independently established.',
            'Class priority: JRC reference water (2) > steep slope (3) > missing DEM (4) > unresolved (5).',
            'Class counts and percentages refer to the raster grid, NOT the AOI polygon.',
            'NoData includes outside AOI and missing shared radar observations; not one single cause.',
            'Area is approximate and can be unavailable for unsupported CRS/rotated grids.',
            'No independently calibrated confidence/accuracy score is computed.',
            'Parent linkage is unverified for old SAR QA exports without a parent ID in the sidecar.',
        ],
        'statistics': result,
    }


QA_REPORT_LOGO_RESOURCE = 'ourdo-nereus-report-logo'


def _qa_table_row(label, value, *, shade=False):
    """Two-column, escaped provenance row; human-readable PDF, raw data in JSON."""
    bg = '#F5F8FB' if shade else '#FFFFFF'
    return (
        '<tr bgcolor="{}"><td width="32%" style="color:#53677A;'
        'font-size:8.5pt;padding:6px;"><b>{}</b></td>'
        '<td style="color:#15263A;font-size:8.5pt;padding:6px;">{}</td></tr>'
    ).format(bg, _esc(label), _esc(value))


def _qa_metric(label, value, note=''):
    """Summary value with explicit unit and scientific scope."""
    return (
        '<td width="25%" bgcolor="#F1F5F8" style="background-color:#F1F5F8;padding:9px;">'
        '<font color="#637689" size="2">{}</font><br/>'
        '<font color="#15263A" size="5"><b>{}</b></font>'
        '<br/><font color="#627387" size="2">{}</font></td>'
    ).format(_esc(label), _esc(value), _esc(note))


def _qa_area(row):
    area = row.get('area_ha_approx')
    return '{:,.3f}'.format(float(area)) if area is not None else 'Not measured'


def render_sar_qa_html(document):
    """Branded, analyst-readable QA report; full provenance remains in JSON.

    The report never changes class counts, geospatial measurements, source
    lineage, or its PRELIMINARY/UNVERIFIED interpretation.
    """
    st = document['statistics']
    rows_data = st['rows']
    by_code = {int(row['code']): row for row in rows_data}
    candidate = by_code.get(1) or {}
    observed = int(st['observed_grid_pixels'])
    grid = int(st['grid_pixels'])
    candidates = int(candidate.get('pixels', 0))
    candidate_area = _qa_area(candidate)
    area_unit = ('Approx. ha' if candidate.get('area_ha_approx') is not None
                 else 'Area unavailable')
    overlap = document.get('coverage_preflight') or {}
    overlap_value = overlap.get('overlap_pct') if isinstance(overlap, dict) else None
    overlap_text = ('{:.2f}% (coarse preflight estimate; not QA-grid coverage)'.format(
        float(overlap_value)) if isinstance(overlap_value, (int, float))
        else 'Not measured')
    if observed == 0:
        interpretation = (
            'No eligible observed pixels are available. The study cannot be '
            'interpreted as a flood/no-flood assessment.')
    elif candidates == 0:
        interpretation = (
            'No candidate pixels were detected in the eligible observed grid. '
            'This is not proof of dry land or flood safety.')
    else:
        interpretation = (
            'Potential inundation candidates were flagged by the screening '
            'method. Their extent and accuracy have not been independently '
            'validated; inspect the spatial layers and acquisition context.')
    labels = [
        'QA interpretation', 'Pixels', '% raster grid', 'Approx. area (ha)',
    ]
    heading = (
        '<tr bgcolor="#DDE7EF">'
        '<td width="42%" style="padding:7px;"><b>{}</b></td>'
        '<td width="18%" align="right" style="padding:7px;"><b>{}</b></td>'
        '<td width="18%" align="right" style="padding:7px;"><b>{}</b></td>'
        '<td width="22%" align="right" style="padding:7px;"><b>{}</b></td>'
        '</tr>'
    ).format(*map(_esc, labels))
    table_rows = []
    for i, row in enumerate(rows_data):
        bg = '#F6F8FA' if i % 2 else '#FFFFFF'
        label = str(row['label'])
        # Highlight only the candidate classification; never claim "confirmed".
        if int(row['code']) == 1:
            label = '<b>{}</b>'.format(_esc(label))
        else:
            label = _esc(label)
        table_rows.append(
            '<tr bgcolor="{}">'
            '<td style="padding:7px;">{}</td>'
            '<td align="right" style="padding:7px;">{:,}</td>'
            '<td align="right" style="padding:7px;">{:.2f}%</td>'
            '<td align="right" style="padding:7px;">{}</td>'
            '</tr>'.format(
                bg, label, int(row['pixels']), float(row['percent_of_grid']),
                _esc(_qa_area(row))))
    limitations = ''.join(
        '<li style="margin-bottom:3px;">{}</li>'.format(_esc(item))
        for item in document['limitations'])
    # Split the full digest over two lines to avoid one long unbreakable
    # string overflowing a portrait A4 page.
    sha = str(document['raster_sha256'])
    sha_html = '<font face="Courier New" size="2">{}</font>'.format(
        '<br/>'.join(_esc(sha[i:i + 32]) for i in range(0, len(sha), 32)))
    traceability = (
        _qa_table_row('Source raster', document['raster_file'], shade=True)
        + _qa_table_row('SAR QA task', document['task_id'])
        + _qa_table_row('Parent flood task', document['parent_flood_task_id'], shade=True)
        + _qa_table_row('Parent linkage', document['parent_linkage'])
        + _qa_table_row('Earth Engine project', document['cloud_project'], shade=True)
        # Keep SHA in one table row; never orphan half a checksum on a new page.
        + '<tr bgcolor="#FFFFFF"><td width="32%" style="padding:6px;'
          'color:#53677A;font-size:8.5pt;"><b>Source SHA-256</b></td>'
          '<td style="padding:6px;color:#15263A;font-size:8.5pt;">'
          + sha_html + '</td></tr>'
    )
    summary = (
        '<table width="100%" cellspacing="5" cellpadding="0"><tr>'
        + _qa_metric('Observed raster grid',
                     '{:.2f}%'.format(float(st['observed_grid_percent'])),
                     '{:,} observed pixels'.format(observed))
        + _qa_metric('Candidate pixels', '{:,}'.format(candidates),
                     'Unverified')
        + _qa_metric('Candidate area', candidate_area, area_unit)
        + _qa_metric('NoData / raster grid',
                     '{:.2f}%'.format(float(st['nodata_grid_percent'])),
                     'Not observed')
        + '</tr></table>'
    )
    return (
        '<html><body style="font-family:Arial,Helvetica,sans-serif;'
        'font-size:9pt;color:#15263A;">'
        '<table width="100%" cellspacing="0" cellpadding="9" bgcolor="#15263A"'
        ' style="background-color:#15263A;">'
        '<tr><td width="28%" bgcolor="#15263A" valign="middle"'
        ' style="background-color:#15263A;color:#FFFFFF;">'
        '<img src="' + QA_REPORT_LOGO_RESOURCE + '" width="116" height="43" style="width:116px;height:43px;" />'
        '</td><td width="47%" bgcolor="#15263A" valign="middle"'
        ' style="background-color:#15263A;color:#FFFFFF;">'
        '<span style="color:#FFFFFF;font-size:16pt;font-weight:bold;">NEREUS</span><br/>'
        '<span style="color:#DCE7F2;font-size:9pt;">SAR Diagnostic Quality Assessment</span>'
        '</td><td width="25%" bgcolor="#15263A" align="right" valign="middle"'
        ' style="background-color:#15263A;color:#FFFFFF;">'
        '<span style="color:#FFFFFF;font-size:8pt;font-weight:bold;">OURDO INDONESIA</span>'
        '</td></tr></table>'
        '<table width="100%" cellpadding="8" cellspacing="0" bgcolor="#FFF1E9"'
        ' style="background-color:#FFF1E9;">'
        '<tr><td bgcolor="#FFF1E9"><font color="#993E1E" size="2"><b>'
        'PRELIMINARY / UNVERIFIED — NOT A FLOOD WARNING'
        '</b></font></td></tr></table>'
        '<p style="font-size:9pt;color:#50667B;margin:12px 0 4px 0;">'
        'Satellite radar screening / technical QA companion report</p>'
        '<h2 style="font-size:15pt;color:#15263A;margin:2px 0 8px 0;">'
        'SAR observation and quality review</h2>'
        + summary
        + '<h3 style="font-size:11pt;color:#15263A;margin:12px 0 5px 0;">'
          'Interpretation</h3>'
        + '<p style="font-size:9pt;margin:5px 0 9px 0;">'
          + _esc(interpretation) + '</p>'
        + '<h3 style="font-size:11pt;color:#15263A;margin:12px 0 5px 0;">'
          'QA class distribution</h3>'
        + '<table width="100%" cellpadding="0" cellspacing="1" '
          'bgcolor="#DFE6ED" style="font-size:8.5pt;background-color:#DFE6ED;">'
          + heading + ''.join(table_rows) + '</table>'
        + '<p style="font-size:8pt;color:#51687D;margin:6px 0 0 0;">'
          '<b>Denominator:</b> the exported raster grid ({:,} pixels), '
          'not a measured administrative/AOI polygon. All area figures '
          'are estimates; grid CRS and geometry affect precision.</p>'.format(grid)
        + '<h3 style="font-size:11pt;color:#15263A;margin:13px 0 5px 0;">'
          'Coverage and method</h3>'
        + '<table width="100%" cellspacing="0" cellpadding="0">'
          + _qa_table_row('Before/After overlap', overlap_text, shade=True)
          + _qa_table_row('Area estimation', st['area_method'])
          + _qa_table_row('Raster observations',
                          '{:,} observed / {:,} total pixels'.format(observed, grid), shade=True)
          + _qa_table_row('Classification', document['methodology'])
          + '</table>'
        + '<h3 style="font-size:11pt;color:#15263A;'
          'page-break-before:always;margin:14px 0 6px 0;">'
          'Source and traceability</h3>'
        + '<p style="font-size:8.5pt;color:#53677A;">'
          'The following identifiers verify file lineage and are kept separate '
          'from scientific interpretation.</p>'
        + '<table width="100%" cellspacing="0" cellpadding="0">'
          + traceability + '</table>'
        + '<p style="font-size:8pt;color:#53677A;">'
          'Checksum and task matching verify source integrity, not scientific accuracy.'
          '</p>'
        + '<h3 style="font-size:11pt;color:#15263A;margin:12px 0 5px 0;">'
          'Review limitations</h3>'
        + '<ul style="font-size:8.5pt;color:#344A5E;margin:4px 0 8px 0;">'
          + limitations + '</ul>'
        + '<table width="100%" cellspacing="0" cellpadding="8" bgcolor="#F1F5F8">'
          '<tr><td><font color="#53677A" size="2">'
          'OURDO NEREUS · by Ourdo Indonesia<br/>'
          'https://ourdo.id/nereus<br/>'
          'This report supports analyst review. It is not a certified '
          'flood map, forecast or safety assessment.</font></td></tr></table>'
        + '</body></html>'
    )



def publish_sar_qa_report(document, output_folder, *, pdf_writer=None):
    """Write all files to a private temporary directory and move finished folder once.

    Qt PDF rendering runs on QGIS main thread; numerical scanning happens earlier
    in a background QgsTask. Never overwrite an existing report folder.
    """
    from tempfile import TemporaryDirectory
    from shutil import move
    folder = Path(output_folder).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError('Select an existing QA report output folder.')
    task = document['task_id']
    safe_id = ''.join(c for c in task if c.isascii() and (c.isalnum() or c in '-_'))
    if safe_id != task or not 1 <= len(task) <= 128:
        raise ValueError('Invalid source diagnostic task ID.')
    dest = folder / ('Ourdo_SAR_QA_' + task)
    if dest.exists():
        raise FileExistsError('A QA report already exists. Choose a fresh output folder.')
    with TemporaryDirectory(prefix='.ourdo-qa-', dir=str(folder)) as temp:
        stage = Path(temp)
        with (stage / REPORT_FILES[0]).open('w', newline='', encoding='utf-8-sig') as out:
            writer = csv.DictWriter(out, fieldnames=('code','interpretation','pixels',
                       'percent_grid','percent_observed','approx_area_ha','area_method'))
            writer.writeheader()
            for row in document['statistics']['rows']:
                writer.writerow({'code':row['code'], 'interpretation':spreadsheet_safe(row['label']),
                    'pixels':row['pixels'], 'percent_grid':row['percent_of_grid'],
                    'percent_observed':row['percent_of_observed'] if row['percent_of_observed'] is not None else '',
                    'approx_area_ha':row['area_ha_approx'] if row['area_ha_approx'] is not None else '',
                    'area_method':document['statistics']['area_method']})
        (stage / REPORT_FILES[1]).write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding='utf-8')
        pdf = stage / REPORT_FILES[2]
        if pdf_writer is None:
            # Fixed-layout, vector A4 report: not HTML-to-PDF. The PDF presents
            # reviewable screening findings; full validation state and exact
            # scientific/provenance data remain in the companion JSON/CSV.
            from .gee_qa_pdf_painter import write_sar_qa_pdf
            write_sar_qa_pdf(document, pdf)
        else:
            pdf_writer(render_sar_qa_html(document), pdf)
        if any(not (stage/name).is_file() or (stage/name).stat().st_size == 0 for name in REPORT_FILES):
            raise RuntimeError('Incomplete SAR QA report; no report folder published.')
        # The output is a new folder. Path.rename is atomic when same filesystem;
        # temp is created under the destination parent for that reason.
        stage.rename(dest)
    return dest
