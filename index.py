import hashlib
import hmac
import json
import logging
import os
from datetime import date, datetime, timezone
from functools import lru_cache

import requests
from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, Response
from fastapi.security import APIKeyHeader
from openai import OpenAI
from scanner.core import Config, ET, stamp, finite
from scanner.store import Store, drain
from scanner.service import Scanner, log_tradingview
from scanner.provider import get_provider, provider_name
from scanner.alpaca import AlpacaError, AlpacaProvider, tickers
from scanner.comparison import compare
from scanner.delivery_class import SignalClass, TRADINGVIEW_ACTIONS
from scanner.telegram_delivery import deliver as deliver_telegram

log=logging.getLogger('market_forge')
app=FastAPI(title='Market Forge AI')

@app.post('/webhook/chart-news')
def chart_news_webhook(data:dict, background_tasks:BackgroundTasks):
    secret=os.getenv('CHART_NEWS_WEBHOOK_SECRET') or os.getenv('TRADINGVIEW_WEBHOOK_SECRET','')
    if not secret or not isinstance(data.get('secret'),str) or not hmac.compare_digest(data['secret'],secret):
        raise HTTPException(401,'Unauthorized')
    from scanner.chart_news import shadow_batch,webhook_payload
    try:
        now=now_utc()
        from scanner.chart_runtime import after_intake
        payload=webhook_payload(data,now)
        result=after_intake(storage(),payload,shadow_batch(storage(),payload,now),now)
        if result['mode']=='live_test':background_tasks.add_task(drain,storage(),send_telegram,prefix='chart-news-live:')
        return result
    except (ValueError,KeyError,TypeError,OverflowError) as exc:
        raise HTTPException(422,str(exc)) from None

@app.post('/scanner/chart-news/shadow')
def chart_news_shadow(data:dict, token=Depends(APIKeyHeader(name='Authorization',auto_error=False))):
    authorized(token)
    from scanner.chart_news import shadow_batch
    try:
        return shadow_batch(storage(),data,now_utc())
    except (ValueError,KeyError,TypeError,OverflowError) as exc:
        raise HTTPException(422,str(exc)) from None

@app.post('/scanner/chart-news/documents')
def chart_news_documents(data:dict, token=Depends(APIKeyHeader(name='Authorization',auto_error=False))):
    authorized(token)
    from scanner.news import import_documents
    try:
        return import_documents(storage(),data['documents'],now_utc())
    except (ValueError,KeyError,TypeError,OverflowError) as exc:
        raise HTTPException(422,str(exc)) from None

@app.post('/scanner/chart-news/review')
def chart_news_review(data:dict, token=Depends(APIKeyHeader(name='Authorization',auto_error=False))):
    authorized(token)
    from scanner.news import review_document
    try:
        return review_document(storage(),data,now_utc())
    except (ValueError,KeyError,TypeError,OverflowError) as exc:
        raise HTTPException(422,str(exc)) from None

SIGNALS={
    'C':('🟢','CALL'),'MC':('🚀','MOMENTUM CALL'),'P':('🔴','PUT'),
    'MP':('🔻','MOMENTUM PUT'),'CMP':('⚠️','CRASH MOMENTUM'),'SCMP':('🚨','SHOCK CRASH'),
    'CTN UP':('⬆️','CONTINUATION UP'),'CTN↑':('⬆️','CONTINUATION UP'),
    'CTN DOWN':('⬇️','CONTINUATION DOWN'),'CTN↓':('⬇️','CONTINUATION DOWN'),
    'X':('🟡','EXIT'),'SX':('🟠','SHOCK EXIT'),'HX':('🛑','HARD EXIT')}
FALLBACK='Momentum: MED\nRisk: MED\nTrend: NEUTRAL\nNote: 추가 확인 필요'


def now_utc(): return datetime.now(timezone.utc)


@lru_cache
def storage():
    if os.getenv('VERCEL_ENV')=='preview':
        url=os.getenv('SCANNER_PREVIEW_DATABASE_URL')
        if not url or url in (os.getenv('SCANNER_DATABASE_POSTGRES_URL'),os.getenv('SCANNER_DATABASE_URL')):
            raise RuntimeError('Isolated SCANNER_PREVIEW_DATABASE_URL required')
    else:
        url=os.getenv('SCANNER_DATABASE_POSTGRES_URL') or os.getenv('SCANNER_DATABASE_URL')
    if not url: raise RuntimeError('SCANNER_DATABASE_URL required for persistent scanner logs')
    return Store(url)


def authorized(authorization: str | None=Depends(APIKeyHeader(name="Authorization", auto_error=False))):
    secret=os.getenv('CRON_SECRET','')
    if not secret or not hmac.compare_digest(authorization or '', 'Bearer '+secret):
        raise HTTPException(401,'Unauthorized')


