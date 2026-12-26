"""Independently controlled, resumable N metadata collection."""
from contextlib import closing
import hashlib
from http.client import HTTPException
import json
import re
import sqlite3
import threading
import time
from urllib.error import HTTPError

from covers import nh_thumbnail, retry_delay
import nh_api
from nh_api import SourceError
from nh_catalog import metadata, normalize, prepare_tables, title_indexes


DAY = 86400
MODES = {"incremental": "增量更新", "history": "历史补全", "week": "刷新近 7 天",
         "month": "刷新近 30 天", "recent": "自定义刷新", "dates": "补齐上传时间"}
DEFAULT_WINDOWS = {"week": 7, "month": 30}
PERIODS = {"incremental": 6*3600, "month": 7*DAY, "week": DAY, "history": 6*3600}
DEFAULT_INTERVAL = 5
DEFAULT_BATCH = 50
PAGE_LIFETIME = 3600
HIDDEN_PROGRESS = {"last_ids", "fingerprints", "pending", "missing_tags", "samples"}


class Paused(Exception):
    pass


def save(db, key, value):
    db.execute("INSERT OR REPLACE INTO nh_state VALUES(?,?)",
               (key, json.dumps(value, ensure_ascii=False, separators=(",", ":"))))


def read_state(db):
    return {k: json.loads(v) for k, v in db.execute("SELECT key,value FROM nh_state")}


def new_job(kind, page, batch, automatic):
    return dict(kind=kind, phase="running", started_at=int(time.time()), next_page=page,
                pages=0, completed=0, scanned=0, added=0, observed=0, unavailable=0, overlap=0,
                batch=batch, automatic=automatic, message="正在准备采集…")


