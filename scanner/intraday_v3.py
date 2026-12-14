"""Independent intraday WATCH scanner. No trading, no DAY/Swing writes."""
import html,hmac,json,os,uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta
from math import log10
from urllib.parse import parse_qs
from fastapi import HTTPException,Request
from fastapi.responses import HTMLResponse
from .free_iex import DENVER,bounds,calendar,utc,auth
from .preopen.core import config as pre_config,validate
from .preopen.runtime import fetch
from .store import drain
from .intraday_early_watch import opening_worker,live_low_alert
from .early_underlyings import tracked_symbols
from .opening_radar_0735 import worker as opening_radar_worker
from .day_v32_shadow import capture as capture_v32, DAY as V32_DAY
from .day_v33_early_flip_shadow import capture as capture_v33, DAY as V33_DAY
from .day_v34_early_flip_freshness import capture as capture_v34, DAY as V34_DAY

def shadow_capture_v34_safe(store,day,now,end,source,rows,opened=None,hourly=False,
                            selected_tickers=None):
    # Independent Nov16 research write; never change production Top10 or
    # suppress MC/SCMP/X/SX/HX/Telegram on failure.
    if day!=V34_DAY:return "not_target_day"
    try:
        # Production evaluate() rows DO NOT carry a selected flag: select()
        # returns a separate list. Overlay only on research COPIES so hourly
        # Freshness reflects the actual sent Top10 without editing real gates.
        if source=="FIVE_MIN" and selected_tickers is not None:
            rows=[dict(row,selected=(row.get("ticker") in selected_tickers))
                  for row in rows]
        return capture_v34(store,day,now,end,source,rows,opened=opened,hourly=hourly)["status"]
    except Exception:
        return "research_capture_failed"

def shadow_capture_v33_safe(store,day,now,end,source,rows):
    # Date-gated independent research journal. Errors never suppress live
    # Top10/early Telegram or alter Pine/MC/exit position logic.
    if day!=V33_DAY:return "not_target_day"
    try:
        return capture_v33(store,day,now,end,source,rows)["status"]
    except Exception:
        return "research_capture_failed"

def shadow_capture_safe(store,day,now,end,source,picks):
    # Never let a research capture failure suppress operational hourly Top10
    # or early watch Telegram delivery. Explicit status in cron observability.
    if day!=V32_DAY:return "not_target_day"
    try:
        return capture_v32(store,day,now,end,source,picks)["status"]
    except Exception:
        return "research_capture_failed"

PREFIX="intraday-v3:"
MAX_PER_SIDE=10
MIN_SCORE=55  # Keep Nov 11 V3.1 replay baseline unchanged.
MIN_NOTIONAL=500_000
STRONG_START_DATE="2026-11-12"
STRONG_TOP10_SCORE=70
STRONG_MOMENTUM_POINTS=8

def clamp(x):
    return max(0.,min(1.,x))

def ema(xs,n):
    a=2/(n+1);out=[]
    for x in xs:out.append(x if not out else out[-1]+a*(x-out[-1]))
    return out

def change(xs,n=6):
    return 100*(xs[-1]/xs[-1-n]-1) if len(xs)>n and xs[-1-n] else None

def structure_metrics(bars,true_ranges):
    """Bounded observed-bar chop: no synthetic bars and no future information.

    For the first 30–65min, use the observed 6–13 bar window. From bar 14,
    use a standard rolling 14-bar Choppiness Index. Thresholds are research
    heuristics pending multi-session validation.
    """
    n=min(14,len(bars))
    recent=bars[-n:]
    overall=max(r["h"] for r in recent)-min(r["l"] for r in recent)
    total_tr=sum(true_ranges[-n:])
    ratio=max(1.0,total_tr/overall) if overall>0 else float("inf")
    chop=100*log10(ratio)/log10(n) if n>=2 and ratio!=float("inf") else 100.
    closes=[r["c"] for r in recent]
    deltas=[next_-prev for prev,next_ in zip(closes,closes[1:])]
    path=sum(abs(d) for d in deltas)
    efficiency=abs(closes[-1]-closes[0])/path if path else 0.
    signs=[1 if d>0 else -1 if d<0 else 0 for d in deltas]
    signs=[s for s in signs if s]
    reversals=sum(a!=b for a,b in zip(signs,signs[1:]))
    choppy=(chop>=61.8 or (efficiency<.30 and reversals>=3))
    return dict(choppiness=round(chop,1),efficiency_ratio=round(efficiency,3),
                trend_reversals=reversals,structure_bars=n,choppy=choppy)

