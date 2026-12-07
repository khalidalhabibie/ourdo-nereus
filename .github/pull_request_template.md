## Purpose and scope

Describe the user-visible or maintenance change, affected QGIS workflows, and why it is needed.

## Release risk

- [ ] No change to flood classification, 0/1/255 semantics, provenance, or scientific claims; or explain the change and validation below.
- [ ] Security/privacy, network calls, external dependencies, licensing and packaging changes reviewed.
- [ ] Backward compatibility, rollback, and platform impact assessed.

## Verification

- [ ] Offline tests and packaging CI are green for this exact commit (or failures documented).
- [ ] Native QGIS tests on relevant OS completed, or explicitly marked NOT RUN.
- [ ] No credentials, user datasets, machine paths or private customer evidence included.
- [ ] Public documentation, QGIS metadata, README and versioning remain consistent.

## Approval and distribution

- [ ] Product owner has explicitly authorized merging THIS change.
- [ ] If this is a distribution release, the exact version, source SHA and ZIP SHA-256 received separate explicit owner approval.

**Do not merge, create a release/tag, upload a tester ZIP, or submit to QGIS from this PR alone.** CI is not scientific validation or publication approval.
