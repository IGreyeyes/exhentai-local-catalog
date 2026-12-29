"""End-to-end checks with a signed loopback feed and two disposable libraries."""
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from subscription import plan
import sync_blocks
import sync_channels
import test_dual_sync


class RouteTests(unittest.TestCase):
    def test_merge_and_cache_change_the_cheapest_continuous_route(self):
        def pkg(base, version, size, digit):
            return dict(channel="nh_matches",base=base,version=version,records=10,
                        bytes=size,sha256=digit*64)
        one, two, three = pkg(3,4,45,"1"),pkg(4,5,60,"2"),pkg(5,6,40,"3")
        full = pkg(0,6,110,"4")
        feed = dict(full=full,deltas=[one,two,three])
        self.assertEqual(plan(feed,3), [full])
        shortcut = pkg(3,5,38,"5")
        direct = pkg(3,6,80,"6")
        feed["jumps"] = [direct,shortcut,pkg(0,6,1,"7"),pkg(2,6,1,"8")]
        self.assertEqual(plan(feed,3), [shortcut,three])
        self.assertEqual(plan(feed,4), [two,three])
        self.assertEqual(plan(feed,6), [])
        self.assertEqual(plan(feed,0), [full])
        self.assertRaises(ValueError, plan,feed,7)
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            def cached(item, size):
                (cache/(item["sha256"]+".part")).write_bytes(b"x"*size)
            cached(direct,50)
            self.assertEqual(plan(feed,3,cache), [direct])
            cached(full,109)
            self.assertEqual(plan(feed,3,cache), [full])
            cached(full,111)
            cached(one,45)
            cached(two,60)
            cached(three,35)
            self.assertEqual(plan(feed,3,cache), [one,two,three])
        feed.update(deltas=[one,three],jumps=[])
        self.assertEqual(plan(feed,3), [full])

    def test_fields_are_validated_and_partial_changes_compose(self):
        before = [123,0,"English","日本語",24,"english","a","c","{}",None,0,None]
        edits = [[123,1,"New"],[123,128,17],[123,5,"Last",40],[123,128,18]]
        final = sync_channels._compose(iter(edits))
        self.assertEqual(sync_channels._fill_fields(before,final),
                         [123,0,"Last","日本語",40,"english","a","c","{}",17,0,None])
        self.assertEqual(sync_channels._compose(iter([before,*edits,[123,0]])), [123,0])
        self.assertEqual(sync_channels._compose(iter([[123,0],before,[123,16,"b"]]))[6],"b")
        for invalid in ([1,-1], [1,1024,0], [1,3,"x"], [1,1,2], [1,128,0],
                        [1,64,"[]"], [1,512,"/other/path"], [1,True,"x"]):
            self.assertFalse(sync_channels._valid_patch(invalid), invalid)


