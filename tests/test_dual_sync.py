"""Signed feed and local subscription checks with two temporary libraries."""
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
import json
import sqlite3
import tempfile
import threading
import time
import unittest

from nacl.signing import SigningKey

from cross_catalog import CrossIndex, manual_links
from nh_catalog import NHIndex, bind
from nh_collector import NHCollector, new_job, read_state
from subscription import DEFAULTS, Subscription
from sync_publisher import Publisher
from sync_pack import verify
import sync_channels
from test_nh_catalog import dated_source, example, mock_source
from test_nh_collector import page, row, tag_list


class DualFeedTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        a,b=root/"sender",root/"receiver"
        a.mkdir()
        b.mkdir()
        self.sender=example(a)
        self.recipient=example(b)
        self.index=NHIndex(a/"data",None)
        self.local=NHIndex(b/"data",None)
        self.addCleanup(self.index.close)
        self.addCleanup(self.local.close)
        self.index._fetch=mock_source
        self.index.start()
        self.index.thread.join(8)
        self.stamp=int(time.time())
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=0,checked_at=? WHERE id=71",(self.stamp-2,))
            db.execute("UPDATE nh_details SET favorites=22,checked_at=? WHERE id=71",(self.stamp,))
            db.executemany("INSERT INTO works VALUES(?,?,?,?,'english','test','','')",
                           [(n,f"Port {n}",f"港口 {n}",30+n%5) for n in range(100,1100)])
            db.execute("""INSERT INTO nh_details SELECT id,title,jp,'{}',?,id%87,?,?,'active'
                FROM works WHERE id>=100""",(self.stamp-86400,self.stamp,self.stamp))
            db.execute("INSERT INTO nh_covers VALUES(71,'/galleries/105/thumb.webp')")
            db.execute("UPDATE info SET total=(SELECT count(*) FROM works)")
            db.execute("INSERT INTO nh_state VALUES('private',?)",(json.dumps("mock-private-value"),))
        self.index.refresh()
        bind(self.sender,dict(gid=2,id=72))
        self.cross=CrossIndex(self.sender,self.index)
        self.addCleanup(self.cross.close)
        self.cross.start()
        self.cross.thread.join(15)
        self.assertTrue(self.cross.state["ready"])
        self.publisher=Publisher(root/"feed",lambda:self.sender.favorites,SigningKey.generate(),cross=self.cross)
        self.addCleanup(self.publisher.close)
        self.config=dict(self.publisher.status()["config"],share_nh=True,share_history=True,
                         automatic=False,checks=100,speed=20000,mbps=100)
        self.publisher.configure(self.config)
        self.publish()
        self.client=Subscription(lambda:self.recipient.favorites,threading.RLock(),lambda:False,start=False,index=self.local)
        self.addCleanup(self.client.close)
        self.base="http://127.0.0.1:"+str(self.publisher.downloads.http.server_port)
        self.options=dict(DEFAULTS,endpoint=self.base+"#"+self.publisher.status()["public_key"],nh_enabled=True)
        self.client.configure(self.options)

    def publish(self):
        self.publisher.start("publish")
        self.publisher.worker.join(30)
        self.assertIn("已发布",self.publisher.message)
        self.config["enabled"]=True
        self.publisher.configure(self.config)

    def run_sync(self,phase="done",action="now"):
        self.client.trigger(action)
        self.client.thread.join(25)
        state=self.client.status()
        self.assertEqual(state["phase"],phase,state["message"])
        return state

    def package(self,name):
        return self.publisher.root/self.publisher.data["channels"][name]["full"]["sha256"]

    def test_history_can_commit_tags_and_page_while_auto_publisher_packs(self):
        # Keep the publisher inside the former long read transaction until the
        # collector has committed. Only the next release should see this page.
        worker = NHCollector(self.index)
        self.addCleanup(worker.close)
        worker.configure(dict(interval=5, batch=50))
        job = new_job("history", 2303, 0, False)
        job.update(phase="paused", completed=2302, pages=2303)
        worker._persist(job=job)
        packing, release = threading.Event(), threading.Event()
        write = sync_channels.write

        def hold(path, name, rows, progress):
            result = write(path, name, rows, progress)
            if name == "nh_catalog":
                packing.set()
                release.wait(12)
            return result

        def fetch(path, *_):
            worker.last_request = 0
            if path.startswith("tags/"):
                return tag_list([89177])
            self.publisher.start("auto")
            if not packing.wait(6):
                raise RuntimeError("publisher did not start")
            return page(row(98100, 15, tag_ids=[89177]), pages=2303)

        previous = {name:self.package(name) for name in sync_channels.LABELS}
        with (patch.object(sync_channels, "write", hold), patch("nh_api.fetch", side_effect=fetch) as api,
              patch("nh_collector.DB_WAIT_LIMIT", 1)):
            try:
                worker.start()
                self.assertTrue(packing.wait(7), self.publisher.message)
                worker.thread.join(4)
                self.assertTrue(self.publisher.running)
                state = worker.status()["job"]
                self.assertEqual((state["phase"], state["completed"]), ("completed", 2303), state)
                self.assertEqual([call.args[0] for call in api.call_args_list],
                                 ["galleries?page=2303&per_page=100", "tags/ids?ids=89177"])
                with closing(sqlite3.connect(self.index.path)) as db:
                    self.assertEqual(read_state(db)["job"]["next_page"], 2304)
                    self.assertEqual(db.execute("SELECT count(*) FROM nh_tags WHERE id=89177").fetchone()[0], 1)
                    self.assertEqual(db.execute("SELECT amount FROM favorite_history WHERE id=98100").fetchall(), [(15,)])
            finally:
                release.set()
                self.publisher.worker.join(6)
        self.assertTrue(self.publisher.data["last_auto"], self.publisher.message)
        self.assertEqual(previous, {name:self.package(name) for name in previous})
        self.cross.start()
        self.cross.thread.join(10)
        self.publish()
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT favorites FROM nh_details WHERE id=98100").fetchone(), (15,))
            self.assertEqual(db.execute("SELECT amount FROM favorite_history WHERE id=98100").fetchall(), [(15,)])

    def test_preview_and_publication_read_private_snapshot_including_wal(self):
        original = self.publisher.manifest()
        paths = []
        source = sync_channels.source_rows

        def inspect(db, name, now):
            if name == "nh_counts":
                paths.append(Path(next(r[2] for r in db.execute("PRAGMA database_list") if r[1]=="nh")))
            yield from source(db, name, now)

        with closing(sqlite3.connect(self.index.path)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            with live:
                live.execute("UPDATE nh_details SET favorites=0,checked_at=? WHERE id=72", (self.stamp,))
            self.assertTrue(Path(str(self.index.path)+"-wal").stat().st_size)
            with patch.object(sync_channels, "source_rows", inspect):
                self.publisher.start("preview")
                self.publisher.worker.join(6)
                self.assertEqual(self.publisher.manifest(), original)
                self.assertEqual(self.publisher.preview["channels"]["nh_counts"]["records"], 1)
                self.assertEqual(self.publisher.status()["message"], "已刷新待发布统计。")
                self.publish()
            self.assertEqual(live.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertIsNone(self.publisher.status()["preview"])
        self.assertEqual(len(set(paths)), 2)
        for path in paths:
            self.assertNotEqual(path, self.index.path)
            self.assertFalse(path.is_relative_to(self.publisher.root))
            self.assertFalse(path.parent.exists())
        self.assertIn([72, 0, 0, self.stamp], list(sync_channels.read(self.package("nh_counts"), "nh_counts")))

    def test_writer_between_snapshot_steps_commits_and_channels_agree(self):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("CREATE TABLE padding AS SELECT zeroblob(5*1024*1024)")
        writes = []
        progress = self.publisher._progress

        def during_copy(n):
            progress(n)
            if "创建 N 站发布快照" in self.publisher.message and not writes:
                with closing(sqlite3.connect(self.index.path, timeout=0)) as db, db:
                    db.execute("UPDATE nh_details SET favorites=811, checked_at=? WHERE id=72", (self.stamp,))
                writes.append(72)

        with patch.object(self.publisher, "_progress", during_copy):
            self.publish()
        self.assertEqual(writes, [72])
        self.assertIn([72, 0, 811, self.stamp], list(sync_channels.read(self.package("nh_counts"), "nh_counts")))
        self.assertIn([72, self.stamp, 811], list(sync_channels.read(self.package("nh_history"), "nh_history")))

    def test_repeated_writes_cannot_starve_snapshot_or_hold_collector_on_timeout(self):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("CREATE TABLE padding AS SELECT zeroblob(8*1024*1024)")
        progress = self.publisher._progress
        for limit in (0, sync_channels.SNAPSHOT_READ_LIMIT):
            before = self.publisher.manifest()
            writes, messages = [], []

            def change_twice(n):
                progress(n)
                message = self.publisher.message
                if "快照" in message:
                    messages.append(message)
                    if len(writes) < 2:
                        value = 500 + limit + len(writes)
                        with closing(sqlite3.connect(self.index.path, timeout=0)) as db, db:
                            db.execute("UPDATE nh_details SET favorites=?,checked_at=? WHERE id=72",
                                       (value, self.stamp + value))
                        writes.append(value)

            with (patch.object(sync_channels, "SNAPSHOT_READ_LIMIT", limit),
                  patch.object(self.publisher, "_progress", change_twice)):
                self.publisher.start("publish")
                self.publisher.worker.join(6)
            self.assertEqual(len(writes), 2)
            self.assertTrue(any("采集写入可能短暂等待" in m for m in messages))
            self.assertFalse(self.publisher.running)
            if not limit:
                self.assertIn("快照超时", self.publisher.message)
                self.assertEqual(self.publisher.manifest(), before)
            else:
                self.assertIn("已发布", self.publisher.message)
                value = writes[-1]
                self.assertIn([72, 0, value, self.stamp + value],
                              list(sync_channels.read(self.package("nh_counts"), "nh_counts")))
            with closing(sqlite3.connect(self.index.path, timeout=0)) as writer, writer:
                writer.execute("BEGIN EXCLUSIVE")
            self.assertFalse(list(self.index.path.parent.glob(".nh-publish-*")))

    def test_snapshot_failure_or_interruption_preserves_feed_and_removes_temporary_files(self):
        original = self.publisher.manifest()
        self.sender.favorites.save(15, 25, "exhentai.org")

        def check(mode, reason):
            self.publisher.start(mode)
            self.publisher.worker.join(6)
            status = self.publisher.status()
            self.assertFalse(status["running"])
            self.assertIn(reason, status["message"])
            self.assertNotIn("mock-private", status["message"])
            self.assertIsNone(status["preview"])
            self.assertEqual(self.publisher.manifest(), original)
            self.assertFalse(self.publisher.data["last_auto"])
            self.assertFalse(list(self.index.path.parent.glob(".nh-publish-*")))
            self.assertFalse(list(self.publisher.root.glob("*.tmp")))

        with patch("sync_channels.shutil.disk_usage") as disk:
            disk.return_value.free = 0
            check("auto", "空间不足")
        with patch("sync_channels.tempfile.TemporaryDirectory", side_effect=PermissionError("mock-private")):
            check("preview", "权限")
        with closing(sqlite3.connect(self.index.path)) as writer, patch.object(sync_channels, "SNAPSHOT_TIMEOUT", 0.3):
            writer.execute("BEGIN EXCLUSIVE")
            check("publish", "快照超时")
        with patch.object(sync_channels, "write", side_effect=sqlite3.OperationalError("mock-private")):
            check("preview", "统计未完成")
        with patch.object(self.publisher, "busy", side_effect=lambda: "快照" in self.publisher.message):
            check("auto", "维护")
        self.run_sync()
        self.publish()
        self.assertNotEqual(self.publisher.manifest(), original)

    def test_pending_index_can_progress_during_publication(self):
        self.cross.request()
        self.sender.favorites.save(15, 25, "exhentai.org")
        self.publish()
        self.assertFalse(self.cross.requested)
        self.assertTrue(self.cross.state["ready"])
        self.assertEqual(self.publisher.data["runs"][0]["parts"]["ex"]["records"], 1)
        self.cross.request()
        before = self.publisher.manifest()
        with patch("sync_publisher.INDEX_WAIT", 0):
            self.publisher.start("auto")
            self.publisher.worker.join(5)
        self.assertIn("索引超时",self.publisher.message)
        self.assertEqual(self.publisher.manifest(),before)

    def test_ex_history_only_does_not_touch_native_catalog(self):
        self.publisher.configure(dict(self.config, share_nh=False))
        with patch.object(sync_channels, "_nh_snapshot") as snapshot:
            self.publisher.start("preview")
            self.publisher.worker.join(6)
            self.assertIn("已刷新", self.publisher.message)
            snapshot.assert_not_called()

    def test_private_tracking_signed_daily_publication_and_repeated_sync(self):
        import daily_rank
        import insights
        end = daily_rank.cutoff(self.stamp)
        # Simulate a new day. Earlier releases must remain available after rollover.
        with self.sender.favorites.connection() as db:
            db.execute("DELETE FROM rank_days WHERE site='nh'")
            db.execute("DELETE FROM rank_entries WHERE site='nh'")
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.executemany("INSERT OR REPLACE INTO favorite_history VALUES(?,?,?)",
                           [(71,end-86400,0),(71,end,190),(71,end+5,250)])
            db.execute("INSERT OR REPLACE INTO nh_state VALUES('tracking','[71]')")
        self.publish()
        rows = list(sync_channels.read(self.package("nh_daily"),"nh_daily"))
        self.assertEqual(rows[-1],[end,0,1,1,end,[[71,end,190,end-86400,0]]])
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertNotIn("tracking",read_state(db))
        cross = self.recipient.cross = CrossIndex(self.recipient,self.local)
        self.addCleanup(cross.close)
        cross.start()
        cross.thread.join(10)
        self.assertTrue(cross.state["ready"])
        rank = insights.ranking(cross,dict(site=["nh"],board=["daily"]),end+18*3600)
        self.assertEqual(rank["settlement"]["origin"],"subscription")
        self.assertEqual(rank["items"][0]["rank"]["score"],190)
        self.assertEqual(rank["items"][0]["nh_favorites"],190)
        self.assertEqual(insights.trend(cross,dict(nid=["71"]),end+18*3600)["ranks"]["nh"][-1]["count"],1)
        self.run_sync("current")
        self.publisher.configure(dict(self.config,share_history=False))
        names = json.loads(self.publisher.manifest())["manifest"]["channels"]
        self.assertFalse(set(names) & {"nh_daily","ex_daily","nh_history","ex_history"})

    def test_private_discovery_stays_local_and_signed_changes_trigger_alerts(self):
        import discovery
        import discovery_alerts as alerts
        import personal_library
        import recommendations
        import search_library
        from sync_pack import public_rows
        self.sender.cross = self.cross
        with self.sender.favorites.connection() as db:
            before = list(public_rows(db))
        folder = personal_library.change(self.cross,dict(action="create",name="private-folder"))["id"]
        personal_library.change(self.cross,dict(action="add",folders=[folder],works=[1,2]))
        alerts.manage(self.cross,dict(action="follow",ref="artist:blue"))
        recommendations.feedback(self.cross,dict(action="less",work=3))
        with self.sender.favorites.connection() as db:
            self.assertEqual(list(public_rows(db)),before)
        channels = {name:self.package(name) for name in sync_channels.LABELS}
        self.run_sync()
        cross = self.recipient.cross = CrossIndex(self.recipient,self.local)
        self.addCleanup(cross.close)
        cross.start()
        cross.thread.join(10)
        self.assertTrue(cross.state["ready"])
        self.assertFalse(discovery.read(cross,"rules",{})["rules"])
        self.assertFalse(discovery.read(cross,"folders",{})["folders"])
        self.assertFalse(discovery.read(cross,"recommendations",{})["hidden"])
        saved = search_library.manage(self.recipient,dict(action="save",query="site=nh&nh_min=900",name="新达标"))
        alerts.manage(cross,dict(action="watch",ref=saved["saved"][0]["id"],enabled=True))
        worker = alerts.AlertWorker(cross)
        self.assertEqual(worker.run()["added"],0)
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=987,checked_at=? WHERE id=151",(self.stamp+1,))
        self.publish()
        for name in ("nh_catalog","nh_matches","ex_history"):
            self.assertEqual(channels[name],self.package(name))
        self.run_sync()
        self.assertEqual(worker.run()["added"],1)
        self.assertEqual(discovery.read(cross,"alerts",{})["items"][0]["nid"],151)
        self.assertEqual(worker.run(True)["added"],0)

    def test_signed_channels_are_public_only_and_old_clients_keep_format(self):
        info=verify(json.loads(self.publisher.manifest()),self.publisher.status()["public_key"])
        self.assertEqual(info["format"],1)
        self.assertEqual(set(info["channels"]),set(sync_channels.LABELS))
        self.assertEqual(info["full"]["version"],1)
        pairs=list(sync_channels.read(self.package("nh_matches"),"nh_matches"))
        self.assertEqual([r[:3] for r in pairs],[[1,0,71]])
        for name in sync_channels.LABELS:
            for row in sync_channels.read(self.package(name),name):
                for private in ("mock-private-value","watched","nh_link:","collector_id","api_key","state_updated_at"):
                    self.assertNotIn(private,str(row))
        self.assertRaises(ValueError,list,sync_channels.read(self.package("nh_counts"),"nh_history"))
        self.assertEqual(self.run_sync("ready","check")["remote"]["channels"]["nh_catalog"]["records"],1003)
        self.assertFalse(self.local.path.exists())
        self.run_sync()
        self.assertEqual(self.local.info["total"],1003)
        self.assertEqual(self.local.info["known"],1001)
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM favorite_history WHERE id=71").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT favorites FROM nh_details WHERE id=72").fetchone()[0],None)
            self.assertTrue(db.execute("SELECT path FROM nh_covers WHERE id=71").fetchone()[0].endswith("105/thumb.webp"))
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
        self.run_sync("current")

    def test_date_repair_delivers_signed_delta_without_overwriting_local_timestamps(self):
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db, db:
            db.execute("UPDATE nh_details SET uploaded=456 WHERE id=71")
            db.execute("UPDATE nh_details SET updated_at=123,status='active',english='My copy' WHERE id=72")
        self.index._fetch=dated_source
        self.index.start(dates_only=True)
        self.index.thread.join(8)
        self.assertEqual(self.index.status()["repaired"],3)
        self.cross.tick()
        self.cross.thread.join(8)
        self.assertTrue(self.cross.state["ready"])
        self.publish()
        changes=self.run_sync("ready","check")["remote"]["channels"]
        self.assertTrue(changes["nh_catalog"]["delta"])
        self.assertTrue(changes["nh_catalog"]["compact"])
        self.assertEqual(changes["nh_counts"]["size"],0)
        normal = self.publisher.data["channels"]["nh_catalog"]["deltas"][-1]
        small = normal["compact"]
        self.assertLess(small["bytes"], normal["bytes"])
        self.assertEqual(changes["nh_catalog"]["size"],small["bytes"])
        self.assertTrue(all(len(row)==12 for row in sync_channels.read(self.publisher.root/normal["sha256"], "nh_catalog")))
        self.assertEqual(self.run_sync()["summary"]["repaired"],2)
        self.assertEqual(self.client.status()["summary"]["added"],0)
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT uploaded FROM nh_details WHERE id<100 ORDER BY id").fetchall(),
                             [(456,), (1456801030,), (1456801030,)])
            self.assertEqual(db.execute("SELECT english FROM nh_details WHERE id=72").fetchone()[0],"My copy")
            self.assertEqual(db.execute("SELECT count(*) FROM favorite_history WHERE id=71").fetchone()[0],2)

    def test_old_monthly_format_after_sync_rebuild_is_optional_and_preserves_next_delta(self):
        self.local._fetch=mock_source
        self.local.start()
        self.local.thread.join(8)
        self.run_sync()
        def snapshot():
            with closing(sqlite3.connect(self.local.path)) as db:
                return {name:sorted(db.execute("SELECT * FROM "+name))
                        for name in ("works","nh_details","nh_covers","nh_state","feed_pairs",
                                     "feed_only","favorite_history","nh_waiting_items")}
        with closing(sqlite3.connect(self.local.path)) as db,db:
            db.execute("PRAGMA user_version=0")
            db.execute("INSERT INTO nh_waiting_items VALUES('pending',1,71)")
            db.execute("UPDATE nh_details SET status='unavailable' WHERE id=102")
        self.local.refresh()
        before=snapshot()
        self.assertTrue(self.local.info["catalog_synced_at"])
        self.assertTrue(self.local.info["counts_synced_at"])
        with patch.object(self.local,"_fetch",side_effect=mock_source) as fetch:
            self.local.start(check_only=True)
            self.local.thread.join(5)
            plan=self.local.status()["archive_plan"]
            self.assertEqual((plan["kind"],plan["download_count"],plan["added"],plan["changed"]),
                             ("rebuild",2,[],[]))
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(before,snapshot())
            self.local.start(plan_id=plan["id"])
            self.local.thread.join(8)
            self.assertEqual(fetch.call_count,3)
        self.assertEqual(self.local.status()["phase"],"success")
        self.assertTrue(self.local.info["extended"])
        self.assertEqual(snapshot(),before)
        self.run_sync("current")
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=901,checked_at=? WHERE id=151",(self.stamp+2,))
        self.publish()
        delta=self.run_sync("ready","check")["remote"]["channels"]
        self.assertEqual(delta["nh_catalog"]["size"],0)
        self.assertTrue(delta["nh_counts"]["delta"])
        self.assertEqual(self.run_sync()["summary"]["counts"],1)
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT favorites FROM nh_details WHERE id=151").fetchone()[0],901)

    def test_independent_sources_and_one_count_only_delta(self):
        self.client.configure(dict(self.options,ex_enabled=False))
        self.run_sync()
        self.assertFalse(self.client.cursor)
        self.assertNotIn("ex_history",self.client.status()["components"])
        old_catalog=self.package("nh_catalog")
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=901,checked_at=? WHERE id=151",(self.stamp+2,))
        self.publish()
        self.assertEqual(old_catalog,self.package("nh_catalog"))
        remote=self.run_sync("ready","check")["remote"]["channels"]
        self.assertTrue(remote["nh_counts"]["delta"])
        self.assertEqual(remote["nh_catalog"]["size"],0)
        self.assertEqual(remote["nh_matches"]["size"],0)
        self.run_sync()
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT favorites FROM nh_details WHERE id=151").fetchone()[0],901)
        self.client.configure(dict(self.options,nh_enabled=False))
        self.run_sync()
        self.assertEqual(self.client.cursor["version"],1)
        self.client.reload()
        self.assertFalse(self.client.status()["nh_enabled"])
        self.client.configure(dict(self.options,nh_enabled=False,ex_enabled=False))
        self.client.reload()
        with patch.object(self.client,"_open") as network:
            for action in ("check","now","auto"):
                self.assertRaises(ValueError,self.client.trigger,action)
            network.assert_not_called()
        self.assertEqual(self.local.info["total"],1003)
        self.assertEqual(self.client.cursor["version"],1)
        self.client.configure(self.options)
        self.run_sync("current")

    def test_newer_local_work_queue_private_link_and_history_survive(self):
        bind(self.recipient,dict(gid=1,id=73))
        self.local._fetch=mock_source
        self.local.start()
        self.local.thread.join(10)
        collector=NHCollector(self.local)
        self.addCleanup(collector.close)
        collector.configure(dict(key="mock-session",interval=24,batch=12))
        with closing(sqlite3.connect(self.local.path)) as db,db:
            db.execute("""UPDATE nh_details SET english='Local edition',status='active',
                favorites=888,checked_at=?,updated_at=? WHERE id=71""",(self.stamp+5,self.stamp+5))
            db.execute("INSERT INTO nh_state VALUES('job',?)",(json.dumps(dict(kind="history",phase="paused",next_page=120)),))
        self.run_sync()
        self.assertEqual(manual_links(self.recipient.favorites),{1:73})
        with self.recipient.favorites.connection() as db:
            self.assertEqual(db.execute("SELECT state FROM record_status WHERE gid=1").fetchone()[0],"watched")
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT favorites,english FROM nh_details WHERE id=71").fetchone(),(888,"Local edition"))
            self.assertEqual(json.loads(db.execute("SELECT value FROM nh_state WHERE key='job'").fetchone()[0])["next_page"],120)
            self.assertEqual(db.execute("SELECT count(*) FROM favorite_history WHERE id=71").fetchone()[0],3)
        local_cross=CrossIndex(self.recipient,self.local)
        self.addCleanup(local_cross.close)
        local_cross.start()
        local_cross.thread.join(10)
        self.assertEqual(local_cross.state["manual"],1)
        with local_cross.connection() as db:
            self.assertEqual(db.execute("SELECT nid FROM cx.links WHERE gid=1").fetchone()[0],73)

    def test_corruption_and_merge_error_never_advance_a_cursor(self):
        path=self.package("nh_counts")
        saved=path.read_bytes()
        path.write_bytes(b"-"*len(saved))
        self.assertIn("SHA256",self.run_sync("error")["message"])
        self.assertFalse(self.local.path.exists())
        self.assertFalse(self.client.cursor)
        path.write_bytes(saved)
        original=sync_channels._batch
        def fail(db,name,items):
            original(db,name,items)
            if name=="nh_counts":
                raise sqlite3.OperationalError("mock write failure")
        self.sender.favorites.save(45,100,"exhentai.org")
        self.publish()
        with patch.object(sync_channels,"_batch",side_effect=fail):
            self.run_sync("error")
        self.assertFalse(self.client.cursor)
        self.assertFalse(self.client.status()["components"])
        self.assertFalse(self.local.path.exists())
        with self.recipient.favorites.connection() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM favorites WHERE gid=45").fetchone())
        self.run_sync()

    def test_range_resume_then_cancel_during_merge_rolls_back(self):
        self.client.configure(dict(self.options,ex_enabled=False))
        progress=self.client._progress
        def pause(phase,message,n=0,total=0,speed=0):
            if phase=="download" and n>0:
                self.client.trigger("pause")
            progress(phase,message,n,total,speed)
        with patch.object(self.client,"_progress",side_effect=pause):
            self.run_sync("paused")
        parts=list((self.recipient.path.parent/"sync-cache").glob("*.part"))
        self.assertTrue(parts)
        self.assertFalse(self.local.path.exists())
        def cancel(phase,message,n=0,total=0,speed=0):
            if phase=="merge" and "N 站目录" in message:
                self.client.trigger("cancel")
            progress(phase,message,n,total,speed)
        with patch.object(self.client,"_progress",side_effect=cancel):
            self.run_sync("cancelled")
        self.assertFalse(self.local.path.exists())
        self.assertFalse(any(p.exists() for p in parts))
        self.run_sync()

    def test_unpublished_n_is_indicated_and_export_can_be_disabled_immediately(self):
        path=self.package("nh_catalog")
        self.publisher.configure(dict(self.config,share_nh=False))
        self.assertNotIn("nh_catalog",json.loads(self.publisher.manifest())["manifest"]["channels"])
        with self.assertRaises(HTTPError) as error:
            self.client._open(self.base+"/packs/"+path.name)
        error.exception.close()
        self.assertEqual(error.exception.code,404)
        self.client.configure(dict(self.options,ex_enabled=False))
        self.assertIn("尚未提供",self.run_sync("error")["message"])
        self.client.configure(self.options)
        self.assertTrue(self.run_sync()["remote"]["nh_missing"])
        self.assertFalse(self.local.path.exists())

    def test_cursor_reset_after_missing_native_library(self):
        self.run_sync()
        self.local.path.unlink()
        self.local.refresh()
        status=self.run_sync("ready","check")
        self.assertFalse(status["remote"]["channels"]["nh_catalog"]["delta"])
        self.run_sync()
        self.assertEqual(self.local.info["total"],1003)

    def test_ex_only_sync_during_native_job_and_legacy_config_defaults(self):
        old={k:v for k,v in self.options.items() if k not in ("nh_enabled","ex_enabled")}
        self.client.configure(old)
        self.assertFalse(self.client.config["nh_enabled"])
        self.local.collecting=True
        try:
            self.run_sync()
            self.assertFalse(self.local.path.exists())
            self.client.configure(self.options)
            self.assertRaises(ValueError,self.client.trigger,"now")
        finally:
            self.local.collecting=False
        self.run_sync()
        self.assertTrue(self.local.info["available"])

    def test_automatic_quota_retry_survives_reload_and_waits_for_idle(self):
        self.client.configure(dict(self.options,ex_enabled=False,check=False,resume_quota=True))
        downloads=self.publisher.downloads
        downloads.month=self.config["budget"]*10**9-257
        state=self.run_sync("limited")
        self.assertGreater(state["retry_at"],time.time())
        self.assertEqual(state["cache_bytes"],257)
        self.assertIn("月度",state["message"])
        self.assertEqual(state["component"],"N 站目录")
        self.client.reload()
        self.assertEqual(self.client.status()["phase"],"limited")
        self.assertEqual(self.client.status()["cache_bytes"],257)
        with patch.object(self.client,"_open",wraps=self.client._open) as opened:
            self.client.tick()
            self.assertFalse(opened.called)
            downloads.month=0
            self.client.deferred["at"]=int(time.time())-1
            self.local.collecting=True
            self.client.tick()
            self.assertFalse(opened.called)
            self.local.collecting=False
            self.client.tick()
            self.client.thread.join(8)
            self.assertTrue(any(len(c.args)>1 and c.args[1]==257 for c in opened.call_args_list))
        state=self.client.status()
        self.assertEqual(state["phase"],"done",state)
        self.assertEqual(state["summary"]["added"],1003)
        self.assertEqual(state["cache_bytes"],0)
        self.client.reload()
        self.assertFalse(self.client.deferred)
        self.assertEqual(self.client.status()["summary"],state["summary"])

    def test_manual_once_resume_can_be_paused_or_cancelled_without_merge(self):
        self.client.configure(dict(self.options,ex_enabled=False,check=False))
        downloads=self.publisher.downloads
        downloads.month=self.config["budget"]*10**9-90
        state=self.run_sync("error")
        self.assertTrue(state["resumable"])
        self.assertEqual(state["cache_bytes"],90)
        path=next((self.recipient.path.parent/"sync-cache").glob("*.part"))
        self.assertEqual(self.client.trigger("resume_later")["phase"],"limited")
        self.assertEqual(self.client.trigger("pause")["phase"],"paused")
        self.assertTrue(path.exists())
        self.client.reload()
        self.assertFalse(self.client.deferred)
        self.run_sync("error")
        self.client.trigger("resume_later")
        self.assertEqual(self.client.trigger("cancel")["phase"],"cancelled")
        self.assertFalse(path.exists())
        self.assertFalse(self.local.path.exists())
        self.assertFalse(self.client.extra)

    def test_mixed_compact_rows_keep_adds_and_title_changes_and_reject_corruption(self):
        self.run_sync()
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=23456789 WHERE id IN (71,72,73)")
            db.execute("UPDATE nh_details SET english='Change for feed' WHERE id=100")
            db.execute("INSERT INTO works VALUES(2400,'New','',22,'','','','')")
        self.publish()
        feed=self.publisher.data["channels"]["nh_catalog"]
        standard=feed["deltas"][-1]
        compact=standard["compact"]
        path=self.publisher.root/compact["sha256"]
        rows=list(sync_channels.read(path,"nh_catalog",compact=True))
        self.assertEqual([len(r) for r in rows],[3,3,3,12,12])
        self.assertRaises(ValueError,list,sync_channels.read(path,"nh_catalog"))
        # Simulate a v1.8.8 publisher, with dates-v1 as its only alternative.
        standard.pop("fields",None)
        self.assertTrue(self.run_sync("ready","check")["remote"]["channels"]["nh_catalog"]["compact"])
        cursor=self.client.extra.copy()
        original=path.read_bytes()
        path.write_bytes(b"x"*len(original))
        self.assertIn("SHA256",self.run_sync("error")["message"])
        self.assertEqual(self.client.extra,cursor)
        path.write_bytes(original)
        state=self.run_sync()
        self.assertEqual((state["summary"]["updated"],state["summary"]["added"],state["summary"]["repaired"]),(1,1,3))
        with closing(sqlite3.connect(self.local.path)) as db:
            self.assertEqual(db.execute("SELECT english FROM nh_details WHERE id=100").fetchone()[0],"Change for feed")
            self.assertEqual(db.execute("SELECT count(*) FROM nh_details WHERE uploaded=23456789").fetchone()[0],3)

    def test_archive_larger_than_remaining_quota_resumes_at_exact_boundary(self):
        self.client.configure(dict(self.options,ex_enabled=False))
        downloads=self.publisher.downloads
        # Simulate the end of a billing period in this private loopback fixture.
        downloads.month=self.config["budget"]*10**9-257
        state=self.run_sync("error")
        self.assertIn("已保留下载进度",state["message"])
        partial=next((self.recipient.path.parent/"sync-cache").glob("*.part"))
        self.assertEqual(partial.stat().st_size,257)
        self.assertEqual(downloads.month,self.config["budget"]*10**9)
        self.assertFalse(self.local.path.exists())
        downloads.month=0
        with patch.object(self.client,"_open",wraps=self.client._open) as opened:
            self.run_sync()
            self.assertTrue(any(len(c.args)>1 and c.args[1]==257 for c in opened.call_args_list))
        self.assertEqual(self.local.info["total"],1003)


if __name__=="__main__":
    unittest.main()
