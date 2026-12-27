"""Local fixtures only. Exercise the new private data through actual SQLite files."""
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
import sqlite3
import tempfile
import threading
import time
import unittest

import app
import discovery_alerts as alerts
import dual_search
import nh_catalog as nh
import personal_library as library
import search_library
from cross_catalog import CrossIndex
from test_nh_catalog import example, mock_source

NOW = 1800000000


class LocalLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.c = example(self.root)
        self.store = self.c.favorites
        # The desktop fixture seeds #1 as watched. Each case sets its own reading history.
        with self.store.connection() as db:
            db.execute("DELETE FROM record_status")
        self.index = nh.NHIndex(self.root/"data", None)
        self.addCleanup(self.index.close)
        self.cross = self.c.cross = CrossIndex(self.c, self.index)
        self.addCleanup(self.cross.close)
        self.worker = alerts.AlertWorker(self.cross)
        self.addCleanup(self.worker.close)

    def native(self):
        self.index._fetch = mock_source
        self.index.start()
        self.index.thread.join(5)
        self.assertTrue(self.index.status()["available"])
        self.cross.start()
        self.cross.thread.join(10)
        self.assertTrue(self.cross.state["ready"], self.cross.state)

    def bind(self, gid, nid):
        nh.bind(self.c, dict(gid=gid,id=nid))
        self.cross.override_changed()

    def edit(self, action, **data):
        return library.change(self.cross, dict(action=action,**data))

    def folders(self, work=None):
        with self.cross.connection(empty=True) as db:
            return library.folders(db, work)

    def feed(self, **q):
        with self.cross.connection(empty=True, temp=True) as db:
            return alerts.feed(self.cross, db, {k:[str(v)] for k,v in q.items()})

    def watch(self, query, name="港口"):
        entry = search_library.manage(self.c, dict(action="save", name=name, query=query))["saved"][0]
        alerts.manage(self.cross, dict(action="watch", ref=entry["id"], enabled=True), NOW)
        return entry["id"]

    def check(self, now=NOW, force=False):
        status = self.worker.run(force, now)
        self.assertEqual(status["errors"],0, self.feed()["rules"])
        return status["added"]

    def add_work(self, identifier=5, stamp=NOW+1):
        with closing(sqlite3.connect(self.c.path)) as db,db:
            db.execute("""INSERT INTO gallery VALUES(?,'abcdef0123','Harbor / New','港口 新章',
                'Manga',?,28,'4.8',0,0,0)""", (identifier,stamp))
            db.executemany("INSERT INTO gid_tid VALUES(?,?)",[(identifier,1),(identifier,2)])


