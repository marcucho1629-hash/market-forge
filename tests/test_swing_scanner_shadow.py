"""Swing Scanner Shadow strict, independent candidate diagnostics."""
import json,math,tempfile,unittest
from pathlib import Path
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
from scanner.store import Store
from scanner import swing_scanner_shadow as s

DAY="2026-11-11"
CLOSE=datetime(2026,11,11,21,0,tzinfo=timezone.utc)
NOW=CLOSE+timedelta(minutes=25)


class Preclose(unittest.TestCase):
    def test_cron_covers_exchange_preclose_including_daylight_saving_early_close(self):
        config = json.loads((Path(__file__).resolve().parents[1]/"vercel.json").read_text())
        schedules = [entry["schedule"] for entry in config["crons"]
                     if entry["path"] == "/scanner/swing-preclose/worker"]
        self.assertEqual(len(schedules), 1)
        minute_range, hours, month_day, month, weekdays = schedules[0].split()
        first, last = map(int, minute_range.split("-"))
        self.assertEqual((month_day, month, weekdays), ("*", "*", "1-5"))
        for day, utc_hour in (("2025-07-03", 16), ("2026-11-27", 17),
                              ("2026-07-07", 19), ("2026-12-01", 20)):
            with self.subTest(day=day):
                cutoff = s.dt(s.schedule(day)["close"]) - timedelta(minutes=5)
                self.assertEqual((cutoff.hour, cutoff.minute), (utc_hour, 55))
                self.assertIn(cutoff.hour, map(int, hours.split(",")))
                self.assertLessEqual(first, cutoff.minute)
                self.assertGreaterEqual(last, cutoff.minute)

    def test_preclose_horizons_are_ranked_independently_and_never_force_filled(self):
        names=[f"T{i}" for i in range(7)]
        def assess(symbol, daily, hourly, spy, day, closed, horizon, side, **kwargs):
            self.assertEqual(kwargs["score_floor"],80)
            eligible=(side=="BEARISH" and
                      (horizon=="5-10" or (horizon=="Overnight" and symbol=="T0")))
            return dict(ticker=symbol,horizon=horizon,direction=side,eligible=eligible,
                        score=80,relative_spy_5d_pct=1,chase="LOW",hourly_aligned=True,
                        reason="qualified" if eligible else "fixture_block")
        with patch.object(s,"UNIVERSE",names), patch.object(s,"study",side_effect=assess):
            report=s.rank({},DAY,CLOSE-timedelta(minutes=5),daily_day="2026-11-10",preclose=True)
        self.assertEqual([(r["horizon"],r["ticker"]) for r in report["picks"]],
                         [("Overnight","T0")]+[("5-10",name) for name in names[:5]])
        self.assertEqual(len(report["rows"]),7*3*2)

    def test_rank_excludes_current_daily_bar_and_incomplete_hour(self):
        cutoff = CLOSE-timedelta(minutes=5)
        unfinished = dict(hourly()[-1],t=(cutoff-timedelta(minutes=25)).isoformat())
        data = {"day":{"SPY":daily(),"NVDA":daily()},
                "hour":{"NVDA":hourly()+[unfinished]}}
        with patch.object(s,"UNIVERSE",["NVDA"]), patch.object(s,"study",wraps=s.study) as study:
            s.rank(data,DAY,cutoff,daily_day="2026-11-10")
        _, completed_daily, completed_hourly, *_ = study.call_args.args
        self.assertEqual(completed_daily[-1]["_day"],"2026-11-10")
        self.assertEqual(len(completed_hourly),12)

    def test_calendar_dispatch_and_isolated_outbox(self):
        for day, close_hour in (("2026-11-30", 21), ("2026-11-27", 18),
                                ("2026-07-07", 20)):
            close = datetime.fromisoformat(day).replace(hour=close_hour,tzinfo=timezone.utc)
            cutoff = close-timedelta(minutes=5)
            finding = dict(picks=[dict(ticker="NVDA",horizon="2-5",direction="BULLISH",
                score=85,price=100,chase="LOW",relative_spy_5d_pct=1)],
                reason_counts={},coverage={str(i):dict(daily=60,hourly=9) for i in range(50)})
            with self.subTest(day=day), tempfile.TemporaryDirectory() as tmp:
                store = Store(tmp+"/preclose.sqlite")
                sends = []
                with patch.object(s,"history",return_value={}) as history, patch.object(
                        s,"rank",return_value=finding) as rank, patch.object(s,"utc",return_value=cutoff):
                    self.assertEqual(s.preclose_worker(store,sends.append,cutoff-timedelta(minutes=1))["status"],
                                     "outside_preclose_window")
                    self.assertEqual(s.preclose_worker(store,sends.append,cutoff)["delivery"],["sent"])
                    self.assertEqual(s.preclose_worker(store,sends.append,cutoff)["status"],"already_recorded")
                    history.assert_called_once_with(cutoff,preclose=True)
                    self.assertLess(rank.call_args.kwargs["daily_day"],day)
                self.assertEqual(len(sends),1)
                with store.transaction() as tx:
                    self.assertIsNone(tx.get(s.PREFIX+day+":report"))

    def test_preview_replay_receipt_keeps_cutoff_and_observation_separate(self):
        day = "2026-11-30"
        cutoff = datetime.fromisoformat(day).replace(hour=20, minute=55, tzinfo=timezone.utc)
        observed = cutoff + timedelta(days=1)
        result = dict(picks=[dict(ticker="NVDA", horizon="2-5", direction="BULLISH", price=100,
                                 intelligence={"plan": {"target_1": 110}})],
                      reason_counts={"fixture_rejected": 2},
                      coverage={str(i): dict(daily=60, hourly=9) for i in range(50)})
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp+"/preview.sqlite")
            with patch.dict("os.environ", VERCEL_ENV="preview"), patch.object(
                s, "history", return_value={}
            ), patch.object(s, "rank", return_value=result), patch.object(s, "utc", return_value=observed):
                self.assertEqual(s.preclose_worker(store, None, cutoff, replay=True)["status"], "recorded")
                self.assertEqual(s.preclose_worker(store, None, cutoff, replay=True)["status"], "already_recorded")
            with store.transaction() as tx:
                row, = tx.events("preview-decisions:" + day)
                self.assertEqual(tx.execute("SELECT count(*) FROM mf_outbox").fetchone(), (0,))
            self.assertEqual((row["mode"], row["observed_at"], row["bar_cutoff"]),
                             ("replay", observed.isoformat(), cutoff.isoformat()))
            self.assertEqual(row["candidates"][0]["plan"]["target_1"], 110)

