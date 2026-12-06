"""Native Qt vector PDF renderer for Ourdo Nereus SAR QA.

The output deliberately does not depend on ReportLab, Chromium, web fonts,
HTML/CSS layout or network calls. QGIS's own Qt printer writes the PDF.
"""
from pathlib import Path

from .gee_qa_pdf_layout import WIDTH, HEIGHT, build_sar_qa_pdf_pages


def write_sar_qa_pdf(document, path):
    """Render a consistent A4 vector report on QGIS's main UI thread."""
    from qgis.PyQt.QtCore import QPointF, QRectF, Qt
    from qgis.PyQt.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen
    from qgis.PyQt.QtPrintSupport import QPrinter
    from qgis.PyQt.QtSvg import QSvgRenderer

    logo_path = Path(__file__).resolve().parent / 'assets' / 'ourdo_wordmark_white_on_navy.svg'
    if not logo_path.is_file():
        raise RuntimeError('Official Ourdo wordmark asset missing; cannot export branded PDF.')
    logo = QSvgRenderer(str(logo_path))
    if not logo.isValid():
        raise RuntimeError('Official Ourdo wordmark SVG could not be rendered.')
    pages = build_sar_qa_pdf_pages(document)
    printer = QPrinter(QPrinter.HighResolution)
    printer.setOutputFormat(QPrinter.PdfFormat)
    printer.setOutputFileName(str(path))
    printer.setResolution(144)
    printer.setPageSize(QPrinter.A4)
    printer.setFullPage(True)

    painter = QPainter()
    if not painter.begin(printer):
        raise RuntimeError('Qt PDF printer could not open the SAR QA output file.')
    try:
        for number, operations in enumerate(pages):
            if number and not printer.newPage():
                raise RuntimeError('Qt PDF printer could not create the next page.')
            painter.save()
            try:
                # A4 point space (595.276 x 841.89); printer may be 144/300/600dpi.
                # FullPage avoids the driver imposing unpredictable margins.
                painter.scale(printer.width() / WIDTH, printer.height() / HEIGHT)
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setRenderHint(QPainter.TextAntialiasing, True)
                for operation in operations:
                    tag = operation[0]
                    if tag == 'rect':
                        _, x, y, w, h, color = operation
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(color))
                        painter.drawRect(QRectF(x, y, w, h))
                    elif tag == 'line':
                        _, x1, y1, x2, y2, color, thickness = operation
                        pen = QPen(QColor(color))
                        pen.setWidthF(thickness)
                        painter.setPen(pen)
                        painter.setBrush(Qt.NoBrush)
                        painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))
                    elif tag == 'logo':
                        _, x, y, w, h = operation
                        logo.render(painter, QRectF(x, y, w, h))
                    elif tag == 'text':
                        _, value, x, y, size, color, bold, max_width, align, family = operation
                        font = QFont('Georgia' if family == 'serif' else 'Arial')
                        font.setPixelSize(max(1, int(round(size))))
                        font.setBold(bold)
                        # Pixel-sized logical fonts are transformed once by painter.scale.
                        # Real metrics prevent long task IDs and filenames
                        # from escaping their designed columns.
                        advance = QFontMetricsF(font).horizontalAdvance(value)
                        if max_width and advance > max_width:
                            font.setPixelSize(max(5, int(round(size * max_width / advance))))
                            advance = QFontMetricsF(font).horizontalAdvance(value)
                        painter.setPen(QColor(color))
                        painter.setFont(font)
                        painter.setBrush(Qt.NoBrush)
                        painter.drawText(QPointF(x - advance if align == 'right' else x, y), value)
                    else:
                        raise ValueError('Unknown PDF drawing primitive: {}'.format(tag))
            finally:
                painter.restore()
    finally:
        painter.end()
