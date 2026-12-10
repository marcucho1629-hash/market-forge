"""Transactional journal. SQLite is LOCAL ONLY; PostgreSQL for serverless deployments."""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .delivery_class import ClassifiedMessage

class TelegramEntryFiltered:
    """Explicit outbox result: no Telegram API call was attempted."""


TOP20_ENTRY_FILTERED = TelegramEntryFiltered()


SCHEMA = '''
CREATE TABLE IF NOT EXISTS mf_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mf_events (id TEXT PRIMARY KEY, session TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS mf_events_session ON mf_events(session);
CREATE TABLE IF NOT EXISTS mf_outbox (id TEXT PRIMARY KEY, status TEXT NOT NULL, payload TEXT NOT NULL);
'''


class Store:
    def __init__(self, url, *, connection_parameters=None):
        self.url = url
        self.connection_parameters = connection_parameters
        self.pg = url.startswith(('postgres://','postgresql://'))
        if os.getenv('VERCEL') and not self.pg:
            raise RuntimeError('Vercel requires durable PostgreSQL SCANNER_DATABASE_URL')

    def connect(self, **kwargs):
        import psycopg
        if self.connection_parameters is not None:
            return psycopg.connect(**self.connection_parameters, **kwargs)
        return psycopg.connect(self.url, connect_timeout=10, **kwargs)

    @contextmanager
    def transaction(self):
        if self.pg:
            conn = self.connect()
        else:
            conn = sqlite3.connect(self.url, timeout=15, isolation_level=None)
        try:
            if not self.pg:
                conn.execute('BEGIN IMMEDIATE')
            else:
                # Serialize scanner state/ranking across concurrent serverless invocations.
                conn.execute('SELECT pg_advisory_xact_lock(728541902)')
            for statement in SCHEMA.split(';'):
                if statement.strip(): conn.execute(statement)
            yield Transaction(conn, self.pg)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


class Transaction:
    def __init__(self, conn, pg):
        self.conn,self.pg=conn,pg

    def execute(self, sql, args=()):
        return self.conn.execute(sql.replace('?', '%s') if self.pg else sql,args)

    def get(self,key,default=None):
        row=self.execute('SELECT value FROM mf_kv WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self,key,value):
        self.execute('INSERT INTO mf_kv(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (key,json.dumps(value,allow_nan=False)))

    def event(self,id,session,payload):
        self.execute('INSERT INTO mf_events(id,session,payload) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',
                     (id,session,json.dumps(payload,allow_nan=False)))

    def events(self,session):
        return [json.loads(x[0]) for x in self.execute('SELECT payload FROM mf_events WHERE session=? ORDER BY id',(session,)).fetchall()]

    def enqueue(self,id,payload):
        self.execute('INSERT INTO mf_outbox(id,status,payload) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',
                     (id,'pending',json.dumps(payload)))


def drain(store,send,limit=5,prefix=None,now=None,clock=None):
    """At-most-once attempt. Ambiguous Telegram timeouts require manual reconciliation.

    Never resend an attempted message automatically: Telegram has no idempotency key.
    """
    clock = clock or (lambda: datetime.now(timezone.utc))
    results=[]
    for _ in range(limit):
        with store.transaction() as tx:
            if prefix is None:
                row=tx.execute("SELECT id,payload FROM mf_outbox WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
            else:
                row=tx.execute("SELECT id,payload FROM mf_outbox WHERE status='pending' AND id LIKE ? ORDER BY id LIMIT 1",(prefix+'%',)).fetchone()
            if not row: break
            id,payload=row
            decoded=json.loads(payload)
            suppression = None
            if id.startswith('preopen-watch-v1:') and id.endswith(':watchlist'):
                suppression = 'internal_only'
            elif id.endswith(':subscriber') and decoded.get('subscriber_only'):
                suppression = 'legacy_confirmation_retired'
            if suppression:
                tx.execute("UPDATE mf_outbox SET status='skipped' WHERE id=?",(id,))
                tx.put('telegram:delivery:'+id, {
                    'private': {'status': suppression}, 'subscriber': {'status': suppression},
                })
                results.append({'id':id,'status':'skipped'})
                continue
            expiry=decoded.get('expires_at')
            if (not expiry and id.startswith('scanner:')
                    and id.split(':', 2)[1] < (now or clock()).astimezone(ZoneInfo('America/New_York')).date().isoformat()):
                tx.execute("UPDATE mf_outbox SET status='expired' WHERE id=?",(id,))
                results.append({'id':id,'status':'expired'})
                continue
            if expiry and datetime.fromisoformat(expiry) <= (now or clock()):
                tx.execute("UPDATE mf_outbox SET status='expired' WHERE id=?",(id,))
                results.append({'id':id,'status':'expired'})
                continue
            tx.execute("UPDATE mf_outbox SET status='attempting' WHERE id=?",(id,))
        destination_receipts = {}
        send_started_at = clock().isoformat()
        try:
            text = decoded['text']
            if decoded.get('signal_class'):
                text = ClassifiedMessage(text, decoded['signal_class'],
                                         decoded.get('subscriber_only', False))
            sender = getattr(send, 'subscriber_only', None) if decoded.get('subscriber_only') else send
            if sender is None:
                status = 'skipped'
            else:
                result = sender(text)
                destination_receipts = getattr(result, "destination_receipts", {})
                status = 'filtered_top20' if result is TOP20_ENTRY_FILTERED else 'sent'
        except Exception as exc:
            destination_receipts = getattr(exc, 'destination_receipts', {})
            status='uncertain_or_failed'
        send_completed_at = clock().isoformat()
        with store.transaction() as tx:
            tx.execute('UPDATE mf_outbox SET status=? WHERE id=?',(status,id))
            if isinstance(destination_receipts, dict) and destination_receipts:
                tx.put('telegram:delivery:'+id, destination_receipts)
        results.append({'id':id,'status':status,'send_started_at':send_started_at,'send_completed_at':send_completed_at})
    return results
