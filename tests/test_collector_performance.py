"""Isolated queue timing, rest boundaries, retention and monitoring controls."""
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
import json
import os
import sqlite3
import tempfile
import threading
import unittest

from app import Catalog, Server
from collector_diagnostics import CollectorDiagnostics
from collector_performance import CollectorPerformance, DAY, guard_settings
from favorites import Collector, RetryableFetch, GalleryUnavailable
from test_desktop import make_library


E = "e-hentai.org"
EX = "exhentai.org"


class Clock:
    def __init__(self):
        self.ms = 1800000000000
        self.shift = 0

    def time(self):
        return self.ms/1000 + self.shift

    def monotonic(self):
        return self.ms/1000

    def advance(self, seconds):
        self.ms += round(seconds*1000)


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.diag = CollectorDiagnostics(self.root/"data"/"catalog.sqlite3")
        self.clock = Clock()
        self.monitor = CollectorPerformance(self.diag.path, clock=self.clock)

    def request(self, ms, kind="saved", *, gap=.8, host=EX, retry=False, waiting=False, status=200):
        self.monitor.before(host, gap)
        self.clock.advance(ms/1000)
        self.monitor.record(kind, {"elapsed": ms, "status": status, "reason": "private-value"},
                            retry=retry, waiting=waiting)

    def test_empty_then_exact_statistics_and_clean_restart(self):
        first = self.monitor.report()
        self.assertEqual(first["chart"], [])
        self.assertIsNone(first["windows"][0]["p95_ms"])
        self.assertFalse(self.monitor.path.exists())
        for i in range(1,21):
            self.request(i*10)
            self.clock.advance(.8)
        self.request(5000, "network", status=None, waiting=True)
        self.clock.advance(10)
        self.request(900, "server", status=503, retry=True)
        self.request(360, "unavailable", status=404)
        snapshot = self.monitor.report()
        recent = snapshot["windows"][0]
        self.assertEqual((recent["requests"], recent["saved"], recent["failures"], recent["retries"]), (23,20,3,1))
        self.assertEqual((recent["mean_ms"], recent["median_ms"], recent["p95_ms"]), (105,105,190))
        self.assertEqual(recent["active_ms"], 34360)
        self.assertEqual(recent["retry_wait_ms"], 10000)
        self.assertEqual(recent["per_hour"], round(72000000/34360))
        self.assertEqual(snapshot["last"]["at_ms"], self.clock.ms)
        self.assertNotIn("private-value", json.dumps(snapshot))
        self.monitor.suspend()
        new = CollectorPerformance(self.diag.path, clock=self.clock)
        self.assertEqual(new.report()["windows"], snapshot["windows"])
        self.assertNotIn(b"private-value", self.monitor.path.read_bytes())
        self.assertEqual(self.monitor.path.parent, self.root/"logs")
        if os.name == "posix":
            self.assertEqual(self.monitor.path.stat().st_mode & 0o077, 0)

    def test_minutes_split_long_wait_no_double_charge_after_reads(self):
        self.request(200, "network", status=None, waiting=True)
        self.clock.advance(126)
        for _ in range(3):
            stats = self.monitor.report(1)
            self.assertEqual([r["active_ms"] for r in stats["chart"]], [60000,60000,6200])
        self.request(500, retry=True)
        self.monitor.suspend("resting", self.clock.time()+3600)
        self.clock.advance(3600)
        self.request(300)
        self.monitor.suspend()
        stats = self.monitor.report(6)
        self.assertEqual(stats["comparison"][0]["active_ms"], 127000)
        self.assertEqual(stats["comparison"][0]["retry_wait_ms"], 126000)
        self.assertEqual([r["saved"] for r in stats["windows"]], [1,1,2])
        self.assertEqual([e["kind"] for e in stats["events"]], ["idle","start","resting","start"])

    def test_same_minute_resume_and_switches_do_not_mix_hosts_or_intervals(self):
        for host, gap, ms in [(E, .8, 400), (E, .8, 420), (EX, 1, 700), (EX, .8, 600)]:
            self.request(ms, host=host, gap=gap)
            self.monitor.suspend()
        stats = self.monitor.report()
        self.assertEqual(stats["windows"][0]["median_ms"], 600)
        result = {(r["host"], r["interval"]):r["mean_ms"] for r in stats["comparison"]}
        self.assertEqual(result, {(E,.8):410, (EX,1):700, (EX,.8):600})
        self.assertEqual(len(stats["chart"]),3)
        self.assertEqual(sum(r["saved"] for r in stats["comparison"]),4)

    def test_recent_windows_have_real_percentiles_and_correct_age(self):
        for delay, times in [(0,[100]),(6*60,[80]*20),(25*60,[200,300])]:
            self.clock.advance(delay)
            for v in times:
                self.request(v)
            self.monitor.suspend()
        stats=self.monitor.report()
        self.assertEqual([r["saved"] for r in stats["windows"]], [2,22,23])
        self.assertEqual([r["median_ms"] for r in stats["windows"]], [250,80,80])
        self.assertEqual([r["p95_ms"] for r in stats["windows"]], [300,200,200])
        self.clock.advance(6*3600)
        self.assertTrue(all(r["mean_ms"] is None for r in self.monitor.report()["windows"]))

    def test_history_ranges_and_retention(self):
        t0=int(self.clock.time())
        self.request(300)
        self.monitor.suspend()
        self.clock.advance(2*DAY)
        self.request(800)
        self.monitor.suspend()
        self.assertEqual(self.monitor.report(24, t0+DAY)["comparison"][0]["mean_ms"],300)
        self.assertEqual(self.monitor.report(24)["comparison"][0]["mean_ms"],800)
        self.assertEqual(self.monitor.report(168)["comparison"][0]["saved"],2)
        self.clock.advance(89*DAY)
        self.request(100)
        self.monitor.suspend()
        self.assertEqual(self.monitor.report(2160)["comparison"][0]["saved"],2)
        with closing(sqlite3.connect(self.monitor.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM minutes").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0],4)
        for values in [(0,0),(2,0),(24,-1),(24,t0),(24,int(self.clock.time())+120)]:
            with self.assertRaises(ValueError):
                self.monitor.report(*values)

    def test_clock_correction_never_manufactures_throughput_time(self):
        self.request(350)
        self.clock.shift+=7200
        self.request(450)
        self.monitor.suspend()
        rows=self.monitor.report()["comparison"]
        self.assertEqual(rows[0]["active_ms"],800)
        self.assertEqual(rows[0]["saved"],2)

    def test_long_history_keeps_limit_markers_older_than_the_visible_events(self):
        self.request(300, "limited", status=429)
        self.monitor.suspend("cooldown", self.clock.time()+120)
        self.clock.advance(2)
        self.monitor.suspend()
        self.assertEqual(self.monitor.report()["events"][0]["kind"],"idle")
        with closing(sqlite3.connect(self.monitor.path)) as db,db:
            db.executemany("INSERT INTO events VALUES(?,?,?,?,?)", [
                (self.clock.time()+n,EX,.8,"start",0) for n in range(201)])
        self.clock.advance(300)
        result = self.monitor.report(2160)
        self.assertEqual(len(result["events"]),200)
        self.assertTrue(all(e["kind"]=="start" for e in result["events"]))
        self.assertEqual([e["kind"] for e in result["markers"]],["limited"])

    def test_old_log_estimate_requires_known_contiguous_markers_and_survives_rotation(self):
        def log(seconds,title,why=""):
            with patch("collector_diagnostics.time.time",return_value=self.clock.time()+seconds):
                self.diag.record("任务",title,reason=why,job=5)
        def group(at,n):
            log(at, f"本次已成功采集 {n} 条")
        group(-1300,100)
        group(-1100,200)
        log(-900,"开始或继续采集","exhentai.org · 间隔 0.8 秒")
        group(-899,1)
        group(-700,100)
        group(-568,200)
        log(-560,"定时休息开始")
        log(-350,"休息结束，继续采集")
        group(-300,300)
        group(-160,400)
        group(-10,600)
        report=self.monitor.report()
        self.assertEqual(len(report["reference"]),1)
        old=report["reference"][0]
        self.assertEqual((old["host"],old["interval"],old["blocks"],old["median_seconds"]),(EX,.8,2,136))
        self.assertEqual(report["comparison"],[])
        self.request(350)
        self.monitor.suspend()
        with closing(sqlite3.connect(self.diag.path)) as db,db:
            db.execute("DELETE FROM events")
        restored=CollectorPerformance(self.diag.path, clock=self.clock)
        self.assertEqual(restored.report()["reference"],[old])
        self.clock.advance(91*DAY)
        self.assertFalse(restored.report()["reference"])

    def test_warning_guard_median_outliers_recovery_and_scheduled_rest(self):
        for elapsed in [20000]+[500]*99:
            self.request(elapsed)
        self.assertEqual(self.monitor.state()["streak"],0)
        for _ in range(300):
            self.request(1200)
        self.assertFalse(self.monitor.should_pause())
        self.assertEqual(self.monitor.state()["streak"],3)
        for _ in range(100):
            self.request(300)
        self.assertEqual(self.monitor.state()["streak"],0)
        self.assertEqual([r["kind"] for r in self.monitor.report()["events"]][:3],["normal","sustained","slow"])
        self.monitor.configure({"enabled":True,"threshold_ms":900})
        for _ in range(200):
            self.request(900)
        self.monitor.suspend("resting",self.clock.time()+60)
        self.clock.advance(60)
        for _ in range(100):
            self.request(900)
        self.assertFalse(self.monitor.should_pause())
        self.assertEqual(self.monitor.state()["streak"],1)
        self.monitor.configure({"enabled":True,"threshold_ms":1100})
        self.assertEqual(self.monitor.state()["streak"],0)
        self.assertFalse(self.monitor.should_pause())

    def test_bad_settings_and_broken_log_do_not_change_collection(self):
        for value in ("1",1,0,None):
            with self.assertRaises(ValueError):
                guard_settings({"enabled":value,"threshold_ms":500})
        for value in (True,None,99,"500",60001,500.1):
            with self.assertRaises(ValueError):
                guard_settings({"enabled":True,"threshold_ms":value})
        self.monitor.path=self.root/"not-a-directory"/"log.sqlite3"
        self.monitor.path.parent.write_text("fixture", encoding="utf-8")
        self.request(250)
        self.assertTrue(self.monitor.state()["warning"])
        self.assertFalse(self.monitor.should_pause())
        self.monitor.suspend()


class QueuePerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=make_library(tmp.name)
        with closing(sqlite3.connect(self.path)) as db,db:
            for n in range(2,6):
                db.execute("INSERT INTO gallery VALUES(?,'abcdef0123','Test','','Non-H',1,10,'4.0',0,0,0)",(n,))
        self.catalog=Catalog(self.path)
        self.calls=[]
        self.collector=Collector(self.catalog, self.fetch)
        self.addCleanup(self.collector.close)
        self.collector.configure({"host":E,"interval":.8,"collection_mode":"rating_full"})
        self.collector.verified=True

    def fetch(self,settings,gid,token):
        self.calls.append(gid)
        return 88

    def run_queue(self,resume=False):
        worker=self.collector
        plan=worker.preview({}, "resume" if resume else "start")
        if resume:worker.resume(preview_id=plan["preview_id"])
        else:worker.start({},plan["preview_id"])
        worker.thread.join(15)
        self.assertFalse(worker.thread.is_alive())
        return worker.status()["job"]

    def test_guard_pauses_after_save_and_resume_keeps_interval_and_queue(self):
        settings={"enabled":True,"threshold_ms":1000}
        self.collector.configure_performance(settings)
        original=self.collector._fetch
        def slow_fetch(*args):
            result=original(*args)
            args[-1].update(status=200,elapsed=1500)
            return result
        with patch("collector_performance.BLOCK",1), patch.object(self.collector,"_fetch",side_effect=slow_fetch), \
                patch.object(self.collector,"_wait_for_request",return_value=True):
            job=self.run_queue()
        self.assertEqual((job["state"],job["succeeded"],job["pending"]),("paused",3,1))
        self.assertIn("降速保护",job["message"])
        self.assertEqual(self.calls,[5,4,3])
        self.assertEqual(self.collector.performance.report()["events"][0]["kind"],"guard")
        self.collector.close()
        self.collector=Collector(self.catalog,self.fetch)
        self.addCleanup(self.collector.close)
        state=self.collector.status()
        self.assertEqual(state["performance"]["guard"],settings)
        self.assertFalse(state["configured"])
        self.assertEqual(state["job"]["state"],"paused")
        self.assertEqual(state["interval"],.8)
        self.collector.configure({"host":E,"collection_mode":"rating_full"})
        self.collector.verified=True
        self.assertEqual(self.run_queue(True)["state"],"completed")
        self.assertEqual(self.calls,[5,4,3,2])
        self.assertEqual(self.collector.performance.report()["comparison"][0]["saved"],4)

    def test_failed_attempts_are_distinct_from_retries_and_cached_work(self):
        def fetch(settings,gid,token):
            self.calls.append(gid)
            if len(self.calls)==1:
                raise RetryableFetch("test")
            if len(self.calls)==2:
                settings["_trace"]["status"]=503
                raise RetryableFetch("test")
            if len(self.calls)==4:
                raise GalleryUnavailable("test")
            return 5
        self.collector.fetcher=fetch
        with patch.object(self.collector,"_wait_for_request",return_value=True):
            job=self.run_queue()
        stats=self.collector.performance.report()["windows"][0]
        self.assertEqual(job["state"],"completed_with_errors")
        self.assertEqual((stats["requests"],stats["saved"],stats["retries"]),(6,3,2))
        self.assertEqual((stats["network"],stats["server"],stats["unavailable"]),(1,1,1))
        self.assertEqual(stats["limited"],0)

    def test_manual_verification_is_not_a_sample_and_storage_failure_is_visible(self):
        self.collector.verify({})
        self.assertEqual(self.collector.performance.report()["comparison"],[])
        self.collector.performance.path=self.path/"invalid"
        with patch.object(self.collector,"_wait_for_request",return_value=True):
            job=self.run_queue()
        self.assertEqual(job["state"],"completed")
        self.assertTrue(self.collector.status()["performance"]["warning"])

    def test_dashboard_api_validates_times_and_protects_guard(self):
        server=Server(("127.0.0.1",0),self.catalog)
        thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.01},daemon=True)
        thread.start()
        self.addCleanup(thread.join,5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener=build_opener(ProxyHandler({}))
        base=f"http://127.0.0.1:{server.server_port}"
        def read(query="",body=None,token=None):
            request=Request(base+"/api/collector/performance"+query,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Content-Type":"application/json","Origin":base,"X-Catalog-Token":token or ""})
            with opener.open(request,timeout=8) as response:
                return json.load(response)
        opts={"enabled":True,"threshold_ms":1300}
        self.assertFalse(read()["guard"]["enabled"])
        for query,body,token,status in [("?hours=-1",None,None,400),("?hours=6&hours=1",None,None,400),
                ("?host=bogus",None,None,400),("",opts,None,403),("",dict(opts,extra=True),server.action_token,400)]:
            with self.assertRaises(HTTPError) as error:
                read(query,body,token)
            self.assertEqual(error.exception.code,status)
            error.exception.close()
        self.assertEqual(read("",opts,server.action_token)["guard"],opts)
        self.assertEqual(read("?hours=6")["guard"],opts)
        self.assertFalse(server.collector.status()["busy"])
        for path in ("/collector-performance.js","/collector-performance.css"):
            with opener.open(base+path) as response:
                self.assertIn(b"collector-performance",response.read())


if __name__ == "__main__":
    unittest.main()
