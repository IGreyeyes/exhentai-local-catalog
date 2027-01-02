"""Exercise both collectors, status, notifications and publication entirely offline."""
from http.client import HTTPException
import json
import os
from pathlib import Path
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app import Server
from client_version import APP_VERSION
from favorites import CollectionPaused, RetryableFetch
from nacl.signing import SigningKey
import nh_api
from nh_collector import NHCollector
from nh_catalog import NHIndex
from server_status import DEFAULTS, hook_address
from sync_publisher import Publisher
from test_nh_catalog import example, dated_source, mock_source
from test_nh_collector import page, row


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"EXCATALOG_NO_BACKGROUND_SYNC":"1", "EXCATALOG_ALERT_WEBHOOK":""}))
        self.catalog = example(self.root)
        self.server = Server(("127.0.0.1",0),self.catalog)
        self.addCleanup(self.server.server_close)
        self.monitor = self.server.monitor
        self.nh, self.ex = self.server.nh_collector, self.server.collector
        self.nh.configure(dict(interval=1,batch=5,key="mock-private"))
        self.nh_wait = self.enterContext(patch.object(self.nh.cancel,"wait",return_value=False))
        self.ex_wait = self.enterContext(patch.object(self.ex,"_wait_for_request",return_value=True))
        self.options = dict(DEFAULTS, recover_ex=True,recover_nh=True,minutes=2,attempts=2)

    def start_http(self):
        threading.Thread(target=self.server.serve_forever,args=(.02,),daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def call(self, path="/api/server-status", payload=None, *, valid=True):
        endpoint=f"http://127.0.0.1:{self.server.server_port}"
        req=Request(endpoint+path,data=json.dumps(payload).encode() if payload is not None else None,
                    headers={"Origin":endpoint,"Content-Type":"application/json",
                             "X-Catalog-Token":self.server.action_token if valid else "wrong"})
        with urlopen(req,timeout=5) as result:
            if path.startswith("/api/"):
                return json.load(result)
            return result.read()

    def run_nh(self, replies, kind="history"):
        with patch.object(nh_api,"fetch",side_effect=replies) as origin:
            self.nh.start(kind)
            self.nh.thread.join(6)
            self.assertFalse(self.nh.thread.is_alive())
        return origin

    def run_ex(self, replies):
        with self.catalog.favorites.connection() as db:
            db.execute("DELETE FROM favorites WHERE gid IN (1,2)")
        self.ex.configure(dict(host="e-hentai.org",collection_mode="full"))
        self.ex.verified=True
        query={"tag":["language:chinese"]}
        preview=self.ex.preview(query)
        with patch.object(self.ex,"fetcher",side_effect=replies) as origin:
            self.ex.start(query,preview["preview_id"])
            self.ex.thread.join(6)
            self.assertFalse(self.ex.thread.is_alive())
        return origin

    def test_loopback_settings_require_token_validate_types_reload_and_never_collect(self):
        self.start_http()
        with patch.object(nh_api,"fetch") as native, patch.object(self.ex,"fetcher") as other:
            state = self.call()
            self.assertEqual((state["version"],state["settings"]),(APP_VERSION,DEFAULTS))
            self.assertFalse(state["publication"]["available"])
            self.assertIn("服务器运行状态".encode(),self.call("/server-status"))
            self.assertIn(b"drawTask",self.call("/server-status.js"))
            self.assertIn(b"m-panel",self.call("/server-status.css"))
            self.assertIn(b"repair-dates", self.call("/nh-collector"))
            for bad in (dict(minutes=0),dict(minutes=True),dict(attempts=6),dict(recover_nh=1),
                        dict(notify=True),dict(url="https://example.invalid/hook")):
                with self.assertRaises(HTTPError) as caught:
                    self.call(payload={"settings":dict(self.options,**bad)})
                self.assertEqual(caught.exception.code,400)
                caught.exception.close()
            with self.assertRaises(HTTPError) as caught:
                self.call(payload={"settings":self.options},valid=False)
            self.assertEqual(caught.exception.code,403)
            caught.exception.close()
            self.assertEqual(self.call(payload={"settings":self.options})["settings"],self.options)
            self.assertEqual(self.nh.retry_policy,(2,120))
            self.monitor.reload()
            self.assertEqual(self.ex.retry_policy,(2,120))
            self.assertEqual(self.call()["settings"],self.options)
            self.assertNotIn("mock-private",json.dumps(self.call()))
            self.assertNotIn(str(self.root),str(self.call()))
            native.assert_not_called()
            other.assert_not_called()

    def test_nh_network_recovery_delays_and_resets_after_a_saved_page(self):
        self.monitor.configure(self.options)
        origin = self.run_nh([TimeoutError()]*3+[HTTPError("",503,"",{},None),
                              page(row(811,0,tag_ids=[]))])
        self.assertEqual(origin.call_count,5)
        self.assertEqual(len(set(c.args[0] for c in origin.call_args_list)),1)
        self.assertEqual([c.args[0] for c in self.nh_wait.call_args_list if c.args[0]>=120],[120,120])
        state = self.monitor.status()
        self.assertEqual(state["nh"]["request_counts"],dict(list=5,detail=0,tags=0,retries=4))
        self.assertEqual(state["nh"]["phase"],"completed")
        self.assertEqual(state["nh"]["failures"],0)
        self.assertTrue(state["nh"]["last_success"])
        self.assertFalse(state["notices"])
        again = NHCollector(NHIndex(self.root/"data",None))
        self.addCleanup(again.close)
        self.assertEqual(again.status()["last_success"],state["nh"]["last_success"])

    def test_limit_keeps_nh_page_and_never_arms_after_restart(self):
        self.monitor.configure(self.options)
        self.assertEqual(self.run_nh(TimeoutError("private-response")).call_count,5)
        state = self.monitor.status()
        self.assertEqual((state["nh"]["phase"],state["nh"]["done"],state["nh"]["failures"]),("failed",0,5))
        self.assertEqual(state["notices"][0]["reason"],"网络连接异常")
        self.assertNotIn("private-response",json.dumps(state))
        self.assertFalse(self.nh.status()["scheduled"])
        again = NHCollector(NHIndex(self.root/"data",None))
        self.addCleanup(again.close)
        with patch.object(nh_api,"fetch") as mock:
            again.tick()
            self.assertFalse(again.status()["has_key"])
            self.assertEqual(again.status()["job"]["next_page"],1)
            self.assertFalse(again.status()["busy"])
            mock.assert_not_called()

    def test_denial_schema_rate_limit_and_certificate_have_no_extra_recovery(self):
        self.monitor.configure(self.options)
        for error,expected in [(HTTPError("",403,"",{},None),1), ({"result":None},1),
                               (URLError(ssl.SSLCertVerificationError("fixture")),1),
                               (nh_api.InvalidJSON(200,"收到空响应"),3),
                               (HTTPError("",429,"",{"Retry-After":"3"},None),3)]:
            with self.subTest(error=type(error)):
                self.assertEqual(self.run_nh([error]*expected).call_count,expected)
                self.assertEqual(self.nh.status()["job"]["phase"],"failed")
                self.assertFalse(self.nh.status()["job"].get("network_retry_at"))
                self.nh.end()

    def test_user_can_pause_during_long_wait_with_no_interruption_alert(self):
        self.monitor.configure(self.options)
        def pause(delay):
            if delay>=120:
                self.assertGreater(self.monitor.status()["nh"]["wait_until"],time.time())
                self.nh.pause()
            return self.nh.cancel.is_set()
        self.nh_wait.side_effect=pause
        self.assertEqual(self.run_nh(TimeoutError()).call_count,3)
        self.assertEqual(self.nh.status()["job"]["phase"],"paused")
        self.assertFalse(self.monitor.status()["notices"])
        self.assertFalse(self.nh.status()["wait_until"])

    def test_broken_schema_after_timeout_is_not_counted_as_recovery(self):
        self.monitor.configure(self.options)
        origin = self.run_nh([TimeoutError(), {"result": None}])
        self.assertEqual(origin.call_count, 2)
        self.assertEqual(self.monitor.status()["nh"]["failures"], 2)
        self.assertFalse(self.nh.status()["last_success"])
        self.assertNotIn("自动重试成功",str(self.nh.diagnostics.page()))

    def test_ex_extra_attempts_obey_limit_and_pause_instead_of_skipping_the_queue(self):
        self.monitor.configure(self.options)
        origin=self.run_ex(RetryableFetch("模拟网络超时"))
        self.assertEqual(origin.call_count,5)
        self.assertEqual(len(set(c.args[1] for c in origin.call_args_list)),1)
        self.assertEqual(len([c for c in self.ex_wait.call_args_list if c.args[2]>time.monotonic()+112]),2)
        status=self.monitor.status()
        self.assertEqual((status["ex"]["phase"],status["ex"]["failures"]),("paused",5))
        self.assertEqual(status["ex"]["done"],self.ex.status()["job"]["cached"])
        self.assertEqual(status["ex"]["remaining"],2)
        self.assertEqual(self.ex.status()["job"]["succeeded"],0)
        self.assertEqual(status["notices"][0]["site"],"E/EX")
        self.assertEqual(self.ex.status()["job"]["failed"],0)

    def test_ex_success_resets_failures_and_access_denied_is_never_retried(self):
        self.monitor.configure(self.options)
        answers=iter([RetryableFetch("模拟网络超时")]*3+[0])
        def respond(*_):
            result=next(answers,8)
            if isinstance(result,Exception):
                raise result
            return result
        self.run_ex(respond)
        ex=self.monitor.status()["ex"]
        self.assertEqual(ex["phase"],"completed")
        self.assertTrue(ex["last_success"])
        self.assertEqual(ex["failures"],0)
        self.assertEqual(self.run_ex(CollectionPaused("请检查登录")).call_count,1)
        self.assertEqual(self.monitor.status()["ex"]["phase"],"paused")

    def test_webhook_uses_operator_address_fixed_fields_and_proxy_without_leaking_data(self):
        self.assertFalse(hook_address())
        url="https://example.invalid/fixture-private"
        for invalid in ("http://example.invalid","https://test@example.invalid/","https://[test","https://example.invalid/#x"):
            with patch.dict(os.environ,{"EXCATALOG_ALERT_WEBHOOK":invalid}):
                self.assertFalse(hook_address())
        with patch.dict(os.environ,{"EXCATALOG_ALERT_WEBHOOK":url}), patch("server_status.build_opener") as opener:
            self.monitor.configure(dict(self.options,notify=True))
            opener.return_value.open.return_value.__enter__.return_value.status=204
            self.run_nh(HTTPError("",401,"private-test",{},None))
            deadline=time.monotonic()+4
            while self.monitor.notices["N 站"]["state"]=="sending" and time.monotonic()<deadline:
                time.sleep(.01)
            self.assertEqual(self.monitor.notices["N 站"]["state"],"sent")
            opener.return_value.open.assert_called_once()
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url,url)
            self.assertEqual(set(json.loads(request.data)),{"at","site","reason"})
            self.assertFalse(request.has_header("Authorization") or request.has_header("Cookie"))
            for private in ("fixture-private","mock-private","private-test"):
                self.assertNotIn(private,str(self.monitor.status()))
                self.assertNotIn(private,request.data.decode())
            notice={}
            for error, state in ((HTTPError("",403,"fixture-private",{},None),"failed"),
                                (HTTPException("fixture-private"),"unknown")):
                opener.return_value.open.side_effect=error
                self.monitor._send(url,{},notice)
                self.assertEqual(notice["state"],state)
                self.assertNotIn("fixture-private",str(notice))

    def test_publication_notices_are_independent_and_never_include_feed_or_job_data(self):
        pub=self.server.publisher=Publisher(self.root/"notify",lambda:self.catalog.favorites,SigningKey.generate())
        pub.notice=self.monitor.publication
        pub.webhook_ready=lambda:bool(hook_address())
        self.assertFalse(self.monitor.settings["notify"])
        with patch.dict(os.environ,{"EXCATALOG_ALERT_WEBHOOK":"https://example.invalid/fixture-private"}), \
                patch("server_status.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.status=204
            config=dict(pub.status()["config"],automatic=False,notice="fixture-private")
            pub.configure(config)
            pub.start("publish")
            pub.worker.join(5)
            self.assertEqual(self.monitor.notices["订阅发布"]["state"],"local")
            opener.assert_not_called()
            pub.configure(dict(config,notify_release=True))
            self.catalog.favorites.save(17,222,"e-hentai.org")
            pub.start("publish")
            pub.worker.join(5)
            with patch.object(pub,"_verify",side_effect=ValueError("fixture-private")):
                pub.start("publish")
                pub.worker.join(5)
            self.monitor.publication("已超过 48 小时未生成新发布包。",True)
            deadline=time.monotonic()+4
            while opener.return_value.open.call_count<3 and time.monotonic()<deadline:
                time.sleep(.01)
            self.assertEqual(opener.return_value.open.call_count,3)
            events=[json.loads(c.args[0].data) for c in opener.return_value.open.call_args_list]
            self.assertTrue(all(set(item)=={"site","reason","at"} for item in events))
            self.assertTrue(any("成功" in item["reason"] for item in events))
            self.assertTrue(any("失败" in item["reason"] for item in events))
            self.assertIn("发布提醒",self.monitor.notices)
            self.assertNotIn("fixture-private",str(events))
            self.assertNotIn(pub.status()["public_key"],str(events))
            self.assertFalse(self.monitor.settings["notify"])

    def test_simultaneous_ticks_never_expose_an_unstarted_index_thread(self):
        idx=self.server.nh_index
        idx._fetch=mock_source
        idx.start()
        idx.thread.join(5)
        cross=self.server.cross
        entering, release, checking, finished = (threading.Event() for _ in range(4))
        start = threading.Thread.start
        def slow_start(worker):
            if worker.name=="cross-index":
                entering.set()
                release.wait(4)
            return start(worker)
        def tick_again():
            checking.set()
            cross.tick()
            finished.set()
        with patch.object(threading.Thread,"start",slow_start):
            first = threading.Thread(target=cross.tick)
            second = threading.Thread(target=tick_again)
            first.start()
            try:
                self.assertTrue(entering.wait(3))
                second.start()
                self.assertTrue(checking.wait(3))
                self.assertFalse(finished.wait(.1))
            finally:
                release.set()
                first.join(4)
            second.join(4)
            self.assertTrue(finished.is_set())
            cross.thread.join(5)
        self.assertTrue(cross.status()["ready"])

    def test_backup_summary_date_action_and_preview_are_local_only(self):
        self.start_http()
        idx=self.server.nh_index
        idx._fetch=mock_source
        self.call("/api/nh/check",{})
        idx.thread.join(5)
        plan = self.call("/api/nh/status")["archive_plan"]
        self.call("/api/nh/update",{"plan_id":plan["id"]})
        idx.thread.join(5)
        self.server.cross.tick()
        self.server.cross.thread.join(6)
        idx._fetch=dated_source
        self.call("/api/nh/repair-dates",{})
        idx.thread.join(5)
        self.assertEqual(self.call("/api/nh/status")["repaired"],3)
        self.server.maintenance.engine.backup(True)
        pub=self.server.publisher=Publisher(self.root/"publish",lambda:self.catalog.favorites,SigningKey.generate())
        pub.configure(dict(pub.status()["config"],automatic=False))
        pub.start("publish")
        pub.worker.join(6)
        original=pub.manifest()
        self.catalog.favorites.save(1,44,"e-hentai.org")
        initial=self.call()
        self.assertTrue(initial["publication"]["last"])
        self.assertIsNone(initial["publication"]["pending"])
        self.assertEqual(initial["resources"]["backup"]["full"],1)
        self.assertGreater(initial["resources"]["disk"]["free"],0)
        self.assertNotIn("public_key",str(initial))
        self.call(payload={"action":"preview"})
        pub.worker.join(6)
        final=self.call()["publication"]
        self.assertEqual(final["pending"],{"E/EX 读数":1})
        self.assertTrue(final["preview_at"])
        self.assertEqual(pub.manifest(),original)
        pub.configure(dict(pub.status()["config"],automatic=True,at="23:59"))
        self.assertGreaterEqual(self.call()["publication"]["next_at"],int(time.time())-1)
