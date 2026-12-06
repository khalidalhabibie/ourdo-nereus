# Changelog — Ourdo Nereus

This file tracks **public distribution events** separately from internal development/UAT iterations.

## Unreleased / pending QGIS submission

### 0.13.0 — Experimental, first public submission candidate

- **Decision:** 6 December 2026; explicit version rebaseline from the verified internal v0.12.20 package. This is not a feature release.
- **Changes from 0.12.20:** QGIS metadata version, package README, public versioning policy and release notes only. The other 53 plugin files are unchanged byte-for-byte, including flood detection, map rendering, and geospatial processing.
- **Package:** `ourdo_flood_extent_qa-0.13.0.zip`, SHA-256 `8f8575919d17ac4949db272eba88867d2b39cd0caf417dbd864b6a45f3427639`.
- **Scope of verification:** 13/13 source tests, valid ZIP CRC and byte comparison against the reviewed v0.12.20 plugin. Native desktop installation of this newly numbered ZIP and QGIS repository approval are not independently verified.
- **Status:** submission candidate, `experimental=True`; not a stable flood warning or a validated flood extent product. QGIS publication status must be updated separately after an actual upload/approval.


### 0.12.20 — Experimental candidate

- **First internal UAT version recorded:** 29 November 2026, [private PR #41](https://github.com/khalidalhabibie/ourdo-flood-extent-qa/pull/41).
- **Source first published:** 6 December 2026, [public source commit](https://github.com/khalidalhabibie/ourdo-nereus/commit/60815e867041adcb2eb37bf52769b80b664e4163).
- **Capabilities:** analyst-guided Sentinel-1 candidate flood analysis; review of classified rasters; 0/1/255 interpretation; exportable GeoPackage, CSV, JSON and PDF; optional advanced GFM, local SAR and SNAP workflows.
- **Caveat:** candidate flood extent is not a verified flood warning, depth, damage estimate or proof of safety. External services and optional tools have separate access/cost requirements.
- **Distribution status on 6 December 2026:** public source exists, but no GitHub Release, QGIS submission or QGIS approval had been verified. Do not infer QGIS availability from this heading.

Prior numeric versions were internal development/UAT iterations and must not be represented as previously published QGIS Plugin Repository releases.

See [Versioning Policy](VERSIONING.md) for the numbering and release procedure.
