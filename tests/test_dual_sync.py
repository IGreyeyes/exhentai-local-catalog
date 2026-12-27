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
from nh_collector import NHCollector
from subscription import DEFAULTS, Subscription
from sync_publisher import Publisher
from sync_pack import verify
import sync_channels
from test_nh_catalog import example, mock_source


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
