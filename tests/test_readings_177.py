"""Readout filters, live cache invalidation and in-place rating maintenance."""
from contextlib import closing
from datetime import datetime
import json
import os
import sqlite3
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs
from urllib.request import build_opener, ProxyHandler, Request

import app
import insights
import search_library
import test_dual_catalog as dual
import test_maintenance as maintenance

NOW = dual.NOW
DAY = dual.DAY


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.fx = dual.DualTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.c = self.fx.catalog
        self.x = self.fx.cross
        self.n = self.fx.index
        with self.c.favorites.connection() as db:
            db.execute("DELETE FROM favorites WHERE gid=3")
            db.execute("UPDATE favorites SET checked_at=?, favorite_count=0 WHERE gid=1",(NOW-DAY,))
            db.execute("UPDATE favorites SET checked_at=? WHERE gid=2",(NOW-30*DAY-1,))
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("UPDATE nh_details SET checked_at=? WHERE id=71",(NOW-7*DAY,))
        self.enterContext(patch("dual_search.time.time",return_value=NOW))

    def query(self,site="all",**opts):
        q = dict(site=[site],**{k:[str(v)] for k,v in opts.items()})
        preview = self.c.preview_count(q)
        first = self.c.search(q,part="page")
        coverage = self.c.search(q,part="coverage")
        full = self.c.search(q)
        self.assertEqual((preview["total"],first["total"],coverage["total"]),(full["total"],)*3)
        self.assertEqual(coverage["read_version"],first["read_version"])
        self.assertEqual(first["items"],full["items"])
        self.assertEqual(coverage["favorite_coverage"],full["favorite_coverage"])
        return [(i["gid"],i["nid"]) for i in full["items"]]

    def test_missing_and_no_match_are_disjoint_in_all_sources(self):
        for site,total in (("ex",1),("nh",0),("both",0),("all",1),("ex_only",1),("nh_only",0)):
            self.assertEqual(len(self.query(site,ex_updated="missing")),total)
        self.assertEqual(self.query(ex_updated="missing"),[(3,None)])
        self.assertEqual(self.query(nh_updated="missing"),[(-72,72)])
        self.assertEqual(len(self.query(nh_updated="unmatched")),2)
        self.assertEqual(self.query(ex_updated="missing",nh_updated="unmatched"),[(3,None)])
        self.assertEqual(self.query(ex_updated="unmatched",nh_updated="missing"),[(-72,72)])
        self.assertFalse(self.query(ex_updated="unmatched",nh_updated="unmatched"))

    def test_inclusive_recent_strict_stale_and_zero(self):
        self.assertEqual(self.query(ex_updated="day",nh_updated="week",ex_max=0,nh_max=0),[(1,71)])
        self.assertEqual(self.query(ex_updated="stale"),[(2,None)])
        self.assertEqual(self.query(nh_updated="day"),[(-73,73)])
        self.assertEqual(self.query(ex_updated="week",tag="artist:blue",sort="favorites"),[(1,71)])
        self.assertEqual(self.query(ex_updated="stale",sort="nh_favorites",exclude_tag="artist:blue"),[])
        with self.c.favorites.connection() as db:
            db.execute("UPDATE favorites SET checked_at=? WHERE gid=2",(NOW-30*DAY,))
        self.assertEqual(self.query(ex_updated="stale"),[])
        with patch("dual_search.time.time",return_value=NOW+1):
            self.assertEqual(self.query(ex_updated="day"),[])
            self.assertEqual(self.query(nh_updated="week"),[(-73,73)])

    def test_local_custom_day_and_saved_combination(self):
        date = datetime.fromtimestamp(NOW-DAY).date().isoformat()
        options = dict(ex_updated="custom",ex_from=date,ex_to=date,nh_updated="week")
        self.assertEqual(self.query(**options),[(1,71)])
        self.assertEqual(self.query(ex_updated="custom",ex_to=date),[(2,None),(1,71)])
        raw = "site=all&"+"&".join(k+"="+v for k,v in options.items())
        saved = search_library.manage(self.c,dict(action="save",name="更新时间",query=raw))["saved"][0]
        self.assertIn("最近 7 天",saved["summary"])
        applied = search_library.manage(self.c,dict(action="apply",id=saved["id"]))
        self.assertEqual(self.c.search(parse_qs(applied["query"]))["total"],1)
        for value in ("ex_updated=bad","nh_updated=custom","ex_updated=custom&ex_from=2026-02-30",
                      "nh_from=2026-01-01","ex_updated=custom&ex_from=2026-02-02&ex_to=2026-01-01"):
            with self.assertRaises(ValueError):
                self.c.search(parse_qs(value))
            with self.assertRaises(ValueError):
                search_library.manage(self.c,dict(action="save",name="无效",query=value))

    def test_live_preview_window_reuses_ids_and_separates_stats_from_marks(self):
        query = dict(site=["all"],limit=["1"],sort=["newest"])
        initial = self.c.search(query)
        window = self.x.last_page[3]
        self.c.favorites.set_reading_state([1],"planned")
        mark = self.c.search(query,part="page")
        self.assertIs(window,self.x.last_page[3])
        self.assertEqual(initial["read_version"],mark["read_version"])
        self.c.favorites.save(3,190,"exhentai.org")
        fresh = self.c.search(query,part="page")
        self.assertTrue(fresh["coverage_pending"])
        self.assertNotEqual(initial["read_version"],fresh["read_version"])
        self.assertIs(window,self.x.last_page[3])
        stats = self.c.search(query,part="coverage")
        self.assertEqual(stats["favorite_coverage"]["known"],3)
        self.assertEqual(fresh["read_version"],stats["read_version"])
        pages = [self.c.search(dict(query,page=[str(p)]))["items"][0] for p in range(1,6)]
        self.assertEqual(next(i for i in pages if i["gid"]==1)["reading_state"],"planned")
        self.assertEqual(next(i for i in pages if i["gid"]==3)["favorite_count"],190)
        self.assertIs(window,self.x.last_page[3])

    def test_other_site_counts_index_noop_and_live_upload_sort(self):
        q = dict(site=["all"],limit=["1"],sort=["favorites"])
        self.c.search(q)
        window = self.x.last_page[3]
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=99,checked_at=? WHERE id=71",(NOW,))
        self.fx.update()
        self.c.search(q)
        self.assertIs(window,self.x.last_page[3])
        q["sort"]=["nh_posted"]
        self.c.search(q)
        window = self.x.last_page[3]
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=? WHERE id=72",(NOW+100,))
        self.assertEqual(self.c.search(q)["items"][0]["nid"],72)
        self.assertIsNot(window,self.x.last_page[3])

    def test_quality_uses_real_readings_and_same_baselines_as_growth(self):
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.executemany("INSERT INTO favorite_history VALUES(73,?,?)",
                           [(NOW-DAY,900),(NOW-7*DAY,930),(NOW-30*DAY,940)])
        result = insights.reading_quality(self.x,NOW)
        self.assertEqual([result["ex"][k] for k in ("total","known","zero","day","stale","missing")],
                         [3,2,1,1,1,1])
        self.assertEqual(result["nh"]["missing"],1)
        for days in (1,7,30):
            growth = result["nh"]["growth"][str(days)]
            self.assertEqual(growth["comparable"],1)
            board = insights.ranking(self.x,dict(site=["nh"],days=[str(days)],board=["growth"]),NOW)
            self.assertEqual(growth["positive"],len(board["items"]))
        self.assertEqual(result["nh"]["growth"]["1"]["positive"],1)

    def test_rating_build_preserves_existing_cross_index_on_restart(self):
        self.fx.bind(2,72)
        before = self.fx.search(matching="manual")["items"][0]["nid"]
        self.x.close()
        with closing(sqlite3.connect(self.c.path)) as db,db:
            db.execute("DROP INDEX local_active_rating")
        # Simulate the original stamp of an already indexed 1.7.5 catalog.
        with closing(sqlite3.connect(self.x.path)) as db,db:
            db.execute("UPDATE meta SET value=? WHERE key='e'",(self.x._stamp(),))
        with patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"):
            with app.Server(("127.0.0.1",0),app.Catalog(self.c.path)) as server:
                self.assertTrue(server.cross.state["ready"])
                server.maintenance.start("rating-build")
                server.maintenance.thread.join(6)
                self.assertEqual(server.maintenance.state["phase"],"completed")
            with app.Server(("127.0.0.1",0),app.Catalog(self.c.path)) as restored:
                self.assertTrue(restored.cross.state["ready"])
                self.assertEqual(restored.catalog.search({"matching":["manual"]})["items"][0]["nid"],before)