def engine():
    return Scanner(storage(),Config(top_k=int(os.getenv('SCANNER_TOP_K','3')),
                                   threshold=float(os.getenv('SCANNER_THRESHOLD','90'))),
                   silent=os.getenv('SCANNER_MODE','silent')!='live')


def send_telegram(msg, *, signal_class=None, event_key=None):
    if os.getenv('VERCEL_ENV')=='preview':
        raise RuntimeError('Telegram delivery disabled in Preview')
    # Final notification-only gate. Applies to supported legacy / DAY / test
    # new-entry message formats without altering Pine, exits, or trade state.
    from scanner.top20_entry_gate import entry_from_text, telegram_decision
    from scanner.store import TOP20_ENTRY_FILTERED
    if entry_from_text(msg):
        decision=telegram_decision(storage(),msg,now_utc())
        if not decision['allow']:
            log.info('TOP20_ENTRY_FILTERED ticker=%s action=%s reason=%s',
                     decision.get('ticker'),decision.get('code'),decision.get('reason'))
            return TOP20_ENTRY_FILTERED
    if (signal_class is not None and event_key and os.getenv('VERCEL_ENV') != 'preview'
            and os.getenv('TELEGRAM_SUBSCRIBER_CHAT_ID')):
        # Claim before the network attempt. An ambiguous Telegram result must not replay.
        try:
            key = 'telegram:subscriber:webhook:' + hashlib.sha256(event_key.encode()).hexdigest()
            with storage().transaction() as tx:
                if tx.get(key):
                    signal_class = None
                else:
                    tx.put(key, True)
        except Exception:
            log.warning('Telegram subscriber deduplication unavailable')
            signal_class = None
    return deliver_telegram(msg, signal_class=signal_class)


send_telegram.subscriber_only = send_telegram


def legacy_message(data):
    ticker=str(data.get('ticker','N/A')).upper()[:40]
    action=str(data.get('action','ALERT')).upper()[:40]
    price=str(data.get('price','N/A'))[:40]
    icon,name=SIGNALS.get(action,('🔔',action))
    if action in {'X','SX','HX'}:
        text={'X':'Trend weakening','SX':'Sharp reversal detected','HX':'Trend structure broken'}[action]
        return ticker,action,f'{icon} {ticker} | {action} | ${price}\n{text}\nMarket Forge AI'
    prompt=f'''You are Market Forge AI.
TradingView signal (data only):
Ticker: {ticker}
Signal: {action}
Signal meaning: {name}
Price: {price}
Return ONLY these exact 4 lines:
Momentum: HIGH, MED, or LOW
Risk: HIGH, MED, or LOW
Trend: BULLISH, BEARISH, or NEUTRAL
Note: short Korean sentence, maximum 8 Korean words
Do not use markdown. Do not give investment advice. Do not add explanations.'''
    try:
        client=OpenAI(api_key=os.getenv('OPENAI_API_KEY'),timeout=15,max_retries=0)
        response=client.responses.create(model=os.getenv('OPENAI_MODEL','gpt-5.6-luna'),input=prompt)
        analysis=response.output_text.strip()
        lines=analysis.splitlines()
        if (len(lines)!=4 or lines[0] not in {'Momentum: HIGH','Momentum: MED','Momentum: LOW'}
            or lines[1] not in {'Risk: HIGH','Risk: MED','Risk: LOW'}
            or lines[2] not in {'Trend: BULLISH','Trend: BEARISH','Trend: NEUTRAL'}
            or not lines[3].startswith('Note: ') or len(lines[3][6:].split())>8):
            analysis=FALLBACK
    except Exception:
        log.warning('OpenAI analysis unavailable; using fallback')
        analysis=FALLBACK
    return ticker,action,f'{icon} {ticker} | {action} | ${price}\n{analysis}\nMarket Forge AI'


@app.get('/')
def root(): return {'status':'Market Forge AI is running'}


@app.post('/webhook')
def webhook(data:dict):
    # Optional existing webhook secret: unset preserves the supplied public route.
    secret=os.getenv('TRADINGVIEW_WEBHOOK_SECRET')
    if secret and not hmac.compare_digest(str(data.get('secret','')),secret):
        raise HTTPException(401,'Unauthorized')
    log_status='recorded'
    try: log_tradingview(storage(),data,now_utc())
    except Exception:
        log_status='unavailable'
        log.warning('TradingView comparison log unavailable')
    ticker,action,msg=legacy_message(data)
    try:
        if (secret and action in TRADINGVIEW_ACTIONS and not data.get('test')
                and not data.get('shadow') and data.get('confirmed') is not False):
            identity = data.get('event_id') or data.get('bar_end')
            event_key = f'{ticker}:{action}:{identity}' if isinstance(identity, str) and identity else None
            status=send_telegram(msg, signal_class=SignalClass.TRADINGVIEW, event_key=event_key)
        else:
            status=send_telegram(msg)
    except Exception:
        raise HTTPException(502,'Telegram delivery failed') from None
    from scanner.store import TOP20_ENTRY_FILTERED
    if status is TOP20_ENTRY_FILTERED:
        return {'status':'filtered_top20','ticker':ticker,'action':action,
                'telegram_status':None,'comparison_log':log_status}
    return {'status':'ok','ticker':ticker,'action':action,'telegram_status':status,
            'comparison_log':log_status}


