"""Safe diagnostic labels for plugin-owned logs.

Do not write exception repr/str or traceback to shared QGIS logs: network
errors may include OAuth tokens, signed URLs or full filesystem paths.
This module deliberately has no PyQGIS imports, so it can be tested offline.
"""
from pathlib import Path
import traceback


def safe_exception_label(error):
    """Return exception *type* and final source location, never its payload."""
    name = type(error).__name__
    # Exception names are normal Python identifiers, but never trust a subclass
    # to supply user data in its string representation.
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else ()
    if not frames:
        return name
    frame = frames[-1]
    filename = Path(frame.filename).name
    return f'{name} at {filename}:{frame.lineno}'


def safe_failure_message(operation, error):
    """User-facing result for unexpected exceptions without credential leaks."""
    return f'{operation} failed ({safe_exception_label(error)}). Check QGIS Log Messages.'
