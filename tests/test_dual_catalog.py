"""Synthetic editions only. No personal databases, covers or source credentials."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.request import Request, urlopen
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest

import app
import dual_search
import insights
import nh_api
import nh_catalog as nh
import search_library
from covers import CoverCache, CoverUnavailable, nh_thumbnail, normalize_nh_cover
from cross_catalog import CrossIndex
from maintenance import LibraryMaintenance
from nh_collector import NHCollector
from test_nh_catalog import example, mock_source, JAN, FEB, manifest
from test_nh_collector import source, page, row

DAY=86400
NOW=1800000000


class DualTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.catalog=example(self.root)
        self.index=nh.NHIndex(self.root/"data",None)
        self.addCleanup(self.index.close)
        self.index._fetch=mock_source
        self.index.start()
        self.index.thread.join(5)
        self.assertTrue(self.index.status()["available"])
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("""UPDATE nh_details SET uploaded=?,checked_at=?,favorites=0 WHERE id=71""",(NOW-100,NOW))
            db.execute("""UPDATE nh_details SET uploaded=?,checked_at=?,favorites=930 WHERE id=73""",(NOW-45*DAY,NOW))
            db.execute("""UPDATE nh_details SET tags=json_set(tags,'$.tag',json_array('landscape')) WHERE id=72""")
            db.execute("INSERT INTO nh_covers VALUES(71,'/galleries/777/thumb.webp')")
        self.index.refresh()
        self.cross=self.catalog.cross=CrossIndex(self.catalog,self.index)
        self.addCleanup(self.cross.close)
        self.update()

    def update(self,**options):
        self.cross.start(**options)
        self.cross.thread.join(10)
        status=self.cross.status()
        self.assertEqual(status["phase"],"done",status)
        return status

    def search(self,site="all",**filters):
        return self.catalog.search(dict(site=[site],**{k:v if isinstance(v,list) else [str(v)] for k,v in filters.items()}))

    def bind(self,gid,nid):
        nh.bind(self.catalog,dict(gid=gid,id=nid))
        self.cross.override_changed()

    def test_explicit_ex_browse_without_optional_native_library(self):
        root=self.root/"no_n"
        root.mkdir()
        catalog=example(root)
        index=nh.NHIndex(root/"data",None)
        self.addCleanup(index.close)
        catalog.cross=CrossIndex(catalog,index)
        self.addCleanup(catalog.cross.close)
        result=catalog.search({"site":["ex"]})
        self.assertEqual(result["total"],3)
        pages=catalog.search({"site":["ex"],"sort":["pages"]},part="page")
        self.assertEqual([item["filecount"] for item in pages["items"]],[32,30,28])
        self.assertEqual(catalog.search({"ex_max":["20"]})["total"],1)
        self.assertRaises(ValueError,catalog.search,{"site":["nh"]})
        self.assertRaises(ValueError,catalog.collection_plan,{"site":["ex"]})
        self.assertEqual(catalog.collection_plan({"tag":["artist:blue"],"sort":["ex_posted"]})[0]["tag"],["artist:blue"])

    def test_six_sources_explicit_unknown_and_global_pages(self):
        for site,expected in (("all",5),("nh",3),("ex",3),("nh_only",2),("ex_only",2),("both",1)):
            result=self.search(site,sort="nh_favorites")
            self.assertEqual(result["total"],expected,site)
        result=self.search("nh",sort="nh_favorites",limit=1)
        self.assertEqual(result["items"][0]["nid"],73)
        self.assertEqual(self.search("nh",sort="nh_favorites",limit=1,page=2)["items"][0]["nh_favorites"],0)
        self.assertIsNone(self.search("nh",sort="nh_favorites_asc",limit=1,page=3)["items"][0]["nh_favorites"])
        self.assertEqual(self.search("nh",nh_max=0)["total"],1)
        self.assertEqual(self.search("nh",nh_min=0)["total"],2)
        self.assertEqual(self.search("all",nh_min=0,ex_min=100)["total"],1)
        self.assertEqual(self.search("all",nh_min=1,ex_min=100)["total"],0)
        self.assertEqual(self.search("all",ex_max=22)["total"],2)
        self.assertEqual(self.search("nh",sort="nh_posted")["items"][0]["nid"],71)
        self.assertEqual(self.search("nh",sort="pages")["items"][0]["filecount"],36)
        for bad in (dict(nh_min=-1),dict(ex_min=20,ex_max=19),dict(ex_max=1.1),dict(matching="invalid")):
            with self.assertRaises(ValueError):
                self.search(**bad)
        self.assertRaises(ValueError,self.catalog.collection_plan,dict(site=["all"],tag=["artist:blue"]))

    def test_minimum_rating_survives_dual_tags_pages_and_record_merges(self):
        # Only gid 1 / nid 71 is matched. The other native works have no E rating.
        for site,expected in (("ex",2),("ex_only",1),("both",1),("all",2),("nh",1),("nh_only",0)):
            self.assertEqual(self.search(site,min_rating="4.70")["total"],expected,site)
        query = {"site":["all"],"tag":["language:chinese"],"sort":["favorites"],"limit":["1"]}
        self.assertEqual(self.catalog.search(query)["total"],4)
        query["min_rating"]=["4.70"]
        self.assertEqual(self.catalog.preview_count(query),{"total":2})
        first = self.catalog.search(query)
        second = self.catalog.search({**query,"page":["2"]})
        self.assertEqual((first["total"],first["pages"],first["favorite_coverage"]["known"]),(2,2,2))
        self.assertEqual([p["items"][0]["gid"] for p in (first,second)], [1,3])
        self.assertEqual(self.catalog.search({**query,"min_rating":["4.71"]})["total"],1)
        self.assertEqual(self.catalog.search({**query,"min_rating":["0"]})["total"],4)
        dual_search.mark(self.cross,[-72,-73],"planned",search=True)
        records = {"source":["nhentai.net"],"min_rating":["4.60"],"sort":["nh_desc"]}
        self.assertEqual([r["gid"] for r in self.catalog.recorded(records)["items"]],[1])
        self.bind(3,73)
        records["tag"]=["language:chinese"]
        self.assertEqual([r["gid"] for r in self.catalog.recorded(records)["items"]],[3,1])
        self.assertEqual(self.catalog.recorded({**records,"min_rating":["4.71"]})["total"],1)

    def test_rating_only_search_library_round_trip(self):
        for action,group in (("save","saved"),("remember","recent")):
            book = search_library.manage(self.catalog,dict(action=action,name="评分",query="min_rating=4.75"))
            entry = book[group][0]
            self.assertIn("评分 ≥ 4.75",entry["summary"])
            restored = parse_qs(search_library.manage(self.catalog,dict(action="apply",id=entry["id"]))["query"])
            self.assertEqual(restored["min_rating"],["4.75"])
            self.assertEqual(self.catalog.search(restored)["total"],1)
            self.assertEqual(self.catalog.collection_plan(restored)[0]["min_rating"],["4.75"])

    def test_tags_title_exclusions_blacklist_and_counts(self):
        self.assertEqual(self.search("all",title="Harbor 01")["total"],2)
        self.assertEqual(self.search("all",title="港口")["total"],5)
        self.assertEqual(self.search("nh",title="HARBoR")["total"],3)
        self.assertEqual(self.search("all",title="%")["total"],0)
        self.assertEqual(self.search("all",tag="language:chinese")["total"],4)
        self.assertEqual(self.search("nh",tag=["language:japanese","language:chinese"],tag_mode="or")["total"],3)
        self.assertEqual(self.search("nh",tag=["language:chinese","tag:landscape"])["total"],0)
        self.assertEqual(self.search("all",exclude_tag="language:chinese")["total"],1)
        self.assertEqual(self.search("all",tag="language:japanese")["items"][0]["gid"],-72)
        self.assertEqual(dual_search.search(self.cross,{"site":["nh"],"tag":["tag:landscape"]},count_only=True)["total"],1)
        self.catalog.set_preferences({"tag_blacklist":["tag:landscape"]})
        self.assertEqual(self.search("nh")["total"],2)
        self.assertEqual(self.search("nh",use_blacklist=0)["total"],3)
        self.assertEqual(self.catalog.search({"tag":["artist:blue"]})["total"],3)
        self.assertEqual(self.catalog.browse_tags({"tag_site":["nh"],"namespace":["tag"]})["items"][0]["count"],1)
        selected=self.catalog.edit_exclusions({"all":{"tag_site":"nh","namespace":"tag"}})
        self.assertEqual(selected["tags"],["tag:landscape"])
        self.assertIn("tag:landscape",dual_search.suggest(self.cross,"land",(),"nh")["items"])

    def test_chinese_labels_preserve_ambiguous_originals(self):
        translations=self.catalog.translations
        translations.names["other:landscape"]="风景"
        self.assertEqual(self.search("nh",tag="tag:landscape")["tag_labels"]["tag:landscape"]["name"],"风景")
        self.assertIn("tag:landscape",dual_search.suggest(self.cross,"风景",(),"nh")["items"])
        translations.names["female:landscape"]="另一个意思"
        self.assertFalse(dual_search.labels(self.catalog,["tag:landscape"])["tag:landscape"]["translated"])

    def test_n_tags_keep_separate_ids_and_do_not_guess_e_gender(self):
        for prefix in ("female", "male", "mixed", "other", "misc"):
            tag = prefix + ":landscape"
            self.assertIn("tag:landscape", dual_search._native_terms([tag]))
            expected = "tag:landscape" if prefix in ("other","misc") else tag
            self.assertEqual(dual_search.native_name(tag),expected)
        self.assertNotIn("tag:landscape", self.catalog.tag_ids)
        self.assertIn("tag:landscape", self.cross.tags)
        self.assertEqual(self.search("nh",tag="tag:landscape")["total"], 1)
        self.assertEqual(self.search("nh",exclude_tag="tag:landscape")["total"], 2)

    def test_common_shortcuts_and_native_tags_share_neutral_terms(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("""UPDATE nh_details SET tags=json_set(tags,'$.tag',json_array('full color','anthology'))
                         WHERE id=72""")
        self.update()
        self.assertEqual(self.search("nh",tag="other:full color")["total"],1)
        self.assertEqual(self.search("nh",tag="other:anthology")["total"],1)
        self.assertEqual(self.search("all",exclude_tag="other:anthology")["total"],4)
        with closing(sqlite3.connect(self.catalog.path)) as db,db:
            db.execute("INSERT INTO tag VALUES(3,'other:full color')")
            db.execute("INSERT INTO gid_tid VALUES(2,3)")
        self.catalog.tag_ids["other:full color"]=3
        self.assertEqual(self.search("all",tag="other:full color")["total"],2)
        self.assertEqual(self.search("nh",tag="other:full color")["total"],1)
        self.assertRaises(ValueError,self.search,"nh",tag="female:full color")

    def test_matching_changes_in_both_directions_and_overrides(self):
        self.assertEqual(self.update()["rechecked"],0)
        self.assertEqual(self.search(matching="auto")["total"],1)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=333,checked_at=? WHERE id=71",(NOW+100,))
        self.assertEqual(self.update()["rechecked"],0)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE works SET lang='chinese' WHERE id=72")
        self.assertEqual(self.update()["rechecked"],1)
        self.assertEqual(self.search("both")["total"],0)
        self.assertEqual(self.search("ex",matching="pending")["total"],1)
        pending=insights.matches(self.cross,{})["items"][0]
        self.assertEqual({r["id"] for r in pending["candidates"]},{71,72})
        self.bind(1,72)
        self.assertEqual(self.search(matching="manual")["items"][0]["nid"],72)
        self.assertEqual(self.update(rebuild=True)["manual"],1)
        self.bind(1,0)
        self.assertEqual(insights.matches(self.cross,{"kind":["blocked"]})["total"],1)
        self.bind(1,None)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET status='unavailable' WHERE id=72")
        self.assertEqual(self.update()["matched"],1)
        with closing(sqlite3.connect(self.catalog.path)) as db,db:
            db.execute("UPDATE gallery SET title_jpn='港口 01',filecount=28 WHERE gid=2")
        self.assertEqual(self.update()["matched"],0)
        self.bind(2,71)
        self.assertEqual(self.search("both")["items"][0]["gid"],2)

    def test_unconfirmed_candidates_are_never_treated_as_duplicates(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE works SET title='harbor 03',jp='港口 03',pages=30,artist='other' WHERE id=73")
        self.update()
        self.assertEqual(self.search("both")["total"],1)
        self.assertEqual(self.search("all")["total"],5)
        self.assertEqual(insights.matches(self.cross,{"kind":["pending"]})["items"][0]["gid"],3)
        self.bind(3,73)
        self.assertEqual(self.search("all")["total"],4)
        self.bind(3,0)
        self.assertEqual(self.search("all")["total"],5)

    def test_reading_record_survives_merge_detach_open_and_filter(self):
        dual_search.mark(self.cross,[-72,-73],"planned",search=True)
        dual_search.mark(self.cross,[-73],None,opened=True)
        r=self.catalog.recorded({"source":["nhentai.net"],"state":["planned"],"sort":["nh_desc"]})
        self.assertEqual([i["gid"] for i in r["items"]],[-73,-72])
        self.assertEqual(r["summary"]["missing_metadata"],0)
        self.assertEqual(r["items"][0]["opened_count"],1)
        self.assertEqual(r["items"][0]["title"],"Harbor 02")
        self.assertEqual(self.catalog.recorded({"tag":["tag:landscape"]})["total"],1)
        self.assertEqual(self.catalog.recorded({"q":["73"]})["items"][0]["gid"],-73)
        self.bind(2,73)
        self.assertEqual(self.search("nh",nh_min=1)["items"][0]["reading_state"],"planned")
        self.assertEqual(self.catalog.recorded({})["summary"]["total"],4)
        self.assertRaises(ValueError,dual_search.mark,self.cross,[-73],"reading",search=True)
        dual_search.mark(self.cross,[2],"reading")
        self.assertEqual(self.search("nh",nh_min=1)["items"][0]["reading_state"],"reading")
        self.bind(2,None)
        self.assertEqual(self.search("nh",nh_min=1)["items"][0]["reading_state"],"planned")
        self.assertEqual(self.catalog.recorded({"state":["reading"]})["items"][0]["gid"],2)
        with self.catalog.favorites.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM favorites WHERE gid<0").fetchone())
        for gids in ([],[0],[False],[-9999999],[2**63],["abc"],[991]):
            with self.assertRaises(ValueError):
                dual_search.mark(self.cross,gids,"planned",search=True)

    def test_cancellation_rolls_back_and_restart_does_not_rebuild(self):
        original=self.cross._compare
        def cancel(*args):
            self.cross.cancel.set()
            return original(*args)
        with patch.object(self.cross,"_compare",side_effect=cancel):
            self.cross.start(rebuild=True)
            self.cross.thread.join(10)
        self.assertEqual(self.cross.state["phase"],"cancelled")
        self.assertEqual(self.search("both")["total"],1)
        self.cross.close()
        other=CrossIndex(self.catalog,self.index)
        self.addCleanup(other.close)
        self.assertTrue(other.state["ready"])
        self.assertEqual(other.state["matched"],1)

    def test_collector_can_commit_while_index_is_comparing_candidates(self):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("UPDATE works SET lang='chinese' WHERE id=72")
        comparing, release = threading.Event(), threading.Event()
        import cross_catalog
        evaluate = cross_catalog.evaluate

        def hold(*args):
            comparing.set()
            release.wait(12)
            return evaluate(*args)

        worker = NHCollector(self.index)
        self.addCleanup(worker.close)
        with patch.object(cross_catalog, "evaluate", side_effect=hold), \
                patch.object(nh_api, "fetch", return_value=page(row(91, 0, tag_ids=[]))) as api:
            self.cross.start()
            try:
                self.assertTrue(comparing.wait(5))
                worker.start("history")
                worker.thread.join(4)
                self.assertTrue(self.cross.status()["busy"])
                state = worker.status()
                self.assertEqual(state["job"]["phase"], "completed", state)
                self.assertNotIn("recovery", state["job"])
                self.assertTrue(self.cross.requested)
                api.assert_called_once()
            finally:
                release.set()
                self.cross.thread.join(6)
        self.assertEqual(self.cross.status()["phase"], "done")
        self.cross.tick()
        self.cross.thread.join(6)
        self.assertEqual(self.cross.status()["nh"], 4)
        self.assertEqual(self.search("nh")["total"], 4)
        self.assertEqual(self.update(rebuild=True)["nh"], 4)

    def test_binding_changed_during_index_statistics_is_visible_at_publication(self):
        # The user can save a choice after the index has read the old settings.
        # Do not wait for a second background tick to correct the new index.
        progress = self.cross._progress
        at_stats, resume = threading.Event(), threading.Event()

        def hold(message, *args):
            if "核对索引统计" in message:
                at_stats.set()
                resume.wait(8)
            progress(message, *args)

        for rebuild, choice in ((True, 987), (False, 0), (False, None)):
            at_stats.clear()
            resume.clear()
            with self.subTest(choice=choice), patch.object(self.cross, "_progress", side_effect=hold):
                self.cross.start(rebuild=rebuild)
                try:
                    self.assertTrue(at_stats.wait(6))
                    self.bind(1, choice)
                    with self.cross.connection() as db:
                        current = dual_search.enrich(db, {"gid":1})["nh"]
                    self.assertEqual(current.get("override"), choice)
                    self.assertEqual(current.get("id"), 71)
                finally:
                    resume.set()
                    self.cross.thread.join(6)
                self.assertEqual(self.cross.status()["phase"], "done")
                with self.cross.connection() as db:
                    item = dual_search.enrich(db, {"gid": 1})
                    self.assertEqual(item["nh"].get("override"), choice)
                    self.assertEqual(item["nh"]["id"], 71)

    def test_restoring_auto_during_index_update_does_not_bypass_another_manual_choice(self):
        self.bind(1,0)
        self.bind(2,71)
        nh.bind(self.catalog,dict(gid=1,id=None))
        with self.cross.connection() as db:
            choice = dual_search.enrich(db,{"gid":1})["nh"]
        self.assertNotIn("override",choice)
        self.assertNotIn("id",choice)

    def test_trends_use_observation_times_and_rank_only_real_increases(self):
        with self.catalog.favorites.connection() as db:
            db.execute("DELETE FROM favorite_history")
            db.execute("UPDATE favorites SET checked_at=?,favorite_count=gid*10",(NOW,))
            db.executemany("INSERT INTO favorite_history VALUES(?,?,?)",
                           [(1,NOW-DAY,0),(2,NOW-DAY,25),(1,NOW-7*DAY,2),(1,NOW-30*DAY,5),
                            (3,NOW-60*DAY,1)])
        for days,increase in ((1,10),(7,8),(30,5)):
            rank=insights.ranking(self.cross,{"board":["growth"],"days":[str(days)]},NOW)
            self.assertEqual([item["rank"]["score"] for item in rank["items"]],[increase])
        self.assertTrue(insights.ranking(self.cross,{"board":["growth"],"site":["nh"]},NOW)["accumulating"])
        self.assertTrue(insights.ranking(self.cross,{"board":["growth"]},NOW+3*DAY)["accumulating"])
        result=insights.trend(self.cross,{"nid":["71"],"days":["30"]},NOW)
        self.assertEqual([i["count"] for i in result["ex"]],[5,2,0,10])
        self.assertEqual([i["count"] for i in result["nh"]],[0])
        self.assertEqual(insights.ranking(self.cross,dict(board=["new"],site=["nh"]),NOW)["items"][0]["nid"],71)
        self.assertRaises(ValueError,insights.trend,self.cross,{"gid":["0"]})

    def test_percentiles_include_unmatched_and_ties(self):
        with self.catalog.favorites.connection() as db:
            db.execute("UPDATE favorites SET favorite_count=CASE WHEN gid=1 THEN 100 ELSE 1 END")
        result=insights.ranking(self.cross,{"board":["combined"]},NOW)
        ranking=result["items"][0]["rank"]
        self.assertEqual((ranking["ex_pct"],ranking["nh_pct"],ranking["score"]),(100,50,75))
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=0 WHERE id=73")
        self.assertEqual(insights.ranking(self.cross,{"board":["combined"]},NOW)["items"][0]["rank"]["score"],100)

    def test_next_page_reuses_ids_and_is_invalidated_after_local_writes(self):
        initial=self.search("all",sort="favorites",limit=1)
        self.assertEqual(initial["items"][0]["gid"],1)
        cached=self.cross.last_page
        self.assertEqual(self.search("all",sort="favorites",limit=1,page=2)["items"][0]["gid"],2)
        self.assertIs(cached[3],self.cross.last_page[3])
        self.catalog.favorites.save(3,500,"exhentai.org")
        self.assertEqual(self.search("all",sort="favorites",limit=1,page=2)["items"][0]["gid"],1)
        self.assertIsNot(cached[3],self.cross.last_page[3])

    def test_full_backup_preserves_history_and_personal_settings(self):
        dual_search.mark(self.cross,[-73],"planned",search=True)
        self.bind(2,72)
        self.cross.release_reader()
        engine=LibraryMaintenance(self.catalog.path,self.root)
        backup=engine.backup(include_catalog=True)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("DELETE FROM favorite_history")
            db.execute("UPDATE works SET artist='temporary' WHERE id=71")
        self.assertEqual(self.update()["automatic"],0)
        self.bind(2,None)
        ready=engine.prepare_restore(backup["path"],include_catalog=True)
        engine.restore(ready["id"])
        self.index.refresh()
        self.cross.reload(self.catalog)
        self.assertFalse(self.cross.state["ready"])
        self.update()
        self.assertEqual(self.cross.state["automatic"],1)
        self.assertEqual(insights.trend(self.cross,dict(nid=["73"]),NOW)["nh"][0]["count"],930)
        self.assertEqual(self.search(matching="manual")["total"],1)
        self.assertEqual(self.catalog.recorded(dict(state=["planned"]))["items"][0]["gid"],-73)

    def test_archive_refresh_does_not_erase_local_observations(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET status='active',favorites=10,checked_at=? WHERE id=71",(NOW+DAY,))
        modified={"2026-01":JAN,"2026-02":FEB.replace(b"36,",b"32,")}
        self.index._fetch=lambda url,limit:manifest(modified,"f"*40) if url==nh.TREE else modified[url[-11:-4]]
        self.index.start()
        self.index.thread.join(8)
        self.assertEqual(self.index.state["phase"],"success",self.index.state)
        self.update()
        self.assertEqual(self.cross.state["matched"],2)
        self.assertEqual([r["count"] for r in insights.trend(self.cross,dict(nid=["71"]),NOW+DAY)["nh"]],[0,10])
        self.assertTrue(self.search("nh",nh_max=10)["items"][0]["cover_path"])

    def test_nh_only_cover_sources_and_independent_cache(self):
        for value in ("/galleries/3234/thumb.jpg","galleries/3234/cover.webp",
                      "https://t1.nhentai.net/galleries/3234/thumb.png"):
            self.assertTrue(nh_thumbnail(value).startswith("https://t"))
        for value in ("https://example.invalid/galleries/1/thumb.jpg","/galleries/2/1.jpg",
                      "https://t1.nhentai.net/galleries/2/thumb.jpg?private",None):
            self.assertRaises(CoverUnavailable,normalize_nh_cover,value)
        seen=[]
        cache=CoverCache(self.root/"cache",downloader=lambda u: (seen.append(u) or (b"mock","image/png","png")),
                         normalize=normalize_nh_cover)
        path="/galleries/111/thumb.png"
        first=cache.get(path)
        self.assertEqual(cache.get(path),first)
        self.assertEqual(len(seen),1)

    def test_validation_uses_list_only_and_does_not_start_or_leak(self):
        collector=NHCollector(self.index)
        self.addCleanup(collector.close)
        collector.configure(dict(interval=2,batch=3,key="test-only-do-not-store"))
        with patch.object(nh_api,"fetch",side_effect=source) as api:
            answer=collector.verify()
        self.assertTrue(answer["verification"]["ok"])
        self.assertEqual(api.call_count,1)
        self.assertFalse(answer["job"])
        self.assertFalse(answer["busy"])
        self.assertNotIn("test-only",json.dumps(answer))
        self.assertNotIn(b"test-only",self.index.path.read_bytes())
        self.assertRaises(ValueError,collector.verify)
        for code in (401,403,429):
            collector.last_request=0
            with patch.object(nh_api,"fetch",side_effect=HTTPError("https://example.invalid",code,"",{},None)):
                answer=collector.verify()
            self.assertFalse(answer["verification"]["ok"])
        self.assertGreater(answer["wait_until"],0)

    def test_explicit_single_cover_read_keeps_counts_jobs_and_token_private(self):
        collector=NHCollector(self.index)
        self.addCleanup(collector.close)
        collector.configure(dict(key="test-in-memory",interval=1,batch=4))
        reply=dict(id=73,thumbnail={"path":"/galleries/808/thumb.jpg"},num_favorites=99999)
        with patch.object(nh_api,"fetch",return_value=reply) as api:
            self.assertTrue(collector.verify(73)["ok"])
            self.assertTrue(collector.verify(73)["ok"])
            self.assertEqual(api.call_count,1)
            self.assertEqual(api.call_args.args[0],"galleries/73")
            self.assertRaises(ValueError,collector.verify,0)
            self.assertRaises(ValueError,collector.verify,99)
        self.assertFalse(collector.status()["busy"])
        self.assertFalse(collector.status()["job"])
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(db.execute("SELECT favorites FROM nh_details WHERE id=73").fetchone()[0],930)
            self.assertTrue(db.execute("SELECT path FROM nh_covers WHERE id=73").fetchone()[0].endswith("/808/thumb.jpg"))
        collector.last_request=0
        with patch.object(nh_api,"fetch",return_value=dict(id=72,thumbnail={"path":"https://example.invalid/other"})):
            self.assertRaises(ValueError,collector.verify,72)
        self.assertNotIn(b"test-in-memory",self.index.path.read_bytes())

    def test_duplicate_manual_choice_is_rejected_without_changing_original(self):
        self.bind(1,73)
        self.assertRaises(ValueError,self.bind,2,73)
        self.assertEqual(self.search("both")["items"][0]["gid"],1)

    def test_observed_counts_cover_and_actual_request_count(self):
        collector=NHCollector(self.index)
        self.addCleanup(collector.close)
        def fetch(path,*args):
            if path.startswith("galleries?"):
                return page(row(71,43,thumbnail="/galleries/74/thumb.webp"))
            return source(path,*args)
        with patch.object(nh_api,"fetch",side_effect=fetch) as api,patch.object(collector.cancel,"wait",return_value=False):
            collector.start("history")
            collector.thread.join(5)
        self.assertEqual(collector.job["phase"],"completed")
        self.assertEqual(collector.job["requests"],api.call_count)
        self.assertEqual(api.call_count,2)
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM favorite_history WHERE id=71").fetchone()[0],2)
            self.assertTrue(db.execute("SELECT path FROM nh_covers WHERE id=71").fetchone()[0].endswith("/74/thumb.webp"))

    def test_dashboard_count_does_not_block_filters_but_excludes_catalog_swap(self):
        with patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"):
            server=app.Server(("127.0.0.1",0),self.catalog)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        base="http://127.0.0.1:"+str(server.server_port)
        started, finish = threading.Event(), threading.Event()
        quality=insights.quality

        def slow_quality(cross):
            started.set()
            finish.wait(15)
            return quality(cross)

        def get(path):
            with urlopen(base+path,timeout=10) as response:
                return json.load(response)

        with patch.object(insights,"quality",slow_quality), ThreadPoolExecutor(1) as pool:
            pending=pool.submit(get,"/api/cross/status")
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(get("/api/search/count?site=ex")["total"],3)
                self.assertEqual(get("/api/search?site=ex")["total"],3)
                self.assertFalse(pending.done())
            finally:
                finish.set()
            self.assertEqual(pending.result(5)["ex_known"],3)
            # Replacing the files on Windows must still wait for all readers.
            with server.exclusive_maintenance():
                self.assertTrue(server.overview_gate.locked())

    def test_loopback_routes_protect_writes_and_serve_all_resources(self):
        with patch.dict(os.environ,EXCATALOG_NO_BACKGROUND_SYNC="1"):
            server=app.Server(("127.0.0.1",0),self.catalog)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        base="http://127.0.0.1:"+str(server.server_port)
        for page_url in ("/ranking","/matches","/trends","/trends.js","/insights.js","/insights.css","/dual.css",
                         "/api/cross/status","/api/cross/matches","/api/ranking?board=combined",
                         "/api/trend?gid=1","/api/search?site=nh","/api/tags/browse?tag_site=nh"):
            with urlopen(base+page_url,timeout=5) as response:
                self.assertEqual(response.status,200)
        with self.assertRaises(HTTPError) as result:
            urlopen(Request(base+"/api/cross/index",data=b'{"action":"update"}',
                            headers={"Content-Type":"application/json"}),timeout=5)
        result.exception.close()
        self.assertEqual(result.exception.code,403)


if __name__=="__main__":
    unittest.main()
