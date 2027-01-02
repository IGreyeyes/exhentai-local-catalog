"""E/EX queue timings. No URLs, request headers or response bodies are retained."""

from collections import defaultdict
from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3
import statistics
import threading
import time


DAY = 86400
RETENTION = 90 * DAY
# Chart width in minutes, by requested history length in hours.
RANGES = {1: 1, 6: 3, 24: 10, 168: 60, 720: 360, 2160: 720}
WINDOWS = (5, 30, 360)
BLOCK = 100
STREAK = 3
DEFAULT_GUARD = {"enabled": False, "threshold_ms": 1000}
COUNTS = ("active_ms", "retry_wait_ms", "requests", "saved", "retries", "network",
          "server", "limited", "unavailable", "other", "elapsed_ms")
SUMS = ", ".join(f"SUM({name}) AS {name}" for name in COUNTS)
EMPTY = dict.fromkeys(COUNTS, 0)


def guard_settings(values):
    if not isinstance(values, dict) or values.keys() != DEFAULT_GUARD.keys() or type(values["enabled"]) is not bool:
        raise ValueError("请同时指定降速保护开关和响应时间阈值。")
    if type(values["threshold_ms"]) is not int or not 100 <= values["threshold_ms"] <= 60000:
        raise ValueError("响应时间阈值须为 100～60,000 毫秒的整数。")
    return values.copy()


def _add(target, row):
    for key in COUNTS:
        target[key] += row[key]


def _stats(row, samples=None):
    count = row["saved"]
    active = row["active_ms"]
    row.update(mean_ms=round(row["elapsed_ms"] / count, 1) if count else None,
               per_hour=round(count * 3600000 / active) if active and row["requests"] else None,
               failures=row["requests"] - count)
    if samples is not None:
        samples.sort()
        row.update(median_ms=statistics.median(samples) if samples else None,
                   p95_ms=samples[math.ceil(len(samples)*.95)-1] if samples else None)
    return row


def _old_progress(path, since):
    """Only compare complete adjacent milestones inside a known, uninterrupted run."""
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.15)) as db:
        rows = db.execute("""SELECT at, title, reason, job, category FROM events
                             WHERE at>=? AND category IN ('任务','限流恢复','异常') ORDER BY id""", (since,))
        groups = {}
        profile = previous = None
        for at, title, reason, job, category in rows:
            if title == "开始或继续采集":
                match = re.fullmatch(r"(exhentai\.org|e-hentai\.org) · 间隔 ([0-9.]+) 秒", reason)
                profile = (match[1], float(match[2]), job) if match else None
                previous = None
                continue
            if not profile or job != profile[2]:
                continue
            marker = re.fullmatch(r"本次已成功采集 (\d+) 条", title)
            if not marker:
                previous = None
                if category == "异常" or title in ("手动结束任务", "手动暂停", "任务处理结束", "本轮结束，等待继续"):
                    profile = None
                continue
            value = int(marker[1])
            if previous and value == previous[0] + 100 and at > previous[1]:
                group = groups.setdefault(profile[:2], dict(host=profile[0], interval=profile[1],
                                                           start=previous[1], times=[]))
                group["times"].append(at-previous[1])
                group["end"] = at
            previous = value, at
    result = []
    for group in groups.values():
        times = group.pop("times")
        group.update(blocks=len(times), median_seconds=statistics.median(times))
        result.append(group)
    return result


