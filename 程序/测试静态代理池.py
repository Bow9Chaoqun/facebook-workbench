"""Proxy pool tests use temporary files and mocked/local-only networks."""
import concurrent.futures
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
import 代理转发 as proxy


class ProxyPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'pool.json'
        for patcher in (
            mock.patch.object(proxy, 'PROXY_POOL_CONFIG_PATH', self.path, create=True),
            mock.patch.object(proxy, 'load_proxy_config', return_value=dict(proxy.DEFAULT_PROXY_CONFIG)),
            mock.patch.object(proxy, 'is_registration_task_lock_held', return_value=False),
        ):
            patcher.start(); self.addCleanup(patcher.stop)
        self.text = '127.0.0.1:1080:demo:example\n127.0.0.2:1081:demo:example'

    def save(self, text=None, strategy='round_robin', enabled=True):
        return proxy.save_proxy_pool_config({'enabled': enabled, 'strategy': strategy, 'proxy_text': self.text if text is None else text})

    def test_trim_dedupe_and_equivalent_urls(self):
        cfg = self.save(' \n 127.0.0.1:1080:demo:example \n\n127.0.0.1:1080:demo:example\nsocks5://demo:example@127.0.0.1:1080\n'+self.text)
        self.assertEqual(len(cfg['nodes']), 2)
        self.assertTrue(all(n['status']=='untested' and n['last_checked_at'] is None for n in cfg['nodes']))

    def test_invalid_line_is_numbered_and_save_is_atomic(self):
        self.save(); before = self.path.read_bytes()
        for raw in ['http://127.0.0.1:80', ':1080', '127.0.0.1:99999', '127.0.0.1:1080:u-{session}:pass']:
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, '第 2 行'):
                self.save('127.0.0.1:1080\n'+raw)
            self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaises(ValueError): self.save(strategy='invalid')
        self.assertEqual(self.path.read_bytes(), before)

    def test_untested_and_alive_are_candidates_dead_is_not(self):
        cfg = self.save()
        first, second = cfg['nodes']
        self.assertEqual(proxy.select_pool_proxy()['id'], first['id'])
        proxy.mark_proxy_health(first['id'], False)
        self.assertEqual(proxy.select_pool_proxy()['id'], second['id'])
        proxy.mark_proxy_health(second['id'], True)
        self.assertEqual(proxy.select_pool_proxy()['id'], second['id'])

    def test_round_robin_persists_across_reloads(self):
        cfg=self.save(); ids=[n['id'] for n in cfg['nodes']]
        self.assertEqual([proxy.select_pool_proxy()['id'] for _ in range(5)],ids*2+ids[:1])
        self.assertEqual(proxy.load_proxy_pool_config()['next_index'],5)

    def test_random_strategy_uses_candidates(self):
        cfg=self.save(strategy='random');proxy.mark_proxy_health(cfg['nodes'][0]['id'],False)
        with mock.patch.object(proxy.secrets,'choice',side_effect=lambda values:values[-1]) as choose:
            self.assertEqual(proxy.select_pool_proxy()['id'],cfg['nodes'][1]['id'])
        self.assertEqual(len(choose.call_args.args[0]),1)

    def test_empty_or_all_dead_stops_without_direct_fallback(self):
        cfg=self.save()
        for n in cfg['nodes']:proxy.mark_proxy_health(n['id'],False)
        with self.assertRaises(proxy.ProxyConfigError):proxy.select_pool_proxy()
        self.save('')
        with self.assertRaises(proxy.ProxyConfigError):proxy.select_pool_proxy()
        self.save('',enabled=False)
        self.assertIsNone(proxy.select_pool_proxy())

    def test_save_preserves_health_of_unchanged_endpoints(self):
        cfg=self.save();proxy.mark_proxy_health(cfg['nodes'][0]['id'],False)
        cfg=self.save(self.text+'\n127.0.0.3:1082')
        self.assertEqual(cfg['nodes'][0]['status'],'dead');self.assertEqual(cfg['nodes'][2]['status'],'untested')
        self.assertNotIn('bindings',cfg)

    def test_clear_dead_keeps_enabled_and_live_nodes(self):
        cfg=self.save();proxy.mark_proxy_health(cfg['nodes'][0]['id'],False)
        self.assertEqual(proxy.clear_dead_proxies(),1)
        remaining=proxy.load_proxy_pool_config()
        self.assertTrue(remaining['enabled']);self.assertEqual(len(remaining['nodes']),1)
        proxy.mark_proxy_health(remaining['nodes'][0]['id'],False);proxy.clear_dead_proxies()
        self.assertTrue(proxy.load_proxy_pool_config()['enabled'])
        with self.assertRaises(proxy.ProxyConfigError):proxy.select_pool_proxy()

    def test_busy_task_blocks_admin_changes(self):
        self.save()
        with mock.patch.object(proxy,'is_registration_task_lock_held',return_value=True):
            for action in [self.save,proxy.clear_dead_proxies,proxy.test_proxy_pool]:
                with self.assertRaises(proxy.ProxyBusyError):action()

    def test_parallel_selection_does_not_lose_cursor(self):
        cfg=self.save()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
            ids=list(workers.map(lambda _:proxy.select_pool_proxy()['id'],range(24)))
        self.assertEqual(ids.count(cfg['nodes'][0]['id']),12)
        self.assertEqual(proxy.load_proxy_pool_config()['next_index'],24)

    def test_batch_probe_is_parallel_and_updates_correct_nodes(self):
        self.save('\n'.join(f'127.0.0.{i}:1080' for i in range(1,13)))
        lock=threading.Lock();active=0;peak=0
        def probe(n):
            nonlocal active,peak
            with lock:active+=1;peak=max(peak,active)
            try:
                time.sleep(.025)
                if n['host'].endswith('.2'):raise proxy.ProxyTimeoutError('local timeout')
                return {'ip':'203.0.113.10'}
            finally:
                with lock:active-=1
        with mock.patch.object(proxy,'test_static_proxy',side_effect=probe):result=proxy.test_proxy_pool()
        self.assertGreater(peak,1);self.assertLessEqual(peak,8)
        self.assertEqual((result['summary']['available'],result['summary']['dead']),(11,1))
        self.assertEqual(proxy.load_proxy_pool_config()['nodes'][1]['status'],'dead')

    def test_each_probe_has_its_own_manager_and_never_refreshes(self):
        cfg=self.save()
        with mock.patch.object(proxy,'NetworkStateManager') as manager:
            manager.return_value.refresh_and_verify.return_value={'ip':'203.0.113.10'}
            for node in cfg['nodes']:proxy.test_static_proxy(node)
        self.assertEqual(manager.call_count,2)
        call=manager.return_value.refresh_and_verify.call_args.kwargs
        self.assertFalse(call['call_refresh']);self.assertEqual(call['max_retries'],1)

    def test_summary_counts_untested_as_available(self):
        cfg=self.save();summary=proxy.proxy_pool_status()['summary']
        self.assertEqual((summary['total'],summary['available'],summary['dead'],summary['untested']),(2,2,0,2))
        proxy.mark_proxy_health(cfg['nodes'][0]['id'],False)
        self.assertEqual(proxy.proxy_pool_status()['summary']['available'],1)

    def test_corrupt_pool_never_becomes_direct(self):
        self.path.write_text('not-json')
        with self.assertRaises(proxy.ProxyConfigError):proxy.load_proxy_pool_config()


    def test_http_save_batch_test_clear_and_invalid_line(self):
        import urllib.request
        import urllib.error
        import 网页控制台 as console
        server=console.QuietThreadingHTTPServer(('127.0.0.1',0),console.ConsoleRequestHandler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        def post(path,data):
            req=urllib.request.Request(f'http://127.0.0.1:{server.server_port}'+path,data=json.dumps(data).encode(),headers={'Content-Type':'application/json'})
            try:
                with urllib.request.urlopen(req,timeout=5) as response:return response.status,json.load(response)
            except urllib.error.HTTPError as response:return response.code,json.load(response)
        try:
            code,data=post('/api/proxy/pool/save',{'enabled':True,'strategy':'random','proxy_text':self.text})
            self.assertEqual(code,200);self.assertEqual(data['proxy']['summary']['untested'],2)
            def probe(node):
                if node['host'].endswith('.2'):raise proxy.ProxyTimeoutError('local failure')
                return {'ip':'203.0.113.10'}
            with mock.patch.object(proxy,'test_static_proxy',side_effect=probe):
                code,data=post('/api/proxy/pool/test',{})
            self.assertEqual(code,200);self.assertEqual(data['proxy']['summary']['dead'],1)
            code,data=post('/api/proxy/pool/clear-dead',{})
            self.assertEqual(code,200);self.assertEqual(data['proxy']['summary']['total'],1)
            before=self.path.read_bytes()
            code,data=post('/api/proxy/pool/save',{'enabled':True,'strategy':'round_robin','proxy_text':'bad'})
            self.assertEqual(code,400);self.assertIn('第 1 行',data['error']);self.assertEqual(before,self.path.read_bytes())
        finally:
            server.shutdown();server.server_close()

    def run_mock_batch(self, probe_failure_count=0, run_effect=None):
        import argparse
        from contextlib import ExitStack
        import 批量注册 as batch
        root=Path(self.tmp.name)/'batch';root.mkdir(exist_ok=True)
        record={'id':'local-1','mailbox':{'email':'local@example.test','clientId':'162i','refreshToken':'example'},
                'profile':{'姓氏':'Morgan','名字':'Alex','性别':'男','出生日期':'1999-01-01','手机号或邮箱':'local@example.test','密码':'Example123'}}
        args=argparse.Namespace(data=root/'local.json',auto_replenish=False,retry_unsubmitted=False,retry_round_three=False)
        browser=mock.MagicMock();ctx=mock.MagicMock();ctx.pages=[mock.MagicMock()];browser.new_context.return_value=ctx
        forwarders=[];probes=[]
        def forwarder(cfg):
            item=mock.MagicMock();item.start.return_value=item
            item.playwright_proxy={'server':f'socks5://127.0.0.1:{20000+len(forwarders)}'}
            forwarders.append(item);return item
        def manager(proxy_cfg,forwarder):
            m=mock.MagicMock();m.last_ip=''
            def check(**kwargs):
                probes.append((proxy_cfg['host'],kwargs))
                if len(probes)<=probe_failure_count:raise proxy.ProxyTimeoutError('local timeout')
                return {'ok':True,'ip':'203.0.113.10','country':'Local Test'}
            m.refresh_and_verify.side_effect=check;return m
        with ExitStack() as stack:
            for patcher in [mock.patch.object(batch,'ROOT',root),mock.patch.object(batch,'prepare_playwright'),
                            mock.patch('playwright.sync_api.sync_playwright'),mock.patch.object(batch.MailboxClient,'__init__',return_value=None),
                            mock.patch.object(batch.便携运行,'launch_fingerprint_browser',return_value=browser),
                            mock.patch.object(batch.便携运行,'ensure_fingerprint_context'),mock.patch.object(proxy,'LocalSocks5Forwarder',side_effect=forwarder),
                            mock.patch.object(proxy,'NetworkStateManager',side_effect=manager),mock.patch.object(batch,'AccountStepLogger'),
                            mock.patch.object(batch,'sync_name_to_excel'),mock.patch.object(batch.time,'sleep')]:
                stack.enter_context(patcher)
            run=stack.enter_context(mock.patch.object(batch,'run_account',side_effect=run_effect))
            code=batch._execute_batch([record],batch.DEFAULT_SETTINGS,args)
        for f in forwarders:f.stop.assert_called_once()
        browser.close.assert_called_once()
        return code,probes,browser,run

    def test_task_switches_after_failed_proxy_and_uses_untested(self):
        self.save()
        code,probes,browser,run=self.run_mock_batch(probe_failure_count=1)
        self.assertEqual(code,0);self.assertEqual(len(probes),2);self.assertEqual(run.call_count,1)
        self.assertEqual(browser.new_context.call_args.kwargs['proxy']['server'],'socks5://127.0.0.1:20001')
        self.assertTrue(all(not kw['call_refresh'] for _,kw in probes))
        self.assertEqual([n['status'] for n in proxy.load_proxy_pool_config()['nodes']],['dead','alive'])

    def test_four_attempts_total_then_stop_even_with_more_nodes(self):
        self.save('\n'.join(f'127.0.0.{i}:1080' for i in range(1,7)))
        code,probes,browser,run=self.run_mock_batch(probe_failure_count=99)
        self.assertEqual(code,1);self.assertEqual(len(probes),4)
        browser.new_context.assert_not_called();run.assert_not_called()
        self.assertEqual([n['status'] for n in proxy.load_proxy_pool_config()['nodes']],['dead']*4+['untested']*2)

    def test_pre_submission_browser_failure_shares_three_retry_budget(self):
        import 批量注册 as batch
        self.save('\n'.join(f'127.0.0.{i}:1080' for i in range(1,7)))
        def fail(*args,**kwargs):raise batch.BrowserNetworkError('local proxy connection failed')
        code,probes,browser,run=self.run_mock_batch(run_effect=fail)
        self.assertEqual(code,1);self.assertEqual(run.call_count,4);self.assertEqual(len(probes),4)

    def test_network_failure_after_submission_never_repeats_registration(self):
        import 批量注册 as batch
        self.save()
        def fail(page,record,client,settings,progress,**kwargs):
            progress('registration_submitted','local simulated submission')
            raise batch.BrowserNetworkError('local post-submission failure')
        code,probes,browser,run=self.run_mock_batch(run_effect=fail)
        self.assertEqual(code,1);self.assertEqual(run.call_count,1);self.assertEqual(len(probes),1)
        self.assertEqual(proxy.load_proxy_pool_config()['nodes'][0]['status'],'dead')



    def test_mixed_probe_and_browser_failures_share_one_budget(self):
        import 批量注册 as batch
        self.save('\n'.join(f'127.0.0.{i}:1080' for i in range(1,7)))
        def fail(*args,**kwargs):raise batch.BrowserNetworkError('local proxy failure')
        code,probes,browser,run=self.run_mock_batch(probe_failure_count=1,run_effect=fail)
        self.assertEqual(code,1);self.assertEqual(len(probes),4);self.assertEqual(run.call_count,3)

    def test_all_dead_stops_before_retry_limit_without_direct_connection(self):
        self.save()
        code,probes,browser,run=self.run_mock_batch(probe_failure_count=99)
        self.assertEqual(code,1);self.assertEqual(len(probes),2)
        browser.new_context.assert_not_called();run.assert_not_called()

    def test_legacy_single_endpoint_is_read_only_untested_migration(self):
        with mock.patch.object(proxy,'load_proxy_config',return_value={**proxy.DEFAULT_PROXY_CONFIG,'enabled':True,'raw_input':'127.0.0.1:1080','refresh_url':'https://invalid.example/refresh'}):
            cfg=proxy.load_proxy_pool_config()
        self.assertEqual(len(cfg['nodes']),1);self.assertEqual(cfg['nodes'][0]['status'],'untested')
        self.assertFalse(self.path.exists());self.assertNotIn('refresh_url',cfg['nodes'][0])

if __name__=='__main__':unittest.main(verbosity=2)
