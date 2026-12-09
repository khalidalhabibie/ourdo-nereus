# Ourdo Nereus — Flood Extent Analysis for QGIS

**Ourdo Nereus**, a flood extent analysis plugin for **QGIS 3.28+** by **Ourdo Indonesia**. Project documentation: https://github.com/khalidalhabibie/ourdo-nereus.

Use the right-side dock to review Sentinel-1 before/after imagery, work with existing classified flood rasters, and generate vector evidence and asset exposure summaries. Results are **candidate flood areas**, not a validated flood warning or proof of safety.

## Version 1.0.0 — first stable product release candidate

v1.0.0 marks Ourdo Nereus's first stable, non-Experimental product release for its documented QGIS 3 workflows. Previous testing and 0.13.1 security fixes are carried forward. Flood detection, processing, map semantics and exports are unchanged. Stable software distribution does not imply independently certified flood accuracy.

- A new job-first QGIS dock home presents **Create flood map** (GEE) and **Review existing map** (classified GeoTIFF); **Advanced tools** contains GFM (single observation/tile), Local SAR and SNAP. No processing capability was deleted.
- A loaded raster is clearly identified as **map ready for review**, not a validated flood map. The optional next action is **Export flood map** (GeoPackage polygons, CSV/JSON/PDF analysis files); backend file formats and processing are unchanged.
- Selecting a raster in the QGIS layer dropdown now attempts provenance autofill from matching GFM, local SAR or Earth Engine sidecar/receipt. GFM observation timestamp may be accepted from source metadata; Local SAR after-date and Earth Engine After *window end* require an explicit user date check. Unknown date starts **unselected**, not as today's date. Manual metadata is still required when absent; no provenance is invented.
- Categorical Ourdo flood raster values: **1** candidate; **0** assessed no candidate (NOT guaranteed dry); **255** excluded/unobserved/unknown. Do not equate 255 with permanent water. SAR QA classes have separate semantics and are not the flood raster categories; check source-specific legends for imported masks.
- Earth Engine connection UI links to Google's Cloud project setup, noncommercial quota tiers and commercial-use requirements. Nereus does not infer whether the user's billing plan is free or paid.
- **Release status:** v1.0.0 Stable release candidate (`experimental=False`) for regular QGIS Plugin Manager discovery. Submission and marketplace approval of this exact version are separate, pending actions. Outputs remain candidate flood evidence requiring independent review.

## Workflows

- **Sentinel-1 Flood Analysis:** Google Earth Engine, calibrated local SAR GeoTIFF, or raw Sentinel-1 GRD via ESA SNAP GPT.
- **Flood Mapping:** import and inspect Copernicus Global Flood Monitoring (GFM) observations and classified rasters.
- **Evidence & Reporting:** derive flood polygons from categorical 0/1/255 masks and export GeoPackage, CSV, JSON and PDF outputs; optionally intersect asset layers.

## Polygon Evidence Review (next-release feature; not part of v1.0.0)

