# v0.12.10 — Release Packaging Preflight

**Scope:** fail-closed packaging and source export only. No flood algorithm, GDAL processing, Google Earth Engine or QGIS lifecycle changes. This is **not** a substitute for native QGIS regression, official QGIS approval, or scientific validation.

## Why this change was needed

Prior `scripts/package_plugin.py` archived almost any file from the plugin folder, except `__pycache__` and Python bytecode. An accidentally copied `.env`, private certificate, user dataset or other sensitive file would have been included in the installable ZIP **despite `.gitignore`**. The independent public-source exporter also needed stricter checks for symlinks.

## New release gate

- Allow only reviewed `.py`, `.txt`, `.md`, `.svg`, `.png`, `.tpl` and the exact `LICENSE` filename; reject hidden paths, experimental Handover module, unreviewed extensions and symlinks. Existing generated `__pycache__` and `.pyc/.pyo` are skipped, never packaged.
- Refuse files larger than 8 MiB, more than 250 files, or plugin archives exceeding a conservative 20 MiB. QGIS upload policy must be checked again when submitting.
- Verify metadata fields, safe icon location, source Python AST, root structure, CRC and each ZIP file against source. Use deterministic timestamps and permissions; refuse to overwrite an existing release artifact.
- Public source export refuses symlinked plugin files, mandatory files, and root README. All source bytes still need human review for genuine secrets. No scanner guarantees absolute absence of credentials.
- Standardize class 0 report wording to **flood not detected on observed eligible pixels**, explicitly not proof of dry or safe land.

## Offline acceptance

Run `python -m unittest discover -s tests -v`, then `python scripts/package_plugin.py` in a fresh build tree. Note that packaging intentionally fails if accidental sensitive files are present. To rebuild the same version, remove only the prior ZIP after validating its checksum or use a separate fresh directory.

**Remaining blockers:** independent scientific reference datasets, QGIS macOS/Windows/Linux runtime tests, end-to-end Earth Engine/SNAP/GFM, official marketplace scan, commercial-use and dependency checks. This release is Pre-UAT only.
