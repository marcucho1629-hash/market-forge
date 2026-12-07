"""Relay chart-engine events; never synthesize an entry from a score."""
import hashlib,json
from datetime import timedelta
from .delivery_class import SignalClass, TRADINGVIEW_ACTIONS
from .core import stamp, ET
from .calendar import current_session
from .live_signals import normalize as legacy_normalize, VERSION as LEGACY, DENVER
from .store import drain

VERSION = 'MF_V13_31'
ACTIONS = {'MC': 'LONG', 'SCMP': 'SHORT', 'CTN_UP': 'LONG', 'CTN_DOWN': 'SHORT'}

def control(store, enabled, now):
    if type(enabled) is not bool: raise ValueError('enabled must be boolean')
    with store.transaction() as tx:
        if enabled:
            if tx.get("mf132-control",{}).get("enabled"):
                raise ValueError("Disable EARLY test before enabling V13.31")
            # Cutover only outside the session: no in-flight legacy lifecycle is dropped.
            session, market_open = current_session(now)
            if market_open: raise ValueError('cutover requires a closed market')
            if tx.execute("SELECT id FROM mf_outbox WHERE status='attempting' AND id LIKE ? LIMIT 1",('mf130:%',)).fetchone():
                raise ValueError('legacy delivery needs reconciliation')
            old=tx.get('mf130-control',{})
            tx.put('mf130-control',{**old,'enabled':False,'updated_at':now.isoformat()})
            tx.execute("UPDATE mf_outbox SET status='expired' WHERE status='pending' AND id LIKE ?",('mf130:%',))
        else:
            tx.execute("UPDATE mf_outbox SET status='expired' WHERE status='pending' AND id LIKE ?",('mf131:%',))
        value={'enabled':enabled,'version':VERSION,'updated_at':now.isoformat(),'schedule':'every_trading_day','policy':'chart_events_only'}
        tx.put('mf131-control',value)
    return value

def status(store, now):
    session, market_open=current_session(now)
    with store.transaction() as tx:
        cfg=tx.get('mf131-control',{})
        banks={str(i):tx.get('mf131-bank:'+str(i)) for i in range(1,8)}
        counts={}
        for state,payload in tx.execute("SELECT status,payload FROM mf_outbox WHERE id LIKE ?",('mf131:%',)).fetchall():
            if stamp(json.loads(payload)['detected_at']).astimezone(ET).date().isoformat()==session['date']:
                counts[state]=counts.get(state,0)+1
        return {'version':VERSION,'control':cfg,'banks':banks,'session':session,'market_open':market_open,
                'legacy_enabled':tx.get('mf130-control',{}).get('enabled',False),'delivery_today':counts,
                'default_mode':'shadow','entry_source':'chart_mc/chart_scmp','independent_momentum':False,
                'score_gate':False,'news_gate':False,'batch_interval_seconds':15}

def normalize(data, now):
    if data.get('source') != VERSION or data.get('schema_version') != 3:
        raise ValueError('unsupported relay version')
    kind, rows = legacy_normalize({**data, 'source': LEGACY, 'schema_version': 2}, now)
    for r in rows:
        # The new producer supplies actual plot booleans, not remapped C/MP/CMP.
        for key in ('chart_mc', 'chart_scmp', 'chart_ctn_up', 'chart_ctn_down'):
            if type(r.get(key)) is not bool: raise ValueError('missing chart flag')
        if r.get('chart_exit') not in ('', 'X', 'HX', 'SX'): raise ValueError('invalid chart exit')
        if r.get('chart_exit_side') not in (-1, 0, 1): raise ValueError('invalid exit side')
        if r.get('feed') != 'BATS:'+r['ticker']:
            raise ValueError('explicit feed required')
    return kind, rows

def signal_id(r, action):
    return 'mf131:' + hashlib.sha256((r['feed']+'|5|'+r['bar_start']+'|'+action).encode()).hexdigest()

