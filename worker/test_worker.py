import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from worker import Journal, execute_item, run_loop, run_supervised_loop, run_render_ping, RENDER_PING_SECONDS, KEEPALIVE_SECONDS
from common import API, ConnectionFailure, HTTPFailure
from worker_entry import _execute_inventory_sync
from homs_adapter import HomsAdapter, parse_stock, validate_profile

ITEM={'id':'test-item','attempt_id':'attempt-1','manager_name':'TEST','material_code':'123','quantity':2}

class FakeAPI:
    def __init__(self, fail=None, items=(), reconcile=None):
        self.calls=[];self.fail=fail;self.items=list(items);self.finished=False;self.reconcile=reconcile or {}
    def post(self,path,body):
        self.calls.append(path)
        if path.endswith('/'+str(self.fail)):raise RuntimeError('simulated lost response')
        if path=='claim':return {'item':self.items.pop(0)}
        if path=='batch/finish':self.finished=True;return {'paused':True,'batch_active':False}
        return {}
    def get(self,path):
        if path.endswith('/reconcile'):return self.reconcile
        return {'paused':False,'batch_active':True,'batch_remaining':len(self.items),
                'worker_protocol':3,'blocked':None,'items':self.items[:]}

class FakeAdapter:
    def __init__(self):self.clicks=0
    def ensure_session(self):pass
    def prepare(self,item):pass
    def verify(self,item):pass
    def show_admin(self,refresh=False):pass
    def submit_once(self,item):
        self.clicks+=1
        return {'source':'homs-ui-return','manager_name':item['manager_name'],
                'material_code':item['material_code'],'quantity':item['quantity']}

