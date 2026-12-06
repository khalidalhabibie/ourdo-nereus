"""Read-only pre-publication audit of all Git *objects*, including deleted blobs.

Run inside a COMPLETE local clone. Unlike `git log -p`, batch-all-objects also
visits unreachable blobs. Nested ZIP content is inspected without extraction.
Findings deliberately never contain raw secret values.

This is a conservative preflight, NOT a replacement for Gitleaks, Bandit,
or official QGIS security scanning. It requires no third-party dependencies.
"""
import argparse
from collections import Counter
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import zipfile

RULES = {
    'private_key': re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----'),
    'github_token': re.compile(rb'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b'),
    'aws_access_key': re.compile(rb'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    'google_api_key': re.compile(rb'\bAIza[0-9A-Za-z_-]{35}\b'),
    'slack_token': re.compile(rb'\bxox[baprs]-[0-9A-Za-z-]{12,}'),
    'password_in_database_url': re.compile(
        rb'\b(?:postgres(?:ql)?|mongodb(?:\+srv)?|redis|mysql)://[^\s@]+:[^\s@]+@', re.I),
    'credential_assignment': re.compile(
        rb'\b(?:client_secret|api_key|secret_key|access_token|refresh_token|password)\b'
        rb'\s*[:=]\s*[\"\'](?!example|dummy|test|placeholder|your|none|null)'
        rb'[A-Za-z0-9_\-/.+=]{12,}[\"\']', re.I),
}
SENSITIVE_PATH = re.compile(r'(?:^|/)(?:\.env(?:\.[^/]*)?|id_rsa|id_ed25519|'
                            r'credentials\.json|service.account\.json|[^/]+\.(?:pem|p12|key))$', re.I)


def git(repo, *args):
    command = ['git', '-C', str(repo), *args]
    return subprocess.check_output(command, stderr=subprocess.PIPE)


def blob_names(repo):
    names = {}
    for line in git(repo, 'rev-list', '--objects', '--all').decode('utf-8', 'replace').splitlines():
        sha, _, name = line.partition(' ')
        if name and sha not in names:
            names[sha] = name
    return names


def scan_bytes(blob, identifier, findings, *, depth=0, max_unpacked=12_000_000):
    for rule, expression in RULES.items():
        if expression.search(blob):
            findings.append({'source': identifier, 'rule': rule})
    if depth >= 2 or not zipfile.is_zipfile(io.BytesIO(blob)):
        return
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            entries = archive.infolist()
            if len(entries) > 1500 or sum(e.file_size for e in entries) > max_unpacked:
                findings.append({'source': identifier, 'rule': 'archive_exceeds_scan_limit'})
                return
            for entry in entries:
                if entry.is_dir():
                    continue
                nested_id = identifier + '::' + entry.filename
                if SENSITIVE_PATH.search(entry.filename):
                    findings.append({'source': nested_id, 'rule': 'sensitive_filename'})
                if entry.file_size > max_unpacked:
                    findings.append({'source': nested_id, 'rule': 'archive_entry_too_large'})
                    continue
                try:
                    inner = archive.read(entry)
                except (RuntimeError, OSError, zipfile.BadZipFile):
                    findings.append({'source': nested_id, 'rule': 'archive_entry_unreadable'})
                    continue
                scan_bytes(inner, nested_id, findings, depth=depth + 1,
                           max_unpacked=max_unpacked)
    except (OSError, zipfile.BadZipFile, ValueError):
        findings.append({'source': identifier, 'rule': 'archive_unreadable'})


def audit(repo, *, max_blob_bytes=12_000_000):
    repo = Path(repo)
    names = blob_names(repo)
    entries = git(repo, 'cat-file', '--batch-all-objects',
                  '--batch-check=%(objectname) %(objecttype) %(objectsize)').decode().splitlines()
    scanned = 0
    skipped = []
    findings = []
    for line in entries:
        sha, kind, size = line.split()
        if kind != 'blob':
            continue
        identifier = names.get(sha, 'UNMAPPED_BLOB_' + sha[:12])
        if SENSITIVE_PATH.search(identifier):
            findings.append({'source': identifier, 'rule': 'sensitive_filename'})
        if int(size) > max_blob_bytes:
            skipped.append({'source': identifier, 'reason': 'size_limit', 'bytes': int(size)})
            continue
        try:
            blob = git(repo, 'cat-file', 'blob', sha)
        except subprocess.CalledProcessError:
            skipped.append({'source': identifier, 'reason': 'read_failure'})
            continue
        scanned += 1
        scan_bytes(blob, identifier, findings)
    counts = Counter(f['rule'] for f in findings)
    return {
        'method': 'git cat-file --batch-all-objects (reachable and unreachable)',
        'blob_objects_scanned': scanned, 'unmapped_blobs_scanned': sum(
            n.startswith('UNMAPPED_BLOB_') for n in (
                names.get(line.split()[0], 'UNMAPPED_BLOB_')
                for line in entries if line.split()[1] == 'blob'
                and int(line.split()[2]) <= max_blob_bytes)),
        'findings_count': len(findings), 'finding_categories': dict(counts),
        'findings_without_raw_values': findings, 'skipped_blobs': skipped,
        'pass_static_gate': not findings and not skipped,
        'scope_note': 'Does not replace Gitleaks, dependency advisory checks or QGIS runtime UAT.',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', help='Full Git clone directory, including .git')
    parser.add_argument('--output', help='Optional JSON report (contains paths, never secret values)')
    args = parser.parse_args()
    try:
        report = audit(args.repo)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print('Git audit could not run: ' + type(exc).__name__, file=sys.stderr)
        return 2
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items()
                      if k not in ('findings_without_raw_values', 'skipped_blobs')}, indent=2))
    return 0 if report['pass_static_gate'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
