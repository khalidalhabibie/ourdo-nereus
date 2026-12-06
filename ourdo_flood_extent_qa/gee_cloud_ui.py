"""Ourdo GEE workflow v0.10.0: explicit AOI -> exact scenes -> analysis -> results.

Network requests use QGIS background tasks. Save/edit operations never change
system Python or silently submit chargeable jobs. QGIS macOS native UAT pending.
"""
from datetime import datetime, timezone
from pathlib import Path
import json

from qgis.PyQt.QtCore import QDate, Qt, QTimer
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QDoubleSpinBox, QFileDialog,
    QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QProgressBar, QSpinBox, QStackedWidget, QVBoxLayout, QWidget, QInputDialog,
    QFrame, QLayout, QToolButton,
)
from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsGeometry, QgsMessageLog, QgsProject, QgsRasterLayer, QgsRectangle,
    QgsTask, QgsVectorLayer, QgsWkbTypes, Qgis,
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand, QgsScrollArea

from .gee_aoi import snapshot_aoi, format_aoi
from .gee_aoi_export import job_aoi_geojson
from .gee_scene_catalog import list_scenes, scene_pair
from .gee_job_history import list_jobs, save_job
from .gee_cloud_processing import (
    submit_flood_job, refresh_flood_job, validate_flood_job, common_relative_orbits, EXPORT_FOLDER,
)
from .gee_local_export import download_local_export, estimate_pixels
from .gee_drive_import import import_completed_export, verify_geotiff, DriveImportError
from .gee_coverage import check_scene_coverage
from .gee_tiled_import import import_tiled_export
from .gee_diagnostics import (submit_diagnostic_job, check_diagnostic_budget, QA_BANDS,
                              QA_METHOD_VERSION, find_blocking_diagnostic)
from .gee_diagnostic_style import add_diagnostics_to_qgis
from .gee_qa_report import prepare_sar_qa_report, publish_sar_qa_report
from .gee_workspace import (save_workspace, load_workspace, save_named_study,
    list_named_studies, load_named_study)
from .flood_presentation import apply_flood_style, result_status
from .gee_results_presentation import history_label, result_summary, result_details, saved_result_label
from .gee_connection import explain_error
from .gee_aoi import aoi_export_plan, MAX_BATCH_BBOX_KM2, MAX_BATCH_PIXELS, MAX_DIRECT_PIXELS, MAX_DIRECT_SIDE
from .gfm_task_state import GfmJobState
from .ourdo_theme import add_ourdo_header, mark_ourdo_button, style_ourdo_dialog, theme_tokens


class _DrawAoiTool(QgsMapToolEmitPoint):
    """One drag on existing QGIS canvas; emit immutable map CRS bbox."""
    def __init__(self, canvas, callback):
        super().__init__(canvas)
        self.canvas = canvas
        self.callback = callback
        self.start = None
        self.band = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        self.band.setColor(QColor(255, 101, 25, 180))
        self.band.setFillColor(QColor(255, 101, 25, 35))
        self.band.setWidth(2)

    def canvasPressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.start = None
            self.callback(None)  # Explicit cancel, restore the dialog.
            return
        if event.button() == Qt.LeftButton:
            self.start = self.toMapCoordinates(event.pos())

    def canvasMoveEvent(self, event):
        if self.start is not None:
            rect = QgsRectangle(self.start, self.toMapCoordinates(event.pos()))
            self.band.setToGeometry(QgsGeometry.fromRect(rect), None)

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self.start is None:
            return
        rect = QgsRectangle(self.start, self.toMapCoordinates(event.pos()))
        self.start = None
        # A single click or zero-size drag must not strand the hidden dialog.
        self.callback(rect if rect.width() > 0 and rect.height() > 0 else None)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.start = None
            self.callback(None)
            event.accept()
            return
        super().keyPressEvent(event)

    def deactivate(self):
        self.band.reset(QgsWkbTypes.PolygonGeometry)
        super().deactivate()