class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.journal=Journal(Path(self.tmp.name)/'journal.sqlite')
    def tearDown(self):self.journal.db.close();self.tmp.cleanup()
    def run_case(self,fail=None):
        api=FakeAPI(fail);adapter=FakeAdapter()
        with patch('builtins.input',side_effect=AssertionError('normal flow must not prompt')):
            if fail:
                with self.assertRaises(RuntimeError):execute_item(api,adapter,self.journal,ITEM)
            else:execute_item(api,adapter,self.journal,ITEM)
            with self.assertRaises(RuntimeError):execute_item(api,adapter,self.journal,ITEM)
        return adapter.clicks
    def test_lost_begin_never_clicks(self):self.assertEqual(self.run_case('begin'),0)
    def test_lost_complete_never_resubmits(self):self.assertEqual(self.run_case('complete'),1)
    def test_success_without_input_never_resubmits(self):self.assertEqual(self.run_case(),1)
    def test_admin_confirmed_non_release_allows_safe_retry(self):
        old={**ITEM,'attempt_id':'attempt-old'}
        self.journal.record(old,'needs_review')
        confirmed=int(time.time()*1000)+10000
        api=FakeAPI(reconcile={'confirmed_not_submitted_at':confirmed,'event_id':77})
        adapter=FakeAdapter()
        retry={**ITEM,'attempt_id':'attempt-new'}
        execute_item(api,adapter,self.journal,retry)
        self.assertEqual(adapter.clicks,1)
        row=self.journal.db.execute("SELECT attempt_id,phase FROM attempts WHERE item_id=?",(ITEM['id'],)).fetchone()
        self.assertEqual(row,('attempt-new','completed'))

    def test_stale_non_release_confirmation_does_not_clear_newer_local_block(self):
        self.journal.record(ITEM,'needs_review')
        api=FakeAPI(reconcile={'confirmed_not_submitted_at':1,'event_id':1})
        adapter=FakeAdapter()
        with self.assertRaises(RuntimeError):
            execute_item(api,adapter,self.journal,{**ITEM,'attempt_id':'attempt-new'})
        self.assertEqual(adapter.clicks,0)

    def test_local_journal_collision_does_not_kill_live_worker(self):
        api=FakeAPI(items=[ITEM]);adapter=FakeAdapter();waits=[]
        self.journal.record(ITEM,'completed')
        run_loop(
            api,adapter,self.journal,
            sleep=lambda seconds:waits.append(seconds),
            stop=lambda:any(c.endswith('/review') for c in api.calls) and bool(waits)
        )
        self.assertEqual(adapter.clicks,0)
        self.assertTrue(any(c.endswith('/review') for c in api.calls))
        self.assertTrue(waits)
    def test_batch_processes_all_captured_items(self):
        api=FakeAPI(items=[ITEM,{**ITEM,'id':'second','attempt_id':'attempt-2'}]);adapter=FakeAdapter()
        sleeps=[]
        with patch('builtins.input',side_effect=AssertionError('unexpected input')):
            run_loop(api,adapter,self.journal,poll_seconds=2,sleep=lambda seconds:sleeps.append(seconds),stop=lambda:adapter.clicks==2)
        self.assertIn(2,sleeps)
        self.assertEqual(self.journal.db.execute("SELECT count(*) FROM attempts WHERE phase='completed'").fetchone()[0],2)
    def test_homs_session_failure_waits_and_recovers(self):
        api=FakeAPI(items=[ITEM]);adapter=FakeAdapter();checks={'count':0};sleeps=[]
        def flaky_session():
            checks['count']+=1
            if checks['count']==1:raise RuntimeError('HOMS 재고조회 화면을 확인할 수 없습니다.')
        adapter.ensure_session=flaky_session
        run_loop(api,adapter,self.journal,poll_seconds=5,sleep=lambda seconds:sleeps.append(seconds),stop=lambda:adapter.clicks==1)
        self.assertGreaterEqual(checks['count'],2)
        self.assertEqual(adapter.clicks,1)
        self.assertIn(5,sleeps)
    def test_idle_without_batch_never_claims(self):
        api=FakeAPI(items=[ITEM]);api.get=lambda _:{'paused':True,'batch_active':False,'batch_remaining':0,'worker_protocol':3,'blocked':None,'items':[]}
        adapter=FakeAdapter();ticks=[]
        run_loop(api,adapter,self.journal,poll_seconds=2,sleep=lambda seconds:ticks.append(seconds),stop=lambda:len(ticks)==2)
        self.assertEqual(ticks,[20,20])
        self.assertEqual(api.calls.count('heartbeat'),1)
        self.assertEqual(adapter.clicks,0);self.assertNotIn('claim',api.calls)
    def test_empty_active_batch_finishes(self):
        api=FakeAPI();adapter=FakeAdapter();ticks=[]
        run_loop(api,adapter,self.journal,sleep=lambda _:ticks.append(1),stop=lambda:api.finished)
        self.assertTrue(api.finished);self.assertIn('batch/finish',api.calls)
    def test_idle_disconnect_recovers(self):
        api=FakeAPI(items=[ITEM]);get=api.get;calls=[]
        def reconnect(path):
            calls.append(path)
            if len(calls)==1:raise ConnectionFailure('offline')
            return get(path)
        api.get=reconnect;adapter=FakeAdapter()
        run_loop(api,adapter,self.journal,sleep=lambda _:None,stop=lambda:adapter.clicks==1)
        self.assertEqual(adapter.clicks,1)
    def test_blocked_batch_waits_before_claim(self):
        api=FakeAPI(items=[ITEM]);states=iter([
            {'batch_active':True,'batch_remaining':1,'blocked':{'status':'needs_review'},'items':[ITEM]},
            {'batch_active':True,'batch_remaining':1,'blocked':None,'items':[ITEM]}])
        api.get=lambda _:dict(next(states),worker_protocol=3,paused=False)
        adapter=FakeAdapter();waits=[]
        run_loop(api,adapter,self.journal,sleep=lambda _:waits.append(adapter.clicks),stop=lambda:adapter.clicks==1)
        self.assertEqual(waits[:1],[0]);self.assertEqual(api.calls.count('claim'),1)
    def test_uncertain_claim_waits_without_click_or_duplicate(self):
        api=FakeAPI(items=[ITEM]);post=api.post;claims={'count':0}
        def uncertain(path,body):
            if path=='claim':
                claims['count']+=1
                raise ConnectionFailure('response lost')
            return post(path,body)
        api.post=uncertain;adapter=FakeAdapter();waits=[]
        run_loop(api,adapter,self.journal,sleep=lambda seconds:waits.append(seconds),stop=lambda:claims['count']>=2)
        self.assertEqual(adapter.clicks,0)
        self.assertGreaterEqual(claims['count'],2)
        self.assertTrue(waits)
    def test_submit_failure_keeps_loop_alive_and_marks_review(self):
        api=FakeAPI(items=[ITEM]);adapter=FakeAdapter();waits=[]
        def bad(_):
            adapter.clicks+=1
            raise RuntimeError('HOMS submit failed')
        adapter.submit_once=bad
        run_loop(
            api,adapter,self.journal,
            sleep=lambda seconds:waits.append(seconds),
            stop=lambda:any(c.endswith('/review') for c in api.calls) and bool(waits)
        )
        self.assertEqual(adapter.clicks,1)
        self.assertTrue(any(c.endswith('/review') for c in api.calls))
        self.assertFalse(any(c.endswith('/complete') for c in api.calls))
        self.assertTrue(waits)
    def test_empty_batch_inventory_sync_completes_once(self):
        class EmptyBatchAPI:
            def __init__(self):self.calls=[]
            def post(self,path,body):
                self.calls.append((path,body))
                if path=='inventory-sync':return {'status':'completed','count':0}
                raise AssertionError(path)
        api=EmptyBatchAPI()
        result=_execute_inventory_sync(
            api,FakeAdapter(),
            {'scope':'batch','request_id':'sync-empty','material_codes':[]},
            {}
        )
        self.assertTrue(result)
        self.assertEqual(api.calls,[('inventory-sync',{'request_id':'sync-empty','items':[]})])

    def test_empty_batch_inventory_sync_legacy_server_stops_retry_loop(self):
        class LegacyBatchAPI:
            def __init__(self):self.calls=[]
            def post(self,path,body):
                self.calls.append((path,body))
                if path=='inventory-sync':raise HTTPFailure(400)
                if path=='inventory-sync/fail':return {'status':'failed'}
                raise AssertionError(path)
        api=LegacyBatchAPI()
        result=_execute_inventory_sync(
            api,FakeAdapter(),
            {'scope':'batch','request_id':'sync-legacy','material_codes':[]},
            {}
        )
        self.assertTrue(result)
        self.assertEqual([path for path,_ in api.calls],['inventory-sync','inventory-sync/fail'])

    def test_supervisor_recovers_unexpected_loop_error_without_closing_session(self):
        api=FakeAPI();adapter=FakeAdapter();waits=[]
        with patch('worker.run_loop',side_effect=[ValueError('bad server payload'),None]) as monitored:
            run_supervised_loop(
                api,adapter,self.journal,{},poll_seconds=5,
                sleep=lambda seconds:waits.append(seconds)
            )
        self.assertEqual(monitored.call_count,2)
        self.assertEqual(waits,[5])

    def test_supervisor_keeps_protocol_mismatch_fatal(self):
        api=FakeAPI();adapter=FakeAdapter()
        with patch('worker.run_loop',side_effect=RuntimeError('서버/회사 PC 코드 버전이 맞지 않습니다. 최신 worker를 다시 받아주세요.')):
            with self.assertRaises(RuntimeError):
                run_supervised_loop(
                    api,adapter,self.journal,{},poll_seconds=5,
                    sleep=lambda _:self.fail('fatal protocol mismatch must not retry')
                )

    def test_legacy_server_protocol_stops(self):
        api=FakeAPI();api.get=lambda _:{'paused':False,'batch_active':True,'batch_remaining':1,'worker_protocol':2,'blocked':None,'items':[ITEM]}
        with self.assertRaises(RuntimeError):run_loop(api,FakeAdapter(),self.journal)
        self.assertNotIn('claim',api.calls)
    def test_unknown_stock_and_profile_block(self):
        self.assertEqual(parse_stock('1,000'),1000)
        for value in ['-1','stock(5)','N/A','1 2','1,0']:
            with self.assertRaises(RuntimeError):parse_stock(value)
        with self.assertRaises(RuntimeError):validate_profile({})
        good={
            'profile_version':2,'validated_on_company_pc':True,
            'stock_url':'https://homs.biz/stock/stockInquiry','stock_search_css':'#srcGoodId',
            'stock_query_xpath':'//*[@id="query"]','stock_checkbox_xpath':'//*[@id="check_0"]',
            'release_open_xpath':'//*[@id="release"]','receiver_search_css':'#srcReceiverName',
            'quantity_css':'#srcStockCnt_0','release_button_xpath':'//*[@id="submit"]',
            'first_confirm_css':'#_confirmModalOk','second_confirm_css':'#_alertModalOk'
        }
        validate_profile(good)