def daily(symbol="NVDA",side=1,count=90,day=DAY):
    # Main trend with actual countertrend bars to keep RSI out of exhaustion.
    rows=[]
    base=100.
    for i in range(count):
        if i:
            base+=side*([.6,-.35,.25][i%3])
        price=base
        timestamp=(datetime(2026,7,1,4,tzinfo=timezone.utc)+timedelta(days=i))
        rows.append({"t":timestamp.isoformat(),"o":price-.1,"h":price+1.4,
                    "l":price-1.4,"c":price,"v":25000,"vw":price,"n":120})
    # Force dates unique and last day at midnight ET. Other preceding dates
    # need not be market sessions for this pure ranking regression.
    first=datetime(2026,8,14,4,tzinfo=timezone.utc)
    for i,r in enumerate(rows):
        r["t"]=(first+timedelta(days=i)).isoformat()
    # Since count=90 exceeds the DAY range, just anchor last day and unique
    # dates by deriving from its ET midnight back through calendar days.
    last=datetime(2026,11,11,5,tzinfo=timezone.utc)
    for i,r in enumerate(rows):
        r["t"]=(last-timedelta(days=count-1-i)).isoformat()
    return rows

def hourly(symbol="NVDA",side=1,day=DAY):
    rows=[]
    for i in range(12):
        if i<6:
            t=datetime(2026,11,10,14,30,tzinfo=timezone.utc)+timedelta(hours=i)
        else:
            t=datetime(2026,11,11,14,30,tzinfo=timezone.utc)+timedelta(hours=i-6)
        p=110+side*i*.22
        rows.append({"t":t.isoformat(),"o":p-.05,
                    "h":p+1.,"l":p-1.,"c":p,
                    "v":20000,"vw":p,"n":100})
    return rows

