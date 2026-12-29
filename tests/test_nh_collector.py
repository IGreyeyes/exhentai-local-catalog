"""Disposable archives and local API v2 fixtures, never the public service."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, urlopen
import json
import sqlite3
import tempfile
import threading
import time
import unittest

import nh_api
import nh_catalog as nh
from app import Server
from maintenance import LibraryMaintenance
from nh_collector import NHCollector, DAY, new_job
from test_nh_catalog import example, mock_source, manifest, JAN, FEB, REV


def row(nid, favorites=0, **extra):
    return {"id": nid, "english_title": f"Port {nid}", "japanese_title": None, "num_pages": 28,
            "num_favorites": favorites, "tag_ids": [12, 15], **extra}


def page(*rows, pages=1):
    return {"result": list(rows), "num_pages": pages, "per_page": 100}


def tag_list(ids):
    labels = {12: ("artist", "Blue"), 15: ("language", "chinese")}
    return [{"id": tid, "type": labels.get(tid, ("tag", ""))[0],
             "name": labels.get(tid, ("", f"label-{tid}"))[1]} for tid in ids]


def source(path, key, network):
    url = urlsplit(path)
    args = parse_qs(url.query)
    if url.path == "tags/ids":
        return tag_list(list(map(int, args["ids"][0].split(","))))
    if url.path.startswith("galleries/"):
        return {"id": int(path.split("/")[-1]), "upload_date": int(time.time())-45*DAY, "num_favorites": 31}
    return page(row(80, 42), row(71, 0, english_title="Harbor 01", japanese_title="港口 01"), row(72, None))


class MockAPI(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        if self.server.redirect:
            self.send_response(302)
            self.send_header("Location", "/unexpected")
            self.end_headers()
            return
        data = self.server.reply(self.path.split("/api/v2/")[-1], None, None)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

    def log_message(self, *args):
        pass


class CollectorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root/"data"
        self.data.mkdir()
        self.index = nh.NHIndex(self.data, None)
        self.collector = NHCollector(self.index)
        self.addCleanup(self.index.close)
        self.addCleanup(self.collector.close)
        self.fake_wait = self.enterContext(patch.object(
            self.collector.cancel, "wait", side_effect=lambda delay: self.collector.cancel.is_set()))

    def archive(self, fetch=mock_source):
        with patch.object(self.index, "_fetch", side_effect=fetch):
            self.index.start()
            self.index.thread.join(5)
            state = self.index.status()
            self.assertEqual(state["phase"], "success", state)
            return state

    def query(self, sql):
        with closing(sqlite3.connect(self.index.path)) as db:
            return db.execute(sql).fetchall()

    def collect(self, kind="incremental", fetch=source, expect="completed", **kwargs):
        with patch.object(nh_api, "fetch", side_effect=fetch):
            self.collector.start(kind, **kwargs)
            self.collector.thread.join(6)
            state = self.collector.status()
            self.assertFalse(state["busy"])
            self.assertEqual(state["job"]["phase"], expect, state)
            return state

    def test_api_uses_selected_proxy_and_does_not_send_key_in_connect(self):
        from network_settings import NetworkSettings, validate
        from test_network_settings import start_proxy
        proxy, thread = start_proxy()
        try:
            settings = NetworkSettings(self.root)
            config = validate({"enabled": True, "host": "127.0.0.1", "port": proxy.server_port,
                               "domains": ["source.example.invalid"], "fallback": "direct"})
            with (patch.object(settings, "snapshot", return_value=config),
                  patch.object(nh_api, "BASE", "https://source.example.invalid/api/v2/")):
                with self.assertRaises(OSError):
                    nh_api.fetch("galleries?page=1&per_page=100", "test-proxy-key", settings)
            self.assertEqual(len(proxy.calls), 1)
            method, host, headers = proxy.calls[0]
            self.assertEqual((method, host), ("CONNECT", "source.example.invalid:443"))
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("test-proxy-key", json.dumps(headers))
        finally:
            proxy.shutdown()
            proxy.server_close()
            thread.join(4)

    def api_server(self, reply=source):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockAPI)
        server.requests, server.redirect, server.reply = [], False, reply
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return server

    def test_actual_http_api_headers_metadata_and_no_secrets(self):
        self.archive()
        server = self.api_server()
        key = "test-session-key-160"
        self.collector.configure({"interval": 2, "batch": 3, "key": key})
        with patch.object(nh_api, "BASE", f"http://127.0.0.1:{server.server_port}/api/v2/"):
            self.collector.start("incremental")
            self.collector.thread.join(5)
            s = self.collector.status()
            self.assertEqual(s["job"]["phase"], "completed", s)
            self.assertEqual(len(server.requests), 2)
            listing, tags = server.requests
            self.assertEqual(listing[0], "/api/v2/galleries?page=1&per_page=100")
            self.assertEqual(listing[1]["Authorization"], "Key "+key)
            self.assertIn("ExCatalog/", listing[1]["User-Agent"])
            self.assertNotIn("Cookie", listing[1])
            self.assertNotIn("Authorization", tags[1])
            self.assertEqual(tags[0], "/api/v2/tags/ids?ids=12,15")
            self.assertEqual(s["catalog"]["total"], 4)
            self.assertEqual(s["catalog"]["known"], 2)
            self.assertEqual(self.query("SELECT id,favorites FROM nh_details ORDER BY id"),
                             [(71, 0), (72, None), (73, None), (80, 42)])
            self.assertEqual(self.query("SELECT title,lang,artist FROM works WHERE id=80"),
                             [("port 80", "chinese", "Blue")])
            self.assertNotIn(key, json.dumps(s))
            self.assertNotIn(key.encode(), self.index.path.read_bytes())
            server.redirect = True
            self.collector.start("history")
            self.collector.thread.join(5)
            self.assertEqual(len(server.requests), 3)
            self.assertIn("302", self.collector.status()["job"]["message"])
        restored = NHCollector(nh.NHIndex(self.data, None)).status()
        self.assertFalse(restored["has_key"])
        self.assertEqual(restored["interval"], 2)
        self.assertEqual(restored["batch"], 3)

    def test_malformed_tag_replies_retry_only_that_batch_and_commit_once(self):
        self.collector.configure({"interval": 5, "batch": 50, "key": "test-only-key"})
        job = new_job("history", 2612, 0, False)
        job.update(phase="failed", completed=2611)
        self.collector._persist(job=job)
        replies = iter([b"  <html>test-private-body</html>", b'[{"id":', tag_list([101])])

        def reply(path, *args):
            if path.startswith("galleries?"):
                return page(row(81, 0, tag_ids=list(range(1, 102))), pages=2612)
            if path.endswith("=101"):
                return next(replies)
            return source(path, *args)

        server = self.api_server(reply)
        with patch.object(nh_api, "BASE", f"http://127.0.0.1:{server.server_port}/api/v2/"):
            self.collector.start()
            self.collector.thread.join(5)
        state = self.collector.status()
        job = state["job"]
        self.assertEqual(job["phase"], "completed", job)
        self.assertEqual((job["completed"], job["next_page"], job["requests"]), (2612, 2613, 5))
        self.assertEqual((job["scanned"], job["observed"]), (1, 1))
        self.assertEqual(self.query("SELECT count(*) FROM favorite_history"), [(1,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_tags"), [(101,)])
        self.assertEqual(len(server.requests), 5)
        self.assertIn("page=2612&", server.requests[0][0])
        self.assertEqual([p for p, _ in server.requests[2:]], ["/api/v2/tags/ids?ids=101"]*3)
        self.assertTrue(all("Authorization" not in h for _, h in server.requests[1:]))
        waits = [c.args[0] for c in self.fake_wait.call_args_list]
        self.assertIn(5, waits)
        self.assertIn(10, waits)
        self.assertIn("重试成功", job["recovery"])
        self.assertEqual(job["recovery"], self.collector.status()["job"]["recovery"])
        events = self.collector.diagnostics.page("网络")["events"]
        self.assertEqual([(e["status"], e["attempt"]) for e in events], [(None, 3), (200, 2), (200, 1)])
        self.assertIn("网页", events[-1]["reason"])
        for secret in ("test-only-key", "test-private-body"):
            self.assertNotIn(secret, json.dumps([state, events]))
            self.assertNotIn(secret.encode(), self.index.path.read_bytes())

    def test_empty_tags_keep_committed_readings_and_can_be_repaired_after_restart(self):
        def empty_tags(path, *args):
            if path.startswith("tags/"):
                self.collector.recovery = "先前的资料库恢复提示"
                return b" "
            return source(path, *args)

        server = self.api_server(empty_tags)
        with patch.object(nh_api, "BASE", f"http://127.0.0.1:{server.server_port}/api/v2/"):
            self.collector.start("history")
            self.collector.thread.join(5)
        job = self.collector.status()["job"]
        self.assertEqual((job["phase"], job["next_page"], job["requests"]), ("completed", 2, 4))
        self.assertNotIn("recovery", job)
        for part in ("标签", "空", "3 次"):
            self.assertIn(part, job["tag_warning"])
        self.assertNotIn("API Key", job["tag_warning"])
        self.assertEqual(job["request_counts"], dict(list=1,tags=3,detail=0,retries=2))
        self.assertEqual(self.query("SELECT count(*) FROM works"), [(3,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_tag_queue"), [(2,)])
        before = self.query("SELECT * FROM favorite_history ORDER BY id")
        other = NHCollector(nh.NHIndex(self.data, None))
        self.addCleanup(other.index.close)
        self.addCleanup(other.close)
        with patch.object(nh_api, "fetch", side_effect=source) as requests:
            other.tick()
            self.assertFalse(requests.called)
            self.assertEqual(other.status()["job"]["phase"], "completed")
            other.start("tags")
            other.thread.join(5)
        self.assertEqual(other.status()["job"]["phase"], "completed")
        self.assertEqual(requests.call_count, 1)
        self.assertTrue(requests.call_args.args[0].startswith("tags/"))
        self.assertEqual(self.query("SELECT count(*) FROM nh_tag_queue"), [(0,)])
        self.assertEqual(self.query("SELECT * FROM favorite_history ORDER BY id"), before)
        self.assertEqual(self.query("SELECT count(*) FROM works"), [(3,)])

    def test_pause_during_invalid_json_backoff_stops_the_next_request(self):
        server = self.api_server(lambda *_: b'{')
        waiting = []

        def pause(delay):
            waiting.append(self.collector.status())
            self.collector.pause()
            return True

        self.fake_wait.side_effect = pause
        with patch.object(nh_api, "BASE", f"http://127.0.0.1:{server.server_port}/api/v2/"):
            self.collector.start("history")
            self.collector.thread.join(5)
        self.assertIn("作品列表", waiting[0]["job"]["message"])
        self.assertIn("重试", waiting[0]["job"]["message"])
        self.assertGreater(waiting[0]["wait_until"], 0)
        self.assertEqual(len(server.requests), 1)
        state = self.collector.status()
        self.assertEqual(state["job"]["phase"], "paused")
        self.assertEqual(state["wait_until"], 0)
        self.assertEqual(state["job"]["next_page"], 1)

    def test_valid_json_with_wrong_structure_and_manual_checks_are_not_retried(self):
        server = self.api_server(lambda *_: None)
        with patch.object(nh_api, "BASE", f"http://127.0.0.1:{server.server_port}/api/v2/"):
            self.collector.start("history")
            self.collector.thread.join(5)
            job = self.collector.status()["job"]
            self.assertEqual((job["phase"], job["requests"]), ("failed", 1))
            self.assertIn("结构", job["message"])
            self.collector.last_request = 0
            server.reply = lambda *_: b""
            self.assertFalse(self.collector.verify()["verification"]["ok"])
        self.assertEqual(len(server.requests), 2)

    def test_archive_intake_and_changed_month_keeps_api_data(self):
        first = JAN.replace(b"GROUP_NAME\n", b"GROUP_NAME,TAGS,CHARACTER,UPLOAD_DATE\n").replace(
            b",Circle\n", b",Circle,blue,harbor,1700001000\n")
        def fetch(url, limit):
            return manifest({"2026-01": first}) if url == nh.TREE else first
        self.archive(fetch)
        self.assertEqual(self.query("SELECT uploaded FROM nh_details WHERE id=71")[0][0], 1700001000)
        self.assertEqual(json.loads(self.query("SELECT tags FROM nh_details WHERE id=71")[0][0])["character"], ["harbor"])
        self.collect()
        def changed(url, limit):
            if url == nh.TREE:
                return manifest({"2026-02": FEB}, "d"*40)
            return FEB
        result = self.archive(changed)
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["known"], 2)
        self.assertEqual(self.query("SELECT id,favorites FROM nh_details ORDER BY id"),
                         [(71, 0), (72, None), (73, None), (80, 42)])
        self.assertEqual(self.query("SELECT uploaded FROM nh_details WHERE id=71"), [(1700001000,)])
        self.assertEqual(self.collector.status()["job"]["phase"], "completed")
        self.assertEqual(self.query("PRAGMA quick_check"), [("ok",)])

    def test_old_index_is_reusable_without_redownload(self):
        with closing(sqlite3.connect(self.index.path)) as db:
            db.executescript("""
                CREATE TABLE works(id INTEGER PRIMARY KEY,title TEXT,jp TEXT,pages INTEGER,
                      lang TEXT,artist TEXT,circle TEXT,month TEXT);
                INSERT INTO works VALUES(71,'harbor 01','港口 01',28,'chinese','Blue','Circle','2026-01');
                CREATE TABLE info(revision TEXT,total INTEGER,last TEXT);
                CREATE TABLE imports(month TEXT PRIMARY KEY,blob TEXT,revision TEXT);
            """)
            db.execute("INSERT INTO info VALUES(?,1,'2026-01')", (REV,))
            db.commit()
        self.index.refresh()
        self.assertFalse(self.index.info["extended"])
        self.assertEqual(self.collect()["catalog"]["known"], 2)
        self.assertTrue(self.archive()["extended"])
        self.assertEqual(self.index.info["total"], 4)
        self.assertEqual(self.query("SELECT favorites FROM nh_details WHERE id=80"), [(42,)])

    def test_newest_first_stops_only_after_two_known_pages(self):
        self.archive()
        calls = []
        def fetch(path, *args):
            if path.startswith("tags"):
                return source(path, *args)
            calls.append(path)
            return page(row([80, 71, 79, 72, 73][len(calls)-1], 12), pages=9)
        state = self.collect(fetch=fetch)
        self.assertEqual((len(calls), state["job"]["added"]), (5, 2))
        self.assertEqual(state["catalog"]["known"], 5)
        self.assertEqual(state["job"]["scanned"], 5)

    def test_pause_resume_and_restart_do_not_repeat_a_committed_page(self):
        self.archive()
        blocked, release = threading.Event(), threading.Event()
        def fetch(path, *args):
            if path.startswith("tags"):
                return source(path, *args)
            if "page=2&" in path:
                blocked.set()
                release.wait(5)
                return page(row(89, 11), pages=2)
            return page(row(90, 9), pages=2)
        with patch.object(nh_api, "fetch", side_effect=fetch):
            self.collector.start("history")
            try:
                self.assertTrue(blocked.wait(4))
                self.assertRaises(ValueError, self.index.start)
                self.assertRaises(ValueError, self.collector.start, "history")
                self.assertEqual(self.collector.pause()["job"]["phase"], "pausing")
            finally:
                release.set()
                self.collector.thread.join(5)
        self.assertEqual(self.collector.status()["job"]["phase"], "paused")
        self.assertEqual(self.query("SELECT id FROM works WHERE id>73"), [(90,)])
        other = NHCollector(nh.NHIndex(self.data, None))
        self.addCleanup(other.close)
        with patch.object(nh_api, "fetch", side_effect=fetch) as mocked, patch.object(other.cancel, "wait", return_value=False):
            other.tick()
            self.assertFalse(mocked.called)
            self.assertEqual(other.status()["job"]["next_page"], 2)
            self.assertRaises(ValueError, other.start, "incremental")
            other.start()
            other.thread.join(5)
            self.assertEqual(mocked.call_count, 2)
            self.assertIn("page=2&", mocked.call_args_list[0].args[0])
            self.assertEqual(mocked.call_args_list[1].args[0], "tags/ids?ids=12,15")
            self.assertFalse(other.status()["busy"])
        self.assertEqual(other.status()["job"]["scanned"], 2)
        self.assertEqual(other.status()["catalog"]["total"], 5)

    def test_missing_counts_and_drops_never_erase_prior_observations(self):
        self.collect("history")
        def news(path, *args):
            return page(row(80, None), row(71, 19))
        s = self.collect(fetch=news)
        self.assertEqual(s["catalog"]["known"], 2)
        self.assertEqual(self.query("SELECT favorites FROM nh_details WHERE id=80"), [(42,)])
        self.collect(fetch=lambda *_: page(row(71, 0)))
        self.assertEqual(self.query("SELECT favorites FROM nh_details WHERE id=71"), [(0,)])
        self.assertEqual(self.index.info["known"], 2)

    def test_bad_rows_do_not_commit_or_advance(self):
        self.archive()
        for bad in [None, page(), page(row(77, -1)), page(row(77), row(77)), page(row(True)),
                    page(row(77, 0, tag_ids="test")), page(row(77, True)), page(row(77, 0, num_pages="9")),
                    page(row(77, 9, english_title=""))]:
            with self.subTest(bad=bad):
                state = self.collect(fetch=lambda *_: bad, expect="failed")
                self.assertEqual(state["job"]["next_page"], 1)
                self.assertEqual(state["catalog"]["total"], 3)
                self.assertEqual(self.collector.end()["job"]["phase"], "cancelled")
        self.assertEqual(self.query("SELECT count(*) FROM nh_details WHERE status='active'"), [(0,)])

    def test_tags_merge_across_pages_and_flush_once_at_end(self):
        seen = []
        def fetch(path,*args):
            if path.startswith("tags/"):
                seen.append(tuple(map(int,path.split("=")[1].split(","))))
                return source(path,*args)
            number = int(parse_qs(urlsplit(path).query)["page"][0])
            return page(row(1000+number, number, tag_ids=[12,number+100,number+100]), pages=103)
        state = self.collect("history", fetch)
        self.assertEqual([len(g) for g in seen],[100,4])
        self.assertEqual(sorted(sum(seen,())), [12,*range(101,204)])
        self.assertEqual(state["job"]["request_counts"],dict(list=103,tags=2,detail=0,retries=0))
        self.assertEqual(state["job"]["requests"],105)
        self.assertEqual(self.query("SELECT count(*) FROM works WHERE artist='Blue'"),[(103,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_tag_pending"),[(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_dirty"),[(103,)])
        self.assertEqual(self.query("SELECT count(*) FROM favorite_history"),[(103,)])

    def test_tag_failure_mid_list_defers_only_tags_and_preserves_old_names_until_complete(self):
        self.archive()
        def fetch(path,*args):
            if path.startswith("tags/"):
                raise TimeoutError("private")
            number = int(parse_qs(urlsplit(path).query)["page"][0])
            return page(row(70+number, number, tag_ids=list(range(101,201))), pages=3)
        state = self.collect("history", fetch)
        self.assertEqual(state["job"]["completed"],3)
        self.assertEqual(state["job"]["request_counts"],dict(list=3,tags=3,detail=0,retries=2))
        self.assertEqual(state["catalog"]["queued_tags"],100)
        self.assertNotIn("private",json.dumps(state))
        self.assertEqual(self.query("SELECT artist FROM works WHERE id=71"),[("Blue",)])
        old = json.loads(self.query("SELECT tags FROM nh_details WHERE id=71")[0][0])
        self.assertEqual(old["artist"],["Blue"])
        self.assertIn("chinese",old["language"])
        self.assertEqual(len(old["unresolved"]),100)
        self.archive(lambda url,n: manifest({"2026-01":JAN},"f"*40) if url==nh.TREE else JAN)
        self.assertEqual(self.index.info["queued_tags"],100)
        partial = self.collect("tags",lambda *_: tag_list(range(101,200)))
        self.assertEqual(partial["catalog"]["queued_tags"],1)
        self.assertEqual(partial["job"]["requests"],1)
        self.assertIn("Blue",self.query("SELECT tags FROM nh_details WHERE id=71")[0][0])
        now = self.collect("tags",lambda *_: [{"type":"artist","name":"Harbor","id":200}])
        self.assertEqual(now["catalog"]["queued_tags"],0)
        self.assertEqual(self.query("SELECT count(*) FROM works WHERE artist='Harbor'"),[(3,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_details WHERE tags LIKE '%unresolved%'"),[(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM favorite_history"),[(3,)])

    def test_new_list_replaces_obsolete_pending_assignments_and_omissions_do_not_loop(self):
        def partial(path, *_):
            if path.startswith("tags/"):
                return []
            return page(row(89,tag_ids=[10,11,12]))
        state = self.collect("history",partial)
        self.assertEqual(state["catalog"]["queued_tags"],3)
        self.assertEqual(state["job"]["requests"],2)
        def refresh(path,*args):
            if path.startswith("tags/"):
                self.assertEqual(path,"tags/ids?ids=15")
                return source(path,*args)
            return page(row(89,tag_ids=[15]))
        self.assertEqual(self.collect("history",refresh)["catalog"]["queued_tags"],0)
        self.assertEqual(self.query("SELECT lang FROM works"),[("chinese",)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_tag_pending"),[(0,)])

    def test_legacy_unresolved_names_migrate_once_without_losing_named_tags(self):
        self.archive()
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("DROP TABLE nh_tag_pending")
            db.execute("DROP TABLE nh_tag_queue")
            db.execute("UPDATE nh_details SET tags=?,updated_at=25,status='active' WHERE id=71",
                       (json.dumps({"artist":["Blue"],"unresolved":[15]}),))
        self.index.refresh()
        self.assertEqual(self.index.info["queued_tags"],1)
        self.assertEqual(self.collect("tags")["job"]["requests"],1)
        info=json.loads(self.query("SELECT tags FROM nh_details WHERE id=71")[0][0])
        self.assertEqual(info,{"artist":["Blue"],"language":["chinese"]})
        self.index.refresh()
        self.assertEqual(self.index.info["queued_tags"],0)

    def test_tag_cache_batches_and_interrupted_page(self):
        self.archive()
        received = []
        def fetch(path, *args):
            if path.startswith("galleries"):
                return page(row(81, 71, tag_ids=list(range(1, 228))))
            ids = path.split("=")[1].split(",")
            received.append(len(ids))
            if len(received) == 2:
                raise HTTPError(path, 403, "Denied", {}, None)
            return source(path, *args)
        state = self.collect(fetch=fetch, expect="failed")
        self.assertIn("403", state["job"]["message"])
        self.assertNotIn("API Key", state["job"]["message"])
        self.assertEqual(state["job"]["next_page"], 2)
        self.assertEqual(state["job"]["final_tags"], "complete")
        self.assertEqual(self.query("SELECT count(*) FROM works WHERE id=81"), [(1,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_tag_queue"), [(127,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_tags"), [(100,)])
        self.collect(None, fetch=fetch)
        self.assertEqual(self.query("SELECT count(*) FROM favorite_history WHERE id=81"), [(1,)])
        self.assertEqual(received, [100, 100, 100, 27])
        self.collect(fetch=fetch)
        self.assertEqual(len(received), 4)
        self.assertEqual(self.query("SELECT count(*) FROM nh_tags"), [(227,)])

    def test_rate_limit_wait_persists_and_auth_errors_are_redacted(self):
        self.archive()
        self.collector.schedule(True)
        calls = []
        def limited(path, *_):
            calls.append(path)
            raise HTTPError(path, 429, "no", {"Retry-After": "640"}, None)
        result = self.collect(fetch=limited, expect="failed")
        self.assertEqual(len(calls), 3)
        self.assertTrue(any(c.args[0] >= 640 for c in self.fake_wait.call_args_list))
        self.assertGreater(result["wait_until"], time.time()+630)
        self.assertFalse(result["scheduled"])
        self.assertEqual(NHCollector(nh.NHIndex(self.data, None)).status()["wait_until"], result["wait_until"])
        def denied(path, *_):
            raise HTTPError(path, 401, "test-private", {}, None)
        result = self.collect(None, fetch=denied, expect="failed")
        self.assertIn("401", result["job"]["message"])
        self.assertNotIn("test-private", json.dumps(result))
        self.assertEqual(result["job"]["completed"], 0)

    def test_dates_and_recent_windows_only_fetch_needed_details(self):
        self.collect("history")
        calls = []
        def fetch(path, *args):
            calls.append(path)
            if path.startswith("galleries?"):
                return page(row(80), row(71), pages=17)
            if path.endswith("/72"):
                raise HTTPError(path, 404, "absent", {}, None)
            return source(path, *args)
        result = self.collect("month", fetch)
        self.assertEqual(result["job"]["completed"], 1)
        self.assertEqual(calls[-1], "galleries/71")
        self.assertEqual(result["catalog"]["missing_dates"], 2)
        calls.clear()
        self.collect("week", fetch)
        self.assertEqual(len(calls), 1)
        result = self.collect("dates", fetch)
        self.assertEqual(result["job"]["completed"], 2)
        self.assertEqual(result["job"]["unavailable"], 1)
        self.assertEqual(result["catalog"]["missing_dates"], 0)
        self.assertEqual(self.query("SELECT status FROM nh_details WHERE id=72"), [("unavailable",)])
        self.assertEqual(result["catalog"], self.index.status())
        self.assertEqual(nh.metadata(self.index.path), self.index.info)

    def test_custom_window_keeps_whole_boundary_page_and_fixed_cutoff_after_restart(self):
        self.archive()
        calls = []
        def fetch(path, *args):
            if path.startswith("galleries?"):
                number = int(parse_qs(urlsplit(path).query)["page"][0])
                calls.append(number)
                if len(calls)==2:
                    raise HTTPError(path, 403, "paused", {}, None)
                return page(row(100-number, number, tag_ids=[]), pages=5)
            nid = int(path.split("/")[-1])
            # Page 2 is exactly on the boundary. Page 3 crosses it by one second.
            return {"id": nid, "upload_date": started-14*DAY+nid-98}
        started = int(time.time())
        with patch("nh_collector.time.time", return_value=started):
            state = self.collect("recent", fetch, "failed", days=14)
        self.assertEqual(state["job"]["next_page"], 2)
        other = NHCollector(nh.NHIndex(self.data, None))
        self.addCleanup(other.close)
        with patch.object(nh_api, "fetch", side_effect=fetch), patch.object(other.cancel, "wait", return_value=False), \
                patch("nh_collector.time.time", return_value=started+DAY):
            other.start()
            other.thread.join(5)
        result = other.status()
        self.assertEqual((result["job"]["days"],result["job"]["completed"]), (14,3))
        self.assertIn("近 14 天完成",result["job"]["message"])
        self.assertEqual(calls,[1,2,2,3])
        self.assertEqual(self.query("SELECT favorites FROM nh_details WHERE id=97"),[(3,)])
        self.assertNotIn("week", result["last"])

    def test_schedule_uses_custom_windows_and_only_skips_a_covered_day(self):
        self.archive()
        state = self.collector.set_windows(21, 5)
        self.assertFalse(state["scheduled"])
        self.assertIsNone(self.collector.job)
        self.assertEqual(NHCollector(nh.NHIndex(self.data,None)).status()["windows"],{"week":21,"month":5})
        self.collector.schedule(True)
        with patch.object(nh_api, "fetch", side_effect=source):
            for kind, days in [("incremental", None), ("month", 5), ("week", 21)]:
                self.collector.tick()
                self.collector.thread.join(5)
                job = self.collector.status()["job"]
                self.assertEqual((job["kind"],job.get("days"),job["phase"]), (kind,days,"completed"))
        self.collector.schedule(False)
        for kind, days in [("week", 7), ("month", 30), ("recent", 3650)]:
            result=self.collect(kind, **({"days":days} if kind=="recent" else {}))
            self.assertEqual(result["job"]["days"], days)

    def test_unavailable_boundary_and_later_recovery_change_matching(self):
        self.archive()
        def miss(path, *args):
            if path.startswith("galleries?"):
                return page(row(71, 5, english_title="Harbor 01", japanese_title="港口 01"))
            if path == "galleries/71":
                raise HTTPError(path, 410, "gone", {}, None)
            return source(path, *args)
        item = dict(title="Harbor 01", filecount=28, tags=["language:chinese","artist:blue"])
        state = self.collect("week", miss)
        self.assertEqual(state["job"]["unavailable"], 1)
        self.assertEqual(state["catalog"]["missing_dates"], 0)
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertNotIn("id", nh.match(item, db, with_status=True))
        self.collect()
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(nh.match(item, db, with_status=True)["id"], 71)
        self.assertEqual(nh.metadata(self.index.path), self.index.info)

    def test_transient_failures_retry_without_losing_position_or_leaking_reason(self):
        self.archive()
        calls = []
        def retry(path, *args):
            calls.append(path)
            if len(calls) == 1:
                raise TimeoutError("test-hidden")
            if len(calls) == 2:
                raise HTTPError(path, 503, "test-hidden", {}, None)
            return source(path, *args)
        result = self.collect(fetch=retry)
        self.assertEqual(len(set(calls[:3])), 1)
        self.assertNotIn("test-hidden", json.dumps(result))
        self.assertEqual(result["catalog"]["known"], 2)
        self.assertIn(5, [c.args[0] for c in self.fake_wait.call_args_list])
        self.assertIn(10, [c.args[0] for c in self.fake_wait.call_args_list])

    def test_schedule_low_priority_history_and_no_automatic_restart(self):
        self.archive()
        self.collector.configure({"interval": 4, "batch": 2})
        self.collector.tick()
        self.assertIsNone(self.collector.thread)
        self.collector.schedule(True)
        def fetch(path, *args):
            if path.startswith("galleries?") and self.collector.job["kind"] == "history":
                number = int(parse_qs(urlsplit(path).query)["page"][0])
                return page(row(200-number, 1), pages=4)
            return source(path, *args)
        with patch.object(nh_api, "fetch", side_effect=fetch):
            for kind in ("incremental", "month", "history"):
                self.collector.tick()
                self.collector.thread.join(5)
                state = self.collector.status()
                self.assertEqual(state["job"]["kind"], kind)
                self.assertEqual(state["job"]["phase"], "completed")
            self.assertEqual(state["history_page"], 3)
            self.assertEqual(state["job"]["completed"], 2)
            self.assertIn("week", state["last"])
            before = self.collector.thread
            self.collector.tick()
            self.assertIs(before, self.collector.thread)
            self.collector.control["last"]["history"] -= 7*3600
            self.collector.tick()
            self.collector.thread.join(4)
            self.assertEqual(self.collector.status()["history_page"], 1)
            other = NHCollector(nh.NHIndex(self.data, None))
            other.tick()
            self.assertFalse(other.status()["scheduled"])
            self.assertIsNone(other.thread)
        self.collector.schedule(False)

    def test_history_yields_after_committed_page_then_continues_and_uses_same_limiter(self):
        self.archive()
        c = self.collector
        calls = []
        def fetch(path,*args):
            kind = c.job["kind"]
            page_number = int(parse_qs(urlsplit(path).query)["page"][0])
            calls.append((kind,page_number))
            if len(calls)==1:
                state = c.enqueue("incremental")
                self.assertEqual(state["queue"][0]["priority"],0)
                self.assertRaises(ValueError,c.enqueue,"incremental")
                self.assertRaises(ValueError,c.enqueue,"history")
                return page(row(90,tag_ids=[]),pages=2)
            if kind=="incremental":
                with closing(sqlite3.connect(self.index.path)) as db:
                    queued = json.loads(db.execute("SELECT value FROM nh_state WHERE key='queue'").fetchone()[0])
                    self.assertEqual((queued[0]["kind"], queued[0]["next_page"]),("history",2))
                    self.assertEqual(db.execute("SELECT favorites FROM nh_details WHERE id=90").fetchone()[0],0)
                return page(row(91,tag_ids=[]))
            return page(row(89,tag_ids=[]),pages=2)
        state = self.collect("history",fetch=fetch)
        self.assertEqual(calls,[("history",1),("incremental",1),("history",2)])
        self.assertEqual(state["job"]["completed"],2)
        self.assertEqual(state["job"]["requests"],2)
        self.assertEqual(state["queue"],[])
        self.assertIn("incremental",state["last"])
        self.assertGreaterEqual(self.fake_wait.call_count,2)

    def test_pause_preview_freeze_priority_remove_and_reverify_after_restart(self):
        self.archive()
        c = self.collector
        def stop(*args):
            c.pause()
            return source(*args)
        self.collect("history",stop,expect="paused")
        plan = c.preview({"target":"metadata"},direct=True)
        result = c.confirm(plan["preview_id"], enqueue=True, rank=0)
        self.assertEqual(result["job"]["kind"], "history")
        self.assertEqual(result["queue"][0]["kind"], "smart")
        self.assertEqual(self.query("SELECT count(*) FROM nh_waiting_items"),[(3,)])
        state = c.enqueue("recent", days=10)
        ticket = state["queue"][1]["ticket"]
        self.assertEqual(c.edit_queue(ticket, 3)["queue"][1]["priority"],3)
        c.edit_queue(ticket,None)
        self.assertRaises(ValueError,c.edit_queue,ticket,1)
        other = NHCollector(nh.NHIndex(self.data,None))
        self.addCleanup(other.index.close)
        self.addCleanup(other.close)
        with patch.object(nh_api,"fetch",side_effect=source) as request, patch.object(other.cancel,"wait",return_value=False):
            other.tick()
            with self.assertRaisesRegex(ValueError,"验证"):
                other.start()
            self.assertFalse(request.called)
            other.verify()
            other.start()
            other.thread.join(6)
            self.assertEqual(other.status()["job"]["phase"],"completed")
            self.assertTrue(request.call_args_list[1].args[0].startswith("galleries/"))
            self.assertEqual(other.status()["job"]["kind"],"history")
            self.assertEqual(other.status()["queue"],[])
        self.assertEqual(self.query("SELECT count(*) FROM nh_waiting_items"),[(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_smart_queue"),[(0,)])

    def test_daily_date_budget_counts_retries_yields_and_resumes_next_day(self):
        self.archive()
        self.collect()
        c = self.collector
        c.configure(dict(interval=2, batch=20, date_budget=2))
        calls=[]
        def fetch(path,*args):
            calls.append((c.job["kind"],path))
            if len(calls)==1:
                c.enqueue("incremental",rank=3)
                raise TimeoutError()
            return source(path,*args)
        with patch("collection_policy.today",return_value=20260101):
            state = self.collect("dates",fetch=fetch)
            self.assertEqual(state["job"]["kind"],"incremental")
            self.assertEqual(state["date_used"],2)
            self.assertTrue(state["queue"][0]["deferred"])
            self.assertTrue(state["queue_armed"])
            self.index.refresh()
            self.assertTrue(c.status()["queue_armed"])
            self.assertFalse(c.status()["verify_queue"])
            c.tick()
            self.assertEqual([k for k,_ in calls if k=="dates"],["dates","dates"])
            self.assertEqual(calls[0][1],calls[1][1])
        with patch("collection_policy.today",return_value=20260102), patch.object(nh_api,"fetch",side_effect=fetch):
            c.tick()
            c.thread.join(5)
            self.assertEqual(c.status()["date_used"],2)
            self.assertEqual(c.status()["job"]["phase"],"completed")
            self.assertEqual(c.status()["queue"],[])
            self.assertEqual(c.status()["catalog"]["missing_dates"],0)
            self.assertFalse(c.status()["queue_armed"])

    def test_daily_smart_metadata_budget_does_not_lose_frozen_items(self):
        self.archive()
        c = self.collector
        c.configure(dict(interval=1,batch=5,date_budget=1))
        with patch.object(nh_api,"fetch",side_effect=source) as fetch:
            plan = c.preview({"target":"metadata"})
            c.confirm(plan["preview_id"])
            c.thread.join(6)
            self.assertEqual(c.status()["job"]["phase"],"paused")
            self.assertTrue(c.status()["job"]["deferred"])
            self.assertEqual(self.query("SELECT count(*) FROM nh_smart_queue"),[(2,)])
            self.assertEqual(fetch.call_count,1)
            c.pause()
            with patch("collection_policy.today",return_value=21000102):
                c.tick()
                self.assertEqual(fetch.call_count,1)
            c.configure(dict(interval=1,batch=5,date_budget=3))
            c.start()
            c.thread.join(5)
        self.assertEqual(c.status()["date_used"],3)
        self.assertEqual(c.status()["job"]["phase"],"completed")

    def test_smart_queue_can_yield_between_items_and_resume_without_duplicate_details(self):
        self.archive()
        c=self.collector
        calls=[]
        def fetch(path,*args):
            calls.append((c.job["kind"],path))
            if len(calls)==1:
                c.enqueue("incremental")
            if path.startswith("galleries?"):
                self.assertEqual(self.query("SELECT count(*) FROM nh_waiting_items"),[(2,)])
                return page(row(92,13,tag_ids=[]))
            return source(path,*args)
        with patch.object(nh_api,"fetch",side_effect=fetch):
            plan=c.preview({"target":"metadata"},direct=True)
            c.confirm(plan["preview_id"])
            c.thread.join(5)
        self.assertEqual([k for k,p in calls],["smart","incremental","smart","smart"])
        self.assertEqual(len(set(p for k,p in calls)),4)
        self.assertEqual(c.status()["job"]["phase"],"completed")
        self.assertEqual(self.query("SELECT count(*) FROM nh_waiting_items"),[(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM nh_smart_queue"),[(0,)])

    def test_priority_handoff_does_not_run_following_jobs_after_source_refusal(self):
        self.archive()
        c=self.collector
        calls=[]
        def fetch(path,*args):
            calls.append(c.job["kind"])
            if len(calls)==1:
                c.enqueue("incremental")
                return page(row(90,tag_ids=[]),pages=2)
            raise HTTPError(path,403,"mock",{},None)
        state=self.collect("history",fetch=fetch,expect="failed")
        self.assertEqual(calls,["history","incremental"])
        self.assertFalse(state["queue_armed"])
        self.assertEqual(state["queue"][0]["next_page"],2)
        c.tick()
        self.assertFalse(c.status()["busy"])
        c.end()
        final=self.collect(None,fetch=lambda *_:page(row(89,tag_ids=[]),pages=2))
        self.assertEqual(final["job"]["kind"],"history")
        self.assertEqual(final["job"]["completed"],2)

    def test_interrupted_running_state_is_never_resumed_implicitly(self):
        self.collect("history")
        with closing(sqlite3.connect(self.index.path)) as db, db:
            state = self.collector.status()["job"]
            state.update(phase="running", next_page=5)
            db.execute("UPDATE nh_state SET value=? WHERE key='job'", (json.dumps(state),))
        instance = NHCollector(nh.NHIndex(self.data, None))
        instance.tick()
        self.assertIsNone(instance.thread)
        self.assertEqual(instance.status()["job"]["phase"], "paused")
        self.assertEqual(instance.status()["job"]["next_page"], 5)
        self.assertRaises(ValueError, instance.schedule, True)

    def test_legacy_window_keeps_preset_when_schedule_is_edited(self):
        self.collect("history")
        self.collector.set_windows(2, 60)
        with closing(sqlite3.connect(self.index.path)) as db, db:
            state = self.collector.status()["job"]
            state.update(kind="week", automatic=True, phase="running", next_page=3)
            db.execute("UPDATE nh_state SET value=? WHERE key='job'", (json.dumps(state),))
        instance=NHCollector(nh.NHIndex(self.data,None))
        self.addCleanup(instance.close)
        self.assertEqual(instance.status()["job"]["days"], 7)
        self.assertEqual(instance.status()["windows"]["week"], 2)
        self.assertFalse(instance.status()["scheduled"])

    def test_late_response_after_shutdown_cannot_replace_a_new_checkpoint(self):
        self.archive()
        pending, release = threading.Event(), threading.Event()
        def blocked(path, *_):
            pending.set()
            release.wait(10)
            raise HTTPError(path, 429, "rate limit", {"Retry-After": "920"}, None)
        with patch.object(nh_api, "fetch", side_effect=blocked):
            self.collector.start("history")
            self.assertTrue(pending.wait(5))
            try:
                self.collector.close()
                restarted = NHCollector(nh.NHIndex(self.data, None))
                self.assertEqual(restarted.status()["job"]["phase"], "paused")
                restarted.end()
                restarted.configure({"interval": 6, "batch": 12})
            finally:
                release.set()
                self.collector.thread.join(5)
        state = NHCollector(nh.NHIndex(self.data, None)).status()
        self.assertEqual(state["job"]["phase"], "cancelled")
        self.assertEqual(state["interval"], 6)
        self.assertEqual(state["wait_until"], 0)

    def test_empty_settings_do_not_advertise_an_installed_directory(self):
        self.collector.configure({"interval": 7, "batch": 10})
        self.assertFalse(self.index.status()["available"])
        self.assertFalse(self.collector.status()["catalog"]["available"])
        self.archive()
        self.assertEqual(self.collector.status()["interval"], 7)
        self.assertTrue(self.index.status()["available"])

    def test_write_failure_leaves_page_and_checkpoint_together(self):
        self.archive()
        with closing(sqlite3.connect(self.index.path)) as db:
            db.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON nh_details WHEN NEW.id=80
                          BEGIN SELECT RAISE(ABORT,'disk full'); END""")
        result = self.collect(expect="failed")
        self.assertEqual(result["job"]["next_page"], 1)
        self.assertEqual(self.query("SELECT count(*) FROM works WHERE id=80"), [(0,)])
        self.assertEqual(nh.metadata(self.index.path)["total"], 3)
        with closing(sqlite3.connect(self.index.path)) as db:
            db.execute("DROP TRIGGER simulate_failure")
        self.assertEqual(self.collect(None)["catalog"]["total"], 4)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = example(self.root)
        server = self.server = Server(("127.0.0.1", 0), self.catalog)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.object(server.nh_collector.cancel, "wait",
                                       side_effect=lambda delay: server.nh_collector.cancel.is_set()))
        self.enterContext(patch.object(nh_api, "fetch", side_effect=source))

    def api(self, path="/api/nh/collector", data=None, valid=True):
        req = Request(self.url+path, data=None if data is None else json.dumps(data).encode(),
                      headers={"X-Catalog-Token": self.server.action_token if valid else "wrong",
                               "Content-Type": "application/json", "Origin": self.url})
        with urlopen(req, timeout=8) as r:
            return json.load(r)

    def test_restart_requires_verification_even_for_single_legacy_checkpoint(self):
        c=self.server.nh_collector
        c.configure(dict(interval=1,batch=25))
        c._persist(job=dict(new_job("history",1,0,False),phase="paused"))
        self.server.nh_index.refresh()
        c.reset_access()
        self.assertTrue(self.api()["verify_queue"])
        with self.assertRaises(HTTPError) as caught:
            self.api(data={"action":"resume"})
        self.assertEqual(caught.exception.code,400)
        caught.exception.close()
        self.assertFalse(nh_api.fetch.called)
        self.assertTrue(self.api(data={"action":"verify"})["verification"]["ok"])
        self.api(data={"action":"resume"})
        c.thread.join(5)
        self.assertEqual(c.status()["job"]["phase"],"completed")

    def test_access_settings_storage_error_uses_safe_specific_message(self):
        error = sqlite3.OperationalError("private-storage-path")
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY
        with patch.object(self.server.nh_collector, "_persist", side_effect=error):
            with self.assertRaises(HTTPError) as result:
                self.api(data={"action":"configure", "interval":5, "batch":50})
        with result.exception as response:
            self.assertEqual(response.code, 503)
            reason = json.load(response)["error"]
        self.assertIn("写入权限", reason)
        self.assertNotIn("private-storage-path", reason)

    def test_api_custom_days_are_separate_from_schedule(self):
        for invalid in [True, None, "12", 0, -1, 2.1, 3651]:
            for payload in ({"action":"windows","daily":invalid,"weekly":30},
                            {"action":"start","kind":"recent","days":invalid}):
                with self.assertRaises(HTTPError) as error:
                    self.api(data=payload)
                self.assertEqual(error.exception.code,400)
                error.exception.close()
        s=self.api(data={"action":"windows","daily":1,"weekly":3650})
        self.assertEqual(s["windows"], {"week":1,"month":3650})
        self.assertFalse(s["scheduled"])
        self.api(data={"action":"start","kind":"history"})
        self.server.nh_collector.thread.join(5)
        self.api(data={"action":"start","kind":"recent","days":9})
        self.server.nh_collector.thread.join(5)
        s=self.api()
        self.assertEqual((s["job"]["days"],s["job"]["phase"]), (9,"completed"))
        self.assertEqual(s["windows"], {"week":1,"month":3650})

    def test_api_rejects_untrusted_actions_and_preserves_ex_state(self):
        for payload, code in [({"action": "start", "kind": "history"}, 403),
                              ({"action": "start", "kind": "invalid"}, 400),
                              ({"action": "start", "kind": None}, 400),
                              ({"action": "configure", "interval": True, "batch": 1}, 400),
                              ({"action": "configure", "interval": 5, "batch": 10, "key": "\n"}, 400),
                              ({"action": "configure", "interval": 5, "batch": 10, "url": "invalid"}, 400),
                              ({"action": "schedule", "enabled": "yes"}, 400),
                              ({"action": "resume"}, 400)]:
            with self.assertRaises(HTTPError) as r:
                self.api(data=payload, valid=code != 403)
            self.assertEqual(r.exception.code, code)
            r.exception.close()
        self.assertFalse(self.api()["catalog"]["available"])
        state = self.api(data={"action": "configure", "interval": 5, "batch": 2, "key": "test-api-key"})
        self.assertTrue(state["has_key"])
        self.assertNotIn("test-api-key", json.dumps(state))
        self.assertTrue(self.api(data={"action": "start", "kind": "history"})["busy"])
        self.server.nh_collector.thread.join(5)
        self.assertEqual(self.api()["catalog"]["known"], 2)
        self.assertIsNone(self.api("/api/collector")["job"])
        item = next(i for i in self.api("/api/records")["items"] if i["gid"] == 1)
        self.assertEqual((item["reading_state"], item["favorite_count"], item["nh"]["id"]), ("watched", 123, 71))
        state = self.api(data={"action": "configure", "interval": 5, "batch": 2, "clear_key": True})
        self.assertFalse(state["has_key"])

    def test_full_backup_includes_n_library_and_older_backup_keeps_it(self):
        engine = LibraryMaintenance(self.catalog.path, self.root)
        old_backup = engine.backup(True)
        self.api(data={"action": "start", "kind": "history"})
        self.server.nh_collector.thread.join(5)
        private = engine.backup()
        self.assertFalse((Path(private["path"])/"data"/"nh-catalog.sqlite3").exists())
        ready = engine.prepare_restore(old_backup["path"], True)
        engine.restore(ready["id"])
        path = self.server.nh_index.path
        self.assertEqual(nh.metadata(path)["known"], 2)
        backup = engine.backup(True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE nh_details SET checked_at=NULL,favorites=NULL")
        ready = engine.prepare_restore(backup["path"], True)
        self.assertEqual(ready["summary"]["nh_total"], 3)
        manager = self.server.maintenance
        manager.start("restore", identifier=ready["id"])
        manager.thread.join(10)
        self.assertEqual(manager.state["phase"], "completed", manager.state)
        self.assertEqual(nh.metadata(path)["known"], 2)
        self.assertFalse(self.api()["scheduled"])
        self.assertEqual(self.api()["catalog"]["known"], 2)


if __name__ == "__main__":
    unittest.main()
