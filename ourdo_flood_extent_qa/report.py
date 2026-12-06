"""Branded QGIS evidence PDF and machine-readable exports.

QGIS/Qt imports stay inside PDF rendering so report content and security tests
can run in headless Python without a QGIS desktop. The map is an overview of
the classified/filtered raster, NOT a basemap or validated flood observation.
"""
import csv
import html
import json
from pathlib import Path

from .validation import spreadsheet_safe

CSV_FIELDS = ("asset_id", "asset_name", "geometry_type", "overlap_area_ha", "overlap_length_m")
MAP_RESOURCE = "ourdo-flood-preview"


def _public_filename(value):
    """Strip Unix/Windows directories from user-supplied acquisition paths."""
    return str(value or 'Not provided').replace('\\', '/').rsplit('/', 1)[-1]


def copernicus_attribution(provenance):
    """Attribution for modified GFM data; year comes from sensing timestamp."""
    if not provenance:
        return ''
    observation = provenance.get('observation_utc', '')
    year = str(observation)[:4]
    if len(year) != 4 or not year.isdigit() or not (1990 <= int(year) <= 2100):
        raise ValueError('GFM sensing year missing; cannot publish an attributed report.')
    return 'Contains modified Copernicus Emergency Management Service information ' + year


def _esc(value):
    return html.escape(str(value) if value is not None else "Not provided", quote=True)


def _row(label, value, shaded=False):
    background = "#F1F5F8" if shaded else "#FFFFFF"
    return ('<tr bgcolor="' + background + '"><td width="35%" '
            'style="padding:7px;color:#15263A;font-weight:bold;">' +
            _esc(label) + '</td><td style="padding:7px;color:#263C50;">' +
            _esc(value) + '</td></tr>')


def _section(title):
    return '<h2 style="color:#15263A;font-size:13pt;margin:13px 0 6px 0;">' + _esc(title) + '</h2>'


def _metric(title, value):
    return ('<td width="25%" bgcolor="#F1F5F8" style="padding:11px;">'
            '<font color="#627387" size="2">' + _esc(title) + '</font><br/>'
            '<font color="#15263A" size="5"><b>' + _esc(value) + '</b></font></td>')


