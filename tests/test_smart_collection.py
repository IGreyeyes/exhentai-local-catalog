"""Offline, resumable smart collection with deterministic local catalogs."""
from contextlib import closing
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import collection_policy as policy
from favorites import Collector, GalleryCounts, RetryableFetch
import nh_api
import nh_catalog
from nh_collector import NHCollector
import test_nh_collector as native
import test_rating_library_collection as library


class SmartExTests(unittest.TestCase):
    def setUp(self):
        self.fx = library.RatingLibraryCollectionTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.c = self.fx.collector
        self.store = self.c.store

    def plan(self, target="missing", **opts):
        self.fx.configure(collection_mode="smart", smart=dict(target=target, **opts))
        return self.c.preview({"title":["query ignored by whole library"]})

    def run_plan(self, plan, repeat=False):
        self.c.verified = True
        self.c.start({},plan["preview_id"],repeat=repeat)
        if self.c.thread:
            self.fx.finish()
        return self.c.status()["job"]

    def test_missing_skips_zero_inactive_and_blacklist_and_requires_confirmation(self):
        plan = self.plan()
        self.assertEqual((plan["total"], plan["pending"],plan["skipped"]),(8,6,2))
        self.assertFalse(self.fx.calls)
        with self.assertRaises(ValueError):
            self.c.start({},plan["preview_id"])
        with self.assertRaises(ValueError):
            self.c.start({},"bogus")
        self.assertEqual(self.run_plan(plan)["succeeded"],6)
        self.assertEqual(self.fx.calls,[12,11,5,4,2,1])
        self.assertEqual(self.plan()["pending"],0)
        self.assertTrue(self.c.verify({})["no_request"])

    def test_stale_only_and_metadata_priority(self):
        job = self.run_plan(self.plan("stale", days=30))
        self.assertEqual((self.fx.calls,job["succeeded"]),([6],1))
        self.fx.calls.clear()
        self.c.store.save(2,0,"e-hentai.org",0)
        self.c.fetcher = lambda settings,gid,token: GalleryCounts(0,0 if gid!=1 else None)
        job = self.run_plan(self.plan("metadata"))
        self.assertIn("1 部缺评分人数",job["message"])
        self.assertEqual(job["total"],7)
        self.assertEqual(self.plan("metadata")["pending"],1)

    def test_failures_match_category_host_and_current_link(self):
        with self.store.connection() as db:
            for gid,reason,token,host in [(1,"网络连接超时","abcdef0123","e-hentai.org"),
                    (2,"未找到这部作品","abcdef0123","e-hentai.org"),
                    (4,"网络超时","old-token","e-hentai.org"),(5,"网络超时","abcdef0123","exhentai.org"),
                    (11,"尚不能确认作品已删除","abcdef0123","e-hentai.org")]:
                self.store._save_failure(db,gid,token,host,reason,3,1)
        self.assertEqual(self.plan("failed")["pending"],3)
        self.assertEqual(self.plan("failed",failure="uncertain")["pending"],1)
        self.run_plan(self.plan("failed",failure="network"))
        self.assertEqual(self.fx.calls,[1])
        self.assertEqual(self.plan("failed",failure="unavailable")["pending"],1)

    def test_saved_smart_rule_survives_restart_and_skips_new_reads(self):
        plan = self.plan("missing")
        self.c.verified = True
        with patch.object(self.c,"_launch"):
            self.c.start({},plan["preview_id"])
        self.c.close()
        self.store.save(12,0,"e-hentai.org")
        worker = Collector(self.fx.catalog,self.fx.fetch)
        self.addCleanup(worker.close)
        worker.configure({"host":"e-hentai.org","collection_mode":"full"})
        worker.settings["interval"] = 0.00001
        self.assertEqual(worker.status()["job"]["state"],"paused")
        self.assertTrue(worker.verify(None)["verification_only"])
        self.fx.calls.clear()
        plan = worker.preview({},"resume")
        self.assertEqual(plan["pending"],5)
        worker.resume(preview_id=plan["preview_id"])
        worker.thread.join(5)
        self.assertEqual(self.fx.calls,[11,5,4,2,1])

    def test_confirmed_unavailable_is_skipped_until_specific_retry(self):
        with self.store.connection() as db:
            self.store._save_failure(db,1,"abcdef0123","e-hentai.org",
                                     "用户已在浏览器确认该作品不可访问，已跳过。",1,0)
        self.c.verification_unavailable.add(1)
        self.assertEqual(self.plan()["pending"],5)
        self.run_plan(self.plan("failed",failure="unavailable"))
        self.assertEqual(self.fx.calls,[1])

    def test_stable_ordinary_reading_is_deferred_until_monthly_refresh(self):
        now = int(time.time())
        with self.store.connection() as db:
            db.execute("DELETE FROM favorite_history WHERE id=6")
            db.execute("INSERT INTO favorite_history VALUES(6,?,99)",(now-32*policy.DAY,))
            db.execute("UPDATE favorites SET checked_at=? WHERE gid=6",(now-10*policy.DAY,))
        self.assertEqual(self.plan("sample")["pending"],6)
        with self.store.connection() as db:
            db.execute("INSERT INTO favorite_history VALUES(6,?,83)",(now-18*policy.DAY,))
        self.assertEqual(self.plan("sample")["pending"],7)

    def test_sample_orders_recent_then_hot_and_respects_daily_budget(self):
        now = int(time.time())
        with closing(sqlite3.connect(self.fx.path)) as db, db:
            db.execute("UPDATE gallery SET posted=? WHERE gid=1",(now-60,))
        self.store.save(4,1200,"e-hentai.org")
        with self.store.connection() as db:
            db.execute("UPDATE favorites SET checked_at=? WHERE gid=4",(now-2*policy.DAY,))
        plan = self.plan("sample",budget=2)
        self.assertEqual(plan["pending"],2)
        self.assertEqual(self.run_plan(plan,repeat=True)["succeeded"],2)
        self.assertEqual(self.fx.calls,[1,4])
        self.assertGreater(self.c.next_sample,now)
        self.c.next_sample = now-1
        self.c.run_due_sample()
        self.assertEqual(self.fx.calls,[1,4])
        self.c.stop_sample()
        self.assertEqual(self.plan("sample",budget=2)["pending"],0)
        self.assertEqual(self.plan("sample",budget=3)["pending"],1)
        with self.store.connection() as db:
            db.execute("UPDATE collector_state SET value=0 WHERE key='sample_day'")
        self.assertEqual(self.plan("sample",budget=2)["pending"],2)

    def test_each_retry_costs_budget_and_stops_timer(self):
        plan = self.plan("sample",budget=1)
        with patch.object(self.c,"_wait_for_request",return_value=True), patch.object(
                self.c,"fetcher",side_effect=RetryableFetch("网络错误")) as source:
            job = self.run_plan(plan,repeat=True)
        self.assertEqual((job["state"],source.call_count,self.c.next_sample),("paused",1,0))
        self.assertIn("预算",job["message"])
        with self.assertRaisesRegex(ValueError,"预算"):
            self.c.preview({},"resume")

    def test_rejects_invalid_thresholds(self):
        for opts in (dict(days=0),dict(budget=True),dict(hot=-1),dict(failure="unknown"),dict(target="unknown")):
            with self.assertRaises(ValueError):
                self.plan(**opts)


