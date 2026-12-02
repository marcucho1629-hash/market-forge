import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from scanner import catalyst_watch, technical_shadow
from scanner.early_schedule_shadow import direction_candidates
from scanner.store import Store


OPEN = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
CUTOFF = OPEN + timedelta(minutes=39)


def candles(cutoff, closes, *, spread=.15):
    rows = []
    for i, close in enumerate(closes):
        start = closes[i-1] if i else close
        rows.append(dict(t=(cutoff-timedelta(minutes=len(closes)-i)).isoformat(), o=start,
                         h=max(start, close)+spread, l=min(start, close)-spread, c=close,
                         v=10000, n=10, vw=(start+close)/2))
    return rows


class TechnicalShadowTest(unittest.TestCase):
    def test_individual_chop_veto_overrides_score_and_market_context(self):
        bars = candles(CUTOFF, [100]*6+[100.15, 100.30, 100.49], spread=.05)
        for bar in bars[:6]:
            bar["h"], bar["l"] = 100.15, 99.85
        ready = dict(quality="READY", reason="qualified", direction="BULLISH")
        trend = technical_shadow.assess("PLTR", bars, [], OPEN, CUTOFF, ready)
        self.assertGreaterEqual(trend["score"], 70)
        self.assertTrue(trend["eligible"])
        junk = technical_shadow.assess("NVDA", bars, [], OPEN, CUTOFF,
                                        dict(ready, choppy=True, reason="choppy_chart"))
        self.assertEqual(junk["score"], trend["score"])
        self.assertEqual(junk["reason"], "choppy_chart")
        self.assertFalse(junk["eligible"])
        future = candles(CUTOFF+timedelta(minutes=1), [1000])
        self.assertEqual(technical_shadow.assess("PLTR", bars+future, [], OPEN, CUTOFF, ready),
                         trend)

    def test_reversal_keeps_side_specific_state_and_requires_eligible_opposite(self):
        for initial, target, price in (("BULLISH", "BEARISH", 99), ("BEARISH", "BULLISH", 101)):
            previous = dict(side=initial)
            for i, phase in enumerate(("EARLY_WARNING", "FLIP_DETECTION", None, "MOMENTUM_IGNITION")):
                row = dict(cutoff=(CUTOFF+timedelta(minutes=i)).isoformat(), ticker="T",
                           direction=target, price=price, baseline=100, atr=1,
                           eligible=i==3)
                previous, event = technical_shadow.reversal(row, previous)
                self.assertEqual(event["phase"] if event else None, phase)
                if event:
                    self.assertEqual(event["opposing_momentum"], i==3)
            self.assertEqual(previous["side"], target)

    def test_0733_directional_delivery_limit_without_choppy_gate(self):
        rows = [dict(ticker=f"{side}{i}", side=side, state="EARLY_MOMENTUM_PRELIM",
                     price=10, session_pct=.2, iex_notional=100_000+i, choppy=True)
                for side in ("BULLISH", "BEARISH") for i in range(8)]
        picks = direction_candidates("MOMENTUM_0733", rows, {})
        self.assertEqual([p["ticker"] for p in picks],
                         [f"{side}{i}" for side in ("BULLISH","BEARISH") for i in range(7,2,-1)])
        self.assertEqual(len(direction_candidates("MOMENTUM_0733", rows, {}, momentum_per_side=2)),4)


class CatalystWatchTest(unittest.TestCase):
    def test_strong_recent_evidence_only_and_canonical_event_dedup(self):
        now = OPEN.replace(hour=12)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp+"/test.db")
            with store.transaction() as tx:
                for ticker, event, score, age, delay in (
                    ("PLTR", "event-a", 90, 5, 0),
                    ("NVDA", "event-a", 85, 5, 0),
                    ("SPY", "event-b", 79, 5, 0),
                    ("AMD", "event-c", 95, 181, 0),
                    ("GOOG", "event-d", 95, 5, 30),
                ):
                    seen = (now-timedelta(minutes=age)).isoformat()
                    tx.put(f"quality-evidence:{ticker}:LONG:catalyst", dict(
                        source="Bigdata.com", event_id=event, score=score, published_at=seen,
                        first_seen_at=seen, known_at=(now+timedelta(minutes=delay)).isoformat(),
                        rationale="Reviewed evidence"))
            sent = []
            out = catalyst_watch.worker(store, sent.append, now)
            self.assertEqual((out["strong"], out["new"], out["duplicates"]), (2,1,1))
            self.assertEqual(out["bigdata_api_calls"],0)
            self.assertIn("PLTR",sent[0])
            self.assertEqual(catalyst_watch.worker(store,sent.append,now)["status"],"already_scanned")
            self.assertEqual(catalyst_watch.worker(store,sent.append,now+timedelta(minutes=15))["new"],0)
            self.assertEqual(len(sent),1)

    def test_shadow_cron_starts_only_at_0530_and_honors_early_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp+"/test.db")
            day = "2026-11-27"
            before = datetime.fromisoformat(day+"T12:15:00+00:00")
            at_close = datetime.fromisoformat(day+"T18:00:00+00:00")
            self.assertEqual(catalyst_watch.worker(store,None,before)["status"],"outside_catalyst_window")
            self.assertEqual(catalyst_watch.worker(store,None,at_close)["status"],"reviewed_evidence_scan")
            self.assertEqual(catalyst_watch.worker(store,None,at_close+timedelta(minutes=15))["status"],
                             "outside_catalyst_window")


if __name__ == "__main__":
    unittest.main()