def evaluate(sym,bars,opened,end,spy_move=None):
    """Only validated completed native IEX 5m bars; absent intervals stay absent."""
    r=dict(ticker=sym,direction="NEUTRAL",quality="INSUFFICIENT",reason="no_bars",
           eligible=False,catalyst="UNKNOWN",options_liquidity="NOT_VERIFIED")
    try:b=validate(bars,5,opened,end)
    except (ValueError,TypeError,KeyError):return r|dict(quality="INVALID",reason="invalid_data")
    if len(b)<6:return r|dict(bars=len(b),reason="under_6_bars")
    ends=[datetime.fromisoformat(x["t"].replace("Z","+00:00"))+timedelta(minutes=5) for x in b]
    if (end-ends[-1]).total_seconds()>600:return r|dict(reason="stale")
    if any((y-x).total_seconds()!=300 for x,y in zip(ends[-3:-1],ends[-2:])):
        return r|dict(reason="recent_gap")
    notional=sum(x["vw"]*x["v"] for x in b)
    r.update(bars=len(b),iex_notional=round(notional),bar_end=ends[-1].isoformat())
    if notional<MIN_NOTIONAL:return r|dict(reason="iex_notional_low")
    # CHOP and efficiency require a continuous observation window. No gap
    # interpolation or synthetic 5m candles, even for a popular ticker.
    window=b[-min(14,len(b)):]
    times=[datetime.fromisoformat(x["t"].replace("Z","+00:00")) for x in window]
    if any((n-p).total_seconds()!=300 for p,n in zip(times,times[1:])):
        return r|dict(reason="structure_gap")
    closes=[x["c"] for x in b];e9=ema(closes,9);e21=ema(closes,21)
    previous=None;tr=[]
    for x in b:
        pc=x["o"] if previous is None else previous
        tr.append(max(x["h"]-x["l"],abs(x["h"]-pc),abs(x["l"]-pc)))
        previous=x["c"]
    atr=sum(tr[-14:])/min(14,len(tr))
    if atr<=0:return r|dict(quality="INVALID",reason="atr_zero")
    structure=structure_metrics(b,tr)
    r.update(structure)
    if structure["choppy"]:
        return r|dict(quality="READY",score=0,reason="choppy_chart")
    price=closes[-1];vwap=sum(x["vw"]*x["v"] for x in b)/sum(x["v"] for x in b)
    slope=e9[-1]-e9[-4]
    direction=1 if price>vwap and e9[-1]>e21[-1] and slope>0 else -1 if price<vwap and e9[-1]<e21[-1] and slope<0 else 0
    r.update(price=round(price,4),vwap=round(vwap,4),quality="READY",
             direction="BULLISH" if direction==1 else "BEARISH" if direction==-1 else "NEUTRAL")
    if not direction:return r|dict(score=0,reason="direction_conflict")
    d=direction;impulse=d*(price-closes[-4])/atr;egap=d*(price-e9[-1])/atr;vgap=d*(price-vwap)/atr
    # A strong trend is not automatically a safe *entry* after the move.
    # Require a new setup rather than chasing price far beyond the prior 20m
    # range, EMA9 or session VWAP. Symmetric for bearish short candidates.
    preceding=b[-5:-1]
    prior_edge=max(x["h"] for x in preceding) if d>0 else min(x["l"] for x in preceding)
    breakout_extension=max(0.,d*(price-prior_edge)/atr)
    session_extension=d*(price-b[0]["o"])/atr
    late_chase=(egap>1.4 and vgap>2.1
                or impulse>2.25 and egap>1.0
                or breakout_extension>1.25 and egap>1.1
                or session_extension>8.0 and egap>.8 and vgap>2.0)
    chase=("HIGH" if late_chase or impulse>3.0 or (egap>2.2 and vgap>4.5)
           else "MED" if egap>1.3 or vgap>3.0 or impulse>1.8
           else "LOW")
    vbase=sum(x["v"] for x in b[-6:-3]);vr=sum(x["v"] for x in b[-3:])/vbase if vbase else 0
    hi=max(x["h"] for x in b[-6:]);lo=min(x["l"] for x in b[-6:])
    pos=(price-lo)/(hi-lo) if hi>lo else .5
    stock_move=change(closes,min(6,len(closes)-1))
    rel=d*(stock_move-spy_move) if stock_move is not None and spy_move is not None else None
    points=dict(trend=round(10+8*clamp(d*(e9[-1]-e21[-1])/atr)+7*clamp(d*slope/(.8*atr)),1),
                vwap=round(8+12*clamp(vgap/1.5),1),
                momentum=round(15*clamp(impulse/1.5),1),
                relative_spy=round(15*clamp(rel/.8),1) if rel is not None else 0.,
                volume=round(10*clamp((vr-.8)/.8),1),
                location=round(10*clamp((pos-.5)*2*d),1),liquidity=5)
    score=round(sum(points.values()),1)
    eligible=score>=MIN_SCORE and chase!="HIGH"
    r.update(score=score,points=points,chase=chase,atr=round(atr,4),
             relative_spy_pct=round(rel,3) if rel is not None else None,
             volume_ratio=round(vr,2),extension_ema_atr=round(egap,2),
             extension_vwap_atr=round(vgap,2),
             breakout_extension_atr=round(breakout_extension,2),
             session_extension_atr=round(session_extension,2),
             late_chase=late_chase,eligible=eligible,
             reason=("qualified" if eligible else "late_chase" if late_chase
                     else "chase_block" if chase=="HIGH"
                     else "score_below_minimum"))
    return r

