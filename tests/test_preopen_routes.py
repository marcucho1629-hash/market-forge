import os
import tempfile
import unittest
from unittest.mock import patch, Mock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scanner.store import Store
from scanner.preopen import runtime as r


class Routes(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(self.tmp.name+'/db');self.send=Mock();self.app=FastAPI()
        r.install(self.app,lambda:self.store,self.send);self.client=TestClient(self.app)
        self.env=patch.dict(os.environ,{'CHART_NEWS_WEBHOOK_SECRET':'local-test-only'})
        self.env.start();self.addCleanup(self.env.stop)

    def post(self,action):
        return self.client.post('/preopen-watch/control',data={'secret':'local-test-only','action':action})

    def test_auth_required(self):
        self.assertEqual(self.client.post('/preopen-watch/worker',json={'secret':'wrong'}).status_code,401)
        self.assertEqual(self.client.post('/preopen-watch/control',data={'secret':'wrong'}).status_code,401)
        self.send.assert_not_called()

    def test_status_does_not_activate_or_send(self):
        self.assertEqual(self.post('status').status_code,200)
        with self.store.transaction() as tx:self.assertIsNone(tx.get(r.PREFIX+'control'))
        self.send.assert_not_called()

    def test_cron_uses_separate_bearer_and_preserves_disabled_state(self):
        with patch.dict(os.environ,{'CRON_SECRET':'local-cron-only'}), patch.object(
                r,'utc',return_value=r.stamp('2026-12-01T14:20:10Z')):
            self.assertEqual(self.client.get('/preopen-watch/worker').status_code,401)
            response=self.client.get('/preopen-watch/worker',
                                     headers={'Authorization':'Bearer local-cron-only'})
        self.assertEqual(response.json(),{'status':'disabled'})
        self.send.assert_not_called()

    def test_enable_requires_data_and_telegram(self):
        self.assertEqual(self.post('enable').status_code,409)
        with self.store.transaction() as tx:
            tx.put(r.PREFIX+'probe',dict(at=r.utc().isoformat(),config_hash=r.config_hash(r.config()),counts={'DATA_PRESENT':150}))
        self.assertEqual(self.post('enable').status_code,409)
        self.assertEqual(self.post('connect').status_code,200)
        self.assertEqual(self.post('enable').status_code,200)
        with self.store.transaction() as tx:self.assertTrue(tx.get(r.PREFIX+'control')['enabled'])

    def test_sip_capture_preserves_iex_seed_and_default_config(self):
        now = r.stamp('2026-12-03T14:19:01Z')
        today = {'date': '2026-12-03', 'open': '09:30', 'close': '16:00'}
        prior = dict(today, date='2026-12-02')
        with self.store.transaction() as tx:
            tx.put(r.PREFIX+'control', {'enabled': True})
        with patch.dict(os.environ, {'PREOPEN_MARKET_DATA_FEED': 'sip'}), patch.object(
                r, 'session_info', return_value=(today, prior)), patch.object(
                r, 'batches', return_value=[]) as batches:
            self.assertEqual(r.worker(self.store, self.send, now)['status'], 'captured')
        seed_call, session_call = batches.call_args_list
        self.assertEqual(seed_call.args[3:], (['5Min'],))
        self.assertEqual(session_call.args[3:], (['1Min', '5Min'], 'sip'))
        with self.store.transaction() as tx:
            keys = tx.get(r.PREFIX+'2026-12-03:captures')
            snapshot = tx.get(keys[0])
        self.assertNotEqual(snapshot['config_hash'], r.config_hash(r.config()))
        self.send.assert_not_called()

    def test_preview_enable_requires_real_sip_data_and_never_enqueues(self):
        now=r.stamp('2026-12-03T14:20:01Z')
        prior={'date':'2026-12-02','open':'09:30','close':'16:00'}
        today=dict(prior,date='2026-12-03')
        opened,_=r.bounds(prior)
        bars=[dict(t=(opened+r.timedelta(minutes=i)).isoformat(),o=500,c=500,
                   h=501,l=499,v=100,n=1,vw=500) for i in range(5)]
        headers={'Authorization':'Bearer local-cron-only'}
        path='/preopen-watch/preview-enable'
        with patch.dict(os.environ,{'CRON_SECRET':'local-cron-only','VERCEL_ENV':'production'}):
            self.assertEqual(self.client.post(path,headers=headers).status_code,404)
        with patch.dict(os.environ,{'CRON_SECRET':'local-cron-only','VERCEL_ENV':'preview',
                                    'PREOPEN_MARKET_DATA_FEED':'sip'}), patch.object(
                r,'utc',return_value=now), patch.object(r,'session_info',return_value=(today,prior)), \
                patch.object(r,'fetch',side_effect=[{'SPY':bars[:-1]},{'SPY':bars}]) as fetch:
            self.assertEqual(self.client.post(path).status_code,401)
            self.assertEqual(self.client.post(path,headers=headers).status_code,503)
            with self.store.transaction() as tx:
                self.assertIsNone(tx.get(r.PREFIX+'control'))
            result=self.client.post(path,headers=headers)
            self.assertEqual(result.json(),dict(status='enabled',feed='sip',records=5,telegram_enabled=False))
            fetch.assert_called_with(['SPY'],'1Min',opened,opened+r.timedelta(minutes=5),'sip')
            self.assertEqual(self.post('connect').status_code,403)
            report=dict(selected=[],quality_counts={})
            with patch.object(r,'build_report',return_value=report):
                result=self.client.get('/preopen-watch/worker',headers=headers).json()
            self.assertEqual(result['status'],'finalized')
            self.assertEqual(result['delivery'],[])
        with self.store.transaction() as tx:
            self.assertTrue(tx.get(r.PREFIX+'control')['enabled'])
            self.assertEqual(tx.get(r.PREFIX+today['date']+':report'),report)
            self.assertEqual(tx.execute('SELECT COUNT(*) FROM mf_outbox').fetchone()[0],0)
        self.send.assert_not_called()

    def test_connect_once_and_disable(self):
        self.post('connect');self.post('connect');self.assertEqual(self.send.call_count,1)
        self.post('disable')
        with self.store.transaction() as tx:self.assertFalse(tx.get(r.PREFIX+'control')['enabled'])


if __name__=='__main__':unittest.main()