class Validate(unittest.TestCase):
    def test_valid_bars_cleaned_and_future_excluded(self):
        r=daily()
        self.assertEqual(len(s.clean(r,DAY,"day",CLOSE)),90)
        r.append({**r[-1],"t":"2026-11-12T05:00:00+00:00"})
        self.assertEqual(len(s.clean(r,DAY,"day",CLOSE)),90)
        r2=daily();r2.append(dict(r2[-1],c=r2[-1]["c"]+0.5))
        self.assertEqual(s.clean(r2,DAY,"day",CLOSE),[])
    def test_h1_ignores_premarket(self):
        r=hourly()
        bad={**r[-1],"t":"2026-11-11T13:00:00+00:00"}
        data=s.clean(r+[bad],DAY,"hour",CLOSE)
        self.assertEqual(len(data),12)
        self.assertEqual(sum(x["_day"]==DAY for x in data),6)
    def test_two_horizons_are_independent_and_nonforced(self):
        d=s.clean(daily(),DAY,"day",CLOSE)
        h=s.clean(hourly(),DAY,"hour",CLOSE)
        spy=s.clean(daily("SPY"),DAY,"day",CLOSE)
        r=s.study("NVDA",d,h,spy,DAY,CLOSE,"2-3","BULLISH")
        self.assertEqual(r["reason"],"qualified")
        self.assertTrue(r["eligible"])
        self.assertGreaterEqual(r["score"],s.LIMITS["2-3"])
        longer=s.study("NVDA",d,h,spy,DAY,CLOSE,"5-10","BULLISH")
        self.assertTrue(longer["eligible"])
        bearish=s.study("NVDA",d,h,spy,DAY,CLOSE,"2-3","BEARISH")
        self.assertEqual(bearish["reason"],"daily_trend_conflict")
    def test_chase_blocks_high_quality_daily(self):
        data=daily()
        for r in data[-8:]:
            r["c"]+=20
            r["h"]+=22
            r["o"]+=20
            r["l"]+=18
        d=s.clean(data,DAY,"day",CLOSE)
        h=s.clean(hourly(),DAY,"hour",CLOSE)
        result=s.study("NVDA",d,h,d,DAY,CLOSE,"2-3","BULLISH")
        self.assertFalse(result["eligible"])
        self.assertIn(result["reason"],("rsi_overextended","late_chase"))
    def test_missing_day_is_not_stale_candidate(self):
        d=s.clean(daily()[:-1],DAY,"day",CLOSE)
        h=s.clean(hourly(),DAY,"hour",CLOSE)
        r=s.study("NVDA",d,h,d,DAY,CLOSE,"2-3","BULLISH")
        self.assertEqual(r["reason"],"daily_missing_or_stale")
    def test_ranking_no_forced_list(self):
        data={"day":{"SPY":daily("SPY"),"NVDA":daily(),"TSLA":[]},"hour":{
               "SPY":hourly("SPY"),"NVDA":hourly(),"TSLA":[]}}
        with patch.object(s,"UNIVERSE",["SPY","NVDA","TSLA"]):
            result=s.rank(data,DAY,CLOSE)
        self.assertGreaterEqual(len(result["picks"]),1)
        self.assertLess(len(result["picks"]),20)
        self.assertNotIn("TSLA",{x["ticker"] for x in result["picks"]})
        self.assertEqual(len(result["rows"]),8) # SPY excluded, 2 tickers x 4 combinations
        self.assertTrue(result["reason_counts"]["daily_missing_or_stale"]>=4)
    def test_dst_exact_and_no_orders(self):
        self.assertTrue(s.scheduled(NOW))
        summer=datetime(2026,7,10,20,25,tzinfo=timezone.utc)
        self.assertTrue(s.scheduled(summer))
        self.assertFalse(s.scheduled(NOW-timedelta(minutes=20)))
        self.assertFalse(s.scheduled(NOW+timedelta(hours=1)))
    def test_worker_idempotent_and_research_only(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db=Store(tmp.name+"/swing.sqlite3")
        sent=[]
        fake={"status":"ready","day":DAY,"asof":NOW.isoformat(),"feed":"IEX",
             "mode":"SWING_RESEARCH_WATCH_ONLY","picks":[],
             "reason_counts":{"daily_trend_conflict":50},
             "universe_count":100,
             "coverage":{str(k):{"daily":65,"hourly":12} for k in range(100)},
             "bigdata_calls":0,"orders":0}
        with patch.object(s,"completed_session",return_value=(DAY,CLOSE)),patch.object(s,"analyze",return_value=fake):
            first=s.worker(db,sent.append,NOW)
            second=s.worker(db,sent.append,NOW+timedelta(minutes=1))
        self.assertEqual(first["status"],"recorded")
        self.assertEqual(first["selected"],0)
        self.assertEqual(first["delivery"],["sent"])
        self.assertFalse(second["created"])
        self.assertEqual(len(sent),1)
        self.assertIn("진입 신호 아님",sent[0])
        self.assertNotIn("MC",sent[0])
        with db.transaction() as tx:
            self.assertEqual(tx.get(s.PREFIX+DAY+":report")["orders"],0)

class ProviderFailureAudit(unittest.TestCase):
    def test_alpaca_errors_are_sanitized_before_reporting(self):
        from scanner.free_iex import DataError
        self.assertEqual(s.safe_error(DataError("alpaca_http_429")),"alpaca_http_429")
        self.assertEqual(s.safe_error(DataError("secret=foo")),"alpaca_data_error")
        self.assertEqual(s.safe_error(ValueError("secret=foo")),"unexpected_ValueError")
    def test_large_paged_batches_split_without_dropping_symbols(self):
        # Alpaca may exhaust the page-token cap for a large multi-symbol
        # history. Only retry that exact error with a smaller symbol group.
        from scanner.free_iex import DataError
        symbols=["X"+str(i) for i in range(20)]
        calls=[]
        def provider(group,frame,start,end):
            calls.append((tuple(group),frame,start,end))
            if len(group)>8:raise DataError("pagination_incomplete")
            return {sym:[] for sym in group}
        with patch.object(s,"UNIVERSE",symbols),patch.object(s,"fetch",side_effect=provider):
            got=s.history(CLOSE)
        self.assertEqual(set(got["day"]),set(symbols+["SPY"]))
        self.assertEqual(set(got["hour"]),set(symbols+["SPY"]))
        self.assertGreater(len(calls),2)
        self.assertEqual({f for _,f,_,_ in calls},{"1Day","1Hour"})
        self.assertTrue(all(len(data)==0 for data in got["day"].values()))

    def test_split_leaf_error_fails_closed_instead_of_using_partial_history(self):
        from scanner.free_iex import DataError
        symbols=["X"+str(i) for i in range(20)]
        def provider(group,frame,start,end):
            if len(group)>8:raise DataError("pagination_incomplete")
            if "X0" in group:raise DataError("alpaca_http_429")
            return {sym:[] for sym in group}
        with patch.object(s,"UNIVERSE",symbols),patch.object(s,"fetch",side_effect=provider):
            with self.assertRaises(s.ProviderBatchFailure) as ctx:
                s.history(CLOSE)
        self.assertGreater(ctx.exception.count,0)
        self.assertIn("alpaca_http_429",ctx.exception.causes)

    def test_batch_failure_is_not_reported_as_no_swing_candidates(self):
        from scanner.free_iex import DataError
        with patch.object(s,"UNIVERSE",["NVDA"]),patch.object(
            s,"fetch",side_effect=DataError("alpaca_http_429")):
            with self.assertRaises(s.ProviderBatchFailure) as caught:
                s.history(CLOSE)
        self.assertEqual(caught.exception.count,2)
        self.assertEqual(caught.exception.causes,{"alpaca_http_429":2})
    def test_worker_retries_after_transient_provider_failure(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db=Store(tmp.name+"/swing.sqlite3")
        sent=[]
        fake=dict(status="ready",day=DAY,asof=NOW.isoformat(),
                  picks=[],coverage={str(i):dict(daily=70,hourly=12) for i in range(60)},
                  reason_counts={},orders=0,bigdata_calls=0)
        with patch.object(s,"completed_session",return_value=(DAY,CLOSE)),patch.object(
            s,"analyze",side_effect=[s.ProviderBatchFailure(["alpaca_http_429"]),fake]):
            failed=s.worker(db,sent.append,NOW)
            recovered=s.worker(db,sent.append,NOW+timedelta(minutes=7))
        self.assertEqual(failed["status"],"provider_batch_failed")
        self.assertEqual(failed["causes"],{"alpaca_http_429":1})
        self.assertEqual(recovered["status"],"recorded")
        self.assertEqual(recovered["delivery"],["sent"])
        self.assertEqual(len(sent),1)
        with db.transaction() as tx:
            self.assertEqual(tx.get(s.PREFIX+DAY+":last_error")["status"],"recovered_or_ok")
    def test_hourly_missing_does_not_fabricate_no_candidates(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db=Store(tmp.name+"/swing.sqlite3")
        fake=dict(status="ready",day=DAY,asof=NOW.isoformat(),
                  picks=[],coverage={str(i):dict(daily=70,hourly=0) for i in range(60)})
        with patch.object(s,"completed_session",return_value=(DAY,CLOSE)),patch.object(
            s,"analyze",return_value=fake):
            result=s.worker(db,lambda *_:None,NOW)
        self.assertEqual(result["status"],"hourly_coverage_insufficient")
        with db.transaction() as tx:
            self.assertIsNone(tx.get(s.PREFIX+DAY+":report"))

if __name__=="__main__":unittest.main()
