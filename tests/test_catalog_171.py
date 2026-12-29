"""Offline regression checks for checkpoints, edition decisions and private filters."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode
from urllib.request import Request, urlopen
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest

import app
import cross_catalog
import dual_search
import edition_match
import insights
import nh_api
import nh_collector
import nh_catalog
import personal_links
import search_library
import subscription
import test_dual_catalog as dual
import test_dual_sync as feeds
import test_nh_collector as collector
from covers import CoverCache, CoverUnavailable


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.fx = dual.DualTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.c, self.x = self.fx.catalog,self.fx.cross
        self.n = self.fx.index

    def sqlite(self, path, *statements):
        with closing(sqlite3.connect(path)) as db, db:
            for sql in statements:
                db.execute(sql)

    def test_formatted_translation_and_typo_are_not_equally_strong(self):
        self.sqlite(self.c.path,
            "UPDATE gallery SET title='(C101) [Blue] Harbor—Lights at Dusk [海港汉化组]',title_jpn='' WHERE gid=1",
            "UPDATE gallery SET title='Among Hidden Islands',title_jpn='',filecount=36 WHERE gid=2")
        self.sqlite(self.n.path,
            "UPDATE works SET title='harbor lights at dusk',jp='' WHERE id=71",
            "UPDATE works SET title='among hiden islands',jp='' WHERE id=73")
        self.assertEqual(self.fx.update()["automatic"],1)
        self.assertEqual(self.fx.search("both")["items"][0]["gid"],1)
        pending = insights.matches(self.x,{})["items"][0]
        self.assertEqual(pending["gid"],2)
        self.assertEqual(pending["candidates"][0]["confidence"],"需核对")
        self.assertIn("标题相似",pending["candidates"][0]["evidence"])
        self.assertEqual(insights.matches(self.x,{"kind":["auto"]})["items"][0]["candidates"][0]["confidence"],"高")

    def test_chapter_language_edition_and_missing_credit_guard(self):
        tags = ("language:chinese","artist:blue")
        for title,lang,author,pages in (("港口 第2话","chinese","blue",28),
                                        ("港口 第1话 [v2]","chinese","blue",28),
                                        ("港口 第1话","english","blue",28),
                                        ("港口 第1话","chinese","red",28),
                                        ("港口 第1话","chinese","blue",29)):
            native = (title,"harbor",pages,lang,author,"")
            result = edition_match.assess("港口 第1话","harbor",28,tags,native,explain=True)
            self.assertNotEqual(result["confidence"],"高",native)
        self.assertFalse(edition_match.assess("a long title","","",(),("a long title","",0,"","",""))[2])

    def test_batch_confirm_is_atomic_and_denials_survive_rebuild(self):
        self.sqlite(self.n.path,"UPDATE works SET lang='chinese' WHERE id=72",
                    "UPDATE works SET title='harbor 03',jp='港口 03',pages=30,artist='other' WHERE id=73")
        self.fx.update()
        self.assertEqual(self.x.status()["pending"],2)
        apply = lambda action,pairs: personal_links.apply(self.x,dict(action=action,pairs=pairs))
        self.assertRaises(ValueError,apply,"confirm",[[1,71],[3,79]])
        self.assertEqual(cross_catalog.manual_links(self.c.favorites),{})
        apply("reject",[[1,71]])
        self.fx.update(rebuild=True)
        self.assertEqual(insights.matches(self.x,{"kind":["rejected"]})["items"][0]["candidates"][0]["id"],71)
        self.assertEqual([row["id"] for row in insights.matches(self.x,{"q":["1"]})["items"][0]["candidates"]],[72])
        self.assertRaises(ValueError,apply,"confirm",[[1,71],[3,73]])
        self.assertEqual(apply("confirm",[[1,72],[3,73]])["added"],2)
        self.assertEqual(self.x.status()["manual"],2)
        self.assertEqual(self.fx.search("both")["total"],2)
        self.assertEqual(self.x.status()["pending"],0)
        apply("restore",[[1,71]])
        self.assertFalse(cross_catalog.rejected_links(self.c.favorites))

    def test_reject_auto_and_export_private_settings_without_records(self):
        data = {"action":"reject","pairs":[[1,71]]}
        personal_links.apply(self.x,data)
        self.assertEqual(self.fx.search("both")["total"],0)
        self.assertNotIn("id",self.fx.search("all",title="Harbor 01",sort="favorites")["items"][0]["nh"])
        self.fx.bind(3,0)
        self.fx.bind(2,73)
        raw,count = personal_links.export(self.c.favorites)
        self.assertEqual(count,3)
        self.assertEqual(json.loads(raw),dict(format=personal_links.FORMAT,version=1,
                         bindings=[[2,73],[3,0]],rejected=[[1,71]]))
        self.fx.bind(2,None)
        self.fx.bind(3,None)
        personal_links.apply(self.x,{"action":"restore","pairs":[[1,71]]})
        self.assertEqual(self.fx.search("both")["total"],1)
        result = personal_links.apply(self.x,{"action":"import","data":json.loads(raw)})
        self.assertEqual((result["added"],result["rejected"]),(2,1))
        self.assertEqual(personal_links.apply(self.x,{"action":"import","data":json.loads(raw)})["added"],0)
        for bad in ([[1,88],[2,777]],[[5,73]],[[1,71]],[[True,88]],[[1,-1]]):
            self.assertRaises(ValueError,personal_links.apply,self.x,
                              {"action":"import","data":{**json.loads(raw),"bindings":bad}})
            self.assertEqual(personal_links.export(self.c.favorites)[0],raw)
        self.fx.bind(1,71)
        self.assertFalse(cross_catalog.rejected_links(self.c.favorites))

    def test_dismissed_candidates_disappear_and_keep_public_pairs_independent(self):
        personal_links.apply(self.x,dict(action="reject",pairs=[[1,71],[1,72]]))
        self.assertEqual(self.x.status()["pending"],0)
        self.assertEqual(insights.matches(self.x,{})["total"],0)
        self.assertEqual(self.fx.search("all",matching="pending")["total"],0)
        self.fx.update(rebuild=True)
        self.assertEqual(self.x.status()["automatic"],0)
        with self.x.connection() as db:
            import sync_channels
            self.assertEqual([tuple(row)[:3] for row in sync_channels.source_rows(db,"nh_matches",0)],[(1,0,71)])

    def test_cancelled_initial_index_resumes_on_new_process(self):
        self.x.close()
        self.x.path.unlink()
        x = self.c.cross = cross_catalog.CrossIndex(self.c,self.n)
        self.addCleanup(x.close)
        progress = x._progress
        def halfway(msg,done=0,total=0):
            if "N 站作品" in msg and done>=1:
                x.cancel.set()
            progress(msg,done,total)
        with patch.object(cross_catalog,"BATCH",1),patch.object(x,"_progress",side_effect=halfway):
            x.start()
            x.thread.join(10)
        self.assertEqual(x.status()["phase"],"cancelled")
        self.assertTrue(x.status()["resumable"])
        self.assertFalse(x.path.exists())
        with closing(sqlite3.connect(x.stage)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native").fetchone()[0],1)
        x.close()
        other = self.c.cross = cross_catalog.CrossIndex(self.c,self.n)
        self.addCleanup(other.close)
        with patch.object(other,"_progress",wraps=other._progress) as calls:
            other.start()
            other.thread.join(10)
        self.assertTrue(other.status()["resumed"])
        self.assertEqual(other.status()["matched"],1)
        self.assertFalse(other.stage.exists())
        self.assertIn(1,[c.args[1] for c in calls.call_args_list if "N 站作品" in c.args[0]])

    def test_cancel_after_candidate_commit_and_catalog_switch(self):
        progress = self.x._progress
        def at_end(msg,done=0,total=0):
            if "保存匹配" in msg:
                self.x.cancel.set()
            progress(msg,done,total)
        with patch.object(self.x,"_progress",side_effect=at_end):
            self.x.start(rebuild=True)
            self.x.thread.join(10)
        self.assertTrue(self.x.status()["ready"] and self.x.stage.is_file())
        self.assertEqual(self.fx.update()["rechecked"],0)
        self.assertTrue(self.x.status()["resumed"])
        with patch.object(self.x,"_progress",side_effect=at_end):
            self.x.start(rebuild=True)
            self.x.thread.join(10)
        self.sqlite(self.c.path,"UPDATE gallery SET filecount=300 WHERE gid=1")
        state = self.fx.update()
        self.assertFalse(state["resumed"])
        self.assertEqual(state["matched"],0)

    def test_subscription_matches_reused_only_for_same_version_and_candidate(self):
        self.sqlite(self.n.path,"UPDATE nh_details SET status='unavailable' WHERE id=72")
        self.fx.update()
        with self.x.connection() as db:
            nid,proof = db.execute("SELECT nid,proof FROM cx.pairs WHERE gid=1").fetchone()
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("INSERT INTO feed_pairs VALUES(1,?,?)",(nid,proof))
        with patch.object(cross_catalog,"evaluate",wraps=edition_match.evaluate) as evaluate:
            self.assertEqual(self.fx.update(rebuild=True)["automatic"],1)
            evaluate.assert_not_called()
            self.sqlite(self.n.path,"UPDATE works SET artist='other' WHERE id=71")
            self.assertEqual(self.fx.update()["automatic"],0)
            evaluate.assert_called_once()

    def test_complete_requires_count_upload_and_cover_not_cached_image(self):
        self.sqlite(self.c.path,"ALTER TABLE gallery ADD COLUMN thumb TEXT",
                    "UPDATE gallery SET thumb='https://ehgt.org/synthetic.jpg' WHERE gid=1",
                    "UPDATE gallery SET thumb='https://example.invalid/x' WHERE gid=2")
        self.c.has_thumb = True
        self.fx.update()
        for site in ("ex","nh","both","all"):
            result = self.fx.search(site,complete=1)
            self.assertEqual(result["total"],1)
            self.assertEqual(result["items"][0]["nh_favorites"],0)
        self.sqlite(self.n.path,"UPDATE nh_details SET uploaded=NULL WHERE id=71")
        self.assertEqual(self.fx.search("all",complete=1)["total"],0)
        self.assertEqual(self.fx.search("ex",complete=1)["total"],1)
        self.assertRaises(ValueError,self.fx.search,"nh",complete="yes")

    def test_adjacent_windows_live_marks_and_ranking_invalidation(self):
        page = lambda p:self.fx.search("all",sort="nh_favorites",limit=1,page=p)
        page(3)
        window = self.x.last_page[3]
        self.assertEqual(set(window),{1,2,3,4,5})
        for p in (4,5,4,3,1):
            self.assertEqual(page(p)["page"],p)
            self.assertIs(self.x.last_page[3],window)
        rank = {"board":["combined"]}
        first = insights.ranking(self.x,rank)
        saved = next(iter(self.x.rank_cache.values()))
        self.assertEqual(insights.ranking(self.x,rank)["items"],first["items"])
        self.assertIs(next(iter(self.x.rank_cache.values())),saved)
        self.sqlite(self.n.path,"UPDATE nh_details SET favorites=1500 WHERE id=71")
        self.assertEqual(page(1)["items"][0]["nid"],71)
        self.assertNotEqual(first["items"][0]["rank"]["score"],
                            insights.ranking(self.x,rank)["items"][0]["rank"]["score"])
        self.fx.bind(1,0)
        self.assertFalse(insights.ranking(self.x,rank)["items"])

    def test_latest_mark_survives_same_second_bind_and_split(self):
        with patch("dual_search.time.time",return_value=1900000000.1):
            dual_search.mark(self.x,[2],"reading",search=True)
        with patch("dual_search.time.time",return_value=1900000000.8):
            dual_search.mark(self.x,[-73],"planned",search=True)
            first = dual_search.mark(self.x,[-73],None,opened=True)
        self.fx.bind(2,73)
        self.assertEqual(self.fx.search("nh",nh_min=100)["items"][0]["reading_state"],"planned")
        merged = dual_search.mark(self.x,[2],None,opened=True)
        self.assertEqual(merged["opened_count"],2)
        self.assertEqual(merged["state_updated_at"],1900000000.8)
        self.fx.bind(2,None)
        records = {item["gid"]:item for item in self.c.recorded({})["items"]}
        self.assertEqual((records[2]["reading_state"],records[-73]["reading_state"]),("reading","planned"))
        self.assertEqual(records[-73]["opened_count"],first["opened_count"])

    def test_records_prefetch_both_directions_and_refresh_on_rebind(self):
        dual_search.mark(self.x,[-72,-73],"planned",search=True)
        with closing(app.RecordReader()) as reader:
            def page(i):
                return self.c.recorded({"sort":["nh_desc"],"page":[str(i)],"limit":["1"]},reader)
            page(3)
            before = reader.pages[1]
            self.assertEqual(set(before),{1,2,3,4,5})
            for i in (4,2,3):
                self.assertEqual(page(i)["page"],i)
                self.assertIs(reader.pages[1],before)
            self.fx.bind(2,73)
            self.assertEqual(page(1)["total"],4)
            self.assertIsNot(reader.pages[1],before)

    def test_large_tag_windows_cross_known_zero_and_unknown_boundaries(self):
        # Match half the works. Counts include ties, zeroes and a large unknown tail.
        size = 6200
        self.c.tag_ids["artist:river"] = 4
        self.sqlite(self.c.path,
            "INSERT INTO tag VALUES(4,'artist:river')",
            f"""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<{size})
                INSERT INTO gallery SELECT 10000+i,'abcdef0123','River '||i,'','Manga',80+i,25,'4',0,0,0 FROM seq""",
            "INSERT INTO gid_tid SELECT gid,1 FROM gallery WHERE gid>10000",
            "INSERT INTO gid_tid SELECT gid,4 FROM gallery WHERE gid>10000",
            "CREATE INDEX IF NOT EXISTS test_gid ON gid_tid(gid,tid)")
        self.sqlite(self.n.path,
            f"""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<{size})
                INSERT INTO works SELECT 90000+i,CASE WHEN i%2 THEN 'river ' ELSE 'ocean ' END||i,
                       '',25,'chinese','river','','' FROM seq""",
            """INSERT INTO nh_details SELECT id,title,'','{}',80+id-90000,
                       CASE WHEN (id-90000)%3 THEN (id-90000)%19 END,100,100,'active'
                       FROM works WHERE id>90000""",
            "UPDATE info SET total=(SELECT count(*) FROM works)")
        with self.c.favorites.connection() as db:
            db.executemany("INSERT INTO favorites VALUES(?,?,100,'exhentai.org','','')",
                           ((10000+i,i%13) for i in range(1,size+1) if i%4))
        self.n.refresh()
        self.fx.update()
        expected = []
        for i in range(1,size+1):
            e_count = i%13 if i%4 else None
            n_count = i%19 if i%3 else None
            if i%2:
                expected.append((10000+i,90000+i,e_count,n_count))
            else:
                expected.append((10000+i,None,e_count,None))
                expected.append((None,90000+i,None,n_count))
        for site,sort,low in (("all","nh_favorites",None),("all","favorites_asc",None),
                              ("nh","nh_favorites_asc",None),("all","nh_favorites",0),
                              ("all","favorites",1)):
            col = 3 if sort.startswith("nh_") else 2
            options = {} if low is None else {"nh_min" if col==3 else "ex_min":low}
            rows = [r for r in expected if (site=="all" or r[1])
                    and (low is None or r[col] is not None and r[col]>=low)]
            sign = 1 if sort.endswith("_asc") else -1
            rows.sort(key=lambda r:(r[col] is None,sign*(r[col] or 0),-(r[0] or 0),-(r[1] or 0)))
            split = sum(r[col] is not None for r in rows)
            for page in (1,split//37+1,(len(rows)-1)//37+1):
                result=self.fx.search(site,sort=sort,page=page,limit=37,tag="artist:river",**options)
                self.assertEqual(result["total"],len(rows))
                wanted = rows[(result["page"]-1)*37:result["page"]*37]
                self.assertEqual([(r["gid"],r["nid"]) for r in result["items"]],
                                 [(g or -n,n) for g,n,_,_ in wanted],(site,sort,low,page))

    def test_search_library_keeps_long_exclusions_after_restart(self):
        self.sqlite(self.c.path,*(f"INSERT INTO tag VALUES({i},'artist:test{i}')" for i in range(5,95)))
        self.c.tag_ids.update({f"artist:test{i}":i for i in range(5,95)})
        key = self.c.edit_exclusions({"add":[f"artist:test{i}" for i in range(5,95)]})["key"]
        self.assertTrue(key)
        query = urlencode(dict(site="all",exclude_set=key,tag="artist:blue",sort="nh_favorites",complete=1))
        call = lambda **p:search_library.manage(self.c,p)
        one = call(action="save",query=query,name="常用组合")
        self.assertRaises(ValueError,call,action="save",query=query,name="另一名称")
        self.c._exclusion_sets.clear()
        self.x.release_reader()
        restored = parse_qs(call(action="apply",id=one["saved"][0]["id"])["query"])
        self.assertEqual(len(self.c.exclusion_set(restored["exclude_set"][0])),90)
        self.assertEqual(restored["complete"],["1"])
        self.assertEqual(restored["sort"],["nh_favorites"])
        version = self.x.version()
        before = self.fx.search("all",limit=1,sort="favorites")
        for i in range(18):
            book = call(action="remember",query=f"site=all&title={i}")
        self.assertEqual(len(book["recent"]),15)
        self.assertEqual(book["recent"][0]["summary"],"双站全部 · 17")
        self.assertEqual(self.x.version(),version)
        self.assertEqual(self.fx.search("all",limit=1,sort="favorites")["total"],before["total"])
        call(action="history",enabled=False)
        call(action="clear")
        book = call(action="remember",query="site=nh")
        self.assertFalse(book["recent"])
        self.assertEqual(len(book["saved"]),1)
        self.assertFalse(call(action="remove",id=book["saved"][0]["id"])["saved"])

    def test_local_api_requires_token_and_save_does_not_expose_private_data(self):
        with patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"):
            server = app.Server(("127.0.0.1",0),self.c)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:"+str(server.server_port)
        def post(route, data, authorized=True):
            headers = {"Content-Type":"application/json","X-Catalog-Token":server.action_token if authorized else ""}
            with urlopen(Request(base+route,data=json.dumps(data).encode(),headers=headers),timeout=5) as res:
                return json.load(res)
        for route in ("/api/cross/decisions","/api/cross/export","/api/search/library","/api/covers/repair"):
            with self.assertRaises(HTTPError) as error:
                post(route,{},False)
            self.assertEqual(error.exception.code,403)
            error.exception.close()
        self.assertEqual(post("/api/search/library",dict(action="save",query="site=all",name="全部"))["saved"][0]["name"],"全部")
        self.assertFalse(post("/api/cross/export",{})["bindings"])
        self.assertEqual(post("/api/covers/repair",{}),{"ex":0,"nh":0})
        with urlopen(base+"/api/cover/999999?fallback=local") as response:
            self.assertEqual(response.status,204)

    def test_repair_only_drops_stale_rows_and_expired_failures(self):
        cache = CoverCache(self.fx.root/"cache",interval=0,downloader=lambda _: (b"mock","image/png","png"))
        url = "https://ehgt.org/test/"
        ok,_ = cache.get(url+"ok")
        missing,_ = cache.get(url+"missing")
        missing.unlink()
        for item in ("rate","expired"):
            with patch.object(cache,"downloader",side_effect=CoverUnavailable("retry",60,True)):
                self.assertRaises(CoverUnavailable,cache.get,url+item)
        with cache.connection() as db:
            db.execute("UPDATE covers SET checked_at=1 WHERE source_url=?",(url+"expired",))
        self.assertEqual(cache.repair(),2)
        self.assertTrue(cache.info(url+"rate")["blocked"])
        self.assertEqual(cache.stats()["cached"],1)
        self.assertTrue(ok.exists())
        self.assertEqual(cache.repair(),0)


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.fx = collector.CollectorTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.fx.archive()

    def test_repeat_boundary_and_partial_tags_do_not_trigger_extra_requests(self):
        def fetch(path,*args):
            if path.startswith("tags/"):
                return collector.tag_list([12])
            if "page=1&" in path:
                return collector.page(collector.row(94,100),collector.row(93,20),pages=2)
            return collector.page(collector.row(94,100),collector.row(93,21),collector.row(92,0),pages=2)
        result = self.fx.collect("history",fetch=fetch)
        job = result["job"]
        self.assertEqual((job["requests"],job["scanned"],job["duplicates"]),(3,4,1))
        self.assertEqual(self.fx.query("SELECT favorites FROM nh_details WHERE id=92"),[(0,)])
        self.assertEqual(self.fx.query("SELECT favorites FROM nh_details WHERE id=93"),[(21,)])
        self.assertGreater(job["per_hour"],0)
        self.assertIsNone(job["eta"])
        self.assertNotIn("samples",job)

    def test_resume_after_interrupted_tag_request_uses_only_persisted_queue(self):
        def fetch(path,*args):
            if path.startswith("tags/"):
                raise HTTPError(path,403,"",{},None)
            return collector.page(collector.row(81,22,unexpected="mock-not-stored"))
        failed = self.fx.collect("history",fetch=fetch,expect="failed")
        self.assertNotIn("pending",failed["job"])
        self.assertNotIn("mock-not-stored",str(self.fx.query("SELECT value FROM nh_state")))
        self.fx.collector.close()
        other = collector.NHCollector(nh_catalog.NHIndex(self.fx.data,None))
        self.addCleanup(other.close)
        with patch.object(nh_api,"fetch",side_effect=collector.source) as api:
            other.start()
            other.thread.join(6)
        self.assertEqual(api.call_count,1)
        self.assertTrue(api.call_args.args[0].startswith("tags/"))
        self.assertEqual(other.job["next_page"],2)
        self.assertEqual(self.fx.query("SELECT amount FROM favorite_history WHERE id=81"),[(22,)])
        self.assertEqual(self.fx.query("SELECT count(*) FROM nh_tag_queue"),[(0,)])
        self.assertEqual(other.job["phase"],"completed")

    def test_legacy_interrupted_tag_request_still_reuses_validated_list(self):
        self.fx.collector._load()
        job=nh_collector.new_job("history",1,0,False)
        pending=collector.page(collector.row(81,22))
        pending.update(at=int(time.time()),page=1)
        job.update(phase="failed",pending=pending,requests=4)
        self.fx.collector._persist(job=job)
        with patch.object(nh_api,"fetch",side_effect=collector.source) as api:
            self.fx.collector.start()
            self.fx.collector.thread.join(6)
        self.assertEqual(api.call_count,1)
        self.assertTrue(api.call_args.args[0].startswith("tags/"))
        job=self.fx.collector.status()["job"]
        self.assertEqual((job["reused"],job["phase"],job["unclassified"]),(1,"completed",4))
        self.assertEqual(self.fx.query("SELECT amount FROM favorite_history WHERE id=81"),[(22,)])

    def test_eta_is_bounded_to_remaining_batch_and_excludes_pause(self):
        c = self.fx.collector
        c._load()
        c.job = nh_collector.new_job("history",41,5,True)
        c.job.update(pages=1000,completed=3,samples=[(8,100),(12,100)],active_seconds=9000)
        self.fx.index.collecting = True
        try:
            s = c.status()["job"]
            self.assertEqual((s["per_hour"],s["eta"],s["remaining"]),(36000,20,2))
        finally:
            self.fx.index.collecting = False
        self.assertIsNone(c.status()["job"]["eta"])


class SubscriptionTests(unittest.TestCase):
    def test_space_estimate_deducts_only_valid_partial_lengths(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            cache = folder/"sync-cache"
            cache.mkdir()
            package = dict(bytes=1000,records=10,sha256="a"*64,channel="nh_catalog")
            part = cache/("a"*64+".part")
            with patch.object(subscription.shutil,"disk_usage",return_value=SimpleNamespace(free=1024)):
                before = subscription.space_plan(folder,[package])
                part.write_bytes(b"a"*333)
                after = subscription.space_plan(folder,[package])
                self.assertEqual(before["required"]-after["required"],333)
                self.assertEqual(after["remaining"],667)
                self.assertRaisesRegex(ValueError,"磁盘空间不足",subscription.require_space,after)
                part.write_bytes(b"x"*1001)
                self.assertEqual(subscription.space_plan(folder,[package]),before)

    def test_full_feed_replay_leaves_same_rows_clean(self):
        fx = feeds.DualFeedTests()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        real = subscription.space_plan
        enough = lambda *args:{**real(*args),"enough":False,"free":0}
        with patch.object(subscription,"space_plan",side_effect=enough):
            state = fx.run_sync("error")
            self.assertIn("磁盘空间不足",state["message"])
            self.assertFalse(fx.local.path.exists())
            self.assertFalse(fx.client.cursor)
        fx.run_sync()
        with closing(sqlite3.connect(fx.local.path)) as db,db:
            before = db.execute("SELECT max(seq) FROM nh_dirty").fetchone()
            db.execute("DELETE FROM nh_state WHERE key='subscription'")
        fx.run_sync()
        with closing(sqlite3.connect(fx.local.path)) as db:
            self.assertEqual(before,db.execute("SELECT max(seq) FROM nh_dirty").fetchone())


if __name__=="__main__":
    unittest.main()