def strong_rejection(row):
    if row.get("choppy") is True:
        return "strong_choppy_chart"
    if row.get("late_chase") is True or row.get("chase") != "LOW":
        return "strong_low_chase_required"
    if row.get("score",0) < STRONG_TOP10_SCORE:
        return "strong_score_below_floor"
    if row.get("points",{}).get("momentum",0) < STRONG_MOMENTUM_POINTS:
        return "strong_momentum_points_below_floor"
    return None

def select(rows,strong=False):
    result=[]
    for side in ("BULLISH","BEARISH"):
        pool=[r for r in rows if r.get("eligible") and r["direction"]==side]
        if strong:
            pool=[r for r in pool if strong_rejection(r) is None]
        result+=sorted(pool,key=lambda r:(-r["score"],r["chase"]!="LOW",r["ticker"]))[:MAX_PER_SIDE]
    names={r["ticker"] for r in result}
    for row in rows:row["selected"]=row["ticker"] in names
    return result

def research_diagnostic(rows,now,end):
    """Read-only decision-time trace; never influences rank, alert, or entry."""
    return dict(at=now.isoformat(),bar_cutoff=end.isoformat(),source="IEX_5M",
        candidates=[dict(ticker=r["ticker"],direction=r.get("direction"),
            reason=r.get("reason"),score=r.get("score"),chase=r.get("chase"),
            choppy=r.get("choppy"),late_chase=r.get("late_chase"),
            momentum=(r.get("points") or {}).get("momentum"),
            selected=r.get("selected") is True,price=r.get("price"))
            for r in rows if isinstance(r,dict) and isinstance(r.get("ticker"),str)],
        reason_counts=dict(Counter(r.get("reason","missing") for r in rows
                                   if isinstance(r,dict))))

