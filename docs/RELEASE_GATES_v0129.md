# Ourdo Flood Extent QA v0.12.9 — Acceptance & Scientific Validation Gates

**Release state: NO-GO for public QGIS repository submission.** This document separates changes that have been implemented from evidence that still must be collected. The exact v0.12.9 ZIP, not earlier builds, must be tested.

## Code changes to review

- **Dock unload & task ownership:** `OurdoFloodDock.begin_shutdown()` hides/detaches the dock without destroying Qt children while setup, cloud, or dock-hosted workflows are busy. Timer deletes only after workflows become idle. Plugin unloading requests cooperative cancellation of Evidence, GFM and Local SAR. Google SDK/cloud requests may continue to their normal completion; after unload, no new QGIS layer should be added.
- **Local SAR native-wrapper safety:** completion no longer calls `isCanceled()` through a potentially deleted QgsTask wrapper. Python Event requests cancellation. Worker checks at GDAL checkpoints, but some GDAL calls remain non-interruptible. Do not force-quit QGIS during input/output creation.
- **GEE classes:** 0 = observed **eligible** non-candidate, 1 = candidate flood; 255 = no SAR observation, permanent-water exclusion, slope exclusion or unavailable ancillary data. Existing output values remain 0/1/255. Existing candidates may differ from v0.12.8 because excluded pixels are no longer treated as 0; this is a **scientific behavior change requiring real-event regression**. Existing AOI-overlap preflight may overestimate actual eligible coverage; inspect the final observed ratio.
- **Evidence:** reports include the modified Copernicus CEMS attribution using the GFM sensing year, and PDF displays file basenames instead of absolute source paths. GFM sidecar source URL is scrubbed of query/fragment, including signed token parameters. Machine-readable QA states remain for provenance.

## Native QGIS test matrix (minimum release gate)

| Environment | Installation | SAR/GEE/GFM/Evidence | Unload and cancellation | Required status |
|---|---|---|---|---|
| macOS QGIS 3.28+ supported release | clean profile + exact ZIP | Local, GFM, Evidence; GEE when account enabled | close/unload/reload with running job | **Pending** |
| Windows QGIS 3.28+ supported release | clean profile + exact ZIP, spaces and Unicode paths | same plus SNAP GPT if installed | repeat cancellation and Windows file lock | **Pending** |
| Linux QGIS 3.28+ supported release | clean profile + exact ZIP | Local/GFM/Evidence | repeated unload/reload | **Pending** |
| QGIS 4 / Qt6 | not claimed | not claimed | not claimed | **OUT OF SCOPE** |

Minimum scenarios:

1. Install ZIP in a clean QGIS profile; restart; plugin must open with no optional GEE SDK/SNAP and without network. Local Evidence should remain available; unavailable workflows show actionable diagnostics.
2. Run synthetic local mask with 0/1/255, 100% NoData, 0 candidate polygons, tiny and >25M-pixel mask; verify unmodified class pixels, correct GeoPackage/CSV/JSON/PDF and empty-output success path.
3. Run Local SAR and raw SNAP (if installed) then cancel during GDAL, pending SNAP subprocess and while dock is closing. No partial published output, no deleted C++ wrapper traceback. Repeat install/uninstall/reload >=10 times across idle and busy states.
4. Run GEE selection with valid same relative-orbit Before/After, valid registered project, partial AOI coverage, and blocked/unregistered project. Verify pixel class counts, transparency, class-255 areas, missing ancillaries, failure messages and saved credentials absence from outputs.
5. GFM: import a CEMS tile, verify native raster classes, source attribution with observation year in first PDF/report and QUALITY_README, and no signed URL query in evidence.json. Test offline/proxy restricted environment.
6. Use Unicode Windows paths, paths with spaces, locked GeoPackage, stale QGIS layer, canceled and failed job, missing network, and QGIS restart between staged tasks.
7. Inspect `QGIS Log Messages` and every exported file for OAuth tokens, signed URLs, absolute user paths and sample PII; approval requires none.

**NO-GO:** Any crash, unhandled fatal traceback on unload/reload/cancel, silently corrupted 0/1/255 raster, missing CEMS attribution, leaked token, or a workflow presented as authoritative flood/no-flood.

## Science: freeze protocol before seeing outcomes

- Define 3+ independent real events covering **urban, coastal and vegetated areas**; record independent reference source, scene IDs, acquisition times (UTC), thresholds, orbit/pass, polarization, pixel size, geolocation, permanent-water/terrain exclusions, reference uncertainty and sampling scheme.
- Provide a 0/1/255 independently validated raster: `1=reference flood`, `0=reference nonflood`, `255=unknown`; align manually to exactly the candidate grid using nearest-neighbour. Optionally stratify using a raster: `1=urban`, `2=coastal`, `3=vegetation`, `0=other`.
- Run `python scripts/validate_flood_reference.py --candidate candidate.tif --reference reference.tif --strata strata.tif --output metrics.json` with GDAL and NumPy installed.
- Report precision, recall, IoU and **evaluated coverage fraction** per stratum/event; disclose reference flooded pixels that were excluded from model evaluation. NoData or excluded pixels MUST NOT count as true negatives.
- Set quantitative acceptance thresholds with a GIS domain reviewer **before evaluating** held-out events. A code-only release can be experimental and must avoid professional accuracy claims until validation evidence exists.

## Security, provenance and policy gates

- Run Git-object/ZIP audit from a **complete private clone**: `python scripts/audit_git_history.py <clone>`, plus Gitleaks. Any confirmed secret must be rotated before visibility changes. Do not publish old Git history or old `dist/` archives.
- Execute Bandit, detect-secrets and Flake8 against the **exact plugin source**; reconcile each warning. These tools are not installed or run in the current source-only environment.
- Inventory QGIS-bundled GDAL/NumPy/Qt versions per OS; ESA SNAP GPT, optional EE SDK and any transitive pip dependencies. Review Python SDK runtime installation & external service commercial terms, including Google's current Earth Engine account classifications.
- Confirm GPLv2-compatible bundled libraries, Copernicus attribution, public source repository URL, working homepage/tracker, package SOURCE_MANIFEST, README, LICENSE and exact release SHA256 match. QGIS must approve plugin; do not treat offline tests as marketplace approval.
- QGIS proxy support for Earth Engine and CEMS transport remains a **native test gap**: plugin uses SDK/urllib/GDAL, not Qt network manager for every request.

Official rules: https://plugins.qgis.org/docs/publish ; https://plugins.qgis.org/docs/approval ; https://plugins.qgis.org/docs/security-scanning/tools ; CEMS terms: https://ewds.climate.copernicus.eu/licences/terms-of-use-cems ; commercial Earth Engine: https://developers.google.com/earth-engine/guides/transition_to_commercial .

**Note on Evidence ratios:** `coverage_status` measures valid input-raster pixels relative to the selected raster AOI. It does not separately quantify an optional post-import permanent-water mask. Always inspect the water exclusion layer and original data.