class OptimizedSyncTests(unittest.TestCase):
    setUp = test_dual_sync.DualFeedTests.setUp
    publish = test_dual_sync.DualFeedTests.publish
    run_sync = test_dual_sync.DualFeedTests.run_sync

    @property
    def feed(self):
        return self.publisher.data["channels"]["nh_catalog"]

    def plan_catalog(self):
        return self.run_sync("ready","check")["remote"]["channels"]["nh_catalog"]

    def test_changed_fields_only_hash_failure_and_local_api_priority(self):
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db,db:
            db.execute("UPDATE nh_details SET updated_at=9,status='active',english='Local' WHERE id=140")
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE works SET pages=99,artist='new' WHERE id BETWEEN 110 AND 180")
            db.execute("UPDATE nh_details SET english='From feed',tags=? WHERE id IN (139,140)",
                       (json.dumps({"tag":["tag 1"]}),))
            db.execute("INSERT INTO nh_covers VALUES(151,'/galleries/234/thumb.jpg')")
            db.execute("INSERT INTO works VALUES(1550,'New title','',35,'test','','','')")
            db.execute("DELETE FROM works WHERE id=105")
        self.publish()
        patch_meta = self.feed["deltas"][-1]["fields"]
        info = self.plan_catalog()
        self.assertTrue(info["fields"])
        self.assertGreater(info["saved"],0)
        f = self.publisher.root/patch_meta["sha256"]
        changes = {r[0]:r for r in sync_channels.read(f,"nh_catalog",fields=True)}
        self.assertEqual(changes[105],[105,0])
        self.assertEqual(changes[111],[111,20,99,"new"])
        self.assertEqual(len(changes[1550]),12)
        self.assertEqual(changes[151][1],532)
        previous = self.client.extra.copy()
        data=f.read_bytes()
        f.write_bytes(b"-"*len(data))
        self.assertIn("SHA256", self.run_sync("error")["message"])
        self.assertEqual(self.client.extra,previous)
        f.write_bytes(data)
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT pages,artist FROM works WHERE id=111").fetchone(), (99,"new"))
            self.assertEqual(db.execute("SELECT english FROM nh_details WHERE id=140").fetchone()[0], "Local")
            self.assertEqual(db.execute("SELECT english FROM nh_details WHERE id=139").fetchone()[0], "From feed")
            self.assertTrue(db.execute("SELECT path FROM nh_covers WHERE id=151").fetchone()[0].endswith("234/thumb.jpg"))
            self.assertEqual(db.execute("SELECT status FROM nh_details WHERE id=105").fetchone()[0],"unavailable")
            self.assertEqual(db.execute("SELECT pages FROM works WHERE id=1550").fetchone()[0],35)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")

    def test_three_versions_one_catalog_patch_and_no_lost_measurements(self):
        self.run_sync()
        for step in range(1,4):
            with closing(sqlite3.connect(self.index.path)) as db,db:
                db.execute("UPDATE works SET pages=? WHERE id BETWEEN 100 AND 199",(step+40,))
                db.execute("UPDATE nh_details SET favorites=?,checked_at=? WHERE id=115",
                           (step+900,self.stamp+step))
                if step==1:
                    db.execute("UPDATE nh_details SET uploaded=987654321 WHERE id=71")
                if step==2:
                    db.execute("UPDATE nh_details SET english='new' WHERE id=71")
            self.publish()
        part = self.plan_catalog()
        self.assertTrue(part["merged"],part)
        self.assertEqual(part["parts"],1)
        self.assertLess(part["size"],sum(sync_channels.preferred(d)["bytes"] for d in self.feed["deltas"]))
        self.assertEqual(self.run_sync()["components"]["nh_catalog"]["version"],4)
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM works WHERE pages=43").fetchone()[0],100)
            self.assertEqual(db.execute("SELECT uploaded,english FROM nh_details WHERE id=71").fetchone(),(987654321,"new"))
            self.assertEqual(db.execute("SELECT amount FROM favorite_history WHERE id=115 AND stamp>? ORDER BY stamp",
                                        (self.stamp,)).fetchall(),[(901,),(902,),(903,)])
        with patch.object(self.client,"_fetch",side_effect=AssertionError("redownload")):
            self.run_sync("current")

    def legacy_date_repair(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=NULL")
        self.publish()
        self.run_sync()
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=1400000000+id")
        self.publish()
        # The pre-v1.8.8 manifest has no alternate encodings or retained old full file.
        feed=self.feed
        feed.pop("blocks")
        feed.pop("jumps")
        for d in feed["deltas"]:
            d.pop("fields",None)
            d.pop("compact",None)
        self.publisher._clean()
        self.assertEqual(self.plan_catalog()["mode"],"full")
        self.publisher.start("publish")
        self.publisher.worker.join(10)
        self.assertIn("补发",self.publisher.message)
        self.assertEqual(self.feed["full"],feed["full"])
        self.assertEqual(self.feed["deltas"],feed["deltas"])

    def test_rebuild_existing_feed_downloads_only_dates_without_old_snapshot(self):
        self.legacy_date_repair()
        with closing(sqlite3.connect(self.local.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=111 WHERE id=71")
        with patch.object(self.client,"_fetch",side_effect=AssertionError("check downloaded data")):
            part = self.plan_catalog()
        self.assertTrue(part["dates_only"],part)
        self.assertLess(part["size"],part["full_size"])
        with patch.object(self.client,"_fetch",wraps=self.client._fetch) as fetch:
            status = self.run_sync()
        self.assertEqual(len(fetch.call_args_list),1)
        self.assertEqual(fetch.call_args.args[1]["column"],sync_blocks.DATE)
        self.assertEqual(status["summary"]["repaired"],1002)
        self.client.reload()
        self.assertEqual(self.client.status()["summary"]["saved"],part["saved"])
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT uploaded FROM nh_details WHERE id=71").fetchone()[0],111)
            self.assertEqual(db.execute("SELECT uploaded FROM nh_details WHERE id=101").fetchone()[0],1400000101)
        self.run_sync("current")

    def test_mixed_blocks_with_new_ids_withdrawals_and_unchanged_ranges(self):
        self.run_sync()
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE works SET pages=55 WHERE id=180")
            db.execute("DELETE FROM works WHERE id=860")
            db.execute("INSERT INTO works VALUES(88000,'new','',23,'','','','')")
            db.execute("UPDATE nh_details SET favorites=235,checked_at=? WHERE id=601",(self.stamp+3,))
        with patch.object(sync_blocks,"SPAN",2048):
            self.publish()
        self.feed["deltas"]=[]
        self.feed["jumps"]=[]
        # A full replacement is cheaper if the range itself contains every work.
        with patch.object(sync_blocks,"SPAN",256):
            with closing(sqlite3.connect(self.index.path)) as db,db:
                db.execute("DELETE FROM works WHERE id=88000")
                db.execute("INSERT INTO works VALUES(1800,'new','',23,'','','','')")
            self.publish()
        self.feed["deltas"]=[]
        self.feed["jumps"]=[]
        status=self.run_sync("ready","check")["remote"]
        self.assertEqual(status["download_mode"],"mixed",status["channels"])
        self.assertEqual(status["channels"]["nh_catalog"]["mode"],"blocks")
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT pages FROM works WHERE id=180").fetchone()[0],55)
            self.assertEqual(db.execute("SELECT status FROM nh_details WHERE id=860").fetchone()[0],"unavailable")
            self.assertEqual(db.execute("SELECT status FROM nh_details WHERE id=601").fetchone()[0],"synced")
            self.assertEqual(db.execute("SELECT english FROM nh_details WHERE id=1800").fetchone()[0],"new")

    def test_local_mutation_after_check_rolls_back_the_entire_merge(self):
        self.legacy_date_repair()
        before = self.client.extra.copy()
        original = self.client._fetch
        def mutate(*args):
            original(*args)
            with closing(sqlite3.connect(self.local.path)) as db,db:
                db.execute("UPDATE nh_details SET english='changed' WHERE id=179")
        with patch.object(self.client,"_fetch",side_effect=mutate):
            self.assertIn("重新检查",self.run_sync("error")["message"])
        self.assertEqual(self.client.extra,before)
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM nh_details WHERE uploaded IS NOT NULL").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT english FROM nh_details WHERE id=179").fetchone()[0],"changed")
        self.run_sync()

    def test_identical_bodies_are_downloaded_once_and_replayed_in_order(self):
        self.run_sync()
        for pages in (80, 40, 80):
            with closing(sqlite3.connect(self.index.path)) as db,db:
                db.execute("UPDATE works SET pages=? WHERE id BETWEEN 101 AND 190", (pages,))
            self.publish()
        self.feed["jumps"]=[]
        a,b,c = [sync_channels.preferred(d) for d in self.feed["deltas"]]
        self.assertEqual(a["sha256"],c["sha256"])
        info = self.plan_catalog()
        self.assertEqual((info["size"],info["parts"]),(a["bytes"]+b["bytes"],2))
        with patch.object(self.client,"_fetch",wraps=self.client._fetch) as fetch:
            done = self.run_sync()
        self.assertEqual(fetch.call_count,2)
        self.assertEqual(done["summary"]["updated"],270)
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM works WHERE pages=80").fetchone()[0],90)

    def test_automatic_pairs_merge_reassignments_and_removals(self):
        with closing(sqlite3.connect(self.cross.path)) as db,db:
            db.executemany("INSERT INTO pairs VALUES(?,?,'自动匹配','[]',?)",
                           [(i,i+1,f"{i:032x}") for i in range(100,900)])
        self.publish()
        self.run_sync()
        for step in range(1,4):
            with closing(sqlite3.connect(self.cross.path)) as db,db:
                db.execute("UPDATE pairs SET nid=gid+? WHERE gid BETWEEN 100 AND 210",(step*10,))
                if step==3:
                    db.execute("DELETE FROM pairs WHERE gid=170")
            self.publish()
        plan=self.run_sync("ready","check")["remote"]["channels"]["nh_matches"]
        self.assertTrue(plan["merged"])
        self.assertEqual(plan["parts"],1)
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT nid FROM feed_pairs WHERE gid=101").fetchone()[0],131)
            self.assertIsNone(db.execute("SELECT nid FROM feed_pairs WHERE gid=170").fetchone())

    def test_added_then_withdrawn_catalog_work_keeps_the_ordered_updates(self):
        self.run_sync()
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("INSERT INTO works VALUES(2222,'Short lived','',17,'','','','')")
        self.publish()
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("DELETE FROM works WHERE id=2222")
        self.publish()
        self.assertFalse(self.plan_catalog()["merged"])
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT english,status FROM nh_details WHERE id=2222").fetchone(),
                             ("Short lived","unavailable"))
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("INSERT INTO works VALUES(2222,'Restored','',20,'','','','')")
        self.publish()
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT english,status FROM nh_details WHERE id=2222").fetchone(),
                             ("Restored","synced"))

    def test_identical_local_groups_advance_only_after_confirmation(self):
        self.legacy_date_repair()
        with closing(sqlite3.connect(self.local.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=1400000000+id")
        previous=self.client.extra.copy()
        info=self.plan_catalog()
        self.assertEqual((info["mode"],info["size"]),("blocks",0))
        self.assertEqual(previous,self.client.extra)
        with patch.object(self.client,"_fetch",side_effect=AssertionError("unnecessary data transfer")):
            self.assertEqual(self.run_sync()["summary"]["size"],0)
        self.assertEqual(self.client.extra["nh_catalog"]["version"],self.feed["full"]["version"])
        self.run_sync("current")

    def test_block_quota_resumes_after_restart_and_respects_disabled_sharing(self):
        self.legacy_date_repair()
        part = self.plan_catalog()
        self.assertTrue(part["dates_only"])
        downloads=self.publisher.downloads
        downloads.month=self.config["budget"]*10**9-37
        result=self.run_sync("error")
        self.assertTrue(result["resumable"])
        self.assertEqual(result["cache_bytes"],37)
        self.client.trigger("resume_later")
        self.client.reload()
        self.assertEqual(self.client.status()["phase"],"limited")
        downloads.month=0
        with patch.object(self.client,"_open",wraps=self.client._open) as opened:
            self.run_sync()
        self.assertTrue(any(c.args[1:]==(37,) for c in opened.call_args_list))
        self.assertEqual(downloads.month,part["size"]-37)
        self.publisher.configure(dict(self.config,share_nh=False))
        sha=self.feed["blocks"]["ranges"][0]["groups"][2]["sha256"]
        self.assertNotIn(sha.encode(),self.publisher.manifest())
        with self.assertRaises(HTTPError) as e:
            self.client._open(self.base+"/packs/"+sha)
        e.exception.close()
        self.assertEqual(e.exception.code,404)

    def test_block_integrity_failures_do_not_commit_and_change_of_origin_gets_full(self):
        self.legacy_date_repair()
        old=self.client.extra.copy()
        group=self.feed["blocks"]["ranges"][0]["groups"][sync_blocks.DATE]
        path=self.publisher.root/group["sha256"]
        content=path.read_bytes()
        path.write_bytes(b"-"*len(content))
        self.assertIn("SHA256",self.run_sync("error")["message"])
        self.assertEqual(old,self.client.extra)
        path.write_bytes(content)
        plain=group["plain"]
        group["plain"]="1"*64
        self.assertIn("重新检查",self.run_sync("error")["message"])
        self.assertEqual(old,self.client.extra)
        group["plain"]=plain
        self.client.extra["nh_catalog"]=dict(old["nh_catalog"],source="different")
        self.assertEqual(self.plan_catalog()["mode"],"full")
        self.client.reload()
        self.run_sync()

    def test_refresh_failure_does_not_report_a_committed_merge_as_rolled_back(self):
        with patch.object(self.local,"on_change",side_effect=OSError("after commit")):
            state=self.run_sync()
        self.assertIn("已保存",state["message"])
        self.assertIn("刷新目录未完成",state["message"])
        self.client.reload()
        self.assertEqual(self.client.status()["summary"]["added"],1003)
        self.run_sync("current")

    def test_deleted_baseline_record_offers_clean_retry_without_advancing(self):
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db,db:
            db.execute("DELETE FROM works WHERE id=101")
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE works SET pages=800 WHERE id BETWEEN 100 AND 125")
        self.publish()
        self.assertTrue(self.plan_catalog()["fields"])
        self.assertIn("完整目录",self.run_sync("error")["message"])
        self.assertEqual(self.client.extra["nh_catalog"]["version"],1)
        self.assertEqual(self.plan_catalog()["reason"],"reset")
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT pages FROM works WHERE id=101").fetchone()[0],800)