class CollectorPerformance:
    """A single queue writer. Current minute stays in memory until rollover or stop."""

    def __init__(self, diagnostic_path, guard=None, *, clock=time):
        self.clock = clock
        self.lock = threading.RLock()
        self.diagnostics = Path(diagnostic_path).resolve()
        self.path = self.diagnostics.with_name("collector-performance.sqlite3")
        self.guard = (guard or DEFAULT_GUARD).copy()
        self.profile = self.bucket = self.last = None
        self.phase = "idle"
        self.warning = ""
        self._prepared = False
        self._pruned = 0
        self._reference = None
        self._reset_blocks()

    def _reset_blocks(self):
        self.block = []
        self.streak = 0
        self.last_median = None

    def configure(self, guard):
        with self.lock:
            if self.guard != guard:
                self.guard = guard.copy()
                self._reset_blocks()

    def _reference_rows(self, now):
        if self._reference is None:
            try:
                self._reference = _old_progress(self.diagnostics, now-RETENTION)
            except (sqlite3.Error, OSError, ValueError, OverflowError):
                self._reference = []
        return [item for item in self._reference if item["start"] >= now-RETENTION]

    def _open(self, now):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600)
            self._prepared = False
        db = sqlite3.connect(self.path, timeout=.2)
        try:
            if not self._prepared:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(f"""
                    CREATE TABLE IF NOT EXISTS minutes(
                        minute INTEGER, host TEXT, interval REAL,
                        {', '.join(name+' INTEGER' for name in COUNTS)}, samples TEXT);
                    CREATE INDEX IF NOT EXISTS minute_time ON minutes(minute);
                    CREATE TABLE IF NOT EXISTS events(
                        at INTEGER, host TEXT, interval REAL, kind TEXT, value INTEGER);
                    CREATE INDEX IF NOT EXISTS event_time ON events(at);
                    CREATE TABLE IF NOT EXISTS reference(id INTEGER PRIMARY KEY, data TEXT);
                """)
                if not db.execute("SELECT 1 FROM reference").fetchone():
                    db.execute("INSERT INTO reference VALUES(1,?)",
                               (json.dumps(self._reference_rows(now)),))
                db.commit()
                self._prepared = True
            if now >= self._pruned + 3600:
                db.execute("DELETE FROM minutes WHERE minute < ?", (now-RETENTION,))
                db.execute("DELETE FROM events WHERE at < ?", (now-RETENTION,))
                record = db.execute("SELECT data FROM reference WHERE id=1 AND data!='[]'").fetchone()
                if record:
                    kept = [r for r in json.loads(record[0]) if r["start"] >= now-RETENTION]
                    db.execute("UPDATE reference SET data=? WHERE id=1", (json.dumps(kept),))
                db.commit()
                self._pruned = now
            return db
        except Exception:
            db.close()
            raise

    def _write(self, kind=None, value=0):
        now = int(self.clock.time())
        try:
            with closing(self._open(now)) as db, db:
                if kind:
                    db.execute("INSERT INTO events VALUES(?,?,?,?,?)", (now, *self.profile, kind, value))
                else:
                    b = self.bucket
                    db.execute(f"""INSERT INTO minutes(minute,host,interval,{','.join(COUNTS)},samples)
                                  VALUES(:minute,:host,:interval,{','.join(':'+k for k in COUNTS)},:samples)""",
                               {**b, "samples": json.dumps(sorted(b["samples"]), separators=(",", ":"))})
        except (sqlite3.Error, OSError, OverflowError, ValueError, KeyError, TypeError):
            self.warning = "部分性能记录未写入，请检查日志目录权限和磁盘空间。队列仍按既有策略采集。"

    def _new_minute(self, minute):
        self.bucket = dict(EMPTY, minute=minute, host=self.profile[0], interval=self.profile[1], samples=[])

    def _advance(self):
        # Charge work to the minutes in which it happened, including long retries.
        # The monotonic clock prevents wall clock corrections fabricating work.
        now = int(self.clock.time()*1000)
        stamp = self.clock.monotonic()
        elapsed = max(0, round((stamp-self.tick)*1000))
        self.tick = stamp
        minute = now // 60000 * 60
        if self.bucket["minute"] != minute and (minute < self.bucket["minute"] or
                abs(now - self.wall - elapsed) > 2000):
            self._write()
            self._new_minute(minute)
        self.wall = now
        while self.bucket["minute"] < minute:
            remaining = now - (self.bucket["minute"] + 60)*1000
            part = max(0, elapsed-remaining)
            self._charge(part)
            elapsed -= part
            self._write()
            self._new_minute(self.bucket["minute"]+60)
        self._charge(elapsed)

    def _charge(self, elapsed):
        self.bucket["active_ms"] += elapsed
        if self.waiting:
            self.bucket["retry_wait_ms"] += elapsed

    def before(self, host, interval):
        with self.lock:
            if self.bucket is None:
                self.profile = (host, interval)
                self.wall = int(self.clock.time()*1000)
                self.tick = self.clock.monotonic()
                self._new_minute(self.wall//60000*60)
                self._reset_blocks()
                self.phase = "collecting"
                self._write("start")
            else:
                self._advance()
            self.waiting = False

    def record(self, outcome, trace, *, retry=False, waiting=False):
        with self.lock:
            self._advance()
            elapsed = trace.get("elapsed", 0)
            self.last = {"at_ms": self.wall, "ms": elapsed, "outcome": outcome,
                         "status": trace.get("status"), "retry": bool(retry)}
            self.waiting = waiting
            b = self.bucket
            b["requests"] += 1
            b["retries"] += int(bool(retry))
            b[outcome] += 1
            if outcome == "limited":
                self._write("limited", trace.get("status") or 0)
            if outcome != "saved":
                return
            b["elapsed_ms"] += elapsed
            b["samples"].append(elapsed)
            self.block.append(elapsed)
            if len(self.block) == BLOCK:
                self.last_median = statistics.median(self.block)
                self.block.clear()
                if self.last_median >= self.guard["threshold_ms"]:
                    self.streak += 1
                    if self.streak in (1, STREAK):
                        self._write("slow" if self.streak == 1 else "sustained", self.last_median)
                elif self.streak:
                    self.streak = 0
                    self._write("normal", self.last_median)

    def suspend(self, phase="idle", until=0):
        with self.lock:
            if self.bucket is not None:
                self._advance()
                self._write()
                self._write(phase, int(until))
                self.bucket = None
            elif phase == "idle" and self.phase in ("resting", "cooldown"):
                self._write("idle")
            self._reset_blocks()
            self.phase = phase

    def should_pause(self):
        with self.lock:
            return self.guard["enabled"] and self.streak >= STREAK

    def state(self):
        with self.lock:
            return {"phase": self.phase, "warning": self.warning, "streak": self.streak,
                    "block_saved": len(self.block), "last_median_ms": self.last_median,
                    "guard": self.guard.copy(), "last": self.last}

    def report(self, hours=24, end=0):
        if hours not in RANGES or type(end) is not int or end < 0:
            raise ValueError("请选择有效的性能监测时段。")
        now = int(self.clock.time())
        latest = now//60*60+60
        if end and not latest-RETENTION < end <= latest:
            raise ValueError("请查看最近 90 天内的采集性能。")
        end = end//60*60 if end else latest
        start = max(latest-RETENTION, end-hours*3600)
        width = RANGES[hours]*60
        db = None
        try:
            with self.lock:
                if self.bucket is not None:
                    self._advance()
                state = self.state()
                profile = self.profile
                current = None
                if self.bucket:
                    current = {**self.bucket, "samples": self.bucket["samples"].copy()}
                if self.path.exists() and self.path.stat().st_size:
                    db = sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=.5)
                    db.row_factory = sqlite3.Row
                    db.execute("BEGIN")
                    row = db.execute("""SELECT host, interval FROM minutes WHERE minute>=?
                        ORDER BY minute DESC, rowid DESC LIMIT 1""", (latest-RETENTION,)).fetchone()
                    if row and not profile:
                        profile = tuple(row)
                reference = self._reference_rows(now) if not db else []
            if db:
                record = db.execute("SELECT data FROM reference WHERE id=1").fetchone()
                reference = [v for v in json.loads(record[0]) if v["start"] >= now-RETENTION] if record else []
            windows = self._recent(db, current, latest, profile)
            chart, comparison = self._history(db, current, start, end, width)
            events = []
            markers = []
            if db:
                events = [dict(r) for r in db.execute("""SELECT * FROM events WHERE at>=? AND at<?
                    ORDER BY at DESC, rowid DESC LIMIT 200""", (start, end))]
                # The visible journal is bounded, but keep earlier warnings on long charts.
                markers = [dict(r) for r in db.execute("""SELECT MIN(at) AS at,host,interval,kind
                    FROM events WHERE at>=? AND at<? AND kind IN ('sustained','limited')
                    GROUP BY (at-?)/?,host,interval,kind""", (start,end,start,width))]
            return {**state, "now": now, "start": start, "end": end, "latest": latest,
                    "step": width, "profile": profile, "windows": windows, "chart": chart,
                    "comparison": comparison, "events": events, "markers": markers, "reference": reference,
                    "earliest": latest-RETENTION}
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError):
            raise ValueError("无法读取采集性能记录，请检查日志目录权限、磁盘空间或稍后重试。") from None
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _recent(db, current, end, profile):
        totals = {m: {**EMPTY, "minutes": m, "times": []} for m in WINDOWS}
        rows = []
        if db and profile:
            rows = [dict(r) for r in db.execute("""SELECT * FROM minutes
                WHERE minute>=? AND minute<? AND host=? AND interval=?""",
                (end-max(WINDOWS)*60, end, *profile))]
            for row in rows:
                row["samples"] = json.loads(row["samples"])
        if current:
            rows.append(current)
        for row in rows:
            for m, total in totals.items():
                if end-m*60 <= row["minute"] < end:
                    _add(total, row)
                    total["times"].extend(row["samples"])
        return [_stats(item, item.pop("times")) for item in totals.values()]

    @staticmethod
    def _history(db, current, start, end, width):
        points = defaultdict(lambda: EMPTY.copy())
        if db:
            for row in db.execute(f"""SELECT (minute-?)/? AS slot, host, interval, {SUMS}
                    FROM minutes WHERE minute>=? AND minute<? GROUP BY slot,host,interval""",
                    (start, width, start, end)):
                _add(points[row["slot"], row["host"], row["interval"]], row)
        if current and start <= current["minute"] < end:
            _add(points[(current["minute"]-start)//width, current["host"], current["interval"]], current)
        chart = []
        totals = defaultdict(lambda: EMPTY.copy())
        for (slot, host, interval), row in sorted(points.items()):
            _add(totals[host, interval], row)
            chart.append(_stats(dict(row, at=start+slot*width, host=host, interval=interval)))
        comparison = [_stats(dict(totals[key], host=key[0], interval=key[1])) for key in sorted(totals)]
        return chart, comparison
