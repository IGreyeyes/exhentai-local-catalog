"""Temporary catalog, tags beyond SQLite's usual parameter limit, and a mock collector."""
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import json
import sqlite3
import tempfile
import threading
import unittest

from app import Catalog, Server


class ExclusionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.path = Path(folder.name) / "catalog.sqlite3"
        with closing(sqlite3.connect(cls.path)) as db:
            db.executescript("""
                CREATE TABLE gallery(gid INTEGER PRIMARY KEY, token TEXT, title TEXT, title_jpn TEXT,
                    category TEXT, posted INTEGER, filecount INTEGER, rating TEXT, removed INTEGER DEFAULT 0,
                    replaced INTEGER DEFAULT 0, expunged INTEGER DEFAULT 0);
                CREATE TABLE tag(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
                CREATE TABLE gid_tid(gid INTEGER, tid INTEGER, PRIMARY KEY(gid,tid));
                CREATE INDEX by_tag ON gid_tid(tid,gid);
                INSERT INTO tag VALUES(1,'language:english'), (2,'other:anthology');
                INSERT INTO gid_tid VALUES(1,1),(1,100),(2,1),(2,33099),(3,1),(3,2),(4,1);
            """)
            db.executemany("INSERT INTO tag VALUES (?,?)", ((100+i, f"artist:abc {i:05d}") for i in range(33000)))
            db.executemany("INSERT INTO gallery(gid,token,title,title_jpn,category,posted,filecount,rating) "
                           "VALUES(?,'abcdef0123','Book','','Non-H',1,8,'4.0')", [(i,) for i in range(1,6)])
            db.commit()
        cls.catalog = Catalog(cls.path)
        for gid in (1, 2, 3, 4, 5, 99):
            cls.catalog.favorites.save(gid, gid, "e-hentai.org")
        cls.server = Server(("127.0.0.1", 0), cls.catalog)
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.opener = build_opener(ProxyHandler({}))

    def api(self, path, payload=None, authorized=True):
        headers = {"Content-Type":"application/json", "Origin":self.url}
        if authorized:
            headers["X-Catalog-Token"] = self.server.action_token
        body = None if payload is None else json.dumps(payload).encode()
        request = Request(self.url + "/api/" + path, body, headers)
        with self.opener.open(request, timeout=20) as response:
            return json.load(response)

    def test_bulk_exclusion_across_all_pages_count_search_records_and_plan(self):
        data = self.api("tags/exclusions", {"all":{"namespace":"artist", "q":"ABC", "initial":"A", "sort":"az"}})
        self.assertEqual((data["count"], data["tags"]), (33000, []))
        params = "tag=language:english&exclude_set=" + data["key"]
        self.assertEqual(self.api("search/count?" + params)["total"], 2)
        for endpoint in ("search", "records"):
            page = self.api(endpoint + "?" + params + "&limit=1&page=2")
            self.assertEqual((page["total"], page["items"][0]["gid"], page["exclude_count"]), (2, 3, 33000))
            self.assertLess(len(page["tag_labels"]), 10)
        later = self.api("tags/browse?namespace=artist&page=500&exclude_set=" + data["key"])
        self.assertTrue(all(item["excluded"] for item in later["items"]))
        changed = self.api("tags/exclusions", {"base":data["key"], "remove":["artist:abc 32999"]})
        self.assertEqual(changed["count"], 32999)
        self.assertEqual(self.api("search/count?tag=language:english&exclude_set=" + changed["key"])["total"], 3)
        self.assertEqual(self.api("search/count?" + params)["total"], 2)
        self.assertEqual(self.api("preferences")["tag_blacklist"], [])
        canonical, where, args = self.catalog.collection_plan({"tag":["language:english"], "exclude_set":[data["key"]]})
        self.assertEqual(len(canonical["exclude_tag"]), 33000)
        self.assertEqual(Catalog(self.path).collection_plan(canonical), (canonical, where, args))
        self.assertEqual(self.catalog.search(canonical)["total"], 2)

    def test_all_keeps_includes_and_merges_existing_selections(self):
        data = self.api("tags/exclusions", {"add":["other:anthology"], "keep":["artist:abc 00000"],
                                           "all":{"q":"artist:abc 000", "initial":"a"}})
        self.assertEqual((data["count"], data["skipped"]), (100, 1))
        included = self.api("search?tag=artist:abc+00000&exclude_set=" + data["key"])
        self.assertEqual(included["total"], 1)
        merged = self.api("tags/exclusions", {"base":data["key"], "all":{}})
        self.assertEqual(merged["count"], 33002)
        self.assertEqual(self.api("records?exclude_set=" + merged["key"])["total"], 2)
        self.assertEqual(self.api("search?title=Book&exclude_set=" + merged["key"])["total"], 1)

    def test_individual_selection_and_small_inline_lists(self):
        manual = [f"artist:abc {i:05d}" for i in range(2500)]
        small = self.api("tags/exclusions", {"add":manual[:16]})
        self.assertEqual((small["key"], small["tags"]), ("", manual[:16]))
        bulk = self.api("tags/exclusions", {"add":manual})
        self.assertEqual(self.api("records?tag=language:english&exclude_set=" + bulk["key"])["total"], 3)
        self.assertEqual(self.catalog.recorded({"exclude_tag":manual})["total"], 5)
        repeated = "&".join("exclude_tag=" + tag.replace(" ", "+") for tag in manual[:210])
        self.assertEqual(self.api("records?" + repeated)["exclude_count"], 210)
        with self.assertRaisesRegex(ValueError, "包含 12"):
            self.catalog.selection({"tag":manual[:13]})
        with self.assertRaisesRegex(ValueError, "同时包含和排除"):
            self.catalog.selection({"tag":manual[:1], "exclude_set":[bulk["key"]]})
        with self.assertRaisesRegex(ValueError, "已失效"):
            Catalog(self.path).recorded({"exclude_set":[bulk["key"]]})

    def test_bad_requests_never_broaden_the_filter(self):
        for payload in ({"all":{"namespace":"invalid"}}, {"all":{"initial":"AB"}}, {"base":"missing"},
                        {"add":["missing:tag"]}, {"all":{"page":"2"}}, {"remove":"bad"}):
            with self.assertRaises(HTTPError) as raised:
                self.api("tags/exclusions", payload)
            self.assertEqual(raised.exception.code, 400)
            raised.exception.close()
        with self.assertRaises(HTTPError) as raised:
            self.api("tags/exclusions", {"all":{}}, authorized=False)
        self.assertEqual(raised.exception.code, 403)
        raised.exception.close()

    def test_collector_receives_only_matches_and_retains_resolved_names(self):
        data = self.api("tags/exclusions", {"all":{"namespace":"artist"}})
        self.api("collector/settings", {"host":"e-hentai.org","collection_mode":"full","refresh_days":1})
        with self.catalog.favorites.connection() as db:
            db.execute("UPDATE favorites SET checked_at=1")
        collector = self.server.collector
        received = []
        collector.fetcher = lambda settings, gid, token: received.append(gid) or 12
        collector.verified = True
        collector.settings.update(interval=0.00001)
        params = {"query":"tag=language:english&exclude_set=" + data["key"]}
        preview = self.api("collector/preview", params)
        self.assertEqual(preview["pending"], 2)
        self.assertEqual(preview["query"]["exclude_set"], [data["key"]])
        started = self.api("collector/start", {**params, "preview_id":preview["preview_id"]})
        self.assertEqual(started["job"]["query"]["exclude_set"], [data["key"]])
        collector.thread.join(timeout=10)
        self.assertEqual(received, [4, 3])
        self.assertEqual(self.api("collector")["job"]["query"]["exclude_set"], [data["key"]])
        saved = self.catalog.favorites.latest()["query"]
        self.assertEqual(len(saved["exclude_tag"]), 33000)
        self.assertEqual(Catalog(self.path).preview_count(saved)["total"], 2)