class FolderTests(LocalLibrary):
    def test_order_rename_assign_delete_and_export(self):
        a,b = [self.edit("create",name=n)["id"] for n in ("晨读","周末")]
        self.edit("up", id=b)
        self.edit("rename",id=a,name="旅途")
        self.assertEqual([r["name"] for r in self.folders()],["周末","旅途"])
        self.edit("add",folders=[a,b],works=[1,2,3])
        self.edit("assign",folders=[a],works=[3])
        self.assertEqual([f["selected"] for f in self.folders(3)], [False,True])
        self.assertEqual([f["total"] for f in self.folders()], [2,3])
        self.edit("move", id=a,folders=[b],works=[1,3])
        self.assertEqual([f["total"] for f in self.folders()], [3,1])
        body,n = library.export_folders(self.store)
        archive = json.loads(body)
        self.assertEqual(n,2)
        self.assertEqual(set(archive),{"folders","format"})
        self.assertEqual(set(archive["folders"][0]),{"name","works"})
        self.edit("delete",id=b)
        self.assertEqual(self.edit("import",archive=archive)["inserted"],3)
        self.assertEqual(self.edit("import",archive=archive)["inserted"],0)
        archive["folders"].append(dict(name="回滚测试",works=[1,0]))
        self.assertRaises(ValueError,self.edit,"import",archive=archive)
        self.assertEqual(len(self.folders()),2)
        self.assertRaises(ValueError,self.edit,"create",name="  周末 ")
        self.assertRaises(ValueError,self.edit,"move",id=a,folders=[999],works=[2])
        self.assertRaises(ValueError,self.edit,"add",folders=[a],works=[3,999])
        self.assertEqual(self.folders()[0]["total"],1)

    def test_two_sources_merge_detach_and_filtered_search(self):
        self.native()
        key = self.edit("create", name="双站")["id"]
        self.edit("add",folders=[key],works=[1,-72,3,-73])
        self.assertEqual(self.folders()[0]["total"],4)
        self.bind(3,73)
        self.assertEqual(self.folders()[0]["total"],3)
        query = dict(folder=[str(key)], site=["all"], sort=["pages"], limit=["1"])
        self.assertEqual(self.c.search(query)["total"],3)
        self.assertEqual(self.c.search(query)["folder_name"],"双站")
        self.assertEqual(self.c.search({**query,"site":["nh"]})["total"],3)
        self.assertEqual(self.c.search({**query,"ex_max":["18"]})["total"],1)
        self.assertEqual(self.c.preview_count({**query,"min_rating":["4.8"]})["total"],1)
        self.assertEqual(self.c.preview_count({**query,"tag":["language:chinese"]})["total"],2)
        self.assertEqual(self.c.search({**query,"site":["both"]})["total"],2)
        self.assertRaises(ValueError,self.c.collection_plan,query)
        self.bind(3,0)
        self.bind(1,0)
        self.assertEqual(self.folders()[0]["total"],5)
        self.assertEqual(self.c.search(query)["total"],5)
        self.edit("remove",id=key,works=[-71])
        self.assertEqual(self.c.search(query)["total"],4)
        self.assertTrue(self.folders(1)[0]["selected"])

    def test_e_only_search_cache_and_long_lived_conditions(self):
        key = self.edit("create", name="旅行")["id"]
        self.edit("add",folders=[key],works=[1,2])
        q = dict(folder=[str(key)],tag=["artist:blue"],sort=["favorites"])
        self.assertEqual(self.c.search(q)["total"],2)
        self.edit("remove",id=key,works=[1])
        self.assertEqual(self.c.search(q)["total"],1)
        self.assertEqual(self.c.preview_count(q)["total"],1)
        ref = self.watch("tag=artist:blue&folder="+str(key))
        self.assertEqual(self.check(),0)
        self.edit("add",folders=[key],works=[3])
        self.assertEqual(self.check(NOW+5),1)
        self.assertEqual(self.feed()["items"][0]["gid"],3)
        search_library.manage(self.c,dict(action="remove",id=ref))
        self.assertEqual(self.feed()["total"],0)
        self.edit("delete",id=key)
        self.assertRaises(ValueError,self.c.search,q)