def render_report_html(metadata, map_dimensions=None):
    """Readable report; all raw technical fields remain in evidence.json."""
    local = metadata.get('local_sar_provenance') or {}
    acquisition = local.get('acquisition') or {}
    gfm = metadata.get('gfm_provenance') or {}
    gee = metadata.get('gee_provenance') or {}
    source_notice = copernicus_attribution(gfm)
    source_kind = acquisition.get('data_kind', '')
    synthetic = source_kind == 'synthetic_qa_fixture'
    pixels = metadata.get('flood_pixels_after_masks', 0)
    polygon_count = metadata.get('polygon_count', 0)
    area = metadata.get('total_polygon_area_ha', 0)
    no_data = metadata.get('nodata_pixels', 0)
    coverage = metadata.get('gee_coverage_preflight') or {}
    observed_fraction = (str(round(100 * int(metadata['valid_pixels']) / int(metadata['pixels_in_aoi']), 2)) + '%'
                         if metadata.get('pixels_in_aoi') else 'Not measured')
    coverage_label = (str(coverage.get('overlap_pct')) + '% (120 m estimate)'
                      if coverage.get('overlap_pct') is not None else 'Not measured')
    assets_assessed = bool(metadata.get('asset_layer'))
    no_observations = metadata.get('coverage_status') == 'NO_OBSERVATIONS'
    asset_text = ('Not assessable - no observed eligible pixels' if no_observations else
                  str(metadata.get('exposed_asset_count', 0)) + ' intersecting'
                  if assets_assessed else 'Not assessed - no asset layer')
    if synthetic:
        observation = ('SYNTHETIC QA FIXTURE. Dates and orbit are fictional test metadata. '
                       'These files are not real Sentinel-1 satellite observations.')
    elif local:
        observation = ('Local SAR candidate flood classification. Acquisition metadata is '
                       'analyst-entered, not independently verified against a satellite product.')
    elif gfm:
        observation = 'Copernicus GFM pre-classified product. Confirm official item and coverage.'
    elif gee:
        observation = 'Earth Engine export. Confirm cloud task, source scenes and provenance.'
    else:
        observation = 'Operator-provided classified raster; check class legend and origin.'

    header = (
        '<table width="100%" bgcolor="#15263A" cellspacing="0" cellpadding="11">'
        '<tr><td><font color="#FFFFFF" size="5"><b>OURDO | Flood Extent Evidence</b></font><br/>'
        '<font color="#DDE9F2" size="2">Screening report / spatial QA</font></td>'
        '<td align="right"><font color="#FFFFFF" size="2">OURDO INDONESIA</font></td></tr></table>'
        '<table width="100%" bgcolor="#FFF1E9" cellspacing="0" cellpadding="8"><tr><td>'
        '<font color="#A23A16"><b>Candidate mapping - independent validation required (not a flood warning)</b></font>'
        '</td></tr></table>'
    )
    summary = (
        _section('Screening summary') +
        '<table width="100%" cellspacing="5" cellpadding="0"><tr>' +
        _metric('Flood polygons', polygon_count) +
        _metric('Potential flood pixels', pixels) +
        _metric('Polygon area (ha)', format(float(area), '.4f')) +
        _metric('NoData pixels', no_data) +
        '</tr></table>' +
        '<p style="font-size:9pt;color:#4B6176;">' + _esc(observation) + '</p>' +
        '<p><b>Result interpretation:</b> ' +
        _esc('No eligible observations; the area was not assessed. No flood/no-flood conclusion can be made.'
             if no_observations else
             'No flood candidates in the observed eligible area; excluded and missing pixels remain unknown.'
             if metadata.get('result_status') == 'NO_CANDIDATES' else
             'Potential flood polygons require independent verification; unobserved or excluded areas remain unknown.') + '</p>' +
        '<table width="100%" cellspacing="0" cellpadding="4">' +
        _row('Source / method', metadata.get('source_entered_by_user'), True) +
        _row('Acquisition / event date', metadata.get('event_date_entered_by_user')) +
        _row('Raster / CRS', str(metadata.get('input_raster_filename', '')) +
             ' / ' + str(metadata.get('crs', '')), True) +
        _row('Valid input-raster pixels (pixel ratio)', observed_fraction) +
        _row('Coverage status', metadata.get('coverage_status', 'Not measured')) +
        _row('Shared Before/After area', coverage_label) +
        _row('Asset intersection', asset_text) +
        _row('Permanent water exclusion',
             'Applied' if metadata.get('water_mask_filename') else 'Not applied', True) +
        _row('AOI selection', metadata.get('aoi_layer') or 'Full input mask') +
        '</table>' +
        ('<p><b>Data attribution:</b> ' + _esc(source_notice) + '</p>' if source_notice else '')
    )
    extent = metadata.get('map_extent') or {}
    extent_label = ''
    if extent:
        try:
            extent_label = ('Extent (' + str(metadata.get('crs', 'native CRS')) + '): ' +
                ', '.join(str(round(float(extent[k]), 2)) for k in ('min_x', 'min_y', 'max_x', 'max_y')))
        except (ValueError, TypeError, KeyError):
            extent_label = 'Native raster extent - consult input GeoTIFF for coordinates'
    if map_dimensions:
        w, h = map_dimensions
        map_view = ('<p align="center"><img src="' + MAP_RESOURCE + '" width="' +
                    str(int(w)) + '" height="' + str(int(h)) + '" /></p>')
    else:
        map_view = '<p>No raster preview supplied; inspect flood_extent.gpkg in QGIS.</p>'
    map_section = (
        _section('Classified raster overview') +
        map_view +
        '<table width="100%" cellspacing="0" cellpadding="4"><tr>'
        '<td width="33%"><table cellspacing="0" cellpadding="3"><tr>'
        '<td bgcolor="#F36A36" width="14">&nbsp;</td>'
        '<td>Candidate flood (class 1)</td></tr></table></td>'
        '<td width="33%"><table cellspacing="0" cellpadding="3"><tr>'
        '<td bgcolor="#8B9BAD" width="14">&nbsp;</td>'
        '<td>Flood not detected (eligible pixels)</td></tr></table></td>'
        '<td width="34%"><table cellspacing="0" cellpadding="3"><tr>'
        '<td bgcolor="#D6DEE6" width="14">&nbsp;</td>'
        '<td>NoData / excluded</td></tr></table></td>'
        '</tr></table>' +
        '<p style="font-size:8pt;color:#51687D;">Raster-grid thumbnail only; '
        'may be downsampled for display. Not a basemap, survey, flood depth '
        'or authoritative polygon boundary. Consult GeoPackage for geometry. ' +
        _esc(extent_label) + '</p>'
    )
    technical_rows = [
        ('Method', metadata.get('analysis_method')),
        ('Result status', metadata.get('result_status')),
        ('Scientific validation', metadata.get('report_status', 'UNVERIFIED')),
        ('GEE observed-coverage preflight',
         metadata.get('gee_coverage_preflight') or 'Not measured / not supplied'),
        ('Polygon Count', polygon_count),
        ('Input classes', metadata.get('observed_class_values')),
        ('Class used as flood', metadata.get('flood_class_value')),
        ('Valid pixels / pixels in AOI',
         str(metadata.get('valid_pixels', '?')) + ' / ' + str(metadata.get('pixels_in_aoi', '?'))),
        ('Rejected polygons', metadata.get('rejected_polygons', 0)),
        ('Generated UTC', metadata.get('generated_utc')),
        ('Input SHA-256', metadata.get('input_raster_sha256')),
    ]
    if local:
        technical_rows.extend([
            ('Data category', 'Synthetic QA fixture' if synthetic else 'Analyst-supplied local SAR'),
            ('Before / after', str(acquisition.get('before_date', '?')) + ' / ' +
             str(acquisition.get('after_date', '?'))),
            ('Polarization / pass', str(acquisition.get('polarization', '?')) +
             ' / ' + str(acquisition.get('pass', '?'))),
            ('Relative orbit', acquisition.get('relative_orbit')),
            ('Backscatter units / change threshold',
             str(local.get('units', '?')) + ' / ' + str(local.get('threshold_db', '?')) + ' dB'),
            ('Minimum connected pixels', local.get('min_connected_pixels')),
            ('Source files', _public_filename(local.get('before_file', '?')) + ' / ' +
             _public_filename(local.get('after_file', '?'))),
        ])
    if gfm:
        technical_rows.append(('GFM source ID', gfm.get('item_id', 'See evidence.json')))
    if gee:
        technical_rows.append(('GEE task ID', gee.get('task_id', 'See evidence.json')))
    details = '<p style="page-break-before:always"></p>' + _section('Methods and traceability') + (
        '<table width="100%" cellspacing="0" cellpadding="4">' +
        ''.join(_row(label, value, i % 2 == 0)
                for i, (label, value) in enumerate(technical_rows)) + '</table>')
    limitations = ''.join('<li style="padding-bottom:3px;">' + _esc(item) + '</li>'
                          for item in metadata.get('limitations', []))
    limitations_section = (
        _section('Interpretation, limitations and next checks') +
        '<ul style="font-size:8pt;color:#31465B;">' + limitations + '</ul>' +
        '<p style="font-size:9pt;color:#51687D;">Detailed machine-readable '
        'metadata and full provenance remain in evidence.json. '
        'Before operational use: independently verify acquisitions, reference flood '
        'observations, coverage and accuracy.</p>'
    )
    return ('<html><head><meta charset="utf-8"></head><body '
            'style="font-family:Arial,Helvetica,sans-serif;font-size:9pt;color:#15263A;">' +
            header + summary + map_section + details + limitations_section + '</body></html>')


