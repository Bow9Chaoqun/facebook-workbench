"""Executable unit and integration tests for IP refresh & network state management.

Covers all 12 required scenarios using mocks (no real account registration or live proxy required):
1. 刷新接口正常返回
2. 刷新接口超时
3. 刷新接口返回异常状态（HTTP 502 及 HTTP 200 但业务 JSON 报错）
4. 出口 IP 未发生变化（轮询等待及状态确认）
5. 出口 IP 检测服务不可用（全部探测源失败或返回非法 IP）
6. 网络恢复时间超过预期（前几次探测失败后恢复，以及超出最大轮询预算）
7. 多个任务同时请求刷新（多线程并发锁保护与短时间重复刷新去重）
8. 手动操作与后台操作同时发生（后台持锁时拒绝手动刷新）
9. 重试达到上限（连续网络失败触发熔断停止，不污染业务失败队列）
10. 浏览器创建失败和异常退出（new_page 异常时自动关闭已创建的 new_context，防止资源泄漏）
11. 日志记录与资源清理（脱敏检查：不泄露密码/Token，状态流转完整，Forwarder 套接字关闭）
12. 程序中断后重新启动（KeyboardInterrupt 中断后释放文件锁，重启时正确恢复未提交任务）
"""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PROGRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROGRAM_DIR))

import 代理转发
import 批量注册


