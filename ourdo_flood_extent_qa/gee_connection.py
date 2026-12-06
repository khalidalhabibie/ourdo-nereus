"""Stage 1: account/project and Sentinel-1 discovery for native QGIS Earth Engine mode.

This module intentionally imports no QGIS or Google libraries at module import time.
The installed Google Earth Engine Python SDK owns OAuth token storage; Ourdo
stores ONLY the non-secret user-provided Google Cloud project ID in QSettings.
No flood processing, downloads or export jobs are invoked here.
"""

import importlib

_PRIVATE_SDK_PATH = None

def configure_private_sdk(qgis_profile_dir):
    """Provide active QGIS profile path without importing QGIS in pure Python code."""
    global _PRIVATE_SDK_PATH
    from .gee_sdk_installer import dependency_dir
    _PRIVATE_SDK_PATH = dependency_dir(qgis_profile_dir)

import re
from datetime import date, timedelta

PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
MAX_QUERY_DAYS = 32
MAX_BBOX_DEGREES2 = 4.0


class MissingEarthEngineSDK(RuntimeError):
    """Earth Engine Python SDK isn't importable in the Python used by QGIS."""


def validate_project_id(project):
    if not isinstance(project, str) or not PROJECT_RE.fullmatch(project.strip()):
        raise ValueError(
            "Enter a Google Cloud *project ID* (6–30 lowercase letters, digits or hyphens), "
            "not the display name, number, OAuth token, or service-account key."
        )
    return project.strip()


def validate_query(*, bbox, start, end, orbit="DESCENDING", polarization="VH"):
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        raise ValueError("Zoom to a QGIS AOI; expected WGS84 west, south, east, north.")
    try:
        west, south, east, north = map(float, bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid WGS84 AOI coordinates.") from exc
    from math import isfinite
    if not all(isfinite(value) for value in (west, south, east, north)):
        raise ValueError("AOI coordinates must be finite.")
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Invalid AOI, or crosses the antimeridian.")
    if (east - west) * (north - south) > MAX_BBOX_DEGREES2:
        raise ValueError("AOI exceeds 4 square degrees; zoom further into the study area.")
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError("Use ISO dates YYYY-MM-DD.") from exc
    if a > b or (b - a).days >= MAX_QUERY_DAYS or b > date.today():
        raise ValueError("Choose ordered dates (up to 32 inclusive days) ending no later than today.")
    if orbit not in ("ASCENDING", "DESCENDING") or polarization not in ("VH", "VV"):
        raise ValueError("Choose a valid orbit pass and Sentinel-1 VV/VH polarization.")
    return dict(bbox=[west, south, east, north], start=a.isoformat(),
                end_exclusive=(b + timedelta(days=1)).isoformat(),
                orbit=orbit, polarization=polarization)


def load_ee():
    """Defer optional dependency so legacy flood inputs work without Google SDK."""
    try:
        if _PRIVATE_SDK_PATH is not None:
            from .gee_sdk_installer import add_sdk_path
            add_sdk_path(_PRIVATE_SDK_PATH)
        return importlib.import_module("ee")
    except ImportError as exc:
        raise MissingEarthEngineSDK(
            "Earth Engine Python SDK is absent from QGIS Python. Install 'earthengine-api' "
            "using the Install Earth Engine SDK button in Mode C, or check the tester guide."
        ) from exc


def connect(project, *, authenticate=False, force_auth=False, ee_module=None):
    """Confirm a live API call, rather than treating OAuth completion as connectivity."""
    project = validate_project_id(project)
    ee = ee_module if ee_module is not None else load_ee()
    if force_auth and not authenticate:
        raise ValueError("Changing Google account requires an explicit authentication request.")
    if authenticate:
        # Ordinary Connect reuses existing Google SDK credentials if available.
        # The *explicit* Change account flow forces fresh localhost OAuth.
        # Browser account selection depends on the user's Google browser session.
        if force_auth:
            ee.Authenticate(auth_mode="localhost", force=True)
        else:
            ee.Authenticate(auth_mode="localhost")
    ee.Initialize(project=project)
    response = ee.Number(1).getInfo()  # one actual, tiny request against Google API
    if response != 1:
        raise RuntimeError("Earth Engine API did not confirm an expected response.")
    return {"project": project, "api_reachable": True, "scope": "probe_only"}


def check_sentinel1(project, *, bbox, start, end, orbit="DESCENDING", polarization="VH", ee_module=None):
    """Read-only scene count for the current QGIS map AOI, never trigger processing/export."""
    project = validate_project_id(project)
    args = validate_query(bbox=bbox, start=start, end=end, orbit=orbit, polarization=polarization)
    ee = ee_module if ee_module is not None else load_ee()
    ee.Initialize(project=project)
    collection = (ee.ImageCollection("COPERNICUS/S1_GRD")
                  .filterBounds(ee.Geometry.Rectangle(args["bbox"]))
                  .filterDate(args["start"], args["end_exclusive"])
                  .filter(ee.Filter.eq("instrumentMode", "IW"))
                  .filter(ee.Filter.listContains("transmitterReceiverPolarisation", polarization))
                  .filter(ee.Filter.eq("orbitProperties_pass", orbit)))
    count = collection.size().getInfo()
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise RuntimeError("Unexpected Earth Engine Sentinel-1 catalogue response.")
    return {"project": project, "count": count, "start": args["start"],
            "end_inclusive": end, "orbit": orbit, "polarization": polarization,
            "bbox": args["bbox"], "note": "Catalogue matches; NOT full AOI coverage or a flood result."}


def explain_error(exc):
    """No raw OAuth token, account name, endpoint query or credentials in UI/logs."""
    if isinstance(exc, MissingEarthEngineSDK):
        return str(exc)
    message = str(exc).lower()
    if any(x in message for x in ("credential", "unauthenticat", "invalid_grant", "401", "login required")):
        return "Google authentication is unavailable or expired. Click Connect Google again."
    if any(x in message for x in ("403", "permission", "not registered", "earth engine is not enabled", "access denied")):
        return "Cloud project lacks Earth Engine API access/permissions. Check project registration, API enablement and account access."
    if any(x in message for x in ("timeout", "connection", "network", "ssl", "certificate", "dns", "name resolution", "503")):
        return "Earth Engine endpoint unreachable from QGIS. Check network, proxy, firewall, SSL and https://earthengine.googleapis.com."
    return "Earth Engine check failed (" + type(exc).__name__ + "). Check QGIS/Python SDK and project settings; do not share OAuth tokens."
