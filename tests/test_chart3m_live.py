import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from scanner.chart3m import runtime as r
from scanner.chart3m.web import install
from scanner.store import Store

UTC=timezone.utc
DAY="2026-12-29"
OPEN=datetime(2026,12,29,14,30,tzinfo=UTC)
START=OPEN-timedelta(hours=2)
SCHEDULE={"date":DAY,"is_open":True,"open":OPEN.isoformat(),"close":(OPEN+timedelta(hours=6,minutes=30)).isoformat()}
BANK=1; TICKER="NVDA"
def ms(t):return int(t.timestamp()*1000)
def row(t, *, ticker=TICKER, mask=0, state=2, new=0, any_entry=0, flags=None, price=100):
    if flags is None:flags=1|2|4|8|256|(64 if t<=OPEN else 128)
    return {"ticker":ticker,"feed":"BATS:"+ticker,"end_ms":ms(t),"price":price,"mask":mask,"state":state,"new":new,"flags":flags,"any_entry":any_entry}
def payload(t,rows=(),bank=BANK):
    return {"source":r.VERSION,"schema":1,"bank":bank,"cutoff_ms":ms(t),"emitted_ms":ms(t+timedelta(seconds=1)),"rows":list(rows)}

class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(str(Path(self.tmp.name)/"test.db"))
    def tearDown(self):self.tmp.cleanup()
    def send(self,t,rows=(),bank=BANK,delay=2):
        now=t+timedelta(seconds=delay)
        return r.ingest(self.store,payload(t,rows,bank),now,SCHEDULE,accepted_clock=lambda:now)
    def series(self, *, missing=None, origin=OPEN, side=1, invalid_at=None, delay_at=None):
        for i in range(1,46):
            t=START+timedelta(minutes=3*i)
            if t==missing:continue
            kw={"state":2*side}
            if t==origin:kw.update(mask=1 if side==1 else 2,new=side,any_entry=side)
            if t==invalid_at:kw.update(mask=256,state=0)
            self.send(t,[row(t,**kw)],delay=60 if t==delay_at else 2)
    def assess(self,t,side="BULLISH",**kwargs):
        with self.store.transaction() as tx:return r.assess(tx,TICKER,side,t,SCHEDULE,**kwargs)
    def test_universe(self):
        self.assertEqual(len(r.BANKS),16)
        self.assertEqual(len(set(sum((list(b) for b in r.BANKS),[]))),152)
    def test_receipt_duplicate_and_conflict(self):
        t=OPEN+timedelta(minutes=3)
        self.assertEqual(self.send(t,[row(t)])["accepted"],1)
        self.assertEqual(self.send(t,[row(t)])["duplicate"],1)
        self.assertEqual(self.send(t,[row(t,price=101)])["conflict"],1)
        with self.store.transaction() as tx:
            saved=tx.get(r.row_key(DAY,TICKER,int(t.timestamp())))
            self.assertEqual(saved["row"]["price"],100)
            self.assertIn("conflict_at",saved)
            self.assertEqual(tx.execute("SELECT COUNT(*) FROM mf_outbox").fetchone()[0],0)
    def test_heartbeat_partial_then_complete(self):
        t=OPEN
        self.assertEqual(self.send(t)["covered"],0)
        self.assertEqual(self.send(t,[row(t)])["covered"],1)
        self.assertEqual(self.send(t,[row(t,ticker="SPY")])["covered"],2)
    def test_wrong_bank(self):
        with self.assertRaises(ValueError):self.send(OPEN,[row(OPEN,ticker="PLTR")])
    def test_wrong_feed(self):
        p=row(OPEN);p["feed"]="NASDAQ:NVDA"
        with self.assertRaises(ValueError):self.send(OPEN,[p])
    def test_stale_bar(self):
        p=row(OPEN-timedelta(minutes=3))
        with self.assertRaises(ValueError):self.send(OPEN,[p])
    def test_late_receipt(self):
        with self.assertRaises(ValueError):self.send(OPEN,[row(OPEN)],delay=76)
    def test_late_accepted(self):
        with self.assertRaises(ValueError):r.ingest(self.store,payload(OPEN,[row(OPEN)]),OPEN+timedelta(seconds=2),SCHEDULE,accepted_clock=lambda:OPEN+timedelta(seconds=76))
    def test_future_emission(self):
        p=payload(OPEN,[row(OPEN)]);p["emitted_ms"]=ms(OPEN+timedelta(seconds=20))
        with self.assertRaises(ValueError):r.normalize(p,OPEN+timedelta(seconds=2),SCHEDULE)
    def test_boolean_mask(self):
        with self.assertRaises(ValueError):self.send(OPEN,[row(OPEN,mask=True)])
    def test_nan_price(self):
        with self.assertRaises(ValueError):self.send(OPEN,[row(OPEN,price=float("nan"))])
    def test_closed_market(self):
        with self.assertRaises(ValueError):r.normalize(payload(OPEN),OPEN+timedelta(seconds=2),{"date":DAY,"is_open":False})
    def test_early_close(self):
        s=dict(SCHEDULE,close=(OPEN+timedelta(minutes=2)).isoformat())
        t=OPEN+timedelta(minutes=3)
        with self.assertRaises(ValueError):r.normalize(payload(t),t+timedelta(seconds=2),s)
    def test_match(self):
        self.series()
        a=self.assess(OPEN+timedelta(minutes=3,seconds=12))
        self.assertEqual(a["status"],"MATCH")
        self.assertEqual(a["coverage"],41)
        self.assertEqual(a["chart_label"],"MC")
    def test_match_short(self):
        self.series(side=-1)
        self.assertEqual(self.assess(OPEN+timedelta(minutes=3,seconds=12),"BEARISH")["status"],"MATCH")
    def test_opposite(self):
        self.series()
        self.assertEqual(self.assess(OPEN+timedelta(minutes=3,seconds=12),"BEARISH")["reason"],"opposite_chart_direction")
    def test_gap(self):
        self.series(missing=START+timedelta(minutes=3))
        self.assertEqual(self.assess(OPEN+timedelta(minutes=3,seconds=12))["status"],"UNKNOWN")
    def test_late_at_decision(self):
        t=OPEN+timedelta(minutes=3)
        self.series(delay_at=t)
        self.assertEqual(self.assess(t+timedelta(seconds=12))["reason"],"missing_or_late_receipt")
        self.assertEqual(self.assess(t+timedelta(seconds=65))["status"],"MATCH")
    def test_exit(self):
        self.series(invalid_at=OPEN+timedelta(minutes=3))
        self.assertEqual(self.assess(OPEN+timedelta(minutes=3,seconds=12))["reason"],"no_active_MC_MP")
    def test_strict_expiry_carry_is_distinct(self):
        self.series(origin=OPEN-timedelta(minutes=15))
        t=OPEN+timedelta(minutes=3,seconds=12)
        self.assertEqual(self.assess(t)["reason"],"stale_origin")
        self.assertEqual(self.assess(t,carry=True)["status"],"MATCH")
    def test_conflict_asof(self):
        self.series()
        t=OPEN+timedelta(minutes=3)
        self.send(t,[row(t,price=102)],delay=20)
        self.assertEqual(self.assess(t+timedelta(seconds=12))["status"],"MATCH")
        self.assertEqual(self.assess(t+timedelta(seconds=25))["reason"],"conflicting_duplicate")
    def test_classifier_premarket_and_rth(self):
        self.assertEqual(r.classify(row(OPEN),True)[0],"HOLD")
        self.assertEqual(r.classify(row(OPEN),False)[0],"UNKNOWN")
    def test_raw_label_without_state_transition(self):
        self.assertEqual(r.classify(row(OPEN,mask=1),True)[0],"CLEAR")
    def test_same_direction_colabel_matches_fix2(self):
        self.assertEqual(r.classify(row(OPEN,mask=17,new=1,any_entry=1),True)[0],"ENTRY")
    def test_cp_not_momentum(self):
        self.assertEqual(r.classify(row(OPEN,mask=16,new=0,any_entry=1),True)[0],"CLEAR")
    def test_exit_and_crash(self):
        for mask in (4,8,256,512,1024):
            self.assertEqual(r.classify(row(OPEN,mask=mask),True)[0],"CLEAR")
    def test_conflicting_label(self):
        self.assertEqual(r.classify(row(OPEN,mask=3,new=1,any_entry=1),True)[0],"CLEAR")
    def test_scanner_compare_immutable_no_outbox(self):
        self.series()
        decision=OPEN+timedelta(minutes=3,seconds=12)
        entry={"stage":"MOMENTUM_0733","day":DAY,"feed":"IEX","cutoff":(OPEN+timedelta(minutes=3)).isoformat(),"observed_at":decision.isoformat(),"rows":[{"ticker":TICKER,"side":"BULLISH","price":100}],"live_candidates":[]}
        result=r.compare_stage(self.store,entry,SCHEDULE,lambda s,rows,p:rows)
        self.assertEqual(result["selected"][0]["ticker"],TICKER)
        self.assertFalse(result["telegram_sent"])
        entry["rows"]=[]
        self.assertEqual(result,r.compare_stage(self.store,entry,SCHEDULE,lambda s,rows,p:rows))
        with self.store.transaction() as tx:self.assertEqual(tx.execute("SELECT COUNT(*) FROM mf_outbox").fetchone()[0],0)
    def test_caps(self):
        with patch.object(r,"assess",return_value={"status":"MATCH"}):
            for stage,cap in r.CAPS.items():
                t=OPEN+timedelta(minutes=r.STAGE_MINUTES[stage])
                rows=[{"ticker":"test"+str(i),"side":"BULLISH" if i%2 else "BEARISH","price":100} for i in range(20)]
                result=r.compare_stage(self.store,{"stage":stage,"day":DAY,"feed":"IEX","cutoff":t.isoformat(),"observed_at":(t+timedelta(seconds=12)).isoformat(),"rows":rows},SCHEDULE,lambda s,x,p:x)
                self.assertEqual(len(result["selected"]),cap)
    def test_http_disabled_bad_key_good_key(self):
        app=FastAPI();now=OPEN+timedelta(seconds=2)
        def auth():raise HTTPException(401)
        install(app,lambda:self.store,auth,lambda:now,session=lambda now:SCHEDULE)
        client=TestClient(app);p=payload(OPEN,[row(OPEN)])
        with patch.dict(os.environ,{"MF3M_RECEIVER_ENABLED":"0","MF3M_WEBHOOK_SECRET":"a"*32}):
            self.assertEqual(client.post("/webhook/chart3m-live",json=p).status_code,404)
        with patch.dict(os.environ,{"MF3M_RECEIVER_ENABLED":"1","MF3M_WEBHOOK_SECRET":"a"*32}):
            self.assertEqual(client.post("/webhook/chart3m-live",json={**p,"secret":"bad"}).status_code,401)
            res=client.post("/webhook/chart3m-live",json={**p,"secret":"a"*32})
            self.assertEqual(res.status_code,200)
            self.assertNotIn("secret",res.text)
            self.assertEqual(client.get("/scanner/chart3m-live/status").status_code,401)
    def test_body_limit(self):
        app=FastAPI();install(app,lambda:self.store,lambda:None,lambda:OPEN+timedelta(seconds=2),session=lambda n:SCHEDULE)
        with patch.dict(os.environ,{"MF3M_RECEIVER_ENABLED":"1","MF3M_WEBHOOK_SECRET":"a"*32}):
            self.assertEqual(TestClient(app).post("/webhook/chart3m-live",content=b"x"*17000).status_code,413)

if __name__=="__main__":unittest.main()