class AlertTests(LocalLibrary):
    def test_first_run_new_threshold_cross_rule_and_restart(self):
        self.watch("site=ex&ex_min=20&min_rating=4.5&tag=artist:blue")
        alerts.manage(self.cross,dict(action="follow",ref="artist:blue"), NOW)
        self.assertEqual(self.check(),0)
        self.assertEqual(self.feed()["unread"],0)
        self.store.save(3,21,"e-hentai.org")
        self.add_work()
        self.store.save(5,23,"e-hentai.org")
        self.assertEqual(self.check(NOW+10),3)
        self.assertEqual(self.feed()["unread"],2)
        self.assertEqual(len(self.feed(mode="new")["items"][0]["alerts"]),2)
        self.assertEqual(self.feed(mode="qualified")["items"][0]["gid"],3)
        self.assertEqual(self.feed(mode="creator")["total"],1)
        alerts.mark_open(self.cross,5)
        self.assertEqual(self.feed(mode="unread")["total"],1)
        alerts.manage(self.cross,dict(action="read_all"))
        self.assertEqual(self.feed()["unread"],0)
        self.worker = alerts.AlertWorker(self.cross)
        self.store.save(3,1,"e-hentai.org")
        self.assertEqual(self.check(NOW+15),0)
        self.store.save(3,999,"e-hentai.org")
        self.assertEqual(self.check(NOW+20),0)
        self.assertEqual(self.feed()["total"],2)
        self.assertEqual(self.check(NOW+30,True),0)

    def test_read_and_blacklist_always_filter_without_deleting_history(self):
        self.watch("site=ex&ex_min=50&use_blacklist=0")
        self.check()
        self.store.set_reading_state([1],"ignored",from_catalog=True)
        self.store.set_reading_state([3],"watched",from_catalog=True)
        for k in (1,2,3):
            self.store.save(k,50,"e-hentai.org")
        self.assertEqual(self.check(NOW+1),1)
        self.assertEqual(self.feed()["total"],1)
        self.store.set_tag_blacklist(["artist:blue"])
        self.assertEqual(self.feed()["total"],0)
        self.store.set_tag_blacklist([])
        self.assertEqual(self.feed()["total"],1)
        self.store.set_reading_state([2],"watched",from_catalog=True)
        self.assertEqual(self.feed()["total"],0)

    def test_nh_aliases_and_paused_baseline(self):
        self.native()
        ref = self.watch("site=all&nh_min=10")
        self.assertEqual(self.check(),0)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=10,checked_at=? WHERE id IN (71,72)", (NOW,))
        self.assertEqual(self.check(NOW+10),2)
        self.assertEqual(self.feed(mode="unknown")["items"][0]["gid"],-72)
        self.bind(1,0)
        self.assertEqual(self.check(NOW+20),0)
        self.bind(3,72)
        self.assertEqual(self.feed()["total"],2)
        self.assertEqual(self.check(NOW+30),0)
        alerts.manage(self.cross,dict(action="watch",ref=ref,enabled=False),NOW+40)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=10,checked_at=? WHERE id=73", (NOW,))
        alerts.manage(self.cross,dict(action="watch",ref=ref,enabled=True),NOW+50)
        self.assertEqual(self.check(NOW+55),0)
        self.assertEqual(self.feed()["total"],2)