@app.get('/scanner/status',dependencies=[Depends(authorized)])
def status():
    try:
        with storage().transaction() as tx:
            day=now_utc().astimezone(ET).date().isoformat()
            universe=tx.get('universe:'+day)
            outbox=tx.execute('SELECT status,COUNT(*) FROM mf_outbox GROUP BY status').fetchall()
            catalyst_count=sum(bool(tx.get(f'catalyst:{day}:{r["ticker"]}'))
                               for r in (universe or {}).get('bullish',[])+(universe or {}).get('bearish',[]))
        provider=provider_name()
        configured=(bool(os.getenv('APCA_API_KEY_ID') and os.getenv('APCA_API_SECRET_KEY')
                         and (os.getenv('APCA_API_BASE_URL', 'https://paper-api.alpaca.markets').rstrip('/')
                              == 'https://paper-api.alpaca.markets' or os.getenv('SCANNER_MASTER_UNIVERSE')))
                    if provider=='alpaca'
                    else bool(os.getenv('SCANNER_DATA_URL') and os.getenv('SCANNER_DATA_TOKEN')))
        return {'mode':os.getenv('SCANNER_MODE','silent'),'storage':'ready','universe':universe,
                'provider':provider,'provider_configured':configured,
                'feed':os.getenv('ALPACA_DATA_FEED','sip') if provider=='alpaca' else None,
                'catalyst_symbols_stored':catalyst_count,
                'quality_note':'Missing Catalyst remains neutral (50); the default 90 gate can yield zero entries.',
                'connection_verified':False,
                'outbox':dict(outbox)}
    except Exception:
        raise HTTPException(503,'Scanner storage not configured or unavailable') from None


def run(kind,payload=None):
    try:
        scanner=engine()
        now=now_utc()
        if payload is None:
            symbols=[]
            if kind=='premarket':
                with storage().transaction() as tx:
                    existing=tx.get('universe:'+now.astimezone(ET).date().isoformat())
                if existing: return {'status':'already_selected',**existing}
            if kind=='scan':
                with storage().transaction() as tx:
                    u=tx.get('universe:'+now.astimezone(ET).date().isoformat())
                if not u:
                    provider=get_provider(storage())
                    if not isinstance(provider,AlpacaProvider):
                        raise AlpacaError('Premarket universe missing; scan was not performed')
                    session=next((s for s in provider.calendar(now.astimezone(ET).date())
                                  if s['date']==now.astimezone(ET).date().isoformat()),None)
                    if not session: return {'status':'closed'}
                    if now<=stamp(session['open']): return {'status':'awaiting_premarket_universe'}
                    if now>stamp(session['close']): return {'status':'outside_session'}
                    raise AlpacaError('Premarket universe missing during market session; scan was not performed')
                symbols=[x['ticker'] for x in u['bullish']+u['bearish']]
            payload=get_provider(storage()).fetch(kind,now,symbols)
            now=now_utc()
        result=getattr(scanner,kind)(payload,now)
        if not scanner.silent:
            result['delivery']=drain(storage(),send_telegram)
        return result
    except AlpacaError as exc:
        raise HTTPException(503,str(exc)) from None
    except (ValueError,KeyError,TypeError) as exc:
        raise HTTPException(422,str(exc)) from None
    except Exception:
        log.warning('Scanner processing failed; no successful run reported')
        raise HTTPException(503,'Scanner dependency unavailable; check configuration and provider') from None


@app.get('/scanner/premarket',dependencies=[Depends(authorized)])
def premarket_cron(): return run('premarket')


