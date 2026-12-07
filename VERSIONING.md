# Versioning Policy — Ourdo Nereus

Status: adopted 6 December 2026. The owner selected **0.13.0** as the first public **Experimental** submission candidate, rebaselined from the verified 0.12.20 internal build. This decision does not imply a QGIS approval or a GitHub Release.

## Why the current version is 0.12.20

- **29 November 2026:** `0.12.20` was introduced as an internal UAT candidate in private [PR #41](https://github.com/khalidalhabibie/ourdo-flood-extent-qa/pull/41). Earlier 0.x versions were iterative development/test builds, not a sequence of officially published QGIS releases.
- **6 December 2026:** the reviewed source for `0.12.20` was first committed publicly in `ourdo-nereus` ([source commit](https://github.com/khalidalhabibie/ourdo-nereus/commit/60815e867041adcb2eb37bf52769b80b664e4163)). Public source availability is **not** equivalent to a GitHub Release, QGIS submission or QGIS approval.
- The verified `0.12.20` installer remains a historical internal candidate. On 6 December 2026, the product owner chose `0.13.0` for the first public Experimental submission. This is a **one-time release-version rebaseline**, not evidence of new features; code and processing behavior remain unchanged. Do not use `1.0.0` until a separate stable-release review and approval.

## Rules starting with the next release

Use **MAJOR.MINOR.PATCH**, with all numeric segments and no suffix in the QGIS `metadata.txt` version.

| Change | Example | Rule |
| --- | --- | --- |
| Backward-compatible bug or security fix | `0.12.20` → `0.12.21` | Increase PATCH; preserve MINOR |
| User-visible feature or materially expanded workflow | `0.12.20` → `0.13.0` | Increase MINOR; reset PATCH to zero |
| Compatibility-breaking change before 1.0 | `0.12.20` → `0.13.0` | Increase MINOR; document migration and breaking behavior |
| Stable product release after explicitly approved quality gates | `0.x.y` → `1.0.0` | First stable milestone; not tied to elapsed time or number of internal builds |
| Compatibility-breaking release after 1.0 | `1.x.y` → `2.0.0` | Increase MAJOR |

This is a conservative project convention while major is zero. Official Semantic Versioning states that 0.y.z represents initial development; compatibility is not guaranteed until the project establishes a stable public interface. For Nereus, observable behavior, QGIS compatibility, saved configuration, output formats and documented data semantics are within the compatibility contract.

**No version increase for commits, draft PRs, documentation-only edits or internal test runs.** Use the full Git commit SHA and build manifest to identify these. Increment the version only when creating a distinct installation/distribution release, not at every change.

## Release identity and authority

1. Work and review source in private `khalidalhabibie/ourdo-flood-extent-qa`. Prepare a reviewed, history-free source snapshot for the public `khalidalhabibie/ourdo-nereus`.
2. Before a new distribution release, set the numeric value in `ourdo_flood_extent_qa/metadata.txt` and update the user-facing changelog/README consistently. Rebuild the ZIP; never edit a validated ZIP in place.
3. The QGIS plugin directory/package ID stays **`ourdo_flood_extent_qa`** for compatibility, even though the displayed product name is **Ourdo Nereus**.
4. Verify exact source-to-ZIP byte parity, CRC, tests and applicable platform/security/licensing gates; preserve the SHA-256 of the distributable archive.
5. After owner authorization for that *specific* version, source commit and installer hash: create Git tag `vX.Y.Z` on the corresponding public source commit, publish a GitHub Release with that exact ZIP and release notes, then submit **the same ZIP** to QGIS. Do not re-tag a different build under an existing published version.
6. Keep `experimental=True` while the version is experimental. Experimental/stable is a **release-quality flag**, independent of the numeric version.
7. Never silently change an artifact already published with a given version. For a correction, bump the version, rebuild, verify and publish another release. Record known limitations and rollback instructions.

## 1.0.0 promotion

**Owner direction (7 December 2026):** promote Nereus directly from the public 0.13.1 Experimental series to **1.0.0** with `experimental=False` on the existing QGIS plugin listing. Stable means a supported product baseline for the documented QGIS 3 workflows; it does not certify flood extent accuracy, ground-truth validation, flood warnings or every cross-platform configuration. The v1.0.0 source PR and artifact checks are release preparation; official QGIS submission and approval remain separate until confirmed.


Version `1.0.0` is the first owner-selected stable product baseline for the documented workflows, informed by earlier native QGIS smoke tests and automated regression. Release execution still requires exact-package CI verification, security/licensing findings review and owner-controlled publication. Do not claim flood-warning, flood-depth or independently verified flood accuracy without independent evidence.

References: [SemVer](https://semver.org/); [QGIS version-ordering FAQ](https://plugins.qgis.org/docs/faq); [QGIS publishing guidelines](https://plugins.qgis.org/docs/publish).

_Last updated: 6 December 2026._
