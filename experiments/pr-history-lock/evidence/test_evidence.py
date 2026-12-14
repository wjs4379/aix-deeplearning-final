"""Regression checks on the published sample only. Fresh timings can vary."""

import csv
import unittest
from pathlib import Path
from statistics import median

from verify import PRIOR, slow_details, validate


class PortfolioEvidence(unittest.TestCase):
    def setUp(self):
        with Path(__file__).with_name("bursts.csv").open(encoding="utf-8", newline="") as f:
            self.rows = list(csv.DictReader(f))

    def test_delayed_request_and_its_changed_input(self):
        groups = validate(self.rows)
        for row in groups["slowFirst", "A"]:
            self.assertEqual(row["second_status"], 503)
        for row in groups["slowFirst", "B"]:
            self.assertEqual(row["second_status"], 200)
            self.assertEqual((row["prior_first"], row["prior_last"]), (0, 1))
            self.assertEqual((row["p_first"], row["p_last"]), (0.8469, 0.8657))
            self.assertEqual(row["changed_features"], 1)

    def test_published_eight_request_medians(self):
        groups = validate(self.rows)
        for mode, expected in (("A", (8, 3951, 882)), ("B", (36, 61, 1022))):
            rows = groups["eight100", mode]
            self.assertTrue(all(r["ok"] == 8 for r in rows))
            actual = tuple(
                round(median(r[k] for r in rows)) for k in ("calls", "tx_ms", "batch_ms")
            )
            self.assertEqual(actual, expected)

    def test_rechecking_prior_counts_only_saves_unchanged_inputs(self):
        groups = validate(self.rows)
        for case, expected in (("equal100", [10, 4]), ("four100", [10, 10])):
            counts = [median(r["calls"] for r in groups[case, mode]) for mode in "BC"]
            self.assertEqual(counts, expected)

    def test_missing_or_duplicate_round_rejected(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            validate(self.rows[:-1])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            validate(self.rows + [self.rows[0]])

    def test_change_to_another_feature_rejected(self):
        values = {f"v{i}": i for i in range(16)}
        before = {"features": {**values, PRIOR: 0}, "model": "r1", "p": 0.4}
        after = {"features": {**values, PRIOR: 1, "v1": 2}, "model": "r1", "p": 0.5}
        with self.assertRaisesRegex(ValueError, "another input changed"):
            slow_details({"requests": [{"status": 200}, {"status": 200}]}, [before, after])


if __name__ == "__main__":
    unittest.main()