class KeepaliveTests(unittest.TestCase):
    def test_render_ping_interval_failure_and_stop(self):
        api=Mock()
        api.ping.side_effect=[OSError('offline'), None]
        stopped=Mock()
        stopped.is_set.return_value=False
        stopped.wait.side_effect=[False, True]
        run_render_ping(api,stopped)
        self.assertEqual(api.ping.call_count,2)
        self.assertEqual([c.args[0] for c in stopped.wait.call_args_list],[300,300])
        self.assertEqual(RENDER_PING_SECONDS,300)
        self.assertEqual(KEEPALIVE_SECONDS,300)

    def test_render_ping_stopped_worker_never_sends(self):
        api=Mock();stopped=Mock();stopped.is_set.return_value=True
        run_render_ping(api,stopped)
        api.ping.assert_not_called()

    def test_ping_public_endpoint_never_sends_worker_token(self):
        api=API({'server_url':'https://example.test'},token='secret'*8)
        with patch('common.urllib.request.build_opener') as opener:
            response=opener.return_value.open.return_value.__enter__.return_value
            response.status=200;response.read.return_value=b'pong'
            api.ping()
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url,'https://example.test/ping')
            self.assertIsNone(request.get_header('Authorization'))
            response.read.return_value=b'<html>login</html>'
            with self.assertRaises(RuntimeError):api.ping()

    def test_homs_keepalive_requires_authenticated_response_and_restores_tab(self):
        adapter=HomsAdapter.__new__(HomsAdapter)
        adapter.driver=Mock()
        adapter.driver.current_window_handle='admin'
        adapter.driver.window_handles=['admin','homs']
        adapter.homs_handle='homs'
        adapter.p={'stock_url':'https://homs.biz/stock/stockInquiry','stock_search_css':'#srcGoodId'}
        adapter.driver.execute_async_script.return_value={'ok':False,'reason':'stock-screen'}
        with self.assertRaisesRegex(RuntimeError,'로그인'):
            adapter.keep_alive()
        self.assertEqual([c.args[0] for c in adapter.driver.switch_to.window.call_args_list],['homs','admin'])
        adapter.driver.execute_async_script.return_value={'ok':True,'status':200}
        self.assertTrue(adapter.keep_alive()['ok'])
        adapter.driver.get.assert_not_called()

    def test_homs_does_not_reload_visible_login_page(self):
        adapter=HomsAdapter.__new__(HomsAdapter)
        adapter.driver=Mock()
        adapter.driver.current_url='https://homs.biz/login'
        adapter.show_homs=Mock()
        adapter.driver.execute_script.return_value=True
        with self.assertRaisesRegex(RuntimeError,'로그인'):
            adapter.ensure_session()
        adapter.driver.get.assert_not_called()

if __name__=='__main__':unittest.main()
