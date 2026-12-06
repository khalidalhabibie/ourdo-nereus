"""Focused regressions for the exact findings in the QGIS plugin scanner (7315).

The QGIS scanner itself is the final authority; these tests verify behavioral
mitigations without requiring QGIS, Earth Engine or ESA SNAP.
"""
import ast
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ourdo_flood_extent_qa import snap_grd, ui_defaults
from ourdo_flood_extent_qa.metrics import aggregate_counts


SAMPLE_NAME = 'S1A_IW_GRDH_1SDV_20261101T000001_20261101T000029_000001_ABCDEF_ABCD.SAFE'
VALID_XML = (b'<?xml version="1.0" encoding="UTF-8"?>'
             b'<root><pass>DESCENDING</pass><relativeOrbitNumber>42</relativeOrbitNumber></root>')


class QgisSecurityScan0131(unittest.TestCase):
    def _make_manifest(self, folder, data):
        safedir = Path(folder) / SAMPLE_NAME
        safedir.mkdir()
        manifest = safedir / 'manifest.safe'
        manifest.write_bytes(data)
        return safedir

    def test_valid_sentinel1_manifest_still_parses(self):
        with tempfile.TemporaryDirectory() as td:
            safe = self._make_manifest(td, VALID_XML)
            result = snap_grd.inspect_safe(safe)
            self.assertEqual(result['relative_orbit'], 42)
            self.assertEqual(result['pass'], 'DESCENDING')
            self.assertEqual(result['polarizations'], ('VV', 'VH'))

    def test_manifest_zip_still_parses(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / (SAMPLE_NAME + '.zip')
            with ZipFile(path, 'w') as archive:
                archive.writestr(SAMPLE_NAME + '/manifest.safe', VALID_XML)
            self.assertEqual(snap_grd.inspect_safe(path)['relative_orbit'], 42)

    def test_dtd_and_entity_expansion_rejected_for_directory_and_zip(self):
        for declaration in (
            b'<!DOCTYPE root [<!ENTITY x "expanded">]><root><pass>&x;</pass></root>',
            b'<!DOCTYPE root SYSTEM "file:///etc/passwd"><root/>',
            b'<!\nENTITY x "injected"><root/>',
        ):
            with self.subTest(declaration=declaration[:24]):
                with tempfile.TemporaryDirectory() as td:
                    safe = self._make_manifest(td, declaration)
                    with self.assertRaisesRegex(ValueError, 'DTD/entity'):
                        snap_grd.inspect_safe(safe)
                    zip_path = Path(td) / (SAMPLE_NAME + '.zip')
                    with ZipFile(zip_path, 'w') as archive:
                        archive.writestr(SAMPLE_NAME + '/manifest.safe', declaration)
                    with self.assertRaisesRegex(ValueError, 'DTD/entity'):
                        snap_grd.inspect_safe(zip_path)

    def test_oversized_manifest_rejected_in_directory_and_zip(self):
        large = b'a' * (snap_grd.MAX_SAFE_MANIFEST_BYTES + 1)
        with tempfile.TemporaryDirectory() as td:
            safe = self._make_manifest(td, large)
            with self.assertRaisesRegex(ValueError, 'suspiciously large'):
                snap_grd.inspect_safe(safe)
            with self.assertRaisesRegex(ValueError, 'suspiciously large'):
                snap_grd.inspect_safe(safe / 'manifest.safe')
            archive_path = Path(td) / (SAMPLE_NAME + '.zip')
            with ZipFile(archive_path, 'w') as archive:
                archive.writestr(SAMPLE_NAME + '/manifest.safe', large)
            with self.assertRaisesRegex(ValueError, 'suspiciously large'):
                snap_grd.inspect_safe(archive_path)

    def test_utf16_nul_bytes_cannot_bypass_dtd_rejection(self):
        evil = '<!DOCTYPE root [<!ENTITY x "oversized">]><root/>'.encode('utf-16')
        with tempfile.TemporaryDirectory() as td:
            safe = self._make_manifest(td, evil)
            with self.assertRaisesRegex(ValueError, 'NUL bytes'):
                snap_grd.inspect_safe(safe)

    def test_windows_command_wrappers_are_not_snap_executables(self):
        with tempfile.TemporaryDirectory() as td:
            for suffix in ('.bat', '.cmd'):
                path = Path(td) / ('gpt' + suffix)
                path.write_text('@echo off\n')
                with self.assertRaises(FileNotFoundError):
                    snap_grd.find_gpt(path)
            exe = Path(td) / 'gpt.exe'
            exe.write_bytes(b'not executed')
            self.assertEqual(snap_grd.find_gpt(exe), exe.resolve())

    def test_orbit_direction_is_a_label_not_a_password(self):
        self.assertEqual(ui_defaults.SAR_DEMO_EXPECTED['orbit_pass'], 'DESCENDING')
        self.assertEqual(ui_defaults.DEMO_DESCENDING_ORBIT, 'DESCENDING')

    def test_metrics_refactor_does_not_change_scores(self):
        scores = aggregate_counts([{'tp': 2, 'fp': 1, 'fn': 1, 'tn': 3}])
        self.assertEqual(scores['valid_pixels'], 7)
        self.assertEqual(scores['precision'], 2 / 3)
        self.assertEqual(scores['recall'], 2 / 3)
        self.assertEqual(scores['iou'], 2 / 4)
        self.assertEqual(scores['f1'], 4 / 6)

    def test_qgis_flake8_rules_not_present_in_affected_files(self):
        tile = ast.parse((ROOT / 'ourdo_flood_extent_qa/gee_tiled_import.py').read_text())
        ambiguous = [node for node in ast.walk(tile)
                     if isinstance(node, ast.Name) and node.id in ('l', 'I', 'O')]
        self.assertFalse(ambiguous)
        metric = ast.parse((ROOT / 'ourdo_flood_extent_qa/metrics.py').read_text())
        self.assertFalse(any(isinstance(node, ast.Assign) and
                             isinstance(node.value, ast.Lambda) for node in ast.walk(metric)))


if __name__ == '__main__':
    unittest.main()
