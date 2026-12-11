from datetime import datetime, timedelta, timezone
import unittest

from scanner.research.probability import estimate


class ProbabilityResearch(unittest.TestCase):
    def test_reproducible_completed_bar_estimate(self):
        start = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
        bars = [(start + timedelta(minutes=i), 100 + i / 10) for i in range(11)]
        params = dict(cutoff=bars[-1][0], entry=100, direction="BULLISH",
                      target=100.25, stop=99, seed=71)
        result = estimate(bars, **params)
        self.assertEqual(result, estimate(bars, **params))
        self.assertEqual(result["paths"], 10000)
        self.assertEqual(result["target_before_stop_60m"], 1)
        self.assertEqual(result["horizons"][60]["positive_probability"], 1)
        with self.assertRaisesRegex(ValueError, "at or before cutoff"):
            estimate(bars + [(start + timedelta(minutes=12), 200)], **params)