def ingest(store, data, now):
    kind, rows = normalize(data, now)
    session, market_open = current_session(now)
    decisions = []
    with store.transaction() as tx:
        control = tx.get('mf131-control', {})
        enabled = control.get('enabled') is True and control.get('version') == VERSION
        for r in rows:
            actions = []
            if r['chart_exit']: actions.append(r['chart_exit'])
            for flag, code in [('chart_mc','MC'), ('chart_scmp','SCMP'), ('chart_ctn_up','CTN_UP'), ('chart_ctn_down','CTN_DOWN')]:
                if r[flag]: actions.append(code)
            # Keep every input field needed to explain absence/presence of a message.
            rowlog = {'ticker':r['ticker'], 'received_at':now.isoformat(), 'observation':r, 'events':[]}
            for action in actions:
                identity = signal_id(r, action)
                prior = tx.get(identity)
                if prior:
                    if kind == 'closed':
                        first_confirmation = not prior.get('confirmed') and not prior.get('confirmed_at')
                        prior['confirmed_at'] = now.isoformat(); tx.put(identity, prior)
                        if first_confirmation and enabled and market_open and action in TRADINGVIEW_ACTIONS:
                            tx.enqueue(identity + ':subscriber', {
                                'text': f'⚡ {r["ticker"]} {action} · 5분봉 확정\n${r["price"]:.2f}',
                                'expires_at': (stamp(r['observed_at']) + timedelta(seconds=30)).isoformat(),
                                'signal_class': SignalClass.TRADINGVIEW, 'subscriber_only': True,
                            })
                    rowlog['events'].append({'id':identity,'action':action,'result':'already_observed'})
                    continue
                event = {'id':identity,'action':action,'ticker':r['ticker'],'feed':r['feed'],
                         'bar_start':r['bar_start'],'detected_at':r['observed_at'],
                         'received_at':now.isoformat(),'price':r['price'],'confirmed':kind=='closed',
                         'result':'queued' if enabled and market_open else 'shadow' if market_open else 'outside_session'}
                if enabled and market_open:
                    side = ACTIONS.get(action, 'LONG' if r['chart_exit_side']==1 else 'SHORT' if r['chart_exit_side']==-1 else '')
                    code = 'X' if action in ('X','HX','SX') else 'CTN' if action.startswith('CTN') else action
                    icon = '✖' if code=='X' else '↗' if code=='CTN' else '⚡'
                    direction = '상승' if side=='LONG' else '하락' if side=='SHORT' else ''
                    label = '5분봉 확정' if kind=='closed' else '미확정'
                    at = stamp(r['observed_at']).astimezone(DENVER).strftime('%H:%M:%S')
                    text = f'{icon} {r["ticker"]} {code} · {direction}\n${r["price"]:.2f} · 차트 엔진 {action}\n감지 {at} 덴버 · {label}'
                    tx.enqueue(identity, {'text':text, 'expires_at':(stamp(r['observed_at'])+timedelta(seconds=30)).isoformat(), **event,
                                          'signal_class': SignalClass.TRADINGVIEW
                                          if kind == 'closed' and action in TRADINGVIEW_ACTIONS else None})
                tx.put(identity,event)
                tx.event(identity,session['date'],{'source':'mf131_event',**event})
                rowlog['events'].append(event)
            # Record closed-bar rejection without turning it into a fictitious chart X.
            if kind=='closed':
                for action in ('MC','SCMP'):
                    identity = signal_id(r,action); prior = tx.get(identity)
                    if prior and action not in actions:
                        prior['closed_validation']='not_present_at_close';prior['validated_at']=now.isoformat();tx.put(identity,prior)
                        rowlog['events'].append({'id':identity,'action':action,'result':'not_present_at_close'})
            decisions.append(rowlog)
        digest=hashlib.sha256((str(data)+now.isoformat()).encode()).hexdigest()
        tx.event('mf131-observation:'+digest,session['date'],{'source':'mf131','received_at':now.isoformat(),'kind':kind,'decisions':decisions})
        if type(data.get('bank')) is int and 1<=data['bank']<=7:
            tx.put('mf131-bank:'+str(data['bank']),{'received_at':now.isoformat(),'kind':kind,'feeds':[r['feed'] for r in rows]})
    return {'status':'ok','mode':'live' if enabled else 'shadow','decisions':decisions}

def delivery(store, send, now, clock=None):
    with store.transaction() as tx:
        if not tx.get('mf131-control',{}).get('enabled'): return []
    results=drain(store,send,limit=70,prefix='mf131:',clock=clock)
    with store.transaction() as tx:
        for result in results:
            event=tx.get(result['id'],{})
            tx.event('mf131-delivery:'+result['id'],now.astimezone(ET).date().isoformat(),{'source':'mf131_delivery','detected_at':event.get('detected_at'),'received_at':event.get('received_at'),**result})
    return results
