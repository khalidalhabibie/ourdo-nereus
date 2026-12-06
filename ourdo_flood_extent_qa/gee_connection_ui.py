"""Native QGIS Phase-1 Google Earth Engine connectivity and scene-availability UI.

No in-browser processing, generated JS, image export or remote downloads here.
Authentication is interactive via the *official* Python SDK localhost OAuth;
remote calls run as QgsTask workers (never blocking the main QGIS interface).
"""

from qgis.PyQt.QtCore import QDate, QSettings, QTimer, QObject, Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
)
from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsMessageLog, QgsProject, QgsTask, Qgis,
)

from .gee_connection import (connect, check_sentinel1, explain_error,
                             validate_project_id, validate_query, configure_private_sdk, load_ee)
from .gee_sdk_installer import install_sdk, sdk_requirement, DependencyInstallError
from .gee_cloud_ui import GeeCloudDialog
from .gfm_task_state import GfmJobState
import time
from .ourdo_theme import add_ourdo_header, mark_ourdo_button, style_ourdo_dialog

SETTINGS_PROJECT = "ourdo/flood_extent_qa/gee_project_id"


class _SdkStageSignals(QObject):
    """Only emits Qt signals from worker thread; actual UI updates are queued."""
    stage = pyqtSignal(str)


class GeeConnectionDialog(QDialog):
    def __init__(self, iface, parent=None, on_import=None, on_back=None, dock_host=None):
        super().__init__(parent or iface.mainWindow())
        self.iface = iface
        self.dock_host = dock_host
        self.on_import = on_import
        self.on_back = on_back
        self.setWindowTitle("Ourdo — Earth Engine setup")
        style_ourdo_dialog(self)
        self.resize(740, 610)
        self._connected_project = None
        self._auth_attempted = False
        self._busy = False
        self._task = None
        self._job = None
        self._job_finalizer = None
        self._job_timer = QTimer(self)
        self._job_timer.setInterval(500)
        self._job_timer.timeout.connect(self._check_job)
        self._sdk_started_at = None
        self._sdk_stage_label = None
        self._sdk_elapsed_timer = QTimer(self)
        self._sdk_elapsed_timer.setInterval(1000)
        self._sdk_elapsed_timer.timeout.connect(self._refresh_sdk_elapsed)
        self._sdk_signals = _SdkStageSignals(self)
        self._sdk_signals.stage.connect(self._on_sdk_stage, Qt.QueuedConnection)
        self._sdk_ready = False
        self._cloud_dialog = None
        self._qgis_profile = QgsApplication.qgisSettingsDirPath()
        configure_private_sdk(self._qgis_profile)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        add_ourdo_header(layout, self, "Earth Engine", "Connect and find Sentinel-1 scenes")

        account_heading = QLabel("1. Google Earth Engine")
        account_heading.setStyleSheet("font-size: 13px; font-weight: 700;")
        layout.addWidget(account_heading)

        sdk_row = QHBoxLayout()
        sdk_row.setSpacing(10)
        self.sdk_status = QLabel("Checking SDK…")
        self.sdk_status.setWordWrap(False)
        self.sdk_status.setToolTip("The Earth Engine Python SDK runs in your private QGIS profile.")
        self.install_button = QPushButton("Install SDK")
        self.install_button.setToolTip(
            "Installs the Google Earth Engine Python SDK into your private QGIS profile after approval. "
            "Requires internet access. No QGIS system packages are modified.")
        self.install_button.clicked.connect(self._install_sdk)
        sdk_row.addWidget(self.sdk_status, 1)
        sdk_row.addWidget(self.install_button)
        layout.addLayout(sdk_row)

        project_row = QHBoxLayout()
        project_row.setSpacing(12)
        label = QLabel("Cloud project")
        label.setMinimumWidth(110)
        self.project = QLineEdit(QSettings().value(SETTINGS_PROJECT, "", type=str))
        self.project.setPlaceholderText("Google Cloud Project ID")
        self.project.setMinimumHeight(36)
        self.project.setToolTip("Register this Cloud project for Earth Engine and enable the API. "
                                "Only its owner can verify the selected free/commercial tier and quotas.")
        self.project.textChanged.connect(self._invalidate_connection)
        project_row.addWidget(label)
        project_row.addWidget(self.project, 1)
        layout.addLayout(project_row)

        self.status = QLabel("Not connected")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        account_actions = QHBoxLayout()
        account_actions.setSpacing(10)
        self.connect_button = mark_ourdo_button(QPushButton("Connect Google"))
        self.connect_button.setToolTip(
            "Reuse existing Google Earth Engine credentials, or open the Google "
            "sign-in browser if no credentials are saved.")
        self.switch_button = QPushButton("Change Google account")
        self.switch_button.setToolTip(
            "Reauthenticate with Google even if credentials already exist. "
            "You can select another account if Google's browser sign-in offers it.")
        self.switch_button.setVisible(False)
        account_actions.addWidget(self.connect_button, 1)
        account_actions.addWidget(self.switch_button, 1)
        layout.addLayout(account_actions)
        layout.addSpacing(8)

        # Stage 1 is account setup only. AOI and scene acquisition happen once
        # in the professional Stage 2 workflow, not in duplicate date forms.
        scenes_heading = QLabel("2. Start flood analysis")
        scenes_heading.setStyleSheet("font-size: 13px; font-weight: 700;")
        layout.addWidget(scenes_heading)
        scene_help = QLabel("Next: choose an area on the QGIS map, select two matching Sentinel-1 scenes, and save results locally or to Google Drive.")
        scene_help.setWordWrap(True)
        layout.addWidget(scene_help)
        self.cloud_button = mark_ourdo_button(QPushButton("Select area & imagery →"))
        self.cloud_button.setEnabled(False)
        self.cloud_button.clicked.connect(self._open_cloud)
        layout.addWidget(self.cloud_button)
        self.connect_button.clicked.connect(lambda: self._connect(authenticate=True))
        self.switch_button.clicked.connect(self._change_google_account)

        small_note = QLabel(
            'GEE requires a registered Google Cloud project with Earth Engine enabled. '
            'Check your project eligibility and quota before processing; commercial or '
            'operational government use generally requires a paid Earth Engine plan. '
            'Ourdo cannot determine billing status and never starts a billable export '
            'without your explicit action. '
            '<a href="https://developers.google.com/earth-engine/guides/access">Setup</a> · '
            '<a href="https://developers.google.com/earth-engine/guides/noncommercial_tiers">Noncommercial quotas</a> · '
            '<a href="https://developers.google.com/earth-engine/guides/transition_to_commercial">Commercial use</a>')
        small_note.setWordWrap(True)
        small_note.setOpenExternalLinks(True)
        small_note.setToolTip("Google SDK manages credentials; Ourdo does not store OAuth tokens. "
                              "Google may request Drive access for GeoTIFF exports. "
                              "Cloud usage and billing depend on your project and Google terms.")
        small_note.setStyleSheet("font-size: 11px;")
        layout.addWidget(small_note)
        layout.addStretch(1)

        self.back_button = QPushButton("← Workflows")
        self.back_button.clicked.connect(self._back_to_workflows)
        close = QPushButton("Close")
        close.clicked.connect(self.dock_host.hide if self.dock_host else self.close)
        navigation = QHBoxLayout()
        navigation.addWidget(self.back_button)
        navigation.addStretch(1)
        navigation.addWidget(close)
        layout.addLayout(navigation)
        self._refresh_sdk_status()
        self._refresh_auth_actions()

    def _refresh_auth_actions(self):
        """Show one primary action; account switching is explicit and secondary."""
        connected = self._connected_project == self.project.text().strip()
        self.connect_button.setVisible(not connected)
        self.switch_button.setVisible(connected or self._auth_attempted)

    def _change_google_account(self):
        if self._busy:
            return
        answer = QMessageBox.question(
            self, "Change Google account?",
            "Google will open a new sign-in flow even if you are already signed in. "
            "This may replace credentials shared by other Earth Engine Python "
            "applications on this computer. The Cloud Project ID will stay the same. "
            "Choose another account in your browser if offered. Continue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self._connect(authenticate=True, force_auth=True)

    def _back_to_workflows(self):
        # Navigation remains available during OAuth/SDK work. Hiding this
        # persistent dialog is safe: its QgsTask still owns its callback and
        # will update state even if this view is not visible.
        if not self.isVisible():
            return
        if self.dock_host:
            self.dock_host.hide()
        else:
            self.hide()
        if callable(self.on_back):
            QTimer.singleShot(0, self.on_back)

    def _refresh_sdk_status(self):
        try:
            ee = load_ee()
            version = getattr(ee, "__version__", "installed")
            self.sdk_status.setText("SDK ready · " + str(version))
            self._sdk_ready = True
            self.install_button.setEnabled(False)
            return True
        except (ImportError, RuntimeError):
            self.sdk_status.setText("SDK unavailable")
            self._sdk_ready = False
            self.install_button.setEnabled(not self._busy)
            return False

    def _install_sdk(self):
        if self._busy:
            return
        try:
            requirement = sdk_requirement(__import__('sys').version_info[:2])
        except DependencyInstallError as exc:
            self.sdk_status.setText(str(exc))
            return
        reply = QMessageBox.question(
            self, "Install Google Earth Engine SDK?",
            "Install " + requirement + " and its dependencies in your QGIS profile? "
            "If pip is missing, Ourdo will first download a SHA-256-verified "
            "pip 26.1.2 wheel from PyPI into the same private profile. "
            "This needs internet access and disk space, but does not modify "
            "QGIS system Python packages. Continue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        self._sdk_started_at = time.monotonic()
        self._sdk_stage_label = "Checking QGIS Python"
        self._sdk_elapsed_timer.start()
        self._refresh_sdk_elapsed()
        self.sdk_status.setText("Installing SDK…")

        def complete(result):
            # The import is verified in QGIS itself, not merely in pip's process.
            if self._refresh_sdk_status():
                self.status.setText("SDK ready. Sign in with Google to continue.")
            else:
                self.status.setText("SDK downloaded but cannot be imported by QGIS; "
                                    "restart QGIS or inspect the private installation log.")
        self._launch("SDK install", lambda task: install_sdk(
            self._qgis_profile, canceled=task.isCanceled,
            on_stage=self._sdk_signals.stage.emit), complete,
            pass_task=True)

    def _on_sdk_stage(self, stage):
        if self._sdk_started_at is not None:
            self._sdk_stage_label = stage
            self._refresh_sdk_elapsed()

    def _refresh_sdk_elapsed(self):
        if self._sdk_started_at is None:
            return
        elapsed = max(0, int(time.monotonic() - self._sdk_started_at))
        self.status.setText(f"{self._sdk_stage_label} · {elapsed}s")
        self.status.setToolTip("Detailed installation log is stored in your QGIS profile: "
                               "ourdo/flood-extent-qa/ee-sdk-install.log")

    def _check_job(self):
        if self._job is not None and callable(self._job_finalizer):
            self._job_finalizer()

    def _invalidate_connection(self, *_args):
        self._connected_project = None
        self._auth_attempted = False
        self._refresh_auth_actions()
        if not self._busy:
            self.status.setText("Not connected to this project")
        self.cloud_button.setEnabled(False)

    def _busy_ui(self, active):
        self._busy = active
        # Never trap the user during browser OAuth or a slow cloud request.
        self.back_button.setEnabled(True)
        for widget in (self.project, self.connect_button, self.switch_button):
            widget.setEnabled(not active)
        self.install_button.setEnabled(not active and not self._sdk_ready)
        self.cloud_button.setEnabled(not active and self._connected_project == self.project.text().strip())

    def _launch(self, name, worker, complete, *, pass_task=False):
        if self._busy:
            return
        self._busy_ui(True)
        job = GfmJobState(name)
        self._job = job
        manager = QgsApplication.taskManager()

        def finish_job(callback_error=None):
            if self._job is not job:
                return
            if job.native_removed and not job.worker_started.is_set():
                job.error = RuntimeError("QGIS removed the task before execution")
                job.worker_done.set()
            if not job.worker_done.is_set() or not job.claim_finalization():
                return
            self._job = None
            self._job_finalizer = None
            self._job_timer.stop()
            job.release_task_reference()
            self._task = None
            try:
                manager.taskAboutToBeDeleted.disconnect(task_deleted)
            except (RuntimeError, TypeError):
                pass
            self._sdk_elapsed_timer.stop()
            self._sdk_started_at = None
            error = job.error if job.error is not None else callback_error
            self._busy_ui(False)
            try:
                if error is not None:
                    self._connected_project = None
                    self.status.setText(str(error) if isinstance(error, DependencyInstallError)
                                        else explain_error(error))
                    if name == "SDK install":
                        self._refresh_sdk_status()
                        # SDK install errors remain visible, not overwritten by UI reset.
                        self.status.setText(str(error) if isinstance(error, DependencyInstallError)
                                            else "SDK installation failed: " + type(error).__name__)
                    QgsMessageLog.logMessage("Earth Engine " + name + " failed: " + type(error).__name__,
                                             "Ourdo Earth Engine", Qgis.Warning)
                else:
                    complete(job.result)
            except Exception as exc:
                self.status.setText("Earth Engine completion error: " + type(exc).__name__)
                QgsMessageLog.logMessage("Earth Engine " + name + " completion failed: " + type(exc).__name__,
                                         "Ourdo Earth Engine", Qgis.Warning)
            finally:
                self._busy_ui(False)
                self._refresh_auth_actions()

        def task_deleted(task_id):
            if self._job is not job or not job.note_native_deletion(task_id):
                return
            finish_job()

        manager.taskAboutToBeDeleted.connect(task_deleted)
        self._job_finalizer = finish_job
        self._job_timer.start()
        def guarded_worker(task):
            return job.run(lambda: worker(task) if pass_task else worker())
        try:
            task = QgsTask.fromFunction("Ourdo Earth Engine — " + name,
                                        guarded_worker, on_finished=lambda error, result: finish_job(error))
            task_id = manager.addTask(task)
            job.retain_task(task, task_id)
            self._task = task
        except Exception as exc:
            job.error = exc
            job.worker_done.set()
            finish_job()

    def _connect(self, *, authenticate=True, force_auth=False):
        if self._busy:
            return
        try:
            project = validate_project_id(self.project.text())
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self._auth_attempted = True
        self._connected_project = None
        self._refresh_auth_actions()
        self.status.setText("Opening Google account sign-in…" if force_auth
                            else "Checking saved Google credentials…")

        def complete(info):
            self._connected_project = info["project"]
            QSettings().setValue(SETTINGS_PROJECT, info["project"])
            self.status.setText("Connected · " + info["project"])
        self._launch("change Google account" if force_auth else "connect Google",
                     lambda: connect(project, authenticate=authenticate,
                                     force_auth=force_auth), complete)

    def _open_cloud(self):
        project = self.project.text().strip()
        if self._busy or self._connected_project != project:
            self.status.setText('Connect to Google before continuing.')
            return
        if self.dock_host is not None:
            self.dock_host.show_cloud(project)
            return
        if self._cloud_dialog is None or self._cloud_dialog.project != project:
            if self._cloud_dialog is not None:
                self._cloud_dialog.close()
            self._cloud_dialog = GeeCloudDialog(self.iface, project, self, on_import=self.on_import)
        # Setup and analysis are consecutive steps, not two parallel windows.
        # Keep setup alive for Back, but never leave it covering the map.
        self.hide()
        self._cloud_dialog.show()
        self._cloud_dialog.raise_()
        self._cloud_dialog.activateWindow()
