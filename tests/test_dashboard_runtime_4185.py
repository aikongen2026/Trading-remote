import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
import control_server as cs
from trade_health import entry_control_allows, order_audit
from saxo_sim import SaxoSimEngine, SaxoHttpError

class DashboardRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name,value in [('CONTROL_PATH',Path(self.tmp.name)/'control.json'),('STATUS_PATH',Path(self.tmp.name)/'status.json'),('AUTH_REQUIRED',False),('PUBLIC_MODE',False)]:
            p=patch.object(cs,name,value);p.start();self.addCleanup(p.stop)
        cs.safe_write_json(cs.CONTROL_PATH,{'market_mode':'auto','armed':True,'paused':False,'kill':False})
        cs.safe_write_json(cs.STATUS_PATH,{'market_mode':'auto','paper':True,'auth_ok':True,'symbols':{'AEP':{'pos_qty':2}}})
        self.client=cs.app.test_client()
    def test_saved_market_distinct_from_motor(self):
        r=self.client.post('/api/control',json={'market_mode':'stocks'})
        self.assertEqual(r.status_code,200)
        s=self.client.get('/api/status').get_json()
        self.assertEqual(s['market_mode'],'auto')
        self.assertEqual(s['selected_control']['market_mode'],'stocks')
        self.assertEqual(s['selected_control']['control_revision'],r.get_json()['control_revision'])
    def test_invalid_and_cross_origin_control(self):
        self.assertEqual(self.client.post('/api/control',json={'market_mode':'bad'}).status_code,400)
        self.assertEqual(self.client.post('/api/control',json={'market_mode':'stocks'},headers={'Origin':'https://other.example'}).status_code,403)
        self.assertEqual(cs.safe_read_json(cs.CONTROL_PATH,{})['market_mode'],'auto')
    def test_emergency_stop_not_cleared_by_start(self):
        self.client.post('/api/control',json={'kill':True})
        self.assertEqual(self.client.post('/api/control',json={'armed':True,'paused':False}).status_code,409)
    def test_dry_run_no_control_mutation(self):
        old=cs.CONTROL_PATH.read_bytes()
        self.assertEqual(self.client.post('/api/test_buy',json={'symbol':'AEP','qty':1}).status_code,409)
        r=self.client.post('/api/test_sell_all',json={'symbol':'AEP','dry_run':True})
        self.assertEqual(r.status_code,200)
        self.assertFalse(r.get_json()['order_sent'])
        self.assertEqual(old,cs.CONTROL_PATH.read_bytes())
    def test_entry_control_change(self):
        c={'armed':True,'paused':False,'kill':False,'market_mode':'auto'}
        self.assertTrue(entry_control_allows(c,'CRYPTO','auto'))
        self.assertFalse(entry_control_allows({**c,'market_mode':'stocks'},'CRYPTO','auto'))
        self.assertFalse(entry_control_allows({**c,'kill':True},'CRYPTO','auto'))
    def test_snapshot_audit(self):
        rows=[{'id':'1','client_order_id':'a','status':'rejected','updated_at':99},{'id':'2','client_order_id':'a','status':'partially_filled','updated_at':99}]
        a=order_audit(rows,[],100,True)
        self.assertEqual((a['rejected_24h'],a['partially_filled_open'],a['duplicate_client_ids']),(1,1,1))
        self.assertFalse(order_audit(rows,[],100,False)['verified'])
    def test_saxo_data_denial_not_account_denial(self):
        sx=SaxoSimEngine(self.tmp.name)
        sx.account_connected=True;sx.poll_phase='PRICES'
        self.assertEqual(sx.failure_status(SaxoHttpError(403,'/trade/v1/infoprices/list'))['state'],'DATA_ACCESS_DENIED')
        sx.poll_phase='ACCOUNT'
        self.assertFalse(sx.failure_status(SaxoHttpError(403,'/port/v1/accounts/me'))['account_connected'])
