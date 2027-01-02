"""Collection recovery against a loopback origin and a disposable catalog."""

from collections import deque
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import json
import sqlite3
import tempfile
import threading
import time
import unittest

from app import Catalog, Server
from favorites import Collector


GALLERY = (200, b'<div id="favcount">42 times</div><span id="rating_count">7</span>', None)
RESTRICTED_PAGE = (200, b'<h1>Excessive pageloads</h1>', None)


class RateLimitRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'catalog.sqlite3'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE gallery(gid INTEGER PRIMARY KEY,token TEXT,title TEXT,title_jpn TEXT,category TEXT,posted INTEGER,filecount INTEGER,rating TEXT,removed INTEGER DEFAULT 0,replaced INTEGER DEFAULT 0,expunged INTEGER DEFAULT 0);
                CREATE TABLE tag(id INTEGER PRIMARY KEY,name TEXT UNIQUE);
                CREATE TABLE gid_tid(gid INTEGER,tid INTEGER,PRIMARY KEY(gid,tid));
                INSERT INTO tag VALUES(1,'language:english');
            """)
            for gid in range(1, 5):
                db.execute("INSERT INTO gallery VALUES(?,'abcdef0123','Test','','Non-H',1,10,'4.0',0,0,0)", (gid,))
                db.execute("INSERT INTO gid_tid VALUES(?,1)", (gid,))
        self.collector = Collector(Catalog(self.path))
        self.addCleanup(lambda: self.collector.close())
        self.calls = []
        self.replies = deque()
        self.opener = build_opener(ProxyHandler({}))

    def start_http(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True, kwargs={'poll_interval':0.01})
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        return f'http://127.0.0.1:{server.server_port}'

    def mock_origin(self, *replies):
        calls = self.calls
        queued_replies = self.replies
        queued_replies.extend(replies)

        class Source(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(int(self.path.split('/')[2]))
                status, body, retry_after = queued_replies.popleft() if queued_replies else GALLERY
                self.send_response(status)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(body)))
                if retry_after is not None:
                    self.send_header('Retry-After', str(retry_after))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        root = self.start_http(ThreadingHTTPServer(('127.0.0.1', 0), Source))

        def open_for_test(request, *, timeout):
            path = urlsplit(request.full_url).path
            return self.opener.open(root + path, timeout=timeout)

        transport = SimpleNamespace(open=open_for_test)
        opener_patch = patch('favorites.build_opener', return_value=transport)
        opener_patch.start()
        self.addCleanup(opener_patch.stop)

    def configure(self, **options):
        self.collector.configure({'host':'e-hentai.org', 'collection_mode':'full', 'auto_pause_enabled':False, **options})
        self.collector.verified = True
        self.collector.settings['interval'] = 0.0001

    def start(self):
        query = {'tag':['language:english']}
        preview = self.collector.preview(query)
        self.collector.start(query, preview['preview_id'])

    def finish(self):
        self.collector.thread.join(timeout=5)
        self.assertFalse(self.collector.thread.is_alive())
        return self.collector.status()

    def skip_rate_limit_wait(self):
        clock = SimpleNamespace(time=lambda: self.epoch, monotonic=time.monotonic, sleep=time.sleep)
        self.epoch = int(time.time())
        waits = []

        def advance(seconds):
            state = self.collector.status()
            recovery = state.get('rate_limit_recovery') or {}
            waits.append((seconds, recovery.get('phase'), recovery.get('attempt'), state['job']['state']))
            self.epoch += seconds
            return True

        for item in (patch('favorites.time', clock), patch.object(self.collector, '_wait_rate_limit', side_effect=advance)):
            item.start()
            self.addCleanup(item.stop)
        return waits

    def test_settings_api_defaults_off_and_persists_only_boolean_values(self):
        server = Server(('127.0.0.1', 0), self.collector.catalog)
        root = self.start_http(server)

        def request(path, payload=None):
            data = None if payload is None else json.dumps(payload).encode()
            request = Request(root + path, data=data, headers={
                'Content-Type':'application/json', 'Origin':root, 'X-Catalog-Token':server.action_token,
            })
            with self.opener.open(request, timeout=5) as response:
                return json.load(response)

        self.assertFalse(request('/api/collector')['auto_resume_rate_limit'])
        for invalid_value in ('true', 1, None):
            with self.subTest(value=invalid_value), self.assertRaises(HTTPError) as caught:
                request('/api/collector/settings', {'host':'e-hentai.org', 'auto_resume_rate_limit':invalid_value})
            self.assertEqual(caught.exception.code, 400)
            caught.exception.close()
        configured = request('/api/collector/settings', {'host':'e-hentai.org', 'auto_resume_rate_limit':True})
        self.assertTrue(configured['auto_resume_rate_limit'])
        restarted = Collector(Catalog(self.path))
        self.assertTrue(restarted.status()['auto_resume_rate_limit'])
        self.assertFalse(restarted.status()['configured'])
        self.assertIsNone(restarted.status()['rate_limit_recovery'])

    def test_disabled_default_keeps_original_pause_after_http_429(self):
        self.mock_origin((429, b'Too many requests', 120))
        self.configure()
        self.start()
        state = self.finish()
        self.assertEqual(self.calls, [4])
        self.assertEqual((state['job']['state'], state['job']['pending']), ('paused', 4))
        self.assertFalse(state['verified'])
        self.assertIsNone(state['rate_limit_recovery'])
        self.assertGreater(state['cooldown_until'], time.time() + 100)
        recent = self.collector.performance.report()["windows"][0]
        self.assertEqual((recent["requests"], recent["limited"], recent["network"]), (1,1,0))

    def test_retry_after_extends_wait_and_success_resumes_exact_saved_queue(self):
        self.mock_origin(GALLERY, RESTRICTED_PAGE, (429, b'Too many requests', 10800))
        self.configure(auto_resume_rate_limit=True)
        waits = self.skip_rate_limit_wait()
        self.start()
        state = self.finish()
        self.assertEqual(waits, [(3600, 'waiting', 1, 'running'), (10800, 'waiting', 2, 'running')])
        self.assertEqual(self.calls, [4, 3, 3, 3, 2, 1])
        self.assertEqual((state['job']['state'], state['job']['succeeded'], state['job']['failed']), ('completed', 4, 0))
        self.assertEqual(state['cooldown_until'], 0)
        self.assertEqual(state['rate_limit_recovery']['phase'], 'succeeded')
        perf = self.collector.performance.report()
        self.assertEqual([r["value"] for r in perf["events"] if r["kind"] == "limited"], [429, 200])
        self.assertEqual(len([e for e in perf["events"] if e["kind"] == "cooldown"]), 2)
        recent = perf["windows"][0]
        self.assertEqual((recent["requests"], recent["saved"], recent["limited"], recent["retries"]), (6,4,2,2))
        with self.collector.store.connection() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT gid, attempts FROM tasks ORDER BY gid')],
                             [(1, 1), (2, 1), (3, 1), (4, 1)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM rating_counts WHERE rating_count=7').fetchone()[0], 4)

    def test_automatic_attempts_stop_after_three_checks(self):
        self.mock_origin(*[(429, b'Too many requests', 60)] * 4)
        self.configure(auto_resume_rate_limit=True)
        waits = self.skip_rate_limit_wait()
        self.start()
        state = self.finish()
        self.assertEqual(waits, [(3600, 'waiting', 1, 'running'), (7200, 'waiting', 2, 'running'), (14400, 'waiting', 3, 'running')])
        self.assertEqual(self.calls, [4, 4, 4, 4])
        self.assertGreaterEqual(state['cooldown_until'], self.epoch + 60)
        self.assertEqual((state['job']['state'], state['job']['failed'], state['job']['pending']), ('paused', 0, 4))
        self.assertEqual(state['rate_limit_recovery']['phase'], 'stopped')

    def test_successful_checks_do_not_reset_budget_for_the_same_run(self):
        self.mock_origin(RESTRICTED_PAGE, GALLERY, RESTRICTED_PAGE, GALLERY, RESTRICTED_PAGE, GALLERY, RESTRICTED_PAGE)
        self.configure(auto_resume_rate_limit=True)
        waits = self.skip_rate_limit_wait()
        self.start()
        state = self.finish()
        self.assertEqual(waits, [(3600, 'waiting', 1, 'running'), (7200, 'waiting', 2, 'running'), (14400, 'waiting', 3, 'running')])
        self.assertEqual(self.calls, [4, 4, 3, 3, 2, 2, 1])
        self.assertEqual((state['job']['state'], state['job']['succeeded'], state['job']['pending']), ('paused', 3, 1))
        self.assertEqual(state['rate_limit_recovery']['phase'], 'stopped')

    def test_non_rate_limit_failure_of_check_pauses_without_advancing_the_queue(self):
        self.mock_origin(RESTRICTED_PAGE, (503, b'Service unavailable', None))
        self.configure(auto_resume_rate_limit=True)
        waits = self.skip_rate_limit_wait()
        self.start()
        state = self.finish()
        self.assertEqual(waits, [(3600, 'waiting', 1, 'running')])
        self.assertEqual(self.calls, [4, 4])
        self.assertEqual((state['job']['state'], state['job']['failed'], state['job']['pending']), ('paused', 0, 4))
        self.assertEqual(state['rate_limit_recovery']['phase'], 'stopped')

    def test_access_failure_does_not_schedule_automatic_check(self):
        self.mock_origin((403, b'Access denied', None))
        self.configure(auto_resume_rate_limit=True)
        self.start()
        state = self.finish()
        self.assertEqual(self.calls, [4])
        self.assertEqual((state['job']['state'], state['job']['pending']), ('paused', 4))
        self.assertIsNone(state['rate_limit_recovery'])

    def test_manual_pause_interrupts_real_wait_and_restart_keeps_original_queue(self):
        self.mock_origin(RESTRICTED_PAGE)
        self.configure(auto_resume_rate_limit=True)
        self.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = self.collector.status()
            if (state.get('rate_limit_recovery') or {}).get('phase') == 'waiting':
                break
            time.sleep(0.01)
        else:
            self.fail('Rate-limit wait was not reached')
        self.assertEqual(self.calls, [4])
        self.assertEqual((state['job']['state'], state['job']['pending']), ('running', 4))
        cooldown_until = state['cooldown_until']
        self.assertGreater(cooldown_until, time.time())
        self.collector.pause()
        stopped = self.finish()
        self.assertEqual(stopped['rate_limit_recovery']['phase'], 'cancelled')
        self.assertIn('已取消限流后的自动继续', stopped['rate_limit_recovery']['message'])
        self.assertEqual(stopped['job']['state'], 'paused')
        self.assertGreaterEqual(stopped['cooldown_until'], cooldown_until)
        job_id = state['job']['id']
        # The running marker is the one left by an unclean process exit while waiting.
        with self.collector.store.connection() as db:
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (job_id,))
        self.collector = Collector(Catalog(self.path))
        restarted = self.collector.status()
        self.assertEqual((restarted['job']['id'], restarted['job']['state'], restarted['job']['pending']), (job_id, 'paused', 4))
        self.assertGreaterEqual(restarted['cooldown_until'], cooldown_until)
        self.assertFalse(restarted['busy'])
        self.assertFalse(restarted['configured'])
        self.assertTrue(restarted['auto_resume_rate_limit'])
        self.assertIsNone(restarted['rate_limit_recovery'])
        events = self.collector.diagnostics.page()["events"]
        self.assertIn("重启", events[0]["title"])
        self.assertIn("取消自动恢复", events[1]["reason"])
        self.assertEqual(self.calls, [4])

    def test_diagnostics_distinguish_page_notice_http_limit_and_recovery(self):
        self.mock_origin(RESTRICTED_PAGE, (429, b"ignored PRIVATE_BODY", 10800), GALLERY)
        self.configure(auto_resume_rate_limit=True)
        self.skip_rate_limit_wait()
        self.start()
        self.finish()
        events = self.collector.diagnostics.page("限流恢复")["events"][::-1]
        self.assertEqual([(e["title"], e["attempt"], e["status"]) for e in events], [
            ("冷却后将自动验证", 1, 200), ("开始自动验证", 1, None),
            ("自动验证未通过", 1, 429), ("冷却后将自动验证", 2, None),
            ("开始自动验证", 2, None), ("自动验证成功，继续原队列", 2, 200)])
        self.assertEqual(events[0]["reason"], "网页提示页面访问过多")
        self.assertEqual(events[3]["until"] - events[0]["until"], 10800)
        self.assertNotIn("PRIVATE_BODY", str(events))
        self.assertNotIn("abcdef0123", str(events))

    def test_recovery_failure_and_persistent_history(self):
        self.mock_origin(RESTRICTED_PAGE, (503, b"private_error", None))
        self.configure(auto_resume_rate_limit=True)
        self.skip_rate_limit_wait()
        self.start()
        self.assertEqual(self.finish()["job"]["pending"], 4)
        log = Collector(Catalog(self.path)).diagnostics
        events = log.page()["events"]
        self.assertEqual(events[0]["title"], "采集暂停")
        self.assertEqual(events[1]["status"], 503)
        self.assertEqual(events[1]["attempt"], 1)
        self.assertTrue(events[1]["elapsed"] >= 0)
        self.assertNotIn("private_error", str(events))

    def test_diagnostic_api_empty_filter_paging_retention(self):
        server = Server(("127.0.0.1", 0), self.collector.catalog)
        root = self.start_http(server)+"/api/collector/diagnostics"
        def get(query=""):
            with self.opener.open(root+query, timeout=5) as response:
                return json.load(response)
        self.assertEqual(get()["events"], [])
        log = server.collector.diagnostics
        log.PAGE, log.LIMIT = 2, 4
        for n in range(6):
            log.record("任务" if n%2 else "网络", "事件", job=n)
        first = get()
        self.assertEqual([e["job"] for e in first["events"]], [5, 4])
        self.assertTrue(first["more"])
        self.assertEqual([e["job"] for e in get("?before=5")["events"]], [3, 2])
        self.assertEqual([e["job"] for e in get("?category=%E7%BD%91%E7%BB%9C")["events"]], [4, 2])
        for q in ("?before=-1", "?category=invalid"):
            with self.assertRaises(HTTPError) as caught:
                get(q)
            self.assertEqual(caught.exception.code, 400)
            caught.exception.close()

    def test_log_directory_unwritable_does_not_pause_queue(self):
        self.mock_origin(GALLERY)
        self.configure()
        self.collector.diagnostics.path = self.path / "invalid"
        self.start()
        state = self.finish()
        self.assertEqual(state["job"]["state"], "completed")
        self.assertIn("未能写入", state["diagnostic_warning"])

    def test_tls_proxy_exception_does_not_expose_request_data(self):
        import ssl
        from urllib.error import URLError
        def fail(request, timeout):
            request.set_proxy("127.0.0.1:12345", "http")
            raise URLError(ssl.SSLError("PRIVATE_DETAIL"))
        self.configure()
        self.collector.settings["cookies"] = "PRIVATE_COOKIE"
        with patch("favorites.build_opener", return_value=SimpleNamespace(open=fail)):
            with self.assertRaises(ValueError):
                self.collector.verify({"tag":["language:english"]})
        event = self.collector.diagnostics.page()["events"][0]
        self.assertEqual(event["proxied"], 1)
        self.assertIn("TLS", event["reason"])
        self.assertIsNone(event["status"])
        for text in ("PRIVATE_DETAIL","PRIVATE_COOKIE","127.0.0.1","abcdef0123","language:english"):
            self.assertNotIn(text,str(event))

    def test_loopback_proxy_rejection_hides_credentials(self):
        from network_settings import DEFAULTS, NetworkSettings
        from test_network_settings import FakeProxy
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), FakeProxy)
        proxy.calls = []
        self.start_http(proxy)
        network = NetworkSettings(self.path.parent)
        self.collector = Collector(self.collector.catalog, network=network)
        self.configure()
        self.collector.settings["cookies"] = "PRIVATE_COOKIE"
        config = {**DEFAULTS, "enabled": True, "port": proxy.server_port,
                  "username": "test-user", "password": "PRIVATE_PROXY"}
        with patch.object(network, "snapshot", return_value=config):
            with self.assertRaises(ValueError):
                self.collector.verify({"tag":["language:english"]})
        self.assertEqual(proxy.calls[0][0], "CONNECT")
        event = self.collector.diagnostics.page()["events"][0]
        self.assertEqual(event["reason"], "代理认证失败（HTTP 407）")
        self.assertIsNone(event["status"])
        self.assertTrue(event["proxied"])
        self.assertNotIn("PRIVATE", str(event))

    def test_shutdown_preserves_failure(self):
        self.mock_origin((403, b"not authorized", None))
        self.configure()
        self.start()
        job = self.finish()["job"]
        self.collector.close()
        self.assertEqual(job["message"], self.collector.status()["job"]["message"])
        self.assertEqual(self.collector.diagnostics.page()["events"][0]["status"], 403)

    def test_retry_and_success_are_distinct(self):
        self.mock_origin((503, b"", None), GALLERY)
        self.configure()
        with patch.object(self.collector, "_wait_for_request", return_value=True):
            self.start()
            self.finish()
        retry, failure = self.collector.diagnostics.page("网络")["events"]
        self.assertEqual((failure["status"],failure["attempt"]),(503,1))
        self.assertGreater(failure["until"],failure["at"])
        self.assertEqual((retry["status"],retry["attempt"]),(200,2))


if __name__ == '__main__':
    unittest.main()
