"""Scoped, theme-aware Ourdo styling for the QGIS dialogs.

The navy/orange values are taken from official Ourdo Tail Curve SVG brand assets.
Do not use QApplication.setStyleSheet: QGIS and other plugins must stay untouched.
"""
from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon, QPalette
from qgis.PyQt.QtWidgets import QApplication, QFormLayout, QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout

BRAND_NAVY = '#15263A'
BRAND_ORANGE = '#F36A36'


def theme_tokens(palette=None):
    """Use the user's current Qt application palette; retain accessible text contrast."""
    palette = palette or QApplication.palette()
    dark = palette.color(QPalette.Window).lightness() < 128
    if dark:
        return {
            'dark': True, 'background': '#111A24', 'surface': '#1B2938',
            'surface_hover': '#263B50', 'text': '#F3F6FA', 'muted': '#AFC0D2',
            'border': '#40556B', 'disabled': '#6C7B8A', 'success': '#73D5A7',
            'error': '#FF9494',
        }
    return {
        'dark': False, 'background': '#F6F8FB', 'surface': '#FFFFFF',
        'surface_hover': '#EAF0F6', 'text': BRAND_NAVY, 'muted': '#486079',
        'border': '#B8C9D7', 'disabled': '#687C90', 'success': '#146746',
        'error': '#A52D21',
    }


def style_ourdo_dialog(dialog):
    """Style only a plugin-owned QDialog and its descendants, not the host app."""
    t = theme_tokens()
    dialog.setObjectName('ourdoThemedDialog')
    # Qt style rules are deliberately scoped. Critical QGIS child widgets remain
    # native controls, with legible text on both macOS appearance modes.
    dialog.setStyleSheet('''
        QDialog#ourdoThemedDialog {{
            background: {background}; color: {text};
        }}
        QDialog#ourdoThemedDialog QLabel {{ color: {text}; }}
        QDialog#ourdoThemedDialog QLineEdit,
        QDialog#ourdoThemedDialog QComboBox,
        QDialog#ourdoThemedDialog QDateEdit,
        QDialog#ourdoThemedDialog QSpinBox,
        QDialog#ourdoThemedDialog QDoubleSpinBox {{
            background-color: {surface}; color: {text};
            border: 1px solid {border}; border-radius: 5px;
            padding: 5px 7px; selection-background-color: {orange};
            selection-color: {navy};
        }}
        QDialog#ourdoThemedDialog QComboBox QAbstractItemView {{
            color: {text}; background-color: {surface};
            selection-color: {navy}; selection-background-color: {orange};
        }}
        QDialog#ourdoThemedDialog QPushButton {{
            background-color: {surface}; color: {text};
            border: 1px solid {border}; border-radius: 6px;
            padding: 7px 12px; min-height: 22px;
        }}
        QDialog#ourdoThemedDialog QPushButton:hover {{
            background-color: {surface_hover}; border-color: {orange};
        }}
        QDialog#ourdoThemedDialog QPushButton:focus {{ border-color: {orange}; }}
        QDialog#ourdoThemedDialog QPushButton[ourdoRole="primary"] {{
            background-color: {orange}; color: {navy};
            border: 1px solid {orange}; font-weight: 700;
        }}
        QDialog#ourdoThemedDialog QPushButton[ourdoRole="primary"]:hover {{
            background-color: #FF8655; color: {navy};
        }}
        QDialog#ourdoThemedDialog QPushButton[ourdoRole="workflow"] {{
            text-align: left; padding-left: 17px;
            border-left: 4px solid {orange}; font-weight: 600;
            min-height: 33px;
        }}
        QDialog#ourdoThemedDialog QPushButton:disabled {{
            color: {disabled}; background-color: {surface};
            border-color: {border}; font-weight: 400;
        }}
        QDialog#ourdoThemedDialog QGroupBox {{
            color: {text}; border: 1px solid {border};
            border-radius: 6px; margin-top: 8px; padding-top: 10px;
        }}
    '''.format(**t, orange=BRAND_ORANGE, navy=BRAND_NAVY))
    return t


def mark_ourdo_button(button, role='primary'):
    button.setProperty('ourdoRole', role)
    # Qt may have polished buttons before the role property was assigned.
    button.style().unpolish(button)
    button.style().polish(button)
    button.update()
    return button


def add_ourdo_header(layout, parent, section, subtitle=''):
    """Small actual-logo banner, not a replacement for QGIS native controls."""
    header = QFrame(parent)
    header.setObjectName('ourdoBrandHeader')
    # A header embedded inside a QScrollArea must not absorb vertical space.
    header.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    header.setMaximumHeight(82)
    header.setStyleSheet('''
        QFrame#ourdoBrandHeader { background-color: #15263A;
            border-left: 4px solid #F36A36; border-radius: 8px; }
        QFrame#ourdoBrandHeader QLabel { color: white; background: transparent; }
    ''')
    row = QHBoxLayout(header)
    row.setContentsMargins(10, 7, 10, 7)
    row.setSpacing(9)
    logo = QLabel(header)
    asset = Path(__file__).resolve().parent / 'assets' / 'ourdo_wordmark_white_on_navy.svg'
    # This is the exact approved Tail Curve wordmark; render it large enough
    # for the orange tail beneath the last O to remain recognisable in QGIS.
    pixmap = QIcon(str(asset)).pixmap(124, 45) if asset.is_file() else None
    logo.setAccessibleName('Ourdo Indonesia Tail Curve wordmark')
    if pixmap is not None and not pixmap.isNull():
        logo.setPixmap(pixmap)
    else:
        logo.setText('OURDO')
        logo.setStyleSheet('font-size:17px; font-weight:bold; color:white;')
    row.addWidget(logo)
    col = QVBoxLayout()
    col.setSpacing(1)
    title = QLabel(section, header)
    title.setStyleSheet('font-size:12px; font-weight:700; color:white;')
    col.addWidget(title)
    if subtitle:
        hint = QLabel(subtitle, header)
        hint.setWordWrap(True)
        hint.setStyleSheet('font-size:10px; color:#DCE7F2;')
        col.addWidget(hint)
    row.addLayout(col, 1)
    layout.addWidget(header, 0)
    return header


def compact_dock_form(form):
    """Use vertical label/field rows when a legacy form is embedded in a narrow dock.

    Do not change QGIS-native combo input behavior. Only the arrangement changes.
    """
    form.setRowWrapPolicy(QFormLayout.WrapAllRows)
    form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
    form.setLabelAlignment(Qt.AlignLeft)
    form.setVerticalSpacing(6)
    form.setHorizontalSpacing(4)
    return form
