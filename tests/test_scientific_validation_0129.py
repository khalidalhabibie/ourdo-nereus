"""Unit-only scientific metrics and coverage semantic tests."""
import sys
from pathlib import Path
import unittest
import numpy as np

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.validate_flood_reference import count_block, rates, merge_counts, empty_counts
from ourdo_flood_extent_qa.coverage_semantics import classify_observed_result


class ScienceTest(unittest.TestCase):
    def test_all_excluded_never_becomes_no_candidates(self):
        self.assertEqual(classify_observed_result(20,0,0),
                         ('NO_OBSERVATIONS','NOT_ASSESSED_NO_OBSERVATIONS'))
        self.assertEqual(classify_observed_result(20,2,0),('PARTIAL_COVERAGE','NO_CANDIDATES'))
        self.assertEqual(classify_observed_result(20,20,3),('FULL_COVERAGE','CANDIDATES'))
        with self.assertRaises(ValueError): classify_observed_result(20,2,3)
        with self.assertRaises(ValueError): classify_observed_result(20,-1,0)

    def test_class_255_excluded_not_miscounted_as_true_negative(self):
        c=np.array([[1,0,255],[1,0,255]],dtype='uint8')
        r=np.array([[1,1,1],[0,0,255]],dtype='uint8')
        counts=count_block(c,r)
        self.assertEqual((counts['tp'],counts['fp'],counts['fn'],counts['tn']), (1,1,1,1))
        self.assertEqual(counts['excluded_reference_flood'],1)
        self.assertEqual(counts['evaluated'],4)
        self.assertAlmostEqual(rates(counts)['iou'],1/3)
        self.assertAlmostEqual(rates(counts)['candidate_coverage_fraction'],4/6)

    def test_metrics_no_positive_reference_does_not_invent_recall(self):
        c=np.zeros((2,2),dtype='uint8')
        r=np.zeros((2,2),dtype='uint8')
        scores=rates(count_block(c,r))
        self.assertIsNone(scores['recall'])
        self.assertIsNone(scores['precision'])
        self.assertIsNone(scores['iou'])

    def test_invalid_classes_and_shape_rejected(self):
        with self.assertRaises(ValueError):count_block(np.array([[1,2]]),np.array([[1,0]]))
        with self.assertRaises(ValueError):count_block(np.array([[1,0]]),np.array([[1],[0]]))

    def test_legacy_script_matches_python_exclusion_semantics(self):
        js=(ROOT/'ourdo_flood_extent_qa'/'gee_sentinel1.js.tpl').read_text()
        self.assertIn('var permanentWater = waterSeasonality.gte(10).unmask(0)',js)
        self.assertIn('var eligible = observed.and(slope.mask())',js)
        self.assertIn('.and(permanentWater.not())',js)
        self.assertIn('classified.updateMask(eligible)',js)
        self.assertNotIn('classified.where(permanentWater, 0)',js)
        self.assertIn('bestEffort: false',js)


if __name__=='__main__':unittest.main()