def compare(previous,selected,rows):
    old={x["ticker"]:x["direction"] for x in previous}
    new={x["ticker"]:x["direction"] for x in selected}
    full={x["ticker"]:x for x in rows}
    states={sym:("CONTINUE" if old.get(sym)==side else "FLIP" if sym in old else "NEW") for sym,side in new.items()}
    removed=[]
    for sym,side in old.items():
        if sym in new:continue
        candidate=full.get(sym,{})
        reason=candidate.get("reason","not_ranked")
        new_side=candidate.get("direction","NEUTRAL")
        state=("FLIP_WATCH" if new_side not in ("NEUTRAL",side) else
               "DATA_UNAVAILABLE" if candidate.get("quality") in ("INVALID","INSUFFICIENT") else
               "CHOPPY" if reason=="choppy_chart" else
               "CHASE" if reason in ("chase_block","late_chase") else
               "WEAKNESS" if reason in ("direction_conflict","score_below_minimum") else "REMOVE")
        removed.append(dict(ticker=sym,previous=side,status=state,reason=reason))
    return states,removed

def message(report):
    mt=datetime.fromisoformat(report["at"]).astimezone(DENVER)
    lines=[f"MARKET FORGE AI | INTRADAY V3 {mt:%H:%M} MT",
           "IEX 5분 완성봉 · WATCH ONLY (실제 진입 신호 아님)",
           f"데이터 READY {report['ready_count']}/150 · Catalyst UNKNOWN · 옵션 유동성 미검증",""]
    if report.get("selection_policy")=="STRONG_LOW_V1":
        lines+=["Top10: 70점 이상 + 모멘텀 8/15 이상 + CHASE LOW",
                "조건 미달은 순위에서 제외 · 빈 목록 유지",""]
    for direction,header in (("BULLISH","🟢 BULLISH TOP 10"),("BEARISH","🔴 BEARISH TOP 10")):
        picks=[p for p in report["selected"] if p["direction"]==direction]
        lines.append(header+f" · {len(picks)}/10")
        for p in picks:
            state=report["statuses"].get(p["ticker"],"NEW")
            lines.append(f'{p["ticker"]} {p["score"]:.1f} · {state} · USD {p["price"]:.2f} · CHASE {p["chase"]}')
        if not picks:lines.append("기준 통과 종목 없음")
        lines.append("")
    breakdown=report.get("quality_counts",{})
    lines.append("제외: CHOPPY "+str(breakdown.get("choppy_chart",0))+
                 " · LATE_CHASE "+str(breakdown.get("late_chase",0))+
                 " · 기타 추격 "+str(breakdown.get("chase_block",0)))
    lines.append("기준 통과 종목만 선정 · Top 10 강제 충원 없음")
    removed=report["removed"]
    lines.append(f"7:20/직전 시각 후보 제외·약화 {len(removed)}종목")
    for p in removed[:12]:lines.append(p["ticker"]+" "+p["status"])
    if len(removed)>12:lines.append(f"그 외 {len(removed)-12}종목: 관리화면")
    lines.extend(["","MC/SCMP 기존 엔진 분리 · Bigdata 유료조회 없음",
                  f'ID: intraday-v3:{report["day"]}:{mt:%H}'])
    text="\n".join(lines)
    if len(text)>3900:raise ValueError("telegram_message_too_long")
    return text

def gather(symbols,start,end):
    chunks=[symbols[i:i+50] for i in range(0,len(symbols),50)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(lambda grp:(grp,fetch(grp,"5Min",start,end)),chunks))
    return {s:bars.get(s,[]) for group,bars in results for s in group}

