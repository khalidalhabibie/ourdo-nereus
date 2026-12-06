"""QGIS-free regressions for geospatial class semantics and release hardening.

These are unit/model tests. They do NOT simulate QGIS worker lifecycle or validate
flood detection against real satellite observations.
"""
import ast
from pathlib import Path
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ourdo_flood_extent_qa.gee_cloud_processing import build_candidate_mask
from ourdo_flood_extent_qa.report import render_report_html, copernicus_attribution, _public_filename
from ourdo_flood_extent_qa.local_sar import process_local_pair
from ourdo_flood_extent_qa.gfm_stac import public_gfm_asset_url


class Image:
    def __init__(self, values, valid=None):
        self.data = np.asarray(values, dtype=float)
        self.valid = np.ones(self.data.shape, dtype=bool) if valid is None else np.asarray(valid, dtype=bool)

    def mosaic(self): return self
    def clip(self, region): return self
    def focal_median(self, *args): return self
    def mask(self): return Image(self.valid.astype(float))
    def And(self, other): return Image(self._true() & other._true())
    def Not(self): return Image(~self._true())
    def _true(self): return self.valid & (self.data != 0)
    def subtract(self, other): return Image(self.data - other.data, self.valid & other.valid)
    def lt(self, value): return Image((self.data < (value.data if isinstance(value, Image) else value)).astype(float), self.valid)
    def gte(self, value): return Image((self.data >= value).astype(float), self.valid)
    def updateMask(self, mask): return Image(self.data, self.valid & mask._true())
    def selfMask(self): return Image(self.data, self.valid & (self.data != 0))
    def connectedPixelCount(self, *_args):
        # Use min_connected_pixels=1 in tests, so every positive pixel qualifies.
        return Image(np.ones(self.data.shape), self.valid)
    def where(self, other, value):
        data = np.where(other._true(), value, self.data)
        return Image(data, self.valid)
    def unmask(self, value=255, sameFootprint=False):
        return Image(np.where(self.valid, self.data, value))
    def toByte(self): return self
    def rename(self, name): return self


class FakeEE:
    class Terrain:
        @staticmethod
        def slope(image): return Image([0, 0, 8, 0, 0, 0], [1, 1, 1, 1, 0, 1])
    @staticmethod
    def Image(asset):
        if 'GlobalSurfaceWater' in asset:
            return FakeWater([0, 11, 0, 0, 0, 0], [1, 1, 1, 1, 1, 1])
        return Image([1, 1, 1, 1, 1, 1])


class FakeWater(Image):
    def select(self, band): return self


class ReleaseGateTests(unittest.TestCase):
    def test_gee_observation_exclusions_are_255_not_class_zero(self):
        pre = Image([0, 0, 0, 0, 0, 0], [1, 1, 1, 0, 1, 1])
        post = Image([-4, -4, -4, -4, -4, 0], [1, 1, 1, 1, 1, 1])
        options = {'smoothing_radius_m':50, 'slope_threshold':5,
                   'flood_threshold':-3, 'connectivity_pixels':1}
        result = build_candidate_mask(FakeEE, None, pre, post, options)
        # Valid candidate, water exclusion, slope exclusion, missing S1,
        # missing ancillary DEM, and valid non-candidate respectively.
        self.assertEqual(result.data.astype(int).tolist(), [1, 255, 255, 255, 255, 0])

    def test_copernicus_modified_notice_uses_observation_year(self):
        gfm = {'observation_utc':'2026-10-12T04:00:00Z', 'item_id':'GFM_123'}
        notice = copernicus_attribution(gfm)
        self.assertEqual(notice, 'Contains modified Copernicus Emergency Management Service information 2026')
        metadata = {'gfm_provenance':gfm, 'result_status':'CANDIDATES', 'pixels_in_aoi':100,
                    'valid_pixels':70, 'observed_class_values':[0, 1, 255]}
        html = render_report_html(metadata)
        self.assertIn(notice, html)
        self.assertIn('NoData / excluded', html)

    def test_missing_gfm_observation_year_blocks_report(self):
        for value in ('', 'unknown', '0000-01-01', None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    copernicus_attribution({'observation_utc':value})

    def test_gfm_provenance_strips_signed_query_and_fragment(self):
        url = 'https://data.eodc.eu/example/flood.tif?token=secret123&expires=10#foo'
        self.assertEqual(public_gfm_asset_url(url), 'https://data.eodc.eu/example/flood.tif')
        with self.assertRaises(ValueError):
            public_gfm_asset_url('https://someone:pass@data.eodc.eu/a.tif')
        with self.assertRaises(ValueError):
            public_gfm_asset_url('https://malicious.example/a.tif')

    def test_pdf_never_displays_acquisition_directories(self):
        metadata = {'local_sar_provenance': {
            'before_file':'C:\\Users\\confidential\\Desktop\\before.tif',
            'after_file':'/Users/company/private/after.tif',
            'acquisition': {'before_date':'2026-10-01','after_date':'2026-10-13'}
        }}
        html = render_report_html(metadata)
        self.assertIn('before.tif / after.tif', html)
        self.assertNotIn('confidential', html)
        self.assertNotIn('/Users/company/private', html)
        self.assertEqual(_public_filename('C:\\Users\\foo\\bar.tif'), 'bar.tif')

    def test_local_sar_cancellation_does_not_make_output(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'out'
            with self.assertRaisesRegex(RuntimeError, 'cancel'):
                process_local_pair('/missing/before.tif', '/missing/after.tif', output,
                    bbox=[112,-7,113,-6], units='db', threshold_db=-3,
                    min_connected_pixels=8, acquisition_metadata={},
                    cancel_checker=lambda: True)
            self.assertFalse(output.exists())

    def test_lifecycle_regression_contracts(self):
        src = (ROOT / 'ourdo_flood_extent_qa' / 'plugin.py').read_text()
        dock = (ROOT / 'ourdo_flood_extent_qa' / 'gee_workspace_dock.py').read_text()
        unload = src.split('    def unload(self):', 1)[1].split('    def open_workspace(', 1)[0]
        self.assertIn('dock.begin_shutdown()', unload)
        self.assertNotIn('dock.deleteLater()', unload)
        self.assertIn('def _finish_shutdown_when_idle', dock)
        self.assertIn("getattr(self.cloud, '_busy'", dock)
        self.assertIn("getattr(self.form_dialog, 'processing'", dock)
        local_done = src.split('            def finished(exception=None, result=None):',1)[1].split('            if cancel_requested.is_set()',1)[0]
        self.assertNotIn('task.isCanceled()', local_done)
        self.assertIn('job.claim_finalization()', local_done)
        self.assertIn('job.worker_done.is_set()', local_done)
        self.assertIn('cancel_requested.is_set() or self._unloading', src)

    def test_gee_supported_classes_are_exact(self):
        src = (ROOT / 'ourdo_flood_extent_qa' / 'gee_cloud_processing.py').read_text()
        self.assertNotIn('classified.where(water, 0)', src)
        self.assertIn('classified.updateMask(eligible)', src)
        self.assertIn('unmask(value=255', src)
        self.assertIn("permanent_water = seasonal_water.gte(10).unmask(value=0)", src)
        self.assertIn(".And(permanent_water.Not())", src)
        self.assertIn(".And(terrain_slope.mask())", src)


if __name__ == '__main__':
    unittest.main()
