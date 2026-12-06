"""Ourdo Nereus SAR QA PDF layout, independent of QGIS/Qt.

The returned vector drawing operations are shared between production Qt painting
and a headless report preview. No scientific data or provenance is changed.
Coordinates are A4 points, origin top-left. Values come only from QA statistics.
"""
from datetime import datetime, timezone
import math
import re

WIDTH, HEIGHT = 595.276, 841.89
NAVY = '#15263A'
INK = '#1A2D43'
MUTED = '#587087'
ORANGE = '#F36A36'
LINE = '#DDE5EB'
PALE = '#F2F5F7'


def _clean(value):
    """Plain text (not HTML); limit only unexpected control characters."""
    return re.sub(r'[\x00-\x1f\x7f]', ' ', str(value if value is not None else 'Not supplied')).strip()


def _pct(value):
    try:
        n = float(value)
        return '{:.2f}%'.format(n) if math.isfinite(n) else 'Not measured'
    except (ValueError, TypeError):
        return 'Not measured'


def _number(value):
    return '{:,}'.format(int(value))


def _area(value):
    try:
        n = float(value)
        return '{:,.1f} ha'.format(n) if math.isfinite(n) else 'Not measured'
    except (ValueError, TypeError):
        return 'Not measured'


def _wrapped(text, width, size=9, bold=False):
    """Conservative width estimator: never silently truncate long identifiers."""
    value = _clean(text)
    # Rather than Qt-dependent font metrics, use conservative character widths.
    # The painter subsequently fits each individual line to the exact width.
    capacity = max(8, int(width / (size * (0.59 if bold else 0.56))))
    words = value.split(' ')
    lines, current = [], ''
    for word in words:
        if not word:
            continue
        while len(word) > capacity:
            if current:
                lines.append(current)
                current = ''
            lines.append(word[:capacity])
            word = word[capacity:]
        if not word:
            continue
        trial = (current + ' ' + word).strip()
        if len(trial) <= capacity:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or ['']


