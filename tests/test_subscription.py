import hashlib
import io
import json
from pathlib import Path
import random
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from nacl.signing import SigningKey

from favorites import FavoriteStore
from subscription import Subscription, DEFAULTS, address, fetch_official, ReleaseRedirect
from sync_pack import verify, read_pack, public_rows
from sync_publisher import Publisher

HOST = "e-hentai.org"


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.author = FavoriteStore(root/"server.db")
        self.user = FavoriteStore(root/"local.db")
        self.publisher = Publisher(root/"public", lambda:self.author, SigningKey.generate())
        self.addCleanup(self.publisher.close)
        self.base = "http://127.0.0.1:"+str(self.publisher.downloads.http.server_port)
        self.client = Subscription(lambda:self.user,threading.RLock(),lambda:False,start=False)
        self.addCleanup(self.client.close)
        self.client.configure(dict(DEFAULTS, endpoint=self.base+"#"+self.publisher.status()["public_key"]))
        self.config = dict(self.publisher.status()["config"], automatic=False, checks=100, enabled=True)
        with self.author.connection() as db:
            db.executemany("INSERT INTO favorites VALUES(?,?,?,?,'','')",((i,i+3,100,HOST) for i in range(1,501)))
            db.execute("INSERT INTO rating_counts VALUES(1,90,100,?)",(HOST,))
            db.execute("INSERT INTO collection_failures VALUES(501,'0000000000',?,100,'HTTP 404',2,7)",(HOST,))
        self.publish()

    def publish(self,mode="publish",version=None):
        self.publisher.start(mode,version)
        self.publisher.worker.join(30)
        self.assertIn("已发布",self.publisher.message)
        self.publisher.configure(self.config)

    def run_sync(self,action="now",phase="done"):
        self.client.trigger(action)
        self.client.thread.join(30)
        state=self.client.status()
        self.assertEqual(state["phase"],phase,state["message"])
        return state

    def test_anonymous_full_delta_rollback(self):
        with self.user.connection() as db:
            db.execute("INSERT INTO favorites VALUES(1,888,98,?,'','')",(HOST,))
            db.execute("INSERT INTO favorites VALUES(2,888,100,?,'','')",(HOST,))
            db.execute("INSERT INTO favorites VALUES(3,888,101,?,'','')",(HOST,))
        self.user.set_reading_state([1],"watched")
        self.run_sync("auto","ready")
        self.assertFalse(self.client.cursor)
        self.run_sync()
        with self.user.connection() as db:
            self.assertEqual([x[0] for x in db.execute("SELECT favorite_count FROM favorites WHERE gid<=3 ORDER BY gid")],[4,888,888])
            self.assertEqual(db.execute("SELECT rating_count FROM rating_counts").fetchone()[0],90)
            self.assertEqual(db.execute("SELECT token FROM collection_failures").fetchone()[0],"0000000000")
            self.assertEqual(list(public_rows(db))[-1][-1],0)
            self.assertEqual(db.execute("SELECT state FROM record_status").fetchone()[0],"watched")
        with self.author.connection() as db:
            db.execute("UPDATE favorites SET favorite_count=2,checked_at=200 WHERE gid IN (1,2)")
            db.execute("INSERT INTO favorites VALUES(501,17,200,?,'','name')",(HOST,))
        self.publish()
        self.assertTrue(self.run_sync()["remote"]["delta"])
        with self.user.connection() as db:
            self.assertFalse(db.execute("SELECT * FROM collection_failures").fetchone())
            self.assertEqual(tuple(db.execute("SELECT collector_name,favorite_count FROM favorites WHERE gid=501").fetchone()),("",17))
        self.user.save(2,1234,HOST)
        self.publish("rollback",1)
        self.run_sync()
        with self.user.connection() as db:
            self.assertEqual([x[0] for x in db.execute("SELECT favorite_count FROM favorites WHERE gid<=2 ORDER BY gid")],[4,1234])
        self.run_sync("check","current")

    def test_official_discovery_persists_and_follows_verified_moves(self):
        self.client.configure(DEFAULTS.copy())
        self.assertTrue(self.client.status()["official"])
        key = self.publisher.status()["public_key"]
        location = "https://mock.invalid:8080/excatalog-sync"
        fingerprint = hashlib.sha256(key.encode()).hexdigest()
        open_local = self.client._open

        def mapped_open(url, offset=0):
            self.assertTrue(url.startswith(location + "/"))
            return open_local(self.base + url[len(location):], offset)

        with patch("subscription.OFFICIAL_KEY_HASH", fingerprint), \
                patch("subscription.fetch_official",return_value=location+"#"+key) as discover, \
                patch.object(self.client, "_open", side_effect=mapped_open):
            first = self.run_sync("auto","ready")
            self.assertTrue(first["official_cached"])
            self.assertEqual(first["endpoint"],"")
            self.assertFalse(self.client.cursor)
            self.client.reload()
            self.assertEqual(self.run_sync()["local"]["added"],500)
            discover.assert_called_once()
            discover.side_effect = ConnectionError()
            self.assertTrue(self.run_sync("check","current")["cache_fallback"])
            discover.side_effect = None
            location = "https://new.invalid/excatalog-sync"
            discover.return_value = location+"#"+key
            self.assertFalse(self.run_sync("check","current")["cache_fallback"])
            self.assertEqual(self.client.cached["endpoint"],discover.return_value)

    def test_official_trust_and_custom_independence(self):
        with patch("subscription.fetch_official") as discover:
            self.run_sync("check","ready")
            discover.assert_not_called()
            self.client.configure(DEFAULTS.copy())
            discover.side_effect = TimeoutError()
            self.assertIn("GitHub",self.run_sync("check","error")["message"])
            discover.side_effect = None
            with patch.object(self.client, "_open") as connect:
                for base in ("https://mock.invalid", "http://mock.invalid", "https://user@mock.invalid"):
                    discover.return_value = base+"#"+"0"*64
                    self.run_sync("check","error")
                connect.assert_not_called()
            self.assertFalse(self.client.status()["official_cached"])
            self.assertFalse(self.client.cursor)

    def test_official_release_fallback_and_restricted_redirects(self):
        with patch("subscription.build_opener") as builder:
            opener = builder.return_value
            opener.open.side_effect = [HTTPError("mock",404,"missing",{},None), io.BytesIO(b"url\n")]
            self.assertEqual(fetch_official(None),"url")
            self.assertIn("/download/v1.5.1/",opener.open.call_args.args[0])
            opener.open.side_effect = [io.BytesIO(b"x"*2049)]
            with self.assertRaises(ValueError):
                fetch_official(None)
        with self.assertRaises(ValueError):
            ReleaseRedirect().redirect_request(None,None,302,"",{},"https://other.invalid/asset")

    def test_pause_resume_and_cancel(self):
        with self.author.connection() as db:
            rng=random.Random(4)
            db.executemany("INSERT INTO favorites VALUES(?,?,?,?,'','')",((i,rng.randrange(9999),rng.randrange(1,1000000),HOST) for i in range(700,20000)))
        self.publish()
        progress=self.client._progress
        def interrupt(phase,msg,n=0,total=0,speed=0):
            if n and phase=="download":
                self.client.trigger("pause")
            progress(phase,msg,n,total,speed)
        with patch.object(self.client,"_progress",side_effect=interrupt):
            self.run_sync(phase="paused")
        def cancel(phase,msg,n=0,total=0,speed=0):
            if n and phase=="merge":
                self.client.trigger("cancel")
            progress(phase,msg,n,total,speed)
        partial=next((self.user.path.parent/"sync-cache").glob("*.part"))
        offset=partial.stat().st_size
        with patch.object(self.client,"_open",wraps=self.client._open) as opened, patch.object(self.client,"_progress",side_effect=cancel):
            self.run_sync(phase="cancelled")
            self.assertGreater(offset,0)
            self.assertEqual(opened.call_args.args[1],offset)
        with self.user.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM favorites").fetchone()[0],0)
        self.assertFalse(partial.exists())
        self.run_sync()

    def test_existing_failure_and_policy(self):
        with self.user.connection() as db:
            db.execute("INSERT INTO collection_failures VALUES(501,'abcd012345',?,12,'local',1,9)",(HOST,))
        self.run_sync()
        with self.user.connection() as db:
            self.assertEqual(db.execute("SELECT job_id FROM collection_failures").fetchone()[0],9)
        self.publisher.configure(dict(self.config,enabled=False))
        self.assertIn("关闭",self.run_sync(phase="error")["message"])
        self.publisher.configure(self.config)
        for path in ("/api/status","/api/publish","/admin"):
            with self.assertRaises(HTTPError) as caught:
                self.client._open(self.base+path)
            self.assertEqual(caught.exception.code,404)
            caught.exception.close()

    def test_signature_digest_and_limit(self):
        with self.assertRaises(ValueError):
            address("http://example.invalid")
        manifest=json.loads(self.publisher.manifest())
        manifest["manifest"]["notice"]="altered"
        with self.assertRaises(ValueError):
            verify(manifest,self.publisher.status()["public_key"])
        meta=self.publisher.data["history"][0]
        path=self.publisher.root/meta["sha256"]
        self.assertEqual(len(list(read_pack(path))),501)
        path.write_bytes(b"x"*meta["bytes"])
        self.assertIn("SHA256",self.run_sync(phase="error")["message"])
        self.publisher.downloads.month=self.config["budget"]*10**9
        self.assertIn("限额",self.run_sync(phase="error")["message"])
        self.assertFalse(self.client.cursor)

    def test_persistent_activation_limits_and_noop_publication(self):
        self.publisher.start("auto")
        self.publisher.worker.join(10)
        self.assertEqual(len(self.publisher.data["history"]),1)
        self.assertTrue(self.publisher.data["last_auto"])
        self.publisher.configure(dict(self.config,checks=1))
        self.run_sync("check","ready")
        self.assertIn("限额",self.run_sync("check","error")["message"])
        self.publisher.configure(dict(self.config,enabled=False))
        with self.assertRaises(HTTPError) as caught:
            self.client._open(self.base+"/packs/"+self.publisher.data["history"][0]["sha256"])
        self.assertEqual(caught.exception.code,403)
        caught.exception.close()

    def test_legacy_settings_ignored_and_failure_opt_in_after_sync(self):
        with self.user.connection() as db:
            db.execute("INSERT INTO app_settings VALUES('cloud_upload_enabled','1')")
        self.client.configure(dict(self.client.config,failures=False))
        self.run_sync()
        with self.user.connection() as db:
            self.assertFalse(db.execute("SELECT * FROM collection_failures").fetchone())
        self.client.configure(dict(self.client.config,failures=True))
        self.assertEqual(self.run_sync()["local"]["failed"],1)
        self.client.reload()
        self.assertNotIn("upload_enabled",self.client.status())
        self.run_sync("check","current")
