"""Analyst decisions for NEREUS candidate polygons; no QGIS dependency.

A review is a NEW GeoPackage copied from the original candidate GeoPackage.
The flood_extent table and its geometries are not edited. Review status is an
analyst's assessment, never a field-validated flood classification.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

PENDING = "PENDING"
ACCEPTED = "ACCEPTED_BY_ANALYST"
REJECTED = "REJECTED_BY_ANALYST"
STATUSES = frozenset((PENDING, ACCEPTED, REJECTED))
REVIEW_TABLE = "nereus_polygon_reviews"
META_TABLE = "nereus_review_metadata"


def normalize_decision(status, reason="", notes=""):
    """Reject unsupported status and empty explanations for reviewed results."""
    if status not in STATUSES:
        raise ValueError("Unknown analyst review status.")
    if not isinstance(reason, str) or not isinstance(notes, str):
        raise ValueError("Review reason and notes must be text.")
    reason, notes = reason.strip(), notes.strip()
    if len(reason) > 240 or len(notes) > 4000:
        raise ValueError("Reason or notes exceed the supported length.")
    if status != PENDING and not reason:
        raise ValueError("Accepted or rejected polygons require a reason.")
    if status == PENDING:
        reason, notes = "", ""
    return status, reason, notes


def _readonly(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file() or path.suffix.lower() != ".gpkg":
        raise ValueError("Choose an existing local flood_extent GeoPackage.")
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _exists(db, table):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _candidate_geometry_column(db):
    try:
        row = db.execute(
            "SELECT column_name FROM gpkg_geometry_columns WHERE table_name='flood_extent'"
        ).fetchone()
        cols = {r[1] for r in db.execute("PRAGMA table_info('flood_extent')")}
    except sqlite3.Error as exc:
        raise ValueError("Not a readable GeoPackage with a flood_extent layer.") from exc
    if not row or "fid" not in cols or row[0] not in cols:
        raise ValueError("Select a NEREUS flood_extent polygon GeoPackage.")
    return row[0]


def _candidate_rows(db):
    col = _candidate_geometry_column(db)
    # column came from GeoPackage schema, not user input; quote safely.
    col = '"' + col.replace('"', '""') + '"'
    for fid, geometry in db.execute("SELECT fid, " + col + " FROM flood_extent ORDER BY fid"):
        if not isinstance(fid, int) or not isinstance(geometry, bytes) or not geometry:
            raise ValueError("Invalid candidate ID or empty geometry in GeoPackage.")
        yield fid, hashlib.sha256(geometry).hexdigest()


def _load_existing(db):
    if not _exists(db, REVIEW_TABLE):
        return {}
    try:
        rows = db.execute(
            "SELECT candidate_fid, geometry_sha256, status, reason, notes, reviewed_utc "
            "FROM " + REVIEW_TABLE
        ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError("Unsupported or damaged NEREUS review table.") from exc
    reviews = {}
    for fid, digest, status, reason, notes, reviewed_utc in rows:
        status, reason, notes = normalize_decision(status, reason, notes)
        if fid in reviews:
            raise ValueError("Duplicate review feature ID.")
        reviews[fid] = dict(geometry_sha256=digest, status=status, reason=reason,
                            notes=notes, reviewed_utc=reviewed_utc)
    return reviews


def _load_metadata(db):
    if not _exists(db, META_TABLE):
        return {}
    try:
        return dict(db.execute("SELECT key, value FROM " + META_TABLE))
    except sqlite3.Error as exc:
        raise ValueError("Damaged NEREUS review metadata.") from exc


def load_review_package(path):
    """Read and verify a saved review without changing the source file."""
    with _readonly(path) as db:
        existing = _load_existing(db)
        seen = set()
        for fid, digest in _candidate_rows(db):
            if fid in seen:
                raise ValueError("Duplicate candidate feature ID.")
            seen.add(fid)
            if fid in existing and existing[fid]["geometry_sha256"] != digest:
                raise ValueError("Source polygon changed since analyst review.")
        if set(existing) - seen:
            raise ValueError("Saved review refers to a missing candidate polygon.")
        return {"reviews": existing, "metadata": _load_metadata(db),
                "candidate_count": len(seen)}


def _register_attribute_table(db, table, description):
    db.execute(
        "INSERT OR IGNORE INTO gpkg_contents "
        "(table_name, data_type, identifier, description, srs_id) "
        "VALUES (?, 'attributes', ?, ?, NULL)", (table, table, description)
    )
    db.execute("UPDATE gpkg_contents SET last_change=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
               "WHERE table_name=?", (table,))


def _source_summary(path):
    evidence = Path(path).parent / "evidence.json"
    if not evidence.is_file() or evidence.stat().st_size > 1024 * 1024:
        return {}
    try:
        obj = json.loads(evidence.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(obj, dict):
        return {}
    # Explicitly describe an operator-entered date, not a verified acquisition.
    return {k: str(obj[k])[:500] for k in
            ("input_raster_sha256", "event_date_entered_by_user",
             "source_entered_by_user", "generated_utc", "coverage_status",
             "result_status") if obj.get(k) is not None}


def export_review_package(source_path, destination_path, updates):
    """Copy source consistently and attach ALL candidate review rows.

    Destination must not exist. No write is made to source. If a source is
    already reviewed, unmodified decisions survive the next Save As.
    """
    src = Path(source_path).expanduser().resolve()
    dest = Path(destination_path).expanduser().resolve()
    if src == dest or dest.exists():
        raise FileExistsError("Choose a new GeoPackage filename; existing data are never overwritten.")
    if dest.suffix.lower() != ".gpkg" or not dest.parent.is_dir():
        raise ValueError("Choose a .gpkg filename in an existing local folder.")
    if not isinstance(updates, dict):
        raise ValueError("Invalid review changes.")
    changes = {}
    for fid, decision in updates.items():
        if not isinstance(fid, int) or not isinstance(decision, dict):
            raise ValueError("Invalid candidate review ID.")
        changes[fid] = normalize_decision(
            decision.get("status"), decision.get("reason", ""), decision.get("notes", "")
        )

    # Read source metadata before opening destination; never invent dates.
    summary = _source_summary(src)
    with _readonly(src) as inp:
        old = _load_existing(inp)
        meta = _load_metadata(inp)
        # Reject invalid candidates before copying potentially large GeoPackages.
        candidates = dict(_candidate_rows(inp))
        if set(changes) - candidates.keys():
            raise ValueError("Review refers to a candidate that is not in the source.")
        if set(old) - candidates.keys():
            raise ValueError("Saved review refers to missing candidate polygons.")
        for fid, row in old.items():
            if row["geometry_sha256"] != candidates[fid]:
                raise ValueError("Source polygon geometry differs from saved review.")

        with NamedTemporaryFile(prefix=".nereus-review-", suffix=".gpkg",
                                dir=dest.parent, delete=False) as tmp:
            stage = Path(tmp.name)
        try:
            with sqlite3.connect(str(stage)) as dst:
                inp.backup(dst)  # Consistent SQLite snapshot; preserves original GeoPackage.
            with sqlite3.connect(str(stage)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS " + REVIEW_TABLE + " ("
                           "candidate_fid INTEGER PRIMARY KEY, geometry_sha256 TEXT NOT NULL, "
                           "status TEXT NOT NULL CHECK(status IN "
                           "('PENDING','ACCEPTED_BY_ANALYST','REJECTED_BY_ANALYST')), "
                           "reason TEXT NOT NULL, notes TEXT NOT NULL, reviewed_utc TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS " + META_TABLE +
                           " (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                # Full replacement in the COPY, never the source, includes pending rows.
                db.execute("DELETE FROM " + REVIEW_TABLE)
                source_id = meta.get("source_id") or hashlib.sha256(
                    "".join(str(fid) + ":" + digest + "\n" for fid, digest
                            in sorted(candidates.items())).encode("ascii")
                ).hexdigest()
                now = datetime.now(timezone.utc).isoformat()
                counts = {s: 0 for s in STATUSES}
                for fid, digest in candidates.items():
                    previous = old.get(fid) or {}
                    if fid in changes:
                        status, reason, notes = changes[fid]
                        reviewed_at = now if status != PENDING else None
                    else:
                        status, reason, notes = normalize_decision(
                            previous.get("status", PENDING), previous.get("reason", ""),
                            previous.get("notes", "")
                        )
                        reviewed_at = previous.get("reviewed_utc")
                    counts[status] += 1
                    db.execute("INSERT INTO " + REVIEW_TABLE +
                               " VALUES (?, ?, ?, ?, ?, ?)",
                               (fid, digest, status, reason, notes, reviewed_at))
                record = dict(meta, source_id=source_id, source_filename=meta.get(
                    "source_filename", src.name), exported_utc=now,
                    review_meaning="Analyst decision only; not independent validation",
                    evidence_summary_json=meta.get("evidence_summary_json",
                                                  json.dumps(summary, sort_keys=True)))
                for key, value in record.items():
                    db.execute("INSERT OR REPLACE INTO " + META_TABLE +
                               " (key, value) VALUES (?, ?)", (key, str(value)))
                _register_attribute_table(db, REVIEW_TABLE,
                                          "Per-polygon analyst decisions; not verified flood truth")
                _register_attribute_table(db, META_TABLE,
                                          "NEREUS review source and provenance references")
                db.commit()
            if dest.exists():
                raise FileExistsError("Destination appeared while exporting; not overwriting.")
            # Publishing with os.replace would overwrite a file created after
            # the existence check above. A hard link claims the name atomically
            # without ever clobbering another export. Stage and destination
            # are on the same filesystem.
            try:
                os.link(stage, dest)
            except FileExistsError as exc:
                raise FileExistsError(
                    "Destination appeared while exporting; not overwriting."
                ) from exc
            return {"path": str(dest), "candidate_count": len(candidates),
                    "counts": counts, "source_id": source_id}
        finally:
            stage.unlink(missing_ok=True)
