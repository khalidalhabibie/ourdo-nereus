# Changelog — Ourdo Nereus

This file tracks **public distribution events** separately from internal development/UAT iterations.

## 1.0.0 — First stable QGIS product release candidate (7 December 2026)

- `experimental=False`: enables standard QGIS Plugin Manager discovery when QGIS approves the new version.
- No change to algorithms, UI workflows, raster semantics, or export formats; prior security fixes retained.
- Flood results remain analyst-reviewed candidate evidence, not authoritative warnings or independently certified accuracy.
- ZIP publication, server security scan and 1.0.0 approval must be confirmed separately.

## Previous candidate history

### 0.13.1 — Experimental QGIS security remediation (ready for owner upload)

- **Purpose:** address Bandit/Flake8 findings from the first QGIS submission under Plugin ID **7315**. No change to flood classification, raster classes, water masks, geospatial processing, or brand assets.
- **Security:** synthetic orbit-direction constant no longer resembles a hardcoded password; local Sentinel-1 SAFE XML rejects oversized/DTD/entity declarations; SNAP command wrappers are rejected; subprocess calls have narrowly justified scan annotations and retain shell-free fixed arguments.
- **Quality:** eliminate Flake8 E741 (ambiguous variable) and E731 (assigned lambda).
- **Installer:** `ourdo_flood_extent_qa-0.13.1.zip`, SHA-256 `ab9b16f46817233f31a4e4435d2d06052723103387921282c77fa5ce4ab2ce80`; 55 plugin files, 7 changed from v0.13.0.
- **Verification:** private [security patch PR #50](https://github.com/khalidalhabibie/ourdo-flood-extent-qa/pull/50), local 22/22 tests and ZIP integrity/byte parity checks, QGIS-like Bandit rules and Flake8 checks in CI. QGIS server's scan on this new ZIP remains **NOT YET RUN** until uploaded.
- **Status:** `experimental=True`; v0.13.1 is listed on the QGIS plugin repository as an Experimental version as of 7 December 2026. Upload subsequent versions to this same plugin listing.


### 0.13.0 — Experimental, first public submission candidate

- **Decision:** 6 December 2026; explicit version rebaseline from the verified internal v0.12.20 package. This is not a feature release.
- **Changes from 0.12.20:** QGIS metadata version, package README, public versioning policy and release notes only. The other 53 plugin files are unchanged byte-for-byte, including flood detection, map rendering, and geospatial processing.
- **Package:** `ourdo_flood_extent_qa-0.13.0.zip`, SHA-256 `8f8575919d17ac4949db272eba88867d2b39cd0caf417dbd864b6a45f3427639`.
- **Scope of verification:** 13/13 source tests, valid ZIP CRC and byte comparison against the reviewed v0.12.20 plugin. Native desktop installation of this newly numbered ZIP and QGIS repository approval are not independently verified.
- **QGIS status (6 December 2026):** uploaded as initial Plugin ID **7315**, but the uploaded v0.13.0 was **BLOCKED** by the security scanner; never approved or available as a public release. Not a validated flood warning.


### 0.12.20 — Experimental candidate

- **First internal UAT version recorded:** 29 November 2026, [private PR #41](https://github.com/khalidalhabibie/ourdo-flood-extent-qa/pull/41).
- **Source first published:** 6 December 2026, [public source commit](https://github.com/khalidalhabibie/ourdo-nereus/commit/60815e867041adcb2eb37bf52769b80b664e4163).
- **Capabilities:** analyst-guided Sentinel-1 candidate flood analysis; review of classified rasters; 0/1/255 interpretation; exportable GeoPackage, CSV, JSON and PDF; optional advanced GFM, local SAR and SNAP workflows.
- **Caveat:** candidate flood extent is not a verified flood warning, depth, damage estimate or proof of safety. External services and optional tools have separate access/cost requirements.
- **Distribution status on 6 December 2026:** public source exists, but no GitHub Release, QGIS submission or QGIS approval had been verified. Do not infer QGIS availability from this heading.

Prior numeric versions were internal development/UAT iterations and must not be represented as previously published QGIS Plugin Repository releases.

See [Versioning Policy](VERSIONING.md) for the numbering and release procedure.