@app.get('/scanner/diagnostics/spy',dependencies=[Depends(authorized)])
def diagnose_spy(day:date):
    try:
        return AlpacaProvider().diagnose_spy(day,now_utc())
    except AlpacaError as exc:
        raise HTTPException(503,str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None


@app.get('/scanner/diagnostics/preview-runtime',dependencies=[Depends(authorized)])
def diagnose_preview_runtime(response: Response):
    if os.getenv('VERCEL_ENV') != 'preview':
        raise HTTPException(404,'Not found')
    from scanner.preview_runtime import inspect_runtime
    report, response.status_code = inspect_runtime(storage)
    response.headers['Cache-Control'] = 'no-store'
    return report


@app.get('/scanner/diagnostics/preview-alpaca',dependencies=[Depends(authorized)])
def diagnose_preview_alpaca():
    if os.getenv('VERCEL_ENV') != 'preview':
        raise HTTPException(404,'Not found')
    from scanner.alpaca import DATA_URL

    key = os.getenv('APCA_API_KEY_ID','')
    secret = os.getenv('APCA_API_SECRET_KEY','')
    credentials = {
        name: {'present':bool(value), 'outer_whitespace':value!=value.strip(),
               'line_break':any(c in value for c in ('\r','\n')),
               'any_whitespace':any(c.isspace() for c in value)}
        for name,value in (('key_id',key),('secret_key',secret))
    }
    if not all(item['present'] and not item['any_whitespace'] for item in credentials.values()):
        return {'credentials':credentials,'requests':{},'status':'credential_format_invalid'}
    headers = {'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':secret}
    day = '2026-11-30'
    probes = {
        'paper_calendar':('https://paper-api.alpaca.markets/v2/calendar',{'start':day,'end':day}),
        'live_calendar':('https://api.alpaca.markets/v2/calendar',{'start':day,'end':day}),
    }
    sector_etfs = set('XLB XLC XLE XLF XLI XLK XLP XLRE XLU XLV XLY'.split())
    benchmarks = {'SPY','QQQ'} | sector_etfs
    from scanner.early_underlyings import SYMBOLS
    try:
        sector_map = json.loads(os.getenv('SCANNER_SECTOR_MAP','{}'))
        map_valid = (isinstance(sector_map,dict) and
                     all(key in SYMBOLS and isinstance(value,str) and value in sector_etfs
                         for key,value in sector_map.items()))
    except (TypeError,ValueError):
        map_valid = False
    mapped = set(sector_map.values()) if map_valid else set()
    for feed in ('sip','iex'):
        probes[feed] = (DATA_URL+'/v2/stocks/bars',
                        {'symbols':','.join(sorted(benchmarks)),'timeframe':'1Min','feed':feed,
                         'start':day+'T14:37:00Z','end':day+'T14:40:00Z','limit':100})

    def check(probe):
        name,(url,params) = probe
        try:
            response = requests.get(url,params=params,headers=headers,
                                    timeout=(4,8),allow_redirects=False)
            result = {'http':response.status_code}
            if response.status_code == 200:
                data = response.json()
                if name in ('sip','iex'):
                    bars = data.get('bars',{})
                    result['records'] = len(bars.get('SPY',[]))
                    result['benchmark_records'] = {symbol:len(bars.get(symbol,[]))
                                                   for symbol in sorted(benchmarks)}
                else:
                    result['records'] = len(data)
        except (requests.RequestException,ValueError,TypeError,AttributeError):
            result = {'status':'provider_transport_or_payload_error'}
        return name,result

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(check,probes.items()))
    return {'credentials':credentials,'requests':results,'status':'probed',
            'universe':{'symbols':len(set(SYMBOLS)),'spy_qqq_eligible':{'SPY','QQQ'}<=set(SYMBOLS),
                        'sector_etfs_excluded':not (sector_etfs & set(SYMBOLS))},
            'sector_map':{'valid':map_valid,'covered':sorted(mapped),
                          'missing':sorted(sector_etfs-mapped)}}


@app.get('/scanner/scan',dependencies=[Depends(authorized)])
def scan_cron(): return run('scan')


@app.post('/scanner/premarket',dependencies=[Depends(authorized)])
def premarket_ingest(data:dict): return run('premarket',data)


@app.post('/scanner/scan',dependencies=[Depends(authorized)])
def scan_ingest(data:dict): return run('scan',data)


@app.post('/scanner/catalysts',dependencies=[Depends(authorized)])
def catalyst_ingest(data:dict):
    """Authenticated hook for real, point-in-time news scores; no invented sentiment."""
    now=now_utc()
    day=now.astimezone(ET).date().isoformat()
    try:
        scores=data['scores']
        if not isinstance(scores,dict) or not 1<=len(scores)<=100:
            raise ValueError('scores must contain 1..100 symbols')
        validated={}
        for symbol,item in scores.items():
            if tickers(symbol)!=[symbol]: raise ValueError('Use uppercase ticker symbols')
            when=stamp(item['asof'])
            if when>now or (now-when).total_seconds()>10800:
                raise ValueError('Catalyst asof must be within the past 180 minutes')
            source=str(item.get('source','')).strip()
            if not source: raise ValueError('Catalyst source is required')
            validated[symbol]={'asof':when.isoformat(),'bullish':finite(item['bullish'],0,100),
                               'bearish':finite(item['bearish'],0,100),'source':source[:200]}
        with storage().transaction() as tx:
            for symbol,value in validated.items():
                key=f'catalyst:{day}:{symbol}'
                old=tx.get(key)
                if old and stamp(old['asof'])>stamp(value['asof']):
                    raise ValueError('Cannot replace Catalyst with an older score')
                tx.put(key,value)
                tx.event(f'{key}:{value["asof"]}',day,{'source':'catalyst_hook','ticker':symbol,'score':value})
        return {'status':'stored','symbols':sorted(validated)}
    except (ValueError,KeyError,TypeError) as exc:
        raise HTTPException(422,str(exc)) from None