class SmartNHTests(unittest.TestCase):
    def setUp(self):
        self.fx = native.CollectorTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.archive()
        self.c = self.fx.collector
        self.index = self.fx.index
        self.requests = []

    def plan(self,target="missing",direct=False,**opts):
        return self.c.preview(dict(target=target,**opts),direct)

    def run_plan(self, plan, source=native.source, *, repeat=False, phase="completed"):
        def fetch(path,*args):
            self.requests.append(path)
            return source(path,*args)
        with patch.object(nh_api,"fetch",side_effect=fetch):
            self.c.confirm(plan["preview_id"],repeat)
            self.c.thread.join(6)
        state = self.c.status()
        self.assertFalse(state["busy"],state)
        self.assertEqual(state["job"]["phase"],phase,state)
        self.assertEqual(nh_catalog.metadata(self.index.path),self.index.info)
        return state["job"]

    def test_list_only_writes_targets_preserves_zero_and_records_omissions(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=0,checked_at=10 WHERE id=71")
        self.index.refresh()
        plan = self.plan()
        self.assertEqual((plan["pending"],plan["skipped"],plan["requests"],plan["method"]),(2,1,1,"list"))
        self.assertFalse(self.requests)
        job = self.run_plan(plan,lambda *_: native.page(native.row(71,8), native.row(72,0),
                                                        native.row(73,None),native.row(81,5)))
        self.assertEqual((job["observed"],job["unresolved"],len(self.requests)),(1,1,1))
        self.assertEqual(self.fx.query("SELECT id,favorites FROM nh_details ORDER BY id"),[(71,0),(72,0),(73,None)])
        self.assertEqual(self.fx.query("SELECT checked_at FROM nh_details WHERE id=71"),[(10,)])
        self.assertEqual(self.plan("failed",failure="missing")["pending"],1)
        self.assertEqual(self.plan()["method"],"detail")
        self.run_plan(self.plan())
        self.assertEqual(self.requests[-1],"galleries/73")
        self.assertEqual(self.plan()["pending"],0)
        self.assertEqual(self.plan("stale",days=30)["pending"],1)

    def test_metadata_only_and_specific_failure_retry(self):
        def unavailable(*_):
            raise HTTPError("test",404,"not in logs",{},None)
        job = self.run_plan(self.plan("metadata"),unavailable)
        self.assertEqual((job["unavailable"],job["unresolved"]),(3,3))
        self.assertEqual(self.plan()["pending"],0)
        self.assertEqual(self.plan("failed",failure="network")["pending"],0)
        job = self.run_plan(self.plan("failed",failure="unavailable"))
        self.assertEqual((job["observed"],self.plan("metadata")["pending"]),(3,0))
        self.assertEqual(self.plan("failed")["pending"],0)

    def test_preview_expiry_scope_and_direct_confirmation(self):
        with self.assertRaises(ValueError):
            self.c.start("smart")
        for opts in (dict(target="bad"),dict(days=True),dict(failure="uncertain"),dict(budget=0)):
            with self.assertRaises(ValueError):
                self.plan(**opts)
        plan = self.plan(direct=True)
        self.assertEqual(plan["method"],"detail")
        self.index.refresh()
        with self.assertRaises(ValueError):
            self.c.confirm(plan["preview_id"])
        self.c.preview({"target":"missing"})
        self.c.preview_data["expires"] = 0
        with self.assertRaises(ValueError):
            self.c.confirm(self.c.preview_data["preview_id"])

    def test_sampling_budget_includes_retry_and_timer_not_restored(self):
        def timeout(*_):
            raise TimeoutError("test-secret-never-recorded")
        plan = self.plan("sample",budget=2)
        job = self.run_plan(plan,timeout,repeat=True)
        self.assertEqual((job["requests"],len(self.requests)),(2,2))
        self.assertIn("预算",job["message"])
        self.assertTrue(self.c.status()["scheduled"])
        self.c.next_sample = 1
        with patch.object(nh_api,"fetch") as fetch:
            self.c.tick()
            self.c.thread.join(5)
            fetch.assert_not_called()
        self.c.schedule(False)
        self.assertEqual(self.plan("sample",budget=2)["pending"],0)
        worker = NHCollector(nh_catalog.NHIndex(self.fx.data,None))
        self.addCleanup(worker.close)
        self.assertFalse(worker.status()["scheduled"])
        self.assertEqual(worker.status()["sample_used"],2)
        events = self.c.diagnostics.page()["events"]
        self.assertNotIn("test-secret",json.dumps(events))
        self.assertIn("超时",str(events))

    def test_invalid_json_in_detail_shares_retry_limit_and_daily_budget(self):
        def offline(*_):
            if len(self.requests) == 1:
                raise TimeoutError()
            raise nh_api.InvalidJSON(200, "收到空响应")

        job = self.run_plan(self.plan("sample", budget=2), offline)
        self.assertEqual(self.requests, [self.requests[0]] * 2)
        self.assertIn("galleries/", self.requests[0])
        self.assertEqual((job["requests"], job["observed"], self.c.status()["sample_used"]), (2, 0, 2))
        self.assertIn("预算", job["message"])

    def test_interruption_preserves_detail_queue_and_archive_replacement(self):
        wait,release = threading.Event(),threading.Event()
        def fetch(path,*args):
            self.requests.append(path)
            if len(self.requests)==2:
                wait.set()
                release.wait(5)
            return native.source(path,*args)
        with patch.object(nh_api,"fetch",side_effect=fetch):
            self.c.confirm(self.plan(direct=True)["preview_id"])
            self.assertTrue(wait.wait(5))
            self.c.pause()
            release.set()
            self.c.thread.join(5)
        self.assertEqual(self.c.status()["job"]["remaining_items"],2)
        self.fx.archive()
        worker = NHCollector(nh_catalog.NHIndex(self.fx.data,None))
        self.addCleanup(worker.close)
        self.assertFalse(worker.status()["busy"])
        self.assertEqual(worker.status()["job"]["phase"],"paused")
        with patch.object(nh_api,"fetch",side_effect=fetch),patch.object(worker.cancel,"wait",return_value=False):
            worker.start()
            worker.thread.join(5)
        self.assertEqual(worker.status()["job"]["phase"],"completed")
        self.assertEqual(self.requests.count(self.requests[0]),1)
        self.assertEqual(self.fx.query("SELECT count(*) FROM nh_smart_queue"),[(0,)])
        self.assertEqual(self.fx.query("SELECT count(*) FROM favorite_history"),[(3,)])

    def test_network_error_and_bad_detail_keep_only_safe_categories(self):
        self.index.indexing = True
        self.c.configure(dict(interval=2,batch=10,key="test-key-hidden"))
        def fail(*_):
            raise TimeoutError("test-hidden")
        self.run_plan(self.plan(direct=True),fail,phase="failed")
        self.c.end()
        self.assertEqual(self.plan("failed",failure="network")["pending"],1)
        job = self.run_plan(self.plan("failed"),lambda *_: {"id":0},phase="failed")
        self.assertEqual(job["completed"],0)
        self.c.end()
        self.assertEqual(self.plan("failed",failure="invalid")["pending"],1)
        events = self.c.diagnostics.page()["events"]
        self.assertIn("跨站索引更新中",str(events))
        self.assertNotIn("test-hidden",str(events))
        self.assertNotIn(b"test-key-hidden",self.c.diagnostics.path.read_bytes())
        self.assertNotIn(b"test-key-hidden",self.index.path.read_bytes())

    def test_timestamp_alone_never_counts_as_a_readout(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET checked_at=10 WHERE id=71")
            db.execute("UPDATE nh_details SET favorites=0,checked_at=5 WHERE id=72")
        self.index.refresh()
        self.assertEqual(self.index.info["known"],1)
        self.assertEqual(self.index.info["checked_at"],5)
        self.assertEqual([item["id"] for item in self.c.status()["recent"]],[72])
        self.assertEqual(self.plan()["pending"],2)

    def test_paused_queue_survives_full_library_restore_and_skips_synced_row(self):
        from maintenance import LibraryMaintenance
        from app import Catalog
        from test_maintenance import MaintenanceTests
        path = self.fx.data/"catalog.sqlite3"
        MaintenanceTests().make_catalog(path,2,100)
        catalog = Catalog(path)
        engine = LibraryMaintenance(catalog.path,self.fx.root)
        def blocked(*args):
            self.c.pause()
            return native.source(*args)
        self.run_plan(self.plan(direct=True),blocked,phase="paused")
        backup=engine.backup(include_catalog=True)
        self.c.end()
        self.assertEqual(self.fx.query("SELECT count(*) FROM nh_smart_queue"),[(0,)])
        restored=engine.prepare_restore(backup["path"],include_catalog=True)
        engine.restore(restored["id"])
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=0,checked_at=? WHERE id=71",(int(time.time()),))
        self.index.refresh()
        self.assertEqual(self.c.status()["job"]["phase"],"paused")
        self.assertEqual(self.fx.query("SELECT count(*) FROM nh_smart_queue"),[(3,)])
        with patch.object(nh_api,"fetch",side_effect=native.source) as source:
            self.c.start()
            self.c.thread.join(6)
        self.assertEqual(source.call_count,2)
        self.assertEqual(self.c.status()["job"]["skipped"],1)
        self.assertEqual(self.fx.query("SELECT favorites FROM nh_details WHERE id=71"),[(0,)])
