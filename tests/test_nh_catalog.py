"""Exercise cross-site links using a synthetic catalog and mocked public metadata."""
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import hashlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest

from app import Catalog, Server
from maintenance import LibraryMaintenance
import nh_catalog as nh
from test_desktop import make_library


HEADER = "ID,EN_TITLE,JP_TITLE,PAGES,LANGUAGE,ARTIST,GROUP_NAME\n"
JAN = (HEADER + '71,Harbor 01,港口 01,28,"translated, chinese",Blue,Circle\n'
       '72,Harbor 01,港口 01,28,japanese,Blue,Circle\n').encode()
FEB = (HEADER + '73,Harbor 02,港口 02,36,chinese,Blue,Circle\n').encode()
REV = "b"*40


def example(root):
    path = make_library(root)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            DELETE FROM gid_tid;
            DELETE FROM tag;
            DELETE FROM gallery;
            INSERT INTO gallery VALUES
              (1,'abcdef0123','[Blue] Harbor 01 [Chinese]','港口 01','Manga',200,28,'4.9',0,0,0),
              (2,'abcdef0123','Harbor 02 & More','港口 02','Manga',201,32,'4.5',0,0,0),
              (3,'abcdef0123','Harbor 03','港口 03','Manga',202,30,'4.7',0,0,0);
            INSERT INTO tag VALUES(1,'language:chinese'),(2,'artist:blue');
            INSERT INTO gid_tid VALUES(1,1),(1,2),(2,1),(2,2),(3,1),(3,2);
        """)
    catalog = Catalog(path)
    catalog.favorites.save(2, 22, "e-hentai.org")
    catalog.favorites.save(3, 18, "exhentai.org")
    return catalog


def manifest(files, revision=REV):
    rows = []
    for month, data in files.items():
        blob = hashlib.sha1(f"blob {len(data)}\0".encode()+data, usedforsecurity=False).hexdigest()
        rows.append({"path":f"by_month/{month}.csv", "type":"blob", "sha":blob, "size":len(data)})
    return json.dumps({"tree":rows, "sha":revision}).encode()


def mock_source(url, limit):
    files = {"2026-01":JAN, "2026-02":FEB}
    if url == nh.TREE:
        return manifest(files)
    return files[url.rsplit("/",1)[1][:-4]]


def dated_source(url, limit):
    files = {month: data.replace(b"GROUP_NAME\n", b"GROUP_NAME,UPLOAD_DATE,FORMATTED_DATE\n")
             .replace(b",Circle\n", b",Circle,2016-03-01 02:57:10,2016-03-01 09:57:10\n")
             for month, data in [("2026-01", JAN), ("2026-02", FEB)]}
    return manifest(files) if url == nh.TREE else files[url.rsplit("/", 1)[1][:-4]]


class NHTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.catalog = example(self.root)
        self.index = nh.NHIndex(self.root/"data", None)
        self.addCleanup(self.index.close)

    def update(self, fetch=mock_source, phase="success"):
        with patch.object(self.index, "_fetch", side_effect=fetch):
            self.index.start()
            self.index.thread.join(7)
            result = self.index.status()
            self.assertEqual(result["phase"],phase,result)
            return result

    def test_matching_uses_title_pages_language_and_creator(self):
        self.assertEqual(self.update()["total"], 3)
        item = {"title":"ＨＡＲＢＯＲ   01","title_jpn":"港口 01","filecount":28,
                "tags":["language:chinese","artist:blue"]}
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(nh.match(item,db)["id"],71)
            for changes in ({"filecount":29},{"tags":["language:english"]},
                            {"tags":["language:chinese","artist:other"]},
                            {"tags":[]},{"title":"", "title_jpn":None}):
                self.assertNotIn("id", nh.match({**item,**changes},db))
            db.execute("DELETE FROM works WHERE id=71")
            self.assertEqual(nh.match({**item,"tags":["artist:blue"]},db)["id"],72)
            db.execute("INSERT INTO works SELECT 100,title,jp,pages,lang,artist,circle,month FROM works WHERE id=72")
            self.assertNotIn("id",nh.match({**item,"tags":["artist:blue","language:japanese"]},db))
        self.assertEqual(nh.normalize("A&amp;B"),"a&b")


    def check_archive(self, fetch=mock_source):
        with patch.object(self.index,"_fetch",side_effect=fetch) as source:
            self.index.start(check_only=True)
            self.index.thread.join(5)
            result=self.index.status()
            self.assertEqual(result["phase"],"success",result)
            self.assertEqual([args.args[0] for args in source.call_args_list],[nh.TREE])
            return result["archive_plan"]

    def test_manifest_only_then_explicit_confirmation_and_pinned_months(self):
        self.index.on_change=lambda:self.fail("checking must not schedule an index rebuild")
        plan=self.check_archive()
        self.assertEqual((plan["kind"],plan["added"],plan["download_size"]),
                         ("import",["2026-01","2026-02"],len(JAN)+len(FEB)))
        self.assertFalse(self.index.path.exists())
        self.assertFalse(self.index.path.with_suffix(".partial").exists())
        self.assertEqual(self.index.stop(plan["id"])["phase"],"cancelled")
        with self.assertRaisesRegex(ValueError,"失效"):self.index.start(plan_id=plan["id"])
        plan=self.check_archive()
        self.index.on_change=lambda:None
        with patch.object(self.index,"_fetch",side_effect=mock_source) as get:
            self.index.start(plan_id=plan["id"])
            self.index.thread.join(5)
        self.assertEqual(self.index.status()["total"],3)
        self.assertEqual([c.args[0] for c in get.call_args_list],
                         [f"{nh.RAW}/{REV}/by_month/{m}.csv" for m in plan["added"]])
        with self.assertRaisesRegex(ValueError,"失效"):self.index.start(plan_id=plan["id"])
        self.assertIsNone(self.check_archive())
        self.assertIsNone(self.check_archive(lambda *_:manifest({"2026-01":JAN,"2026-02":FEB},"a"*40)))

    def test_changed_months_resume_from_verified_partial_and_recheck_after_local_change(self):
        self.update()
        files={"2026-01":JAN,"2026-02":FEB.replace(b"36,",b"55,"),
               "2026-03":FEB.replace(b"73,",b"74,")}
        def latest(url,limit):
            if url==nh.TREE:return manifest(files,"c"*40)
            return files[url.rsplit("/",1)[1][:-4]]
        plan=self.check_archive(latest)
        self.assertEqual(plan["added"],["2026-03"])
        self.assertEqual(plan["changed"],["2026-02"])
        self.assertEqual(plan["download_size"],len(files["2026-02"])+len(files["2026-03"]))
        self.index.refresh()
        with self.assertRaisesRegex(ValueError,"变化"):self.index.start(plan_id=plan["id"])
        plan=self.check_archive(latest)
        def interrupted(url,limit):
            if url.endswith("03.csv"):self.index.stop()
            return latest(url,limit)
        with patch.object(self.index,"_fetch",side_effect=interrupted) as get:
            self.index.start(plan_id=plan["id"])
            self.index.thread.join(6)
        self.assertEqual(self.index.status()["phase"],"cancelled")
        self.assertEqual([x.args[0][-11:] for x in get.call_args_list],["2026-02.csv","2026-03.csv"])
        self.assertEqual(nh.metadata(self.index.path)["revision"],REV)
        plan=self.check_archive(latest)
        self.assertEqual(plan["download_count"],1)
        self.assertEqual(plan["download_size"],len(files["2026-03"]))
        with patch.object(self.index,"_fetch",side_effect=latest) as get:
            self.index.start(plan_id=plan["id"])
            self.index.thread.join(6)
        self.assertEqual(get.call_count,1)
        self.assertEqual(self.index.status()["total"],4)

    def test_missing_size_is_not_zero_and_busy_index_prevents_import(self):
        def unpriced(url,limit):
            doc=json.loads(mock_source(url,limit))
            doc["tree"][0].pop("size")
            return json.dumps(doc).encode()
        plan=self.check_archive(unpriced)
        self.assertIsNone(plan["download_size"])
        self.assertIn("大小暂不可用",self.index.status()["message"])
        self.index.indexing=True
        with self.assertRaisesRegex(ValueError,"索引"):self.index.start(plan_id=plan["id"])
        self.assertFalse(self.index.path.exists())
        self.index.indexing=False
        self.index.syncing=True
        with self.assertRaises(ValueError):self.index.start(plan_id=plan["id"])
        self.index.syncing=False

    def test_unreadable_local_catalog_is_not_replaced_by_history_check(self):
        self.index.path.write_bytes(b"not a readable database")
        self.index.refresh()
        with patch.object(self.index,"_fetch",side_effect=mock_source) as source:
            self.index.start(check_only=True)
            self.index.thread.join(5)
            self.assertEqual(self.index.status()["phase"],"failed")
            self.assertIn("保留现有资料",self.index.status()["message"])
            self.assertIsNone(self.index.status()["archive_plan"])
            source.assert_not_called()
        self.assertEqual(self.index.path.read_bytes(),b"not a readable database")

    def test_upload_date_is_utc_and_does_not_use_formatted_date_or_local_timezone(self):
        for stamp in ("1456801030", "2016-03-01 02:57:10", "2016-03-01T02:57:10Z",
                      "2016-03-01 09:57:10+07:00", " 2016-03-01T02:57:10.123 "):
            self.assertEqual(nh.upload_time(stamp), 1456801030)
        for stamp in ("", "0", "-2", "2016-02-30 22:00:01", "1955-01-01 00:00:00",
                      "2016-03-01", "2016-03-01T00:01:00+01:99", "2025-01-01 26:00:00", "1456801030000", "253402300800"):
            self.assertIsNone(nh.upload_time(stamp))
        self.update(dated_source)
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(db.execute("SELECT DISTINCT uploaded FROM nh_details").fetchall(),[(1456801030,)])

    def repair(self, fetch=dated_source, phase="success"):
        with patch.object(self.index, "_fetch", side_effect=fetch):
            self.index.start(dates_only=True)
            self.index.thread.join(8)
        result = self.index.status()
        self.assertEqual(result["phase"], phase, result)
        return result

    def test_repair_same_revision_preserves_collector_data_and_only_fills_local_ids(self):
        self.update()
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("PRAGMA user_version=2")
            db.execute("UPDATE nh_details SET status='active',favorites=0,checked_at=234,updated_at=234 WHERE id=71")
            db.execute("UPDATE nh_details SET uploaded=123 WHERE id=72")
            db.execute("DELETE FROM works WHERE id=73")
            db.execute("DELETE FROM nh_details WHERE id=73")
            db.execute("UPDATE info SET total=2")
            db.execute("INSERT INTO nh_smart_queue VALUES(1,71)")
            db.execute("INSERT INTO nh_state VALUES('job',?)", (json.dumps({"phase":"paused","next_page":2612}),))
            db.execute("DELETE FROM nh_dirty")
            db.execute("""CREATE TRIGGER protect_readings BEFORE UPDATE ON favorite_history
                BEGIN SELECT raise(ABORT,'a date is not a reading'); END""")
        self.index.refresh()
        urls = []
        result = self.repair(lambda url, n: urls.append(url) or dated_source(url, n))
        self.assertEqual((result["repaired"], result["remaining_dates"], result["missing_dates"]), (1,0,0))
        self.assertTrue(result["extended"])
        self.assertEqual(len(urls), 2)
        self.assertEqual(self.repair(lambda *_: self.fail("nothing to download"))["repaired"], 0)
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(db.execute("SELECT id,uploaded FROM nh_details ORDER BY id").fetchall(), [(71,1456801030),(72,123)])
            self.assertEqual(db.execute("SELECT * FROM favorite_history").fetchall(), [(71,234,0)])
            self.assertEqual(db.execute("SELECT * FROM nh_smart_queue").fetchall(),[(1,71)])
            self.assertEqual(db.execute("SELECT * FROM nh_dirty").fetchall(),[])
            self.assertEqual(json.loads(db.execute("SELECT value FROM nh_state WHERE key='job'").fetchone()[0])["next_page"],2612)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")

    def test_partial_repair_keeps_committed_month_and_resumes_without_reloading_it(self):
        self.update()
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("UPDATE works SET month=''")
            db.execute("DELETE FROM nh_details WHERE id=71")
        def interrupt(url, size):
            if url.endswith("02.csv"):
                self.index.stop()
            return dated_source(url, size)
        partial = self.repair(interrupt, "cancelled")
        self.assertEqual((partial["repaired"], partial["remaining_dates"]), (2,1))
        def damaged(url,size):
            self.assertFalse(url.endswith("01.csv"))
            return dated_source(url,size) if url==nh.TREE else b"bad"
        self.assertIn("校验",self.repair(damaged,"failed")["message"])
        self.index.close()
        self.index = nh.NHIndex(self.root/"data",None)
        self.addCleanup(self.index.close)
        def resume(url,size):
            self.assertFalse(url.endswith("01.csv"))
            return dated_source(url,size)
        self.assertEqual(self.repair(resume)["repaired"],1)
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM nh_details WHERE uploaded=1456801030").fetchone()[0],3)

    def test_repair_remembers_missing_ids_and_invalidates_only_affected_months(self):
        self.update(dated_source)
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("INSERT INTO works VALUES(91,'Added','','','','','','')")
        calls = []
        def fetch(url, n):
            calls.append(url.split("/")[-1])
            return dated_source(url, n)
        self.assertEqual(self.repair(fetch)["remaining_dates"], 1)
        self.assertEqual(len(calls), 3)
        calls.clear()
        self.assertIn("跳过 2", self.repair(fetch)["message"])
        self.assertEqual(len(calls), 1)
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("UPDATE nh_details SET uploaded=NULL WHERE id=71")
        calls.clear()
        self.assertEqual(self.repair(fetch)["repaired"], 1)
        self.assertEqual(calls[1:], ["2026-01.csv"])
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("UPDATE works SET id=92 WHERE id=91")
        calls.clear()
        self.assertEqual(self.repair(fetch)["remaining_dates"], 1)
        self.assertEqual(len(calls), 3)
        calls.clear()
        def change(url, n):
            data = fetch(url,n)
            if url == nh.TREE:
                items = json.loads(data)
                items["tree"][1]["sha"] = "a"*40
                return json.dumps(items).encode()
            return data
        self.assertIn("校验",self.repair(change,"failed")["message"])
        self.assertEqual(calls[1:], ["2026-02.csv"])

    def test_old_importer_rebuilds_same_revision_but_keeps_known_dates(self):
        self.update(dated_source)
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute("PRAGMA user_version=2")
            db.execute("UPDATE nh_details SET uploaded=CASE WHEN id=71 THEN 42 END")
        self.index.refresh()
        self.update(dated_source)
        with closing(sqlite3.connect(self.index.path)) as db:
            self.assertEqual(db.execute("SELECT uploaded FROM nh_details ORDER BY id").fetchall(),
                             [(42,), (1456801030,), (1456801030,)])

    def test_network_and_quota_fallback(self):
        def fetch(url, _):
            if url == nh.TREE:
                raise HTTPError(url,403,"quota",{},None)
            self.assertEqual(url,nh.DIRECTORY)
            return json.dumps({"currentOid":REV, "items":[{"path":"by_month/2026-01.csv"},
                {"path":"by_month/../../ignored.csv"}]}).encode()
        self.assertEqual(nh.read_manifest(fetch),(REV,{"2026-01":""}))
        with self.assertRaises(ValueError):
            nh.read_manifest(lambda *_: b"{}")
        response = io.BytesIO(b"synthetic")
        response.headers = {"Content-Length":"9"}
        with patch.object(nh,"network_urlopen",return_value=response) as opener:
            self.assertEqual(self.index._fetch(nh.DIRECTORY,500),b"synthetic")
            self.assertIs(opener.call_args.kwargs["network"],self.index.network)
            self.assertFalse(opener.call_args.args[0].has_header("Cookie"))

    def test_cancel_resume_and_no_change(self):
        def cancel(url, limit):
            if url.endswith("02.csv"):
                self.index.stop()
                self.index._check()
            return mock_source(url,limit)
        self.assertFalse(self.update(cancel,"cancelled")["available"])
        self.assertFalse(self.index.path.exists())
        def resume(url,limit):
            self.assertFalse(url.endswith("01.csv"))
            return mock_source(url,limit)
        self.assertTrue(self.update(resume)["available"])
        before = self.index.path.stat().st_mtime_ns
        def same(url,limit):
            self.assertEqual(url,nh.TREE)
            return mock_source(url,limit)
        self.update(same)
        self.assertEqual(self.index.path.stat().st_mtime_ns,before)

    def test_incremental_and_preserve_previous_on_failure(self):
        self.update()
        changed = FEB.replace(b"36,",b"32,")
        def newer(url,_):
            if url==nh.TREE:
                return manifest({"2026-01":JAN,"2026-02":changed},"c"*40)
            self.assertTrue(url.endswith("02.csv"))
            return changed
        self.assertTrue(self.update(lambda url,n: newer(url,n) if url==nh.TREE else b"invalid","failed")["available"])
        self.assertEqual(nh.metadata(self.index.path)["revision"],REV)
        self.assertEqual(self.update(newer)["revision"],"c"*40)
        self.assertEqual(nh.metadata(self.index.path)["total"],3)
        bad = b"<html>offline</html>"
        self.update(lambda url,_: manifest({"2026-03":bad},"e"*40) if url==nh.TREE else bad,"failed")
        self.assertEqual(nh.metadata(self.index.path)["revision"],"c"*40)

    def test_unavailable_index_does_not_block_search(self):
        self.index.path.write_bytes(b"broken")
        idx = nh.NHIndex(self.root/"data",None)
        items = self.catalog.search({"tag":["language:chinese"]})["items"]
        idx.resolve(items,self.catalog.favorites)
        self.assertEqual(len(items),3)
        self.assertTrue(all("nh" not in item for item in items))
        self.assertFalse(idx.status()["available"])
        self.update()
        self.index.resolve(items,self.catalog.favorites)
        self.assertTrue(all("nh" in item for item in items))

    def test_manual_link_survives_backup_restore_and_restart(self):
        self.update()
        engine = LibraryMaintenance(self.catalog.path, self.root)
        nh.bind(self.catalog,{"gid":2,"id":881})
        saved = {"site":"nhentai.net","mode":"search"}
        nh.preferences(self.catalog.favorites,saved)
        backup = engine.backup()
        nh.bind(self.catalog,{"gid":2,"id":None})
        ready = engine.prepare_restore(backup["path"])
        engine.restore(ready["id"])
        catalog = Catalog(self.catalog.path)
        idx = nh.NHIndex(self.root/"data",None)
        items = catalog.search({"tag":["language:chinese"]})["items"]
        idx.resolve(items,catalog.favorites)
        self.assertEqual(next(i["nh"]["override"] for i in items if i["gid"]==2),881)
        self.assertEqual(nh.preferences(catalog.favorites),saved)
        self.assertEqual(next(i for i in items if i["gid"]==1)["reading_state"],"watched")

    def test_http_options_bindings_and_no_source_redirect(self):
        server = Server(("127.0.0.1",0),self.catalog)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        base="http://127.0.0.1:"+str(server.server_port)
        def api(path,data=None,authorized=True):
            headers={"Content-Type":"application/json","X-Catalog-Token":server.action_token if authorized else "invalid"}
            with urlopen(Request(base+"/api/"+path, data=json.dumps(data).encode() if data is not None else None,
                                 headers=headers), timeout=5) as r:
                return json.load(r)
        self.assertFalse(api("nh/status")["available"])
        self.assertTrue(all("nh" not in i for i in api("search?tag=language:chinese")["items"]))
        with self.assertRaises(HTTPError) as r:
            api("nh/update",{},False)
        self.assertEqual(r.exception.code,403)
        r.exception.close()
        with patch.object(server.nh_index,"_fetch", side_effect=mock_source) as fetch:
            with self.assertRaises(HTTPError) as rejected:
                api("nh/update",{})
            self.assertEqual(rejected.exception.code,400)
            rejected.exception.close()
            fetch.assert_not_called()
            self.assertTrue(api("nh/check",{})["busy"])
            server.nh_index.thread.join(5)
            self.assertEqual(fetch.call_count,1)
            checked=api("nh/status")
            self.assertFalse(checked["available"])
            plan=checked["archive_plan"]
            self.assertEqual(plan["download_count"],2)
            self.assertTrue(api("nh/update",{"plan_id":plan["id"]})["busy"])
            server.nh_index.thread.join(5)
            self.assertEqual(fetch.call_count,3)
        self.assertEqual(api("nh/status")["total"],3)
        self.assertEqual(api("nh/preferences",{"mode":"auto","site":"nhentai.net"}),api("preferences")["title_links"])
        for action, invalid in (("bind",{"gid":1,"id":-55}), ("bind",{"gid":123456,"id":4}),
                                ("preferences",{"site":"invalid.test","mode":"auto"}),("update",{"url":"file"})):
            with self.assertRaises(HTTPError) as r:
                api("nh/"+action,invalid)
            self.assertEqual(r.exception.code,400)
            r.exception.close()
        for desired in (987,0,None):
            self.assertEqual(api("nh/bind",{"gid":1,"id":desired})["id"],desired)
            for route in ("search?tag=language:chinese","records"):
                item=next(i for i in api(route)["items"] if i["gid"]==1)
                self.assertEqual(item["nh"]["id"],71)
                self.assertEqual(item["nh"].get("override"),desired)
                if route=="records":
                    self.assertEqual(item["source_url"],"https://exhentai.org/g/1/abcdef0123/")
                    self.assertEqual(item["opened_count"],0)


if __name__ == "__main__":
    unittest.main()