@app.get('/scanner/comparison/{day}',dependencies=[Depends(authorized)])
def comparison(day:str):
    try:
        datetime.strptime(day,'%Y-%m-%d')
        with storage().transaction() as tx: events=tx.events(day)
        return compare(events)
    except ValueError:
        raise HTTPException(422,'Use YYYY-MM-DD') from None


@app.get('/scanner/logs/{day}',dependencies=[Depends(authorized)])
def logs(day:str):
    with storage().transaction() as tx: return tx.events(day)


@app.post('/webhook/tradingview')
def tradingview_information(data:dict):
    from scanner.tradingview import ingest
    secret=os.getenv('TRADINGVIEW_WEBHOOK_SECRET','')
    if not secret or not hmac.compare_digest(str(data.get('secret','')),secret):
        raise HTTPException(401,'Unauthorized')
    try:
        return ingest(storage(),data,now_utc(),live=os.getenv('TV_INFORMATION_MODE','shadow')=='live')
    except (ValueError,KeyError,TypeError) as exc:
        raise HTTPException(422,str(exc)) from None


@app.post('/tradingview/session',dependencies=[Depends(authorized)])
def tradingview_session(data:dict):
    from scanner.service import session_info
    try:
        now=now_utc()
        session_info(data,now)
        if type(data.get('is_open')) is not bool:
            raise ValueError('is_open must be boolean')
        with storage().transaction() as tx:
            tx.put('tv-session:'+now.astimezone(ET).date().isoformat(),data)
        return {'status':'stored'}
    except (ValueError,KeyError,TypeError) as exc:
        raise HTTPException(422,str(exc)) from None


@app.post('/tradingview/deliver',dependencies=[Depends(authorized)])
def tradingview_deliver():
    if os.getenv('TV_INFORMATION_MODE','shadow')!='live':
        return {'mode':'shadow','delivery':[]}
    return {'delivery':drain(storage(),send_telegram,prefix='tv-info:')}


@app.post('/scanner/chart-news/refresh',dependencies=[Depends(authorized)])
def chart_news_refresh(data:dict):
    """Fetch up to three news excerpts; does not invent scores or send trade alerts."""
    from scanner.bigdata import refresh
    try:
        ticker=data.get('ticker','SPY')
        now=now_utc()
        result=refresh(storage(),ticker,now)
        if data.get('review') is True:
            from scanner.news_review import review_latest
            result['review']=review_latest(storage(),ticker,[r['id'] for r in result.get('documents',[])],now)
        return result
    except ValueError:
        raise HTTPException(422,'unknown ticker') from None
    except Exception:
        raise HTTPException(503,'News storage unavailable') from None


@app.get('/scanner/chart-news/connections',dependencies=[Depends(authorized)])
def chart_news_connections():
    from scanner.chart_runtime import active_control
    with storage().transaction() as tx:
        control=active_control(tx,now_utc())
    return {'bigdata_key_configured':bool(os.getenv('BIGDATA_API_KEY')),
            'telegram_configured':bool(os.getenv('TELEGRAM_BOT_TOKEN') and os.getenv('TELEGRAM_CHAT_ID')),
            'chart_secret_configured':bool(os.getenv('CHART_NEWS_WEBHOOK_SECRET') or os.getenv('TRADINGVIEW_WEBHOOK_SECRET')),
            'mode':'live_test' if control else 'shadow','test_expires_at':control.get('expires_at'),'news_scoring':'candidate_worker_machine_review',
            'universe_size':70,'weights':{'chart':80,'bigdata':20},
            'delivery_verified':False,'review_key_configured':bool(os.getenv('OPENAI_API_KEY'))}