def build_sar_qa_pdf_pages(document, *, date=None):
    """Build one executive summary and one-or-more technical appendix pages.

    Data sources are the original prepare_sar_qa_report() document. A non-zero
    candidate fraction is classified as a *screening candidate* only; raster
    percentages are not interpreted as percentages of an AOI or a regency.
    """
    st = document['statistics']
    rows = st['rows']
    by_code = {int(r['code']): r for r in rows}
    candidate = by_code.get(1, {'pixels': 0, 'percent_of_grid': 0, 'area_ha_approx': None})
    cells = int(st['grid_pixels'])
    observed = int(st['observed_grid_pixels'])
    if cells <= 0 or observed < 0 or observed > cells:
        raise ValueError('Invalid QA raster grid counts for PDF report.')
    if sum(int(r['pixels']) for r in rows) != cells:
        raise ValueError('QA class totals must equal the exported raster grid.')
    now = date or datetime.now(timezone.utc).strftime('%d %B %Y')
    pages = []

    def new_page():
        page = []
        pages.append(page)
        return page

    p = new_page()

    def rect(p, x, y, w, h, color):
        p.append(('rect', float(x), float(y), float(w), float(h), color))

    def line(p, x1, y1, x2, y2, color=LINE, width=0.8):
        p.append(('line', float(x1), float(y1), float(x2), float(y2), color, float(width)))

    def txt(p, text, x, y, *, size=9, color=INK, bold=False, width=None,
            align='left', family='sans'):
        p.append(('text', _clean(text), float(x), float(y), float(size), color,
                  bool(bold), float(width) if width else 0, align, family))

    def para(p, text, x, y, width, *, size=9.1, leading=14.5, color=INK, bold=False):
        for fragment in _wrapped(text, width, size=size, bold=bold):
            txt(p, fragment, x, y, size=size, color=color, bold=bold, width=width)
            y += leading
        return y

    def footer(p):
        line(p, 48, 809, 547, 809)
        txt(p, 'OURDO NEREUS / SAR QUALITY REPORT · OURDO INDONESIA', 48, 824, size=7.5, color=MUTED, width=400)

    # PAGE 1. One useful summary. No development-status banners.
    rect(p, 0, 0, WIDTH, 88, NAVY)
    p.append(('logo', 48.0, 21.0, 149.0, 49.0))
    line(p, 213, 20, 213, 68, '#6C7C8B', 0.6)
    txt(p, 'NEREUS', 231, 41, size=18, color='#FFFFFF', bold=True)
    txt(p, 'SAR observation quality assessment', 231, 62, size=9, color='#D7E3EC')
    txt(p, 'by Ourdo Indonesia', 231, 79, size=7.5, color='#B5C6D5')
    rect(p, 0, 88, WIDTH, 3, ORANGE)
    txt(p, 'TECHNICAL ASSESSMENT   /   SENTINEL-1 SAR', 48, 125,
        size=8, color=MUTED, bold=True)
    txt(p, 'SAR observation', 48, 173, size=25, color=NAVY, bold=True)
    txt(p, 'quality review', 48, 209, size=25, color=NAVY, bold=True)
    txt(p, '{}   ·   Radar-based inundation screening'.format(now), 48, 240,
        size=9, color=MUTED)
    line(p, 48, 263, 547, 263)
    txt(p, 'KEY FINDING   /   RASTER-BASED SCREENING', 48, 289,
        size=7.8, color=MUTED, bold=True)
    txt(p, _pct(candidate['percent_of_grid']), 48, 355,
        size=44, color=ORANGE, bold=True)
    txt(p, 'of raster cells classified as', 48, 380, size=10, color=INK)
    txt(p, 'candidate inundation', 48, 397, size=10, color=NAVY, bold=True)
    line(p, 290, 298, 290, 411)
    txt(p, _number(candidate['pixels']), 318, 332, size=22, color=NAVY, bold=True)
    txt(p, 'candidate pixels', 318, 350, size=9, color=MUTED)
    txt(p, _area(candidate.get('area_ha_approx')), 318, 393, size=20, color=NAVY, bold=True)
    txt(p, 'approximate class area', 318, 409, size=9, color=MUTED)
    line(p, 48, 430, 547, 430)
    txt(p, 'Assessment summary', 48, 455, size=12, color=NAVY, bold=True)
    if observed == 0:
        finding = ('The exported radar QA raster contains no eligible observed cells. '
                   'No flood or no-flood conclusion can be drawn from this screening.')
    elif int(candidate['pixels']) == 0:
        finding = ('No candidate inundation pixels were detected within the eligible '
                   'observed grid. This does not establish that the study area is dry.')
    else:
        finding = ('Radar screening flagged {} candidate pixels, representing {} of '
                   'the exported raster grid. These are screening classes, not '
                   'confirmed flooded land or the share of an administrative area.').format(
                       _number(candidate['pixels']), _pct(candidate['percent_of_grid']))
    para(p, finding, 48, 476, 495, size=9.2, leading=15.0)
    line(p, 48, 525, 547, 525)
    txt(p, 'Classification profile', 48, 550, size=12, color=NAVY, bold=True)
    txt(p, 'Percentage of exported raster grid', 48, 569, size=8.3, color=MUTED)
    txt(p, 'PIXELS', 547, 569, size=7.5, color=MUTED, bold=True, align='right')
    categories = {
        0: ('Observed, no candidate', NAVY),
        1: ('Candidate inundation', ORANGE),
        2: ('Historical reference water', '#8FAFC6'),
        3: ('Excluded by slope', '#B5C5CF'),
        4: ('DEM unavailable / not assessed', '#A78CB9'),
        5: ('Excluded / unresolved', '#CC7E99'),
        -32768: ('NoData / outside coverage', '#C4CDD5'),
    }
    order = [0, 2, 1, 3, 4, 5, -32768]
    for i, code in enumerate(order):
        row = by_code.get(code, {'pixels': 0, 'percent_of_grid': 0})
        name, color = categories[code]
        y = 580 + i * 31
        txt(p, name, 48, y, size=8.7, color=NAVY, bold=code == 1, width=265)
        txt(p, _pct(row['percent_of_grid']), 386, y, size=8.5,
            color=NAVY, align='right', bold=True)
        txt(p, _number(row['pixels']), 547, y, size=8.5,
            color=NAVY, align='right')
        rect(p, 48, y + 7, 246, 3.0, '#E8ECF0')
        frac = max(0., min(100., float(row['percent_of_grid']))) / 100
        if frac:
            rect(p, 48, y + 7, max(0.55, 246*frac), 3.0, color)
    txt(p, 'Data scope: {:,} raster cells  ·  {} observed  ·  {} NoData'.format(
        cells, _pct(st['observed_grid_percent']), _pct(st['nodata_grid_percent'])),
        48, 795, size=8, color=MUTED)

    # PAGE 2 onward. Technical record with original task IDs and SHA.
    p = new_page()
    rect(p, 0, 0, WIDTH, 3, ORANGE)
    txt(p, 'TECHNICAL RECORD', 48, 57, size=8, color=MUTED, bold=True)
    txt(p, 'Method, provenance', 48, 95, size=23, color=NAVY, bold=True)
    txt(p, '& interpretation notes', 48, 126, size=23, color=NAVY, bold=True)
    line(p, 48, 151, 547, 151)
    txt(p, '01  /  BASIS OF ASSESSMENT', 48, 174, size=7.8, color=MUTED, bold=True)
    para(p, 'Values are derived from a four-band Sentinel-1 SAR diagnostic raster: '
            'Before, After and Change (centi-dB), plus a categorical QA class band. '
            'Class proportions use the exported raster grid as denominator.',
         48, 194, 485, size=9, leading=14.2)
    line(p, 48, 247, 547, 247)
    txt(p, '02  /  COVERAGE & METHODS', 48, 268, size=7.8, color=MUTED, bold=True)

    def kv(p, y, label, value, *, font_size=8.4, rule=True):
        txt(p, label, 48, y, size=font_size, color=MUTED, bold=True, width=165)
        lines = _wrapped(value, 315, font_size)
        for j, fragment in enumerate(lines):
            txt(p, fragment, 215, y + j * 13.7, size=font_size, color=INK, width=330)
        height = max(28., len(lines)*13.7 + 10)
        if rule:
            line(p, 48, y + height - 8, 547, y + height - 8, color='#E6EBEF', width=.55)
        return y + height

    y = 292
    y = kv(p, y, 'Raster grid', '{:,} pixels'.format(cells))
    y = kv(p, y, 'Observed pixels', '{:,} ({} of grid)'.format(
        observed, _pct(st['observed_grid_percent'])))
    overlap = document.get('coverage_preflight') or {}
    observed_preflight = overlap.get('overlap_pct') if isinstance(overlap, dict) else None
    y = kv(p, y, 'Preflight overlap',
           '{} · coarse Before/After estimate'.format(_pct(observed_preflight)))
    y = kv(p, y, 'Approximate area', _clean(st['area_method']).replace('_', ' ').title())
    y = kv(p, y, 'Reference water', 'Historical JRC reference water excluded')
    line(p, 48, y+8, 547, y+8)
    y += 30
    txt(p, '03  /  SOURCE TRACEABILITY', 48, y, size=7.8, color=MUTED, bold=True)
    y += 23
    fields = [
        ('Source file', document['raster_file']),
        ('QA task', document['task_id']),
        ('Parent task', document['parent_flood_task_id']),
        ('Linkage', {
            'SIDECAR_VERIFIED': 'Sidecar source record matched',
            'HISTORY_ONLY_UNVERIFIED': 'History reference only (no parent ID in source)',
        }.get(document['parent_linkage'], document['parent_linkage'].replace('_', ' ').title())),
        ('Cloud project', document.get('cloud_project') or 'Not supplied'),
        ('SHA-256', document['raster_sha256']),
    ]
    for label, value in fields:
        # Leave space for a 76pt interpretation block and footer.
        lines = _wrapped(value, 315, 8.2)
        needed = max(25., len(lines)*13.2+8)
        if y + needed > 681:
            p = new_page()
            rect(p, 0, 0, WIDTH, 3, ORANGE)
            txt(p, 'TECHNICAL RECORD  /  CONTINUED', 48, 56,
                size=8, color=MUTED, bold=True)
            y = 93
        y = kv(p, y, label, value, font_size=8.2)
    if y + 95 > 784:
        p = new_page()
        rect(p, 0, 0, WIDTH, 3, ORANGE)
        txt(p, 'TECHNICAL RECORD  /  CONTINUED', 48, 56,
            size=8, color=MUTED, bold=True)
        y = 100
    line(p, 48, y+8, 547, y+8)
    y += 30
    txt(p, '04  /  INTERPRETATION GUIDANCE', 48, y, size=7.8,
        color=MUTED, bold=True)
    y += 21
    y = para(p, 'Screening candidates require analyst review and independent '
             'observations. Historical water, excluded terrain, missing DEM and '
             'unresolved exclusions are not flood claims. NoData is not evidence '
             'of dry land; estimated area is '
             'derived from raster cells. This document is not a flood warning, '
             'depth estimate or safety assessment.',
             48, y, 495, size=8.6, leading=13.8)
    if y < 777:
        txt(p, 'Full classification codes and processing metadata remain in companion JSON / CSV.',
            48, min(y+22, 786), size=7.5, color=MUTED)
    for page in pages:
        footer(page)
    for i, page in enumerate(pages):
        txt(page, '{:02d} / {:02d}'.format(i + 1, len(pages)),
            547, 825, size=8, color=NAVY, bold=True, align='right')
    return pages
