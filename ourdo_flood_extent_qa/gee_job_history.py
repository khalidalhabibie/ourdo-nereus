"""Crash-safe, per-profile Earth Engine export receipts (no OAuth credentials)."""
import json
import os
import re
from pathlib import Path
from uuid import uuid4

_TASK = re.compile(r'^[A-Za-z0-9_-]{6,200}$')
_ALLOWED_STATES = frozenset(('SUBMITTED', 'READY', 'RUNNING', 'COMPLETED',
                             'FAILED', 'CANCELLED', 'UNKNOWN', 'LOCAL_READY'))


def history_dir(qgis_profile):
    return Path(qgis_profile) / 'ourdo' / 'flood-extent-qa' / 'gee_jobs'


def save_job(qgis_profile, record):
    task_id = record.get('task_id')
    if not isinstance(task_id, str) or not _TASK.fullmatch(task_id):
        raise ValueError('Invalid task ID; no receipt saved.')
    if record.get('state') not in _ALLOWED_STATES:
        raise ValueError('Invalid job state.')
    root = history_dir(qgis_profile)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (task_id + '.json')
    payload = dict(record)
    payload['schema_version'] = 2
    temp = root / ('.' + task_id + '.' + uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(payload, sort_keys=True, indent=2), encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return str(path)


def list_jobs(qgis_profile, project, limit=100):
    root = history_dir(qgis_profile)
    if not root.is_dir():
        return []
    records = []
    for path in sorted(root.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        if not _TASK.fullmatch(path.stem) or path.stat().st_size > 128 * 1024:
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        # Also supports v0.9 legacy receipts.
        if not isinstance(data, dict) or data.get('cloud_project') != project:
            continue
        if data.get('task_id') != path.stem:
            continue
        data['state'] = data.get('state', data.get('export_status', 'UNKNOWN'))
        if data['state'] not in _ALLOWED_STATES:
            data['state'] = 'UNKNOWN'
        records.append(data)
    return records
