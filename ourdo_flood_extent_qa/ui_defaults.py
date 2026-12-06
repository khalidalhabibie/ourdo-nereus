"""Small, framework-independent UI helpers for the Ourdo QGIS flood-mask workflow.

Synthetic demo defaults are deliberately opt-in: never infer acquisition metadata
from an arbitrary user-supplied raster filename.
"""
from pathlib import Path

DEMO_FILES = {
    'mask': 'synthetic_flood_mask.tif',
    'water': 'synthetic_permanent_water.tif',
    'aoi': 'synthetic_aoi.gpkg',
    'assets': 'synthetic_assets.gpkg',
}
DEMO_SOURCE = 'Ourdo synthetic software fixture | Classified test mask (class 1 = flood)'
DEMO_DATE = '2026-11-20'


def demo_inputs(folder):
    """Validate an EXPLICITLY chosen extracted example folder before loading layers.

    No fallback, downloaded data, or guessing based on map layers/filenames.
    """
    base = Path(folder).expanduser()
    if not base.is_dir():
        raise ValueError('Select the extracted synthetic example folder.')
    paths = {key: base / filename for key, filename in DEMO_FILES.items()}
    missing = [path.name for path in paths.values() if not path.is_file()]
    if missing:
        raise ValueError('Example folder is incomplete. Missing: ' + ', '.join(missing))
    return paths


def source_is_ready(value):
    """Mirror the provenance minimum used by validate_request, including whitespace."""
    return bool(value and len(value.strip()) >= 5)


SAR_DEMO_FILES = {
    'before': 'before_sigma0_vh_db.tif',
    'after': 'after_sigma0_vh_db.tif',
    'manifest': 'EXPECTED_RESULTS.json',
}


def local_sar_demo_inputs(folder):
    """Verify explicitly selected synthetic Local SAR sample before prefilling UI."""
    import json
    base = Path(folder).expanduser()
    if not base.is_dir():
        raise ValueError('Select the extracted 07-LOCAL-SAR-DEMO folder.')
    files = {name: base / filename for name, filename in SAR_DEMO_FILES.items()}
    missing = [path.name for path in files.values() if not path.is_file()]
    if missing:
        raise ValueError('Local SAR demo folder is incomplete. Missing: ' + ', '.join(missing))
    try:
        payload = json.loads(files['manifest'].read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError('Local SAR expected-results metadata cannot be read.') from exc
    required = {'before_date':'2026-11-01', 'after_date':'2026-11-18',
                'relative_orbit':42, 'polarization':'VH', 'units':'db',
                'threshold_db':-3, 'expected_flood_pixels':108, 'expected_nodata_pixels':2}
    if not isinstance(payload, dict) or any(payload.get(k) != value for k, value in required.items()):
        raise ValueError('This is not the expected Ourdo synthetic SAR sample metadata.')
    if any(_sha256_path(files[key]) != SAR_DEMO_SHA256[key] for key in ('before', 'after')):
        raise ValueError('Synthetic SAR TIFF checksum differs from the official Ourdo demo fixture.')
    return files


# SHA-256 of the two distributed v0.5.0 synthetic SAR test rasters.
# File names or an editable manifest alone are NOT sufficient evidence that
# an arbitrary raster is our known, fictional QA fixture.
SAR_DEMO_SHA256 = {
    'before': 'f7d801e6e2587c08c2eb40e2c56a5d159e5abc468b114b09df9aebe0c85c0674',  # pragma: allowlist secret
    'after': '4d84dd5425ef97ab2c27d4908814e3a9cdb2d78fddefb7879cf0440156dfe4b6',  # pragma: allowlist secret
}
# Direction label for the synthetic orbit fixture, never an authentication secret.
DEMO_DESCENDING_ORBIT = 'DESCENDING'
SAR_DEMO_EXPECTED = {
    'before_date': '2026-11-01',
    'after_date': '2026-11-18',
    'relative_orbit': 42,
    'orbit_pass': DEMO_DESCENDING_ORBIT,
    'polarization': 'VH',
    'units': 'db',
    'threshold_db': -3.0,
    'min_connected_pixels': 8,
}


def _sha256_path(path):
    import hashlib
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def detect_known_sar_demo(before_path, after_path):
    """Recognize ONLY the exact shipped synthetic rasters with their manifest.

    Never infer real-world acquisition dates or orbit from names alone.
    Returns a copy of the fictional fixture parameters or None.
    """
    before, after = Path(before_path).expanduser(), Path(after_path).expanduser()
    if before.parent != after.parent:
        return None
    if before.name != SAR_DEMO_FILES['before'] or after.name != SAR_DEMO_FILES['after']:
        return None
    try:
        files = local_sar_demo_inputs(before.parent)
        if before.resolve() != files['before'].resolve() or after.resolve() != files['after'].resolve():
            return None
        if any(_sha256_path(files[key]) != SAR_DEMO_SHA256[key] for key in ('before', 'after')):
            return None
    except (ValueError, OSError):
        return None
    return dict(SAR_DEMO_EXPECTED)


def validate_known_sar_demo_configuration(before_path, after_path, actual):
    """Reject contradictory metadata for recognized synthetic inputs.

    The user must reselect/reload the sample or restore its documented values.
    Unknown real SAR rasters remain analyst-entered and are NOT auto-labeled.
    """
    expected = detect_known_sar_demo(before_path, after_path)
    if expected is None:
        return None
    invalid = []
    for key, value in expected.items():
        observed = actual.get(key)
        if key == 'threshold_db':
            try:
                matched = abs(float(observed) - float(value)) < 1e-6
            except (ValueError, TypeError):
                matched = False
        else:
            matched = observed == value
        if not matched:
            invalid.append(key)
    if invalid:
        raise ValueError('Known synthetic SAR fixture parameters differ (' +
                         ', '.join(invalid) + '). Click Load sample SAR pair to restore '
                         'the fictional test dates/orbit; do not mislabel this demo.')
    return {'data_kind': 'synthetic_qa_fixture',
            'fixture_name': 'Ourdo Local SAR Demo v0.5.0',
            'real_satellite_observation': False}