def worker(store,send,now):
    local=now.astimezone(DENVER)
    opening_minute=35 if local.date().isoformat()>=STRONG_START_DATE else 45
    if local.weekday()>=5 or local.hour<7 or local.hour>13 or (local.hour==7 and local.minute<opening_minute):
        return dict(status="outside_intraday_window")
    today,_=calendar(now)
    if not today:return dict(status="market_closed")
    opened,closed=bounds(today)
    if local.hour==7:
        # Only one confirmed RTH 5m bar at 07:35 MT; next cron at ~07:37.
        # Keep RADAR (unknown chase) separate from EARLY WATCH and entry gates.
        if not opened+timedelta(minutes=5)<=now<opened+timedelta(minutes=30):
            return dict(status="early_open_waiting")
        end=min(now-timedelta(seconds=10),closed)
        end=end.replace(second=0,microsecond=0)-timedelta(minutes=end.minute%5)
        if today["date"]>=STRONG_START_DATE and end<=opened+timedelta(minutes=10):
            args=(store,send,now,opened,end,today["date"],
                  PREFIX+today["date"]+":",tracked_symbols(pre_config()["symbols"]),gather)
            if today["date"]==V34_DAY:
                result=opening_radar_worker(*args,observer=lambda raw:
                    shadow_capture_v34_safe(store,today["date"],now,end,
                                            "OPEN_RAW",raw,opened=opened))
                result["v34_capture"]=result.pop("research_observer",None)
            else:
                result=opening_radar_worker(*args)
            if today["date"]==V32_DAY and result.get("status")=="radar_scanned":
                try:
                    with store.transaction() as tx:
                        saved=tx.get(PREFIX+today["date"]+":early:radar:latest")
                    result["v32_capture"]=shadow_capture_safe(
                        store,today["date"],now,end,"OPEN_RADAR",saved.get("items",[]) if saved else [])
                except Exception:
                    result["v32_capture"]="research_capture_failed"
            if today["date"]==V33_DAY and result.get("status")=="radar_scanned":
                try:
                    with store.transaction() as tx:
                        stored=tx.get(PREFIX+today["date"]+":early:radar:latest")
                    result["v33_capture"]=shadow_capture_v33_safe(
                        store,today["date"],now,end,"OPEN_RADAR",stored.get("items",[]) if stored else [])
                except Exception:
                    result["v33_capture"]="research_capture_failed"
            return result
        if end<opened+timedelta(minutes=15):
            return dict(status="early_open_waiting")
        args=(store,send,now,opened,end,today["date"],
              PREFIX+today["date"]+":",tracked_symbols(pre_config()["symbols"]),gather)
        if today["date"]==V34_DAY:
            result=opening_worker(*args,observer=lambda raw:
                shadow_capture_v34_safe(store,today["date"],now,end,
                                        "OPEN_RAW",raw,opened=opened))
            result["v34_capture"]=result.pop("research_observer",None)
        else:
            result=opening_worker(*args)
        if today["date"]==V32_DAY and result.get("status")=="early_open_scanned":
            try:
                with store.transaction() as tx:
                    saved=tx.get(PREFIX+today["date"]+":early:open:latest")
                result["v32_capture"]=shadow_capture_safe(
                    store,today["date"],now,end,"OPEN_EARLY",saved.get("selected",[]) if saved else [])
            except Exception:
                result["v32_capture"]="research_capture_failed"
        if today["date"]==V33_DAY and result.get("status")=="early_open_scanned":
            try:
                with store.transaction() as tx:
                    stored=tx.get(PREFIX+today["date"]+":early:open:latest")
                result["v33_capture"]=shadow_capture_v33_safe(
                    store,today["date"],now,end,"OPEN_EARLY",stored.get("selected",[]) if stored else [])
            except Exception:
                result["v33_capture"]="research_capture_failed"
        return result
    if not opened+timedelta(minutes=30)<=now<=closed:
        return dict(status="outside_session")
    end=min(now-timedelta(seconds=10),closed)
    end=end.replace(second=0,microsecond=0)-timedelta(minutes=end.minute%5)
    if end<=opened:return dict(status="waiting_for_completed_bars")
    day=today["date"];prefix=PREFIX+day+":";bucket=int(end.timestamp())//300;token=str(uuid.uuid4())
    with store.transaction() as tx:
        if tx.get(prefix+"done:"+str(bucket)):return dict(status="already_scanned",asof=end.isoformat())
        prior=tx.get(prefix+"lease",{})
        if prior and (now-datetime.fromisoformat(prior["at"])).total_seconds()<120:return dict(status="busy")
        tx.put(prefix+"lease",dict(token=token,at=now.isoformat()))
    try:
        symbols=tracked_symbols(pre_config()["symbols"])
        all_bars=gather(symbols,opened,end)
        spy=validate(all_bars.get("SPY",[]),5,opened,end)
        spy_move=change([r["c"] for r in spy]) if len(spy)>=7 else None
        # A missing IEX symbol must fail closed *for that symbol*, not abort the
        # full 5-minute scan of the remaining 151 underlyings.
        rows=[evaluate(sym,all_bars.get(sym,[]),opened,end,spy_move) for sym in symbols]
        strong_policy=day>=STRONG_START_DATE
        selected=select(rows,strong=strong_policy)
        shortlist_rejections=Counter(
            strong_rejection(row) or "strong_rank_cap"
            for row in rows if strong_policy and row.get("eligible") and not row["selected"]
        )
        with store.transaction() as tx:
            last=tx.get(prefix+"hourly_last")
            if last is None:
                pre=tx.get("preopen-watch-v1:"+day+":report",{})
                seed=pre.get("prior_rth_context",{}).get("selected",[]) or pre.get("selected",[])
                previous=[dict(ticker=x["ticker"],direction=x["direction"]) for x in seed]
            else:previous=last["selected"]
            statuses,removed=compare(previous,selected,rows)
            snap=dict(day=day,at=now.isoformat(),bar_cutoff=end.isoformat(),
                      ready_count=sum(r["quality"]=="READY" for r in rows),
                      quality_counts=dict(Counter(r["reason"] for r in rows)),
                      selected=selected,rows=rows,statuses=statuses,removed=removed,
                      shortlist_rejections=dict(shortlist_rejections),
                      baseline="PREOPEN_0720" if last is None else "PRIOR_HOURLY",
                      spy_recent_change_pct=round(spy_move,3) if spy_move is not None else None,
                      feed="iex",mode="WATCH_ONLY",bigdata_calls=0,orders=0,
                      selection_policy="STRONG_LOW_V1" if strong_policy else "LEGACY_V3")
            tx.put(prefix+"latest",snap)
            # Immutable decision-time ledger for next-day 3m Shadow comparison.
            # Store only already-observed watch candidates, not all 150 rows.
            # Never retroactively evaluate a 3m event with a later watchlist.
            if day == "2026-11-11":
                tx.put(prefix+"timeline:"+str(bucket),{
                    "observed_at":now.isoformat(),"bar_cutoff":end.isoformat(),
                    "selected":[{k:p.get(k) for k in
                                  ("ticker","direction","score","chase","eligible","choppy","late_chase")}
                                 for p in selected],
                    "ready_count":snap["ready_count"],"feed":"IEX_5M"})
            tx.put(prefix+"done:"+str(bucket),dict(at=now.isoformat(),ready_count=snap["ready_count"]))
            hour_key=prefix+"hour:"+str(local.hour)
            should_send=tx.get(hour_key) is None
            if should_send:
                tx.put(hour_key,dict(at=now.isoformat(),selected_count=len(selected)))
                tx.put(prefix+"hourly_last",dict(at=now.isoformat(),selected=selected))
                history=tx.get(prefix+"history",[])
                history.append(dict(at=now.isoformat(),selected=selected,statuses=statuses,removed=removed))
                tx.put(prefix+"history",history[-8:])
                # V2.1: preserve hourly baseline/history, mute scheduled Top10 Telegram only.
                if day < "2026-11-23":
                    tx.enqueue(hour_key+":watch",dict(text=message(snap),expires_at=(now+timedelta(minutes=15)).isoformat()))
            tx.put(prefix+"lease",{})
        # Independent research capture is separate from the scanner's
        # operational transaction, so errors cannot block Top10 delivery.
        research_capture=shadow_capture_safe(store,day,now,end,"5M_STRONG_ALL",rows)
        v33_research=shadow_capture_v33_safe(store,day,now,end,"FIVE_MIN",rows)
        v34_research=shadow_capture_v34_safe(store,day,now,end,"FIVE_MIN",rows,
                                              hourly=should_send,
                                              selected_tickers={p["ticker"] for p in selected})
        # EARLY WATCH is deliberately isolated in its own transaction.
        # If experimental alerts fail, hourly Top10 must still send normally.
        try:
            with store.transaction() as tx:
                early=live_low_alert(tx,prefix,selected,bucket,now,end,should_send)
        except Exception:
            early=dict(new=0,queued=False,error="early_alert_failure")
        delivery=drain(store,send,prefix=prefix+"hour:",now=now,limit=2) if should_send and day < "2026-11-23" else []
        try:
            early_delivery=drain(store,send,prefix=prefix+"early:live:msg:",now=now,limit=2)
        except Exception:
            early_delivery=[]
        # Nov18+ diagnostic-only ledger. Separate write AFTER all operational
        # selection and Telegram delivery. Failure cannot change live alerts.
        v35_research="not_target_day"
        if day>="2026-11-18":
            try:
                with store.transaction() as tx:
                    tx.put(prefix+"research:v35:"+str(bucket),
                           research_diagnostic(rows,now,end))
                v35_research="captured"
            except Exception:
                v35_research="capture_failed"
        return dict(status="scanned",asof=end.isoformat(),ready=snap["ready_count"],
                    bullish=sum(p["direction"]=="BULLISH" for p in selected),
                    bearish=sum(p["direction"]=="BEARISH" for p in selected),
                    telegram_queued=(should_send and day < "2026-11-23"),delivery=delivery,bigdata_calls=0,
                    early_new=early.get("new",0),early_queued=early.get("queued",False),
                    early_delivery=early_delivery,early_error=early.get("error"),
                    early_candidates=early.get("candidates",[]),
                    rejection_counts={reason:count for reason,count in snap["quality_counts"].items()
                                      if reason!="qualified"},
                    live_rejection_counts=early.get("live_rejection_counts",{}),
                    shortlist_rejection_counts=snap["shortlist_rejections"],
                    low_budget_remaining=early.get("low_budget_remaining"),
                    low_daily_limit_blocked=early.get("low_daily_limit_blocked",0),
                    v32_capture=research_capture,v33_capture=v33_research,
                    v34_capture=v34_research,v35_research=v35_research,
                    choppy_count=snap["quality_counts"].get("choppy_chart",0),
                    late_chase_count=snap["quality_counts"].get("late_chase",0),
                    chase_block_count=snap["quality_counts"].get("chase_block",0))
    except Exception:
        with store.transaction() as tx:
            if tx.get(prefix+"lease",{}).get("token")==token:tx.put(prefix+"lease",{})
            tx.put(prefix+"last_error",dict(at=now.isoformat(),error="data_or_dependency_failure"))
        return dict(status="error",detail="data_or_dependency_failure")

