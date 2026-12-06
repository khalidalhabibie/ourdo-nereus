# Nereus public repository controls and release policy

Status: proposed controls. **This document and the CI workflow do not enable GitHub branch protection.** Owner action in GitHub repository Settings is required. The source repository's default branch is **main**, not master.

## Configure branch ruleset (owner action)

Open **Settings → Rules → Rulesets → New branch ruleset**, name it `protect-main`, set target branch to `main`, and activate it after reviewing available GitHub account/plan features. Configure:

1. Require a pull request before merging, block deletion and force pushes, require conversation resolution, and do not allow unrestricted bypasses.
2. Require the **offline-tests-and-package** status check from **Nereus quality gate** after it has run on a PR; restrict the required source to GitHub Actions if offered. Re-run the check after code changes.
3. For a solo repository where `khalidalhabibie` authors PRs: **required approvals = 0** unless an independent reviewer with write access is added. GitHub does not allow self-approval of the author's PR. This is a PR + CI gate with **owner-only manual merge discipline**, NOT a formal owner-review enforcement guarantee. If independent review is required, add a trusted collaborator and set **1 required approval**, then validate the setup with a test PR.
4. Review bypass roles, permission to merge, who has write/admin access, and whether admins are bound by the rule; reduce bypasses as the account features allow. The CODEOWNERS file nominates `@khalidalhabibie` for external contributions, but CODEOWNERS alone is not protection.
5. Confirm in a test PR that direct pushes to `main`, force-pushes, and merging with a failing check are rejected. If rulesets are unavailable, configure **Settings → Branches → Add branch protection rule** for `main` with equivalent settings.

**Warning:** setting 1 required approval when the owner is the only contributor/reviewer can deadlock self-authored PRs. A statement in a PR description is not equivalent to GitHub's server-side ruleset enforcement.

## Release procedure (manual, separate authorization)

- PR CI covers offline Python regressions, source compilation and QGIS ZIP packing. It does **not** test QGIS desktop load/reload, Windows/macOS, GEE/SNAP/GFM network workflows, real-event flood accuracy, QGIS repository security scan, or licensing. Record all unexecuted checks as NOT VERIFIED.
- Before a release: check SECURITY.md, VERSIONING.md, docs/RELEASE_GATES_v0129.md, package contents, current dependency vulnerabilities, source audit, GPL and third-party rights. A full historical leak scan requires a complete clone; this repository's public files are already public and must be treated as exposed.
- Obtain explicit product-owner approval for **version, source SHA and exact ZIP SHA-256**, plus known limitations. Only then create a tag, publish a GitHub Release and upload the identical ZIP to the QGIS plugin repository. Never auto-tag, auto-upload or deploy from a green PR check.
- The `0.13.0` QGIS submission was blocked by its security scan; `0.13.1` is an experimental remediation candidate, not a verified approved release. Monitor the actual new scanner result and native install tests; do not imply GitHub source visibility equals marketplace approval.
- A public repository does not become private again simply by changing visibility. Rotate any confirmed exposed secrets and investigate git history and forks/caches before making exposure statements.

## Review after ruleset activation

Record the ruleset link/screenshots, required check name, passing and failing test PR evidence, authorized merger identities and date. Do not mark this governance control VERIFIED until GitHub itself rejects noncompliant writes. This proposal does not change QGIS plugin behavior or package version.
