from compression import zstd
from contextlib import closing, nullcontext, redirect_stdout
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from unittest.mock import patch
import io
import hashlib
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

from app import Catalog, Server
from initialize_catalog import initialize
from maintenance import CATALOG_ZONE, LibraryMaintenance, MaintenanceManager, checkpoint, contained, digest_file, read_json, recover_import, save_json, sqlite_backup


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.root=Path(self.temporary.name)
        self.data=self.root/'data';self.data.mkdir()
        self.catalog=self.data/'catalog.sqlite3'
        self.make_catalog(self.catalog,2,100)
        with redirect_stdout(io.StringIO()):initialize(self.catalog)
        (self.root/'app.py').write_text('# test application\n',encoding='utf-8')
        (self.root/'static').mkdir()
        (self.root/'static'/'app.js').write_text('// test page\n',encoding='utf-8')
        (self.root/'logs').mkdir()
        (self.root/'logs'/'server.log').write_text('not-in-backup',encoding='utf-8')
        (self.data/'tag-translations.json').write_text(json.dumps({'version':7,'data':[{'namespace':'language','data':{'english':{'name':'英语'}}}]}),encoding='utf-8')
        self.library=Catalog(self.catalog)
        self.library.favorites.save(1,37,'exhentai.org')
        self.engine=LibraryMaintenance(self.catalog,self.root)

    def tearDown(self):self.temporary.cleanup()

    def make_catalog(self,path,count,posted):
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE gallery (gid INTEGER PRIMARY KEY,token TEXT,title TEXT,title_jpn TEXT,category TEXT,posted INTEGER,filecount INTEGER,rating TEXT,removed INTEGER DEFAULT 0,replaced INTEGER DEFAULT 0,expunged INTEGER DEFAULT 0);
                CREATE TABLE tag (id INTEGER PRIMARY KEY,name TEXT UNIQUE);
                CREATE TABLE gid_tid (gid INTEGER,tid INTEGER,PRIMARY KEY(gid,tid));
                INSERT INTO tag VALUES(1,'language:english');
            """)
            for gid in range(1,count+1):
                db.execute("INSERT INTO gallery(gid,token,title,title_jpn,category,posted,filecount,rating) VALUES (?,'abcdef0123','Test record','','Non-H',?,10,'4.0')",(gid,posted))
                db.execute("INSERT INTO gid_tid VALUES(?,1)",(gid,))
            db.commit()

    def archive(self,count=3,posted=200):
        path=self.root/f'incoming-{time.time_ns()}.sqlite3'
        self.make_catalog(path,count,posted)
        (self.root/'e-hentai.db.zstd').write_bytes(zstd.compress(path.read_bytes()))

    def prepare(self):
        with redirect_stdout(io.StringIO()):return self.engine.prepare_archive()

    def mock_nightly(self, broken=False, truncate=False, posted=200):
        self.archive(posted=posted)
        archive=self.root/'e-hentai.db.zstd'
        content=archive.read_bytes()
        archive.write_bytes(b'original')
        requests=[]
        class Nightly(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                requests.append((self.path,self.headers.get('Range')))
                if self.path=='/latest':
                    digest=hashlib.sha256(content if not broken else b'bad').hexdigest()
                    payload=json.dumps({'tag_name':'nightly','assets':[{'name':archive.name,'size':len(content),'digest':'sha256:'+digest}]}).encode()
                    self.send_response(200)
                elif self.headers.get('Range')=='bytes=100-':
                    payload=content[100:]
                    self.send_response(206)
                    self.send_header('Content-Range',f'bytes 100-{len(content)-1}/{len(content)}')
                else:
                    self.send_response(200)
                    payload=content[:100] if truncate else content
                self.send_header('Content-Length',str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
        server=ThreadingHTTPServer(('127.0.0.1',0),Nightly)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base=f'http://127.0.0.1:{server.server_port}'
        self.enterContext(patch('catalog_download.RELEASE_URL',base+'/latest'))
        self.enterContext(patch('catalog_download.ARCHIVE_URL',base+'/archive'))
        return archive,content,requests

    def online_finished(self, manager, phase='completed'):
        manager.thread.join(15)
        self.assertFalse(manager.thread.is_alive())
        status=manager.status()
        self.assertEqual(status['phase'],phase,status['message'])
        return status

    def test_catalog_online_manual_progress_resumes_and_replaces(self):
        archive,content,requests=self.mock_nightly(truncate=True)
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        states=[]
        publish=manager.publish
        def record(message,**updates):
            publish(message,**updates)
            states.append(dict(manager.state))
        manager.publish=record
        with redirect_stdout(io.StringIO()):
            manager.start('catalog-online')
            status=self.online_finished(manager)
        self.assertFalse(status['create_backup'])
        self.assertEqual(status['downloaded'],len(content))
        self.assertEqual({s.get('update_step') for s in states},set(range(9)))
        self.assertIn(('/archive','bytes=100-'),requests)
        self.assertEqual(archive.read_bytes(),content)
        self.assertEqual(self.count(),3)
        self.assertEqual(status['backup_summary']['total'],0)
        self.assertFalse(list(self.engine.staging.iterdir()))
        manager.start('catalog-online')
        self.assertTrue(self.online_finished(manager)['result']['same_archive'])
        self.assertEqual(sum(path=='/archive' for path,_ in requests),2)

    def test_catalog_online_invalid_archive_preserves_old_files(self):
        archive,_,_=self.mock_nightly(broken=True)
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        manager.start('catalog-online')
        self.assertIn('SHA-256',self.online_finished(manager,'failed')['message'])
        self.assertEqual(archive.read_bytes(),b'original')
        self.assertEqual(self.count(),2)
        self.assertFalse(list(self.engine.staging.iterdir()))

    def test_desktop_catalog_update_reuses_verified_file_then_skips_missing_archive(self):
        archive,content,requests=self.mock_nightly()
        archive.write_bytes(content)
        with patch.object(sys,"frozen",True,create=True),redirect_stdout(io.StringIO()):
            manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
            self.assertTrue(manager.status()["online_catalog"])
            manager.configure_catalog({"catalog_auto":False})
            manager.start("catalog-online")
            first=self.online_finished(manager)
            self.assertTrue(first["reused"])
            self.assertEqual(first["result"]["old"]["gallery_count"],2)
            self.assertEqual(first["result"]["new"]["gallery_count"],3)
            archive.unlink()
            manager.start("catalog-online")
            self.assertTrue(self.online_finished(manager)["result"]["same_archive"])
            self.assertEqual([path for path,_ in requests],["/latest","/latest"])
            self.assertFalse(archive.exists())

    def test_local_one_click_checks_hash_age_and_backup_without_network(self):
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        self.archive(posted=50)
        sha=digest_file(self.root/"e-hentai.db.zstd")
        with patch("catalog_download.network_urlopen") as network,redirect_stdout(io.StringIO()):
            manager.start("catalog-local",expected_sha256="0"*64)
            self.assertIn("SHA-256",self.online_finished(manager,"failed")["message"])
            manager.start("catalog-local",expected_sha256=sha.upper())
            self.assertIn("旧",self.online_finished(manager,"failed")["message"])
            self.assertEqual(self.count(),2)
            manager.configure_catalog({"catalog_backup":True})
            manager.start("catalog-local",expected_sha256=sha,allow_older=True)
            state=self.online_finished(manager)
            self.assertEqual(self.count(),3)
            self.assertEqual(self.count(Path(state["backup"]["path"])/"data/catalog.sqlite3"),2)
            self.assertEqual(state["result"]["old"]["latest_posted"],100)
            self.assertEqual(state["result"]["new"]["latest_posted"],50)
            manager.start("catalog-local")
            self.assertTrue(self.online_finished(manager)["result"]["same_archive"])
            self.assertEqual(manager.status()["backup_summary"]["full"],1)
            self.assertIsNone(self.engine.prepared())
            self.assertFalse(list(self.engine.staging.iterdir()))
            network.assert_not_called()

    def test_local_bad_archive_and_wrong_sqlite_preserve_live_catalog(self):
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        for content,reason in ((b"broken zstd","压缩包"),(zstd.compress(b"broken sqlite"),"SQLite")):
            with self.subTest(reason=reason),redirect_stdout(io.StringIO()):
                (self.root/'e-hentai.db.zstd').write_bytes(content)
                manager.start("catalog-local")
                result=self.online_finished(manager,"failed")
                self.assertIn(reason,result["message"])
                self.assertEqual(self.count(),2)
                self.assertFalse(result.get("collector_paused"))
                self.assertFalse(list(self.engine.staging.iterdir()))

    def test_cancel_at_index_build_and_after_backup_respects_switch_boundary(self):
        archive,_,_=self.mock_nightly()
        for boundary in ("index","backup","commit"):
            with self.subTest(boundary=boundary),redirect_stdout(io.StringIO()):
                reached,release=threading.Event(),threading.Event()
                manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
                manager.configure_catalog({"catalog_backup":boundary=="backup"})
                def hold():
                    reached.set()
                    release.wait(10)
                original_init=initialize
                def pause_init(*args,**kwargs):
                    if boundary=="index":hold()
                    return original_init(*args,**kwargs)
                backup=self.engine.backup
                def pause_backup(*args,**kwargs):
                    saved=backup(*args,**kwargs)
                    hold()
                    return saved
                if boundary=="commit":manager.reload_catalog=hold
                with patch("maintenance.initialize",pause_init),patch.object(self.engine,"backup",pause_backup):
                    task=manager.start("catalog-online")
                    try:
                        self.assertTrue(reached.wait(5))
                        with self.assertRaises(ValueError):manager.cancel_catalog("wrong-id")
                        if boundary=="commit":
                            with self.assertRaises(ValueError):manager.cancel_catalog(task["requested_id"])
                        else:
                            self.assertEqual(manager.cancel_catalog(task["requested_id"])["phase"],"cancelling")
                    finally:
                        release.set()
                        manager.thread.join(10)
                    done=self.online_finished(manager,"completed" if boundary=="commit" else "cancelled")
                self.assertFalse(done["can_cancel"])
                self.assertFalse(list(self.engine.staging.iterdir()))
                if boundary=="commit":
                    self.assertEqual(self.count(),3)
                else:
                    self.assertEqual(archive.read_bytes(),b"original")
                    self.assertEqual(self.count(),2)
                if boundary=="backup":
                    self.assertTrue(Path(done["backup"]["path"]).is_dir())
                with self.assertRaises(ValueError):manager.cancel_catalog(task["requested_id"])

    def test_catalog_download_cancellation_uses_task_id_and_cleans_only_its_temp_files(self):
        archive,_,_=self.mock_nightly()
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        reached=threading.Event()
        def delayed(path,size,digest,network,progress,stopping):
            path.write_bytes(b"partial")
            progress("Downloading",downloaded=7,speed=12)
            reached.set()
            manager.catalog_cancel.wait(5)
            if stopping():raise InterruptedError
        with patch("catalog_download.download",delayed):
            task=manager.start("catalog-online")
            self.assertTrue(reached.wait(4))
            self.assertEqual(manager.status()["speed"],12)
            manager.cancel_catalog(task["requested_id"])
            self.assertEqual(self.online_finished(manager,"cancelled")["speed"],0)
        self.assertEqual(archive.read_bytes(),b"original")
        self.assertEqual(self.count(),2)
        self.assertFalse(list(self.engine.staging.iterdir()))

    def test_catalog_online_restart_cleans_only_interrupted_stage(self):
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        stage=self.engine.staging/'online-0123456789abcdef'
        stage.mkdir(parents=True)
        (stage/'e-hentai.db.zstd').write_bytes(b'partial')
        offline=self.engine.staging/'prepared'
        offline.mkdir()
        save_json(manager.state_path,dict(kind='catalog-online',id='0123456789abcdef',busy=True))
        restarted=MaintenanceManager(self.engine,nullcontext,lambda:None)
        self.assertEqual(restarted.state['phase'],'interrupted')
        self.assertFalse(stage.exists())
        self.assertTrue(offline.exists())
        self.assertEqual(self.count(),2)

    def test_catalog_online_older_archive_blocked(self):
        archive,_,_=self.mock_nightly(posted=10)
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        with redirect_stdout(io.StringIO()):
            manager.start('catalog-online')
            self.assertIn('旧',self.online_finished(manager,'failed')['message'])
        self.assertEqual(archive.read_bytes(),b'original')
        self.assertEqual(self.count(),2)

    def test_catalog_online_failed_switch_keeps_live_database(self):
        archive,content,requests=self.mock_nightly()
        reloads=[]
        def reload():
            reloads.append(self.count())
            if len(reloads)==1:raise RuntimeError('reload failed')
        manager=MaintenanceManager(self.engine,nullcontext,reload)
        with redirect_stdout(io.StringIO()):
            manager.start('catalog-online')
            self.online_finished(manager,'failed')
            self.assertEqual(reloads,[3,2])
            self.assertEqual(self.count(),2)
            self.assertEqual(archive.read_bytes(),content)
            manager.start('catalog-online')
            self.online_finished(manager)
        self.assertEqual(sum(path=='/archive' for path,_ in requests),1)

    def test_catalog_online_schedule_opt_in_persistence_and_busy(self):
        archive,content,requests=self.mock_nightly()
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        manager.check_catalog_schedule(datetime.now(CATALOG_ZONE))
        self.assertFalse(requests)
        self.assertIsNone(manager.thread)
        with self.assertRaises(ValueError):manager.configure_catalog({'catalog_auto':'true'})
        manager.configure_catalog({'catalog_auto':True,'catalog_backup':True})
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        due=datetime.fromtimestamp(manager.settings['catalog_due'],CATALOG_ZONE)
        self.assertEqual((due.hour,due.minute),(14,0))
        manager.check_catalog_schedule(due-timedelta(seconds=1))
        manager.sync_running=lambda:True
        manager.check_catalog_schedule(due)
        self.assertIsNone(manager.thread)
        with patch.object(manager,"sync_running",side_effect=[False,True]):
            with self.assertRaises(ValueError):manager.check_catalog_schedule(due)
        self.assertEqual(read_json(manager.settings_path)["catalog_due"],int(due.timestamp()))
        manager.sync_running=lambda:False
        with redirect_stdout(io.StringIO()):
            # Several missed days still produce a single catch-up, then tomorrow at 14:00.
            late=due+timedelta(days=3,hours=2)
            manager.check_catalog_schedule(late)
            status=self.online_finished(manager)
        self.assertTrue(status['automatic'])
        self.assertEqual(manager.settings["catalog_due"],int((due+timedelta(days=4)).timestamp()))
        self.assertEqual(status['backup_summary']['full'],1)
        self.assertEqual(archive.read_bytes(),content)
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        manager.check_catalog_schedule(late+timedelta(minutes=1))
        self.assertIsNone(manager.thread)
        manager.configure_catalog({'catalog_auto':False})
        manager.check_catalog_schedule(due+timedelta(days=2))
        self.assertIsNone(manager.thread)

    def count(self,path=None):
        with closing(sqlite3.connect(path or self.catalog)) as db:return db.execute('SELECT COUNT(*) FROM gallery').fetchone()[0]

    def test_online_backup_includes_wal_and_is_restorable(self):
        self.library.favorites.set_reading_state([1],'watched')
        self.library.favorites.mark_opened(1)
        (self.data/'covers').mkdir()
        (self.data/'covers'/'regenerable.jpg').write_bytes(b'cover-cache')
        (self.data/'covers.sqlite3').write_bytes(b'cover-index')
        with closing(sqlite3.connect(self.data/'favorites.sqlite3')) as db:
            db.execute('PRAGMA journal_mode=WAL');db.execute('PRAGMA wal_autocheckpoint=0')
            db.execute("INSERT INTO favorites(gid,favorite_count,checked_at,source) VALUES(2,99,1,'exhentai.org')");db.commit()
            self.assertTrue((self.data/'favorites.sqlite3-wal').exists())
            result=self.engine.backup()
        path=Path(result['path'])
        self.assertFalse((path/'data'/'catalog.sqlite3').exists())
        with closing(sqlite3.connect(path/'data'/'favorites.sqlite3')) as restored:
            self.assertEqual(restored.execute('SELECT gid,favorite_count FROM favorites ORDER BY gid').fetchall(),[(1,37),(2,99)])
            self.assertEqual(restored.execute('SELECT state,opened_count FROM record_status WHERE gid=1').fetchone(),('watched',1))
        manifest=read_json(path/'manifest.json')
        for item in manifest['files']:self.assertEqual(digest_file(path/item['path']),item['sha256'])
        self.assertFalse((path/'logs').exists())
        self.assertFalse((path/'data'/'covers').exists())
        self.assertFalse((path/'data'/'covers.sqlite3').exists())
        self.assertTrue((path/'app.py').exists())
        self.assertTrue((path/'static'/'app.js').exists())

    def test_backup_retries_windows_directory_locks_without_recopying(self):
        rename = Path.rename
        for winerror in (5, 32, 33):
            with self.subTest(winerror=winerror):
                completed = self.engine.backup_inventory()['backup_summary']['total']
                error = PermissionError("simulated backup directory lock")
                error.winerror = winerror
                attempts, messages = [], []
                def locked_then_ready(source, destination):
                    attempts.append((source, destination))
                    self.assertEqual(self.engine.backup_inventory()['backup_summary']['total'], completed)
                    if len(attempts) < 3:
                        raise error
                    return rename(source, destination)
                with patch.object(Path, 'rename', locked_then_ready), patch('maintenance.time.sleep') as sleep, patch('maintenance.sqlite_backup', wraps=sqlite_backup) as copy:
                    result = self.engine.backup(progress=messages.append)
                self.assertEqual(len(attempts), 3)
                self.assertEqual(len(set(attempts)), 1)
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual(copy.call_count, 1)
                self.assertTrue(any('正在重试' in message for message in messages))
                folder = Path(result['path'])
                self.assertFalse(attempts[0][0].exists())
                for item in read_json(folder/'manifest.json')['files']:
                    self.assertEqual(digest_file(folder/item['path']), item['sha256'])

    @unittest.skipUnless(sys.platform == 'win32', 'requires a real Windows file handle')
    def test_backup_recovers_from_real_windows_file_lock(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        handle = None
        messages = []
        def progress(message):
            nonlocal handle
            messages.append(message)
            if message == '正在完成备份…':
                folder = next(self.engine.backups.glob('*.partial'))
                # Share reads and writes but deny deletion/rename, like a scanner.
                handle = create(str(folder/'data/favorites.sqlite3'), 0x80000000, 3, None, 3, 0, None)
                if handle == ctypes.c_void_p(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
            elif '正在重试' in message and handle is not None:
                self.assertTrue(close(handle))
                handle = None
        try:
            with patch('maintenance.time.sleep') as sleep:
                result = self.engine.backup(progress=progress)
            sleep.assert_called_once()
            self.assertTrue(any('正在重试' in message for message in messages))
            self.assertTrue(Path(result['path']).is_dir())
            self.assertEqual(self.engine.backup_inventory()['backup_summary']['total'], 1)
        finally:
            if handle is not None and handle != ctypes.c_void_p(-1).value:
                close(handle)

    def test_backup_does_not_retry_unrelated_rename_errors(self):
        for error in (FileNotFoundError('missing backup'), PermissionError('non-Windows permission failure'), OSError('simulated full disk')):
            with self.subTest(error=type(error).__name__):
                with patch.object(Path, 'rename', side_effect=error) as rename, patch('maintenance.time.sleep') as sleep:
                    with self.assertRaises(type(error)):
                        self.engine.backup()
                rename.assert_called_once()
                sleep.assert_not_called()
        self.assertEqual(self.engine.backup_inventory()['backup_summary']['total'], 0)

    def test_full_backup_has_catalog_and_independent_database_files(self):
        result=self.engine.backup(True)
        path=Path(result['path'])
        self.assertEqual(self.count(path/'data'/'catalog.sqlite3'),2)
        self.assertTrue(read_json(path/'manifest.json')['include_catalog'])
        self.assertEqual(len(self.engine.list_backups()),1)

    def test_tag_directory_reloads_translation_and_counts_after_catalog_switch(self):
        with Server(("127.0.0.1", 0), self.library) as server:
            def tag():
                return server.catalog.browse_tags({})["items"][0]
            self.assertEqual((tag()["count"], tag()["name"]), (2, "英语"))
            dictionary = self.data / "tag-translations.json"
            payload = json.loads(dictionary.read_text(encoding="utf-8"))
            payload["data"][0]["data"]["english"]["name"] = "英文原版"
            dictionary.write_text(json.dumps(payload), encoding="utf-8")
            server.reload_translations()
            self.assertEqual(server.catalog.browse_tags({"q":["原版"]})["total"], 1)
            self.archive()
            ready = self.prepare()
            self.engine.apply(ready["id"], reload_catalog=server.reload_catalog)
            self.assertEqual((tag()["count"], tag()["name"]), (3, "英文原版"))
            self.assertEqual(server.catalog.search({"tag":[tag()["tag"]]})["total"], 3)

    def test_prepare_and_apply_preserve_favorites_and_translation(self):
        self.archive()
        translation=digest_file(self.data/'tag-translations.json')
        ready=self.prepare()
        self.assertEqual(ready['new']['gallery_count'],3)
        self.assertEqual(self.count(),2)
        reloads=[]
        result=self.engine.apply(ready['id'],reload_catalog=lambda:reloads.append(self.count()))
        self.assertEqual(reloads,[3])
        self.assertEqual(self.count(),3)
        self.assertEqual(digest_file(self.data/'tag-translations.json'),translation)
        with self.library.favorites.connection() as db:self.assertEqual(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0],37)
        self.assertEqual(self.count(Path(result['backup']['path'])/'data'/'catalog.sqlite3'),2)
        self.assertIsNone(self.engine.prepared())
        self.assertFalse((self.data/'catalog-swap.json').exists())
        self.assertTrue(self.prepare()['same_archive'])

    @unittest.skipUnless(sys.platform == "win32", "requires Windows file sharing semantics")
    def test_catalog_swap_retries_real_windows_status_reader(self):
        self.archive()
        ready=self.prepare()
        with (self.data/"catalog_info.json").open("rb") as reader:
            def progress(message):
                if "正在重试" in message:
                    reader.close()
            self.engine.apply(ready["id"], create_backup=False, progress=progress)
            self.assertTrue(reader.closed)
        self.assertEqual(self.count(),3)
        self.assertEqual(read_json(self.data/"catalog_info.json")["gallery_count"],3)

    def test_catalog_swap_persistent_sharing_violation_rolls_back_and_can_retry(self):
        self.archive()
        ready=self.prepare()
        rename = Path.rename
        def locked(source, target):
            if source == self.data/"catalog_info.json":
                error=PermissionError("test reader")
                error.winerror=32
                raise error
            return rename(source,target)
        with patch.object(Path,"rename",locked), patch("maintenance.time.sleep") as sleep:
            with self.assertRaisesRegex(ValueError,"无法切换作品目录"):
                self.engine.apply(ready["id"],create_backup=False)
            self.assertEqual(sleep.call_count,5)
        self.assertEqual(self.count(),2)
        self.assertEqual(read_json(self.data/"catalog_info.json")["gallery_count"],2)
        self.assertFalse((self.data/"catalog-swap.json").exists())
        self.engine.apply(ready["id"],create_backup=False)
        self.assertEqual(self.count(),3)

    def test_bad_archive_or_checksum_never_changes_active_catalog(self):
        (self.root/'e-hentai.db.zstd').write_bytes(b'invalid-zstd')
        with self.assertRaises(Exception):self.prepare()
        self.assertEqual(self.count(),2)
        self.archive()
        with self.assertRaisesRegex(ValueError,'校验值不匹配'):self.engine.prepare_archive('0'*64)
        self.assertEqual(self.count(),2)
        self.assertEqual(self.engine.list_backups(),[])

    def test_apply_without_backup_preserves_personal_data_and_never_calls_backup(self):
        self.archive();ready=self.prepare()
        self.library.favorites.set_reading_state([1],'watched')
        translations=digest_file(self.data/'tag-translations.json')
        with patch.object(self.engine,'backup',side_effect=AssertionError('Backup must not run')):
            result=self.engine.apply(ready['id'],create_backup=False)
        self.assertIsNone(result['backup'])
        self.assertIn('未创建备份',result['message'])
        self.assertEqual(self.count(),3)
        self.assertEqual(self.engine.list_backups(),[])
        self.assertEqual(digest_file(self.data/'tag-translations.json'),translations)
        with self.library.favorites.connection() as db:
            self.assertEqual(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0],37)
            self.assertEqual(db.execute('SELECT state FROM record_status WHERE gid=1').fetchone()[0],'watched')
        self.assertIsNone(self.engine.prepared())

    def test_no_backup_reload_failure_rolls_back_and_remains_retryable(self):
        self.archive();ready=self.prepare()
        calls=[]
        def reload():
            calls.append(self.count())
            if len(calls)==1:raise RuntimeError('simulated reload failure')
        with self.assertRaises(RuntimeError):self.engine.apply(ready['id'],reload_catalog=reload,create_backup=False)
        self.assertEqual(calls,[3,2])
        self.assertEqual(self.count(),2)
        self.assertEqual(read_json(self.data/'catalog_info.json')['gallery_count'],2)
        self.assertFalse((self.data/'catalog-swap.json').exists())
        self.assertEqual(self.engine.list_backups(),[])
        # Rollback moved the incoming file aside; checking again prepares a fresh stage.
        new=self.prepare();self.engine.apply(new['id'],create_backup=False)
        self.assertEqual(self.count(),3)

    def test_no_backup_still_rejects_older_tampered_and_invalid_options(self):
        self.archive(count=1,posted=50);ready=self.prepare()
        with self.assertRaisesRegex(ValueError,'较旧'):self.engine.apply(ready['id'],create_backup=False)
        with self.assertRaisesRegex(ValueError,'备份选项'):self.engine.apply(ready['id'],create_backup='false')
        with closing(sqlite3.connect(Path(ready['stage'])/'catalog.sqlite3')) as db:
            db.execute("UPDATE gallery SET title='changed'")
            db.commit()
        with self.assertRaisesRegex(ValueError,'发生变化'):self.engine.apply(ready['id'],allow_older=True,create_backup=False)
        self.assertEqual(self.count(),2)
        self.assertEqual(self.engine.list_backups(),[])

    def test_backup_inventory_counts_all_successful_backups_beyond_recent_ten(self):
        root=self.engine.backups;root.mkdir()
        for index in range(13):
            folder=root/f'20261009-{index:02}-test';folder.mkdir()
            save_json(folder/'manifest.json',{'complete':True,'include_catalog':index%2==0})
        for name in ('unfinished.partial','incomplete','invalid','no-manifest'):
            folder=root/name;folder.mkdir()
            if name=='invalid':(folder/'manifest.json').write_text('invalid',encoding='utf-8')
            elif name!='no-manifest':save_json(folder/'manifest.json',{'complete':name=='unfinished.partial'})
        inventory=self.engine.backup_inventory()
        self.assertEqual(inventory['backup_summary'],{'total':13,'full':7,'data':6})
        self.assertEqual(len(inventory['backups']),10)
        self.assertEqual(inventory['backups'][0]['name'],'20261009-12-test')
        self.assertEqual(len(list(root.iterdir())),17)

    def test_catalog_result_and_backup_survive_recheck_unrelated_tasks_and_restart(self):
        self.archive();ready=self.prepare()
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        try:
            manager.start('apply',identifier=ready['id']);manager.thread.join(timeout=10)
            saved=manager.status()['result']['backup']['path']
            with redirect_stdout(io.StringIO()):
                manager.start('prepare');manager.thread.join(timeout=10)
            self.assertTrue(manager.status()['result']['same_archive'])
            # Repeated catalog checks must also retain the latest application result.
            manager.state={'kind':'prepare','busy':False}
            for index in range(11):manager.finish('already applied','completed',{'same_archive':True})
            # A long stream of unrelated maintenance must not evict catalog results.
            manager.state={'kind':'translations-check','busy':False}
            for index in range(11):manager.finish('test dictionary check','completed',{})
        finally:manager.close()
        restarted=MaintenanceManager(self.engine,nullcontext,lambda:None)
        try:
            state=restarted.status()
            apply=[task for task in state['catalog_tasks'] if task['kind']=='apply'][-1]
            self.assertEqual(apply['phase'],'completed')
            self.assertEqual(apply['result']['backup']['path'],saved)
            self.assertEqual(state['backup_summary']['total'],1)
            self.assertEqual(state['catalog_info']['gallery_count'],3)
        finally:restarted.close()

    def test_failed_switch_reports_successful_protection_backup(self):
        self.archive();ready=self.prepare()
        calls=[]
        def reload():
            calls.append(self.count())
            if len(calls)==1:raise RuntimeError('simulated reload failure')
        manager=MaintenanceManager(self.engine,nullcontext,reload)
        try:
            manager.start('apply',identifier=ready['id']);manager.thread.join(timeout=10)
            state=manager.status()
            self.assertEqual(state['phase'],'failed')
            self.assertEqual(self.count(),2)
            self.assertEqual(self.count(Path(state['backup']['path'])/'data/catalog.sqlite3'),2)
            self.assertEqual(state['catalog_tasks'][-1]['backup']['path'],state['backup']['path'])
        finally:manager.close()

    def test_sqlite_backup_reports_page_progress_and_completion(self):
        messages=[]
        result=self.engine.backup(True,progress=messages.append)
        self.assertTrue(any('catalog.sqlite3' in message and '100%' in message for message in messages))
        self.assertTrue(any('favorites.sqlite3' in message and '100%' in message for message in messages))
        self.assertTrue(read_json(Path(result['path'])/'manifest.json')['complete'])

    def test_reload_failure_rolls_back_catalog_and_metadata(self):
        self.archive();ready=self.prepare()
        calls=[]
        def reload():
            calls.append(self.count())
            if len(calls)==1:raise RuntimeError('simulated reload failure')
        with self.assertRaises(RuntimeError):self.engine.apply(ready['id'],reload_catalog=reload)
        self.assertEqual(calls,[3,2])
        self.assertEqual(self.count(),2)
        self.assertEqual(read_json(self.data/'catalog_info.json')['gallery_count'],2)
        self.assertFalse((self.data/'catalog-swap.json').exists())
        self.assertEqual(len(self.engine.list_backups()),1)

    def test_restart_recovers_an_interrupted_switch(self):
        stage=self.data/'.maintenance'/'interrupted-test';previous=stage/'previous';previous.mkdir(parents=True)
        self.catalog.rename(previous/'catalog.sqlite3')
        (self.data/'catalog_info.json').rename(previous/'catalog_info.json')
        self.make_catalog(self.catalog,3,200)
        save_json(self.data/'catalog_info.json',{'gallery_count':3})
        save_json(self.data/'catalog-swap.json',{'catalog':str(self.catalog),'stage':str(stage),'state':'installed','had_info':True})
        self.assertIsNotNone(recover_import(self.catalog))
        self.assertEqual(self.count(),2)
        self.assertEqual(read_json(self.data/'catalog_info.json')['gallery_count'],2)
        self.assertEqual(len(list(stage.glob('interrupted-*.sqlite3'))),1)

    def test_older_snapshot_requires_explicit_choice(self):
        self.archive(count=1,posted=50);ready=self.prepare()
        self.assertTrue(ready['older']);self.assertTrue(ready['fewer_records'])
        with self.assertRaisesRegex(ValueError,'较旧'):self.engine.apply(ready['id'])
        self.assertEqual(self.count(),2)
        self.assertEqual(self.engine.list_backups(),[])
        self.engine.apply(ready['id'],allow_older=True)
        self.assertEqual(self.count(),1)

    def test_prepared_catalog_tampering_is_rejected(self):
        self.archive();ready=self.prepare()
        path=Path(ready['stage'])/'catalog.sqlite3'
        with closing(sqlite3.connect(path)) as db:db.execute("UPDATE gallery SET title='changed'");db.commit()
        with self.assertRaisesRegex(ValueError,'发生变化'):self.engine.apply(ready['id'])
        self.assertEqual(self.count(),2)

    def test_auto_backup_is_opt_in_and_persists_choice(self):
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        self.assertFalse(manager.status()['settings']['backup_on_completion'])
        manager.on_collection_completed(1);self.assertEqual(self.engine.list_backups(),[])
        manager.configure(True);manager.on_collection_completed(1)
        manager.thread.join(timeout=5)
        self.assertFalse(manager.thread.is_alive())
        self.assertEqual(manager.status()['phase'],'completed')
        self.assertFalse(self.engine.list_backups()[0]['include_catalog'])
        manager.close()
        other=MaintenanceManager(self.engine,nullcontext,lambda:None)
        self.assertTrue(other.status()['settings']['backup_on_completion']);other.close()

    def test_paths_cannot_escape_workspace(self):
        with self.assertRaises(ValueError):contained(self.root.parent/'outside',self.root)
        save_json(self.data/'catalog-swap.json',{'catalog':str(self.catalog),'stage':str(self.root.parent),'state':'installed','had_info':True})
        with self.assertRaises(ValueError):recover_import(self.catalog)
        self.assertEqual(self.count(),2)

    def test_custom_backup_directory_persists_and_keeps_auto_backup_setting(self):
        with tempfile.TemporaryDirectory() as external:
            directory=Path(external)/'EX backup destination'
            manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
            manager.configure(True)
            manager.configure(backup_directory=str(directory))
            self.assertTrue(manager.settings['backup_on_completion'])
            result=self.engine.backup()
            self.assertEqual(Path(result['path']).parent,directory)
            self.assertEqual(len(self.engine.list_backups()),1)
            other=LibraryMaintenance(self.catalog,self.root)
            self.assertEqual(other.backups,directory)
            manager.configure(False)
            self.assertEqual(self.engine.backups,directory)
            manager.configure(backup_directory='')
            self.assertEqual(self.engine.backups,self.root/'backups')
            self.assertEqual(self.engine.list_backups(),[])
            self.assertTrue(Path(result['path']).is_dir())
            for invalid in ('relative/path',str(self.data),str(self.data/'.maintenance')):
                with self.assertRaises(ValueError):manager.configure(backup_directory=invalid)
            manager.close()

    def test_restore_light_backup_restores_records_progress_and_blacklist_without_catalog(self):
        self.library.favorites.set_reading_state([1],'watched')
        self.library.favorites.mark_opened(1)
        self.library.favorites.set_tag_blacklist(['language:english'])
        self.library.favorites.set_record_view('thumbnails')
        with self.library.favorites.connection() as db:
            db.execute("INSERT INTO jobs(id,query_json,host,state,total,created_at,updated_at) VALUES(7,'{}','e-hentai.org','running',1,1,1)")
            db.execute("INSERT INTO tasks(job_id,gid,token) VALUES(7,2,'abcdef0123')")
        result=self.engine.backup()
        original_catalog=digest_file(self.catalog)
        original_translation=read_json(self.data/'tag-translations.json')
        self.library.favorites.save(1,999,'e-hentai.org')
        self.library.favorites.set_reading_state([1],'planned')
        self.library.favorites.set_tag_blacklist([])
        self.library.favorites.set_record_view('minimal')
        save_json(self.data/'tag-translations.json',{'data':[]})
        ready=self.engine.prepare_restore(result['path'])
        self.assertEqual(ready['summary'],{'favorites':1,'reading_states':1,'jobs':1})
        with self.library.favorites.connection() as db:
            self.assertEqual(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0],999)
        restored=self.engine.restore(ready['id'],reload_catalog=lambda:Catalog(self.catalog))
        self.assertEqual(digest_file(self.catalog),original_catalog)
        self.assertEqual(read_json(self.data/'tag-translations.json'),original_translation)
        with self.library.favorites.connection() as db:
            self.assertEqual(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0],37)
            self.assertEqual(tuple(db.execute('SELECT state,opened_count FROM record_status WHERE gid=1').fetchone()),('watched',1))
            self.assertEqual(db.execute('SELECT state FROM jobs WHERE id=7').fetchone()[0],'paused')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks WHERE job_id=7').fetchone()[0],1)
        self.assertEqual(self.library.favorites.get_tag_blacklist(),['language:english'])
        self.assertEqual(self.library.favorites.get_record_view(),'thumbnails')
        with closing(sqlite3.connect(Path(restored['backup']['path'])/'data/favorites.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0],999)
        self.assertIsNone(self.engine.prepared_restore())

    def test_restore_full_backup_can_replace_catalog_or_keep_current_catalog(self):
        result=self.engine.backup(True)
        self.archive();new=self.prepare();self.engine.apply(new['id'])
        self.assertEqual(self.count(),3)
        ready=self.engine.prepare_restore(result['path'])
        self.engine.restore(ready['id'],reload_catalog=lambda:Catalog(self.catalog))
        self.assertEqual(self.count(),3)
        ready=self.engine.prepare_restore(result['path'],include_catalog=True)
        restored=self.engine.restore(ready['id'],reload_catalog=lambda:Catalog(self.catalog))
        self.assertEqual(self.count(),2)
        self.assertEqual(read_json(self.data/'catalog_info.json')['gallery_count'],2)
        self.assertEqual(self.count(Path(restored['backup']['path'])/'data/catalog.sqlite3'),3)

    def test_restore_older_full_backup_without_catalog_metadata(self):
        (self.data/'catalog_info.json').unlink()
        backup=self.engine.backup(True)
        self.archive();new=self.prepare();self.engine.apply(new['id'])
        ready=self.engine.prepare_restore(backup['path'],True)
        self.engine.restore(ready['id'],reload_catalog=lambda:Catalog(self.catalog))
        self.assertEqual(self.count(),2)
        self.assertEqual(read_json(self.data/'catalog_info.json')['gallery_count'],2)

    def test_restore_rejects_corruption_unsafe_paths_and_incomplete_backups(self):
        result=self.engine.backup()
        folder=Path(result['path'])
        with self.assertRaisesRegex(ValueError,'没有作品目录'):self.engine.prepare_restore(str(folder),True)
        manifest=read_json(folder/'manifest.json')
        manifest['files'].append({'path':'../outside','size':0,'sha256':'0'*64})
        save_json(folder/'manifest.json',manifest)
        with self.assertRaisesRegex(ValueError,'不安全'):self.engine.prepare_restore(str(folder))
        manifest['files'].pop();save_json(folder/'manifest.json',manifest)
        (folder/'static/app.js').write_text('// changed',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'校验失败'):self.engine.prepare_restore(str(folder))
        self.assertEqual(self.count(),2)
        partial=folder.with_name(folder.name+'.partial');folder.rename(partial)
        with self.assertRaisesRegex(ValueError,'尚未完成'):self.engine.prepare_restore(str(partial))

    def test_restore_uses_verified_stage_and_rejects_stage_tampering(self):
        backup=self.engine.backup()
        ready=self.engine.prepare_restore(backup['path'])
        # A removable drive can disconnect after preparation: use the staged copy.
        Path(backup['path']).rename(Path(backup['path']).with_name('moved-backup'))
        self.library.favorites.save(1,555,'e-hentai.org')
        self.engine.restore(ready['id'])
        with self.library.favorites.connection() as db:self.assertEqual(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0],37)
        another=self.engine.backup()
        ready=self.engine.prepare_restore(another['path'])
        with closing(sqlite3.connect(Path(ready['stage'])/'incoming/favorites.sqlite3')) as db:
            db.execute('UPDATE favorites SET favorite_count=100');db.commit()
        with self.assertRaisesRegex(ValueError,'发生变化'):self.engine.restore(ready['id'])

    def test_restore_reload_failure_rolls_back_all_data(self):
        backup=self.engine.backup(True)
        self.library.favorites.save(1,555,'e-hentai.org')
        save_json(self.data/'tag-translations.json',{'data':[]})
        original_translation=digest_file(self.data/'tag-translations.json')
        ready=self.engine.prepare_restore(backup['path'],True)
        calls=[]
        def reload():
            library=Catalog(self.catalog)
            with library.favorites.connection() as db:calls.append(db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0])
            if len(calls)==1:raise RuntimeError('restore reload failed')
        with self.assertRaisesRegex(RuntimeError,'restore reload failed'):self.engine.restore(ready['id'],reload)
        self.assertEqual(calls,[37,555])
        self.assertEqual(digest_file(self.data/'tag-translations.json'),original_translation)
        self.assertFalse((self.data/'restore-swap.json').exists())

    def test_restart_rolls_back_interrupted_restore_including_new_files(self):
        stage=self.data/'.maintenance/restore-crash'
        (stage/'incoming').mkdir(parents=True);(stage/'previous').mkdir()
        path=self.data/'favorites.sqlite3'
        checkpoint(path)
        original=digest_file(path)
        path.rename(stage/'previous/favorites.sqlite3')
        replacement=type(self.library.favorites)(path);replacement.save(1,222,'e-hentai.org')
        (self.data/'tag-translations-info.json').write_text('{}',encoding='utf-8')
        save_json(self.data/'restore-swap.json',{'stage':str(stage),'state':'planned','files':[{'name':'favorites.sqlite3','had_original':True},{'name':'tag-translations-info.json','had_original':False}]})
        self.assertIsNotNone(recover_import(self.catalog))
        self.assertEqual(digest_file(path),original)
        self.assertFalse((self.data/'tag-translations-info.json').exists())

    def test_directory_picker_handles_selection_cancellation_and_failure(self):
        from subprocess import CompletedProcess
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        for selected in ('',str(self.root/'backups')):
            with patch('maintenance.subprocess.run',return_value=CompletedProcess([],0,json.dumps({'path':selected}),'')) as run:
                self.assertEqual(manager.choose_directory('backup')['path'],selected)
                self.assertEqual(run.call_args.args[0][-1],'backup')
        with patch('maintenance.subprocess.run',return_value=CompletedProcess([],1,'','missing Tk')):
            with self.assertRaisesRegex(ValueError,'直接粘贴'):manager.choose_directory('restore')
        self.assertFalse(manager.picker_lock.locked())
        with self.assertRaises(ValueError):manager.choose_directory('unknown')
        manager.close()

    def test_web_maintenance_page_settings_and_restore(self):
        backup=self.engine.backup()
        server=Server(('127.0.0.1',0),self.library)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        root=f'http://127.0.0.1:{server.server_port}'
        def post(name,payload):
            request=Request(root+'/api/maintenance/'+name,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json','X-Catalog-Token':server.action_token,'Origin':root})
            with urlopen(request) as response:return json.load(response)
        try:
            for page in ('/maintenance','/maintenance/'):
                with urlopen(root+page) as response:self.assertIn('导入已有备份',response.read().decode())
            post('settings',{'backup_directory':str(self.root/'custom backups')})
            self.assertEqual(server.maintenance.engine.backups,self.root/'custom backups')
            self.library.favorites.save(1,555,'e-hentai.org')
            post('prepare-restore',{'path':backup['path']});server.maintenance.thread.join(timeout=10)
            ready=server.maintenance.status()['prepared_restore']
            self.assertIsNotNone(ready)
            post('restore',{'prepared_id':ready['id']});server.maintenance.thread.join(timeout=10)
            self.assertEqual(server.maintenance.status()['phase'],'completed')
            with urlopen(root+'/api/records') as response:self.assertEqual(json.load(response)['items'][0]['favorite_count'],37)
            self.assertIs(server.collector.store,server.catalog.favorites)
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_busy_maintenance_blocks_stop_and_queued_auto_backup_keeps_task_history(self):
        manager=MaintenanceManager(self.engine,nullcontext,lambda:None)
        manager.configure(True)
        entered,release=threading.Event(),threading.Event()
        original=self.engine.backup
        def slow_backup(*args,**kwargs):
            entered.set();release.wait(timeout=3)
            return original(*args,**kwargs)
        self.engine.backup=slow_backup
        try:
            started=manager.start('backup')
            self.assertTrue(entered.wait(timeout=2))
            with self.assertRaisesRegex(ValueError,'维护任务'):manager.reserve_stop()
            manager.on_collection_completed(9)
            release.set()
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                if manager.thread:manager.thread.join(timeout=0.1)
                state=manager.status()
                if not state['busy'] and len(state['recent_tasks'])==2:break
            state=manager.status()
            self.assertEqual(len(state['recent_tasks']),2)
            self.assertEqual(state['recent_tasks'][0]['id'],started['requested_id'])
            self.assertEqual(state['recent_tasks'][0]['phase'],'completed')
            self.assertEqual(len(self.engine.list_backups()),2)
        finally:
            release.set();manager.close()

    def test_web_import_keeps_server_and_collector_session(self):
        self.archive()
        server=Server(('127.0.0.1',0),self.library)
        server.collector.configure({'host':'e-hentai.org'})
        server.collector.verified=True
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        root=f'http://127.0.0.1:{server.server_port}'
        def post(name,payload):
            request=Request(root+'/api/maintenance/'+name,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json','X-Catalog-Token':server.action_token,'Origin':root})
            with urlopen(request) as response:return json.load(response)
        try:
            with redirect_stdout(io.StringIO()):
                post('prepare',{});server.maintenance.thread.join(timeout=10)
            ready=server.maintenance.status()['prepared']
            self.assertIsNotNone(ready)
            self.assertEqual(server.catalog.status()['gallery_count'],2)
            post('apply',{'prepared_id':ready['id']});server.maintenance.thread.join(timeout=10)
            self.assertEqual(server.maintenance.status()['phase'],'completed')
            with urlopen(root+'/api/status') as response:self.assertEqual(json.load(response)['gallery_count'],3)
            self.assertTrue(server.collector.status()['configured'])
            self.assertTrue(server.collector.status()['verified'])
            self.assertEqual(server.catalog.search({'tag':['language:english']})['favorite_coverage']['known'],1)
            backups=server.maintenance.status()['backup_summary']['total']
            self.archive(count=4,posted=300)
            with redirect_stdout(io.StringIO()):
                post('prepare',{});server.maintenance.thread.join(timeout=10)
            ready=server.maintenance.status()['prepared']
            with self.assertRaises(HTTPError) as failure:
                post('apply',{'prepared_id':ready['id'],'create_backup':'false'})
            self.assertEqual(failure.exception.code,400);failure.exception.close()
            post('apply',{'prepared_id':ready['id'],'create_backup':False});server.maintenance.thread.join(timeout=10)
            state=server.maintenance.status()
            self.assertEqual(state['phase'],'completed')
            self.assertIsNone(state['result']['backup'])
            self.assertEqual(state['backup_summary']['total'],backups)
            self.assertEqual(server.catalog.status()['gallery_count'],4)
            self.assertTrue(server.collector.status()['configured'])
            with self.assertRaises(HTTPError) as failure:
                urlopen(Request(root+'/api/maintenance/stop',data=b'{}',headers={'Content-Type':'application/json'}))
            self.assertEqual(failure.exception.code,403);failure.exception.close()
            self.assertTrue(post('stop',{})['stopping'])
            thread.join(timeout=3);self.assertFalse(thread.is_alive())
        finally:
            if thread.is_alive():server.shutdown()
            server.server_close();thread.join()


if __name__=='__main__':unittest.main()
