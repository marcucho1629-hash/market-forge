"""Durable, fail-closed reception; no Telegram, provider calls, or orders."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import math
import os

VERSION = "MF_V1331X_PRE3M_LIVE_1"
BANKS = tuple(tuple(b) for b in json.loads(Path(__file__).with_name("universe.json").read_text())["banks"])
DENVER = ZoneInfo("America/Denver")
STEP = 180
MAX_DELAY = 75
CAPS = {"MOMENTUM_0733": 6, "POSSIBLE_FLIP_0735": 4, "CONFIRM_0740": 4, "EARLY_150_0745": 0}
PREFIX = "chart3m-live:"
STAGE_MINUTES = {"MOMENTUM_0733":3, "POSSIBLE_FLIP_0735":5, "CONFIRM_0740":10, "EARLY_150_0745":15}

def enabled():
    return os.getenv("MF3M_RECEIVER_ENABLED") == "1"

def clock():
    return datetime.now(timezone.utc)

def aware(value):
    if not isinstance(value, datetime):
        if not isinstance(value, str): raise ValueError("invalid timestamp")
        value = datetime.fromisoformat(value)
    if value.tzinfo is None or value.utcoffset() is None: raise ValueError("naive timestamp")
    return value.astimezone(timezone.utc)

def millis(value):
    if type(value) is not int or not 0 < value < 4102444800000: raise ValueError("invalid epoch ms")
    return datetime.fromtimestamp(value / 1000, timezone.utc)

def utc_second(value):
    return int(aware(value).timestamp())

def session_bounds(schedule):
    if not schedule.get("is_open"): raise ValueError("closed market")
    opened, closed = aware(schedule["open"]), aware(schedule["close"])
    start = datetime.combine(opened.astimezone(DENVER).date(), datetime.min.time(), DENVER).replace(hour=5,minute=30)
    if not start < opened < closed or opened.astimezone(DENVER).date().isoformat()!=schedule["date"]:
        raise ValueError("bad exchange session")
    return start.astimezone(timezone.utc), opened, closed

def valid_int(value, domain):
    if type(value) is not int or value not in domain: raise ValueError("invalid numeric flag")
    return value

def normalize(data, received, schedule):
    received=aware(received)
    if not isinstance(data,dict) or set(data)!={"source","schema","bank","cutoff_ms","emitted_ms","rows"}:
        raise ValueError("bad envelope")
    if data["source"]!=VERSION or type(data["schema"]) is not int or data["schema"]!=1:
        raise ValueError("bad version")
    bank=valid_int(data["bank"],range(1,len(BANKS)+1))
    cutoff, emitted=millis(data["cutoff_ms"]),millis(data["emitted_ms"])
    start,opened,closed=session_bounds(schedule)
    # Only the studied opening window; holiday, early close and date checked by calendar.
    if not start < cutoff <= min(opened+timedelta(minutes=18),closed) or data["cutoff_ms"]%180000:
        raise ValueError("outside completed three-minute window")
    if received.astimezone(DENVER).date().isoformat()!=schedule["date"]:
        raise ValueError("wrong session")
    if not cutoff<=emitted<=received+timedelta(seconds=2) or not 0<=(received-cutoff).total_seconds()<=MAX_DELAY:
        raise ValueError("stale or future receipt")
    rows=data["rows"]
    if not isinstance(rows,list) or len(rows)>len(BANKS[bank-1]): raise ValueError("bad bank size")
    result=[]; seen=set()
    for row in rows:
        if not isinstance(row,dict) or set(row)!={"ticker","feed","end_ms","price","mask","state","new","flags","any_entry"}:
            raise ValueError("bad row")
        ticker=row["ticker"]
        if type(ticker) is not str or ticker not in BANKS[bank-1] or ticker in seen or row["feed"]!="BATS:"+ticker:
            raise ValueError("wrong bank or source feed")
        seen.add(ticker)
        if type(row["end_ms"]) is not int or row["end_ms"]!=data["cutoff_ms"]:
            raise ValueError("stale/future source bar")
        price=row["price"]
        if type(price) not in (int,float) or not math.isfinite(price) or not 0<price<=1e7:
            raise ValueError("bad price")
        for key,domain in [("mask",range(2048)),("state",(-2,-1,0,1,2)),("new",(-1,0,1)),("flags",range(1024)),("any_entry",(-1,0,1))]:
            valid_int(row[key],domain)
        result.append(dict(row))
    return bank, utc_second(cutoff), emitted, result

def row_key(day,ticker,cutoff): return f"{PREFIX}bar:{day}:{ticker}:{cutoff}"
def bank_key(day,bank,cutoff): return f"{PREFIX}bank:{day}:{bank}:{cutoff}"

def ingest(store,data,received,schedule, *, accepted_clock=clock):
    received=aware(received)
    bank,cutoff,emitted,rows=normalize(data,received,schedule)
    day=schedule["date"]
    new=duplicate=conflict=0
    with store.transaction() as tx:
        accepted=aware(accepted_clock())
        if accepted<received: raise ValueError("invalid server clock")
        # A lock/cold start cannot turn a late processing attempt into a timely receipt.
        if accepted.timestamp()-cutoff>MAX_DELAY: raise ValueError("processing deadline exceeded")
        bk=bank_key(day,bank,cutoff)
        heartbeat=tx.get(bk,{"first_received_at":received.isoformat(),"tickers":[]})
        known=set(heartbeat["tickers"])
        for row in rows:
            k=row_key(day,row["ticker"],cutoff)
            previous=tx.get(k)
            if previous is None:
                tx.put(k,{"row":row,"received_at":received.isoformat(),"accepted_at":accepted.isoformat(),
                          "emitted_at":emitted.isoformat(),"bank":bank})
                new+=1
            elif previous["row"]==row:
                duplicate+=1
            else:
                if not previous.get("conflict_at"):
                    previous["conflict_at"]=accepted.isoformat()
                    tx.put(k,previous)
                conflict+=1
            known.add(row["ticker"])
        heartbeat["tickers"]=sorted(known)
        heartbeat["last_received_at"]=received.isoformat()
        tx.put(bk,heartbeat)
    return {"status":"recorded","mode":"receipt_only","bank":bank,"cutoff":cutoff,
            "accepted":new,"duplicate":duplicate,"conflict":conflict,"covered":len(known),
            "expected":len(BANKS[bank-1]),"telegram_sent":False,"orders":0}

def classify(row,pre):
    m,f,s,n,a=(row[k] for k in ("mask","flags","state","new","any_entry"))
    if not f&1 or not f&256 or bool(f&64)!=pre or bool(f&128)==pre or f&512:
        return "UNKNOWN",0,"warmup_or_session_unverified"
    if f&48 or m&1792: return "CLEAR",0,"exit"
    if m&12: return "CLEAR",0,"CMP_SCMP"
    side=1 if s==2 else -1 if s==-2 else 0
    up,down=bool(m&81),bool(m&162)
    if not side or not f&2 or not f&(4 if side==1 else 8):
        return "CLEAR",0,"inactive_or_unsafe"
    if (up and down) or (up and side==-1) or (down and side==1):
        return "CLEAR",0,"opposite_or_conflicting_labels"
    if n or a or m&51:
        if n==a==side and m&(1 if side==1 else 2):
            return "ENTRY",side,"MC" if side==1 else "MP"
        return "CLEAR",0,"unmatched_new_state"
    return "HOLD",side,"active_momentum"

def assess(tx,ticker,side,decision,schedule, *, carry=False):
    decision=aware(decision)
    start,opened,closed=session_bounds(schedule)
    last=utc_second(decision)//STEP*STEP
    def out(status,reason,**extra): return dict(status=status,reason=reason,cutoff=last,**extra)
    if side not in ("BULLISH","BEARISH") or not any(ticker in bank for bank in BANKS):
        return out("UNKNOWN","ticker_or_side")
    if not opened<decision<closed or decision>opened+timedelta(minutes=18):
        return out("UNKNOWN","decision_outside_window")
    origin=None; active=0; label=None; price=None
    known=0
    expected=(last-utc_second(start))//STEP
    # Frozen FIX2 A study: contiguous coverage from 05:30, no forward fill.
    # Missing bars remain UNKNOWN, even if later bars look favorable.
    records={}
    first=utc_second(start)+STEP
    # One batched SELECT per ticker, avoids dozens of serverless DB round trips.
    pattern=f"{PREFIX}bar:{schedule['date']}:{ticker}:%"
    for k,raw in tx.execute("SELECT key,value FROM mf_kv WHERE key LIKE ?",(pattern,)).fetchall():
        records[int(k.rsplit(":",1)[1])]=json.loads(raw)
    for cutoff in range(first,last+1,STEP):
        rec=records.get(cutoff)
        if not rec or aware(rec["received_at"])>decision or aware(rec["accepted_at"])>decision:
            return out("UNKNOWN","missing_or_late_receipt",first_missing=cutoff,coverage=known,expected=expected)
        if rec.get("conflict_at") and aware(rec["conflict_at"])<=decision:
            return out("UNKNOWN","conflicting_duplicate",first_missing=cutoff,coverage=known,expected=expected)
        status,direction,reason=classify(rec["row"],cutoff<=utc_second(opened))
        if status=="UNKNOWN": return out("UNKNOWN",reason,first_missing=cutoff,coverage=known,expected=expected)
        known+=1
        if status=="ENTRY": origin,active,label,price=cutoff,direction,reason,rec["row"]["price"]
        elif status=="CLEAR" or active!=direction: origin,active,label,price=None,0,None,None
    common={"coverage":known,"expected":expected}
    if origin is None:return out("BLOCK","no_active_MC_MP",**common)
    common.update(origin=origin,chart_label=label,chart_price=price)
    if active!=(1 if side=="BULLISH" else -1): return out("BLOCK","opposite_chart_direction",**common)
    age=decision.timestamp()-origin
    carry_ok=(carry and origin<=opened.timestamp()<last and age<=3600 and (decision-opened).total_seconds()<=900)
    if age>360 and not carry_ok: return out("BLOCK","stale_origin",**common)
    return out("MATCH","same_direction_active_MC_MP",**common)

def compare_stage(store,entry,schedule,pool_fn):
    """Immutable, retrospective at actual scanner observed_at; never queues or sends."""
    day=schedule["date"]
    stage=entry["stage"]
    if stage not in CAPS or entry.get("day")!=day or entry.get("feed")!="IEX":
        raise ValueError("wrong stage")
    decision=aware(entry["observed_at"])
    _,opened,_=session_bounds(schedule)
    cutoff=aware(entry["cutoff"])
    if cutoff!=opened+timedelta(minutes=STAGE_MINUTES[stage]) or not 0<=(decision-cutoff).total_seconds()<=180:
        raise ValueError("wrong scanner cutoff/late")
    key=f"{PREFIX}comparison:{day}:{stage}"
    with store.transaction() as tx:
        existing=tx.get(key)
        if existing is not None:return existing
        prev=tx.get(f"{PREFIX}selected:{day}",{})
        pool=pool_fn(stage,entry["rows"],prev)
        results=[]
        for row in pool:
            strict=assess(tx,row["ticker"],row["side"],decision,schedule)
            carry=assess(tx,row["ticker"],row["side"],decision,schedule,carry=True)
            results.append({"ticker":row["ticker"],"side":row["side"],"price":row["price"],
                            "strict":strict,"carry":carry})
        # Conservative strict lane is the proposed selection; carry is research only.
        matched=[r for r in results if r["strict"]["status"]=="MATCH"]
        if stage=="MOMENTUM_0733":
            selected=[r for side in ("BULLISH","BEARISH") for r in [p for p in matched if p["side"]==side][:3]]
        else:selected=matched[:CAPS[stage]]
        for r in selected:prev[r["ticker"]]={"side":r["side"],"stage":stage}
        tx.put(f"{PREFIX}selected:{day}",prev)
        report={"stage":stage,"day":day,"scanner_observed_at":decision.isoformat(),
                "mode":"LIVE_RECEIPT_COMPARISON_ONLY","legacy_candidates":entry.get("live_candidates",[]),
                "candidate_count":len(results),"matches":len(matched),"selected":selected,
                "decisions":results,"telegram_sent":False,"orders":0}
        tx.put(key,report)
    return report

def capture_existing_stage(store,day,stage,schedule,pool_fn):
    from ..early_schedule_shadow import prefix_for
    with store.transaction() as tx: entry=tx.get(prefix_for(day)+stage)
    if entry is None:return {"status":"scanner_stage_not_found"}
    return compare_stage(store,entry,schedule,pool_fn)

def status(store,now,schedule):
    day=schedule["date"]
    _,opened,_=session_bounds(schedule)
    last=min(utc_second(now)//STEP*STEP,utc_second(opened)+18*60)
    with store.transaction() as tx:
        banks=[]
        for i,b in enumerate(BANKS,1):
            hb=tx.get(bank_key(day,i,last),{})
            banks.append({"bank":i,"expected":len(b),"received":len(hb.get("tickers",[])),
                          "last_received_at":hb.get("last_received_at")})
        comparisons={stage:tx.get(f"{PREFIX}comparison:{day}:{stage}") for stage in CAPS}
    return {"mode":"receipt_only","day":day,"cutoff":last,"banks":banks,"comparisons":comparisons}