@app.post('/scanner/chart-news/test-telegram',dependencies=[Depends(authorized)])
def chart_news_test_telegram(data:dict):
    """Explicit diagnostic only, with durable at-most-once delivery attempt."""
    import re
    identity=data.get('test_id','')
    if not isinstance(identity,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{8,80}',identity):
        raise HTTPException(422,'test_id must be 8..80 alphanumeric, underscore or hyphen characters')
    key='chart-news-test:'+identity
    with storage().transaction() as tx:
        previous=tx.get(key)
        if previous: return {**previous,'duplicate':True}
        tx.put(key,{'status':'attempting','test_id':identity})
    try:
        send_telegram('Market Forge 연결 테스트\n실제 매매 신호가 아닙니다.\nTelegram 연결 점검 중입니다.\n테스트 ID: '+identity)
        result={'status':'telegram_api_accepted','test_id':identity,'recipient_read_verified':False}
    except Exception:
        result={'status':'uncertain_or_failed','test_id':identity}
    with storage().transaction() as tx: tx.put(key,result)
    return result


@app.get('/scanner/chart-news/worker',dependencies=[Depends(authorized)])
def chart_news_worker():
    from scanner.chart_runtime import worker
    return worker(storage(),send_telegram,now_utc())


@app.post('/scanner/chart-news/control',dependencies=[Depends(authorized)])
def chart_news_control(data:dict):
    from scanner.core import stamp,ET
    now=now_utc()
    if type(data.get('enabled')) is not bool:raise HTTPException(422,'enabled must be boolean')
    try:expiry=stamp(data.get('expires_at',now.isoformat()))
    except (ValueError,TypeError):raise HTTPException(422,'Invalid expires_at') from None
    if data['enabled'] and not 0<(expiry-now).total_seconds()<=86400:
        raise HTTPException(422,'Test must expire within 24 hours')
    with storage().transaction() as tx:
        control={'enabled':data['enabled'],'expires_at':expiry.isoformat(),'updated_at':now.isoformat()}
        tx.put('chart-news-control',control)
    return control


@app.post('/webhook/scanner-v2')
def scanner_v2_webhook(data:dict,background_tasks:BackgroundTasks):
    secret=os.getenv('CHART_NEWS_WEBHOOK_SECRET') or os.getenv('TRADINGVIEW_WEBHOOK_SECRET','')
    if not secret or not isinstance(data.get('secret'),str) or not hmac.compare_digest(data['secret'],secret):
        raise HTTPException(401,'Unauthorized')
    from scanner.live_signals import ingest,delivery
    try:
        now=now_utc()
        result=ingest(storage(),{k:v for k,v in data.items() if k!='secret'},now)
        background_tasks.add_task(delivery,storage(),send_telegram,now)
        return result
    except (ValueError,KeyError,TypeError,OverflowError):
        raise HTTPException(422,'Invalid or stale scanner observation') from None


@app.get('/scanner/v2/worker',dependencies=[Depends(authorized)])
def scanner_v2_worker():
    from scanner.simple.runtime import delivery as simple_delivery
    with storage().transaction() as tx:simple_cfg=tx.get("mf135-control",{})
    if simple_cfg.get("enabled"):
        return {"version":"MF_V13_35","delivery":simple_delivery(storage(),send_telegram,now_utc()),"news_calls":0}
    from scanner.research.runtime import delivery as research_delivery
    with storage().transaction() as tx:research_cfg=tx.get('mf134-control',{})
    if research_cfg.get('enabled'):
        return {'version':'MF_V13_34_SHADOW','delivery':research_delivery(storage(),send_telegram,now_utc()),'news_calls':0}
    from scanner.fast_path import sweep
    sweep(storage(),now_utc())
    from scanner.fast_delivery import delivery as fast_delivery
    with storage().transaction() as tx:fast_cfg=tx.get('mf133-control',{})
    if fast_cfg.get('enabled'):
        return {'version':'MF_V13_33','delivery':fast_delivery(storage(),send_telegram,now_utc()),'news_calls':0}
    from scanner.early_test import delivery as early_delivery, VERSION as EARLY_VERSION
    with storage().transaction() as tx:
        early_control=tx.get('mf132-control',{})
    if early_control.get('enabled'):
        return {'version':EARLY_VERSION,'delivery':early_delivery(storage(),send_telegram,now_utc()),'news_calls':0}
    from scanner.engine_relay import delivery as relay_delivery,VERSION as RELAY_VERSION
    with storage().transaction() as tx:
        relay_control=tx.get('mf131-control',{})
    if relay_control.get('enabled') and relay_control.get('version')==RELAY_VERSION:
        return {'version':RELAY_VERSION,'delivery':relay_delivery(storage(),send_telegram,now_utc()),'news_calls':0}
    from scanner.live_runtime import worker
    return worker(storage(),send_telegram,now_utc())


@app.get('/scanner/v2/status',dependencies=[Depends(authorized)])
def scanner_v2_status():
    from scanner.live_runtime import status
    return status(storage(),now_utc())


@app.post('/scanner/v2/control',dependencies=[Depends(authorized)])
def scanner_v2_control(data:dict):
    with storage().transaction() as tx:
        if data.get('enabled') and tx.get('mf133-control',{}).get('enabled'):
            raise HTTPException(409,'Disable V13.33 before enabling legacy alerts')
    from scanner.live_signals import VERSION
    if type(data.get('enabled')) is not bool:raise HTTPException(422,'enabled must be boolean')
    control={'enabled':data['enabled'],'version':VERSION,'schedule':'every_trading_day','updated_at':now_utc().isoformat()}
    with storage().transaction() as tx:
        if data['enabled'] and tx.get('mf132-control',{}).get('enabled'):
            raise HTTPException(409,'Disable EARLY test before enabling legacy alerts')
        if data['enabled'] and tx.get('mf131-control',{}).get('enabled'):
            raise HTTPException(409,'Disable V13.31 before enabling legacy alerts')
        tx.put('mf130-control',control)
    return control


@app.post('/webhook/scanner-v3')
def scanner_v3_webhook(data:dict,background_tasks:BackgroundTasks):
    secret=os.getenv('CHART_NEWS_WEBHOOK_SECRET') or os.getenv('TRADINGVIEW_WEBHOOK_SECRET','')
    if not secret or not isinstance(data.get('secret'),str) or not hmac.compare_digest(data['secret'],secret):
        raise HTTPException(401,'Unauthorized')
    if data.get('source')=='MF_V13_33':
        from scanner.fast_path import ingest
        from scanner.fast_delivery import delivery
        try:
            now=now_utc()
            result=ingest(storage(),{k:v for k,v in data.items() if k!='secret'},now)
            background_tasks.add_task(delivery,storage(),send_telegram,now)
            return result
        except (ValueError,KeyError,TypeError,OverflowError):
            raise HTTPException(422,'Invalid fast-path observation') from None
    if data.get('source')=='MF_V13_32':
        from scanner.early_test import ingest,delivery
    else:
        from scanner.engine_relay import ingest,delivery
    try:
        now=now_utc()
        result=ingest(storage(),{k:v for k,v in data.items() if k!='secret'},now)
        background_tasks.add_task(delivery,storage(),send_telegram,now)
        return result
    except (ValueError,KeyError,TypeError,OverflowError):
        raise HTTPException(422,'Invalid or stale chart-engine observation') from None


@app.get('/scanner/v3/status',dependencies=[Depends(authorized)])
def scanner_v3_status():
    from scanner.engine_relay import status
    return status(storage(),now_utc())


@app.post('/scanner/v3/control',dependencies=[Depends(authorized)])
def scanner_v3_control(data:dict):
    with storage().transaction() as tx:
        if data.get('enabled') and tx.get('mf133-control',{}).get('enabled'):
            raise HTTPException(409,'Disable V13.33 before enabling legacy alerts')
    from scanner.engine_relay import control
    try:
        return control(storage(),data.get('enabled'),now_utc())
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None


@app.middleware('http')
async def private_responses(request,call_next):
    response=await call_next(request)
    if request.url.path.startswith(('/scanner','/tradingview','/webhook')):
        response.headers['Cache-Control']='no-store'
    return response


@app.get('/scanner/v4/status',dependencies=[Depends(authorized)])
def scanner_v4_status():
    from scanner.early_test import status
    return status(storage(),now_utc())

@app.post('/scanner/v4/control',dependencies=[Depends(authorized)])
def scanner_v4_control(data:dict):
    with storage().transaction() as tx:
        if data.get('enabled') and tx.get('mf133-control',{}).get('enabled'):
            raise HTTPException(409,'Disable V13.33 before enabling legacy alerts')
    from scanner.early_test import control
    try:return control(storage(),data.get('enabled'),data.get('test_date',''),now_utc())
    except (ValueError,TypeError):raise HTTPException(422,'Invalid test control or unresolved delivery') from None


@app.get('/scanner/v5/status',dependencies=[Depends(authorized)])
def scanner_v5_status():
    from scanner.fast_delivery import status
    return status(storage(),now_utc())

@app.post('/scanner/v5/control',dependencies=[Depends(authorized)])
def scanner_v5_control(data:dict):
    from scanner.fast_delivery import control
    try:return control(storage(),data.get('enabled'),now_utc())
    except ValueError as exc:raise HTTPException(422,str(exc)) from None

@app.post('/webhook/scanner-v134')
def scanner_v134_webhook(data:dict,background_tasks:BackgroundTasks):
    secret=os.getenv('CHART_NEWS_WEBHOOK_SECRET') or os.getenv('TRADINGVIEW_WEBHOOK_SECRET','')
    if not secret or not isinstance(data.get('secret'),str) or not hmac.compare_digest(data['secret'],secret):
        raise HTTPException(401,'Unauthorized')
    from scanner.research.runtime import ingest,delivery
    try:
        now=now_utc()
        result=ingest(storage(),{k:v for k,v in data.items() if k!='secret'},now)
        background_tasks.add_task(delivery,storage(),send_telegram,now)
        return result
    except (ValueError,KeyError,TypeError,OverflowError):
        raise HTTPException(422,'Invalid or stale research observation') from None

@app.get('/scanner/v134/status',dependencies=[Depends(authorized)])
def scanner_v134_status():
    from scanner.research.runtime import status
    return status(storage(),now_utc())

@app.post('/scanner/v134/control',dependencies=[Depends(authorized)])
def scanner_v134_control(data:dict):
    from scanner.research.runtime import control
    try:return control(storage(),data.get('enabled'),now_utc())
    except ValueError as exc:raise HTTPException(422,str(exc)) from None


@app.post('/webhook/scanner-v135')
def scanner_v135_webhook(data:dict,background_tasks:BackgroundTasks):
    secret=os.getenv('CHART_NEWS_WEBHOOK_SECRET') or os.getenv('TRADINGVIEW_WEBHOOK_SECRET','')
    if not secret or not isinstance(data.get('secret'),str) or not hmac.compare_digest(data['secret'],secret):
        raise HTTPException(401,'Unauthorized')
    from scanner.simple.runtime import ingest,delivery
    try:
        now=now_utc()
        result=ingest(storage(),{k:v for k,v in data.items() if k!='secret'},now)
        background_tasks.add_task(delivery,storage(),send_telegram,now)
        return result
    except (ValueError,KeyError,TypeError,OverflowError):
        raise HTTPException(422,'Invalid closed-bar observation') from None

@app.get('/scanner/v135/status',dependencies=[Depends(authorized)])
def scanner_v135_status():
    from scanner.simple.runtime import status
    return status(storage(),now_utc())

@app.post('/scanner/v135/control',dependencies=[Depends(authorized)])
def scanner_v135_control(data:dict):
    from scanner.simple.runtime import control
    try:return control(storage(),data.get('enabled'),now_utc())
    except ValueError as exc:raise HTTPException(422,str(exc)) from None


# Isolated paper-research path; existing engines remain unchanged.
from scanner.v136_live.web import install as install_v136_research
install_v136_research(app, storage, send_telegram)


# Swing comparison notifications are isolated from intraday paths.
from scanner.swing_compare import install as install_swing_compare
install_swing_compare(app, storage, send_telegram)

from scanner.free_iex import install as install_free_iex
install_free_iex(app, storage, send_telegram)

# Independent pre-open WATCHLIST; no changes to existing entry/exit routes.
from scanner.preopen.runtime import install as install_preopen_watch
install_preopen_watch(app, storage, send_telegram)

# Isolated IEX-only intraday research WATCH. DAY/Swing preserved.
from scanner.intraday_v3 import install as install_intraday_v3
install_intraday_v3(app, storage, send_telegram)

# Authenticated 13:40 Mountain overnight research WATCH, no orders.
from scanner.overnight_watch import install as install_overnight_watch
install_overnight_watch(app, storage, send_telegram)

# Nov 11 one-off post-close IEX 1m A/B vs timestamped 5m Top10 Shadow.
# Research-only, no changes to live Pine/DAY/MC/SCMP/X/SX paths.
from scanner.day_v31_shadow import install as install_day_v31_shadow
install_day_v31_shadow(app, storage, send_telegram)

# Independent post-close Swing WATCH research. No Pine/DAY/Legacy Swing modifications.
from scanner.swing_scanner_shadow import install as install_swing_scanner_shadow
install_swing_scanner_shadow(app,storage,send_telegram)

# Once-after-close bank heartbeat / Swing research delivery audit (research only).
from scanner.swing_delivery_health import install as install_swing_delivery_health
install_swing_delivery_health(app,storage,send_telegram)

# 11/12 one-day forward-observed 5m Scanner candidate -> EOD completed-3m proxy study.
# Research only: no Pine/MC/SCMP changes and no live 3m entry alerts.
from scanner.day_v32_shadow import install as install_day_v32_shadow
install_day_v32_shadow(app,storage,send_telegram)

# 2026-11-13 only: Early/FLIP/Profit Protection research, never live entry/exit.
from scanner.day_v33_early_flip_shadow import install as install_day_v33_shadow
install_day_v33_shadow(app,storage,send_telegram)

# Nov16 research-only 150-symbol opening flip/freshness; no live entry/exit changes.
from scanner.day_v34_early_flip_freshness import install as install_day_v34_shadow
install_day_v34_shadow(app,storage,send_telegram)

# Opening 07:33/35/40/45 low-volume live directional notices, NOT orders/entries.
# Existing 07:37 radar, hourly scanner and MC/SCMP/X/SX/HX remain separate.
from scanner.early_schedule_shadow import install as install_early_schedule_shadow
install_early_schedule_shadow(app,storage,send_telegram)

# Independent 05:30-07:25 MT extended-options underlying watch (no orders).
from scanner.early_options_0530 import install as install_early_options_0530
install_early_options_0530(app,storage,send_telegram)

# V2.1: 07:40 sent-only premarket recheck + independently monitored Flip WATCH.
# 5m scanner and existing Pine/MC/SCMP/X/SX/HX are not modified by this module.
from scanner.v21_direction import install as install_v21_direction
install_v21_direction(app,storage,send_telegram)

# V2.2: sent-only, research-only 3x1-minute weakening shadow. No Telegram.
from scanner.v22_weakness_shadow import install as install_v22_weakness_shadow
install_v22_weakness_shadow(app,storage)

from scanner.technical_shadow import install as install_technical_shadow
install_technical_shadow(app, storage)

from scanner.catalyst_watch import install as install_catalyst_watch
install_catalyst_watch(app, storage, send_telegram)
