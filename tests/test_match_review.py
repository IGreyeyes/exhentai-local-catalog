"""Edition review, undo and selection using temporary catalogs and a mock source."""
from contextlib import closing
import json
import os
import sqlite3
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app
import cross_catalog
import edition_match
import insights
import link_history
import match_batch
import personal_links
import test_dual_catalog as dual


def populate(catalog,index,count,*,offset=1000):
    """One close, non-identical candidate per work. Never an automatic match."""
    with closing(sqlite3.connect(catalog.path)) as db,db:
        db.executemany("""INSERT INTO gallery VALUES(?,'abcdef0123',?,'','Manga',?,24,'4.7',0,0,0)""",
                       ((i,f"Island Sunset Collection {i}",i) for i in range(offset,offset+count)))
        db.executemany("INSERT INTO gid_tid VALUES(?,?)",
                       ((i,k) for i in range(offset,offset+count) for k in (1,2)))
    with closing(sqlite3.connect(index.path)) as db,db:
        db.executemany("""INSERT INTO works VALUES(?,?,'',24,'chinese','Blue','','2026-02')""",
                       ((i+1000000,f"island sunet collection {i}") for i in range(offset,offset+count)))
        db.executemany("""INSERT INTO nh_details(id,favorites,checked_at,status) VALUES(?,?,1800000000,'active')""",
                       ((i+1000000,i%13) for i in range(offset,offset+count)))
        db.execute("UPDATE info SET total=(SELECT count(*) FROM works)")
    index.refresh()


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.fx = dual.DualTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.x,self.c,self.n = self.fx.cross,self.fx.catalog,self.fx.index
        self.job = self.x.batch

    def sql(self,*commands,ex=False):
        with closing(sqlite3.connect(self.c.path if ex else self.n.path)) as db,db:
            for sql in commands:
                db.execute(sql)
        return self.fx.update()

    def query(self,**filters):
        return insights.matches(self.x,{k:[str(v)] for k,v in filters.items()})

    def preview(self,action="confirm",**kwargs):
        return self.job.preview(dict(operation=action,view_id=self.x.view_id,**kwargs))

    def run_batch(self,**data):
        self.job.start(data)
        self.job.thread.join(10)
        state = self.job.status()
        self.assertFalse(state["busy"])
        self.assertIn(state["phase"],("done","cancelled"),state)
        return state

    def history(self,**q):
        return link_history.history(self.c.favorites,{k:[str(v)] for k,v in q.items()})

    def test_edition_conflict_reasons_and_title_decorations(self):
        tags = ("language:chinese","artist:blue")
        for left,right,issue in (("港口 第1话","港口 第2话","chapter"),
                                 ("port ch.3","port ch.4","chapter"),
                                 ("harbor v1","harbor v2","revision"),
                                 ("harbor [甲汉化组]","harbor [乙汉化组]","translator"),
                                 ("harbor 13","harbor 14","number")):
            with self.subTest(issue=issue):
                native = (right,"港口",28,"chinese","blue","")
                result=edition_match.assess(left,"港口",28,tags,native,explain=True)
                self.assertEqual(result["grade"],"conflict")
                self.assertIn(issue,result["issues"])
                self.assertNotEqual(edition_match.evaluate((left,"港口",28),tags,[(9,native)])[1],"自动匹配")

    def test_related_chapters_share_review_bucket_without_common_second_title(self):
        self.sql("UPDATE gallery SET title='Island Light Chapter 12',title_jpn='' WHERE gid=2",ex=True)
        self.sql("UPDATE works SET title='island light chapter 13',jp='',pages=32 WHERE id=73")
        self.assertEqual(self.query(issue="chapter")["items"][0]["grade"],"conflict")
        self.assertEqual(self.query(kind="auto",q=2)["total"],0)

    def test_near_pages_missing_language_and_unavailable(self):
        self.sql("UPDATE works SET pages=31 WHERE id=73")
        item = self.query(grade="pages",artist="BLUE",language="Chinese",field="nid",q=73)["items"][0]
        self.assertEqual((item["gid"],item["filecount"],item["candidates"][0]["pages"]),(2,32,31))
        self.assertIn("相差 1 页",item["candidates"][0]["evidence"])
        self.assertFalse(item["nid"])
        self.assertEqual(self.query(grade="pages",field="gid",q=73)["total"],0)
        self.assertEqual(self.query(field="title",q="02")["total"],1)
        self.assertEqual(self.preview(filters={"kind":"pending"})["total"],0)
        self.sql("UPDATE works SET pages=32,lang='' WHERE id=73")
        self.assertEqual(self.query(grade="missing")["total"],1)
        self.sql("UPDATE works SET lang='english' WHERE id=73")
        self.assertEqual(self.query(issue="language",grade="conflict")["total"],1)
        self.sql("UPDATE works SET lang='chinese' WHERE id=73")
        self.assertEqual(self.query(kind="gained")["total"],1)
        status = self.sql("UPDATE nh_details SET status='unavailable' WHERE id=73")
        self.assertEqual(status["changes"],{"gained":0,"lost":1,"flagged":1})
        lost = self.query(kind="alerts",issue="unavailable")["items"][0]
        self.assertEqual(lost["former"],73)
        self.assertEqual(self.query(kind="lost")["total"],1)
        self.fx.update(rebuild=True)
        self.assertEqual(self.query(kind="alerts")["total"],1)
        self.sql("UPDATE nh_details SET status='active' WHERE id=73")
        self.assertEqual(self.query(kind="alerts")["total"],0)

    def test_duplicate_candidates_are_not_batch_selected_even_if_individually_strong(self):
        state = self.sql("UPDATE works SET lang='chinese' WHERE id=72")
        self.assertEqual(state["grades"],{"multi":1})
        self.assertEqual(state["changes"],{"gained":0,"lost":1,"flagged":1})
        item = self.query(grade="multi")["items"][0]
        self.assertEqual([c["grade"] for c in item["candidates"]],["high","high"])
        self.assertFalse(item["nid"])
        for action in ("confirm","reject"):
            self.assertEqual(self.preview(action,filters={"kind":"pending"})["total"],0)
        plan = self.preview(filters={"kind":"pending"},pairs=[[1,72]])
        self.assertEqual(plan["sample"],[(1,72)])
        self.run_batch(preview_id=plan["preview_id"])
        self.assertEqual(self.query(kind="manual")["items"][0]["nid"],72)
        self.assertEqual(self.query(kind="alerts")["items"][0]["nid"],72)

    def test_manual_conflict_survives_rebuild_and_only_readings_skip_scoring(self):
        self.fx.bind(1,71)
        stamp = self.x.view_id
        with patch.object(edition_match,"assess",side_effect=AssertionError), \
                patch("review_index.assess",side_effect=AssertionError):
            state=self.sql("UPDATE nh_details SET favorites=123,checked_at=1799000000 WHERE id=71")
            self.assertEqual(state["rechecked"],0)
            self.assertEqual(self.x.view_id,stamp)
            self.assertEqual(self.query(kind="manual",sort="nh_favorites")["items"][0]["candidates"][0]["favorites"],123)
        self.sql("UPDATE works SET artist='new' WHERE id=71")
        self.assertEqual(self.query(kind="alerts",issue="artist")["items"][0]["override"],71)
        self.sql("DELETE FROM works WHERE id=71")
        self.assertEqual(self.query(kind="alerts",issue="unavailable")["items"][0]["override"],71)
        self.fx.update(rebuild=True)
        self.assertEqual(cross_catalog.manual_links(self.c.favorites),{1:71})
        self.assertEqual(self.query(kind="alerts")["items"][0]["candidates"][0]["id"],71)

    def test_batch_across_pages_filtered_exclusion_undo_and_no_export_of_history(self):
        populate(self.c,self.n,230)
        state = self.fx.update()
        self.assertEqual(state["grades"],{"similar":230})
        filters = dict(kind="pending",grade="similar",artist="blue",language="chinese")
        first = self.query(**filters,limit=20)
        second = self.query(**filters,page=2,limit=20)
        self.assertEqual(first["total"],230)
        self.assertFalse({i["gid"] for i in first["items"]}&{i["gid"] for i in second["items"]})
        self.assertEqual(self.query(sort="posted")["items"][0]["gid"],1229)
        self.assertEqual(self.query(sort="nh_favorites")["items"][0]["candidates"][0]["favorites"],12)
        self.c.favorites.save(1042,0,"exhentai.org")
        self.assertEqual(self.query(sort="ex_favorites")["items"][0]["gid"],1042)
        self.c.favorites.save(1041,11,"exhentai.org")
        self.assertEqual(self.query(sort="ex_favorites")["items"][0]["gid"],1041)
        preview = self.preview(filters=filters,exclude=[1042])
        self.assertEqual(preview["total"],229)
        with patch.object(match_batch,"CHUNK",45):
            done = self.run_batch(preview_id=preview["preview_id"])
        self.assertEqual(done["changed"],229)
        self.assertRaises(ValueError,self.job.start,{"preview_id":preview["preview_id"]})
        self.assertEqual(self.query()["total"],1)
        self.assertEqual(self.history(batch=done["batch"],page=12)["total"],229)
        raw,count = personal_links.export(self.c.favorites)
        self.assertEqual(count,229)
        self.assertEqual(set(json.loads(raw)),{"format","version","bindings","rejected"})
        self.fx.bind(1050,0)
        undo = self.run_batch(undo=done["batch"])
        self.assertEqual((undo["changed"],undo["conflicts"],undo["examples"]),(228,1,[1050]))
        self.assertEqual(cross_catalog.manual_links(self.c.favorites),{1050:0})
        self.run_batch(undo=self.history()["items"][0]["id"])
        self.assertEqual(self.run_batch(undo=done["batch"])["changed"],1)
        self.assertFalse(cross_catalog.manual_links(self.c.favorites))
        self.assertEqual(self.x.status()["pending"],230)
        plan=self.preview("reject",filters=filters)
        result=self.run_batch(preview_id=plan["preview_id"])
        self.assertEqual(self.query(kind="rejected")["total"],230)
        self.assertEqual(self.query()["total"],0)
        self.run_batch(undo=result["batch"])
        self.assertEqual(self.query()["total"],230)
        self.assertEqual(self.query(kind="rejected")["total"],0)

    def test_cancel_between_commits_does_not_block_collection_or_lose_prior_history(self):
        populate(self.c,self.n,150)
        self.fx.update()
        preview=self.preview("reject",filters={"kind":"pending"})
        record = link_history.record
        def cancel_after_chunk(*args,**kwargs):
            result=record(*args,**kwargs)
            self.job.stop(self.job.status()["job"])
            return result
        with patch.object(link_history,"record",side_effect=cancel_after_chunk), patch.object(match_batch,"CHUNK",60):
            state=self.run_batch(preview_id=preview["preview_id"])
        self.assertEqual((state["phase"],state["done"]),("cancelled",60))
        self.assertEqual(self.query()["total"],90)
        self.assertEqual(self.history()["items"][0]["state"],"cancelled")
        self.c.favorites.save(1002,0,"exhentai.org")
        self.assertEqual(self.run_batch(undo=state["batch"])["changed"],60)
        self.assertEqual(self.query()["total"],150)

    def test_stale_previews_bad_requests_and_manual_wrong_undo(self):
        self.sql("UPDATE works SET pages=31 WHERE id=73")
        for invalid in ([[1,71]],[[2,73],[2,74]],[[False,73]],[[2,444]]):
            self.assertRaises(ValueError,self.preview,pairs=invalid)
        for invalid in (dict(sort="unknown"),dict(grade="abc"),dict(field="nid",q="abc"),dict(issue="bad")):
            self.assertRaises(ValueError,self.query,**invalid)
        plan=self.preview(pairs=[[2,73]])
        self.fx.bind(1,71)
        self.assertRaises(ValueError,self.job.start,{"preview_id":plan["preview_id"]})
        wrong=personal_links.apply(self.x,dict(action="wrong",pairs=[[1,71]]))
        self.assertEqual(cross_catalog.rejected_links(self.c.favorites),{(1,71)})
        self.assertFalse(cross_catalog.manual_links(self.c.favorites))
        undo=self.run_batch(undo=wrong["batch"])
        self.assertEqual(undo["changed"],1)
        self.assertEqual(cross_catalog.manual_links(self.c.favorites),{1:71})
        self.assertFalse(cross_catalog.rejected_links(self.c.favorites))
        self.fx.bind(1,None)
        batch=self.history()["items"][0]["id"]
        self.fx.bind(3,71)
        self.assertEqual(self.run_batch(undo=batch)["conflicts"],1)
        self.assertEqual(cross_catalog.manual_links(self.c.favorites),{3:71})

    def test_review_http_token_and_history(self):
        with patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"):
            server=app.Server(("127.0.0.1",0),self.c)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        base=f"http://127.0.0.1:{server.server_port}/api/"
        def api(path,data=None,auth=True):
            headers={"Content-Type":"application/json","X-Catalog-Token":server.action_token if auth else ""}
            req=Request(base+path,headers=headers,data=json.dumps(data).encode() if data is not None else None)
            with urlopen(req,timeout=6) as response:
                return json.load(response)
        for path in ["cross/preview","cross/batch","cross/decisions","nh/bind"]:
            with self.assertRaises(HTTPError) as denied:
                api(path,{},False)
            self.assertEqual(denied.exception.code,403)
            denied.exception.close()
        self.assertTrue(api("cross/review")["ready"])
        self.assertEqual(api("cross/matches?kind=all&field=nid&q=71")["items"][0]["gid"],1)
        saved=api("nh/bind",{"gid":1,"id":0})
        self.assertEqual(api("cross/history")["items"][0]["id"],saved["batch"])
        api("cross/batch",{"undo":saved["batch"]})
        server.cross.batch.thread.join(5)
        self.assertEqual(api("cross/batch")["changed"],1)
        self.assertEqual(api("cross/review")["automatic"],1)

    def test_series_larger_than_50_preserves_exact_chapter_and_crowded_title_cap(self):
        self.sql("UPDATE gallery SET title='Island Chapter 1',title_jpn='' WHERE gid=2",ex=True)
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.executemany("INSERT INTO works VALUES(?,?,'',32,'chinese','blue','','')",
                           ((200+i,f"island chapter {i}") for i in range(1,52)))
        for rebuild in (False,True):
            state=self.fx.update(rebuild=rebuild)
            self.assertEqual(state["matched"],2)
            self.assertEqual(self.query(kind="auto",field="gid",q=2)["items"][0]["nid"],201)
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("UPDATE works SET title='island chapter 1' WHERE id>200")
        for rebuild in (False,True):
            self.assertEqual(self.fx.update(rebuild=rebuild)["matched"],1)

    def test_previous_auto_replaced_by_another_edition_requires_review(self):
        state=self.sql("UPDATE works SET lang='english' WHERE id=71",
                       "UPDATE works SET lang='chinese' WHERE id=72")
        self.assertEqual(state["changes"],dict(gained=1,lost=1,flagged=1))
        row=self.query(kind="alerts")["items"][0]
        self.assertEqual((row["former"],row["nid"]),(71,72))
        self.fx.bind(1,72)
        self.assertEqual(self.query(kind="alerts")["total"],0)

    def test_full_restore_recovers_journal_and_undo_preserves_reading(self):
        from maintenance import LibraryMaintenance
        import dual_search
        dual_search.mark(self.x,[2],"planned",search=True)
        self.fx.bind(2,73)
        batch=self.history()["items"][0]["id"]
        self.x.release_reader()
        engine=LibraryMaintenance(self.c.path,self.fx.root)
        backup=engine.backup(include_catalog=True)
        self.fx.bind(2,0)
        self.assertEqual(self.history()["total"],2)
        ready=engine.prepare_restore(backup["path"],include_catalog=True)
        engine.restore(ready["id"])
        self.n.refresh()
        self.x.reload(self.c)
        self.fx.update()
        self.assertEqual(self.query(kind="manual")["items"][0]["nid"],73)
        self.assertEqual(self.history()["total"],1)
        self.assertEqual(self.run_batch(undo=batch)["changed"],1)
        self.assertFalse(cross_catalog.manual_links(self.c.favorites))
        self.assertEqual(self.c.recorded(dict(state=["planned"]))["items"][0]["gid"],2)

    def test_simultaneous_collectors_commit_between_review_chunks(self):
        from contextlib import contextmanager
        from nh_collector import NHCollector
        from test_nh_collector import row,page
        import nh_api
        populate(self.c,self.n,130)
        self.fx.update()
        plan=self.preview(filters={"kind":"pending"})
        before=self.fx.search("nh",nh_max=0)["total"]
        arrived,release=threading.Event(),threading.Event()
        connection=self.c.favorites.connection

        @contextmanager
        def checkpoint():
            with connection() as db:
                yield db
            if threading.current_thread() is self.job.thread and not arrived.is_set():
                arrived.set()
                release.wait(10)

        with patch.object(self.c.favorites,"connection",checkpoint),patch.object(match_batch,"CHUNK",40):
            self.job.start({"preview_id":plan["preview_id"]})
            try:
                self.assertTrue(arrived.wait(5))
                self.assertRaises(ValueError,self.x.start)
                self.c.favorites.save(1003,42,"exhentai.org")
                with closing(NHCollector(self.n)) as worker, \
                     patch.object(nh_api,"fetch",return_value=page(row(99,0,tag_ids=[]))) as fetch:
                    worker.start("history")
                    worker.thread.join(5)
                    self.assertEqual(worker.status()["job"]["phase"],"completed")
                    fetch.assert_called_once()
                self.assertEqual(self.query(q=1003)["items"][0]["favorite_count"],42)
            finally:
                release.set()
                self.job.thread.join(8)
        self.assertEqual(self.job.status()["changed"],130)
        self.assertTrue(self.x.requested)
        self.x.tick()
        self.x.thread.join(8)
        self.assertEqual(self.query(kind="manual")["total"],130)
        self.assertEqual(self.fx.search("nh",nh_max=0)["total"],before+1)

    def test_preview_rechecks_metadata_but_allows_concurrent_favorite_updates(self):
        populate(self.c,self.n,3)
        self.fx.update()
        plan=self.preview(filters={"kind":"pending"})
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("INSERT INTO works SELECT 500,title,jp,pages,lang,artist,circle,month FROM works WHERE id=1001000")
        with self.assertRaisesRegex(ValueError,"相近版本"):
            self.job.start({"preview_id":plan["preview_id"]})
        self.assertFalse(cross_catalog.manual_links(self.c.favorites))
        self.fx.update()
        plan=self.preview(filters={"kind":"pending"})
        self.assertEqual(plan["total"],2)
        with closing(sqlite3.connect(self.n.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=19 WHERE id=1001001")
            db.execute("UPDATE works SET artist='unknown' WHERE id=71")
        self.assertEqual(self.run_batch(preview_id=plan["preview_id"])["changed"],2)

    def test_missing_ex_binding_is_reviewable_and_can_be_released_and_restored(self):
        self.fx.bind(2,73)
        self.sql("DELETE FROM gallery WHERE gid=2",ex=True)
        self.assertEqual(self.query(kind="alerts",issue="unavailable")["items"][0]["gid"],2)
        self.assertEqual(self.query(kind="all",field="gid",q=2)["total"],0)
        former=self.query(kind="all",field="gid",q=2,detail=1)["items"][0]
        self.assertFalse(former["active"])
        self.assertEqual(former["override"],73)
        self.assertRaises(ValueError,self.fx.bind,2,72)
        self.fx.bind(2,None)
        self.assertFalse(cross_catalog.manual_links(self.c.favorites))
        batch=self.history()["items"][0]["id"]
        self.assertEqual(self.run_batch(undo=batch)["changed"],1)
        self.assertEqual(cross_catalog.manual_links(self.c.favorites),{2:73})

    def test_rejected_binding_restore_and_import_have_a_single_atomic_journal(self):
        personal_links.apply(self.x,dict(action="reject",pairs=[[1,71]]))
        self.fx.bind(1,71)
        changed=self.history()["items"][0]
        self.assertEqual(changed["applied"],2)
        self.assertEqual(self.run_batch(undo=changed["id"])["changed"],1)
        self.assertEqual(cross_catalog.rejected_links(self.c.favorites),{(1,71)})
        saved=personal_links.apply(self.x,dict(action="import",data={
            "format":personal_links.FORMAT,"version":1,"bindings":[[2,73],[3,0]],"rejected":[[1,71],[1,72]]}))
        self.assertEqual(self.history(batch=saved["batch"])["total"],3)
        self.run_batch(undo=saved["batch"])
        self.assertEqual(cross_catalog.rejected_links(self.c.favorites),{(1,71)})
        self.assertFalse(cross_catalog.manual_links(self.c.favorites))

    def test_two_works_cannot_batch_claim_the_same_n_id(self):
        self.sql("UPDATE gallery SET title='Harbor 01',title_jpn='港口 01',filecount=28 WHERE gid=2",ex=True)
        self.assertEqual(self.query(issue="duplicate")["total"],2)
        both=self.preview(pairs=[[1,71],[2,71]])
        self.assertEqual(both["total"],0)
        self.assertEqual(sum(both["skipped"].values()),2)
        self.fx.bind(1,71)
        self.assertEqual(self.preview(pairs=[[2,71]])["total"],0)
        self.assertEqual(self.fx.search("both")["total"],1)
