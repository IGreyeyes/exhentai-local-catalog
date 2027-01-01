"""Layered collection against temporary SQLite files and an in-process source."""
from contextlib import closing
import sqlite3
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import nh_api
import nh_catalog
import nh_schedule as layers
from nh_collector import NHCollector, DAY
import test_nh_collector as fixture


class LayerTests(unittest.TestCase):
    setUp = fixture.CollectorTests.setUp
    archive = fixture.CollectorTests.archive
    query = fixture.CollectorTests.query
    collect = fixture.CollectorTests.collect

    def setup_plan(self, **changes):
        self.archive()
        self.worker = self.collector
        self.now = int(time.time())
        self.worker.plan(dict(tiered=True,**changes))

    def run_lane(self, lane, fetch=fixture.source):
        state = self.collect(layers.TASKS[lane],fetch,automatic=True,lane=lane)
        self.assertEqual(state["job"]["lane"],lane)
        return state

    def test_plan_no_network_and_archive_retains_tracking_and_disabled_start(self):
        self.setup_plan()
        c = self.worker
        with patch.object(nh_api,"fetch") as fetch:
            self.assertTrue(c.tracking(71,True)["tracked"])
            self.assertTrue(c.tracking(71,True)["tracked"])
            self.assertEqual(c.tracking()["total"],1)
            for invalid in ({"tiered":1},{"limit":False},{"weekly":5},{"budget":0},{"batch":0},{"recheck":1001}):
                self.assertRaises(ValueError,c.plan,invalid)
            self.assertRaises(ValueError,c.tracking,98765,True)
            self.assertRaises(ValueError,c.tracking,True,True)
            result = c.plan(dict(tiered=True,limit=5,budget=12),preview=True)
            self.assertEqual((result["tracked"],result["daily"]["focus"]),(1,12))
            self.assertEqual(c.status()["plan"]["limit"],200)
            c.schedule(True)
            self.assertTrue(c.tracking(71)["active"])
            self.assertRaises(ValueError,c.plan,layers.DEFAULTS)
            c.schedule(False)
            self.archive()
            other = NHCollector(nh_catalog.NHIndex(self.data,None))
            self.addCleanup(other.close)
            other.tick()
            self.assertTrue(other.status()["plan"]["tiered"])
            self.assertFalse(other.status()["scheduled"])
            self.assertTrue(other.tracking(71)["tracked"])
            self.assertFalse(other.tracking(71,False)["tracked"])
            fetch.assert_not_called()

    def test_cold_start_coalesces_windows_and_rotates_even_after_coverage(self):
        self.setup_plan(batch=1)
        c = self.worker
        c.schedule(True)
        calls=[]
        def fetch(path,*args):
            calls.append((c.job["lane"],path))
            if path.startswith("galleries?"):
                return fixture.page(fixture.row(71,50,tag_ids=[]),pages=1)
            return fixture.source(path,*args)
        with patch.object(nh_api,"fetch",side_effect=fetch):
            for lane in ("incremental","weekly","focus","history","recheck"):
                c.tick()
                c.thread.join(5)
                status = c.status()
                self.assertEqual((status["job"]["lane"],status["job"]["phase"]),(lane,"completed"),status)
            self.assertIn("quick",status["tiered_last"])
            self.assertIn("daily",status["tiered_last"])
            self.assertEqual(status["history_page"],1)
            self.assertNotIn("focus",[k for k,_ in calls])
            self.assertEqual(sum("galleries/71" in p for _,p in calls),1)
            c.control["tiered_last"]["quick"] -= 3*3600
            c.tick()
            c.thread.join(5)
            self.assertEqual(c.job["lane"],"quick")
            c.control["tiered_last"]["history"] -= 6*3600
            c.index.info["known"]=c.index.info["total"]
            c.tick()
            c.thread.join(5)
            self.assertEqual(c.job["lane"],"history")

    def test_recheck_preserves_old_reading_and_excludes_recent_failure(self):
        self.setup_plan(recheck=1)
        c = self.worker
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.executemany("UPDATE nh_details SET status='unavailable',favorites=8,checked_at=?,updated_at=? WHERE id=?",
                [(self.now-40*DAY,self.now-32*DAY,71),(self.now-DAY,self.now-DAY,72)])
        self.index.refresh()
        c.tracking(71,True)
        state = self.run_lane("focus")
        self.assertEqual(state["job"]["requests"],0)
        def missing(path,*_):
            self.assertEqual(path,"galleries/71")
            raise HTTPError(path,404,"missing",{},None)
        self.assertEqual(self.run_lane("recheck",missing)["job"]["unavailable"],1)
        self.assertEqual(self.run_lane("recheck")["job"]["requests"],0)
        self.assertEqual(self.query("SELECT amount FROM favorite_history WHERE id=71"),[(8,)])

    def test_priority_recent_skip_and_retry_budget(self):
        self.setup_plan(limit=4,budget=2)
        c = self.worker
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.executemany("UPDATE nh_details SET favorites=?,checked_at=?,status='active' WHERE id=?",
                           [(999,self.now,71),(10,self.now-DAY,72),(1000,self.now-DAY,73)])
        self.index.refresh()
        c.tracking(72,True)
        calls = []
        def retry(path,*args):
            calls.append(path)
            if len(calls)==1:
                raise TimeoutError()
            return fixture.source(path,*args)
        state = self.run_lane("focus",retry)
        self.assertEqual(calls,["galleries/72"]*2)
        self.assertEqual(state["sample_used"],2)
        self.assertTrue(state["job"]["budget_reached"])
        self.assertEqual(self.run_lane("focus")["job"]["requests"],0)
        self.assertEqual(self.query("SELECT amount FROM favorite_history WHERE id=72 ORDER BY stamp"),[(10,),(31,)])

    def test_dynamic_tiers_and_short_history(self):
        self.setup_plan(limit=200)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.executemany("INSERT INTO works VALUES(?,'Port','',20,'','','','')",[(n,) for n in range(100,200)])
            db.execute("INSERT INTO nh_details(id,favorites,checked_at,status) SELECT id,10000,?,'active' FROM works WHERE id>=100",(self.now,))
            for n,gain,age in ((71,60,3),(72,12,4),(73,1,25)):
                db.execute("INSERT INTO favorite_history VALUES(?,?,0)",(n,self.now-(age+6)*3600))
                db.execute("UPDATE nh_details SET favorites=?,checked_at=?,status='active' WHERE id=?",(gain,self.now-age*3600,n))
            sql, args = layers.selection(dict(lane="focus",cap=200,as_of=self.now,criteria={"budget":200}),0)
            self.assertEqual([r[0] for r in db.execute(sql,args)],[71,73])
            args["now"] += 7200
            self.assertEqual([r[0] for r in db.execute(sql,args)],[71,72,73])
            # Slow growth alone would wait six hours. Acceleration on a small base promotes it.
            db.execute("INSERT INTO favorite_history VALUES(72,?,0)",(self.now-16*3600,))
            args["now"] = self.now
            self.assertEqual([r[0] for r in db.execute(sql,args)],[72,71,73])

    def test_daily_sampling_shares_budget_and_skips_fresh_list_measurements(self):
        self.setup_plan(samples=10,limit=1,budget=2,hot=500)
        c = self.worker
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.executemany("UPDATE nh_details SET favorites=?,checked_at=?,status='active' WHERE id=?",
                           [(800,self.now,71),(900,self.now-2*DAY,72),(700,self.now-3*DAY,73)])
        self.index.refresh()
        c.schedule(True)
        calls = []
        def request(path,*args):
            calls.append(path)
            return fixture.source(path,*args)
        c.tracking(72,True)
        self.run_lane("focus",request)
        state = self.run_lane("samples",request)
        self.assertEqual(calls,["galleries/72","galleries/73"])
        self.assertTrue(state["scheduled"])
        self.assertEqual(state["sample_used"],2)
        self.assertGreater(state["due"]["samples"],self.now)
        self.assertGreaterEqual(state["due"]["focus"],self.now+10800)
        self.assertEqual(self.run_lane("samples")["job"]["requests"],0)
        self.assertEqual(self.run_lane("focus")["job"]["requests"],0)

    def test_list_has_priority_before_frozen_focus_selection(self):
        self.setup_plan()
        c = self.worker
        c.tracking(71,True)
        c.schedule(True)
        seen=[]
        def fetch(path,*args):
            if path.startswith("galleries?"):
                c.tick()
                seen.append([j.get("lane") for j in c.queue])
                return fixture.page(fixture.row(71,21,tag_ids=[]))
            return fixture.source(path,*args)
        c.control["tiered_last"] = dict(incremental=self.now)
        self.run_lane("weekly",fetch)
        self.assertEqual(seen,[[]])
        self.assertEqual(self.run_lane("focus")["job"]["requests"],0)

    def test_date_budget_does_not_block_incremental_or_drop_checkpoint(self):
        self.setup_plan()
        c = self.worker
        c.configure(dict(interval=5,batch=3,date_budget=1))
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=NULL,status='active'")
        self.index.refresh()
        c.schedule(True)
        with patch.object(nh_api,"fetch",side_effect=fixture.source):
            c.start("dates",lane="dates",automatic=True)
            c.thread.join(5)
            self.assertTrue(c.status()["job"]["deferred"])
            c.tick()
            c.thread.join(5)
            status = c.status()
            self.assertTrue(status["scheduled"],status)
            self.assertEqual(status["job"]["lane"],"incremental")
            self.assertEqual(status["queue"][0]["kind"],"dates")
            self.assertTrue(status["queue"][0]["deferred"])
            self.assertEqual(status["date_used"],1)