A feature-branch workflow adds a **Review candidate polygons** entry to the NEREUS dock, after **Export flood map** creates \`flood_extent.gpkg\`. This is a proposed next-release feature and must not be presented as part of the marketplace v1.0.0 package until its separate release gates are met.

1. Load \`flood_extent.gpkg\` into QGIS (typically added by NEREUS's existing Evidence export).
2. Open **NEREUS → Review candidate polygons**, select the candidate polygon layer, and use the QGIS map select tool to select **one** polygon.
3. Click **Load selection**; review the recorded candidate ID and source area. Choose **Pending**, **Accepted by analyst**, or **Rejected by analyst**. Accepted/rejected require a reason; optional notes are plain text.
4. Click **Apply decision** to stage an analyst decision. Repeat for relevant polygons.
5. Use **Save review as GeoPackage…** to create a **new** \`.gpkg\` file. It contains the unmodified \`flood_extent\` candidate table plus attribute tables \`nereus_polygon_reviews\` and \`nereus_review_metadata\`. Unreviewed candidates are retained as Pending.
6. Open the saved GeoPackage in QGIS to resume review. Save further decisions using a **new filename**; original input and previous review files are never overwritten.

**Interpretation:** Accepted or Rejected is the analyst's decision about a candidate polygon, **not** field-verified inundation, flood accuracy, or safety. No new classification is run; raster classes 0/1/255 are unchanged, and excluded/unobserved (255) must never be treated as known dry land. Source metadata is carried where available; dates entered by the operator are labelled as such, not verified acquisition timestamps.

**Limitations:** P0 is single-reviewer, local-file-only and requires a NEREUS-format \`flood_extent\` GeoPackage. It does not support arbitrary GIS layers, concurrent editors, authoritative validation, cloud synchronization, confidence scoring, or report redesign. Save As copies the source GeoPackage and needs disk capacity. Native macOS/Windows/Linux QGIS map-selection, GeoPackage round-trip and UI testing are required before release.

## Install

1. Install QGIS 3.28 or later on macOS, Windows or Linux. Cross-platform UAT is ongoing.
2. After QGIS approves v1.0.0, open **Plugins → Manage and Install Plugins**, search for **Ourdo Nereus** and click **Install Plugin**. Before approval, testers can use **Install from ZIP** with the verified archive (package ID remains `ourdo_flood_extent_qa/`).
3. Restart QGIS after upgrading. Open **Plugins → Ourdo Nereus → Open…** to show the right-side dock.
4. Choose a workflow and follow the steps. Select or load an AOI, check observation coverage for Google Earth Engine, then review any generated raster and Evidence outputs.

## Before / After imagery selection (v0.12.11 pre-UAT)

The main **Google Earth Engine → Imagery** workflow defaults to **Before / After date ranges**:

1. Define the study AOI in the Area step.
2. Set four inclusive dates: **Before start**, **Before end**, **After start**, **After end**. Each interval must be at most 32 days and the Before interval must end before After begins.
3. Choose the Sentinel-1 orbit direction (ascending/descending) and polarization (VH/VV).
4. Press **Find matching orbit tracks**. Select a relative orbit with observations in *both* periods. This only searches the catalogue and does **not** submit an export.
5. Press **Check Before/After AOI coverage**. If observed overlap is zero, analysis is blocked. For partial coverage, the result needs additional scrutiny.
6. Only then review processing settings and explicitly run local export or Google Drive batch export.

For a controlled one-scene comparison, choose **Exact Before / After scenes (advanced)** instead. This preserves the previous catalogue/dropdown workflow.

**Interpretation:** the period mode uses **date-window mosaics**, not a verified flood-event composite or a median temporal estimator. Different acquisition dates may reflect changing water extent. The plugin does not automatically establish the day a flood started, the peak flood extent, or accuracy. Confirm orbit, polarisation, scene count, overlapping observed AOI, dates and independent reference data before scientific/operational use.

Saved studies still store the AOI and a *broad* search window, not all four period dates. Re-enter the Before/After dates when reopening a study. The Before/After date-window behavior described here is available in this v1.0.0 package (originally verified in v0.12.20). Publication requires verification of the exact candidate ZIP, not an older tester build.

## Optional dependencies and network usage

| Workflow | Requirements |
| --- | --- |
| Classified raster / Evidence | QGIS bundled Python, GDAL and NumPy; prepared GeoTIFF raster with known class codes |
| Local calibrated SAR | Correctly prepared/co-registered before and after SAR rasters; georeferencing and backscatter units must be checked |
| Raw Sentinel-1 GRD | ESA SNAP with GPT executable installed separately; sufficient local disk space |
| Google Earth Engine | Google account, enabled Earth Engine project, separate Earth Engine Python SDK, network access. Cloud processing, Drive exports and Google quotas/billing are outside Ourdo's control |
| Copernicus GFM | Network access to the Copernicus product catalogue and source imagery |

Google authentication uses Google's SDK. If the optional SDK is missing, the plugin can offer to install it to the **QGIS user profile** with user approval. Do not provide account passwords or secrets to the plugin.

## Reading results correctly

- For GEE output, **0** = observed **eligible** area without a candidate, **1** = candidate flood, **255** = unobserved, excluded water/steep terrain, or unavailable ancillary data. For analyst-supplied/GFM masks, verify the source-specific class legend before assigning the same meaning.
- No candidate **does not mean no flooding**. Missing observations **do not mean safety**.
- Flood polygons and asset intersections are screening evidence, not verified flood extent, water depth, damage or exposure consequences.
- Validate acquisition dates, scene overlap, spatial coverage, permanent water, classification thresholds and source provenance. Compare against independent observations before operational use.
- Outputs and saved study AOIs are written to your local computer or your own Google Drive where selected; use care with sensitive assets and locations.

## Privacy, support, and source

Ourdo does not operate a required backend for this plugin. Some optional workflows connect directly to Google Earth Engine, Google Drive or Copernicus data services under your own credentials and terms.

- Author: Ourdo Indonesia — official@ourdo.id
- Source & issues: https://github.com/khalidalhabibie/ourdo-nereus
- License: GNU GPL version 2 (see `LICENSE`). Review upstream datasets, artwork, and third-party software licenses separately.

**Release status:** v1.0.0 Stable product release candidate. QGIS repository approval and marketplace visibility of this specific upload are pending verification. Prior desktop smoke tests and automation support release readiness but do not independently certify flood-event accuracy or every OS configuration. Nereus is not a flood-warning service.

## Security and release hygiene

The optional Earth Engine SDK installer runs only after confirmation and now uses an isolated official PyPI install. It deliberately does not save raw pip output; review the QGIS user profile's stage-only installation log if an install fails. Enterprise users should install an approved version from their IT-managed wheelhouse; transitive dependencies are not locked with hashes in this preview. Unexpected Python errors are shown as type and source location, not raw signed URLs or traceback content. See the repository `SECURITY.md` for reporting and release requirements.

## Data provenance and legal conditions

- Adapted Copernicus GFM evidence carries the observation-year notice required by CEMS terms. Keep this notice when distributing derived reports. See https://ewds.climate.copernicus.eu/licences/terms-of-use-cems.
- For operational commercial Earth Engine usage, Google requires an appropriately configured paid commercial account. Check pricing/terms with your project administrator: https://developers.google.com/earth-engine/guides/transition_to_commercial. This plugin does not purchase or configure billing.
- ESA SNAP GPT is installed separately; no SNAP binaries are bundled. Verify its license for your deployment.
- QGIS 4/Qt6 compatibility has **not** been tested or claimed. For QGIS 3.28+ source compatibility is targeted; Windows/macOS/Linux UAT remains pending.

**Assessment:** v1.0.0 inherits the unchanged plugin implementation with automated PyQGIS Linux integration and headless regression evidence for tested synthetic inputs. It has no independent event-accuracy certification, no cross-platform installation sign-off and no marketplace approval. Consult the repository release checklist.

## v0.12.10 Release packaging safety

The packaging script fails if unreviewed files, hidden paths, symlinks or oversized assets are placed in the plugin folder. The ZIP is reproducible and does not silently overwrite a previous artifact. Class 0 means **no candidate detected on observed eligible pixels**, not proven dry land. Scientific accuracy and native QGIS regression are still pending.

## SAR QA raster view and map CRS (v0.12.13 pre-UAT)

SAR QA is a four-band diagnostic GeoTIFF, **not** the primary flood-mask raster.
Bands 1–3 represent Before, After and change backscatter (dB × 100); band 4
contains diagnostic classes. When **Import to QGIS** completes, it adds QA
layers without unexpectedly changing the current QGIS canvas extent. Selecting
an already downloaded SAR QA run and clicking **Open in QGIS** explicitly zooms
to the diagnostic area using **raster CRS → current QGIS canvas CRS**. Reopened
existing layers are reused; no duplicate raster layers should be added.

If a map appears as one solid turquoise/blue panel, check the QGIS scale and
right-click the SAR QA layer → **Zoom to Layer(s)**; confirm both layer and
project CRS. A scale such as 1:3 for a county-sized analysis indicates a
viewport problem; it does **not** prove the underlying raster is invalid.
A transparent "no candidate" class can reveal the canvas background, so
enable an appropriate basemap when interpreting layers. Do not treat a
transparent / NoData area as flood-free land.

Branding: the plugin's QGIS metadata name is **Ourdo Nereus**, its author is
**Ourdo Indonesia**, and the plugin homepage plus a clickable home-dock link
use **https://github.com/khalidalhabibie/ourdo-nereus** for public source documentation. The stable technical package folder,
configuration and GIS file naming remain `ourdo_flood_extent_qa`, intentionally,
to avoid breaking upgrades or saved studies. A separate product website may be added after its public availability and content have been verified.


## SAR QA report layout (v0.12.14 PRE-UAT)

The optional four-band SAR QA report uses the existing official Ourdo Tail Curve logo in the PDF, an executive QA summary, the full class distribution table, a separate provenance/limitations appendix and "Ourdo Nereus by Ourdo Indonesia" identification. It keeps the same underlying class codes, class counts, SHA-256, Earth Engine task bindings, approximate raster-grid area methods and independent review warnings. Companion CSV/JSON exports remain unchanged. This is NOT a certified or official flood extent map. The PDF was previewed using an independent HTML renderer; native Qt/QGIS PDF layout and page breaks require tester verification.


## SAR QA technical report — editorial A4 layout (v0.12.15)

The native QGIS PDF is rendered from fixed vector Qt drawing commands, not Qt's limited HTML printing. Page 1 shows the raster-grid screening result, key metrics and class profile. Page 2 (or additional pages for exceptionally long source IDs) records methods, complete source task/parent task, original SHA-256 and a short scientific interpretation. The PDF uses the existing official Ourdo SVG wordmark and identifies Nereus by Ourdo Indonesia without displaying internal software testing labels.

The numerical domain data, underlying observations, source validation state, CSV and JSON outputs remain unchanged. In particular, percentages are of the raster grid, not the area of a regency or AOI polygon. The QA classification alone is not a verified flood map, forecast or depth estimate. This technical companion is not the primary client-facing flood extent map report; use Flood Extent Evidence for spatial deliverables. Native QGIS Qt PDF appearance requires external UAT before release.


## JRC land mask correction and saved-job AOI export (v0.12.16 PRE-UAT)

**Why**: JRC GSW v1.4 seasonality masks areas where surface water has never been detected. The previous GEE screening code required `seasonality.mask()` as a coverage condition, thereby excluding many land cells from SAR assessment. This likely caused excessive flood output NoData even when SAR QA showed high observed coverage. The corrected pipeline interprets masked JRC seasonality only as *not historically known permanent water*, **not** as evidence that a cell is dry. SAR observations and DEM slope validity remain mandatory, and known permanent water and steep terrain remain excluded. Old flood rasters will NOT change; after installing this candidate, re-run the original dates/AOI once to obtain corrected results.

**Reuse the precise Nereus AOI**: in Results, select a saved run and expand **Run details → Export job AOI as GeoJSON**. The plugin exports the job's original EPSG:4326 polygon when present; otherwise it exports the job's rectangle, which was the actual Nereus AOI. This operation is local, does not run GEE and does not transmit AOI or credentials. The external legacy GEE script uses an `aoi` drawing/asset import; its exact polygon is NOT embedded in that script, and may differ from a Nereus saved AOI.

**Important comparability limitation**: A GeoTIFF bounding rectangle is not the job's precise AOI, and a `255` NoData pixel cannot be retroactively classified into 0/1 without processing original Sentinel-1 data. Existing output files in shared Drive may have a different geographical location than the current Aceh Tamiang QGIS screen; always verify raster CRS/bounds and task ID before comparing. The revised pipeline still needs live cloud, full native QGIS Desktop UAT and independent flood-accuracy validation. Synthetic Linux PyQGIS smoke tests are not a substitute.