class GeeCloudDialog(QDialog):
    def __init__(self, iface, project, parent=None, on_import=None, dock_host=None):
        super().__init__(parent or iface.mainWindow())
        self.iface, self.project, self.on_import = iface, project, on_import
        self.dock_host = dock_host
        self.profile = QgsApplication.qgisSettingsDirPath()
        self.aoi = None
        self.catalog = []
        self._busy = False
        self._job = None
        self._job_finalizer = None
        self._task = None
        self._map_tool = None
        self._previous_tool = None
        self._map_parent_was_visible = False
        self._history = []
        self._opened_local_paths = set()  # Only show "Map ready" after actual QGIS layer addition.
        self._coverage_result = None
        self._coverage_key = None
        self.setWindowTitle('Ourdo Nereus — Satellite flood analysis')
        style_ourdo_dialog(self)
        self.resize(500 if dock_host else 780, 630)
        self.setMinimumSize(0 if dock_host else 670, 0 if dock_host else 530)
        main = QVBoxLayout(self)
        main.setContentsMargins(8 if dock_host else 18, 10, 8 if dock_host else 18, 10 if dock_host else 14)
        main.setSpacing(12)
        add_ourdo_header(main, self, 'NEREUS', 'Area · Imagery · Results')
        self.steps = QHBoxLayout()
        self.step_buttons = []
        for i, name in enumerate(('Area', 'Imagery', 'Analyze', 'Results') if dock_host else ('1 Area', '2 Imagery', '3 Analyze', '4 Results')):
            button = QPushButton(name)
            button.clicked.connect(lambda _, index=i: self._go(index))
            self.steps.addWidget(button)
            self.step_buttons.append(button)
        main.addLayout(self.steps)
        self.stack = QStackedWidget()
        main.addWidget(self.stack, 1)
        self._build_area()
        self._build_imagery()
        self._build_analyze()
        self._build_results()
        self.message = QLabel('Select an area on the QGIS map to start.')
        self.message.setWordWrap(True)
        main.addWidget(self.message)
        # A live indeterminate indicator for async GEE work. This does not
        # claim percentage completion: Earth Engine provides none for direct
        # downloads, and the worker may spend time on remote requests.
        self.activity = QProgressBar(self)
        self.activity.setRange(0, 0)
        self.activity.setTextVisible(False)
        self.activity.setFixedHeight(7)
        self.activity.setAccessibleName('Earth Engine request in progress')
        self.activity.hide()
        main.addWidget(self.activity)
        self._activity_step = 0
        footer = QHBoxLayout()
        self.back = QPushButton('← Back')
        self.next = mark_ourdo_button(QPushButton('Next →'))
        self.close_button = QPushButton('Close')
        footer.addWidget(self.back)
        footer.addStretch(1)
        footer.addWidget(self.next)
        footer.addWidget(self.close_button)
        main.addLayout(footer)
        self.back.clicked.connect(self._back)
        self.next.clicked.connect(self._next)
        self.close_button.clicked.connect(self.dock_host.hide if self.dock_host else self.close)
        self._timer = QTimer(self)
        self._timer.setInterval(400)
        self._timer.timeout.connect(self._finish_if_done)
        self._poll = QTimer(self)
        self._poll.setInterval(15000)
        self._poll.timeout.connect(self._poll_selected_job)
        self._poll.start()
        self._reload_history()
        self._go(0)

    def _page(self, title, description):
        # A native QGIS scroll area is essential on macOS: without one,
        # expanding Advanced options forces Qt to compress form fields into
        # a few pixels rather than providing a vertical scrollbar.
        scroll = QgsScrollArea(self.stack)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        widget = QWidget(scroll)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(6, 8, 10, 12)
        layout.setSpacing(13)
        layout.setSizeConstraint(QLayout.SetMinAndMaxSize)
        heading = QLabel(title)
        heading.setStyleSheet('font-size: 16px; font-weight: 700;')
        layout.addWidget(heading)
        help_text = QLabel(description)
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        scroll.setWidget(widget)
        self.stack.addWidget(scroll)
        return layout

    def _build_area(self):
        layout = self._page('Study area',
                            'Choose one way to define your area, then review it before continuing.')
        method_heading = QLabel('1  ·  Choose how to select your area')
        method_heading.setStyleSheet('font-size:13px; font-weight:700;')
        layout.addWidget(method_heading)
        self.area_method_buttons = []
        methods = (
            ('map', 'Draw or use map', 'Draw a rectangle or use the visible map extent'),
            ('coordinates', 'Enter coordinates', 'Specify a bounding box in EPSG:4326'),
            ('polygon', 'Existing polygon', 'Use one selected feature from a QGIS layer'),
            ('saved', 'Load saved study', 'Reuse a previously saved study area'),
        )
        self.area_method_stack = QStackedWidget()
        self.area_method_stack.setSizePolicy(self.area_method_stack.sizePolicy().horizontalPolicy(),
                                             self.area_method_stack.sizePolicy().verticalPolicy())
        self.area_method_stack.setStyleSheet('QStackedWidget { background: transparent; }')
        self._area_methods = {}
        for index, (key, label, desc) in enumerate(methods):
            button = QPushButton('{}.  {}'.format(index + 1, label))
            button.setToolTip(desc)
            button.setCheckable(True)
            button.setMinimumHeight(36)
            button.clicked.connect(lambda checked=False, value=key: self._choose_area_method(value))
            layout.addWidget(button)
            self.area_method_buttons.append(button)
            self._area_methods[key] = index
        layout.addWidget(self.area_method_stack)

        def method_page(hint):
            panel = QFrame()
            panel.setObjectName('ourdoAoiMethodDetails')
            panel.setStyleSheet('QFrame#ourdoAoiMethodDetails {'
                'background:#1B2938; border-left:3px solid #F36A36; border-radius:5px; }'
                'QFrame#ourdoAoiMethodDetails QLabel { border:none; color:#DCE7F2; }')
            inner = QVBoxLayout(panel)
            inner.setContentsMargins(11, 9, 11, 9)
            inner.setSpacing(7)
            label = QLabel(hint)
            label.setWordWrap(True)
            inner.addWidget(label)
            self.area_method_stack.addWidget(panel)
            return inner

        map_form = method_page('Choose one map action. You can replace this area later.')
        self.draw_button = mark_ourdo_button(QPushButton('Draw on QGIS map'))
        self.map_button = QPushButton('Use current visible extent')
        map_form.addWidget(self.draw_button)
        map_form.addWidget(self.map_button)
        self.draw_button.clicked.connect(self._draw_on_map)
        self.map_button.clicked.connect(self._capture_extent)

        coordinate_form = method_page('Enter west, south, east and north coordinates.')
        self.manual_button = QPushButton('Enter bounding coordinates…')
        coordinate_form.addWidget(self.manual_button)
        self.manual_button.clicked.connect(self._manual_aoi)

        polygon_form = method_page('Choose a polygon layer, select exactly one feature on the map, then apply it.')
        self.layers = QComboBox()
        self.layer_button = QPushButton('Use selected polygon feature')
        polygon_form.addWidget(self.layers)
        polygon_form.addWidget(self.layer_button)
        self.layer_button.clicked.connect(self._capture_polygon)

        saved_form = method_page('Saved studies restore your AOI and broad search preferences, not four date windows or results.')
        self.saved_studies = QComboBox()
        self.saved_studies.setMinimumHeight(34)
        self.load_workspace_button = QPushButton('Load selected study')
        self.load_workspace_button.clicked.connect(self._resume_workspace)
        self.saved_studies.currentIndexChanged.connect(
            lambda _: self.load_workspace_button.setEnabled(self.saved_studies.currentData() is not None))
        saved_form.addWidget(self.saved_studies)
        saved_form.addWidget(self.load_workspace_button)
        self.saved_hint = QLabel('Only saved study areas appear here. Flood evidence stays in Results.')
        self.saved_hint.setWordWrap(True)
        saved_form.addWidget(self.saved_hint)
        self._refresh_saved_studies()
        self._choose_area_method('map')

        self.area_review = QFrame()
        review = QVBoxLayout(self.area_review)
        review.setContentsMargins(0, 8, 0, 0)
        review.setSpacing(8)
        heading = QLabel('2  ·  Review selected area')
        heading.setStyleSheet('font-size:13px; font-weight:700;')
        review.addWidget(heading)
        self.aoi_status = QLabel('No AOI selected')
        self.aoi_status.setWordWrap(True)
        self.aoi_status.setStyleSheet('background:#15263A; color:#F3F6FA; border-left:4px solid #F36A36; border-radius:6px; padding:9px;')
        review.addWidget(self.aoi_status)
        self.aoi_limits = QLabel('Choose an AOI to see estimated processing requirements.')
        self.aoi_limits.setWordWrap(True)
        self.aoi_limits.setStyleSheet('background:#213247; color:#F3F6FA; border:1px solid #40556B; border-radius:6px; padding:9px;')
        review.addWidget(self.aoi_limits)
        output_title = QLabel('3  ·  Output settings')
        output_title.setStyleSheet('font-size:13px; font-weight:700;')
        review.addWidget(output_title)
        self.area_scale = QComboBox()
        for size in (10, 20, 30):
            self.area_scale.addItem('{} m'.format(size), size)
        self.area_scale.setToolTip('A finer resolution increases pixels, data size and processing cost.')
        resolution = QFormLayout()
        resolution.addRow('Resolution', self.area_scale)
        review.addLayout(resolution)
        save_heading = QLabel('4  ·  Save area (optional)')
        save_heading.setStyleSheet('font-size:13px; font-weight:700;')
        review.addWidget(save_heading)
        save_hint = QLabel('Give this area a name to reuse it later. Saving does not run analysis.')
        save_hint.setWordWrap(True)
        review.addWidget(save_hint)
        self.save_workspace_button = QPushButton('Save study area as…')
        self.save_workspace_button.clicked.connect(self._save_workspace)
        review.addWidget(self.save_workspace_button)
        layout.addWidget(self.area_review)
        self._update_area_review()
        layout.addStretch(1)
        self._reload_layers()

    def _choose_area_method(self, method):
        index = self._area_methods.get(method, 0)
        self.area_method_stack.setCurrentIndex(index)
        for i, button in enumerate(self.area_method_buttons):
            button.setChecked(i == index)
            button.setStyleSheet('text-align:left; padding:5px 11px; border-radius:6px;'
                'background:{}; color:{}; border:1px solid {}; {}'.format(
                    '#15263A' if i == index else '#1B2938',
                    '#FFFFFF' if i == index else '#DCE7F2',
                    '#F36A36' if i == index else '#40556B',
                    'font-weight:700;' if i == index else ''))

    def _update_area_review(self):
        if hasattr(self, 'area_review'):
            self.area_review.setVisible(self.aoi is not None)
        if hasattr(self, 'save_workspace_button'):
            self.save_workspace_button.setEnabled(self.aoi is not None)

    def _refresh_saved_studies(self):
        selected = self.saved_studies.currentData() if self.saved_studies.count() else None
        self.saved_studies.blockSignals(True)
        self.saved_studies.clear()
        studies = list_named_studies(self.profile)
        self.saved_studies.addItem('Choose a saved area…' if studies else 'No named areas yet', None)
        try:
            has_legacy = load_workspace(self.profile) is not None
        except (OSError, ValueError):
            has_legacy = False
        if has_legacy:
            self.saved_studies.addItem('Previous unnamed draft (v0.12.1)', '__legacy__')
        for name, stamp in studies:
            self.saved_studies.addItem(name, name)
        if selected:
            index = self.saved_studies.findData(selected)
            if index > 0:
                self.saved_studies.setCurrentIndex(index)
        self.saved_studies.blockSignals(False)
        self.load_workspace_button.setEnabled(self.saved_studies.currentData() is not None)

    def _save_workspace(self):
        if not self.aoi:
            self.message.setText('Choose an area before saving.')
            return
        name, accepted = QInputDialog.getText(self, 'Save study area',
            'Name (e.g. Surabaya East — November 2026):')
        if not accepted or not name.strip():
            return
        try:
            existing = [item[0] for item in list_named_studies(self.profile)]
            if name.strip().casefold() in [item.casefold() for item in existing]:
                answer = QMessageBox.question(self, 'Replace saved area?',
                    'A study with this name exists. Replace its saved AOI and preferences?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
            # Legacy study storage holds a broad search window, not four period dates.
            first = self.before_start if self.selection_mode.currentData() == 'periods' else self.search_start
            last = self.after_end if self.selection_mode.currentData() == 'periods' else self.search_end
            save_named_study(self.profile, name, self.aoi, self.scale.currentData(),
                first.date().toString('yyyy-MM-dd'),
                last.date().toString('yyyy-MM-dd'),
                self.polarization.currentText())
            self._refresh_saved_studies()
            index = self.saved_studies.findData(name.strip())
            if index > 0:
                self.saved_studies.setCurrentIndex(index)
            self.message.setText('Study area saved as "{}". Re-enter Before/After dates when reopening.'.format(name.strip()))
        except (ValueError, OSError) as exc:
            self.message.setText('Cannot save study: ' + str(exc))

    def _resume_workspace(self):
        name = self.saved_studies.currentData()
        if not name:
            self.message.setText('Select a saved study first.')
            return
        try:
            previous = (load_workspace(self.profile) if name == '__legacy__'
                        else load_named_study(self.profile, name))
            if self.aoi is not None:
                answer = QMessageBox.question(self, 'Open saved study?',
                    'Replace current AOI and imagery search preferences? '
                    'You will need to search scenes and check coverage again.',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
            area = previous['aoi']
            self._apply_aoi(snapshot_aoi(source=area['source'], bbox=area['bbox'],
                                          geometry=area['geometry'], label=area['label']))
            self.area_scale.setCurrentIndex((10,20,30).index(previous['scale_m']))
            self.search_start.setDate(QDate.fromString(previous['search_start'],'yyyy-MM-dd'))
            self.search_end.setDate(QDate.fromString(previous['search_end'],'yyyy-MM-dd'))
            self.polarization.setCurrentText(previous['polarization'])
            self._coverage_result = None
            self._coverage_key = None
            self._invalidate_results()
            self.message.setText('Opened "{}". Set Before/After dates and check coverage again; saved studies do not store four date fields.'.format(name))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.message.setText('Cannot open study: ' + str(exc))

    def _reload_layers(self):
        self.layers.clear()
        self.layers.addItem('Select QGIS polygon layer', None)
        for layer in QgsProject.instance().mapLayers().values():
            if (isinstance(layer, QgsVectorLayer) and layer.isValid() and
                    QgsWkbTypes.geometryType(layer.wkbType()) == QgsWkbTypes.PolygonGeometry):
                self.layers.addItem(layer.name(), layer.id())

    def _to_wgs84(self, rect):
        canvas = self.iface.mapCanvas()
        transform = QgsCoordinateTransform(
            canvas.mapSettings().destinationCrs(),
            QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance())
        converted = transform.transformBoundingBox(rect)
        return [converted.xMinimum(), converted.yMinimum(),
                converted.xMaximum(), converted.yMaximum()]

    def _apply_aoi(self, snapshot):
        self.aoi = snapshot
        self.aoi_status.setText('SELECTED AREA\n' + snapshot.get('label', 'Selected AOI') +
            '\nW {:.5f}  ·  S {:.5f}\nE {:.5f}  ·  N {:.5f}'.format(*snapshot['bbox']))
        self._update_aoi_limits()
        self._update_area_review()
        if not aoi_export_plan(snapshot['bbox'], self.scale.currentData())['drive_eligible']:
            self.message.setText('AOI exceeds batch export guardrails. Reduce area or select lower resolution.')
        else:
            self.message.setText('Area selected. Map zoom will not change this selection.')
        self.catalog = []
        self.before.clear()
        self.after.clear()
        self.before.addItem('Search imagery first', None)
        self.after.addItem('Search imagery first', None)
        self._clear_period_tracks()

    def _capture_extent(self):
        try:
            self._apply_aoi(snapshot_aoi(source='map', bbox=self._to_wgs84(
                self.iface.mapCanvas().extent()), label='Visible QGIS map'))
        except Exception as exc:
            self.message.setText('Cannot use visible map: ' + str(exc))

    def _draw_on_map(self):
        canvas = self.iface.mapCanvas()
        if self._map_tool is not None:
            return
        self._previous_tool = canvas.mapTool()
        self._map_tool = _DrawAoiTool(canvas, self._finish_drawing)
        try:
            canvas.setMapTool(self._map_tool)
        except Exception:
            self._map_tool = None
            self.message.setText('QGIS could not start the map draw tool.')
            return

        # Stage 1 connection is a separate visible QDialog; leaving it open
        # hides the map again on Windows. Hide BOTH dialogs while drawing.
        parent = self.parent()
        self._map_parent_was_visible = (not self.dock_host and isinstance(parent, QDialog)
                                        and parent.isVisible())
        if not self.dock_host:
            self.hide()
            if self._map_parent_was_visible:
                parent.hide()
        self.iface.messageBar().pushInfo(
            'Ourdo', 'Draw a rectangle on the map. Right-click or Esc to cancel.')

        def focus_qgis_canvas():
            if self._map_tool is None:
                return
            window = self.iface.mainWindow()
            window.raise_()
            window.activateWindow()
            canvas.setFocus(Qt.MouseFocusReason)
            canvas.viewport().setFocus(Qt.MouseFocusReason)

        # Wait until the dialogs are hidden before bringing QGIS to the front.
        QTimer.singleShot(0, focus_qgis_canvas)

    def _finish_drawing(self, rect):
        canvas = self.iface.mapCanvas()
        try:
            if rect is None:
                self.message.setText(
                    'AOI drawing cancelled or too small. Drag a rectangle to select an area.')
            else:
                snapshot = snapshot_aoi(source='map', bbox=self._to_wgs84(rect),
                                        label='Drawn on QGIS map')
                self._apply_aoi(snapshot)
        except Exception as exc:
            self.message.setText('AOI rejected: ' + str(exc))
        finally:
            try:
                if self._previous_tool is not None:
                    canvas.setMapTool(self._previous_tool)
                else:
                    canvas.unsetMapTool(self._map_tool)
            except RuntimeError:
                pass
            self._map_tool = None
            self._previous_tool = None
            if self._map_parent_was_visible and isinstance(self.parent(), QDialog):
                self.parent().show()
            self._map_parent_was_visible = False
            if not self.dock_host:
                self.show()
                self.raise_()
                self.activateWindow()

    def _capture_polygon(self):
        self._reload_layers_preserving_choice()
        layer_id = self.layers.currentData()
        layer = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if layer is None:
            self.message.setText('Choose a polygon layer first.')
            return
        selected = layer.selectedFeatures()
        if len(selected) != 1:
            self.message.setText('Select exactly one polygon feature in QGIS (not the entire layer).')
            return
        geom = QgsGeometry(selected[0].geometry())
        if geom.isEmpty() or not geom.isGeosValid():
            self.message.setText('Selected polygon geometry is empty or invalid.')
            return
        try:
            transform = QgsCoordinateTransform(layer.crs(),
                QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance())
            geom.transform(transform)
            box = geom.boundingBox()
            geometry = json.loads(geom.asJson())
            self._apply_aoi(snapshot_aoi(source='polygon',
                bbox=[box.xMinimum(), box.yMinimum(), box.xMaximum(), box.yMaximum()],
                geometry=geometry, label=layer.name() + ' / selected feature'))
        except Exception as exc:
            self.message.setText('Cannot use polygon: ' + str(exc))

    def _reload_layers_preserving_choice(self):
        previous = self.layers.currentData()
        self._reload_layers()
        for i in range(self.layers.count()):
            if self.layers.itemData(i) == previous and previous:
                self.layers.setCurrentIndex(i)
                break

    def _manual_aoi(self):
        dlg = QDialog(self)
        dlg.setWindowTitle('AOI coordinates · EPSG:4326')
        form = QFormLayout(dlg)
        defaults = self.aoi['bbox'] if self.aoi else self._to_wgs84(self.iface.mapCanvas().extent())
        fields = []
        for label, value in zip(('West longitude', 'South latitude',
                                 'East longitude', 'North latitude'), defaults):
            field = QDoubleSpinBox(dlg)
            field.setDecimals(6)
            field.setRange(-180, 180)
            field.setValue(value)
            form.addRow(label, field)
            fields.append(field)
        save = QPushButton('Use these coordinates')
        save.clicked.connect(dlg.accept)
        form.addRow(save)
        if dlg.exec_() != QDialog.Accepted:
            return
        try:
            self._apply_aoi(snapshot_aoi(source='manual', bbox=[f.value() for f in fields],
                                         label='Manual coordinates'))
        except ValueError as exc:
            self.message.setText(str(exc))

    def _build_imagery(self):
        layout = self._page('Select Sentinel-1 imagery',
                            'Choose distinct Before and After periods, or compare two exact scenes. '
                            'Keep the same relative orbit and polarization for valid comparison.')
        self.selection_mode = QComboBox()
        self.selection_mode.addItem('Before / After date ranges (recommended)', 'periods')
        self.selection_mode.addItem('Exact Before / After scenes (advanced)', 'scenes')
        modes = QFormLayout()
        modes.addRow('Compare by', self.selection_mode)
        layout.addLayout(modes)
        self.polarization = QComboBox()
        self.polarization.addItems(('VH', 'VV'))
        pol = QFormLayout()
        pol.addRow('Polarization', self.polarization)
        layout.addLayout(pol)
        self.selection_pages = QStackedWidget()
        layout.addWidget(self.selection_pages)

        period_page = QWidget()
        p_layout = QVBoxLayout(period_page)
        p_layout.setContentsMargins(0, 0, 0, 0)
        period_hint = QLabel('Each inclusive period is up to 32 days. '
                             'This mode compares mosaics of available observations; '
                             'check coverage and independently review results.')
        period_hint.setWordWrap(True)
        p_layout.addWidget(period_hint)
        p_form = QFormLayout()
        today = QDate.currentDate()
        self.before_start = QDateEdit(today.addDays(-60))
        self.before_end = QDateEdit(today.addDays(-46))
        self.after_start = QDateEdit(today.addDays(-30))
        self.after_end = QDateEdit(today.addDays(-16))
        for widget in (self.before_start, self.before_end, self.after_start, self.after_end):
            widget.setDisplayFormat('yyyy-MM-dd')
            widget.setCalendarPopup(True)
            widget.setMaximumDate(today)
            widget.setMinimumHeight(34)
        p_form.addRow('Before start', self.before_start)
        p_form.addRow('Before end', self.before_end)
        p_form.addRow('After start', self.after_start)
        p_form.addRow('After end', self.after_end)
        self.period_pass = QComboBox()
        self.period_pass.addItems(('DESCENDING', 'ASCENDING'))
        p_form.addRow('Orbit direction', self.period_pass)
        p_layout.addLayout(p_form)
        self.period_search = mark_ourdo_button(QPushButton('Find matching orbit tracks'))
        self.period_search.clicked.connect(self._find_period_tracks)
        p_layout.addWidget(self.period_search)
        self.period_tracks = QComboBox()
        self.period_tracks.addItem('Find tracks for both periods first', None)
        track_form = QFormLayout()
        track_form.addRow('Shared orbit track', self.period_tracks)
        p_layout.addLayout(track_form)
        self.period_status = QLabel('Find a relative orbit with observations in both periods. '
                                    'Searching does not export imagery.')
        self.period_status.setWordWrap(True)
        p_layout.addWidget(self.period_status)
        p_layout.addStretch(1)
        self.selection_pages.addWidget(period_page)

        scene_page = QWidget()
        s_layout = QVBoxLayout(scene_page)
        s_layout.setContentsMargins(0, 0, 0, 0)
        exact_hint = QLabel('Select one earlier and one later scene from a shared catalogue '
                            'with the same relative orbit and polarization.')
        exact_hint.setWordWrap(True)
        s_layout.addWidget(exact_hint)
        s_form = QFormLayout()
        self.search_start = QDateEdit(today.addDays(-45))
        self.search_end = QDateEdit(today.addDays(-1))
        for widget in (self.search_start, self.search_end):
            widget.setDisplayFormat('yyyy-MM-dd')
            widget.setCalendarPopup(True)
            widget.setMaximumDate(today)
            widget.setMinimumHeight(34)
        s_form.addRow('Search from', self.search_start)
        s_form.addRow('Through', self.search_end)
        s_layout.addLayout(s_form)
        self.search_button = mark_ourdo_button(QPushButton('Search Sentinel-1 scenes'))
        self.search_button.clicked.connect(self._search_scenes)
        s_layout.addWidget(self.search_button)
        self.scene_info = QLabel('No imagery searched yet.')
        self.scene_info.setWordWrap(True)
        s_layout.addWidget(self.scene_info)
        pair = QFormLayout()
        self.before = QComboBox()
        self.after = QComboBox()
        self.before.addItem('Search imagery first', None)
        self.after.addItem('Search imagery first', None)
        pair.addRow('Before scene', self.before)
        pair.addRow('After scene', self.after)
        s_layout.addLayout(pair)
        s_layout.addStretch(1)
        self.selection_pages.addWidget(scene_page)

        self.coverage_button = QPushButton('Check Before/After AOI coverage')
        self.coverage_button.clicked.connect(self._check_coverage)
        layout.addWidget(self.coverage_button)
        self.coverage_status = QLabel('Coverage not checked. This is required before processing.')
        self.coverage_status.setWordWrap(True)
        layout.addWidget(self.coverage_status)
        self._period_track_key = None
        self.before.currentIndexChanged.connect(self._update_after_options)
        self.after.currentIndexChanged.connect(self._invalidate_results)
        self.period_tracks.currentIndexChanged.connect(self._invalidate_results)
        for control in (self.before_start, self.before_end, self.after_start, self.after_end):
            control.dateChanged.connect(self._clear_period_tracks)
        self.period_pass.currentIndexChanged.connect(self._clear_period_tracks)
        for control in (self.search_start, self.search_end):
            control.dateChanged.connect(self._clear_catalog)
        self.polarization.currentIndexChanged.connect(self._clear_catalog)
        self.polarization.currentIndexChanged.connect(self._clear_period_tracks)
        self.selection_mode.currentIndexChanged.connect(self._change_selection_mode)
        layout.addStretch(1)

    def _change_selection_mode(self, *_):
        self.selection_pages.setCurrentIndex(self.selection_mode.currentIndex())
        self._coverage_result = None
        self._coverage_key = None
        self._invalidate_results()

    def _period_raw_options(self):
        if self.aoi is None:
            raise ValueError('Select an AOI first.')
        return dict(project=self.project, bbox=list(self.aoi['bbox']),
                    geometry=self.aoi.get('geometry'),
                    before_start=self.before_start.date().toString('yyyy-MM-dd'),
                    before_end=self.before_end.date().toString('yyyy-MM-dd'),
                    after_start=self.after_start.date().toString('yyyy-MM-dd'),
                    after_end=self.after_end.date().toString('yyyy-MM-dd'),
                    orbit=self.period_pass.currentText(),
                    polarization=self.polarization.currentText(),
                    scale_m=self.scale.currentData())

    def _period_identity(self):
        # Orbit availability depends on AOI, dates, pass and polarization, not
        # output pixel size. Do not invalidate a found track on 10m → 30m.
        key = self._period_raw_options()
        key.pop('scale_m', None)
        return json.dumps(key, sort_keys=True, default=str)

    def _clear_period_tracks(self, *_):
        self._period_track_key = None
        self._coverage_result = None
        self._coverage_key = None
        self.period_tracks.blockSignals(True)
        self.period_tracks.clear()
        self.period_tracks.addItem('Find tracks for both periods first', None)
        self.period_tracks.blockSignals(False)
        self.period_status.setText('Period, AOI, or polarization changed. Find tracks again.')
        self._invalidate_results()

    def _find_period_tracks(self):
        if self._busy:
            return
        try:
            options = dict(self._period_raw_options(), relative_orbit=1)
            validate_flood_job(**options)
            key = self._period_identity()
        except (ValueError, TypeError, KeyError) as exc:
            self.period_status.setText(str(exc))
            return
        self._period_track_key = None
        self._coverage_result = None
        self._coverage_key = None
        self.period_tracks.clear()
        self.period_tracks.addItem('Searching orbit tracks…', None)
        self.period_status.setText('Checking available observations in both periods…')

        def complete(result):
            if key != self._period_identity():
                self._clear_period_tracks()
                return
            self.period_tracks.blockSignals(True)
            self.period_tracks.clear()
            self.period_tracks.addItem('Select shared orbit track', None)
            for track in result['tracks']:
                self.period_tracks.addItem(
                    'Orbit {} · Before {} · After {} scenes'.format(
                        track['orbit'], track['before'], track['after']), track['orbit'])
            self.period_tracks.blockSignals(False)
            self._period_track_key = key
            self.period_status.setText(
                '{} shared track(s). Select one, then check AOI coverage.'.format(len(result['tracks']))
                if result['tracks'] else
                'No shared orbit tracks. Adjust the periods or orbit direction.')
            self._invalidate_results()

        self._launch('find matching Sentinel-1 tracks',
                     lambda: common_relative_orbits(options), complete)

    def _clear_catalog(self, *_):
        self.catalog = []
        self.before.blockSignals(True)
        self.before.clear()
        self.before.addItem('Run scene search', None)
        self.before.blockSignals(False)
        self.after.clear()
        self.after.addItem('Run scene search', None)
        self.scene_info.setText('Search again to select comparable images.')
        self._coverage_result = None
        self._coverage_key = None
        self._invalidate_results()

    def _search_scenes(self):
        if not self.aoi:
            self.message.setText('Select an AOI first.')
            self._go(0)
            return
        self.scene_info.setText('Searching the Sentinel-1 catalogue…')
        settings = dict(project=self.project, aoi=self.aoi,
                        start=self.search_start.date().toString('yyyy-MM-dd'),
                        end=self.search_end.date().toString('yyyy-MM-dd'),
                        polarization=self.polarization.currentText())
        def complete(result):
            self.catalog = result['scenes']
            self.before.blockSignals(True)
            self.before.clear()
            self.before.addItem('Select a Before scene', None)
            for item in self.catalog:
                self.before.addItem(self._scene_name(item), item)
            self.before.blockSignals(False)
            self.after.clear()
            self.after.addItem('Choose Before first', None)
            self.scene_info.setText('{} available scenes. Choose Before and After; matching orbit is required.'.format(len(self.catalog)))
            self._invalidate_results()
        self._launch('search scenes', lambda: list_scenes(**settings), complete)

    @staticmethod
    def _scene_name(scene):
        return '{} · {} · orbit {} · {}'.format(scene['date'], scene['orbit'],
                                                scene['relative_orbit'], scene['id'][-18:])

    def _update_after_options(self, *_):
        old = self.after.currentData()
        self.after.blockSignals(True)
        self.after.clear()
        self.after.addItem('Select an After scene', None)
        before = self.before.currentData()
        if before:
            for scene in self.catalog:
                if (scene['date'] > before['date'] and
                    scene['relative_orbit'] == before['relative_orbit'] and
                    scene['orbit'] == before['orbit'] and
                    scene['polarization'] == before['polarization']):
                    self.after.addItem(self._scene_name(scene), scene)
        if old:
            for index in range(self.after.count()):
                x = self.after.itemData(index)
                if x and x['id'] == old['id']:
                    self.after.setCurrentIndex(index)
                    break
        self.after.blockSignals(False)
        self._invalidate_results()

    def _coverage_identity(self):
        # Include exact scene IDs OR date windows and the selected track.
        if self.selection_mode.currentData() == 'periods':
            selected = dict(mode='periods',
                            before_start=self.before_start.date().toString('yyyy-MM-dd'),
                            before_end=self.before_end.date().toString('yyyy-MM-dd'),
                            after_start=self.after_start.date().toString('yyyy-MM-dd'),
                            after_end=self.after_end.date().toString('yyyy-MM-dd'),
                            orbit=self.period_pass.currentText(),
                            track=self.period_tracks.currentData(),
                            polarization=self.polarization.currentText())
        else:
            selected = dict(mode='scenes', before=self.before.currentData(),
                            after=self.after.currentData())
        return json.dumps({'aoi': self.aoi, 'selection': selected},
                          sort_keys=True, default=str)

    def _coverage_current(self):
        return (self._coverage_result is not None and
                self._coverage_key == self._coverage_identity())

    def _check_coverage(self):
        try:
            params = self._analysis_options()
            validate_flood_job(**params)
        except (ValueError, TypeError, KeyError) as exc:
            self.coverage_status.setText('Choose valid Before/After windows or an exact scene pair: ' + str(exc))
            return
        identity = self._coverage_identity()
        # Never reuse a stale coverage result if a new measurement fails.
        self._coverage_result = None
        self._coverage_key = None
        self.coverage_status.setText('Checking observed AOI coverage at 120 m. Any failure will appear below.')
        def complete(data):
            if identity != self._coverage_identity():
                self.coverage_status.setText('Inputs changed. Run coverage check again.')
                return
            self._coverage_result = data
            self._coverage_key = identity
            self.coverage_status.setText(
                'Before: {:.2f}% · After: {:.2f}% · Shared: {:.2f}% ({}). '
                'Estimates at 120 m; partial coverage is not a full-kabupaten result.'.format(
                    data['before_pct'], data['after_pct'], data['overlap_pct'], data['status']))
            self._refresh_navigation()
        self._launch('check AOI observed coverage',
                     lambda: check_scene_coverage(params), complete)

    def _build_analyze(self):
        layout = self._page('Review & run analysis',
            'Experimental flood candidate (0 no candidate detected · 1 flood candidate · 255 NoData). '
            'Results require independent GIS validation.')
        self.summary = QLabel('Select an AOI and Before/After periods or a compatible scene pair first.')
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        new_run_hint = QLabel('These controls configure a NEW export. Changing resolution never modifies an existing saved result.')
        new_run_hint.setWordWrap(True)
        new_run_hint.setStyleSheet('font-size:11px; color:#A9BAC8;')
        layout.addWidget(new_run_hint)
        self.destination = QComboBox()
        self.destination.addItem('Save GeoTIFF locally and add to QGIS (small AOI)', 'local')
        self.destination.addItem('Batch export to my Google Drive', 'drive')
        layout.addWidget(self.destination)
        location = QHBoxLayout()
        self.directory = QLineEdit(str(Path.home() / 'Documents'))
        self.folder_button = QPushButton('Choose folder…')
        self.folder_button.clicked.connect(self._choose_folder)
        location.addWidget(self.directory, 1)
        location.addWidget(self.folder_button)
        layout.addLayout(location)
        self.destination.currentIndexChanged.connect(self._update_destination)
        self.options_button = QPushButton('Processing settings (advanced) ▾')
        self.options_button.setCheckable(True)
        layout.addWidget(self.options_button)
        self.options = QWidget(self)
        advanced = QFormLayout(self.options)
        advanced.setContentsMargins(12, 12, 12, 12)
        advanced.setVerticalSpacing(12)
        advanced.setHorizontalSpacing(20)
        self.threshold = QDoubleSpinBox()
        self.threshold.setRange(-15.0, -0.1)
        self.threshold.setValue(-3.0)
        self.threshold.setSuffix(' dB')
        self.smoothing = QSpinBox()
        self.smoothing.setRange(10, 200)
        self.smoothing.setValue(50)
        self.smoothing.setSuffix(' m')
        self.slope = QDoubleSpinBox()
        self.slope.setRange(1, 45)
        self.slope.setValue(5)
        self.slope.setSuffix('°')
        self.connected = QSpinBox()
        self.connected.setRange(1, 25)
        self.connected.setValue(8)
        self.scale = QComboBox()
        for n in (10, 20, 30):
            self.scale.addItem('{} m'.format(n), n)
        for label, field in (
            ('Backscatter threshold', self.threshold), ('Smoothing radius', self.smoothing),
            ('Slope limit', self.slope), ('Min connected pixels', self.connected),
            ('Output resolution', self.scale)):
            field.setMinimumHeight(34)
            field.setMinimumWidth(132)
            advanced.addRow(label, field)
        self.options.setVisible(False)
        layout.addWidget(self.options)
        self.options_button.toggled.connect(self.options.setVisible)
        self.run_button = mark_ourdo_button(QPushButton('Run analysis'))
        self.run_button.clicked.connect(self._run)
        layout.addWidget(self.run_button)
        self.analysis_feedback = QLabel('')
        self.analysis_feedback.setWordWrap(True)
        layout.addWidget(self.analysis_feedback)
        layout.addStretch(1)
        self._update_destination()
        self.directory.textChanged.connect(self._refresh_navigation)
        for spin in (self.threshold, self.smoothing, self.slope, self.connected):
            spin.valueChanged.connect(self._invalidate_results)
        self.scale.currentIndexChanged.connect(self._invalidate_results)
        # Area and Analyze show the same setting; update in either direction.
        self.area_scale.currentIndexChanged.connect(self.scale.setCurrentIndex)
        self.scale.currentIndexChanged.connect(self.area_scale.setCurrentIndex)

    def _update_aoi_limits(self):
        if not hasattr(self, 'aoi_limits') or self.aoi is None:
            return
        plan = aoi_export_plan(self.aoi['bbox'], self.scale.currentData())
        self.aoi_limits.setText(
            'AREA SUMMARY\n'
            '{:,.1f} km² bbox  ·  {:,} pixels\n'
            '{} m output  ·  {:,} × {:,} pixels\n'
            'Local: {}  ·  Drive: {}'.format(
                plan['bbox_km2'], plan['estimated_pixels'], plan['scale_m'],
                plan['cols'], plan['rows'],
                'Available' if plan['direct_eligible'] else 'Too large',
                'Available' if plan['drive_eligible'] else 'Too large'))

    def _choose_folder(self):
        selection = QFileDialog.getExistingDirectory(self, 'Select local GeoTIFF folder',
                                                      self.directory.text())
        if selection:
            self.directory.setText(selection)
            self._refresh_navigation()

    def _update_destination(self, *_):
        local = self.destination.currentData() == 'local'
        self.directory.setVisible(local)
        self.folder_button.setVisible(local)
        self.run_button.setText('Analyze & add to QGIS' if local else 'Submit export to Google Drive')
        if hasattr(self, 'message'):
            self._refresh_navigation()

    def _analysis_options(self):
        if self.aoi is None:
            raise ValueError('Choose an AOI first.')
        if self.selection_mode.currentData() == 'periods':
            if self._period_track_key is None or self._period_track_key != self._period_identity():
                raise ValueError('Find matching orbit tracks for the current date windows.')
            track = self.period_tracks.currentData()
            if track is None:
                raise ValueError('Select one shared relative orbit for the date windows.')
            imagery = dict(self._period_raw_options(), relative_orbit=track,
                           before_scene_id=None, after_scene_id=None)
        else:
            pair = scene_pair(self.before.currentData(), self.after.currentData())
            imagery = dict(project=self.project, bbox=list(self.aoi['bbox']),
                           geometry=self.aoi.get('geometry'), **pair)
        return dict(imagery,
                    flood_threshold=self.threshold.value(),
                    smoothing_radius_m=self.smoothing.value(),
                    slope_threshold=self.slope.value(),
                    connectivity_pixels=self.connected.value(),
                    scale_m=self.scale.currentData())

    def _preview(self):
        try:
            valid = validate_flood_job(**self._analysis_options())
            x, y = estimate_pixels(valid)
            self.summary.setText(format_aoi(self.aoi) +
                                 '\nBefore: {} – {} · After: {} – {}\n'
                                 '{} / polarization {} · relative orbit {}\n'
                                 'Source: {} · Approx. output: {} × {} pixels ({} m)'.format(
                                     valid['before_start'], valid['before_end'],
                                     valid['after_start'], valid['after_end'],
                                     valid['orbit'], valid['polarization'], valid['relative_orbit'],
                                     'date-window mosaics' if self.selection_mode.currentData() == 'periods'
                                     else 'exact scene pair', x, y, valid['scale_m']))
            return valid
        except (ValueError, TypeError, KeyError) as exc:
            self.summary.setText(str(exc))
            return None

    def _run(self):
        if self._busy:
            self.message.setText('A cloud request is already running. Check its result first.')
            return
        validated = self._preview()
        if validated is None:
            reason = self.summary.text()
            self.message.setText(reason)
            self.analysis_feedback.setText(reason)
            return
        if not self._coverage_current() or float(self._coverage_result.get('overlap_pct', 0)) <= 0:
            reason = ('Check Before/After AOI coverage on Imagery. '
                      'The selected periods or scenes need shared observations.')
            self.message.setText(reason)
            self.analysis_feedback.setText(reason)
            return
        # IMPORTANT: the preview is a *validated* dictionary containing
        # derived before_end_exclusive / after_end_exclusive fields. The worker
        # functions validate their inputs themselves and accept only the RAW
        # user options. Passing validated into either worker caused TypeError
        # for all local and Drive analysis requests in v0.10.0.
        try:
            params = self._analysis_options()
        except (ValueError, TypeError, KeyError):
            self.message.setText('Imagery selection changed. Review Before/After before running.')
            return
        local = self.destination.currentData() == 'local'
        if local and not Path(self.directory.text()).expanduser().is_dir():
            self.message.setText('Choose an existing local output folder.')
            self.analysis_feedback.setText(self.message.text())
            return
        if local:
            x, y = estimate_pixels(validated)
            if not x or not y or x * y > MAX_DIRECT_PIXELS or max(x, y) > MAX_DIRECT_SIDE:
                self.message.setText('AOI exceeds direct-download limits; select Drive or reduce AOI.')
                return
        previous = self._duplicate_active_job(params)
        if previous:
            self.message.setText('The same cloud job is already active ({}). Open Results, not Run again.'.format(previous['task_id']))
            self._go(3)
            return
        text = ('This requests real Google Earth Engine processing, which may incur quota or billing. '
                'Data remains in your Google account and local QGIS computer, not Ourdo servers. '
                'This produces candidate flood areas for analyst review. Continue?')
        if QMessageBox.question(self, 'Run Earth Engine analysis?', text,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.message.setText('Requesting {} result…'.format('local' if local else 'Google Drive'))
        if local:
            def done(info):
                self._save_local_job(info, params)
                self._load_local_result(info['path'])
                self._go(3)
            self._launch('download local flood mask',
                lambda: download_local_export(params, self.directory.text(),
                        coverage_preflight=dict(self._coverage_result)), done)
        else:
            def done(info):
                receipt = {'task_id': info['task_id'], 'cloud_project': self.project,
                           'submitted_utc': datetime.now(timezone.utc).isoformat(),
                           'file_prefix': info['file_prefix'], 'drive_folder': EXPORT_FOLDER,
                           'parameters': params, 'state': 'SUBMITTED',
                           'file_dimensions': info.get('file_dimensions'),
                           'tile_count_estimate': info.get('tile_count_estimate', 1),
                           'validation': 'UNVERIFIED', 'destination': 'drive',
                            'coverage_preflight': dict(self._coverage_result)}
                save_job(self.profile, receipt)
                self._reload_history(prefer=info['task_id'])
                self.message.setText('Export submitted. Track progress in Results; do not resubmit.')
                self._go(3)
                self._refresh_status()
            self._launch('submit Earth Engine export', lambda: submit_flood_job(params), done)

    def _duplicate_active_job(self, params):
        for job in list_jobs(self.profile, self.project):
            if (job.get('destination') == 'drive' and
                job.get('state') in ('SUBMITTED', 'READY', 'RUNNING', 'UNKNOWN') and
                job.get('parameters') == params):
                return job
        return None

    def _save_local_job(self, info, params):
        save_job(self.profile, {'task_id': info['task_id'],
            'cloud_project': self.project, 'submitted_utc': datetime.now(timezone.utc).isoformat(),
            'state': 'LOCAL_READY', 'destination': 'local', 'local_path': info['path'],
            'parameters': params, 'validation': 'UNVERIFIED',
            'classes': info.get('classes'), 'coverage_preflight': dict(self._coverage_result)})
        self._reload_history(prefer=info['task_id'])

    def _build_results(self):
        layout = self._page('Results', 'Choose a run, then import its result into QGIS.')
        palette = theme_tokens()
        self.jobs = QComboBox()
        self.jobs.setAccessibleName('Select an export from job history')
        self.jobs.setToolTip('Select a previous export. The status and actions update below.')
        self.jobs.currentIndexChanged.connect(self._describe_job)
        layout.addWidget(self.jobs)
        self.saved_result_note = QLabel('')
        self.saved_result_note.setWordWrap(True)
        self.saved_result_note.setTextFormat(Qt.PlainText)
        self.saved_result_note.setStyleSheet('font-size:11px; color:{};'.format(palette['muted']))
        self.saved_result_note.setAccessibleName('Saved job settings; read only')
        layout.addWidget(self.saved_result_note)

        # Primary status and a single next action. Long cloud details remain
        # available below rather than competing with the import CTA.
        self.result_title = QLabel('No results yet')
        self.result_title.setWordWrap(True)
        self.result_title.setTextFormat(Qt.PlainText)
        self.result_title.setAccessibleName('Selected export status')
        layout.addWidget(self.result_title)
        self.result_subtitle = QLabel('')
        self.result_subtitle.setWordWrap(True)
        self.result_subtitle.setTextFormat(Qt.PlainText)
        self.result_subtitle.setStyleSheet(
            'font-size: 12px; color: {};'.format(palette['muted']))
        layout.addWidget(self.result_subtitle)

        self.import_button = mark_ourdo_button(QPushButton('Import to QGIS'))
        self.import_button.setMinimumHeight(46)
        self.import_button.setAccessibleName('Import selected result into QGIS')
        self.import_button.clicked.connect(self._import_selected)
        layout.addWidget(self.import_button)

        utility = QHBoxLayout()
        utility.setSpacing(8)
        self.refresh_button = QPushButton('Refresh status')
        self.open_dir_button = QPushButton('Open local folder')
        self.refresh_button.clicked.connect(self._refresh_status)
        self.open_dir_button.clicked.connect(self._open_output_dir)
        utility.addWidget(self.refresh_button)
        utility.addWidget(self.open_dir_button)
        utility.addStretch(1)
        layout.addLayout(utility)

        self.continue_button = mark_ourdo_button(
            QPushButton('Export flood map →'), role='workflow')
        self.continue_button.setToolTip(
            'Optional: create GeoPackage polygons, area table, and supporting QA files from a local raster.')
        self.continue_button.clicked.connect(self._continue_to_evidence)
        self.continue_button.hide()
        layout.addWidget(self.continue_button)

        # Expandable provenance: retain all identifiers and scientific caveats
        # for analysts without making everyone read a raw task receipt.
        self.result_details_toggle = QToolButton()
        self.result_details_toggle.setCheckable(True)
        self.result_details_toggle.setArrowType(Qt.RightArrow)
        self.result_details_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.result_details_toggle.setText('Run details')
        self.result_details_toggle.setStyleSheet(
            'QToolButton { background: transparent; border: none; padding: 5px 0;'
            'color: %s; font-weight: 600; }' % palette['muted'])
        self.result_details_toggle.toggled.connect(self._toggle_result_details)
        layout.addWidget(self.result_details_toggle)
        self.details_section = QWidget()
        details_layout = QVBoxLayout(self.details_section)
        details_layout.setContentsMargins(0, 3, 0, 8)
        self.job_status = QLabel('')
        self.job_status.setTextFormat(Qt.PlainText)
        self.job_status.setWordWrap(True)
        self.job_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.job_status.setStyleSheet(
            'font-size: 11px; color: {};'.format(palette['muted']))
        details_layout.addWidget(self.job_status)
        self.export_aoi_button = QPushButton('Export job AOI as GeoJSON')
        self.export_aoi_button.setToolTip(
            'Export the exact saved polygon or rectangle used by this Nereus job. '
            'This does not recover an AOI drawn separately in GEE.')
        self.export_aoi_button.clicked.connect(self._export_job_aoi)
        details_layout.addWidget(self.export_aoi_button)
        self.details_section.hide()
        layout.addWidget(self.details_section)

        # SAR diagnostics and extra report generation remain discoverable to
        # advanced analysts but are neither the next step nor a primary CTA.
        self.advanced_toggle = QToolButton()
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setArrowType(Qt.RightArrow)
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.advanced_toggle.setText('Advanced actions')
        self.advanced_toggle.setStyleSheet(
            'QToolButton { background: transparent; border: none; padding: 5px 0;'
            'color: %s; font-weight: 600; }' % palette['muted'])
        self.advanced_toggle.toggled.connect(self._toggle_advanced_actions)
        layout.addWidget(self.advanced_toggle)
        self.advanced_section = QWidget()
        advanced_layout = QVBoxLayout(self.advanced_section)
        advanced_layout.setContentsMargins(0, 3, 0, 0)
        advanced_layout.setSpacing(8)
        self.diagnostics_button = QPushButton('Export SAR diagnostics')
        self.diagnostics_button.setToolTip(
            'Creates another Earth Engine batch task. This may consume cloud quota or incur charges.')
        self.diagnostics_button.clicked.connect(self._export_diagnostics)
        advanced_layout.addWidget(self.diagnostics_button)
        self.qa_report_button = QPushButton('Generate SAR QA report')
        self.qa_report_button.setToolTip(
            'Prepare a PDF / CSV / JSON QA report from downloaded diagnostics.')
        self.qa_report_button.clicked.connect(self._generate_qa_report)
        advanced_layout.addWidget(self.qa_report_button)
        self.advanced_section.hide()
        layout.addWidget(self.advanced_section)
        layout.addStretch(1)

    def _toggle_result_details(self, expanded):
        self.details_section.setVisible(bool(expanded))
        self.result_details_toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)

    def _toggle_advanced_actions(self, expanded):
        self.advanced_section.setVisible(bool(expanded))
        self.advanced_toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)

    def _export_job_aoi(self):
        job = self._selected_job()
        try:
            data = job_aoi_geojson(job)
        except (ValueError, KeyError, TypeError) as exc:
            self.message.setText('Cannot export this job AOI: ' + str(exc))
            return
        filename = 'nereus_job_aoi.geojson'
        location, _filter = QFileDialog.getSaveFileName(
            self, 'Export saved job AOI', filename,
            'GeoJSON (*.geojson)')
        if not location:
            return
        try:
            # The job receipt is the source of truth, not the current map zoom.
            Path(location).write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError as exc:
            self.message.setText('Cannot write AOI GeoJSON: ' + str(exc))
            return
        self.message.setText('Saved the original Nereus job AOI to ' + location)

    def _reload_history(self, prefer=None):
        self._history = list_jobs(self.profile, self.project)
        previous = prefer or self.jobs.currentData()
        self.jobs.blockSignals(True)
        self.jobs.clear()
        for record in self._history:
            self.jobs.addItem(history_label(record), record['task_id'])
        if not self._history:
            self.jobs.addItem('No exports yet', None)
        if previous:
            for i in range(self.jobs.count()):
                if self.jobs.itemData(i) == previous:
                    self.jobs.setCurrentIndex(i)
                    break
        self.jobs.blockSignals(False)
        self._describe_job()
        self._refresh_navigation()

    def _selected_job(self):
        key = self.jobs.currentData()
        return next((job for job in self._history if job['task_id'] == key), None)

    def _describe_job(self, *_):
        job = self._selected_job()
        view = result_summary(job)
        state = job.get('state') if job else None
        palette = theme_tokens()
        status_color = (palette['success'] if state in ('COMPLETED', 'LOCAL_READY')
                        else palette['error'] if state in ('FAILED', 'CANCELLED')
                        else palette['text'])
        self.result_title.setText(view['title'])
        self.result_title.setStyleSheet(
            'font-size: 19px; font-weight: 700; color: {};'.format(status_color))
        self.result_subtitle.setText(view['subtitle'])
        if (state == 'LOCAL_READY' and job and job.get('kind') != 'diagnostics' and
                job.get('local_path') and
                str(Path(job['local_path']).expanduser().resolve()) in self._opened_local_paths):
            self.result_title.setText('Map ready in QGIS')
            self.result_subtitle.setText(
                'Candidate map loaded. Flood 1 = candidate, 0 = no candidate within assessed area; '
                '255 = excluded/unobserved. Permanent water needs a separate QA/source mask. '
                'Optional: Export flood map to create polygons and GIS files.')
        self.saved_result_note.setText(saved_result_label(job))
        self.saved_result_note.setVisible(bool(job))
        self.import_button.setText(view['action'])
        importing = (self._busy and self._job is not None and
                     str(getattr(self._job, 'name', '')).startswith('download'))
        if importing:
            self.result_title.setText('Importing into QGIS')
            self.result_subtitle.setText(
                'Downloading and verifying files; large exports may take time. '
                'A local mosaic will be created if needed.')
            self.import_button.setText('Importing…')
        can_import = view['can_import'] and not self._busy
        if state == 'LOCAL_READY' and job:
            can_import = can_import and Path(job.get('local_path', '')).is_file()
        self.import_button.setEnabled(can_import)
        self.import_button.setToolTip(
            'Downloads, verifies, mosaics if necessary, then loads the raster in QGIS.'
            if state == 'COMPLETED' else
            'Open the saved local raster in the QGIS map.'
            if state == 'LOCAL_READY' else
            'Import becomes available after the cloud export completes.')
        self.refresh_button.setVisible(view['show_refresh'])
        self.refresh_button.setEnabled(view['show_refresh'] and not self._busy)

        local_ready = (state == 'LOCAL_READY' and bool(job and job.get('local_path'))
                       and Path(job['local_path']).is_file())
        if state == 'LOCAL_READY' and not local_ready:
            self.result_title.setText('Local raster unavailable')
            self.result_title.setStyleSheet(
                'font-size: 19px; font-weight: 700; color: {};'.format(palette['error']))
            self.result_subtitle.setText(
                'The saved file is missing or moved. Check Run details for its path.')
        self.open_dir_button.setVisible(local_ready)
        self.open_dir_button.setEnabled(local_ready and not self._busy)
        is_diagnostics = bool(job and job.get('kind') == 'diagnostics')
        grid = (job.get('mosaic_grid_pixels') or []) if job else []
        evidence_within_limit = (
            len(grid) != 2 or int(grid[0]) * int(grid[1]) <= 25_000_000)
        evidence_ready = (
            local_ready and not is_diagnostics and self.on_import is not None
            and evidence_within_limit and not self._busy)
        if local_ready and not is_diagnostics and not evidence_within_limit:
            self.result_subtitle.setText(
                'Map ready. GIS export needs a clipped or downsampled raster '
                '(maximum 25 million pixels).')
        self.continue_button.setVisible(evidence_ready)
        self.continue_button.setEnabled(evidence_ready)
        if not evidence_within_limit:
            self.continue_button.setToolTip(
                'Map export is limited to 25 million pixels. Clip or downsample first.')

        can_diagnostics = (
            bool(job) and not is_diagnostics and state in ('LOCAL_READY','COMPLETED')
            and bool(job.get('parameters')) and not self._busy)
        can_report = (
            bool(job) and is_diagnostics and local_ready and
            bool(job.get('parent_task_id')) and not self._busy)
        self.diagnostics_button.setVisible(can_diagnostics)
        self.diagnostics_button.setEnabled(can_diagnostics)
        self.qa_report_button.setVisible(can_report)
        self.qa_report_button.setEnabled(can_report)
        has_advanced = bool(can_diagnostics or can_report)
        self.advanced_toggle.setVisible(has_advanced)
        if not has_advanced and self.advanced_toggle.isChecked():
            self.advanced_toggle.setChecked(False)
        self.advanced_section.setVisible(has_advanced and self.advanced_toggle.isChecked())

        review_note = None
        if job:
            counts = job.get('classes') if not is_diagnostics else None
            if counts:
                quality, note = result_status(counts)
                review_note = '{}. {}'.format(quality, note)
            if not evidence_within_limit:
                review_note = ((review_note + ' ' if review_note else '') +
                               'Evidence exceeds 25M pixels; clip or downsample.')
        self.job_status.setText(result_details(job, qa_status=review_note))
        self.export_aoi_button.setVisible(bool(job and
            isinstance(job.get('parameters'), dict) and
            job['parameters'].get('bbox')))
        self.export_aoi_button.setEnabled(not self._busy)
        self.result_details_toggle.setVisible(bool(job))
        if not job and self.result_details_toggle.isChecked():
            self.result_details_toggle.setChecked(False)
        self.details_section.setVisible(bool(job) and self.result_details_toggle.isChecked())

    def _refresh_status(self):
        job = self._selected_job()
        if not job or job.get('destination') == 'local':
            self.message.setText('Local file is already ready. Choose Add to QGIS.')
            return
        task_id = job['task_id']
        self.message.setText('Checking Earth Engine task status…')
        def done(info):
            record = dict(job)
            record['state'] = info['state']
            save_job(self.profile, record)
            self._reload_history(prefer=task_id)
            self.message.setText('Cloud export complete. Import it into QGIS.'
                                 if info['state'] == 'COMPLETED' else
                                 'Earth Engine status: {}'.format(info['state']))
        self._launch('refresh export status',
                     lambda: refresh_flood_job(self.project, task_id), done)

    def _poll_selected_job(self):
        if self._busy or self.stack.currentIndex() != 3:
            return
        job = self._selected_job()
        if job and job.get('destination') == 'drive' and job.get('state') in (
                'SUBMITTED', 'READY', 'RUNNING', 'UNKNOWN'):
            self._refresh_status()

    def _import_selected(self):
        job = self._selected_job()
        if not job:
            self.message.setText('No export selected.')
            return
        tiled = job.get('destination') == 'drive' and job.get('tile_count_estimate', 1) > 1
        if job['state'] == 'LOCAL_READY':
            if job.get('kind') == 'diagnostics':
                self._load_diagnostic_result(job.get('local_path'), reveal_map=True)
            else:
                self._load_local_result(job.get('local_path'), reveal_map=True)
            return
        if job['state'] != 'COMPLETED':
            self.message.setText('Google has not confirmed completion. Click Refresh status; '
                                 'a submitted task is not yet downloadable.')
            return
        target = QFileDialog.getExistingDirectory(self,
             'Choose a local folder for completed Google Drive GeoTIFF',
             str(Path.home() / 'Documents'))
        if not target:
            return
        prefix, task_id = job.get('file_prefix'), job['task_id']
        if not prefix:
            self.message.setText('This job has no saved Drive filename; use manual raster import.')
            return
        self.message.setText('Importing: download → verify → mosaic if needed → add to QGIS. Processing continues in the background.')
        def done(info):
            record = dict(job)
            record['local_path'] = info['path']
            record['state'] = 'LOCAL_READY'
            record['destination'] = 'local'
            record['classes'] = info.get('classes')
            record['source_tiles'] = info.get('source_tiles')
            record['mosaic_grid_pixels'] = info.get('mosaic_grid_pixels')
            record['qa_class_counts'] = info.get('qa_class_counts')
            save_job(self.profile, record)
            self._reload_history(prefer=task_id)
            if job.get('kind') == 'diagnostics':
                self._load_diagnostic_result(info['path'])
            else:
                self._load_local_result(info['path'])
        if job.get('kind') == 'diagnostics':
            self._launch('download SAR QA diagnostic tiles',
                lambda: import_tiled_export(self.project, task_id, prefix, target,
                    coverage_preflight=job.get('coverage_preflight'), diagnostics=True,
                     parent_task_id=job.get('parent_task_id'),
                     qa_method_version=job.get('qa_method_version')), done)
        elif tiled:
            self._launch('download and mosaic completed Drive tiles',
                lambda: import_tiled_export(self.project, task_id, prefix, target,
                    coverage_preflight=job.get('coverage_preflight')), done)
        else:
            self._launch('download completed Drive raster',
                lambda: import_completed_export(self.project, task_id, prefix, target,
                    coverage_preflight=job.get('coverage_preflight')), done)

    def _export_diagnostics(self):
        parent = self._selected_job()
        if not parent or parent.get('kind') == 'diagnostics' or parent.get('state') not in ('LOCAL_READY','COMPLETED'):
            self.message.setText('Select a completed flood result before exporting diagnostics.')
            return
        params = parent.get('parameters')
        if not isinstance(params, dict):
            self.message.setText('This legacy job has no verified source parameters; re-run a traceable analysis.')
            return
        try:
            check_diagnostic_budget(params)
        except (ValueError, TypeError, KeyError) as exc:
            self.message.setText('Cannot export SAR QA: ' + str(exc))
            return
        # No second active job, and no duplicate for the current QA method.
        # A completed pre-v0.12.18 QA can be re-exported for the SAME flood
        # parent without paying for another flood analysis. This needs a
        # separate explicit analyst confirmation and consumes cloud quota.
        earlier = find_blocking_diagnostic(list_jobs(self.profile, self.project),
                                            parent['task_id'])
        if earlier:
            self.message.setText('SAR QA export already exists for this flood result ({}: {}). '
                                 'Select it in Results; do not resubmit blindly.'.format(
                                     earlier['task_id'], earlier['state']))
            self._reload_history(prefer=earlier['task_id'])
            return
        question = ('Generate an ADDITIONAL Google Earth Engine Drive task with 4 SAR QA bands? '
                    'This uses the same Before/After scenes and may consume cloud quota or incur charges. '
                    'Before, After and change bands are signed centi-dB (multiply by 0.01 to obtain dB). '
                    'QA band codes: 0=no candidate, 1=candidate, 2=historic water, 3=slope exclusion, '
                    '4=DEM unavailable, 5=excluded/unresolved (SAR observed); '
                    '-32768=NoData. Review diagnostic results before interpretation. Continue?')
        if QMessageBox.question(self, 'Export SAR diagnostics?', question,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.message.setText('Submitting extra SAR QA diagnostics batch task…')
        def done(info):
            receipt = {'task_id': info['task_id'], 'cloud_project': self.project,
                       'submitted_utc': datetime.now(timezone.utc).isoformat(),
                       'file_prefix': info['file_prefix'], 'drive_folder': EXPORT_FOLDER,
                       'parameters': params, 'state': 'SUBMITTED',
                       'tile_count_estimate': info.get('tile_count_estimate', 1),
                       'diagnostic_bands': list(QA_BANDS), 'kind': 'diagnostics',
                       'qa_method_version': QA_METHOD_VERSION,
                       'parent_task_id': parent['task_id'], 'destination': 'drive',
                       'validation': 'UNVERIFIED',
                       'coverage_preflight': parent.get('coverage_preflight')}
            save_job(self.profile, receipt)
            self._reload_history(prefer=info['task_id'])
            self.message.setText('Diagnostic QA task submitted. Wait for COMPLETED, then download and review layers.')
            self._refresh_status()
        self._launch('submit optional SAR QA task',
            lambda: submit_diagnostic_job(params), done)

    def _generate_qa_report(self):
        job = self._selected_job()
        if (self._busy or not job or job.get('kind') != 'diagnostics' or
                job.get('state') != 'LOCAL_READY' or not job.get('parent_task_id')):
            self.message.setText('Select a downloaded, completed SAR diagnostic result first.')
            return
        path = job.get('local_path')
        if not path or not Path(path).is_file():
            self.message.setText('Diagnostic GeoTIFF is missing; download it first.')
            return
        folder = QFileDialog.getExistingDirectory(
            self, 'Select SAR QA PDF/CSV output folder', str(Path(path).parent))
        if not folder:
            return
        task_id, parent_id = job['task_id'], job['parent_task_id']
        self.message.setText('Scanning SAR QA class areas in a background task...')
        def done(document):
            # QTextDocument/QPrinter are GUI objects: render only on main QGIS thread.
            created = publish_sar_qa_report(document, folder)
            saved = dict(job)
            saved['qa_report_folder'] = str(created)
            save_job(self.profile, saved)
            self._reload_history(prefer=task_id)
            self.message.setText('SAR QA report saved: ' + str(created) +
                '. Class areas approximate; NOT flood accuracy or AOI polygon coverage.')
        self._launch('scan SAR QA class statistics',
            lambda: prepare_sar_qa_report(path, task_id=task_id,
                                          parent_task_id=parent_id,
                                          cloud_project=self.project), done)

    def _load_diagnostic_result(self, path, *, reveal_map=False):
        if not path or not Path(path).is_file():
            self.message.setText('SAR QA GeoTIFF is missing. Download completed diagnostics first.')
            return
        try:
            info = add_diagnostics_to_qgis(path, iface=self.iface, zoom=reveal_map)
            self.message.setText('SAR QA opened: {} layers, {}. First three bands use dB ×100; '
                                 'QA classes 0/1/2/3/4/5, NoData -32768. Review before interpretation.'.format(
                                     info['layers'], 'reused' if info['reused'] else 'added'))
        except Exception as exc:
            self.message.setText('Cannot open SAR diagnostics: ' + str(exc))

    def _open_output_dir(self):
        job = self._selected_job()
        if not job or not job.get('local_path'):
            self.message.setText('No local file for this run yet.')
            return
        from qgis.PyQt.QtCore import QUrl
        from qgis.PyQt.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(job['local_path']).parent)))

    def _load_local_result(self, path, *, reveal_map=False):
        if not path or not Path(path).is_file():
            self.message.setText('Local GeoTIFF is missing; choose another result.')
            return
        try:
            counts = verify_geotiff(path)
            layer = QgsRasterLayer(path, 'Ourdo · Flood candidates (review required)')
            if not layer.isValid():
                raise ValueError('QGIS could not read this GeoTIFF.')
            apply_flood_style(layer)
            project = QgsProject.instance()
            existing = next((item for item in project.mapLayers().values()
                             if isinstance(item, QgsRasterLayer) and item.isValid() and
                             Path(item.source().split('|')[0]).expanduser().resolve() ==
                             Path(path).expanduser().resolve()), None)
            if existing is not None:
                # Reuse an existing map layer rather than stacking duplicates
                # every time the operator clicks Open in QGIS.
                layer = existing
                apply_flood_style(layer)
            else:
                project.addMapLayer(layer)
            canvas = self.iface.mapCanvas()
            # Raster extent is expressed in raster CRS, not necessarily map CRS.
            # Passing it directly to the canvas may zoom to the wrong place.
            try:
                extent = QgsCoordinateTransform(
                    layer.crs(), canvas.mapSettings().destinationCrs(),
                    project.transformContext()).transformBoundingBox(layer.extent())
                if not extent.isEmpty():
                    canvas.setExtent(extent)
            except Exception as zoom_error:
                QgsMessageLog.logMessage('Flood layer loaded, but zoom failed: ' + type(zoom_error).__name__,
                                         'Ourdo Earth Engine', Qgis.Warning)
            canvas.refresh()
            # Download completion also calls this method. Only an explicit
            # "Open in QGIS" click should hide the workflow or shift focus.
            if reveal_map:
                if not self.dock_host:
                    self.hide()
                    parent = self.parent()
                    if isinstance(parent, QDialog):
                        parent.hide()
                QTimer.singleShot(0, lambda: (
                    self.iface.mainWindow().raise_(),
                    self.iface.mainWindow().activateWindow()))
            state, note = result_status(counts)
            self._opened_local_paths.add(str(Path(path).expanduser().resolve()))
            self.message.setText('Map ready in QGIS · {} · candidate pixels: {:,}, '
                                 'assessed pixels: {:,}, excluded/NoData: {:,}. {} '
                                 'Permanent water requires separate QA/source data.'.format(
                state, counts[1], counts[0]+counts[1], counts[255], note))
            self._describe_job()
        except Exception as exc:
            self.message.setText('Cannot import raster: ' + str(exc))

    def _continue_to_evidence(self):
        job = self._selected_job()
        if not job or job.get('kind') == 'diagnostics' or job.get('state') != 'LOCAL_READY' or self.on_import is None:
            self.message.setText('Import and review a completed local raster first.')
            return
        path = job.get('local_path')
        if not path or not Path(path).is_file():
            self.message.setText('Local raster is missing; import it before evidence review.')
            return
        try:
            counts = verify_geotiff(path)
            status, _ = result_status(counts)
            if status == 'INSUFFICIENT_EVIDENCE':
                self.message.setText('No observed pixels. Cannot export a flood map package.')
                return
        except Exception as exc:
            self.message.setText('Raster validation failed: ' + str(exc))
            return
        if self.dock_host:
            self.dock_host.hide()  # keep canvas available behind Evidence form
        else:
            self.hide()
        try:
            self.on_import(path)
        finally:
            if self.dock_host:
                self.dock_host.show()
            else:
                self.show()
                self.raise_()

    def _area_error(self):
        if self.aoi is None:
            return 'Select an AOI first: draw on the map, choose a polygon, or enter coordinates.'
        plan = aoi_export_plan(self.aoi['bbox'], self.scale.currentData())
        if plan['bbox_km2'] > MAX_BATCH_BBOX_KM2:
            return ('AOI bbox {:,.0f} km² exceeds {:,} km² batch UAT limit. '
                    'Reduce the AOI.'.format(plan['bbox_km2'],MAX_BATCH_BBOX_KM2))
        if plan['estimated_pixels'] > MAX_BATCH_PIXELS:
            return ('AOI has approximately {:,} pixels at {} m (batch max {:,}). '
                    'Change resolution to 20/30 m or draw a smaller area.'.format(
                        plan['estimated_pixels'], plan['scale_m'],MAX_BATCH_PIXELS))
        return None

    def _analysis_error(self):
        area_error = self._area_error()
        if area_error:
            return area_error
        try:
            validate_flood_job(**self._analysis_options())
        except (ValueError, TypeError, KeyError) as exc:
            return str(exc)
        return None

    def _refresh_navigation(self):
        # Keep stage buttons, Next and Run consistent with validated prerequisites.
        if not hasattr(self, 'message'):
            return
        index = self.stack.currentIndex()
        ready_area = self._area_error() is None
        analysis_error = self._analysis_error() if ready_area else self._area_error()
        ready_analysis = analysis_error is None
        has_results = bool(self._history)
        checked = self._coverage_current()
        observed_overlap = (float(self._coverage_result.get('overlap_pct', 0))
                            if checked else 0.0)
        covered = checked and observed_overlap > 0
        for i, button in enumerate(self.step_buttons):
            available = (i == 0 or i == 1 and ready_area or
                         i == 2 and ready_analysis and covered or
                         i == 3 and has_results)
            button.setEnabled(available and i != index)
        if index == 0:
            self.next.setEnabled(ready_area)
            self.next.setToolTip(self._area_error() or 'Continue to imagery search.')
        elif index == 1:
            self.next.setEnabled(ready_analysis and covered and not self._busy)
            self.next.setToolTip(analysis_error or
                ('Check Before/After AOI coverage before continuing.' if not covered
                 else 'Review analysis settings.'))
        elif index == 2:
            # Results are independent job history, not a wizard Next shortcut.
            self.next.setEnabled(False)
            self.next.setToolTip('Use the Results tab for previous jobs, or run the analysis.')
        plan = aoi_export_plan(self.aoi['bbox'], self.scale.currentData()) if self.aoi else None
        # Recommend Drive for oversized direct downloads; never change the
        # user's selected destination implicitly after they reach Analyze.
        if index != 2 and plan and not plan['direct_eligible'] and self.destination.currentData() == 'local':
            self.destination.blockSignals(True)
            self.destination.setCurrentIndex(1)
            self.destination.blockSignals(False)
            self.directory.setVisible(False)
            self.folder_button.setVisible(False)
            self.run_button.setText('Submit export to Google Drive')
        local_selected = self.destination.currentData() == 'local'
        local_folder_ok = not local_selected or Path(self.directory.text()).expanduser().is_dir()
        local_size_ok = not local_selected or bool(plan and plan['direct_eligible'])
        self.run_button.setEnabled(ready_analysis and covered and local_folder_ok and local_size_ok and not self._busy)
        self.coverage_button.setEnabled(ready_analysis and not self._busy)
        self._update_aoi_limits()
        if index == 3:
            self._describe_job()
        if index == 2:
            if analysis_error:
                self.analysis_feedback.setText(analysis_error)
            elif not covered:
                self.analysis_feedback.setText('Check Before/After AOI coverage first. At least some shared observation is required.')
            elif not local_size_ok:
                self.analysis_feedback.setText('Direct download limit: 25 million pixels / 9,500 per side / 29 MiB. Change resolution or use Drive batch export.')
            elif not local_folder_ok:
                self.analysis_feedback.setText('Choose an existing local output folder.')
            else:
                self.analysis_feedback.setText('Inputs are valid. Review and run the analysis.')

    def _go(self, index):
        if index == 1:
            issue = self._area_error()
            if issue:
                self.message.setText(issue)
                return
        if index == 2:
            if not self._coverage_current():
                self.message.setText('Check Before/After AOI coverage before opening Analyze.')
                return
            if float(self._coverage_result.get('overlap_pct', 0)) <= 0:
                self.message.setText('No shared observed coverage. Change periods/track/scene pair or AOI.')
                return
            validated = self._preview()
            if validated is None:
                self.message.setText(self.summary.text())
                return
        if index == 3 and not self._history:
            self.message.setText('No result yet. Run an analysis first.')
            return
        self.stack.setCurrentIndex(index)
        if index == 2 and self.aoi is not None:
            plan = aoi_export_plan(self.aoi['bbox'], self.scale.currentData())
            if not plan['direct_eligible'] and self.destination.currentData() == 'local':
                self.destination.setCurrentIndex(1)
        page = self.stack.currentWidget()
        if isinstance(page, QgsScrollArea):
            page.verticalScrollBar().setValue(0)
        self.back.setText('← Connection' if index == 0 else '← Back')
        self.next.setText('Next →')
        self.next.setVisible(index in (0, 1))
        self._refresh_navigation()

    def _valid_pair(self):
        try:
            scene_pair(self.before.currentData(), self.after.currentData())
            return True
        except (ValueError, TypeError, KeyError):
            return False

    def _next(self):
        self._go(min(3, self.stack.currentIndex() + 1))

    def _back(self):
        step = self.stack.currentIndex()
        if step:
            self._go(step - 1)
        else:
            if self.dock_host:
                self.dock_host.show_setup()
            else:
                self.hide()
                if isinstance(self.parent(), QDialog):
                    self.parent().show()
                    self.parent().raise_()

    def _invalidate_results(self, *_):
        if hasattr(self, 'coverage_status') and not self._coverage_current():
            self.coverage_status.setText('Coverage not checked for current AOI and imagery selection.')
        if hasattr(self, 'summary'):
            self.summary.setText('Check the AOI and Before/After selection before analysis.')
        self._refresh_navigation()

    def _launch(self, name, worker, complete):
        """Main-thread task lifecycle recovery; never probe an expired QgsTask wrapper."""
        if self._busy:
            return
        self._busy = True
        self._activity_step = 0
        self.activity.show()
        self.activity.setToolTip('Working in the background. Duration depends on Earth Engine and network.')
        for widget in (self.run_button, self.search_button, self.period_search, self.refresh_button,
                       self.import_button, self.continue_button, self.draw_button, self.map_button,
                       self.layer_button, self.manual_button,
                       self.coverage_button, self.save_workspace_button, self.load_workspace_button,
                       self.diagnostics_button, self.qa_report_button):
            widget.setEnabled(False)
        job = GfmJobState(name)
        self._job = job
        manager = QgsApplication.taskManager()

        def finished(error=None):
            if self._job is not job:
                return
            if job.native_removed and not job.worker_started.is_set():
                job.error = RuntimeError('QGIS removed the task before it started.')
                job.worker_done.set()
            if not job.worker_done.is_set() or not job.claim_finalization():
                return
            self._timer.stop()
            self._job = None
            self._job_finalizer = None
            job.release_task_reference()
            self._task = None
            try:
                manager.taskAboutToBeDeleted.disconnect(task_deleted)
            except (RuntimeError, TypeError):
                pass
            self._busy = False
            self.activity.hide()
            for widget in (self.run_button, self.search_button, self.period_search, self.refresh_button,
                           self.import_button, self.continue_button, self.draw_button, self.map_button,
                           self.layer_button, self.manual_button,
                       self.coverage_button, self.save_workspace_button, self.load_workspace_button,
                       self.diagnostics_button, self.qa_report_button):
                widget.setEnabled(True)
            try:
                issue = job.error if job.error is not None else error
                if issue is not None:
                    if name == 'check AOI observed coverage':
                        self.coverage_status.setText('Coverage check failed. Read the error below and retry after correcting imagery or account.')
                    if name == 'find matching Sentinel-1 tracks':
                        self.period_status.setText('Track search failed. Check the error below, account access, and dates; no export was submitted.')
                    if isinstance(issue, (ValueError, DriveImportError)):
                        self.message.setText(str(issue))
                    elif isinstance(issue, TypeError):
                        self.message.setText('Analysis integration error (TypeError) during {}. '
                            'Check QGIS Log Messages → Ourdo Earth Engine; no export was confirmed.'.format(name))
                    else:
                        self.message.setText(explain_error(issue))
                    # Log only exception type and originating module/line; raw
                    # exception texts can contain signed URLs or OAuth details.
                    import traceback
                    site = traceback.extract_tb(issue.__traceback__)
                    hint = '{}:{}'.format(Path(site[-1].filename).name, site[-1].lineno) if site else 'unknown'
                    QgsMessageLog.logMessage('GEE {} failed: {} at {}'.format(name, type(issue).__name__, hint),
                                             'Ourdo Earth Engine', Qgis.Warning)
                else:
                    # A successful request supersedes any old transient network
                    # error shown in the persistent footer. Callback may set a
                    # more specific success note.
                    self.message.setText('')
                    complete(job.result)
            except Exception as exc:
                self.message.setText('Result handling failed: ' + type(exc).__name__)
                QgsMessageLog.logMessage('GEE finish {} failed: {}'.format(name, type(exc).__name__),
                                         'Ourdo Earth Engine', Qgis.Warning)
            finally:
                self._refresh_navigation()
                self._describe_job()

        def task_deleted(task_id):
            if self._job is job and job.note_native_deletion(task_id):
                finished()
        manager.taskAboutToBeDeleted.connect(task_deleted)
        self._job_finalizer = finished
        self._timer.start()
        try:
            task = QgsTask.fromFunction('Ourdo GEE — ' + name,
                       lambda task: job.run(worker), on_finished=lambda err, value: finished(err))
            task_id = manager.addTask(task)
            job.retain_task(task, task_id)
            self._task = task
        except Exception as exc:
            job.error = exc
            job.worker_done.set()
            finished()

    def _finish_if_done(self):
        if self._job is not None and self._job_finalizer is not None:
            if self._busy:
                self._activity_step = (self._activity_step + 1) % 4
                label = self._job.name if hasattr(self._job, 'name') else 'Processing'
                self.activity.setToolTip(
                    'Running {}{} — QGIS is waiting for the background task.'.format(
                        label, '.' * self._activity_step))
            self._job_finalizer()

    def closeEvent(self, event):
        # Prevent a hidden active map tool from intercepting later QGIS clicks.
        if self._map_tool is not None:
            try:
                canvas = self.iface.mapCanvas()
                if self._previous_tool is not None:
                    canvas.setMapTool(self._previous_tool)
                else:
                    canvas.unsetMapTool(self._map_tool)
            except RuntimeError:
                pass
            self._map_tool = None
            self._previous_tool = None
        if isinstance(self.parent(), QDialog) and not self.parent().isVisible():
            # Restore the connection screen only when the operator explicitly
            # closes this workflow, not while they are inspecting the map.
            self.parent().show()
        self._map_parent_was_visible = False
        super().closeEvent(event)
