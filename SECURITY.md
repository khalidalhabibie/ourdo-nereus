# Security and privacy reporting

For potential credential exposure or unsafe behavior, contact **official@ourdo.id** privately.
Do **not** open a public GitHub issue containing tokens, source data, signed Earth Engine URLs,
private dataset locations, QGIS profile logs, or sensitive logs.

Ourdo Flood Extent QA runs within QGIS and may call Earth Engine, Google Drive,
Copernicus or external SNAP tools after user action. Do not install untrusted SDKs,
provide Google passwords, or treat output rasters as authoritative flood warnings.

## Pre-publication security gates

1. Work in a **full private Git clone**: `git fetch --all --tags --prune`.
2. Run `python scripts/audit_git_history.py . --output SECURITY_AUDIT_LOCAL.json`.
   The scanner inspects Git blobs, including unreachable objects and embedded ZIPs.
   Review all findings. It is a preflight, not a professional secrets scan.
3. Run a trusted recent `gitleaks git --log-opts="--all" --redact .` and inspect
   any flagged data without copying secret values into public reports.
4. Run `bandit` and `detect-secrets` against the approved source snapshot, and
   review Python + optional package advisories. These tools are NOT replaced by
   the preflight above.
5. Verify the installable ZIP, license, images, documentation and source manifest.
6. Verify no historical experiments, client data, OAuth profiles or datasets are
   included in the approved **new public source repository**.
7. Pass native QGIS load, reload, cancel and Evidence/GEE/GFM/SNAP UAT on target OS.

A fresh public repository contains only approved source; it does not automatically
expose private development history. Keep the development repository private.
Never assert the branch is secure merely because no regex matched.