class RatingMaintenanceTests(unittest.TestCase):
    def setUp(self):
        fx = self.fx = maintenance.MaintenanceTests()
        fx.setUp()
        self.addCleanup(fx.tearDown)
        self.enterContext(patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"))
        with closing(sqlite3.connect(fx.catalog)) as db, db:
            db.execute("DROP INDEX local_active_rating")
        self.server = self.enterContext(app.Server(("127.0.0.1",0),app.Catalog(fx.catalog)))
        self.m = self.server.maintenance
        self.engine = self.m.engine
        self.assertFalse(self.server.catalog.rating_index)

    def finish(self,phase):
        self.m.thread.join(10)
        self.assertFalse(self.m.thread.is_alive())
        self.assertEqual(self.m.state["phase"],phase,self.m.state)
        with closing(sqlite3.connect(self.fx.catalog)) as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
            self.assertEqual(db.execute("SELECT count(*) FROM gallery").fetchone()[0],2)

    def test_build_via_local_api_and_reopen(self):
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.shutdown)
        opener = build_opener(ProxyHandler({}))
        def call(action):
            url = f"http://127.0.0.1:{self.server.server_port}/api/maintenance/rating-{action}"
            req = Request(url,data=b"{}",headers={"Content-Type":"application/json",
                                                 "X-Catalog-Token":self.server.action_token})
            with opener.open(req,timeout=6) as response:
                return json.load(response)
        status = call("check")
        self.assertFalse(status["present"])
        self.assertGreater(status["estimate"],0)
        call("build")
        self.finish("completed")
        self.assertTrue(call("check")["present"])
        self.assertTrue(self.server.catalog.rating_index)
        self.assertTrue(app.Catalog(self.fx.catalog).rating_index)
        self.assertEqual(self.server.catalog.search(dict(site=["ex"],sort=["rating"]))["total"],2)
        self.m.start("rating-build")
        self.finish("completed")
        self.assertEqual(self.m.state["result"]["added"],0)

    def test_cancel_after_create_rolls_back_and_allows_retry(self):
        entered,release = threading.Event(),threading.Event()
        original = self.m.rating_step
        def step(number,message):
            if number==3:
                entered.set()
                release.wait(4)
            original(number,message)
        with patch.object(self.m,"rating_step",step):
            token = self.m.start("rating-build")["requested_id"]
            self.assertTrue(entered.wait(5))
            with self.assertRaises(ValueError):
                self.m.cancel_rating("unrelated")
            self.m.cancel_rating(token)
            release.set()
            self.finish("cancelled")
        self.assertFalse(self.engine.rating_status()["present"])
        self.assertFalse(self.server.catalog.rating_index)
        self.m.start("rating-build")
        self.finish("completed")

    def test_insufficient_space_and_failure_keep_original(self):
        with patch("maintenance.shutil.disk_usage") as space:
            space.return_value.free=0
            self.m.start("rating-build")
            self.finish("failed")
        self.assertIn("空间",self.m.state["message"])
        self.assertFalse(self.engine.rating_status()["present"])
        def fail(number,message):
            if number==3:
                raise OSError("test failure")
        with patch.object(self.m,"rating_step",fail):
            self.m.start("rating-build")
            self.finish("failed")
        self.assertFalse(self.engine.rating_status()["present"])
