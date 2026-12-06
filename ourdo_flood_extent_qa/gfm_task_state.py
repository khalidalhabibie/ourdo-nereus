"""Thread-safe GFM job state independent of QGIS/SIP task wrapper ownership.

The QgsTaskManager owns QgsTask C++ lifetimes. Never keep a QgsTaskWrapper as the
authority for whether a GFM operation is active or cancelled after scheduling.
"""
from threading import Event, Lock


class GfmJobState:
    def __init__(self, label):
        self.label = label
        self.cancel_requested = Event()
        self.worker_started = Event()
        self.worker_done = Event()
        self.result = None
        self.error = None
        self.finalized = False
        self._finalize_lock = Lock()
        # Keep the Python QgsTask wrapper alive until QGIS completes/deletes it.
        # Never call native methods through this reference after registration.
        self.task_ref = None
        self.task_id = None
        self.native_removed = False

    def run(self, operation):
        """Run in worker thread; convert exceptions to recorded outcomes.

        Always set worker_done so a main-thread watchdog can restore the UI if
        QGIS does not invoke the on_finished callback.
        """
        self.worker_started.set()
        try:
            self.result = operation()
        except Exception as exc:
            self.error = exc
        finally:
            self.worker_done.set()
        return self.result

    def request_cancel(self):
        self.cancel_requested.set()

    def claim_finalization(self):
        """Idempotent handoff to GUI from callback OR watchdog, not both."""
        with self._finalize_lock:
            if self.finalized:
                return False
            self.finalized = True
            return True


    def retain_task(self, task, task_id):
        """Retain Python wrapper for the lifetime of a QGIS managed task."""
        if task is None or not isinstance(task_id, int) or task_id <= 0:
            raise ValueError("QGIS did not register a valid background task")
        self.task_ref = task
        self.task_id = task_id

    def note_native_deletion(self, task_id):
        """Qt's taskAboutToBeDeleted is authoritative; never dereference task."""
        if self.task_id != task_id:
            return False
        self.native_removed = True
        self.task_ref = None
        return True

    def release_task_reference(self):
        """Release Python keepalive without touching the (possibly deleted) C++ object."""
        self.task_ref = None
