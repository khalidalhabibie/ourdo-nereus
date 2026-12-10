"""QGIS menu action and a compact form for flood evidence extraction."""
import json
import sys
import threading
from tempfile import TemporaryDirectory

from pathlib import Path

from qgis.PyQt.QtCore import QDate, Qt, QUrl, QObject, pyqtSignal, pyqtSlot, QTimer
from qgis.PyQt.QtGui import QDesktopServices, QPalette, QIcon
from qgis.PyQt.QtWidgets import (
    QAction, QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSpinBox, QVBoxLayout, QApplication, QGridLayout, QGroupBox, QWidget, QProgressBar,
    QScrollArea, QFrame,
)
from qgis.core import (QgsMapLayerType, QgsProject, QgsWkbTypes, QgsMessageLog, Qgis,
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsRasterLayer, QgsVectorLayer,
    QgsMapLayerProxyModel, QgsTask, QgsApplication)
from .validation import inspect_output_folder, validate_request
from qgis.gui import QgsMapLayerComboBox
from .ui_defaults import (demo_inputs, source_is_ready, DEMO_SOURCE, DEMO_DATE,
    detect_known_sar_demo, validate_known_sar_demo_configuration)

from .processing import run_analysis
from .log_safety import safe_exception_label, safe_failure_message
from .evidence_background import prepare_large_evidence, EvidenceCancelled
from .evidence_finalize import CooperativeFinalization, iter_finalize_windowed
from .gfm_stac import search_gfm, validate_bbox
from .gfm_import import import_gfm_tile, read_provenance, GfmImportCancelled
from .gfm_task_state import GfmJobState
from .input_workflows import LOCAL_MASK, GFM, validate_local_mask_path
from .gee_workflow import bbox_geometry, render_gee_script
from .local_sar import process_local_pair, validate_pair, validate_bbox as validate_local_bbox, read_sar_provenance
from .snap_grd import preprocess_grd_pair, verify_safe_pair
from .gee_workspace_dock import OurdoFloodDock
from .gee_drive_import import read_gee_provenance, DriveImportError
from .evidence_prefill import prefill_from_provenance
from .ourdo_theme import (add_ourdo_header, compact_dock_form, mark_ourdo_button, style_ourdo_dialog, theme_tokens)


class LocalSarProgressDialog(QDialog):
    """Keep the processing UI alive until its QGIS task has finished.

    Prevent Escape and window-close from destroying UI widgets used by the
    task's main-thread completion callback. No cancellation is promised for
    steps (such as GDAL warps) that cannot yet honour it reliably.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.processing = False
        self.completion_allowed = False

    def accept(self):
        # Enter cannot silently dismiss the setup before a result exists.
        if not self.processing and self.completion_allowed:
            super().accept()

    def reject(self):
        if not self.processing:
            super().reject()

    def closeEvent(self, event):
        if self.processing:
            event.ignore()
        else:
            super().closeEvent(event)


class GfmTaskEvents(QObject):
    """Worker-only Qt signals: never manipulate GUI widgets from a QgsTask."""

    step = pyqtSignal(str)
    raster_percent = pyqtSignal(float)
    validation_percent = pyqtSignal(float)


class GfmProgressDialog(QDialog):
    """Keep GFM job status visible in a non-modal dialog with safe close guards.

    QgsTask runs in the background, while this dialog remains on screen with an
    indeterminate status. Esc/window close cannot delete widgets during a task.
    Completion is explicit: the user chooses Continue to evidence.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.processing = False
        self.completion_allowed = False
        self.status_label = None
        self.progress_bar = None
        self.current_stage = 0
        self.step_description = ""
        self.cancellation_requested = False

    @pyqtSlot(str)
    def show_stage(self, message):
        if not self.processing or self.cancellation_requested:
            return
        if message.startswith('Step 2/4'):
            self.current_stage = 2
        elif message.startswith('Step 3/4'):
            self.current_stage = 3
        elif message.startswith('Step 4/4'):
            self.current_stage = 4
        else:
            self.current_stage = 1
        self.step_description = message
        if self.current_stage != 2:
            self.progress_bar.setRange(0, 0)
        self.status_label.setText(message)

    @pyqtSlot(float)
    def show_raster_percent(self, amount):
        if not self.processing or self.cancellation_requested or self.current_stage != 2:
            return
        value = max(0, min(100, int(amount)))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(value)
        self.status_label.setText(self.step_description + ' — ' + str(value) +
                                  '% of raster clipping (not total import)')

    @pyqtSlot(float)
    def show_validation_percent(self, amount):
        if not self.processing or self.cancellation_requested or self.current_stage != 3:
            return
        value = max(0, min(100, int(amount)))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(value)
        self.status_label.setText('Step 3/4 — Checking local raster classes: ' + str(value) +
                                  '% of validation (not total import)')

    def accept(self):
        if not self.processing and self.completion_allowed:
            super().accept()

    def reject(self):
        if not self.processing:
            super().reject()

    def closeEvent(self, event):
        if self.processing:
            event.ignore()
        else:
            super().closeEvent(event)


class EvidenceTaskEvents(QObject):
    """Thread-safe emission only; QGIS widgets are updated on the UI thread."""
    changed = pyqtSignal(str, int)


class FloodExtentPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.gfm_action = None
        self.local_action = None
        self.gee_action = None
        self.local_pair_action = None
        self.raw_grd_action = None
        self.gee_connection_action = None
        self._gee_dialog = None
        self._gee_dock = None
        self._gfm_dialog = None
        self._gfm_session = None
        self._gfm_cancel_hook = None
        self._evidence_job = None
        self._unloading = False
        self._local_sar_cancellations = set()

    def initGui(self):
        """Keep the QGIS Plugins menu to ONE entry point."""
        # The Plugin Manager and toolbar use the same approved Ourdo Tail Curve icon.
        icon_path = Path(__file__).resolve().parent / 'assets' / 'plugin_icon.png'
        self.action = QAction(QIcon(str(icon_path)), "Ourdo Nereus — Open…", self.iface.mainWindow())
        self.action.triggered.connect(self.open_workspace)
        self.iface.addPluginToMenu("&Ourdo Nereus", self.action)
        self.iface.addToolBarIcon(self.action)

    def unload(self):
        self._unloading = True
        for request in tuple(self._local_sar_cancellations):
            request.set()  # Worker observes cancellation at safe GDAL checkpoints.
        if self._evidence_job is not None:
            # Never touch a possibly deleted QgsTask C++ wrapper. Request a
            # cooperative stop and keep the progress dialog alive until finished.
            self._evidence_job['cancel'].set()
        if self.action:
            self.iface.removePluginMenu("&Ourdo Nereus", self.action)
            self.iface.removeToolBarIcon(self.action)
        if self._gee_dock is not None:
            dock = self._gee_dock
            self._gee_dock = None
            self.iface.removeDockWidget(dock)
            dock.begin_shutdown()  # Keeps embedded widgets alive until task completion.
        if self._gee_dialog is not None:
            self._gee_dialog.close()
            self._gee_dialog = None
        if self._gfm_dialog is not None:
            if self._gfm_dialog.processing:
                # Native QgsTaskWrapper may already have been deleted by QGIS.
                if callable(self._gfm_cancel_hook):
                    self._gfm_cancel_hook()
            else:
                self._gfm_dialog.close()
                self._gfm_dialog = None

    def open_workspace(self, _checked=False):
        """One stable entry point; don't hide a running processing session."""
        if self._unloading:
            return
        if self._gee_dock is None:
            self._gee_dock = OurdoFloodDock(
                self.iface, on_import=self._import_cloud_mask,
                on_back=self.open_workspace, on_route=self._dock_route)
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self._gee_dock)
        active_form = self._gee_dock.form_dialog
        if active_form is not None and getattr(active_form, 'processing', False):
            self._gee_dock.show()
            self._gee_dock.raise_()
            return
        if self._gee_dock.cloud is not None and self._gee_dock.cloud._busy:
            self._gee_dock.show()
            self._gee_dock.raise_()
            return
        self._gee_dock.show_home()

    def _dock_route(self, route):
        if self._unloading:
            return
        dispatch = {
            'gee': self.gee_connection,
            'pair': lambda: self.local_sar_dialog(False),
            'grd': lambda: self.local_sar_dialog(True),
            'gfm': self.import_gfm,
            'mask': self.run,
            'polygon_review': self.review_polygons,
            'legacy': self.prepare_gee,
        }
        handler = dispatch.get(route)
        if handler is None:
            raise ValueError('Unknown Ourdo workflow.')
        handler()

    def review_polygons(self, _checked=False):
        """Review candidate polygons without changing the source flood result."""
        from .polygon_review_ui import make_polygon_review_dialog
        dialog = make_polygon_review_dialog(self.iface)
        self._dock_form(dialog, 'polygon_review')

    def _dock_form(self, dialog, route):
        if self._gee_dock is None:
            self.open_workspace()
        self._gee_dock.host_dialog(dialog, route)
        dialog.finished.connect(lambda result, form=dialog: self._dock_form_finished(form))

    def _dock_form_finished(self, dialog):
        if self._gee_dock is not None and self._gee_dock.form_dialog is dialog:
            # Deferred teardown: callbacks consuming form values run first.
            QTimer.singleShot(0, lambda: self._release_if_current(dialog))

    def _release_if_current(self, dialog):
        if self._gee_dock is not None and self._gee_dock.form_dialog is dialog:
            self._gee_dock.release_form()

    def choose_input(self, _checked=False):
        """Three main routes; advanced choices appear only when needed."""
        dialog = QDialog(self.iface.mainWindow())
        style_ourdo_dialog(dialog)
        dialog.setWindowTitle("Ourdo Nereus — Choose workflow")
        dialog.resize(580, 380)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        add_ourdo_header(layout, dialog, "NEREUS", "Choose a GIS workflow")
        actions = [None]
        choices = [
            ("Create flood map", "Guided Sentinel-1 analysis via GEE (requires account/project)", "satellite"),
            ("Review existing map", "Classified GeoTIFF, QA interpretation, GIS export", "mask"),
            ("Import Copernicus GFM (advanced)", "One observation/tile; full AOI coverage is not guaranteed", "gfm"),
        ]
        for label, explanation, key in choices:
            button = QPushButton(label)
            mark_ourdo_button(button, "workflow")
            button.setMinimumHeight(49)
            button.setToolTip(explanation)
            button.clicked.connect(lambda checked=False, k=key: (actions.__setitem__(0, k), dialog.accept()))
            layout.addWidget(button)
        advanced = QPushButton("Legacy: GEE script export")
        advanced.setToolTip("Generate a script for the external Earth Engine Code Editor.")
        advanced.clicked.connect(lambda: (actions.__setitem__(0, 'legacy'), dialog.accept()))
        layout.addWidget(advanced)
        cancel = QDialogButtonBox(QDialogButtonBox.Cancel)
        cancel.rejected.connect(dialog.reject)
        layout.addWidget(cancel)
        if dialog.exec_() != QDialog.Accepted:
            return
        if actions[0] == 'mask':
            self.run()
        elif actions[0] == 'gfm':
            self.import_gfm()
        elif actions[0] in ('satellite', 'legacy'):
            self._choose_sar_method(legacy=actions[0] == 'legacy')

    def _choose_sar_method(self, legacy=False):
        dialog = QDialog(self.iface.mainWindow())
        style_ourdo_dialog(dialog)
        dialog.setWindowTitle("Ourdo — Sentinel-1 processing methods")
        dialog.resize(610, 335)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        add_ourdo_header(layout, dialog, "Sentinel-1 processing", "Choose cloud or local analysis")
        selected = [None]
        options = ([('Google Earth Engine', 'gee'),
                    ('Local SAR · calibrated TIFFs', 'pair'),
                    ('Raw Sentinel-1 GRD · SNAP', 'grd')]
                   if not legacy else [('Generate Earth Engine script', 'script')])
        for label, key in options:
            button = QPushButton(label)
            mark_ourdo_button(button, "workflow")
            button.setMinimumHeight(47)
            button.clicked.connect(lambda checked=False, k=key: (selected.__setitem__(0, k), dialog.accept()))
            layout.addWidget(button)
        back_requested = [False]
        back = QPushButton("← Back to workflows")
        back.clicked.connect(lambda: (back_requested.__setitem__(0, True), dialog.reject()))
        cancel = QDialogButtonBox(QDialogButtonBox.Cancel)
        cancel.rejected.connect(dialog.reject)
        footer = QHBoxLayout()
        footer.addWidget(back)
        footer.addStretch(1)
        footer.addWidget(cancel)
        layout.addLayout(footer)
        if dialog.exec_() != QDialog.Accepted:
            if back_requested[0]:
                QTimer.singleShot(0, self.open_workspace)
            return
        if selected[0] == 'gee':
            self.gee_connection()
        elif selected[0] == 'pair':
            self.local_sar_dialog(False)
        elif selected[0] == 'grd':
            self.local_sar_dialog(True)
        elif selected[0] == 'script':
            self.prepare_gee()

    def gee_connection(self, _checked=False):
        """Stage 1 integrated Earth Engine setup; no browser Code Editor handoff."""
        if self._gee_dock is None:
            self.open_workspace()
        self._gee_dock.show_setup()

    def _import_cloud_mask(self, filename):
        """Called from QGIS main thread after Stage 3 verified local TIFF."""
        if self._unloading:
            return
        path = Path(filename).expanduser().resolve()
        layer = next((item for item in QgsProject.instance().mapLayers().values()
                      if isinstance(item, QgsRasterLayer) and
                      Path(item.source().split('|')[0]).expanduser().resolve() == path
                      and item.isValid()), None)
        if layer is None:
            layer = QgsRasterLayer(str(path), 'Ourdo · Flood candidates (review required)')
            if not layer.isValid() or layer.bandCount() != 1:
                QMessageBox.warning(self.iface.mainWindow(), 'Ourdo GEE import',
                                    'The validated GeoTIFF cannot be loaded by QGIS.')
                return
            from .flood_presentation import apply_flood_style
            apply_flood_style(layer)
            QgsProject.instance().addMapLayer(layer)
        self.run(selected_raster_id=layer.id())

    def local_sar_dialog(self, raw=False):
        """Both local routes share one detector and run through QgsTask."""
        dialog = LocalSarProgressDialog(self.iface.mainWindow())
        style_ourdo_dialog(dialog)
        dialog.setWindowTitle("Ourdo — local Sentinel-1 detection (GRD/SNAP)" if raw
                              else "Ourdo — local calibrated SAR before/after detection")
        dialog.resize(770, 680)
        root_layout = QVBoxLayout(dialog)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(9)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget(scroll)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 3, 0)
        layout.setSpacing(10)
        scroll.setWidget(body)
        root_layout.addWidget(scroll, 1)
        add_ourdo_header(layout, dialog, "Local SAR", "Before / after change detection")
        title = QLabel("Raw GRD · ESA SNAP" if raw else "Before / after calibrated GeoTIFFs")
        title.setWordWrap(True)
        layout.addWidget(title)
        if not raw:
            sample_button = QPushButton("Load sample SAR pair… (synthetic test)")
            sample_button.setToolTip("Select the extracted 07-LOCAL-SAR-DEMO folder. This test dataset is NOT Sentinel-1 observation data.")
            layout.addWidget(sample_button)
        form = QFormLayout()
        form.setVerticalSpacing(10)
        if self._gee_dock is not None:
            compact_dock_form(form)

        def pick_field(name):
            field = QLineEdit()
            row = QHBoxLayout()
            row.addWidget(field, 1)
            field.setMinimumWidth(0)
            pick = QPushButton("File…")
            def pick_file():
                pattern = "Sentinel-1 SAFE archive (*.zip *.safe);;All Files (*)" if raw else "GeoTIFF (*.tif *.tiff)"
                filename, _ = QFileDialog.getOpenFileName(dialog, "Select "+name, str(Path.home()), pattern)
                if filename:
                    field.setText(filename)
            pick.clicked.connect(pick_file)
            row.addWidget(pick, 0)
            if raw:
                folder = QPushButton("SAFE…")
                folder.clicked.connect(lambda: field.setText(
                    QFileDialog.getExistingDirectory(dialog,"Select Sentinel-1 .SAFE folder",str(Path.home())) or field.text()))
                row.addWidget(folder)
            form.addRow(name, row)
            return field

        before = pick_field("Before")
        after = pick_field("After")
        region_choice = QComboBox()
        if raw:
            region_choice.addItem("Current QGIS map extent — zoom to your AOI", "canvas")
        else:
            region_choice.addItem("Before GeoTIFF footprint (recommended; no map loading)", "before")
            region_choice.addItem("Current QGIS map extent (advanced; for cropping)", "canvas")
        form.addRow("Area (AOI)", region_choice)
        now = QDate.currentDate()
        before_date = QDateEdit(now.addDays(-14))
        after_date = QDateEdit(now.addDays(-1))
        for datebox in (before_date, after_date):
            datebox.setCalendarPopup(True)
            datebox.setDisplayFormat("yyyy-MM-dd")
        if not raw:
            form.addRow("Before date", before_date)
            form.addRow("After date", after_date)
        polarization = QComboBox()
        polarization.addItems(["VH", "VV"])
        form.addRow("Polarization", polarization)
        polarization.setToolTip("Both scenes must use the same VV/VH polarization.")
        orbit = QComboBox()
        orbit.addItems(["DESCENDING", "ASCENDING"])
        relative = QSpinBox()
        relative.setRange(1, 175)
        relative.setValue(1)
        if not raw:
            form.addRow("Orbit pass", orbit)
            form.addRow("Relative orbit", relative)
            relative.setToolTip("Use the same verified relative orbit in both scenes (1–175).")
        units = QComboBox()
        units.addItems(["db", "linear"])
        if not raw:
            form.addRow("SAR units", units)
            units.setToolTip("Input calibrated backscatter: dB or linear sigma0.")
        gpt = QLineEdit()
        if raw:
            gpt.setPlaceholderText("Path to SNAP GPT (optional if on PATH)")
            gpt_browse = QPushButton("Find SNAP GPT…")
            gpt_browse.clicked.connect(lambda: gpt.setText(
                QFileDialog.getOpenFileName(dialog,"ESA SNAP Graph Processing Tool (gpt / gpt.exe)",str(Path.home()),
                                            "All files (*)")[0] or gpt.text()))
            gpt_row = QHBoxLayout()
            gpt_row.addWidget(gpt)
            gpt_row.addWidget(gpt_browse)
            form.addRow("SNAP GPT", gpt_row)
        threshold = QDoubleSpinBox()
        threshold.setRange(-30, -0.1)
        threshold.setDecimals(1)
        threshold.setValue(-3.0)
        threshold.setSuffix(" dB")
        form.addRow("Flood threshold", threshold)
        min_connected = QSpinBox()
        min_connected.setRange(1, 25)
        min_connected.setValue(8)
        form.addRow("Min flood pixels", min_connected)
        root = QLineEdit(str(Path.home()/"Documents"/"ourdo-sar-local-uat"))
        destination_browse = QPushButton("Browse…")
        destination_browse.clicked.connect(lambda: root.setText(
            QFileDialog.getExistingDirectory(dialog,"Choose new empty output root",root.text()) or root.text()))
        root_row = QHBoxLayout()
        root_row.addWidget(root)
        root_row.addWidget(destination_browse)
        form.addRow("Work folder", root_row)
        input_panel = QWidget(dialog)
        input_panel.setLayout(form)
        layout.addWidget(input_panel)
        note = QLabel("Flood candidates from SAR change detection · review before use.")
        note.setToolTip("Calibrated TIFFs default to the Before raster footprint. "
                        "Raw GRD requires zooming to the AOI. Confirm dates, orbit, units and "
                        "SNAP/DEM availability. Permanent-water and slope masks are NOT automatic.")
        note.setWordWrap(True)
        layout.addWidget(note)
        if not raw:
            normal_note = note.text()
            def fill_verified_synthetic_metadata(_changed=None):
                # The official test rasters are identified by SHA-256 + manifest,
                # never by an arbitrary customer raster name.
                expected = detect_known_sar_demo(before.text(), after.text())
                if expected is None:
                    note.setText(normal_note)
                    return
                before_date.setDate(QDate.fromString(expected['before_date'], 'yyyy-MM-dd'))
                after_date.setDate(QDate.fromString(expected['after_date'], 'yyyy-MM-dd'))
                polarization.setCurrentText(expected['polarization'])
                orbit.setCurrentText(expected['orbit_pass'])
                relative.setValue(expected['relative_orbit'])
                units.setCurrentText(expected['units'])
                threshold.setValue(expected['threshold_db'])
                min_connected.setValue(expected['min_connected_pixels'])
                region_choice.setCurrentIndex(0)
                note.setText('SYNTHETIC TEST DATA · not a real satellite observation.')
                note.setToolTip('Demo metadata recognized via SHA-256; dates/orbit are fictional. '
                                'Changing verified test parameters will fail validation.')
            before.textChanged.connect(fill_verified_synthetic_metadata)
            after.textChanged.connect(fill_verified_synthetic_metadata)

            def load_sar_demo():
                folder = QFileDialog.getExistingDirectory(dialog,
                    "Choose extracted 07-LOCAL-SAR-DEMO folder", str(Path.home()))
                if not folder:
                    return
                try:
                    from .ui_defaults import local_sar_demo_inputs
                    paths = local_sar_demo_inputs(folder)
                    before.setText(str(paths["before"]))
                    after.setText(str(paths["after"]))
                    fill_verified_synthetic_metadata()
                    QMessageBox.information(dialog, "Synthetic test data loaded",
                        "Both SAR TIFFs and documented test parameters are selected. "
                        "Choose an unused work folder; this is NOT real Sentinel-1 evidence.")
                except (ValueError, OSError) as exc:
                    QMessageBox.warning(dialog, "Invalid sample folder", str(exc))
            sample_button.clicked.connect(load_sar_demo)
        # A real indeterminate progress bar: neither local GDAL nor SNAP GPT
        # reports a meaningful per-pixel percentage through this integration.
        # Do not pretend that elapsed time implies a percentage completed.
        progress_message = QLabel("", dialog)
        progress_message.setWordWrap(True)
        progress_message.setVisible(False)
        root_layout.addWidget(progress_message)
        progress = QProgressBar(dialog)
        progress.setRange(0, 0)
        progress.setTextVisible(False)
        progress.setVisible(False)
        root_layout.addWidget(progress)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        primary_button = buttons.button(QDialogButtonBox.Ok)
        primary_button.setText("Preprocess & detect locally" if raw else "Detect locally")
        mark_ourdo_button(primary_button)
        close_button = buttons.button(QDialogButtonBox.Cancel)
        buttons.rejected.connect(dialog.reject)
        back_requested = [False]
        back = QPushButton("← Back to workflows")
        footer = QHBoxLayout()
        footer.addWidget(back)
        footer.addStretch(1)
        footer.addWidget(buttons)
        root_layout.addLayout(footer)
        ready_raster_id = [None]
        cancel_requested = threading.Event()
        task_lifecycle_timer = QTimer(dialog)
        task_lifecycle_timer.setInterval(400)

        def back_to_workflows():
            if dialog.processing:
                return
            back_requested[0] = True
            dialog.reject()

        back.clicked.connect(back_to_workflows)

        def show_status(message, status="running"):
            colors = theme_tokens()
            color = (colors["error"] if status == "error"
                     else colors["success"] if status == "success"
                     else colors["muted"])
            progress_message.setStyleSheet("color: " + color + ";")
            progress_message.setText(message)
            progress_message.setVisible(True)

        def set_processing(active):
            dialog.processing = active
            input_panel.setEnabled(not active)
            if not raw:
                sample_button.setEnabled(not active)
            primary_button.setEnabled(not active)
            back.setEnabled(not active)
            # Cancellation is a REQUEST. Local GDAL may need to finish its
            # current operation before the task reaches a safe checkpoint.
            close_button.setEnabled(True)
            close_button.setText("Request cancel" if active else "Cancel")

        def request_cancel():
            if not dialog.processing:
                dialog.reject()
            else:
                cancel_requested.set()
                close_button.setEnabled(False)
                show_status("Cancellation requested. Waiting for the current SAR step "
                            "to reach a safe stop; do not force-close the dialog.")

        close_button.clicked.connect(request_cancel)

        def fail(message):
            set_processing(False)
            progress.setVisible(False)
            show_status(message + " Review inputs and use a fresh output folder before retrying.", "error")

        def start_detection():
            # A successful worker does NOT abruptly dismiss this dialog.
            # The analyst explicitly clicks Continue after reviewing status.
            if ready_raster_id[0] is not None:
                dialog.completion_allowed = True
                dialog.accept()
                return
            try:
                if region_choice.currentData() == "before" and not raw:
                    # GDAL/QGIS objects stay in the GUI thread during preflight.
                    selected = QgsRasterLayer(before.text(), "Ourdo SAR AOI preflight")
                    if not selected.isValid() or selected.bandCount() != 1 or not selected.crs().isValid():
                        raise ValueError("Before TIFF is not a valid one-band georeferenced raster.")
                    from_crs, extent = selected.crs(), selected.extent()
                else:
                    canvas = self.iface.mapCanvas()
                    from_crs, extent = canvas.mapSettings().destinationCrs(), canvas.extent()
                transform = QgsCoordinateTransform(
                    from_crs, QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance())
                bounds = transform.transformBoundingBox(extent)
                bbox = validate_local_bbox([bounds.xMinimum(), bounds.yMinimum(),
                                            bounds.xMaximum(), bounds.yMaximum()])
                base = Path(root.text()).expanduser().resolve()
                if not raw and base in (Path(before.text()).expanduser().resolve().parent,
                                        Path(after.text()).expanduser().resolve().parent):
                    raise ValueError("Choose a separate work folder, not the input GeoTIFF sample folder.")
                if any((base / d).exists() for d in ('snap', 'sar_prepared', 'evidence')):
                    raise FileExistsError("This folder already has SAR results; select a fresh output directory")
                if raw:
                    fst, snd = verify_safe_pair(before.text(), after.text(), polarization.currentText())
                    after_utc = snd['start_utc'][:4] + '-' + snd['start_utc'][4:6] + '-' + snd['start_utc'][6:8]
                    before_utc = fst['start_utc'][:4] + '-' + fst['start_utc'][4:6] + '-' + fst['start_utc'][6:8]
                    context = validate_pair(before.text(), after.text(), polarization=polarization.currentText(),
                        pass_before=fst['pass'], pass_after=snd['pass'],
                        relative_before=fst['relative_orbit'], relative_after=snd['relative_orbit'],
                        before_date=before_utc, after_date=after_utc, units='db',
                        threshold_db=threshold.value())
                else:
                    context = validate_pair(before.text(), after.text(), polarization=polarization.currentText(),
                        pass_before=orbit.currentText(), pass_after=orbit.currentText(),
                        relative_before=relative.value(), relative_after=relative.value(),
                        before_date=before_date.date().toString('yyyy-MM-dd'),
                        after_date=after_date.date().toString('yyyy-MM-dd'),
                        units=units.currentText(), threshold_db=threshold.value())
                    fixture = validate_known_sar_demo_configuration(
                        before.text(), after.text(), {
                            'before_date': context['before_date'],
                            'after_date': context['after_date'],
                            'relative_orbit': context['relative_orbit'],
                            'orbit_pass': context['pass'],
                            'polarization': context['polarization'],
                            'units': context['input_units'],
                            'threshold_db': context['threshold_db'],
                            'min_connected_pixels': min_connected.value(),
                        })
                    context.update(fixture or {'data_kind': 'analyst_supplied',
                                              'real_satellite_observation': None})
                inputs = dict(before=before.text(), after=after.text(), gpt=gpt.text(),
                              polarization=polarization.currentText(), min_pixels=min_connected.value(),
                              threshold=threshold.value())
            except Exception as exc:
                # The form stays open for a correction rather than disappearing.
                QgsMessageLog.logMessage(safe_exception_label(exc), "Ourdo Local SAR", Qgis.Warning)
                fail(safe_failure_message("Start Local SAR", exc))
                return

            job = GfmJobState('Local SAR / SNAP')
            manager = QgsApplication.taskManager()

            def run_sar(task):
                if cancel_requested.is_set() or task.isCanceled():
                    return None
                if raw:
                    products, snap_info = preprocess_grd_pair(inputs['before'], inputs['after'], gpt=inputs['gpt'],
                        polarization=inputs['polarization'], bbox=bbox, output_dir=base / 'snap',
                        cancel_checker=lambda: cancel_requested.is_set() or task.isCanceled())
                    context['snap_processing'] = snap_info
                    src_a, src_b = products['before'], products['after']
                else:
                    src_a, src_b = inputs['before'], inputs['after']
                return process_local_pair(src_a, src_b, base / 'sar_prepared', bbox=bbox,
                    units=context['input_units'], threshold_db=inputs['threshold'],
                    min_connected_pixels=inputs['min_pixels'], acquisition_metadata=context,
                    cancel_checker=lambda: cancel_requested.is_set() or task.isCanceled())

            def worker(task):
                return job.run(lambda: run_sar(task))

            def finished(exception=None, result=None):
                # Finalization is claimed exactly once, whether called by QGIS
                # or a watchdog. Never touch QgsTask C++ after completion.
                if job.native_removed and not job.worker_started.is_set():
                    job.error = RuntimeError('QGIS removed local SAR task before it started')
                    job.worker_done.set()
                if not job.worker_done.is_set() or not job.claim_finalization():
                    return
                task_lifecycle_timer.stop()
                job.release_task_reference()
                try:
                    manager.taskAboutToBeDeleted.disconnect(task_deleted)
                except (RuntimeError, TypeError):
                    pass
                self._local_sar_cancellations.discard(cancel_requested)
                exception = job.error if job.error is not None else exception
                result = job.result if exception is None else None
                if cancel_requested.is_set() or self._unloading:
                    fail("Local SAR cancellation requested; no new mask was published to QGIS.")
                    return
                if exception is not None:
                    QgsMessageLog.logMessage(safe_exception_label(exception), "Ourdo Local SAR", Qgis.Critical)
                    fail(safe_failure_message("Local SAR processing", exception))
                    return
                if result is None:
                    fail("Local SAR task was cancelled before producing a mask.")
                    return
                try:
                    mask_path, _info = result
                    layer = QgsRasterLayer(str(mask_path), "Ourdo Local SAR potential flooding")
                    if not layer.isValid():
                        raise ValueError("Generated flood mask cannot be opened by QGIS.")
                    from .flood_presentation import apply_flood_style
                    apply_flood_style(layer)
                    QgsProject.instance().addMapLayer(layer)
                    ready_raster_id[0] = layer.id()
                except Exception as exc:
                    QgsMessageLog.logMessage(safe_exception_label(exc), "Ourdo Local SAR", Qgis.Critical)
                    fail(safe_failure_message("Load Local SAR output", exc))
                    return
                set_processing(False)
                # The selected raster/parameters are locked after successful
                # processing; only Continue or Close is meaningful now.
                input_panel.setEnabled(False)
                if not raw:
                    sample_button.setEnabled(False)
                progress.setRange(0, 1)
                progress.setValue(1)
                show_status("Map ready for review in QGIS. This is a flood candidate map, "
                            "not validated flood extent. Optionally export a GIS package.", "success")
                primary_button.setText("Export flood map (optional) →")
                primary_button.setEnabled(True)
                close_button.setText("Close (keep mask)")

            def task_deleted(task_id):
                if job.note_native_deletion(task_id):
                    finished()

            def watchdog():
                if job.worker_done.is_set() or (job.native_removed and not job.worker_started.is_set()):
                    finished()

            task_lifecycle_timer.timeout.connect(watchdog)
            manager.taskAboutToBeDeleted.connect(task_deleted)
            try:
                self._local_sar_cancellations.add(cancel_requested)
                set_processing(True)
                progress.setRange(0, 0)
                progress.setVisible(True)
                show_status("Processing SAR in the QGIS background task. "
                            "The animated bar does not represent a percentage; "
                            "this form stays open until processing completes.")
                task_lifecycle_timer.start()
                task = QgsTask.fromFunction("Ourdo — Sentinel-1 GRD SNAP preprocessing" if raw
                    else "Ourdo — local SAR change detection", worker, on_finished=finished)
                task_id = manager.addTask(task)
                job.retain_task(task, task_id)
            except Exception as exc:
                job.error = exc
                job.worker_done.set()
                finished()
                self._local_sar_cancellations.discard(cancel_requested)
                QgsMessageLog.logMessage(safe_exception_label(exc), "Ourdo Local SAR", Qgis.Warning)

        primary_button.clicked.connect(start_detection)
        def local_completed(result):
            self._local_sar_cancellations.discard(cancel_requested)
            if self._unloading:
                return
            if result == QDialog.Accepted and ready_raster_id[0] is not None:
                QTimer.singleShot(0, lambda: self.run(selected_raster_id=ready_raster_id[0]))
            elif back_requested[0]:
                QTimer.singleShot(0, self.open_workspace)
        dialog.finished.connect(local_completed)
        self._dock_form(dialog, 'grd' if raw else 'pair')

    def prepare_gee(self, _checked=False):
        """Generate a GEE Code Editor script for the analyst's own Earth Engine project.

        This is not an unattended authenticated GEE job. It never promises a
        direct QGIS-to-GEE execution or silently uploads AOI to Ourdo servers.
        """
        dialog = QDialog(self.iface.mainWindow())
        style_ourdo_dialog(dialog)
        dialog.setWindowTitle("Ourdo — Prepare Sentinel-1 SAR in Google Earth Engine")
        dialog.resize(770, 680)
        root_layout = QVBoxLayout(dialog)
        root_layout.setContentsMargins(8, 8, 8, 8)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget(scroll)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 3, 0)
        layout.setSpacing(10)
        scroll.setWidget(body)
        root_layout.addWidget(scroll, 1)
        add_ourdo_header(layout, dialog, "Earth Engine — legacy", "Script export / advanced")
        instructions = QLabel("Generate a script for Earth Engine Code Editor.")
        instructions.setToolTip("Requires Google sign-in and Earth Engine-enabled Cloud project. "
            "Run export from the Code Editor and then open the downloaded GeoTIFF in QGIS.")
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        form = QFormLayout()
        form.setVerticalSpacing(10)
        if self._gee_dock is not None:
            compact_dock_form(form)
        aoi_combo = QComboBox()
        aoi_combo.addItem("Current QGIS map extent (WGS84 rectangle)", None)
        for layer in QgsProject.instance().mapLayers().values():
            if layer.type() == QgsMapLayerType.VectorLayer and QgsWkbTypes.geometryType(layer.wkbType()) == QgsWkbTypes.PolygonGeometry:
                aoi_combo.addItem("QGIS polygon layer: " + layer.name(), layer.id())
        form.addRow("Area (AOI)", aoi_combo)

        def date_box(value):
            widget = QDateEdit(value)
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("yyyy-MM-dd")
            widget.setMinimumHeight(36)
            return widget

        now = QDate.currentDate()
        before_start = date_box(now.addDays(-30))
        before_end = date_box(now.addDays(-21))
        after_start = date_box(now.addDays(-14))
        after_end = date_box(now.addDays(-1))
        form.addRow("Before · from", before_start)
        form.addRow("Before · through", before_end)
        form.addRow("After · from", after_start)
        form.addRow("After · through", after_end)
        orbit = QComboBox()
        orbit.addItems(["DESCENDING", "ASCENDING"])
        form.addRow("Orbit", orbit)
        relative = QSpinBox()
        relative.setRange(0, 175)
        relative.setSpecialValueText("Any — review orbit histogram")
        form.addRow("Relative orbit", relative)
        threshold = QDoubleSpinBox()
        threshold.setRange(-30.0, 15.0)
        threshold.setDecimals(1)
        threshold.setValue(-3.0)
        threshold.setSuffix(" dB")
        form.addRow("Threshold", threshold)
        slope = QDoubleSpinBox()
        slope.setRange(0.0, 90.0)
        slope.setValue(5.0)
        slope.setSuffix(" degrees")
        form.addRow("Slope limit", slope)
        connectivity = QSpinBox()
        connectivity.setRange(1, 25)
        connectivity.setValue(8)
        form.addRow("Min flood pixels", connectivity)
        smoothing = QDoubleSpinBox()
        smoothing.setRange(1.0, 1000.0)
        smoothing.setValue(50.0)
        smoothing.setSuffix(" metres")
        form.addRow("Smoothing", smoothing)
        layout.addLayout(form)
        note = QLabel("Experimental output · not ground truth.")
        note.setToolTip("Class 0=no candidate in eligible observed area; 1=candidate; 255=NoData/excluded. "
            "Check scene availability, orbit, raster mask and independent validation.")
        note.setWordWrap(True)
        layout.addWidget(note)

        def build_aoi():
            identifier = aoi_combo.currentData()
            if identifier is None:
                canvas = self.iface.mapCanvas()
                transform = QgsCoordinateTransform(
                    canvas.mapSettings().destinationCrs(),
                    QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance()
                )
                rect = transform.transformBoundingBox(canvas.extent())
                return bbox_geometry((rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()))
            layer = QgsProject.instance().mapLayer(identifier)
            if layer is None or not layer.isValid():
                raise ValueError("AOI polygon layer is missing or invalid")
            transform = QgsCoordinateTransform(
                layer.crs(), QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance()
            )
            shapes = []
            for feature in layer.getFeatures():
                geometry = feature.geometry()
                if not geometry.isNull() and not geometry.isEmpty():
                    geometry.transform(transform)
                    if not geometry.isGeosValid():
                        raise ValueError("AOI contains an invalid polygon; repair geometry first")
                    shapes.append(geometry)
                if len(shapes) > 300:
                    raise ValueError("AOI has too many features; dissolve or simplify it first")
            if not shapes:
                raise ValueError("AOI polygon layer contains no geometry")
            from qgis.core import QgsGeometry
            combined = QgsGeometry.unaryUnion(shapes)
            if combined.isNull() or combined.isEmpty() or not combined.isGeosValid():
                raise ValueError("AOI cannot be dissolved into a valid polygon")
            return json.loads(combined.asJson())

        def produce_script():
            def iso(widget):
                return widget.date().toString('yyyy-MM-dd')
            return render_gee_script(
                geometry=build_aoi(),
                before_start=iso(before_start), before_end=iso(before_end),
                after_start=iso(after_start), after_end=iso(after_end),
                orbit=orbit.currentText(), relative_orbit=relative.value(),
                flood_threshold=threshold.value(), slope_threshold=slope.value(),
                connectivity_pixels=connectivity.value(), smoothing_radius_m=smoothing.value()
            )

        buttons = QHBoxLayout()
        copy_open = QPushButton("Copy script and open Editor")
        save = QPushButton("Save .js file…")
        cancel = QPushButton("Close")
        back_requested = [False]
        back = QPushButton("← Back to workflows")
        mark_ourdo_button(copy_open)
        buttons.addWidget(back)
        buttons.addWidget(copy_open)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        root_layout.addLayout(buttons)
        back.clicked.connect(lambda: (back_requested.__setitem__(0, True), dialog.reject()))
        cancel.clicked.connect(dialog.reject)

        def save_script():
            try:
                script = produce_script()
                filename, _ = QFileDialog.getSaveFileName(
                    dialog, "Save generated GEE script", str(Path.home() / 'ourdo_sentinel1_sar.js'),
                    "JavaScript (*.js)"
                )
                if filename:
                    Path(filename).write_text(script, encoding='utf-8')
                    QMessageBox.information(dialog, "Ourdo GEE script saved", "Save complete. Open Code Editor and run this script with your own Earth Engine account.")
            except (ValueError, OSError) as exc:
                QMessageBox.warning(dialog, "Cannot generate GEE script", str(exc))

        def copy_and_open():
            try:
                script = produce_script()
                QApplication.clipboard().setText(script)
                opened = QDesktopServices.openUrl(QUrl('https://code.earthengine.google.com/'))
                if not opened:
                    QMessageBox.warning(dialog, "Code Editor", "Script copied to clipboard, but browser could not open. Navigate to https://code.earthengine.google.com/ manually.")
                QMessageBox.information(dialog, "Next: paste and run in Earth Engine",
                    "1. Paste (Ctrl+V) into the Earth Engine Code Editor.\n"
                    "2. Click RUN; inspect the orbit and scene counts.\n"
                    "3. In Tasks, run the GeoTIFF export.\n"
                    "4. Download the GeoTIFF from YOUR Google Drive.\n"
                    "5. Open Input 1 in Ourdo QGIS, select class 1; do not mask NoData=255."
                )
                dialog.accept()
            except (ValueError, OSError) as exc:
                QMessageBox.warning(dialog, "Cannot generate GEE script", str(exc))

        copy_open.clicked.connect(copy_and_open)
        save.clicked.connect(save_script)
        dialog.finished.connect(lambda _result: QTimer.singleShot(0, self.open_workspace)
                                if back_requested[0] else None)
        self._dock_form(dialog, 'legacy')

    def run(self, _checked=False, selected_raster_id=None):
        if self._evidence_job is not None:
            QMessageBox.warning(self.iface.mainWindow(), 'Evidence already running',
                                'Finish or cancel the existing large Evidence task first.')
            return
        """QGIS-native workflow for a classified mask and optional evidence layers.

        Inputs remain analyst-controlled. Only the explicitly chosen synthetic
        demo receives automatic source/date defaults. The dialog never closes
        when required provenance or output validation fails.
        """
        dialog = QDialog(self.iface.mainWindow())
        style_ourdo_dialog(dialog)
        dialog.setWindowTitle("Ourdo Nereus — Review existing flood map")
        dialog.resize(760, 640)
        root_layout = QVBoxLayout(dialog)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(9)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget(scroll)
        outer = QVBoxLayout(body)
        outer.setContentsMargins(0, 0, 3, 0)
        outer.setSpacing(10)
        scroll.setWidget(body)
        root_layout.addWidget(scroll, 1)
        add_ourdo_header(outer, dialog, "Review existing flood map", "Raster → review → export")
        intro = QLabel("Select a classified flood raster, review its categories, then export GIS results if needed.")
        intro.setToolTip("Use a categorical GeoTIFF, not raw SAR backscatter. "
            "Provide source, classification method and event date. Browse local files or QGIS layers.")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        demo_button = QPushButton("Load synthetic example…")
        demo_button.setToolTip("Select the extracted 02-DATA-CONTOH-SINTETIS folder; loads 4 verified demo file paths and pre-fills demo-only metadata.")
        outer.addWidget(demo_button)
        form = QFormLayout()
        form.setVerticalSpacing(10)
        if self._gee_dock is not None:
            compact_dock_form(form)

        def layer_combo(filters):
            combo = QgsMapLayerComboBox(dialog)
            combo.setFilters(filters)
            combo.setAllowEmptyLayer(True, "— not selected —")
            combo.setShowCrs(True)
            # macOS Qt native combo can paint dark text on a dark QGIS theme.
            # Scope the palette fallback to this widget, never the entire QGIS app.
            if sys.platform == "darwin":
                palette = QApplication.palette()
                base = palette.color(QPalette.Base)
                if base.lightness() < 128:
                    text_color = palette.color(QPalette.Text)
                    foreground = (text_color.name() if text_color.lightness() >= 170
                                  else "#f4f4f4")
                    background = base.name()
                    combo.setStyleSheet(
                        "QComboBox { color: %s; background-color: %s; } "
                        "QComboBox QAbstractItemView { color: %s; background-color: %s; }"
                        % (foreground, background, foreground, background))
            return combo

        raster = layer_combo(QgsMapLayerProxyModel.RasterLayer)
        water = layer_combo(QgsMapLayerProxyModel.RasterLayer)
        aoi = layer_combo(QgsMapLayerProxyModel.PolygonLayer)
        assets = layer_combo(QgsMapLayerProxyModel.VectorLayer)
        # Optional layers must be opt-in, not auto-selected as the flood raster.
        for optional in (water, aoi, assets):
            optional.setLayer(None)
        status = QLabel("Choose flood mask and source to begin.")
        status.setWordWrap(True)
        colors = theme_tokens()
        outer_status_ok = "color: " + colors["success"] + ";"
        outer_status_error = "color: " + colors["error"] + ";"
        status.setStyleSheet(outer_status_error)

        source = QLineEdit("")
        source.setPlaceholderText("Provider, dataset, and method (manual if unknown)")
        source.setToolTip("Example: Sentinel-1 GRD, Copernicus 2025-01-01, threshold-based classification. Do not invent unknown provenance.")
        date = QDateEdit(QDate(1970, 1, 1))
        date.setMinimumDate(QDate(1970, 1, 1))
        date.setSpecialValueText("Select date (not verified)")
        date.setCalendarPopup(True)
        date.setDisplayFormat("yyyy-MM-dd")
        date.setMinimumHeight(36)
        date_confirm = QCheckBox("I checked this observation/event date for the selected raster")
        date_confirm.setChecked(False)
        date_confirm.setToolTip("Only imported GFM sensing timestamps can be pre-verified. "
                                "An Earth Engine After-window end is not an acquisition date.")
        verified_auto_date = [None]
        updating_date = [False]
        output_root = Path.home() / "Documents" / "ourdo-flood-evidence"
        if selected_raster_id is not None:
            selected = QgsProject.instance().mapLayer(selected_raster_id)
            if selected is not None and read_sar_provenance(selected.source().split("|")[0]):
                output_root = Path(selected.source().split("|")[0]).parent.parent / "evidence"
        output = QLineEdit(str(output_root))

        def build_file_row(combo, kind, title):
            row = QHBoxLayout()
            row.addWidget(combo, 1)
            browse = QPushButton("Browse file…")
            browse.setToolTip("Choose a GIS file without loading it in the QGIS Layers panel first")
            browse.clicked.connect(lambda: browse_file(combo, kind, title))
            row.addWidget(browse)
            return row

        def create_layer(path, kind):
            file = Path(path)
            if kind == "raster":
                layer = QgsRasterLayer(str(file), file.stem)
                if not layer.isValid() or layer.bandCount() != 1:
                    raise ValueError("Not a valid single-band raster: " + file.name)
            else:
                layer = QgsVectorLayer(str(file), file.stem, "ogr")
                if not layer.isValid():
                    raise ValueError("Cannot read vector layer: " + file.name)
                if kind == "polygon" and QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.PolygonGeometry:
                    raise ValueError("AOI must be a polygon vector layer: " + file.name)
            return layer

        def browse_file(combo, kind, title):
            pattern = "GeoTIFF (*.tif *.tiff)" if kind == "raster" else "Vector files (*.gpkg *.geojson *.json *.shp);;All files (*)"
            filename, _ = QFileDialog.getOpenFileName(dialog, "Choose " + title, str(Path.home()), pattern)
            if not filename:
                return
            try:
                if combo is raster:
                    validate_local_mask_path(filename)
                layer = create_layer(filename, kind)
                if combo is raster:
                    # The downloaded 0/1/255 flood mask must not inherit QGIS's
                    # default grayscale renderer (which resembles a black block).
                    # The raster was validated above; vector AOIs stay untouched.
                    from .flood_presentation import apply_flood_style
                    apply_flood_style(layer)
                QgsProject.instance().addMapLayer(layer)
                combo.setLayer(layer)
                status.setText("Loaded " + layer.name() + ". Confirm source / date before analysis.")
                refresh_ready()
            except (OSError, ValueError) as exc:
                show_issue(str(exc))

        form.addRow("Flood mask *", build_file_row(raster, "raster", "classified flood mask"))
        form.addRow("Area (optional)", build_file_row(aoi, "polygon", "AOI polygon"))
        form.addRow("Data source / method *", source)
        form.addRow("Observation / event date *", date)
        form.addRow("Date check *", date_confirm)
        output_row = QHBoxLayout()
        output_row.addWidget(output, 1)
        output_browse = QPushButton("Browse folder…")
        output_browse.clicked.connect(lambda: output.setText(
            QFileDialog.getExistingDirectory(dialog, "Choose evidence folder", output.text()) or output.text()))
        output_row.addWidget(output_browse)
        form.addRow("Output folder *", output_row)
        outer.addLayout(form)
        class_legend = QLabel(
            "For Ourdo flood masks: class 1 = candidate flood (NOT confirmed); "
            "class 0 = assessed, no candidate (NOT proof of safety); "
            "class 255 = unobserved/excluded/unknown (NOT dry). "
            "Permanent water is NOT identifiable from 255 alone; use a separate "
            "source-specific water/QA layer when available. For imported rasters, "
            "check the source class legend before exporting.")
        class_legend.setTextFormat(Qt.PlainText)
        class_legend.setWordWrap(True)
        class_legend.setToolTip("SAR QA class 2 indicates historical/permanent water; "
                                "class 3 steep terrain; 4 DEM missing; 5 other excluded/unresolved. "
                                "These QA codes are NOT flood mask class codes.")
        outer.addWidget(class_legend)
        qa_legend = QLabel(
            "If a separate Ourdo SAR QA raster is available: QA 2 = historical/permanent "
            "water; QA 3 = steep slope; QA 4 = DEM unavailable; QA 5 = "
            "excluded/unresolved. QA classes are NOT flood-mask pixel codes. "
            "Do not infer specific exclusion causes from flood-mask class 255.")
        qa_legend.setTextFormat(Qt.PlainText)
        qa_legend.setWordWrap(True)
        qa_legend.setStyleSheet("font-size: 11px;")
        outer.addWidget(qa_legend)
        provenance_hint = QLabel("Source/date not inspected yet")
        provenance_hint.setTextFormat(Qt.PlainText)
        provenance_hint.setWordWrap(True)
        provenance_hint.setStyleSheet("font-size: 11px;")
        outer.addWidget(provenance_hint)
        advanced_toggle = QPushButton("Advanced options ▾")
        advanced_toggle.setToolTip("Flood class, permanent-water layer, assets, minimum polygon size.")
        advanced_toggle.setCheckable(True)
        outer.addWidget(advanced_toggle)
        advanced_panel = QWidget(dialog)
        advanced_form = QFormLayout(advanced_panel)
        advanced_form.setVerticalSpacing(10)
        if self._gee_dock is not None:
            compact_dock_form(advanced_form)
        value = QSpinBox()
        value.setRange(-32768, 32767)
        value.setValue(1)
        min_area = QDoubleSpinBox()
        min_area.setDecimals(4)
        min_area.setRange(0.0, 10000.0)
        min_area.setSuffix(" ha")
        min_area.setValue(0.01)
        advanced_form.addRow("Flood class", value)
        water.setToolTip("Optional separate water mask (class 1=water). Never use the flood mask itself.")
        advanced_form.addRow("Permanent water",
                             build_file_row(water, "raster", "permanent water"))
        advanced_form.addRow("Assets", build_file_row(assets, "vector", "asset vector"))
        advanced_form.addRow("Min polygon area", min_area)
        advanced_panel.setVisible(False)
        advanced_toggle.toggled.connect(lambda visible: (
            advanced_panel.setVisible(visible),
            advanced_toggle.setText("Hide advanced options ▴" if visible else
                                    "Advanced options ▾")))
        outer.addWidget(advanced_panel)
        root_layout.addWidget(status)
        warning = QLabel("Analyst-assisted flood mapping · review results before reporting.")
        warning.setToolTip("Avoid excluding permanent water twice from GFM flood products. "
            "This evidence requires independent GIS and field validation.")
        warning.setWordWrap(True)
        root_layout.addWidget(warning)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        analyze_button = buttons.button(QDialogButtonBox.Ok)
        analyze_button.setText("Export flood map package")
        mark_ourdo_button(analyze_button)
        back_requested = [False]
        back = QPushButton("← Back to workflows")
        footer = QHBoxLayout()
        footer.addWidget(back)
        footer.addStretch(1)
        footer.addWidget(buttons)
        root_layout.addLayout(footer)
        back.clicked.connect(lambda: (back_requested.__setitem__(0, True), dialog.reject()))
        buttons.rejected.connect(dialog.reject)
        overwrite_state = [False]

        def show_issue(message, focus=None):
            status.setText(message)
            status.setStyleSheet(outer_status_error)
            if focus is not None:
                focus.setFocus()

        def refresh_ready(*_args):
            layer_loaded = raster.currentLayer() is not None
            has_source = source_is_ready(source.text())
            has_date = date.date() != date.minimumDate()
            date_ok = has_date and (verified_auto_date[0] == date.date() or
                                    date_confirm.isChecked())
            ready = layer_loaded and has_source and date_ok
            analyze_button.setEnabled(bool(ready))
            if ready:
                status.setText("Map ready for review. Export only when the class legend, "
                               "source and date are correct; this is not validated flood extent.")
                status.setStyleSheet(outer_status_ok)
            elif not layer_loaded:
                show_issue("Select a classified flood-mask GeoTIFF to review.")
            elif not has_source:
                show_issue("Map loaded. Enter the dataset origin and classification method; "
                           "source details are not verified for this raster.")
            elif not has_date:
                show_issue("Map loaded. Select the actual observation/event date; "
                           "today's date is not assumed.")
            else:
                show_issue("Map loaded. Confirm the selected observation/event date "
                           "against the data source before export.")

        def _date_changed(_value=None):
            if updating_date[0]:
                return
            is_verified = verified_auto_date[0] == date.date()
            date_confirm.setVisible(not is_verified)
            if not is_verified:
                date_confirm.setChecked(False)
            refresh_ready()

        def _fill_from_layer(_layer=None):
            """Recover matching sidecar metadata on QGIS combo selection, not only direct imports."""
            current = raster.currentLayer()
            source.clear()  # Prevent accidentally reusing provenance from a different layer.
            verified_auto_date[0] = None
            updating_date[0] = True
            date.setDate(date.minimumDate())
            updating_date[0] = False
            date_confirm.setVisible(True)
            date_confirm.setChecked(False)
            if current is None or not current.isValid():
                provenance_hint.setText("Select a flood raster. No metadata inferred.")
                refresh_ready()
                return
            try:
                file_path = Path(current.source().split('|')[0])
                gfm = read_provenance(file_path)
                sar = read_sar_provenance(file_path)
                gee = read_gee_provenance(file_path)
                record = None
                if gee:
                    receipt_path = (Path(QgsApplication.qgisSettingsDirPath()) /
                                    'ourdo' / 'flood-extent-qa' / 'gee_jobs' /
                                    (str(gee['task_id']) + '.json'))
                    if receipt_path.is_file() and receipt_path.stat().st_size <= 65536:
                        candidate = json.loads(receipt_path.read_text(encoding='utf-8'))
                        if (isinstance(candidate, dict) and
                            candidate.get('task_id') == gee['task_id'] and
                            candidate.get('cloud_project') == gee['cloud_project'] and
                            candidate.get('file_prefix', '') + '.tif' == gee['filename']):
                            record = candidate
                details = prefill_from_provenance(gfm=gfm, sar=sar, gee=gee, job=record)
                source.setText(details['source'])
                observed = QDate.fromString(details['date'] or '', 'yyyy-MM-dd')
                if observed.isValid():
                    updating_date[0] = True
                    date.setDate(observed)
                    updating_date[0] = False
                    if details['date_verified']:
                        verified_auto_date[0] = observed
                        date_confirm.setVisible(False)
                provenance_hint.setText(details['hint'])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                provenance_hint.setText(
                    'Raster provenance cannot be verified (' + type(exc).__name__ +
                    '). Supply and confirm the source and date manually; do not assume accuracy.')
            refresh_ready()

        def load_demo():
            folder = QFileDialog.getExistingDirectory(
                dialog, "Choose the extracted 02-DATA-CONTOH-SINTETIS folder", str(Path.home()))
            if not folder:
                return
            try:
                paths = demo_inputs(folder)
                # Instantiate / check ALL layers BEFORE publishing any into the project.
                candidates = {
                    "mask": create_layer(paths["mask"], "raster"),
                    "water": create_layer(paths["water"], "raster"),
                    "aoi": create_layer(paths["aoi"], "polygon"),
                    "assets": create_layer(paths["assets"], "vector"),
                }
                for layer in candidates.values():
                    QgsProject.instance().addMapLayer(layer)
                for combo, key in ((raster, "mask"), (water, "water"),
                                   (aoi, "aoi"), (assets, "assets")):
                    combo.setLayer(candidates[key])
                source.setText(DEMO_SOURCE)
                updating_date[0] = True
                date.setDate(QDate.fromString(DEMO_DATE, "yyyy-MM-dd"))
                updating_date[0] = False
                verified_auto_date[0] = None  # Synthetic dates are not real observation dates.
                date_confirm.setVisible(True)
                date_confirm.setChecked(True)  # Explicit operator-chosen demo fixture.
                provenance_hint.setText("SYNTHETIC DEMO. Date is fictional; do not report as a real event.")
                value.setValue(1)
                min_area.setValue(0.01)
                advanced_toggle.setChecked(True)
                status.setText("Demo dataset loaded: 4 layers. Confirm values; this is synthetic data.")
                status.setStyleSheet(outer_status_ok)
                refresh_ready()
            except (ValueError, OSError) as exc:
                show_issue("Example not loaded: " + str(exc))
        demo_button.clicked.connect(load_demo)

        raster.layerChanged.connect(_fill_from_layer)
        source.textChanged.connect(refresh_ready)
        date.dateChanged.connect(_date_changed)
        date_confirm.toggled.connect(refresh_ready)
        if selected_raster_id is not None:
            selected = QgsProject.instance().mapLayer(selected_raster_id)
            if selected is None or not selected.isValid():
                QMessageBox.warning(dialog, "Raster missing", "The imported raster is no longer available in QGIS.")
                return
            raster.setLayer(selected)
        _fill_from_layer()

        def accept_if_valid():
            flood = raster.currentLayer()
            if flood is None:
                show_issue("Required: select a classified flood-mask GeoTIFF.", raster)
                return
            water_selected = water.currentLayer()
            if water_selected is not None and water_selected.id() == flood.id():
                advanced_toggle.setChecked(True)
                show_issue("Permanent water must be a DIFFERENT raster from the flood mask. "
                           "Select the water layer or — not selected —.", water)
                return
            if not source_is_ready(source.text()):
                show_issue("Required: provide dataset origin and classification method.", source)
                return
            if (date.date() == date.minimumDate() or
                    not (verified_auto_date[0] == date.date() or date_confirm.isChecked())):
                show_issue("Confirm the actual observation/event date before export.", date)
                return
            try:
                validate_request(flood_value=value.value(), nodata=None,
                                 source_label=source.text(),
                                 observation_date=date.date().toString("yyyy-MM-dd"),
                                 min_area_ha=min_area.value())
                files = inspect_output_folder(output.text())
                # Do not publish evidence into a source fixture directory.
                source_dir = Path(flood.source().split("|")[0]).expanduser().resolve().parent
                if Path(output.text()).expanduser().resolve() == source_dir:
                    raise ValueError("Choose a separate evidence output folder, not the folder containing your input GeoTIFF.")
            except (ValueError, OSError) as exc:
                show_issue(str(exc))
                return
            if files:
                answer = QMessageBox.question(
                    dialog, "Existing evidence output",
                    "Existing evidence files may be replaced with backups:\n" +
                    "\n".join(files) + "\nProceed?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    show_issue("Select a new output folder or explicitly approve replacing existing evidence.", output)
                    return
                overwrite_state[0] = True
            # Large Evidence uses background GDAL and cooperative GUI slices.
            # Individual complex polygon operations and final PDF may still pause QGIS.
            grid_pixels = flood.width() * flood.height()
            if grid_pixels > 300_000_000:
                show_issue('The raster exceeds the 300-million-pixel windowed Evidence beta guard. Reduce the extent or resolution.', raster)
                return
            if grid_pixels > 25_000_000:
                answer = QMessageBox.question(
                    dialog, 'Large raster Evidence — experimental',
                    'Windowed Evidence uses disk files, background GDAL, and responsive geometry slices.\n'
                    'Very fragmented masks can still use substantial GDAL memory.\n'
                    'Use a separate QGIS profile for UAT. Continue?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    show_issue('Large-raster Evidence not started; review inputs or use a smaller AOI.')
                    return
            dialog.accept()

        analyze_button.clicked.connect(accept_if_valid)
        def evidence_completed(result):
            if self._unloading:
                return
            if result != QDialog.Accepted:
                if back_requested[0]:
                    QTimer.singleShot(0, self.open_workspace)
                return
            inputs = dict(flood_layer=raster.currentLayer(), flood_value=value.value(),
                      water_layer=water.currentLayer(), aoi_layer=aoi.currentLayer(),
                      asset_layer=assets.currentLayer(), min_area_ha=min_area.value(),
                      event_date=date.date().toString("yyyy-MM-dd"),
                      source_label=source.text().strip(), output_dir=output.text(),
                      overwrite=overwrite_state[0])
            if inputs['flood_layer'].width() * inputs['flood_layer'].height() > 25_000_000:
                self._start_large_evidence(inputs)
                return
            try:
                result = run_analysis(**inputs)
                self.iface.messageBar().pushSuccess("Ourdo Flood QA", f"Extracted {result['polygon_count']} polygons")
                QMessageBox.information(self.iface.mainWindow(), "Ourdo Flood QA",
                    f"Finished. {result['polygon_count']} flood polygons, "
                    f"{result['exposed_asset_count']} exposed assets.\n\n{output.text()}")
            except Exception as exc:
                QgsMessageLog.logMessage(safe_exception_label(exc), "Ourdo Flood Extent QA", Qgis.Critical)
                QMessageBox.critical(self.iface.mainWindow(), "Ourdo Flood QA failed", safe_failure_message("Evidence analysis", exc))
        dialog.finished.connect(evidence_completed)
        self._dock_form(dialog, 'mask')

    @staticmethod
    def _capture_aoi_wkts(aoi_layer, raster_layer):
        """Snapshot QGIS geometries on main thread; pass only text to worker."""
        if aoi_layer is None:
            return ()
        if not aoi_layer.isValid() or aoi_layer.geometryType() != 2:
            raise ValueError('AOI must be a polygon layer.')
        transform = QgsCoordinateTransform(aoi_layer.crs(), raster_layer.crs(), QgsProject.instance())
        from qgis.core import QgsGeometry, QgsWkbTypes
        wkts, total_bytes = [], 0
        for feature in aoi_layer.getFeatures():
            geometry = QgsGeometry(feature.geometry())
            if geometry.isNull() or geometry.isEmpty():
                continue
            geometry.transform(transform)
            if not geometry.isGeosValid():
                geometry = geometry.makeValid()
            if (geometry.isNull() or geometry.isEmpty() or
                    QgsWkbTypes.geometryType(geometry.wkbType()) != QgsWkbTypes.PolygonGeometry):
                raise ValueError('AOI geometry is invalid or not polygon after repair.')
            value = geometry.asWkt()
            total_bytes += len(value.encode('utf-8'))
            if total_bytes > 24_000_000 or len(wkts) >= 2000:
                raise ValueError('AOI geometry too complex for safe background export; dissolve/simplify first.')
            wkts.append(value)
        if not wkts:
            raise ValueError('AOI polygon layer contains no usable geometry.')
        return tuple(wkts)

    def _start_large_evidence(self, inputs):
        """Async GDAL stage; only final QGIS geometry/report runs on GUI thread."""
        if self._evidence_job is not None:
            QMessageBox.warning(self.iface.mainWindow(), 'Evidence already running',
                                'Finish or cancel the existing large Evidence task first.')
            return
        try:
            flood = inputs['flood_layer']
            flood_path = Path(flood.source().split('|')[0]).expanduser()
            water_layer = inputs['water_layer']
            water_path = Path(water_layer.source().split('|')[0]).expanduser() if water_layer else None
            aoi_wkts = self._capture_aoi_wkts(inputs['aoi_layer'], flood)
            asset_layer = inputs['asset_layer']
            if asset_layer is not None and asset_layer.isEditable():
                raise ValueError('Save or discard asset-layer edits before running large Evidence.')
            asset_snapshot = ((asset_layer.source(), asset_layer.featureCount())
                              if asset_layer is not None else None)
            layer_ids = {key: layer.id() if layer else None for key, layer in inputs.items()
                         if key in ('flood_layer', 'water_layer', 'aoi_layer', 'asset_layer')}
            flood_value = inputs['flood_value']
            for path in (flood_path, water_path):
                if path is not None and (not path.is_file() or path.is_symlink()):
                    raise ValueError('Evidence source must be a regular local raster.')
            outdir = Path(inputs['output_dir']).expanduser().resolve()
            if outdir.exists() and not outdir.is_dir():
                raise ValueError('Evidence output folder is not a directory.')
            outdir.mkdir(parents=True, exist_ok=True)
            temp = TemporaryDirectory(prefix='.ourdo-large-', dir=str(outdir))
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self.iface.mainWindow(), 'Cannot start large Evidence', safe_failure_message('Start large Evidence', exc))
            return
        dialog = LocalSarProgressDialog(self.iface.mainWindow())
        dialog.setWindowTitle('Ourdo — Large Flood Evidence')
        dialog.setModal(False)
        dialog.resize(560, 190)
        style_ourdo_dialog(dialog)
        layout = QVBoxLayout(dialog)
        label = QLabel('Preparing large raster…')
        label.setWordWrap(True)
        bar = QProgressBar(dialog)
        bar.setRange(0, 100)
        bar.setValue(0)
        cancel_button = QPushButton('Cancel processing')
        layout.addWidget(label)
        layout.addWidget(bar)
        layout.addWidget(cancel_button)
        dialog.processing = True
        events = EvidenceTaskEvents(dialog)
        cancel = threading.Event()
        session = {'cancel': cancel, 'dialog': dialog, 'temp': temp,
                   'inputs': inputs, 'events': events, 'active': True}
        self._evidence_job = session
        # Any QGIS-side asset edits invalidate the exposure result. This avoids
        # silently publishing an asset count computed from a changing layer.
        session['asset_changed'] = False
        session['asset_connections'] = []
        if asset_layer is not None:
            def mark_asset_changed(*_args):
                session['asset_changed'] = True
            for signal_name in ('dataChanged', 'geometryChanged', 'attributeValueChanged',
                                'featureAdded', 'featureDeleted', 'editingStarted',
                                'editingStopped'):
                signal = getattr(asset_layer, signal_name, None)
                if signal is not None:
                    signal.connect(mark_asset_changed)
                    session['asset_connections'].append((signal, mark_asset_changed))

        @pyqtSlot(str, int)
        def on_progress(stage, percent):
            if not session['active']:
                return
            label.setText(stage + ' · ' + str(percent) + '% (GDAL preparation only)')
            bar.setValue(max(0, min(100, percent)))

        events.changed.connect(on_progress, Qt.QueuedConnection)

        def on_cancel():
            if cancel.is_set():
                return
            cancel.set()
            cancel_button.setEnabled(False)
            label.setText('Cancellation requested. Finishing the current safe checkpoint…')

        cancel_button.clicked.connect(on_cancel)

        def work(_task):
            # Do not access any QWidget, QgsMapLayer, QgsProject or other
            # main-thread QObject from a worker thread. Emitting a signal is OK.
            return prepare_large_evidence(
                flood_path=str(flood_path), water_path=str(water_path) if water_path else None,
                aoi_wkts=aoi_wkts, scratch=temp.name,
                flood_value=flood_value,
                progress=lambda stage, value: events.changed.emit(stage, int(value)),
                cancelled=cancel.is_set)

        def finish_session(message, *, success=False):
            """Only main thread may dismiss UI and release the worker's scratch."""
            if not session['active']:
                return
            pump = session.pop('finalization', None)
            if pump is not None and not pump.done:
                pump.cancel()  # close native OGR / QGIS handles first
            session['active'] = False
            for signal, handler in session.pop('asset_connections', ()):
                try:
                    signal.disconnect(handler)
                except (RuntimeError, TypeError):
                    pass
            label.setText(message)
            bar.setRange(0, 1)
            bar.setValue(1 if success else 0)
            dialog.processing = False
            dialog.completion_allowed = True
            cancel_button.setText('Close')
            cancel_button.setEnabled(True)
            try:
                cancel_button.clicked.disconnect(on_cancel)
            except (RuntimeError, TypeError):
                pass
            cancel_button.clicked.connect(dialog.accept)
            try:
                temp.cleanup()
            except OSError as exc:
                QgsMessageLog.logMessage('Temporary Evidence cleanup: ' + safe_exception_label(exc),
                                         'Ourdo Flood QA', Qgis.Warning)
            if self._evidence_job is session:
                self._evidence_job = None

        def verify_inputs(prepared):
            """QGIS object access only while running on the main thread."""
            for source_path, signature in prepared.get('input_file_signatures', {}).items():
                st = Path(source_path).stat()
                if (st.st_size, st.st_mtime_ns) != tuple(signature):
                    raise ValueError('Input raster changed during processing; no Evidence published.')
            for key, original_id in layer_ids.items():
                if original_id is not None:
                    current = QgsProject.instance().mapLayer(original_id)
                    if current is None or not current.isValid():
                        raise ValueError('QGIS ' + key + ' layer was removed or invalidated during processing.')
            if inputs['aoi_layer'] is not None:
                if self._capture_aoi_wkts(inputs['aoi_layer'], inputs['flood_layer']) != aoi_wkts:
                    raise ValueError('AOI geometry changed during processing; no Evidence published.')
            if asset_layer is not None:
                if (session['asset_changed'] or asset_layer.isEditable() or
                        (asset_layer.source(), asset_layer.featureCount()) != asset_snapshot):
                    raise ValueError('Asset layer changed during processing; rerun Evidence with a stable saved layer.')

        def completed(exception, prepared):
            # QgsTask C++ wrapper may already be destroyed; only Python state
            # is consulted. The GUI-thread finalization is cooperatively sliced.
            if not session['active']:
                return
            try:
                if cancel.is_set():
                    finish_session('Cancelled. No Evidence package was published.')
                    return
                if exception is not None:
                    raise exception
                if prepared is None:
                    raise RuntimeError('Background GDAL task returned no result.')
                verify_inputs(prepared)
                bar.setRange(0, 0)  # Unknown time: do not fake a percentage.
                label.setText('Finalizing flood polygons in responsive QGIS slices…')
                from pathlib import Path as _Path
                scratch = _Path(prepared['scratch'])
                steps = iter_finalize_windowed(
                    scratch / 'raw.gpkg', scratch / 'flood_extent.gpkg',
                    inputs['flood_layer'].crs(), inputs['min_area_ha'],
                    inputs['asset_layer'], expected_raw_count=prepared['raw_polygon_count'])
                pump = CooperativeFinalization(steps)
                session['finalization'] = pump

                def advance_finalization():
                    if not session['active']:
                        return
                    try:
                        if cancel.is_set():
                            finish_session('Cancelled during finalization. No Evidence package was published.')
                            return
                        done = pump.tick(max_items=64, max_seconds=0.012)
                        if not done:
                            stage, current, total = pump.stage
                            label.setText('{} · {}{} (QGIS remains usable)'.format(
                                stage, current, ' / ' + str(total) if total else ' processed'))
                            QTimer.singleShot(1, advance_finalization)
                            return
                        if cancel.is_set():
                            finish_session('Cancelled. No Evidence package was published.')
                            return
                        verify_inputs(prepared)
                        # The PDF renderer uses Qt and must stay on GUI thread.
                        # This final, bounded report stage cannot be cancelled.
                        cancel_button.setEnabled(False)
                        label.setText('Publishing GeoPackage and PDF report… (final step)')
                        result = run_analysis(**inputs, windowed_prepared=prepared,
                                              windowed_finalized=pump.value)
                        self.iface.messageBar().pushSuccess('Ourdo Flood QA',
                                                            'Large Evidence completed')
                        finish_session('Evidence created: {} polygons, {} exposed assets.\n{}'.format(
                            result['polygon_count'], result['exposed_asset_count'],
                            inputs['output_dir']), success=True)
                    except Exception as exc:
                        QgsMessageLog.logMessage(safe_exception_label(exc),
                                                 'Ourdo Flood QA', Qgis.Critical)
                        finish_session(safe_failure_message('Evidence', exc))

                QTimer.singleShot(1, advance_finalization)
            except Exception as exc:
                QgsMessageLog.logMessage(safe_exception_label(exc),
                                         'Ourdo Flood QA', Qgis.Critical)
                finish_session(safe_failure_message('Evidence', exc))

        try:
            task = QgsTask.fromFunction('Ourdo — Large Flood Evidence GDAL preparation',
                                        work, on_finished=completed)
            session['task'] = task
            QgsApplication.taskManager().addTask(task)
            self._dock_form(dialog, 'evidence-progress')
        except Exception as exc:
            temp.cleanup()
            self._evidence_job = None
            dialog.processing = False
            dialog.completion_allowed = True
            QMessageBox.critical(self.iface.mainWindow(), 'Task creation failed', safe_failure_message('Create QGIS task', exc))

    def import_gfm(self, _checked=False):
        """Find one GFM observation and import its COG without losing the dialog.

        Search and GDAL import are QGIS background tasks. UI remains modal with
        honest indeterminate progress, inline failure/retry, and explicit
        Continue to evidence after a verified local raster is added to QGIS.
        """
        if self._gfm_dialog is not None:
            if self._gee_dock is not None and self._gee_dock.form_dialog is self._gfm_dialog:
                self._gee_dock.pages.setCurrentWidget(self._gee_dock.form_page)
                self._gee_dock.show()
                self._gee_dock.raise_()
            return
        dialog = GfmProgressDialog(self.iface.mainWindow())
        dialog.setModal(False)
        dialog.setWindowModality(Qt.NonModal)
        self._gfm_dialog = dialog
        style_ourdo_dialog(dialog)
        dialog.setWindowTitle("Ourdo — Sentinel-1 GFM (single observation/tile)")
        dialog.resize(750, 665)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        add_ourdo_header(layout, dialog, "Copernicus GFM", "Search and import classified flood tiles")
        introduction = QLabel("Search and import one pre-classified flood tile.")
        introduction.setToolTip("EODC Copernicus GFM Sentinel-1 SAR. "
            "Single observation only: this does not create a multi-tile or multi-date mosaic.")
        introduction.setWordWrap(True)
        layout.addWidget(introduction)

        coords = QGroupBox("Area · WGS84")
        coords.setToolTip("Longitude/latitude bounding box in EPSG:4326. Use QGIS map extent to fill it.")
        matrix = QGridLayout(coords)
        numbers = []
        for index, name in enumerate(("West", "South", "East", "North")):
            field = QDoubleSpinBox()
            field.setDecimals(6)
            field.setRange(-180.0 if index % 2 == 0 else -90.0,
                           180.0 if index % 2 == 0 else 90.0)
            field.setSingleStep(0.01)
            field.setMinimumHeight(36)
            matrix.addWidget(QLabel(name), index // 2, (index % 2) * 2)
            matrix.addWidget(field, index // 2, (index % 2) * 2 + 1)
            numbers.append(field)

        def use_canvas_extent(silent=False):
            try:
                canvas = self.iface.mapCanvas()
                transform = QgsCoordinateTransform(canvas.mapSettings().destinationCrs(),
                    QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance())
                bounds = transform.transformBoundingBox(canvas.extent())
                box = validate_bbox((bounds.xMinimum(), bounds.yMinimum(),
                                     bounds.xMaximum(), bounds.yMaximum()))
                for widget, coordinate in zip(numbers, box):
                    widget.setValue(coordinate)
                return True
            except Exception as exc:
                if not silent:
                    QMessageBox.warning(dialog, "Map extent unavailable", str(exc))
                return False

        canvas_button = QPushButton("Use map extent")
        canvas_button.clicked.connect(use_canvas_extent)
        matrix.addWidget(canvas_button, 2, 0, 1, 4)
        layout.addWidget(coords)
        if self.iface.mapCanvas().layers():
            use_canvas_extent(silent=True)

        date_form = QFormLayout()
        if self._gee_dock is not None:
            compact_dock_form(date_form)
        beginning, ending = QDateEdit(), QDateEdit()
        for field in (beginning, ending):
            field.setCalendarPopup(True)
            field.setDisplayFormat("yyyy-MM-dd")
            field.setMinimumHeight(36)
        ending.setDate(QDate.currentDate())
        beginning.setDate(QDate.currentDate().addDays(-7))
        date_form.addRow("From", beginning)
        date_form.addRow("Through", ending)
        layout.addLayout(date_form)

        layout.addWidget(QLabel("Scene"))
        results = QComboBox()
        results.setMinimumWidth(0 if self._gee_dock is not None else 440)
        results.addItem("Search to select a scene", None)
        results.setMinimumHeight(36)
        results.setToolTip("EODC STAC scene ID and observation time. Import one tile at a time.")
        layout.addWidget(results)

        status = QLabel("Choose your area and date, then search.")
        status.setToolTip("Requires internet. GFM single-tile coverage may not span the whole AOI. "
            "A scene may be entirely NoData over the chosen bounding box.")
        status.setWordWrap(True)
        layout.addWidget(status)
        progress = QProgressBar(dialog)
        progress.setRange(0, 0)  # No percentage available from EODC or GDAL.
        progress.setTextVisible(False)
        progress.setVisible(False)
        layout.addWidget(progress)
        dialog.status_label = status
        dialog.progress_bar = progress
        task_events = GfmTaskEvents(dialog)
        task_events.step.connect(dialog.show_stage, Qt.QueuedConnection)
        task_events.raster_percent.connect(dialog.show_raster_percent, Qt.QueuedConnection)
        task_events.validation_percent.connect(dialog.show_validation_percent, Qt.QueuedConnection)

        search_button = QPushButton("Search GFM scenes")
        layout.addWidget(search_button)
        destination = QLineEdit(str(Path.home() / "Documents" / "ourdo-gfm-downloads"))
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: destination.setText(
            QFileDialog.getExistingDirectory(dialog, "Choose GFM cache folder", destination.text())
            or destination.text()))
        destination_row = QHBoxLayout()
        destination_row.addWidget(destination)
        destination_row.addWidget(browse)
        layout.addWidget(QLabel("Download folder"))
        layout.addLayout(destination_row)
        destination.setToolTip("GDAL clips the remote Cloud-Optimized GeoTIFF via HTTP Range requests. "
            "Network/TLS failures may occur. Review output coverage and source quality before reporting. Single-tile import.")

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        import_button = buttons.button(QDialogButtonBox.Ok)
        import_button.setText("Import selected tile")
        import_button.setEnabled(False)
        mark_ourdo_button(import_button)
        close_button = buttons.button(QDialogButtonBox.Cancel)
        close_button.setText("Close")
        close_button.clicked.connect(dialog.reject)
        back_button = QPushButton("← Workflows")
        footer = QHBoxLayout()
        footer.addWidget(back_button)
        footer.addStretch(1)
        footer.addWidget(buttons)
        layout.addLayout(footer)
        cancel_task_button = QPushButton("Cancel operation")
        cancel_task_button.setVisible(False)
        layout.addWidget(cancel_task_button)

        chosen = []
        search_signature = [None]
        ready_raster_id = [None]
        current_job = [None]
        back_requested = [False]
        # Poll worker-owned completion event, not a deleted QgsTaskWrapper.
        lifecycle_timer = QTimer(dialog)
        lifecycle_timer.setInterval(500)
        task_manager = QgsApplication.taskManager()
        session = self._gfm_session
        if session:
            for widget, coordinate in zip(numbers, session['bbox']):
                widget.setValue(coordinate)
            beginning.setDate(QDate.fromString(session['from'], 'yyyy-MM-dd'))
            ending.setDate(QDate.fromString(session['through'], 'yyyy-MM-dd'))
            destination.setText(session['folder'])
            status.setText("Previous coordinates restored. Search again to verify available scenes.")

        def current_bbox():
            return validate_bbox([v.value() for v in numbers])

        def current_signature():
            return (current_bbox(),
                    beginning.date().toString('yyyy-MM-dd'),
                    ending.date().toString('yyyy-MM-dd'))

        def set_busy(busy, message=None):
            dialog.processing = busy
            progress.setVisible(busy)
            cancel_task_button.setVisible(busy)
            cancel_task_button.setEnabled(busy)
            if busy:
                progress.setRange(0, 0)
                dialog.current_stage = 0
                dialog.cancellation_requested = False
            for widget in (*numbers, beginning, ending, canvas_button,
                           results, search_button, destination, browse):
                widget.setEnabled(not busy and ready_raster_id[0] is None)
            close_button.setEnabled(not busy)
            back_button.setEnabled(not busy)
            import_button.setEnabled(not busy and
                                     (ready_raster_id[0] is not None or bool(chosen)))
            if message is not None:
                status.setText(message)

        def invalidate_search(*_args):
            if dialog.processing or ready_raster_id[0] is not None:
                return
            chosen.clear()
            search_signature[0] = None
            results.clear()
            results.addItem("Search again for the selected area/date", None)
            import_button.setEnabled(False)

        for field in numbers:
            field.valueChanged.connect(invalidate_search)
        beginning.dateChanged.connect(invalidate_search)
        ending.dateChanged.connect(invalidate_search)

        def report_problem(job, error):
            details = safe_exception_label(error)
            QgsMessageLog.logMessage(job.label + " failed: " + details,
                                     'Ourdo GFM', Qgis.Warning)
            return details

        def render_search_result(job):
            results.clear()
            if job.cancel_requested.is_set():
                results.addItem("Search cancelled — retry when ready", None)
                return "GFM search cancelled. No source was imported."
            if job.error is not None:
                results.addItem("Search failed — change inputs or retry", None)
                return "GFM search failed: " + report_problem(job, job.error)
            outcome = job.result
            if outcome is None:
                results.addItem("Search failed — retry", None)
                return "GFM search returned no result. Inspect Ourdo GFM logs."
            chosen.extend(outcome['items'])
            search_signature[0] = job.search_signature
            for index, item in enumerate(chosen):
                results.addItem(f"{item['datetime']} | {item['id'][:85]}", index)
            if not chosen:
                results.addItem("No GFM scenes — change AOI or dates", None)
            note = "Results: {} scene/tile(s).".format(len(chosen))
            if outcome.get('has_more'):
                note += " FIRST PAGE ONLY — narrow dates or AOI."
            return note + " Select ONE observation, not a full-event composite."

        def render_import_result(job):
            if isinstance(job.error, GfmImportCancelled):
                return "GFM import cancelled at a safe checkpoint; no new raster was added."
            if job.error is not None:
                return "GFM import failed: " + report_problem(job, job.error)
            result = job.result
            if result is None:
                if job.cancel_requested.is_set():
                    return "GFM import cancelled. No raster was added to QGIS."
                return "GFM import ended without a result. Inspect Ourdo GFM logs."
            try:
                output, meta = result
                layer = QgsRasterLayer(str(output),
                                       "GFM Sentinel-1 " + meta['observation_utc'][:10])
                if not layer.isValid():
                    raise ValueError("GDAL saved the GeoTIFF but QGIS cannot open it")
                from .flood_presentation import apply_flood_style
                apply_flood_style(layer)
                QgsProject.instance().addMapLayer(layer)
                ready_raster_id[0] = layer.id()
                import_button.setText("Export flood map (optional) →")
                import_button.setEnabled(True)
            except Exception as exc:
                return "GFM layer load failed: " + report_problem(job, exc)
            suffix = (" Import completed before cancellation took effect."
                      if job.cancel_requested.is_set() else "")
            return ("Map ready for review in QGIS (Copernicus GFM). This is ONE "
                    "observation/tile, NOT full-event AOI coverage. Export is optional." + suffix)

        def conclude_job(job, callback_error=None):
            """Idempotent main-thread completion, without QgsTask dereferencing."""
            if current_job[0] is not job:
                return
            # If native QGIS signals arrive before the worker releases GDAL,
            # wait for its thread-owned done marker instead.
            if job.worker_started.is_set() and not job.worker_done.is_set():
                return
            if not job.claim_finalization():
                return
            job.release_task_reference()
            lifecycle_timer.stop()
            current_job[0] = None
            if callback_error is not None and job.error is None:
                job.error = callback_error
            status_message = job.label + " failed to finalize"
            try:
                if job.label == 'GFM search':
                    status_message = render_search_result(job)
                else:
                    status_message = render_import_result(job)
            except Exception as exc:
                status_message = job.label + " UI completion failed: " + report_problem(job, exc)
            finally:
                # Never leave the dialog trapped in processing=True after a
                # failed/terminated task or a GUI-layer import exception.
                set_busy(False, status_message)

        def inspect_lifecycle():
            """Fall back to worker completion if on_finished is skipped by QGIS."""
            job = current_job[0]
            if job is None or not dialog.processing:
                lifecycle_timer.stop()
                return
            if job.worker_done.is_set():
                conclude_job(job)
                return
            if job.worker_started.is_set():
                return  # Do not unlock while a GDAL network call is still running.
            # Never infer task deletion from an empty activeTasks() snapshot:
            # queued tasks can be pending and SIP can collect an unretained proxy.
            # Only the QGIS taskAboutToBeDeleted signal proves native removal.
            if job.native_removed and not job.worker_started.is_set():
                job.error = RuntimeError("QGIS deleted the task before execution")
                job.worker_done.set()
                conclude_job(job)

        def task_deleted(task_id):
            job = current_job[0]
            if job is None or not job.note_native_deletion(task_id):
                return
            if not job.worker_started.is_set() and not job.worker_done.is_set():
                job.error = RuntimeError("QGIS deleted the task before execution")
                job.worker_done.set()
            if job.worker_done.is_set():
                conclude_job(job)

        lifecycle_timer.timeout.connect(inspect_lifecycle)
        task_manager.taskAboutToBeDeleted.connect(task_deleted)

        def begin_job(job):
            current_job[0] = job
            lifecycle_timer.start()

        def register_task(job, task):
            """Keep Python QgsTask proxy alive; manager owns the native C++ task."""
            task_id = task_manager.addTask(task)
            job.retain_task(task, task_id)

        def search():
            if dialog.processing or ready_raster_id[0] is not None:
                return
            try:
                bbox, start, end = current_signature()
                from .gfm_stac import validate_dates
                validate_dates(start, end)
            except ValueError as exc:
                status.setText(safe_failure_message("Search GFM", exc))
                return
            chosen.clear()
            search_signature[0] = None
            results.clear()
            results.addItem("Searching STAC…", None)
            job = GfmJobState('GFM search')
            job.search_signature = (bbox, start, end)
            set_busy(True, "Searching EODC GFM STAC in the background…")
            begin_job(job)

            def worker(_task):
                return job.run(lambda: search_gfm(bbox, start, end))

            def completed(exception, _outcome):
                conclude_job(job, exception)

            try:
                task = QgsTask.fromFunction(
                    "Ourdo — discover Copernicus GFM scenes", worker,
                    on_finished=completed)
                register_task(job, task)
            except Exception as exc:
                job.error = exc
                job.worker_done.set()
                conclude_job(job)
            # Retain the Python proxy in job; never dereference it for Cancel.

        def import_selected():
            if dialog.processing:
                return
            if ready_raster_id[0] is not None:
                dialog.completion_allowed = True
                dialog.accept()
                return
            index = results.currentData()
            if index is None or not 0 <= index < len(chosen):
                status.setText("Choose a GFM scene from the search results first.")
                return
            try:
                signature = current_signature()
                if signature != search_signature[0]:
                    status.setText("Area or dates changed. Search again before importing.")
                    return
                folder = destination.text().strip()
                if not folder:
                    raise ValueError("Choose a local download folder")
                item = dict(chosen[index])
            except ValueError as exc:
                status.setText(safe_failure_message("Validate GFM input", exc))
                return
            bbox = signature[0]
            job = GfmJobState('GFM import')
            set_busy(True, "Importing GFM COG; QGIS remains usable. "
                     "Steps and real raster-validation progress will appear below.")
            begin_job(job)

            def worker(task):
                def cancelled():
                    if job.cancel_requested.is_set():
                        return True
                    try:
                        return task.isCanceled()
                    except RuntimeError:
                        # Deleted C++ wrapper during worker: stop safely.
                        return True

                def process():
                    return import_gfm_tile(
                        item, bbox, folder,
                        cancel_checker=cancelled,
                        stage_callback=lambda message: task_events.step.emit(message),
                        progress_callback=task_events.raster_percent.emit,
                        validation_progress_callback=task_events.validation_percent.emit)

                return job.run(process)

            def completed(exception, _result):
                conclude_job(job, exception)

            try:
                task = QgsTask.fromFunction(
                    "Ourdo — import one Copernicus GFM COG", worker,
                    on_finished=completed)
                register_task(job, task)
            except Exception as exc:
                job.error = exc
                job.worker_done.set()
                conclude_job(job)

        def request_cancel():
            job = current_job[0]
            if not dialog.processing or job is None:
                return
            if job.worker_done.is_set():
                conclude_job(job)
                return
            if job.cancel_requested.is_set():
                return
            # No access to QgsTaskWrapper here. The native object may be deleted
            # even if the Python proxy is still in memory.
            job.request_cancel()
            dialog.cancellation_requested = True
            cancel_task_button.setEnabled(False)
            status.setText("Cancellation requested. QGIS is usable while the current "
                           "EODC/GDAL operation reaches a safe checkpoint.")

        self._gfm_cancel_hook = request_cancel

        def navigate_back():
            if dialog.processing:
                return
            back_requested[0] = True
            dialog.reject()

        def finish_dialog(result):
            if self._gfm_dialog is dialog:
                self._gfm_dialog = None
            self._gfm_cancel_hook = None
            lifecycle_timer.stop()
            try:
                task_manager.taskAboutToBeDeleted.disconnect(task_deleted)
            except (RuntimeError, TypeError):
                pass
            self._gfm_session = {
                'bbox': tuple(v.value() for v in numbers),
                'from': beginning.date().toString('yyyy-MM-dd'),
                'through': ending.date().toString('yyyy-MM-dd'),
                'folder': destination.text(),
            }
            if result == QDialog.Accepted and ready_raster_id[0] is not None:
                QTimer.singleShot(0, lambda: self.run(selected_raster_id=ready_raster_id[0]))
            elif back_requested[0]:
                QTimer.singleShot(0, self.open_workspace)

        search_button.clicked.connect(search)
        import_button.clicked.connect(import_selected)
        back_button.clicked.connect(navigate_back)
        cancel_task_button.clicked.connect(request_cancel)
        dialog.finished.connect(finish_dialog)
        self._dock_form(dialog, 'gfm')

