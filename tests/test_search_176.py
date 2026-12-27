"""Offline regressions for ordered browsing and independent HTTP search readers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler, Request, build_opener

import app
import dual_search
import nh_catalog
from cross_catalog import CrossIndex
from visual_dual_server import library


class SearchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.catalog = library(root)
        self.index = nh_catalog.NHIndex(root / "data", None)
        self.addCleanup(self.index.close)
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.executescript("""
                UPDATE nh_details SET status='unavailable' WHERE id IN (1002,1007,1093);
                DELETE FROM nh_details WHERE id%23=0;
                UPDATE nh_details SET uploaded=CASE WHEN id%7!=1 THEN 900+id%3 END,
                    favorites=CASE WHEN id%5>1 THEN id%4 END;
            """)
        with closing(sqlite3.connect(self.catalog.path)) as db, db:
            db.execute("""UPDATE gallery SET posted=CASE WHEN gid%9>1 THEN 900+gid%5 END,
                rating=CASE WHEN gid%11!=0 THEN 1+gid%5 END,removed=(gid%17=0),
                replaced=(gid%29=0),expunged=(gid%31=0)""")
        with self.catalog.favorites.connection() as db:
            db.execute("UPDATE favorites SET favorite_count=gid%11")
        self.cross = self.catalog.cross = CrossIndex(self.catalog, self.index)
        self.addCleanup(self.cross.close)
        self.cross.start()
        self.cross.thread.join(10)
        self.assertTrue(self.cross.status()["ready"])
        # A manual link survives an unavailable N edition. Only its E result
        # qualifies for plain combined browsing.
        nh_catalog.bind(self.catalog, dict(gid=2, id=1002))
        self.cross.override_changed()

    def test_orders_and_seeks_match_explicit_sort_including_null_tails(self):
        # Independent full sort: all ties, missing details, manual links and
        # unavailable versions must match the index order in both directions.
        with self.cross.connection() as db:
            for site in sorted(dual_search.SITES):
                s = self.catalog.selection({}, allow_empty=True)
                candidates, values = dual_search._candidates(self.catalog, db, s, site)
                native = site in ("nh", "nh_only")
                date = "d.uploaded" if native else "coalesce(g.posted,d.uploaded)"
                for sort in sorted(dual_search.BROWSE_SORTS):
                    with self.subTest(site=site, sort=sort):
                        rows = db.execute(f"""WITH candidates(gid,nid,mode) AS ({candidates})
                            SELECT coalesce(c.gid,-c.nid),{date} AS posted FROM candidates c
                            LEFT JOIN gallery g ON g.gid=c.gid
                            LEFT JOIN nh.nh_details d ON d.id=c.nid
                            LEFT JOIN collected.favorites f ON f.gid=c.gid
                            ORDER BY {dual_search.SORT[sort]},c.gid DESC,c.nid DESC""", values)
                        ref = [r[0] for r in rows]
                        total = dual_search._browse_total(self.cross, db, site)
                        self.assertEqual(total, len(ref))
                        read = dual_search._browse_window
                        ordered = read(db, site, sort, True, 0, total, total)
                        self.assertEqual([g or -n for g,n,_ in ordered], ref)
                        for start in range(0,total,7):
                            size = min(total-start,7)
                            for before,after in ((None,None), (ordered[:start],None),
                                                 (None,ordered[start+size:])):
                                got = read(db,site,sort,True,start,size,total,before,after)
                                self.assertEqual([g or -n for g,n,_ in got],ref[start:start+size])

    def test_blacklist_counts_both_editions_once_and_respects_available_scope(self):
        self.catalog.set_preferences({"tag_blacklist":["language:chinese","language:english"]})
        for site in dual_search.SITES:
            query = {"site":[site],"sort":["newest"],"limit":["100"]}
            # Sorting by pages uses the general filtered path.
            control = self.catalog.search(dict(query,sort=["pages"]))
            result = self.catalog.search(query,part="page")
            stats = self.catalog.search(query,part="coverage")
            self.assertEqual(self.catalog.preview_count(query)["total"],control["total"])
            self.assertEqual(stats["favorite_coverage"],control["favorite_coverage"])
            self.assertEqual(stats["favorite_rating_ratio_coverage"],control["favorite_rating_ratio_coverage"])
            self.assertCountEqual([r["gid"] for r in result["items"]],[r["gid"] for r in control["items"]])
            self.assertGreater(self.catalog.search(dict(query,use_blacklist=["0"]))["total"],result["total"])

    def test_single_tag_preview_skips_only_duplicate_matches(self):
        for site in ("nh","nh_only","all"):
            for tag in ("artist:studio","language:chinese","tag:landscape","language:japanese"):
                with self.subTest(site=site,tag=tag):
                    q = {"site":[site],"tag":[tag]}
                    # Run the preview before a cached search can supply the answer.
                    count = self.catalog.preview_count(q)["total"]
                    self.assertEqual(count,self.catalog.search(q)["total"])

    def test_cached_pages_keep_live_links_and_refresh_after_a_new_observation(self):
        q = {"site":["nh"],"sort":["nh_favorites"],"limit":["2"]}
        first = self.catalog.search(q,part="page")
        self.assertTrue(first["coverage_pending"])
        self.assertNotIn("favorite_coverage",first)
        total = first["total"]
        stats = self.catalog.search(q,part="coverage")
        self.assertEqual(stats["total"],total)
        seen = []
        for page in range(1,first["pages"]+1):
            result = self.catalog.search(dict(q,page=[str(page)]),part="page")
            self.assertEqual(result["favorite_coverage"],stats["favorite_coverage"])
            seen.extend(item["nid"] for item in result["items"])
        self.assertEqual(len(set(seen)),total)
        for page in range(first["pages"],0,-1):
            result = self.catalog.search(dict(q,page=[str(page)]),part="page")
            self.assertEqual([item["nid"] for item in result["items"]],seen[2*page-2:2*page])
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=999999 WHERE id=1001")
        updated = self.catalog.search(q,part="page")
        self.assertTrue(updated["coverage_pending"])
        self.assertEqual(updated["items"][0]["nid"],1001)

    def test_old_cross_index_and_new_rating_index_are_optional(self):
        # Old databases can be opened immediately, without rewriting the source.
        self.cross.close()
        for path,name in ((self.cross.path,"unavailable_native"),(self.catalog.path,"local_active_rating")):
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("DROP INDEX IF EXISTS "+name)
        c = app.Catalog(self.catalog.path)
        c.cross = CrossIndex(c,self.index)
        self.addCleanup(c.cross.close)
        self.assertFalse(c.rating_index)
        self.assertGreater(c.search({"site":["ex"],"sort":["rating"]})["total"],0)
        c.cross.start()
        c.cross.thread.join(10)
        self.assertTrue(c.cross.status()["ready"])
        self.assertGreater(c.search({"site":["nh"]})["total"],0)

    def test_simple_e_tag_count_and_distinct_repeated_postings(self):
        with closing(sqlite3.connect(self.catalog.path)) as db,db:
            db.execute("INSERT INTO gid_tid SELECT gid,tid FROM gid_tid WHERE tid=1 LIMIT 3")
        q = {"tag":["language:chinese"]}
        expected = self.catalog.search(dict(q,category=["Manga"]))["total"]
        self.assertEqual(self.catalog.preview_count(q)["total"],expected)
        self.assertEqual(self.catalog.search(q,part="coverage")["total"],expected)
        with self.catalog.connection() as db:
            s = self.catalog.selection(q)
            where,params = self.catalog._search_filter(db,s,probe=True)
            self.assertEqual(self.catalog.count(where,params),expected)

    def test_e_coverage_cache_tracks_changes_without_repeating_a_scan_for_paging(self):
        query = {"tag":["artist:studio"],"limit":["5"]}
        stats = self.catalog.search(query,part="coverage")
        page = self.catalog.search(dict(query,page=["2"]),part="page")
        self.assertEqual(page["favorite_coverage"],stats["favorite_coverage"])
        self.catalog.favorites.save(7,0,"e-hentai.org")
        self.assertTrue(self.catalog.search(query,part="page")["coverage_pending"])
        updated = self.catalog.search(query,part="coverage")
        self.assertEqual(updated["favorite_coverage"]["known"],stats["favorite_coverage"]["known"]+1)
        self.cross.release_reader()
        self.assertTrue(self.catalog.search(query,part="page")["coverage_pending"])

    def test_popular_e_tag_index_window_and_sparse_favorite_fallback(self):
        with closing(sqlite3.connect(self.catalog.path)) as db,db:
            db.executescript("""
                INSERT INTO tag VALUES(9,'artist:port');
                WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM seq WHERE x<5010)
                INSERT INTO gallery SELECT x+100,'abcdef0123','sample','','Manga',x/4,25,
                    CAST(x%5 AS TEXT),0,0,0,NULL FROM seq;
                INSERT INTO gid_tid SELECT gid,9 FROM gallery WHERE gid>100;
                CREATE INDEX IF NOT EXISTS test_gid ON gid_tid(gid,tid);
            """)
        c = app.Catalog(self.catalog.path)
        with c.favorites.connection() as db:
            db.executemany("INSERT INTO favorites VALUES(?,?,1,'exhentai.org','','')",
                           [(101+i,i%7) for i in range(19)])
        q = {"tag":["artist:port"],"limit":["10"]}
        self.assertTrue(c.rating_index)
        for sort in ("newest","oldest","rating","favorites"):
            for page in (1,2,3,501):
                result = c.search(dict(q,sort=[sort],page=[str(page)]),part="page")
                with c.connection() as db:
                    ref = db.execute("""SELECT g.gid FROM gallery g
                        LEFT JOIN collected.favorites f ON f.gid=g.gid
                        WHERE g.gid>100 ORDER BY """+app.SORTS[sort]+" LIMIT 10 OFFSET ?",
                        ((page-1)*10,)).fetchall()
                self.assertEqual([item["gid"] for item in result["items"]],[r[0] for r in ref])

class SearchHTTPTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.catalog = library(root)
        self.enterContext(patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"))
        self.server = self.enterContext(app.Server(("127.0.0.1",0), self.catalog))
        self.server.cross.start()
        self.server.cross.thread.join(10)
        self.assertTrue(self.server.cross.state["ready"])
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:"+str(self.server.server_port)
        self.opener = build_opener(ProxyHandler({}))

    def get(self,path,page=False):
        request = Request(self.url+path,headers={"X-Search-View":"page"} if page else {})
        with self.opener.open(request,timeout=6) as response:
            return json.load(response)

    def test_original_full_response_and_deferred_statistics_agree(self):
        for query in ("site=nh&limit=1&use_blacklist=0","site=all","site=ex","tag=language:chinese",
                      "site=nh&nh_min=0","site=both&min_rating=4.25","site=all&title=missing",
                      "site=nh_only&complete=1","site=ex_only&sort=rating"):
            with self.subTest(query=query):
                self.server.cross.search_cache.clear()
                page = self.get("/api/search?"+query,True)
                if page["total"]:
                    self.assertTrue(page["coverage_pending"])
                stats = self.get("/api/search/coverage?"+query)
                self.server.cross.search_cache.clear()
                full = self.get("/api/search?"+query)
                self.assertEqual(page["items"],full["items"])
                self.assertEqual(page["total"],self.get("/api/search/count?"+query)["total"])
                for key in ("total","favorite_coverage","favorite_rating_ratio_coverage"):
                    self.assertEqual(stats[key],full[key])

    def test_preview_and_coverage_do_not_block_pages_but_swap_waits_for_both(self):
        release = threading.Event()
        preview, coverage, swapping, entered = (threading.Event() for _ in range(4))
        def hold(fn, event):
            def slow(*args,**kwargs):
                event.set()
                if not release.wait(12):
                    raise TimeoutError
                return fn(*args,**kwargs)
            return slow
        def swap():
            swapping.set()
            with self.server.exclusive_maintenance():
                entered.set()
        with (patch.object(self.catalog,"preview_count",hold(self.catalog.preview_count,preview)),
              patch.object(dual_search,"_browse_coverage",hold(dual_search._browse_coverage,coverage)),
              ThreadPoolExecutor(3) as pool):
            try:
                stats = pool.submit(self.get,"/api/search/coverage?site=nh")
                count = pool.submit(self.get,"/api/search/count?site=nh")
                self.assertTrue(preview.wait(4) and coverage.wait(4))
                page = self.get("/api/search?site=nh",True)
                self.assertTrue(page["items"])
                self.assertFalse(stats.done() or count.done())
                task = pool.submit(swap)
                self.assertTrue(swapping.wait(3))
                self.assertFalse(entered.wait(.1))
            finally:
                release.set()
            self.assertEqual(stats.result(5)["total"],page["total"])
            self.assertEqual(count.result(5)["total"],page["total"])
            task.result(5)
            self.assertTrue(entered.is_set())

    def test_disconnect_interrupts_only_the_abandoned_request(self):
        entered, interrupted = threading.Event(), threading.Event()
        def slow(*args):
            with self.catalog.connection() as db:
                entered.set()
                try:
                    db.execute("""WITH RECURSIVE nums(x) AS (
                        SELECT 1 UNION ALL SELECT x+1 FROM nums WHERE x<200000000
                        ) SELECT sum(x) FROM nums""").fetchone()
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                        interrupted.set()
                    raise
        with patch.object(self.catalog,"preview_count",slow):
            with socket.create_connection(self.server.server_address,timeout=4) as client:
                client.sendall(b"GET /api/search/count?site=nh HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
                self.assertTrue(entered.wait(4))
                self.assertTrue(self.get("/api/search?site=nh",True)["items"])
            self.assertTrue(interrupted.wait(4))
        self.assertGreater(self.get("/api/search/count?site=nh")["total"],0)