class ProfileTests(LocalLibrary):
    def read(self, section="recommendations", **params):
        import discovery
        return discovery.read(self.cross,section,{k:[str(v)] for k,v in params.items()})

    def test_creator_site_breakdown_title_language_and_personal_totals(self):
        tag = "artist:blue"
        e = self.read("creator",tag=tag)
        self.assertEqual(e["summary"]["total"],3)
        self.assertEqual(e["summary"]["rating"],4.7)
        self.assertEqual(e["summary"]["distribution"]["ex"],[2,1,0,0,3])
        self.native()
        dual_search.mark(self.cross,[1],"watched",search=True)
        key = self.edit("create",name="读过")["id"]
        self.edit("add",works=[1,-73],folders=[key])
        alerts.manage(self.cross, dict(action="follow", ref="group:circle"))
        profile = self.read("creator",tag=tag)
        s = profile["summary"]
        self.assertEqual((s["total"],s["ex"],s["nh"],s["paired"],s["watched"],s["saved"]),(5,3,3,1,1,2))
        self.assertEqual(profile["languages"]["language:chinese"],4)
        self.assertEqual(self.read("creator",tag=tag,language="language:japanese")["total"],1)
        self.assertEqual(self.read("creator",tag=tag,mode="saved",q="02")["items"][0]["gid"],-73)
        self.assertEqual(self.read("creator",tag=tag,mode="watched")["total"],1)
        self.assertEqual(self.read("creator",tag=tag,mode="nh")["total"],3)
        self.assertEqual(self.read("creator",tag=tag,sort="favorites")["items"][0]["gid"],1)
        self.assertTrue(self.read("creator",tag="group:circle")["follow"]["enabled"])
        self.assertRaises(ValueError,self.read,"creator",tag="language:chinese")

    def test_statistics_merge_restore_and_avoid_double_counting_tags(self):
        self.native()
        dual_search.mark(self.cross,[3],"watched",search=True)
        dual_search.mark(self.cross,[-73],"reading",search=True)
        dual_search.mark(self.cross,[-73],None,opened=True)
        dual_search.mark(self.cross,[3],None,opened=True)
        dual_search.mark(self.cross,[1],"ignored",search=True)
        self.bind(3,73)
        stats = self.read("statistics")
        self.assertEqual(stats["summary"]["opens"],2)
        self.assertEqual(stats["summary"]["opened"],1)
        self.assertEqual(stats["summary"]["week"],1)
        self.assertEqual(stats["states"],{"reading":1,"ignored":1})
        self.assertEqual(stats["tops"]["authors"]["artist:blue"],1)
        self.bind(3,0)
        self.assertEqual(self.read("statistics")["tops"]["authors"]["artist:blue"],2)

    def test_cold_start_similar_feedback_preferences_and_blacklist(self):
        import recommendations
        def act(action, **kwargs):
            return recommendations.feedback(self.cross, dict(action=action,**kwargs))
        self.assertFalse(self.read()["personalized"])
        self.assertEqual(self.read()["total"],3)
        sim = self.read(work=1)
        self.assertEqual({i["gid"] for i in sim["items"]},{2,3})
        self.assertIn("同一作者",sim["items"][0]["reasons"][0])
        self.store.set_reading_state([1],"watched",from_catalog=True)
        alerts.manage(self.cross,dict(action="follow",ref="artist:blue"))
        self.assertIn("你关注的作者",self.read()["items"][0]["reasons"][0])
        act("hide",work=2)
        self.assertEqual([i["gid"] for i in self.read()["items"]],[3])
        act("undo",work=2)
        act("less",work=3)
        self.assertEqual([i["gid"] for i in self.read()["items"]],[2])
        act("settings",settings=dict(skip_watched=False,skip_saved=False,personalized=False))
        self.assertFalse(self.read()["personalized"])
        self.assertEqual(self.read()["total"],2)
        act("reset")
        self.assertTrue(self.read()["personalized"])
        self.assertEqual(self.read()["hidden"],0)
        folder = self.edit("create",name="不再推荐")["id"]
        self.edit("add",folders=[folder],works=[2])
        self.assertEqual([i["gid"] for i in self.read()["items"]],[3])
        self.store.set_tag_blacklist(["artist:blue"])
        self.assertEqual(self.read()["total"],0)
        self.assertEqual(self.read("creator",tag="artist:blue")["total"],0)
        self.assertEqual(self.read("creator",tag="artist:blue",use_blacklist=0)["total"],3)

    def test_cross_recommendations_hidden_growth_and_no_source_leak(self):
        import recommendations
        self.native()
        self.assertEqual(self.read()["total"],5)
        dual_search.mark(self.cross,[-72],"ignored",search=True)
        self.assertEqual(self.read(work=-71)["total"],3)
        recommendations.feedback(self.cross,dict(action="hide",work=-73))
        self.bind(3,73)
        self.assertEqual({i["gid"] for i in self.read()["items"]},{1,2})
        self.store.set_tag_blacklist(["group:circle"])
        self.assertEqual({i["gid"] for i in self.read()["items"]},{2})
        self.store.set_tag_blacklist([])
        with self.store.connection() as db:
            db.execute("INSERT OR REPLACE INTO favorite_history VALUES(?,?,?)",(2,int(time.time())-7*86400,0))
        self.store.save(2,350,"e-hentai.org")
        row = next(i for i in self.read()["items"] if i["gid"]==2)
        self.assertTrue(any("+350" in r for r in row["reasons"]))
        self.assertFalse(any("增长" in r for i in self.read()["items"] if i["gid"]==1 for r in i["reasons"]))