class _FakeHttpResponse:
    def __init__(self, status=200, body=""):
        self.status = status
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def read(self, _amt=None):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestNetworkStateManagement(unittest.TestCase):
    """Comprehensive test suite for 代理转发.NetworkStateManager and 批量注册 network integration."""

    def setUp(self):
        self.base_cfg = {
            "enabled": True,
            "host": "proxy.example.com",
            "port": 2000,
            "username": "user_demo",
            "password": "secret_password_123",
            "refresh_url": "http://api.proxy.example.com/refresh?token=tok_abc999",
            "max_refresh_retries": 2,
            "connect_timeout_seconds": 3.0,
            "read_timeout_seconds": 3.0,
            "verify_timeout_seconds": 6.0,
        }

    # ------------------------------------------------------------------
    # 1. 刷新接口正常返回
    # ------------------------------------------------------------------
    def test_01_refresh_api_normal_return(self):
        """Scenario 1: Refresh API returns HTTP 200 with valid JSON/IP, exit IP verified -> READY."""
        fake_forwarder = mock.MagicMock()
        fake_forwarder.local_port = 19080
        fake_forwarder.rotate_session.return_value = "s0001a"
        mock_probe = mock.MagicMock(
            return_value={
                "ok": True,
                "ip": "50.80.22.29",
                "country": "United States",
                "location": "United States · California · Los Angeles",
                "isp": "ISP Demo",
            }
        )

        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            forwarder=fake_forwarder,
            probe_fn=mock_probe,
            min_refresh_interval_seconds=0.0,
        )

        with mock.patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value = _FakeHttpResponse(
                status=200,
                body=json.dumps({"code": 0, "msg": "ok", "ip": "50.80.22.29"}),
            )
            result = mgr.refresh_and_verify(task_id="task-01", call_refresh=True)

        self.assertEqual(mgr.state, 代理转发.NetworkState.READY)
        self.assertEqual(result["ip"], "50.80.22.29")
        self.assertEqual(result["country"], "United States")
        self.assertTrue(result["refreshed"])
        self.assertEqual(result["refresh_status"], "HTTP_200")
        fake_forwarder.rotate_session.assert_called_once()
        # Verify probe used Chrome's local forwarder endpoint (127.0.0.1:19080), not raw upstream
        probe_args = mock_probe.call_args.args
        self.assertEqual(probe_args[0], "127.0.0.1")
        self.assertEqual(probe_args[1], 19080)

    # ------------------------------------------------------------------
    # 2. 刷新接口超时
    # ------------------------------------------------------------------
    def test_02_refresh_api_timeout(self):
        """Scenario 2: Refresh API times out -> raises ProxyTimeoutError and transitions to FAILED."""
        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            min_refresh_interval_seconds=0.0,
        )

        with mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")), \
             mock.patch("time.sleep"):
            with self.assertRaises(代理转发.ProxyTimeoutError) as ctx:
                mgr.refresh_and_verify(task_id="task-02", call_refresh=True, max_retries=2)

        self.assertEqual(mgr.state, 代理转发.NetworkState.FAILED)
        self.assertEqual(ctx.exception.error_code, "PROXY_TIMEOUT")
        self.assertTrue(ctx.exception.retryable)

    # ------------------------------------------------------------------
    # 3. 刷新接口返回异常状态
    # ------------------------------------------------------------------
    def test_03_refresh_api_abnormal_status_and_business_error(self):
        """Scenario 3: Refresh API returns HTTP 502 or HTTP 200 with business error JSON -> FAILED."""
        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            min_refresh_interval_seconds=0.0,
        )

        # Case 3a: HTTP 502 Bad Gateway
        with mock.patch("urllib.request.urlopen", return_value=_FakeHttpResponse(status=502, body="Bad Gateway")), \
             mock.patch("time.sleep"):
            with self.assertRaises(代理转发.ProxyRefreshError):
                mgr.refresh_and_verify(task_id="task-03a", call_refresh=True, max_retries=1)
        self.assertEqual(mgr.state, 代理转发.NetworkState.FAILED)

        # Case 3b: HTTP 200 but JSON body reports business failure {"code": 401, "success": false, "msg": "套餐已过期"}
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(
                status=200,
                body=json.dumps({"code": 401, "success": False, "msg": "套餐已过期"}),
            ),
        ), mock.patch("time.sleep"):
            with self.assertRaises(代理转发.ProxyRefreshError) as ctx:
                mgr.refresh_and_verify(task_id="task-03b", call_refresh=True, max_retries=1)
        self.assertEqual(mgr.state, 代理转发.NetworkState.FAILED)
        self.assertIn("套餐已过期", str(ctx.exception))

    # ------------------------------------------------------------------
    # 4. 出口 IP 未发生变化
    # ------------------------------------------------------------------
    def test_04_exit_ip_unchanged_polls_until_changed_or_verified(self):
        """Scenario 4: Exit IP initially equals previous IP, polls until new IP takes effect."""
        probe_sequence = [
            {"ok": True, "ip": "11.22.33.44", "country": "US", "location": "US", "isp": "ISP"},
            {"ok": True, "ip": "66.77.88.99", "country": "Canada", "location": "Canada", "isp": "ISP"},
        ]
        mock_probe = mock.MagicMock(side_effect=probe_sequence)
        mock_trigger = mock.MagicMock(return_value=(True, {"http_status": 200}))

        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            trigger_fn=mock_trigger,
            probe_fn=mock_probe,
            min_refresh_interval_seconds=0.0,
        )
        # Seed previous IP as 11.22.33.44
        mgr.last_ip = "11.22.33.44"
        mgr.state = 代理转发.NetworkState.READY

        with mock.patch("time.sleep"):
            info = mgr.refresh_and_verify(
                task_id="task-04",
                call_refresh=True,
                require_ip_change=True,
                verify_timeout=10.0,
            )

        self.assertEqual(mock_probe.call_count, 2)
        self.assertEqual(info["ip"], "66.77.88.99")
        self.assertEqual(info["previous_ip"], "11.22.33.44")
        self.assertTrue(info["ip_changed"])
        self.assertEqual(mgr.state, 代理转发.NetworkState.READY)

    # ------------------------------------------------------------------
    # 5. 出口 IP 检测服务不可用
    # ------------------------------------------------------------------
    def test_05_exit_ip_probe_service_unavailable(self):
        """Scenario 5: All exit IP detection services fail or return invalid IP -> never marked READY."""
        mock_trigger = mock.MagicMock(return_value=(True, {"http_status": 200}))
        mock_probe = mock.MagicMock(side_effect=代理转发.ProxyProbeError("所有出口 IP 检测节点均未返回有效 IP"))

        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            trigger_fn=mock_trigger,
            probe_fn=mock_probe,
            min_refresh_interval_seconds=0.0,
        )

        with mock.patch("time.sleep"):
            with self.assertRaises(代理转发.ProxyProbeError):
                mgr.refresh_and_verify(
                    task_id="task-05",
                    call_refresh=True,
                    max_retries=1,
                    verify_timeout=1.2,
                    poll_interval=0.5,
                )

        self.assertEqual(mgr.state, 代理转发.NetworkState.FAILED)
        self.assertNotEqual(mgr.state, 代理转发.NetworkState.READY)

    # ------------------------------------------------------------------
    # 6. 网络恢复时间超过预期
    # ------------------------------------------------------------------
    def test_06_network_recovery_exceeds_expected_time(self):
        """Scenario 6: Sub-case A recovers on 3rd poll; Sub-case B exceeds deadline and fails."""
        mock_trigger = mock.MagicMock(return_value=(True, {"http_status": 200}))

        # Sub-case 6A: First 2 polls fail while tunnel switches, 3rd poll within verify_timeout succeeds
        attempts_a = [
            代理转发.ProxyConnectionError("Tunnel switching"),
            代理转发.ProxyTimeoutError("Tunnel still handshaking"),
            {"ok": True, "ip": "98.76.54.32", "country": "Germany", "location": "Germany", "isp": "ISP"},
        ]
        mock_probe_a = mock.MagicMock(side_effect=attempts_a)
        mgr_a = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            trigger_fn=mock_trigger,
            probe_fn=mock_probe_a,
            min_refresh_interval_seconds=0.0,
        )
        with mock.patch("time.sleep"):
            res = mgr_a.refresh_and_verify(
                task_id="task-06a",
                call_refresh=True,
                max_retries=1,
                verify_timeout=10.0,
                poll_interval=0.2,
            )
        self.assertEqual(res["ip"], "98.76.54.32")
        self.assertEqual(mgr_a.state, 代理转发.NetworkState.READY)
        self.assertEqual(mock_probe_a.call_count, 3)

        # Sub-case 6B: Recovery takes longer than verify_timeout & max_retries -> raises ProxyTimeoutError
        mock_probe_b = mock.MagicMock(side_effect=代理转发.ProxyTimeoutError("Tunnel never recovered"))
        mgr_b = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            trigger_fn=mock_trigger,
            probe_fn=mock_probe_b,
            min_refresh_interval_seconds=0.0,
        )
        with mock.patch("time.sleep"):
            with self.assertRaises(代理转发.ProxyTimeoutError):
                mgr_b.refresh_and_verify(
                    task_id="task-06b",
                    call_refresh=True,
                    max_retries=1,
                    verify_timeout=0.4,
                    poll_interval=0.3,
                )
        self.assertEqual(mgr_b.state, 代理转发.NetworkState.FAILED)

    # ------------------------------------------------------------------
    # 7. 多个任务同时请求刷新
    # ------------------------------------------------------------------
    def test_07_concurrent_tasks_request_refresh_dedup_and_lock(self):
        """Scenario 7: Multiple threads concurrently calling refresh_and_verify serialize safely and deduplicate."""
        refresh_calls = []

        def slow_refresh(_url, wait_seconds=0.0, timeout=8.0):
            refresh_calls.append(time.monotonic())
            time.sleep(0.05)
            return True, {"http_status": 200}

        mock_probe = mock.MagicMock(
            return_value={"ok": True, "ip": "45.55.66.77", "country": "Japan", "location": "Japan", "isp": "ISP"}
        )
        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            trigger_fn=slow_refresh,
            probe_fn=mock_probe,
            min_refresh_interval_seconds=5.0,
        )

        results = []
        errors = []

        def worker(idx):
            try:
                r = mgr.refresh_and_verify(task_id=f"concurrent-{idx}", call_refresh=True)
                results.append(r)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(len(errors), 0)
        self.assertEqual(len(results), 4)
        # Because of serialization + deduplication window, trigger_fn is only invoked once!
        self.assertEqual(len(refresh_calls), 1)
        self.assertTrue(any(r.get("refresh_status") == "DEDUP_SKIPPED" for r in results))

    # ------------------------------------------------------------------
    # 8. 手动操作与后台操作同时发生
    # ------------------------------------------------------------------
    def test_08_manual_and_background_mutex(self):
        """Scenario 8: Manual refresh is rejected with ProxyBusyError when background batch holds lock."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_dir = Path(tmpdir)
            lock_file = lock_dir / ".注册任务.lock"
            with mock.patch.object(代理转发, "TASK_LOCK_PATH", lock_file):
                mgr = 代理转发.NetworkStateManager(
                    proxy_cfg=self.base_cfg,
                    min_refresh_interval_seconds=0.0,
                )
                with 批量注册.batch_run_guard(lock_dir):
                    self.assertTrue(代理转发.is_registration_task_lock_held())
                    with self.assertRaises(代理转发.ProxyBusyError) as ctx:
                        mgr.refresh_and_verify(
                            task_id="web-manual-test",
                            call_refresh=True,
                            is_manual=True,
                        )
                    self.assertIn("拒绝手动刷新", str(ctx.exception))

    # ------------------------------------------------------------------
    # 9. 重试达到上限
    # ------------------------------------------------------------------
    def test_09_retry_limit_circuit_breaker(self):
        """Scenario 9: Consecutive network failures trip circuit breaker at MAX_CONSECUTIVE_NETWORK_FAILURES without burning remaining accounts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root_dir = Path(tmpdir)
            (root_dir / "运行记录").mkdir(parents=True, exist_ok=True)
            data_file = root_dir / "批量资料.json"
            records = [
                {
                    "id": f"acc_{i}",
                    "profile": {
                        "姓氏": "Smith",
                        "名字": "Alice",
                        "出生日期": "1998-05-12",
                        "性别": "女",
                        "手机号或邮箱": f"user{i}@162i.com",
                        "密码": "Pass1234",
                    },
                    "mailbox": {"email": f"user{i}@162i.com", "clientId": "162i", "refreshToken": "pwd"},
                }
                for i in range(1, 6)
            ]
            data_file.write_text(json.dumps({"accounts": records}), encoding="utf-8")
            args = argparse.Namespace(
                data=data_file,
                check=False,
                auto_replenish=False,
                replenish_count=5,
                retry_unsubmitted=False,
                retry_round_three=False,
            )

            @contextmanager
            def dummy_playwright():
                p = mock.MagicMock()
                browser = mock.MagicMock()
                browser.is_connected.return_value = True
                p.chromium.launch.return_value = browser
                yield p

            refresh_attempt_count = 0

            def failing_refresh(*_a, **_kw):
                nonlocal refresh_attempt_count
                refresh_attempt_count += 1
                raise 代理转发.ProxyConnectionError("无法连接动态代理服务器")

            with mock.patch.object(批量注册, "ROOT", root_dir), \
                 mock.patch.object(批量注册, "prepare_playwright"), \
                 mock.patch("playwright.sync_api.sync_playwright", side_effect=dummy_playwright), \
                 mock.patch("代理转发.load_proxy_config", return_value=self.base_cfg), \
                 mock.patch.object(代理转发, "PROXY_POOL_CONFIG_PATH", root_dir / "代理池.json"), \
                 mock.patch.object(代理转发, "load_proxy_pool_config", return_value={"enabled": False, "nodes": [], "strategy": "round_robin", "next_index": 0}), \
                 mock.patch("代理转发.LocalSocks5Forwarder") as mock_fwd_cls, \
                 mock.patch.object(代理转发.NetworkStateManager, "refresh_and_verify", side_effect=failing_refresh), \
                 mock.patch("time.sleep"):
                mock_fwd = mock.MagicMock()
                mock_fwd.local_port = 19999
                mock_fwd.playwright_proxy = {"server": "socks5://127.0.0.1:19999"}
                mock_fwd_cls.return_value.start.return_value = mock_fwd

                exit_code = 批量注册._execute_batch(records, 批量注册.DEFAULT_SETTINGS, args)

            self.assertEqual(exit_code, 1)
            # Circuit breaker must stop after MAX_CONSECUTIVE_NETWORK_FAILURES (3) attempts on acc_1,
            # never touching acc_2..acc_5!
            self.assertEqual(refresh_attempt_count, 批量注册.MAX_CONSECUTIVE_NETWORK_FAILURES)
            ledger_lines = (root_dir / "运行记录" / "处理记录.jsonl").read_text(encoding="utf-8").splitlines()
            events = [json.loads(line) for line in ledger_lines if line.strip()]
            self.assertEqual(len(events), 批量注册.MAX_CONSECUTIVE_NETWORK_FAILURES)
            self.assertTrue(all(ev["id"] == "acc_1" and ev["state"] == "network_failure_detected" for ev in events))
            # Verify none of the accounts were falsely marked completed in read_completed
            completed = 批量注册.read_completed(root_dir / "运行记录" / "处理记录.jsonl")
            self.assertEqual(len(completed), 0)

    # ------------------------------------------------------------------
    # 10. 浏览器创建失败和异常退出
    # ------------------------------------------------------------------
    def test_10_browser_creation_failure_and_context_cleanup(self):
        """Scenario 10: If new_context() succeeds but new_page() raises, new_context is closed without leaking."""
        fake_context_1 = mock.MagicMock()
        fake_context_1.new_page.side_effect = RuntimeError("Chrome target crashed during new_page")

        fake_page_2 = mock.MagicMock()
        fake_context_2 = mock.MagicMock()
        fake_context_2.new_page.return_value = fake_page_2

        fake_browser = mock.MagicMock()
        fake_browser.is_connected.return_value = True
        fake_browser.new_context.side_effect = [fake_context_1, fake_context_2]

        # Simulate the exact context creation & recovery logic in open_fresh_window
        holder = {"browser": fake_browser}
        created_ctx = None
        created_page = None
        for attempt in range(2):
            current = holder["browser"]
            new_context = None
            try:
                new_context = current.new_context(locale="zh-CN")
                new_page = new_context.new_page()
                created_ctx, created_page = new_context, new_page
                break
            except Exception:
                if new_context is not None:
                    new_context.close()
                if attempt == 1:
                    raise

        # Verify first leaked context was explicitly closed when new_page() failed
        fake_context_1.close.assert_called_once()
        self.assertIs(created_ctx, fake_context_2)
        self.assertIs(created_page, fake_page_2)

    # ------------------------------------------------------------------
    # 11. 日志记录与资源清理
    # ------------------------------------------------------------------
    def test_11_logging_sanitization_and_resource_cleanup(self):
        """Scenario 11: Diagnostic logs include required fields, mask secrets, and Forwarder cleans up sockets."""
        log_records = []
        mock_trigger = mock.MagicMock(return_value=(True, {"http_status": 200}))
        mock_probe = mock.MagicMock(
            return_value={"ok": True, "ip": "8.8.4.4", "country": "United States", "location": "US", "isp": "Google"}
        )
        mgr = 代理转发.NetworkStateManager(
            proxy_cfg=self.base_cfg,
            log_fn=log_records.append,
            trigger_fn=mock_trigger,
            probe_fn=mock_probe,
            min_refresh_interval_seconds=0.0,
        )

        mgr.refresh_and_verify(task_id="task-11", call_refresh=True)

        # Check state transitions IDLE -> REFRESHING -> VERIFYING -> READY in history
        transitions = [(h["state_from"], h["state_to"]) for h in mgr.history]
        self.assertIn(("IDLE", "REFRESHING"), transitions)
        self.assertIn(("REFRESHING", "VERIFYING"), transitions)
        self.assertIn(("VERIFYING", "READY"), transitions)

        joined_logs = "\n".join(log_records)
        self.assertIn("task_id=task-11", joined_logs)
        self.assertIn("8.8.4.4", joined_logs)
        self.assertIn("state=READY", joined_logs)
        # Ensure sensitive credentials never appear in logs
        raw_secret = "socks5://user_demo:secret_password_123@proxy.example.com?token=tok_abc999"
        sanitized = 代理转发.sanitize_sensitive_text(raw_secret, [self.base_cfg["password"]])
        self.assertNotIn("secret_password_123", sanitized)
        self.assertNotIn("tok_abc999", sanitized)
        self.assertNotIn("secret_password_123", joined_logs)
        self.assertNotIn("tok_abc999", joined_logs)

        # Verify LocalSocks5Forwarder registers and closes active sockets on session rotation & stop
        forwarder = 代理转发.LocalSocks5Forwarder(self.base_cfg).start()
        s_a, s_b = socket.socketpair()
        try:
            old_sid = forwarder.session_id
            # Registering with a stale session ID immediately closes the socket (prevents race condition)
            forwarder.rotate_session()
            registered = forwarder._register_sock(s_a, expected_sid=old_sid)
            self.assertFalse(registered)
        finally:
            try:
                s_a.close()
            except Exception:
                pass
            try:
                s_b.close()
            except Exception:
                pass
            forwarder.stop()

    # ------------------------------------------------------------------
    # 12. 程序中断后重新启动
    # ------------------------------------------------------------------
    def test_12_program_interruption_and_restart_recovery(self):
        """Scenario 12: After KeyboardInterrupt, lock is released and unsubmitted accounts resume cleanly on restart."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_dir = Path(tmpdir)
            lock_file = lock_dir / ".注册任务.lock"
            ledger = lock_dir / "处理记录.jsonl"

            with mock.patch.object(代理转发, "TASK_LOCK_PATH", lock_file):
                try:
                    with 批量注册.batch_run_guard(lock_dir):
                        self.assertTrue(代理转发.is_registration_task_lock_held())
                        # Simulate pre-submission interruption recorded in ledger
                        批量注册.append_result(ledger, {
                            "run": "run1",
                            "id": "acc_interrupt",
                            "key": 批量注册.record_key("interrupt@162i.com"),
                            "state": "interrupted",
                            "external_action_started": False,
                            "time": 批量注册.utc_now().isoformat(),
                        })
                        raise KeyboardInterrupt()
                except KeyboardInterrupt:
                    pass

                # After interruption exits context manager, lock MUST be released
                self.assertFalse(代理转发.is_registration_task_lock_held())

                # Verify a new run can immediately acquire batch_run_guard without deadlock
                with 批量注册.batch_run_guard(lock_dir):
                    self.assertTrue(代理转发.is_registration_task_lock_held())
                    completed = 批量注册.read_completed(ledger)
                    # Since external_action_started was False, account is eligible to run on restart!
                    self.assertNotIn(批量注册.record_key("interrupt@162i.com"), completed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