def install(app,storage,send):
    @app.get("/intraday-v3",response_class=HTMLResponse)
    def panel():
        return '<meta charset="utf-8"><h2>INTRADAY V3 | Bullish 10 / Bearish 10</h2><p>IEX 5분 스캔 · 7:35 초기 RADAR (다음 거래일 적용) + 점수/모멘텀 강화 LOW-only Top10</p><form method="post" action="/intraday-v3/control"><input type="password" name="secret" required placeholder="웹훅 키"><button name="action" value="status">오늘 결과 조회</button><button name="action" value="run">지금 스캔</button><button name="action" value="gate_status">MC/SCMP 필터 상태</button><button name="action" value="gate_off">필터 긴급 해제</button><button name="action" value="gate_on">필터 다시 활성화</button></form><p>매매 주문 없음. 기존 MC/SCMP/X/SX 유지.</p>'
    @app.post("/intraday-v3/control",response_class=HTMLResponse)
    async def control(request:Request):
        raw=await request.body()
        if len(raw)>2048:raise HTTPException(400,"Too large")
        fields=parse_qs(raw.decode());auth(fields.get("secret",[""])[0])
        action=fields.get("action",["status"])[0]
        if action=="run":result=worker(storage(),send,utc())
        elif action in ("gate_status","gate_on","gate_off"):
            from .top20_entry_gate import set_enabled, status as gate_status
            if action in ("gate_on","gate_off"):
                set_enabled(storage(),action=="gate_on",utc())
            result=gate_status(storage(),utc())
        elif action=="status":
            day=utc().astimezone(DENVER).date().isoformat()
            with storage().transaction() as tx:
                result=dict(latest=tx.get(PREFIX+day+":latest"),history=tx.get(PREFIX+day+":history",[]),
                            error=tx.get(PREFIX+day+":last_error"),
                            early_open=tx.get(PREFIX+day+":early:open:latest"),
                            opening_radar=tx.get(PREFIX+day+":early:radar:latest"),
                            opening_radar_error=tx.get(PREFIX+day+":early:radar:error"),
                            early_history=tx.get(PREFIX+day+":early:live:history",[]),
                            early_open_error=tx.get(PREFIX+day+":early:open:error"),
                            deliveries=tx.execute("SELECT id,status FROM mf_outbox WHERE id LIKE ? ORDER BY id",(PREFIX+day+":hour:%",)).fetchall(),
                            early_deliveries=tx.execute("SELECT id,status FROM mf_outbox WHERE id LIKE ? ORDER BY id",(PREFIX+day+":early:%",)).fetchall())
        else:raise HTTPException(400,"Invalid action")
        return '<meta charset="utf-8"><h2>V3 현재 결과</h2><pre>'+html.escape(json.dumps(result,ensure_ascii=False,indent=2))+'</pre><a href="/intraday-v3">Back</a>'
    @app.get("/scanner/intraday-v3/worker")
    def cron(request:Request):
        secret=os.getenv("CRON_SECRET","")
        if not secret or not hmac.compare_digest(request.headers.get("authorization",""),"Bearer "+secret):
            raise HTTPException(401,"Unauthorized")
        now=utc()
        result=worker(storage(),send,now)
        # Log only selected candidate metadata and aggregate rejection counts.
        safe={k:result.get(k) for k in ("status","asof","ready","bullish","bearish",
                                        "telegram_queued","bigdata_calls",
                                        "early_new","early_queued","low_budget_remaining","low_daily_limit_blocked")}
        safe.update(observed_at=now.isoformat(),candidates=result.get("early_candidates",[]),
                    rejections=result.get("rejection_counts",{}),
                    live_rejections=result.get("live_rejection_counts",{}),
                    shortlist_rejections=result.get("shortlist_rejection_counts",{}))
        safe["delivery_states"]=[x.get("status") for x in result.get("delivery",[])]
        early_outputs=(result.get("delivery",[]) if result.get("status")=="early_open_scanned"
                       else result.get("early_delivery",[]))
        safe["early_delivery_states"]=[x.get("status") for x in early_outputs]
        if os.getenv("VERCEL_ENV") == "preview" and result.get("status") == "scanned":
            cutoff = datetime.fromisoformat(result["asof"])
            bucket = int(cutoff.timestamp()) // 300
            safe["decision_id"] = (
                f"{PREFIX}{cutoff.astimezone(DENVER).date()}:research:low-decision:v1:{bucket}"
            )
        # Research-only Nov12 capture receipt. Never log tickers, scores, webhook key.
        if result.get("v32_capture") is not None:
            safe["v32_capture"]=result["v32_capture"]
        if result.get("v33_capture") is not None:
            safe["v33_capture"]=result["v33_capture"]
        if result.get("v34_capture") is not None:
            safe["v34_capture"]=result["v34_capture"]
        print("INTRADAY_V3_CRON "+json.dumps(safe,sort_keys=True),flush=True)
        return result
