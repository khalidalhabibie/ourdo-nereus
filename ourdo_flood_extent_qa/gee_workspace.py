"""Opt-in per-profile GEE study draft, excluding credentials and results.

Stored input is never treated as evidence or verified imagery on resume. After
loading a draft, the user must search/select fresh Sentinel-1 scenes and redo
AOI coverage preflight before starting processing.
"""
from datetime import date
import json
import os
from pathlib import Path
from uuid import uuid4
from hashlib import sha256
from datetime import datetime, timezone

from .gee_aoi import snapshot_aoi

SCHEMA_VERSION = 1
MAX_WORKSPACE_BYTES = 512 * 1024


def workspace_path(profile_dir):
    return Path(profile_dir) / 'ourdo' / 'flood-extent-qa' / 'workspace.json'


def _validated_record(aoi, scale_m, start, end, polarization):
    if not isinstance(aoi, dict):
        raise ValueError('Select a study area before saving a workspace.')
    area = snapshot_aoi(source=aoi.get('source'), bbox=aoi.get('bbox'),
                        geometry=aoi.get('geometry'), label=aoi.get('label'))
    if scale_m not in (10, 20, 30):
        raise ValueError('Choose 10, 20, or 30 m output resolution.')
    if polarization not in ('VH', 'VV'):
        raise ValueError('Choose VV or VH polarization.')
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError('Choose valid study-period dates.') from exc
    if first > last or (last-first).days >= 90 or last > date.today():
        raise ValueError('Study search must be ordered, within 90 days, and no later than today.')
    return {'schema_version': SCHEMA_VERSION,
            'aoi': {key: area[key] for key in ('source','bbox','geometry','label')},
            'scale_m': scale_m, 'search_start': start,
            'search_end': end, 'polarization': polarization}


def save_workspace(profile_dir, aoi, scale_m, start, end, polarization):
    document = _validated_record(aoi, scale_m, start, end, polarization)
    destination = workspace_path(profile_dir)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(document, ensure_ascii=False, indent=2).encode('utf-8')
    if len(encoded) > MAX_WORKSPACE_BYTES:
        raise ValueError('Workspace is too large to persist safely.')
    tmp = destination.parent / ('.workspace-' + uuid4().hex + '.tmp')
    try:
        with tmp.open('xb') as stream:
            stream.write(encoded)
        os.replace(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)
    return destination


def load_workspace(profile_dir):
    path = workspace_path(profile_dir)
    if not path.is_file():
        return None
    if path.stat().st_size <= 0 or path.stat().st_size > MAX_WORKSPACE_BYTES:
        raise ValueError('Saved study area is empty or too large.')
    try:
        content = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('Cannot parse saved GEE workspace.') from exc
    if not isinstance(content, dict) or content.get('schema_version') != SCHEMA_VERSION:
        raise ValueError('Saved workspace schema is unsupported.')
    return _validated_record(content.get('aoi'), content.get('scale_m'),
                             content.get('search_start'), content.get('search_end'),
                             content.get('polarization'))


# Named AOI studies are separate from the original single workspace.json draft.
# No tokens, imagery, results or cached analysis outputs are saved here.
def studies_dir(profile_dir):
    return Path(profile_dir) / 'ourdo' / 'flood-extent-qa' / 'studies'


def _study_path(profile_dir, name):
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 60 or any(
            ord(c) < 32 or c in '/\\' for c in name):
        raise ValueError('Name must have 2–60 characters and no slashes or controls.')
    key = sha256(name.strip().casefold().encode('utf-8')).hexdigest()[:32]
    return studies_dir(profile_dir) / (key + '.json')


def save_named_study(profile_dir, name, aoi, scale_m, start, end, polarization):
    doc = _validated_record(aoi, scale_m, start, end, polarization)
    doc['name'] = name.strip()
    doc['updated_at'] = datetime.now(timezone.utc).isoformat()
    destination = _study_path(profile_dir, name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists() and len(list(destination.parent.glob('*.json'))) >= 50:
        raise ValueError('Maximum 50 saved areas per QGIS profile.')
    raw = json.dumps(doc, ensure_ascii=False, indent=2).encode('utf-8')
    if len(raw) > MAX_WORKSPACE_BYTES:
        raise ValueError('Study record is too large.')
    temp = destination.parent / ('.study-' + uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(raw)
        os.replace(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return destination


def list_named_studies(profile_dir):
    root = studies_dir(profile_dir)
    if not root.is_dir():
        return []
    result = []
    for file in root.glob('*.json'):
        try:
            if file.stat().st_size > MAX_WORKSPACE_BYTES:
                continue
            doc = json.loads(file.read_text(encoding='utf-8'))
            name = doc.get('name')
            if file != _study_path(profile_dir, name):
                continue
            result.append((name, doc.get('updated_at', '')))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sorted(result, key=lambda x: x[1], reverse=True)


def load_named_study(profile_dir, name):
    path = _study_path(profile_dir, name)
    if not path.is_file() or path.stat().st_size > MAX_WORKSPACE_BYTES:
        raise ValueError('Saved study not found or too large.')
    doc = json.loads(path.read_text(encoding='utf-8'))
    if doc.get('name', '').casefold() != name.strip().casefold():
        raise ValueError('Saved study name does not match.')
    return _validated_record(doc.get('aoi'), doc.get('scale_m'), doc.get('search_start'),
                             doc.get('search_end'), doc.get('polarization'))
