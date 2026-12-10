"""Offline QA for per-polygon analyst review persistence (no QGIS needed)."""
import hashlib
from pathlib import Path
import sqlite3
import os
from unittest.mock import patch
from tempfile import TemporaryDirectory
import unittest

from ourdo_flood_extent_qa.polygon_review_store import (
    PENDING, ACCEPTED, REJECTED, export_review_package, load_review_package,
    normalize_decision,
)


def make_candidate_gpkg(path, count=2):
    """Minimal schema fixture; native QGIS/OGR compatibility is tested separately."""
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE gpkg_contents ("
                   "table_name TEXT PRIMARY KEY, data_type TEXT, identifier TEXT, "
                   "description TEXT, srs_id INTEGER, "
                   "last_change TEXT DEFAULT '2026-01-01T00:00:00Z')")
        db.execute("CREATE TABLE gpkg_geometry_columns ("
                   "table_name TEXT, column_name TEXT)")
        db.execute("INSERT INTO gpkg_geometry_columns VALUES ('flood_extent','geom')")
        db.execute("CREATE TABLE flood_extent (fid INTEGER PRIMARY KEY, "
                   "geom BLOB NOT NULL, area_ha REAL, qa_status TEXT)")
        db.executemany("INSERT INTO flood_extent VALUES (?, ?, ?, ?)",
                       [(fid, b"gpkg-binary-geometry-" + str(fid).encode(),
                         fid / 10.0, "unverified")
                        for fid in range(1, count + 1)])
        db.execute("INSERT INTO gpkg_contents (table_name,data_type,identifier,"
                   "description,srs_id) VALUES ('flood_extent','features',"
                   "'flood_extent','Candidate flood polygons',4326)")


class PolygonReviewTest(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.source = self.root / "flood_extent.gpkg"
        make_candidate_gpkg(self.source)

    def test_round_trip_and_untouched_source(self):
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        first = self.root / "first-review.gpkg"
        result = export_review_package(
            self.source, first,
            {1: {"status": ACCEPTED, "reason": "Compared to reference"},
             2: {"status": REJECTED, "reason": "Radar shadow",
                 "notes": "Needs alternative observation"}},
        )
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["counts"][ACCEPTED], 1)
        self.assertEqual(result["counts"][REJECTED], 1)
        self.assertEqual(before, hashlib.sha256(self.source.read_bytes()).hexdigest())
        with sqlite3.connect(self.source) as db:
            self.assertFalse(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='nereus_polygon_reviews'"
            ).fetchone())
        loaded = load_review_package(first)
        self.assertEqual(loaded["reviews"][2]["notes"], "Needs alternative observation")
        self.assertEqual(loaded["reviews"][1]["reason"], "Compared to reference")
        self.assertEqual(loaded["metadata"]["review_meaning"],
                         "Analyst decision only; not independent validation")
        with sqlite3.connect(first) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM flood_extent").fetchone()[0], 2)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM gpkg_contents WHERE "
                "table_name IN ('nereus_polygon_reviews','nereus_review_metadata')"
            ).fetchone()[0], 2)
        second = self.root / "second-review.gpkg"
        export_review_package(first, second,
                              {2: {"status": PENDING, "reason": "", "notes": ""}})
        reopened = load_review_package(second)
        self.assertEqual(reopened["reviews"][1]["status"], ACCEPTED)
        self.assertEqual(reopened["reviews"][2]["status"], PENDING)
        self.assertEqual(reopened["metadata"]["source_id"],
                         loaded["metadata"]["source_id"])
        self.assertEqual(loaded["reviews"][2]["status"], REJECTED)

    def test_every_polygon_included_by_default(self):
        dest = self.root / "empty-decisions.gpkg"
        export_review_package(self.source, dest, {})
        loaded = load_review_package(dest)
        self.assertEqual(loaded["candidate_count"], 2)
        self.assertEqual(set(r["status"] for r in loaded["reviews"].values()), {PENDING})

    def test_reject_missing_reason_and_unsupported_status(self):
        with self.assertRaisesRegex(ValueError, "reason"):
            normalize_decision(ACCEPTED, "")
        with self.assertRaisesRegex(ValueError, "status"):
            normalize_decision("AUTO_CONFIRMED", "sure")
        self.assertEqual(normalize_decision(PENDING, "old note", "old"), (PENDING, "", ""))

    def test_reject_unknown_feature_and_existing_destination(self):
        dest = self.root / "review.gpkg"
        with self.assertRaisesRegex(ValueError, "not in the source"):
            export_review_package(self.source, dest,
                                  {99: {"status": REJECTED, "reason": "not found"}})
        self.assertFalse(dest.exists())
        export_review_package(self.source, dest, {})
        with self.assertRaises(FileExistsError):
            export_review_package(self.source, dest, {})
        with self.assertRaises(FileExistsError):
            export_review_package(self.source, self.source, {})

    def test_detect_geometry_tampering_and_no_silent_partial_copy(self):
        first = self.root / "first.gpkg"
        export_review_package(
            self.source, first,
            {1: {"status": ACCEPTED, "reason": "manual review"}},
        )
        with sqlite3.connect(first) as db:
            db.execute("UPDATE flood_extent SET geom=? WHERE fid=1", (b"tampered",))
        with self.assertRaisesRegex(ValueError, "changed"):
            load_review_package(first)
        next_path = self.root / "next.gpkg"
        with self.assertRaisesRegex(ValueError, "geometry differs"):
            export_review_package(first, next_path, {})
        self.assertFalse(next_path.exists())

    def test_file_created_during_publication_is_never_overwritten(self):
        """Another process can create dest after our initial exists check."""
        dest = self.root / "race-review.gpkg"
        real_link = os.link

        def competing_writer(stage, target):
            Path(target).write_bytes(b"existing-other-file")
            return real_link(stage, target)

        with patch("ourdo_flood_extent_qa.polygon_review_store.os.link",
                   side_effect=competing_writer):
            with self.assertRaisesRegex(FileExistsError, "Destination appeared"):
                export_review_package(self.source, dest, {})

        self.assertEqual(dest.read_bytes(), b"existing-other-file")
        self.assertEqual(list(self.root.glob(".nereus-review-*")), [])

    def test_empty_candidate_result_is_valid(self):
        empty = self.root / "no-candidates.gpkg"
        make_candidate_gpkg(empty, count=0)
        result = export_review_package(empty, self.root / "review-empty.gpkg", {})
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(load_review_package(result["path"])["candidate_count"], 0)


if __name__ == "__main__":
    unittest.main()