class NHCollector:
    def __init__(self, index):
        self.index = index
        self.lock = index.lock
        self.cancel = threading.Event()
        self.thread = None
        self.closed = False
        self.api_key = ""
        self.scheduled = False
        self.wait_until = 0
        self.last_request = 0
        self.current_index = None
        self.job = None
        self.control = {}
        self.error = ""
        self.run_start = self.elapsed = 0
        self.verification = {}

    def _load(self):
        # A successful archive update or restore replaces both the file and its summary.
        if self.current_index is self.index.info or self.index.collecting:
            return
        self.current_index = self.index.info
        self.job, self.control, self.error = None, {}, ""
        if not self.index.info.get("has_details"):
            return
        try:
            with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True)) as db:
                data = read_state(db)
            control, job = data.get("control", {}), data.get("job")
            if (not isinstance(control, dict) or not isinstance(control.get("last", {}), dict)
                    or (job is not None and (not isinstance(job, dict) or job["kind"] not in MODES))):
                raise ValueError()
            self.control, self.job = control, job
            if job and job["kind"] in DEFAULT_WINDOWS:
                # Old checkpoints always used the original 7/30-day presets.
                job.setdefault("days", DEFAULT_WINDOWS[job["kind"]])
            if self.job and self.job["phase"] == "running":
                self.job.update(phase="paused", message="上次采集中断，已保留断点。请核对访问设置后继续。")
        except (OSError, KeyError, ValueError, TypeError, sqlite3.Error):
            self.control, self.job = {}, None
            self.error = "N 站采集进度读取失败，请检查目录权限或恢复完整备份。"

    def _ready(self):
        self._load()
        if self.error:
            raise ValueError(self.error)
        if self.closed or self.index.closed:
            raise ValueError("服务正在关闭。")
        if self.index.collecting or self.index.state["busy"] or self.index.verifying or self.index.syncing:
            raise ValueError("N 站任务正在运行，请等任务结束或先暂停。")
        if not self.index.info["available"] and self.index.path.exists():
            raise ValueError("N 站目录损坏，请先重新下载或从完整备份恢复。")

    def _prepare(self):
        with closing(sqlite3.connect(self.index.path)) as db:
            prepare_tables(db)
            with db:
                if not self.index.info["available"]:
                    title_indexes(db)
                    db.execute("INSERT INTO info VALUES('',0,'')")
        self.index.info = self.current_index = metadata(self.index.path)

    def _due(self):
        stamps = self.control.get("last", {})
        return {kind: stamps.get(kind, 0) + period if kind in stamps else 0
                for kind, period in PERIODS.items()}

    def status(self):
        with self.lock:
            self._load()
            job = {k: v for k, v in self.job.items() if k not in HIDDEN_PROGRESS} if self.job else None
            if job:
                job["requests"] = job.get("requests",0)
                samples = self.job.get("samples",[])
                seconds = sum(sample[0] for sample in samples)
                scanned = sum(sample[1] for sample in samples)
                job["per_hour"] = round(scanned*3600/seconds) if seconds and scanned else None
                remaining = None
                if job["kind"] == "dates":
                    remaining = self.index.info.get("missing_dates")
                elif job["kind"] == "history" and job.get("pages"):
                    remaining = max(0, job["pages"] - job["next_page"] + 1)
                    if job["batch"]:
                        remaining = min(remaining,max(0,job["batch"]-job["completed"]))
                job["remaining"] = remaining
                job["eta"] = None
                if self.index.collecting and samples and remaining is not None:
                    wait = max(0, max(self.wait_until, self.control.get("cooldown",0)) - time.time())
                    job["eta"] = round(seconds / len(samples) * remaining + wait)
            recent = []
            if self.index.info.get("known"):
                with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True)) as db:
                    recent = [{"id": nid, "title": title, "favorites": count} for nid,title,count in db.execute(
                        """SELECT id,coalesce(nullif(english,''),japanese),favorites FROM nh_details
                           WHERE checked_at IS NOT NULL ORDER BY checked_at DESC,id DESC LIMIT 5""")]
            return {"catalog": self.index.status(), "busy": self.index.collecting,
                    "verifying": self.index.verifying, "verification": self.verification,
                    "job": job, "recent": recent, "error": self.error,
                    "interval": self.control.get("interval", DEFAULT_INTERVAL),
                    "batch": self.control.get("batch", DEFAULT_BATCH),
                    "windows": self.control.get("windows", DEFAULT_WINDOWS),
                    "history_page": self.control.get("history_page", 1),
                    "has_key": bool(self.api_key), "scheduled": self.scheduled,
                    "last": self.control.get("last", {}), "due": self._due(),
                    "wait_until": max(self.wait_until, self.control.get("cooldown", 0))}

    def _elapsed(self):
        return round(self.elapsed + max(0, time.monotonic() - self.run_start), 3)

    def verify(self, nid=None):
        """One explicit list check or a single missing thumbnail, never a batch."""
        with self.lock:
            self._ready()
            if nid is not None:
                if not nh_api.integer(nid,1,999999999999) or not self.index.info.get("total"):
                    raise ValueError("请选择已收录的 N 站作品。")
                with closing(sqlite3.connect(self.index.path)) as db:
                    if not db.execute("SELECT 1 FROM works WHERE id=?", (nid,)).fetchone():
                        raise ValueError("该作品已不在 N 站目录中，请刷新后再试。")
                    if db.execute("SELECT 1 FROM nh_covers WHERE id=?", (nid,)).fetchone():
                        return {"ok":True}
            if self.control.get("cooldown", 0) > time.time():
                raise ValueError("当前仍在限流等待期，请稍后再试。")
            if self.last_request and time.monotonic() < self.last_request + self.control.get("interval", DEFAULT_INTERVAL):
                raise ValueError("距上次请求太近，请等到请求间隔结束后再试。")
            self.index.verifying = True
            if nid is None:
                self.verification = {}
            self.last_request = time.monotonic()
            key = self.api_key
        try:
            if nid is not None:
                data = nh_api.fetch(f"galleries/{nid}",key,self.index.network)
                thumb = data.get("thumbnail") if isinstance(data,dict) and data.get("id")==nid else None
                url = nh_thumbnail(thumb.get("path")) if isinstance(thumb,dict) else None
                if not url:
                    raise ValueError("源站未提供这部作品的有效缩略图地址。")
                with self.lock:
                    if self.closed or self.index.closed:
                        raise ValueError("服务已停止，封面地址未保存。")
                    with closing(sqlite3.connect(self.index.path)) as db,db:
                        db.execute("INSERT OR REPLACE INTO nh_covers VALUES(?,?)",(nid,url))
                return {"ok":True}
            data = nh_api.fetch(f"galleries?page=1&per_page={nh_api.PAGE_SIZE}", key, self.index.network)
            nh_api.listing(data, 1)
            ok, message = True, ("已使用当前 API Key 访问作品列表。" if key else "匿名访问作品列表成功。")
        except HTTPError as error:
            ok = False
            code = error.code
            delay = retry_delay(error.headers.get("Retry-After") if error.headers else None, 60)
            error.close()
            if code == 429:
                with self.lock:
                    if not self.closed:
                        self.control["cooldown"] = int(time.time()+delay)+1
                        if self.index.info.get("has_details"):
                            self._persist(control=self.control)
                message = "N 站限流，请在等待结束后重试。"
            elif code in (401, 403):
                message = f"访问被拒绝（HTTP {code}），请检查 API Key 和列表访问权限。"
            else:
                message = f"访问失败（HTTP {code}），请检查接口和网络设置。"
        except SourceError:
            ok, message = False, "返回内容无效，请检查接口格式或代理设置。"
        except (OSError, HTTPException):
            ok, message = False, "验证连接失败，请检查网络和代理后重试。"
        finally:
            with self.lock:
                self.index.verifying = False
        with self.lock:
            if nid is not None:
                raise ValueError(message)
            if not self.closed and key == self.api_key:
                self.verification = dict(ok=ok, message=message, at=int(time.time()))
            return self.status()

    def _persist(self, job=None, control=None):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            if job is not None:
                save(db, "job", job)
            if control is not None:
                save(db, "control", control)
        if job is not None:
            self.job = job
        if control is not None:
            self.control = control

    def configure(self, options):
        with self.lock:
            self._ready()
            interval, batch = options.get("interval"), options.get("batch")
            key = options.get("key", "")
            clear = options.get("clear_key", False)
            if (set(options) - {"interval", "batch", "key", "clear_key"}
                    or not nh_api.integer(interval, 1, 300) or not nh_api.integer(batch, 1, 1000)):
                raise ValueError("请求间隔须为 1～300 秒，定时补全每批须为 1～1000 页。")
            if (not isinstance(key, str) or not re.fullmatch(r"[!-~]{0,512}", key)
                    or type(clear) is not bool or clear and key):
                raise ValueError("请填写不含空格的 API Key，或单独选择清除。")
            if not self.index.info.get("has_details"):
                self._prepare()
            self._persist(control={**self.control, "interval": interval, "batch": batch})
            if clear or key:
                self.api_key = key
                self.verification = {}
            return self.status()

    def set_windows(self, daily, weekly):
        with self.lock:
            self._ready()
            if not all(nh_api.integer(days, 1, 3650) for days in (daily, weekly)):
                raise ValueError("每天和每周的刷新范围均须为 1～3650 的整数天数。")
            if not self.index.info.get("has_details"):
                self._prepare()
            self._persist(control={**self.control, "windows": {"week": daily, "month": weekly}})
            return self.status()

    def schedule(self, enabled):
        with self.lock:
            if type(enabled) is not bool:
                raise ValueError("请明确开启或关闭定时采集。")
            if enabled:
                self._ready()
                if not self.index.info.get("total"):
                    raise ValueError("请先下载历史目录或手动补全历史作品。")
                if self.job and self.job["phase"] in ("paused", "failed"):
                    raise ValueError("请先继续或结束上次任务。")
            self.scheduled = enabled
            return self.status()

    def tick(self):
        """Only an explicit user action arms the timer for this service lifetime."""
        with self.lock:
            if (not self.scheduled or self.closed or self.index.collecting or self.index.state["busy"]
                    or self.index.verifying or self.index.syncing):
                return
            self._load()
            now = time.time()
            if self.control.get("cooldown", 0) > now:
                return
            for kind, due in self._due().items():
                if (kind=="history" and self.control.get("history_page",1)==1
                        and self.index.info.get("known",0)>=self.index.info.get("total",0)):
                    continue
                if now >= due:
                    try:
                        self.start(kind, automatic=True)
                    except (ValueError, OSError, sqlite3.Error):
                        self.scheduled = False
                        self.error = "定时采集未能启动，请检查目录和写入权限后重试。"
                    break

    def start(self, kind=None, *, automatic=False, days=None):
        with self.lock:
            self._ready()
            resumable = self.job and self.job["phase"] in ("paused", "failed")
            if kind is None:
                if not resumable:
                    raise ValueError("没有可继续的 N 站任务。")
                job = {**self.job, "phase": "running", "message": "正在从断点继续…"}
                if job.get("sample_interval") != self.control.get("interval",DEFAULT_INTERVAL):
                    job.pop("samples",None)
            else:
                if not isinstance(kind, str) or kind not in MODES:
                    raise ValueError("请选择有效的 N 站采集任务。")
                if kind == "recent" and not nh_api.integer(days, 1, 3650):
                    raise ValueError("刷新范围须为 1～3650 的整数天数。")
                if resumable:
                    raise ValueError("请先继续或结束上次任务，已保存的断点不会被覆盖。")
                if not self.index.info.get("total") and kind != "history":
                    raise ValueError("请先下载历史目录或使用历史补全从头建库。")
                batch = self.control.get("batch", DEFAULT_BATCH) if automatic and kind == "history" else 0
                page = self.control.get("history_page", 1) if batch else 1
                job = new_job(kind, page, batch, automatic)
                if kind in DEFAULT_WINDOWS:
                    windows = self.control.get("windows", DEFAULT_WINDOWS) if automatic else DEFAULT_WINDOWS
                    job["days"] = windows[kind]
                elif kind == "recent":
                    job["days"] = days
            if not self.index.info.get("has_details"):
                self._prepare()
            self._persist(job=job)
            self.elapsed = job.get("active_seconds", 0)
            self.run_start = self.step_start = time.monotonic()
            self.retry_wait = 0
            self.index.collecting = True
            self.cancel.clear()
            self.thread = threading.Thread(target=self._run, daemon=True, name="nh-collector")
            self.thread.start()
            return self.status()

    def pause(self):
        with self.lock:
            self.scheduled = False
            if self.index.collecting:
                self.cancel.set()
                self.job.update(phase="pausing", message="正在暂停，等待当前请求结束…")
            return self.status()

    def end(self):
        with self.lock:
            self._ready()
            if not self.job or self.job["phase"] not in ("paused", "failed"):
                raise ValueError("只有已暂停或失败的任务可以结束。")
            job = {**self.job,"phase":"cancelled","message":"已结束任务，已入库的数据保留。"}
            job.pop("pending",None)
            self._persist(job=job)
            return self.status()

    def close(self):
        with self.lock:
            self.closed = True
            self.scheduled = False
            self.cancel.set()
            self.api_key = ""
            # An outstanding HTTP response may outlive the server's library lock.
            # Save here and never write from a late worker after this point.
            if self.index.collecting:
                self.job.update(phase="paused", active_seconds=self._elapsed(), message="服务已停止，请核对访问设置后继续。")
                try:
                    self._persist(job=self.job)
                except sqlite3.Error:
                    pass  # An interrupted 'running' checkpoint is also reopened paused.
        if self.thread:
            self.thread.join(timeout=2)

    def _check(self):
        if self.cancel.is_set():
            raise Paused()

    def _progress(self, text, until=0):
        with self.lock:
            self._check()
            self.job["message"] = text
            self.wait_until = until

    def _request(self, path, label, *, detail=False):
        for attempt in range(3):
            self._check()
            interval = self.control.get("interval", DEFAULT_INTERVAL)
            wait = max(self.last_request + interval - time.monotonic() if self.last_request else 0,
                       self.control.get("cooldown", 0) - time.time())
            if wait > 0:
                if self.control.get("cooldown", 0) > time.time():
                    self._progress("源站要求等待，到期后自动重试。", self.control["cooldown"])
                before = time.monotonic()
                if self.cancel.wait(wait):
                    raise Paused()
                if self.wait_until:
                    self.retry_wait += time.monotonic()-before
            self._progress(label)
            self.last_request = time.monotonic()
            with self.lock:
                self._check()
                self.job["requests"] = self.job.get("requests", 0) + 1
            try:
                data = nh_api.fetch(path, self.api_key, self.index.network)
                self._check()
                return data
            except HTTPError as error:
                code = error.code
                retry = error.headers.get("Retry-After") if error.headers else None
                error.close()
                self._check()
                if detail and code in (404, 410):
                    return None
                if code in (401, 403):
                    raise SourceError(f"N 站拒绝访问（HTTP {code}），请检查 API Key 和访问权限。") from None
                if code != 429 and not 500 <= code <= 599:
                    raise SourceError(f"N 站返回 HTTP {code}，请检查接口和代理设置。") from None
                reason = f"N 站返回 HTTP {code}"
                delay = retry_delay(retry, 60 * (attempt + 1)) if retry or code == 429 else 5 * 2**attempt
                if retry or code == 429:
                    cooldown = int(time.time() + delay) + 1
                    with self.lock:
                        self._check()
                        self._persist(control={**self.control, "cooldown": cooldown})
            except (OSError, HTTPException):
                reason, delay = "N 站连接失败或超时", 5 * 2**attempt
            if attempt == 2:
                raise SourceError(reason + "，连续 3 次未成功。请检查网络和访问设置后继续。")
            self._progress(f"{reason}，将进行第 {attempt + 1} 次重试。", time.time()+delay)
            before = time.monotonic()
            if self.cancel.wait(delay):
                raise Paused()
            self.retry_wait += time.monotonic()-before

    def _tags(self, db, rows):
        ids = sorted({tag for row in rows for tag in row.get("tag_ids", [])})
        tags = {}
        for offset in range(0, len(ids), 500):
            group = ids[offset:offset+500]
            marks = ",".join("?" for _ in group)
            for tid, kind, name in db.execute(f"SELECT id,kind,name FROM nh_tags WHERE id IN ({marks})", group):
                tags[tid] = (kind, name)
        absent = set(self.job.get("missing_tags",()))
        missing = [tid for tid in ids if tid not in tags and tid not in absent]
        for offset in range(0, len(missing), 100):
            group = missing[offset:offset+100]
            data = self._request("tags/ids?ids=" + ",".join(map(str, group)),
                                 f"正在补充标签名称 {offset + 1}–{offset + len(group)} / {len(missing)}…")
            found = nh_api.tags(data, group)
            # Names can be reused even if collection is interrupted before the page commits.
            with self.lock, db:
                self._check()
                db.executemany("INSERT OR REPLACE INTO nh_tags VALUES(?,?,?)",
                               ((tid, kind, name) for tid, (kind, name) in found.items()))
            tags.update(found)
            absent.update(set(group)-found.keys())
            self.job["missing_tags"] = sorted(absent)[-1000:]
        return tags

    def _detail(self, nid):
        data = self._request(f"galleries/{nid}", f"正在核对作品 {nid} 的上传时间…", detail=True)
        if data is None:
            return None
        detail = nh_api.detail(data, nid)
        thumb = data.get("thumbnail")
        if isinstance(thumb, dict) and (url := nh_thumbnail(thumb.get("path"))):
            with self.lock, closing(sqlite3.connect(self.index.path)) as db, db:
                self._check()
                db.execute("INSERT OR REPLACE INTO nh_covers VALUES(?,?)", (nid, url))
        return detail

    def _listing(self, db, page):
        # Keep only public, validated fields for one interrupted page. Preserve
        # its observation time and discard it after a newer import or sync.
        pending = self.job.pop("pending",None)
        if pending and pending.get("page")==page and 0<=time.time()-pending["at"]<PAGE_LIFETIME:
            rows,pages = nh_api.listing(pending,page)
            ids = json.dumps([r["id"] for r in rows])
            if not db.execute("""SELECT 1 FROM nh_details WHERE id IN (SELECT value FROM json_each(?))
                    AND (checked_at>? OR updated_at>?) LIMIT 1""",(ids,pending["at"],pending["at"])).fetchone():
                self.job["reused"] = self.job.get("reused",0)+1
                self.job["pending"] = pending
                return rows,pages,pending["at"]
        raw = self._request(f"galleries?page={page}&per_page={nh_api.PAGE_SIZE}", f"正在读取第 {page} 页…")
        rows,pages = nh_api.listing(raw,page)
        observed_at = int(time.time())
        if [row["id"] for row in rows] == self.job.get("last_ids"):
            raise SourceError("源站返回了与上页相同的作品，分页可能已变化。请稍后继续。")
        fields = ("id","english_title","japanese_title","num_pages","tag_ids","num_favorites")
        public = [{**{k:r[k] for k in fields if k in r},"thumbnail":nh_thumbnail(r.get("thumbnail"))}
                  for r in rows]
        self.job["pending"] = dict(page=page,at=observed_at,result=public,num_pages=pages)
        return public,pages,observed_at

    def _page(self, db):
        job = self.job
        page, kind = job["next_page"], job["kind"]
        rows,pages,observed_at = self._listing(db,page)
        ids = [row["id"] for row in rows]
        prior = {row["id"]: row for row in db.execute(
            """SELECT w.id,w.month,w.lang,w.artist,w.circle,d.uploaded,d.favorites,d.status,d.tags,w.pages
               FROM works w LEFT JOIN nh_details d ON d.id=w.id WHERE w.id IN ("""
            + ",".join("?" for _ in ids) + ")", ids)}
        # Only skip exact repeats from the preceding page. A changed count,
        # title, cover or tag list must still be recorded at its observation time.
        fingerprints = {}
        if kind=="history":
            previous = job.get("fingerprints",{})
            fingerprints = {str(r["id"]):hashlib.blake2b(json.dumps(r,sort_keys=True).encode(),
                                                          digest_size=16).hexdigest() for r in rows}
            rows = [r for r in rows if r["id"] not in prior or
                    previous.get(str(r["id"]))!=fingerprints[str(r["id"])]]
        tags = self._tags(db, rows)
        # The public list has no upload time. Only query an unknown page boundary
        # for date-limited scans, leaving the optional per-item pass to the user.
        boundary = None
        boundary_unavailable = False
        if "days" in job:
            boundary = prior[ids[-1]]["uploaded"] if ids[-1] in prior else None
            if boundary is None:
                detail = self._detail(ids[-1])
                if detail:
                    boundary, count = detail
                    if count is not None:
                        rows[-1]["num_favorites"] = count
                else:
                    boundary_unavailable = True
        works, details = [], []
        known = missing_dates = observed = 0
        for row in rows:
            nid = row["id"]
            old = prior.get(nid)
            en, jp = row["english_title"], row.get("japanese_title") or ""
            grouped = {}
            for tid in row.get("tag_ids", []):
                if tid in tags:
                    tag_type, name = tags[tid]
                    grouped.setdefault(tag_type, []).append(name)
                else:
                    grouped.setdefault("unresolved", []).append(tid)
            if not grouped and old and old["tags"]:
                grouped = json.loads(old["tags"])

            def field(tag_type, column):
                return ", ".join(grouped.get(tag_type, [])) or (old[column] if old else "")

            works.append((nid, normalize(en), normalize(jp), row["num_pages"] or (old["pages"] if old else 0),
                          field("language", "lang"), field("artist", "artist"), field("group", "circle"),
                          old["month"] if old else ""))
            status = "unavailable" if nid == ids[-1] and boundary_unavailable else "active"
            uploaded = old["uploaded"] if old else None
            if nid == ids[-1] and boundary:
                uploaded = boundary
            count = nh_api.favorites(row)
            if count is not None:
                observed += 1
                known += int(not old or old["favorites"] is None)
            missing_dates += int(uploaded is None and status == "active")
            if old and old["uploaded"] is None and old["status"] == "active":
                missing_dates -= 1
            details.append((nid, en, jp, json.dumps(grouped, ensure_ascii=False, separators=(",", ":")),
                            uploaded, count, observed_at if count is not None else None, observed_at, status))
        added = len(ids) - len(prior)
        overlap = job["overlap"] + 1 if not added else 0
        finished = (page >= pages or (kind == "incremental" and overlap >= 2)
                    or (boundary is not None and boundary < job["started_at"] - job["days"]*DAY))
        progress = dict(job, completed=job["completed"]+1, pages=pages, next_page=page+1,
                        scanned=job["scanned"]+len(rows), added=job["added"]+added, overlap=overlap,
                        duplicates=job.get("duplicates",0)+len(ids)-len(rows),
                        observed=job["observed"]+observed, unavailable=job["unavailable"]+int(boundary_unavailable),
                        last_ids=ids,fingerprints=fingerprints)
        self._progress(f"正在保存第 {page} 页…")
        with self.lock, db:
            self._check()
            db.executemany("""INSERT INTO works VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                title=excluded.title,jp=excluded.jp,pages=excluded.pages,lang=excluded.lang,
                artist=excluded.artist,circle=excluded.circle WHERE
                (title,jp,pages,lang,artist,circle) IS NOT
                (excluded.title,excluded.jp,excluded.pages,excluded.lang,excluded.artist,excluded.circle)""", works)
            db.executemany("INSERT OR REPLACE INTO nh_covers VALUES(?,?)",
                           ((r["id"], url) for r in rows if (url := nh_thumbnail(r.get("thumbnail")))))
            db.executemany("""INSERT INTO nh_details VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                english=excluded.english, japanese=excluded.japanese, tags=excluded.tags,
                uploaded=excluded.uploaded, favorites=coalesce(excluded.favorites,nh_details.favorites),
                checked_at=coalesce(excluded.checked_at,nh_details.checked_at),
                updated_at=excluded.updated_at, status=excluded.status""", details)
            db.execute("UPDATE info SET total=total+?", (added,))
            summary = self.index.info
            changes = dict(total=summary["total"]+added, known=summary["known"]+known,
                           missing_dates=summary["missing_dates"]+missing_dates)
            if observed:
                changes["checked_at"] = observed_at
            return self._commit(db, progress, changes, finished)

    def _date(self, db):
        job = self.job
        item = db.execute("""SELECT id,favorites FROM nh_details WHERE status='active'
            AND uploaded IS NULL ORDER BY id DESC LIMIT 1""").fetchone()
        summary = self.index.info
        if not item:
            with self.lock, db:
                self._check()
                return self._commit(db, dict(job), {}, True)
        nid, prior = item
        detail = self._detail(nid)
        now = int(time.time())
        uploaded, count = detail or (None, None)
        changes = dict(missing_dates=summary["missing_dates"]-1)
        if count is not None:
            changes.update(known=summary["known"] + int(prior is None), checked_at=now)
        progress = dict(job, completed=job["completed"]+1, scanned=job["scanned"]+1,
                        pages=job["completed"]+summary["missing_dates"], observed=job["observed"]+int(count is not None),
                        unavailable=job["unavailable"]+int(not detail))
        with self.lock, db:
            self._check()
            db.execute("""UPDATE nh_details SET uploaded=?,favorites=coalesce(?,favorites),
                checked_at=coalesce(?,checked_at),updated_at=?,status=? WHERE id=?""",
                (uploaded, count, now if count is not None else None, now,
                 "active" if detail else "unavailable", nid))
            return self._commit(db, progress, changes, not changes["missing_dates"])

    def _commit(self, db, progress, changes, finished):
        """The page, counters, and next cursor must advance in one SQLite transaction."""
        kind = progress["kind"]
        now = int(time.time())
        done = finished or (progress["batch"] and progress["completed"] >= progress["batch"])
        control = self.control
        if done:
            last = dict(control.get("last", {}))
            if kind in DEFAULT_WINDOWS:
                windows = control.get("windows", DEFAULT_WINDOWS)
                if progress["days"] >= windows[kind]:
                    last[kind] = now
                if kind == "month" and progress["days"] >= windows["week"]:
                    last["week"] = now
            elif kind != "recent":
                last[kind] = now
            control = {**control, "last": last}
            if kind == "history":
                control["history_page"] = 1 if finished else progress["next_page"]
            label = f"刷新近 {progress['days']} 天" if "days" in progress else MODES[kind]
            message = label + ("完成。" if finished else f"本批完成，下批从第 {progress['next_page']} 页继续。")
            if progress["unavailable"]:
                message += f"其中 {progress['unavailable']} 部暂不可用，已保留原记录。"
            if kind != "dates" and progress["observed"] < progress["scanned"]:
                message += f"有 {progress['scanned']-progress['observed']:,} 条未返回收藏数，已有读数保留。"
            progress.update(phase="completed", finished_at=now, message=message)
            progress.pop("last_ids", None)
            progress.pop("fingerprints",None)
            save(db, "control", control)
        else:
            progress["message"] = "本页已保存，等待下一次请求。" if kind != "dates" else "上传时间已保存，等待下一次请求。"
        progress.pop("pending",None)
        interval = self.control.get("interval",DEFAULT_INTERVAL)
        step = time.monotonic()
        # Use recent committed work, excluding time spent paused or backing off.
        duration = max(interval,step-self.step_start-self.retry_wait)
        sample = (round(duration,3),progress["scanned"]-self.job["scanned"])
        progress["samples"] = [*progress.get("samples",[])[-11:],sample]
        progress["sample_interval"] = interval
        self.step_start,self.retry_wait = step,0
        progress["active_seconds"] = self._elapsed()
        save(db, "job", progress)
        db.commit()
        self.job = progress
        self.control = control
        self.index.info.update(changes)
        self.index.revision += 1
        if done:
            self.index.collecting = False
            self.wait_until = 0
        if done or progress["completed"] % 20 == 0:
            self.index.on_change()
        return done

    def _run(self):
        try:
            with closing(sqlite3.connect(self.index.path)) as db:
                db.row_factory = sqlite3.Row
                step = self._date if self.job["kind"] == "dates" else self._page
                while True:
                    self._check()
                    if step(db):
                        return
        except Paused:
            message = "已暂停，继续时将从最近保存的断点开始。"
        except SourceError as exc:
            message = str(exc)
        except (sqlite3.Error, OSError):
            message = "N 站目录读写失败，请检查磁盘空间、权限及文件占用。"
        except Exception:
            message = "采集未完成，请检查代理设置、目录和接口格式后继续。"
        with self.lock:
            self.index.collecting = self.scheduled = False
            self.wait_until = 0
            if self.closed:
                return
            paused = self.cancel.is_set()
            self.job.update(phase="paused" if paused else "failed", active_seconds=self._elapsed(),
                            message="已暂停，可从断点继续。" if paused else message)
            try:
                self._persist(job=self.job)
            except sqlite3.Error:
                self.job["message"] = "暂停状态未能保存，重启后请核对上次断点。"
            self.index.on_change()