class SafetyAndRecoveryTests(LocalLibrary):
    def test_full_backup_restores_discovery_and_history(self):
        import recommendations
        from maintenance import LibraryMaintenance
        self.native()
        key = self.edit("create",name="离线书架")["id"]
        self.edit("add",folders=[key],works=[1,-73])
        self.watch("site=all&ex_min=120")
        alerts.manage(self.cross,dict(action="follow",ref="group:circle"),NOW)
        recommendations.feedback(self.cross,dict(action="less",work=-72))
        self.check()
        self.store.save(2,150,"e-hentai.org")
        self.assertEqual(self.check(NOW+1),1)
        self.cross.release_reader()
        engine = LibraryMaintenance(self.c.path,self.root)
        backup = engine.backup(include_catalog=True)
        self.edit("delete",id=key)
        alerts.manage(self.cross,dict(action="unfollow",ref="group:circle"))
        recommendations.feedback(self.cross,dict(action="reset"))
        alerts.manage(self.cross,dict(action="read_all"))
        ready = engine.prepare_restore(backup["path"],include_catalog=True)
        engine.restore(ready["id"])
        self.index.refresh()
        self.cross.reload(self.c)
        self.cross.start()
        self.cross.thread.join(10)
        self.assertTrue(self.cross.state["ready"])
        self.assertEqual(self.folders()[0]["total"],2)
        self.assertEqual(self.feed()["unread"],1)
        self.assertEqual(len(self.feed()["rules"]),2)
        self.assertEqual(self.check(NOW+20,True),0)
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT action FROM recommendation_feedback WHERE work=-72").fetchone()[0],"less")
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")

    def test_alert_error_isolated_replacement_and_baseline_cancel(self):
        from unittest.mock import patch
        self.watch("site=ex&ex_min=50")
        self.watch("site=ex&tag=artist:blue","作者")
        match = alerts._matches
        def selective(c,db,q,now):
            if "ex_min" in q:
                raise sqlite3.OperationalError("test only")
            return match(c,db,q,now)
        with patch.object(alerts,"_matches",selective):
            self.assertEqual(self.worker.run(True,NOW)["errors"],1)
        rules = self.feed()["rules"]
        self.assertEqual(sum(bool(r["checked"]) for r in rules),1)
        self.assertEqual(sum(bool(r["error"]) for r in rules),1)
        self.assertEqual(self.check(NOW+1),0)
        self.add_work()
        self.worker.cancel.set()
        self.worker.run(True,NOW+2)
        self.assertEqual(self.feed()["total"],0)
        self.worker.cancel.clear()
        self.assertEqual(self.check(NOW+3),1)
        self.assertEqual(self.feed()["items"][0]["gid"],5)

    def test_all_rules_obey_original_saved_conditions_and_both_blacklists(self):
        self.native()
        self.watch("site=both&tag=artist:blue&nh_min=0&ex_min=1&min_rating=4.8&use_blacklist=0")
        self.check()
        self.store.set_tag_blacklist(["group:circle"])
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=0,checked_at=? WHERE id=71",(NOW,))
        self.assertEqual(self.check(NOW+1),0)
        self.store.set_tag_blacklist([])
        self.assertEqual(self.check(NOW+2),1)
        self.assertEqual(self.feed()["items"][0]["gid"],1)
        self.assertEqual(self.feed()["items"][0]["nid"],71)
        self.store.set_tag_blacklist(["group:circle"])
        self.assertEqual(self.feed()["unread"],0)

    def test_batch_with_late_missing_source_rolls_back(self):
        a,b = (self.edit("create",name=name)["id"] for name in ("保留","目标"))
        self.edit("add",folders=[a],works=[1,2])
        self.assertRaises(ValueError,self.edit,"move",id=a,folders=[b],works=[1,2,3])
        self.assertEqual([r["total"] for r in self.folders()],[2,0])
        self.assertRaises(ValueError,self.edit,"assign",works=[True],folders=[])
        self.assertRaises(ValueError,self.edit,"rename",id=a,name=" \n")
        self.assertRaises(ValueError,self.edit,"import",archive={"format":library.FORMAT,"folders":[],"private":1})
        self.assertEqual(self.c.search({"site":["ex"],"folder":[str(a)],"limit":["1"],"page":["2"]})["page"],2)

    def test_cross_page_folder_and_query_count_coverage(self):
        with closing(sqlite3.connect(self.c.path)) as db,db:
            db.executemany("""INSERT INTO gallery VALUES(?,'abcdef0123','Local','Test','Manga',1,24,'4.8',0,0,0)""",
                           [(i,) for i in range(4,255)])
        key = self.edit("create",name="多页")["id"]
        self.assertEqual(self.edit("add",folders=[key],works=list(range(1,255)))["updated"],254)
        q = {"site":["ex"],"folder":[str(key)],"sort":["rating"],"page":["7"]}
        page = self.c.search(q,part="page")
        coverage = self.c.search(q,part="coverage")
        self.assertEqual((page["total"],len(page["items"])),(254,14))
        self.assertEqual(page["read_version"],coverage["read_version"])
        self.assertEqual(coverage["favorite_coverage"]["known"],3)
        self.edit("remove",id=key,works=[1,42,129,254])
        self.assertEqual(self.c.preview_count(q),{"total":250})
        with self.assertRaises(ValueError):
            self.c.search({**q,"folder":["-1"]})


