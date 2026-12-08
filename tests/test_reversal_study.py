import unittest
from datetime import datetime, timedelta, timezone

from scanner.research.reversal_study import episode_numbers, features, first_confirmation, outcomes, summarize

NOW = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)


def bar(price, volume=100):
    return {"c": price, "h": price+.1, "l": price-.1, "v": volume}


class ReversalStudyTest(unittest.TestCase):
    def test_directional_mfe_mae_start_after_signal_and_respect_close(self):
        candles = {NOW: {"c": 100, "h": 200, "l": 1}}
        candles.update({NOW+i*MINUTE: bar(p) for i, p in enumerate((99, 102, 98, 96), 1)})
        short = outcomes(candles, NOW, "BEARISH", NOW+3*MINUTE)
        self.assertAlmostEqual(short["return_3m"], 2)
        self.assertAlmostEqual(short["mfe_3m"], 2.1)
        self.assertAlmostEqual(short["mae_3m"], 2.1)
        self.assertIsNone(short["return_5m"])
        self.assertIsNone(short["mfe_5m"])

    def test_path_with_gap_has_endpoint_but_no_excursions(self):
        candles = {NOW: bar(100), NOW+3*MINUTE: bar(101)}
        row = outcomes(candles, NOW, "BULLISH", NOW+30*MINUTE)
        self.assertAlmostEqual(row["return_3m"], 1)
        self.assertIsNone(row["mfe_3m"])
        self.assertEqual(summarize([row])["3"]["complete_paths"], 0)

    def test_features_use_no_future_and_require_all_nine_bars(self):
        candles = {NOW+(i-8)*MINUTE: bar(p, 200 if i>=6 else 100)
                   for i,p in enumerate((100,100,100,100,100,100,101,102,103))}
        current = features(candles, NOW, "BULLISH")
        self.assertGreater(current["acceleration"], 0)
        self.assertEqual(current["relative_volume"], 2)
        self.assertTrue(current["breakout"])
        candles[NOW+MINUTE] = bar(200)
        self.assertEqual(features(candles, NOW, "BULLISH"), current)
        del candles[NOW-MINUTE]
        self.assertIsNone(features(candles, NOW, "BULLISH"))

    def test_episode_groups_same_side_even_after_intervening_flip(self):
        def row(i, side):
            return dict(day="2026-12-01",ticker="ABC",direction=side,cutoff=(NOW+i*MINUTE).isoformat())
        self.assertEqual(episode_numbers([row(0,"BULLISH"),row(5,"BEARISH"),
                         row(15,"BULLISH"),row(16,"BULLISH")]), [1,1,2,1])

    def test_confirmation_respects_chase_gate_and_opposite_stop(self):
        candles = {NOW+(i-8)*MINUTE: bar(p) for i,p in enumerate((100,100,100,100,100,100,101,102,103,104))}
        event = dict(cutoff=NOW.isoformat(),direction="BULLISH")
        med = dict(direction="BULLISH",score=80,reason="chase_med",chase="MED",eligible=False)
        low = dict(med,reason="qualified",chase="LOW",eligible=True)
        scans = {NOW:med,NOW+MINUTE:low}
        self.assertEqual(first_confirmation(event,candles,scans,NOW+MINUTE), (med,None))
        self.assertEqual(first_confirmation(event,candles,scans,NOW+2*MINUTE), (med,low))