def build_preview_image(mask, valid):
    """Prepare a bounded Qt raster preview from already-filtered classifications.

    Colors represent the actual output selection; sampling is explicitly
    non-authoritative. No external map services, base maps, or credentials.
    """
    import numpy as np
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtGui import QImage

    flood = np.asarray(mask, dtype=bool)
    observed = np.asarray(valid, dtype=bool)
    if flood.ndim != 2 or observed.shape != flood.shape or not flood.size:
        raise ValueError("Raster preview must use aligned nonempty 2D arrays")
    rows, cols = flood.shape
    stride = max(1, (max(rows, cols) + 479) // 480)
    flood_small = flood[::stride, ::stride]
    observed_small = observed[::stride, ::stride]
    rgb = np.empty(flood_small.shape + (3,), dtype=np.uint8)
    rgb[:] = (214, 222, 230)  # nodata / excluded
    rgb[observed_small] = (139, 155, 173)  # valid non-flood
    rgb[flood_small] = (243, 106, 54)  # actual selected flood pixels
    height, width = flood_small.shape
    image_data = rgb.tobytes()
    image = QImage(image_data, width, height, width * 3, QImage.Format_RGB888).copy()
    return image.scaled(470, 265, Qt.KeepAspectRatio, Qt.FastTransformation)


# Consistent one-row summary for professional GIS handover, independent of
# the map renderer. No invented confidence/accuracy score is ever supplied.
SUMMARY_FIELDS = (
    'run_generated_utc', 'result_status', 'coverage_status', 'scientific_validation', 'source_method',
    'observation_date', 'area_layer', 'crs', 'pixels_in_aoi', 'observed_pixels',
    'observed_percent', 'nodata_pixels', 'nodata_percent', 'candidate_pixels',
    'candidate_polygons', 'candidate_polygon_area_ha', 'exposed_assets',
    'gee_preflight_overlap_percent', 'gee_preflight_method',
)


def build_summary_row(metadata):
    observed = metadata.get('valid_pixels')
    total = metadata.get('pixels_in_aoi')
    observed_pct = (round(100 * int(observed) / int(total), 2)
                    if observed is not None and total and int(total) > 0 else '')
    coverage = metadata.get('gee_coverage_preflight') or {}
    return {
        'run_generated_utc': metadata.get('generated_utc', ''),
        'result_status': metadata.get('result_status', 'UNREVIEWED'),
        'coverage_status': metadata.get('coverage_status', 'NOT_MEASURED'),
        'scientific_validation': metadata.get('report_status', 'UNVERIFIED'),
        'source_method': metadata.get('source_entered_by_user', ''),
        'observation_date': metadata.get('event_date_entered_by_user', ''),
        'area_layer': metadata.get('aoi_layer') or 'Full input mask',
        'crs': metadata.get('crs', ''),
        'pixels_in_aoi': total if total is not None else '',
        'observed_pixels': observed if observed is not None else '',
        'observed_percent': observed_pct,
        'nodata_pixels': metadata.get('nodata_pixels', ''),
        'nodata_percent': metadata.get('nodata_percent', ''),
        'candidate_pixels': metadata.get('flood_pixels_after_masks', ''),
        'candidate_polygons': metadata.get('polygon_count', ''),
        'candidate_polygon_area_ha': metadata.get('total_polygon_area_ha', ''),
        'exposed_assets': (metadata.get('exposed_asset_count', '') if metadata.get('asset_layer') else 'NOT_ASSESSED'),
        'gee_preflight_overlap_percent': coverage.get('overlap_pct', 'NOT_MEASURED'),
        'gee_preflight_method': coverage.get('method', 'NOT_MEASURED'),
    }


def write_reports(directory, metadata, exposures, *, preview=None):
    """Publish the same 4 outputs; raster overview exists only inside the PDF."""
    from qgis.PyQt.QtCore import QUrl
    from qgis.PyQt.QtGui import QTextDocument
    from qgis.PyQt.QtPrintSupport import QPrinter

    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    (root / "evidence.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    with (root / "analysis_summary.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        writer.writerow({key: spreadsheet_safe(value)
                         for key, value in build_summary_row(metadata).items()})
    (root / 'QUALITY_README.txt').write_text(
        'OURDO FLOOD EXTENT QA — PRELIMINARY ANALYSIS\n'
        'Status: ' + str(metadata.get('result_status', 'UNREVIEWED')) + '\n'
        'Scientific validation: independent review pending\n'
        'Candidate flood is NOT proof of actual flooding; absence of candidates\n'
        'is NOT proof of safety. The raster is not flood depth or a warning.\n'
        'Use flood_extent.gpkg for candidate geometry and area_ha,\n'
        'analysis_summary.csv for observed/NoData counts and preliminary coverage,\n'
        'evidence.json for complete provenance and algorithm limitations.\n'
        'The report thumbnail is not a georeferenced flood map.\n'
        'Class 0 is a non-candidate only where observation is valid; 255 means\n'
        'excluded/unobserved and MUST NOT imply dry or safe land.\n'
        'Review both scenes, their AOI coverage, and independent event data.\n'
        + (copernicus_attribution(metadata.get('gfm_provenance')) + '\n'
           if metadata.get('gfm_provenance') else ''),
        encoding='utf-8')
    with (root / "asset_exposure.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in exposures:
            writer.writerow({key: spreadsheet_safe(row.get(key, "")) for key in CSV_FIELDS})

    printer = QPrinter(QPrinter.HighResolution)
    printer.setOutputFormat(QPrinter.PdfFormat)
    printer.setOutputFileName(str(root / "evidence.pdf"))
    document = QTextDocument()
    dimensions = None
    if preview is not None:
        image = build_preview_image(preview[0], preview[1])
        document.addResource(QTextDocument.ImageResource, QUrl(MAP_RESOURCE), image)
        dimensions = (image.width(), image.height())
    document.setHtml(render_report_html(metadata, map_dimensions=dimensions))
    document.print_(printer)
    target = root / "evidence.pdf"
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("PDF generation did not produce a valid non-empty file")