class LiveDiscovery(unittest.TestCase):
    def test_authenticated_api_automatic_check_and_export(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ",{"EXCATALOG_NO_BACKGROUND_SYNC":"1"}):
            c = example(Path(tmp))
            with app.Server(("127.0.0.1",0),c) as server:
                worker=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.02},daemon=True)
                worker.start()
                base="http://127.0.0.1:"+str(server.server_port)
                def call(path,payload=None,valid=True):
                    params=json.dumps(payload).encode() if payload is not None else None
                    req=Request(base+path,data=params,headers={"Content-Type":"application/json",
                                "X-Catalog-Token":server.action_token if valid else "invalid"})
                    with urlopen(req,timeout=8) as response:
                        return json.load(response)
                def wait_for(condition):
                    limit=time.monotonic()+6
                    while time.monotonic()<limit:
                        if condition():
                            return
                        time.sleep(.03)
                    self.fail("background alert check did not finish")
                try:
                    root="/api/discovery/"
                    for section in ("feedback","export","alerts","folders"):
                        with self.assertRaises(HTTPError) as e:
                            call(root+section,{},False)
                        e.exception.close()
                        self.assertEqual(e.exception.code,403)
                    key=call(root+"folders",dict(action="create",name="离线"))["id"]
                    call(root+"folders",dict(action="add",works=[1,3],folders=[key]))
                    self.assertEqual(call(root+"folders")["folders"][0]["total"],2)
                    self.assertEqual(call(root+"export",{})["folders"],[dict(name="离线",works=[1,3])])
                    call(root+"feedback",dict(action="hide",work=2))
                    self.assertEqual(call(root+"recommendations")["hidden"],1)
                    ref=call("/api/search/library",dict(action="save",name="自动测试",query="site=ex&ex_min=60"))["saved"][0]["id"]
                    call(root+"alerts",dict(action="watch",ref=ref,enabled=True))
                    wait_for(lambda:call(root+"rules")["rules"][0]["checked"])
                    self.assertEqual(call(root+"unread")["unread"],0)
                    c.favorites.save(2,90,"e-hentai.org")
                    server.alerts.due=0
                    wait_for(lambda:call(root+"unread")["unread"]==1)
                    self.assertEqual(call(root+"alerts")["items"][0]["gid"],2)
                    self.assertIn(ref,call("/api/search/library",dict(action="list"))["watches"])
                    self.assertEqual(call(root+"statistics")["summary"]["saved"],2)
                    for page in ("recommendations","creator","following","folders","alerts","statistics","discovery.js","library-tools.js","discovery.css"):
                        with urlopen(base+"/"+page,timeout=5) as response:
                            self.assertGreater(len(response.read()),300)
                finally:
                    server.shutdown()
                    worker.join(5)
