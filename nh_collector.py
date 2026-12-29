"""Independently controlled, resumable N metadata collection."""
from contextlib import closing
import hashlib
from http.client import HTTPException
import json
import re
import secrets
import sqlite3
import threading
import time
from urllib.error import HTTPError

from covers import nh_thumbnail, retry_delay
from collector_diagnostics import CollectorDiagnostics, network_reason
import collection_policy as policy
import nh_api
from nh_api import SourceError
from nh_catalog import metadata, normalize, prepare_tables, storage_message, title_indexes


DAY = 86400
MODES = {"incremental": "增量更新", "history": "历史补全", "week": "刷新近 7 天",
         "month": "刷新近 30 天", "recent": "自定义刷新", "dates": "补齐上传时间", "smart": "智能采集"}
DEFAULT_WINDOWS = {"week": 7, "month": 30}
PERIODS = {"incremental": 6*3600, "month": 7*DAY, "week": DAY, "history": 6*3600}
DEFAULT_INTERVAL = 5
DEFAULT_BATCH = 50
PAGE_LIFETIME = 3600
DB_WAIT_LIMIT = 60
DB_RETRY_INTERVAL = 1
DB_TIMEOUT = 0.2
HIDDEN_PROGRESS = {"last_ids", "fingerprints", "pending", "missing_tags", "samples"}


class Paused(Exception):
    pass


class DatabaseTimeout(Exception):
    pass


class BudgetReached(Exception):
    pass


def database_busy(error):
    return (getattr(error, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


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
        self.db_wait = None
        self.recovery = ""
        self.checkpoint_unsaved = False
        self.last_request = 0
        self.current_index = None
        self.job = None
        self.control = {}
        self.error = ""
        self.run_start = self.elapsed = 0
        self.verification = {}
        self.diagnostics = CollectorDiagnostics(index.path, nh=True)
        self.preview_data = None
        self.stage = ""
        self.detail_id = None
        self.failure_kind = ""
        self.sample_timer = None
        self.next_sample = 0

    def _log(self, group, title, reason="", **values):
        job = self.job or {}
        point = (f"已保存 {job.get('completed',0)} 步" if job.get("kind") in ("dates", "smart")
                 else f"下一页 {job.get('next_page',1)}")
        message = " · ".join(t for t in (reason, point if job else "",
                            "跨站索引更新中" if self.index.indexing else "跨站索引空闲") if t)
        self.diagnostics.record(group, title, job=job.get("started_at",0), reason=message, **values)

    def _load(self):
        # A successful archive update or restore replaces both the file and its summary.
        if self.current_index is self.index.info or self.index.collecting:
            return
        self.current_index = self.index.info
        self.preview_data = None
        self.recovery = ""
        self.checkpoint_unsaved = False
        self.job, self.control, self.error = None, {}, ""
        if not self.index.info.get("has_details"):
            return
        try:
            with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True, timeout=DB_TIMEOUT)) as db:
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
                self._log("断点", "上次采集中断，已暂停")
        except (OSError, sqlite3.Error) as exc:
            self.current_index = None
            self.control, self.job = {}, None
            self.error = storage_message(exc)
        except (KeyError, ValueError, TypeError):
            self.control, self.job = {}, None
            self.error = "N 站采集进度读取失败，请检查目录权限或恢复完整备份。"

    def _ready(self):
        if self.closed or self.index.closed:
            raise ValueError("服务正在关闭。")
        if self.index.collecting or self.index.state["busy"] or self.index.verifying or self.index.syncing:
            raise ValueError("N 站任务正在运行，请等任务结束或先暂停。")
        if not self.index.info["available"] and self.index.path.exists():
            # A lock during service startup does not imply the catalog is damaged.
            self.index.refresh()
            if not self.index.info["available"]:
                raise ValueError(self.index.state["message"] or "暂时无法读取 N 站目录，请稍后再试。")
            self.index.state.update(phase="idle", message="")
        self._load()
        if self.error:
            raise ValueError(self.error)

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

    def _used(self):
        return self.control.get("sample_used", 0) if self.control.get("sample_day") == policy.today() else 0

    def preview(self, options, direct=False):
        criteria = policy.options(options, nh=True)
        if type(direct) is not bool:
            raise ValueError("请明确是否逐部补查。")
        with self.index.preview_gate:
            with self.lock:
                self._ready()
                if not self.index.info.get("total"):
                    raise ValueError("请先准备 N 站目录。")
                if self.scheduled or self.job and self.job["phase"] in ("paused","failed"):
                    raise ValueError("请先关闭定时采集，并继续或结束原任务。")
                revision, now = self.index.revision, int(time.time())
                total = self.index.info["total"]
                sql, args = policy.nh_candidates(criteria, now, ordered=False)
            with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True)) as db:
                count = db.execute("SELECT count(*) FROM ("+sql+")", args).fetchone()[0]
            with self.lock:
                self._ready()
                if self.index.revision != revision:
                    raise ValueError("目录已变化，请重新预估。")
                interval = self.control.get("interval", DEFAULT_INTERVAL)
                pages = self.control.get("list_pages") or (total+nh_api.PAGE_SIZE-1)//nh_api.PAGE_SIZE
                limit = count
                target = criteria["target"]
                if target == "sample":
                    limit = min(count, max(0, criteria["budget"]-self._used()))
                # Lists have no upload time and cannot confirm an unavailable work.
                can_list = target in ("missing", "stale")
                method = "list" if not direct and can_list and pages < limit else "detail"
                requests = pages if method == "list" else limit
                result = dict(preview_id=secrets.token_urlsafe(24), as_of=now, criteria=criteria,
                              method=method, total=total, eligible=count, pending=limit, skipped=total-count,
                              deferred=count-limit, list_requests=pages if can_list else None,
                              detail_requests=limit, requests=requests, interval=interval,
                              estimated_seconds=requests*max(2, interval), sample_used=self._used())
                self.preview_data = dict(result, revision=revision, expires=time.monotonic()+600)
                return result

    def confirm(self, preview_id, repeat=False):
        with self.lock:
            self._ready()
            plan = self.preview_data
            if (not plan or not isinstance(preview_id, str) or preview_id != plan["preview_id"]
                    or self.scheduled or self.index.revision != plan["revision"]
                    or time.monotonic() > plan["expires"]
                    or self.control.get("interval", DEFAULT_INTERVAL) != plan["interval"]
                    or policy.today(plan["as_of"]) != policy.today()):
                raise ValueError("预估已过期或目录、定时任务、间隔已变化，请重新预估。")
            if type(repeat) is not bool or repeat and plan["criteria"]["target"] != "sample":
                raise ValueError("仅收藏历史采样支持按天重复。")
            if not plan["pending"] and not repeat:
                raise ValueError("当前无须发送请求，或今日采样预算已用完。")
            if repeat:
                self.scheduled = True
                self.sample_timer = plan["criteria"]
                self.next_sample = int(time.time()) + DAY
            try:
                return self.start("smart", smart=plan)
            except Exception:
                if repeat:
                    self.schedule(False)
                raise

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
                if job["kind"] == "smart":
                    remaining = (max(0, job["pages"] - job["next_page"] + 1)
                                 if job["method"] == "list" else job["remaining_items"])
                elif job["kind"] == "dates":
                    remaining = self.index.info.get("missing_dates")
                elif job["kind"] == "history" and job.get("pages"):
                    remaining = max(0, job["pages"] - job["next_page"] + 1)
                    if job["batch"]:
                        remaining = min(remaining,max(0,job["batch"]-job["completed"]))
                job["remaining"] = remaining
                job["eta"] = None
                if self.db_wait:
                    stage, started = self.db_wait
                    elapsed = int(time.monotonic() - started)
                    job["db_wait_seconds"] = elapsed
                    job["message"] = (f"{stage}时资料库被占用，正在自动重试。"
                                      f"已等待 {elapsed} 秒，最多等待 {DB_WAIT_LIMIT} 秒。")
                    if self.job.get("pending") and job["phase"] == "running":
                        job["message"] += "重试期间不会重新请求本页。"
                elif self.index.collecting and samples and remaining is not None:
                    wait = max(0, max(self.wait_until, self.control.get("cooldown",0)) - time.time())
                    job["eta"] = round(seconds / len(samples) * remaining + wait)
                if self.recovery and job["phase"] in ("running", "completed"):
                    job["recovery"] = self.recovery
                if self.checkpoint_unsaved:
                    job["checkpoint_unsaved"] = True
            recent = []
            recent_error = ""
            if self.index.info.get("known"):
                # The optional recent list must never hide the task or block Pause.
                try:
                    with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
                        recent = [{"id": nid, "title": title, "favorites": count} for nid,title,count in db.execute(
                            """SELECT id,coalesce(nullif(english,''),japanese),favorites FROM nh_details
                               WHERE checked_at IS NOT NULL AND favorites IS NOT NULL
                               ORDER BY checked_at DESC,id DESC LIMIT 5""")]
                except (sqlite3.Error, OSError) as exc:
                    recent_error = ("资料库正忙，稍后自动刷新最近记录。" if database_busy(exc)
                                    else "最近记录暂不可用。" + storage_message(exc))
            return {"catalog": self.index.status(), "busy": self.index.collecting,
                    "verifying": self.index.verifying, "verification": self.verification,
                    "job": job, "recent": recent, "recent_error": recent_error, "error": self.error,
                    "interval": self.control.get("interval", DEFAULT_INTERVAL),
                    "batch": self.control.get("batch", DEFAULT_BATCH),
                    "windows": self.control.get("windows", DEFAULT_WINDOWS),
                    "history_page": self.control.get("history_page", 1),
                    "diagnostic_warning": self.diagnostics.write_error,
                    "sample_timer": self.sample_timer, "next_sample": self.next_sample,
                    "sample_used": self._used(),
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
                self._log("验证", "列表访问验证成功" if ok else "列表访问验证失败", message)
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
            self.preview_data = None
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
                if self.sample_timer:
                    raise ValueError("请先关闭每日采样。")
                if not self.index.info.get("total"):
                    raise ValueError("请先下载历史目录或手动补全历史作品。")
                if self.job and self.job["phase"] in ("paused", "failed"):
                    raise ValueError("请先继续或结束上次任务。")
            self.scheduled = enabled
            if not enabled:
                self.sample_timer = None
                self.next_sample = 0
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
            if self.sample_timer:
                if now >= self.next_sample:
                    self.next_sample = int(now) + DAY
                    try:
                        self.start("smart", automatic=True, smart=dict(criteria=self.sample_timer,
                                   method="detail", as_of=int(now), pending=0))
                    except (ValueError, OSError, sqlite3.Error):
                        self.schedule(False)
                        self.error = "每日采样未能启动，已关闭。请核对任务及资料库。"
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

    def start(self, kind=None, *, automatic=False, days=None, smart=None):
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
                if kind == "smart" and smart is None:
                    raise ValueError("请先预估智能采集，再确认开始。")
                if self.sample_timer and kind != "smart":
                    raise ValueError("请先关闭每日采样，再开始其他任务。")
                if kind == "recent" and not nh_api.integer(days, 1, 3650):
                    raise ValueError("刷新范围须为 1～3650 的整数天数。")
                if resumable:
                    raise ValueError("请先继续或结束上次任务，已保存的断点不会被覆盖。")
                if not self.index.info.get("total") and kind != "history":
                    raise ValueError("请先下载历史目录或使用历史补全从头建库。")
                batch = self.control.get("batch", DEFAULT_BATCH) if automatic and kind == "history" else 0
                page = self.control.get("history_page", 1) if batch else 1
                job = new_job(kind, page, batch, automatic)
                if kind == "smart":
                    job.update(criteria=smart["criteria"], as_of=smart["as_of"], method=smart["method"],
                               remaining_items=smart["pending"], planned=smart["pending"],
                               pages=smart.get("list_requests") or 0, unresolved=0, queue_ready=False)
                elif kind in DEFAULT_WINDOWS:
                    windows = self.control.get("windows", DEFAULT_WINDOWS) if automatic else DEFAULT_WINDOWS
                    job["days"] = windows[kind]
                elif kind == "recent":
                    job["days"] = days
            if not self.index.info.get("has_details"):
                self._prepare()
            # The worker saves the initial cursor before its first network request.
            # A busy database must not keep the HTTP request or the UI lock open.
            self.job = job
            self.preview_data = None
            self.detail_id = None
            self.failure_kind = ""
            self.recovery = ""
            self.checkpoint_unsaved = False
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
            self.sample_timer = None
            self.next_sample = 0
            if self.index.collecting and self.job["phase"] != "pausing":
                self.cancel.set()
                if self.db_wait:
                    self._log("资料库", "等待期间手动暂停", self.db_wait[0],
                              elapsed=round((time.monotonic()-self.db_wait[1])*1000))
                self.db_wait = None
                self.recovery = ""
                self.job.update(phase="pausing", message="正在暂停，等待当前请求结束…")
            return self.status()

    def end(self):
        with self.lock:
            self._ready()
            if not self.job or self.job["phase"] not in ("paused", "failed"):
                raise ValueError("只有已暂停或失败的任务可以结束。")
            job = {**self.job,"phase":"cancelled","message":"已结束任务，已入库的数据保留。"}
            job.pop("pending",None)
            if job["kind"] == "smart":
                with closing(sqlite3.connect(self.index.path)) as db, db:
                    db.execute("DELETE FROM nh_smart_queue")
                    save(db, "job", job)
                self.job = job
            else:
                self._persist(job=job)
            self._log("任务", "结束任务，保留已有读数")
            self.recovery = ""
            self.checkpoint_unsaved = False
            return self.status()

    def close(self):
        with self.lock:
            self.closed = True
            self.scheduled = False
            self.sample_timer = None
            self.next_sample = 0
            self.cancel.set()
            self.api_key = ""
            # An outstanding HTTP response may outlive the server's library lock.
            # Save here and never write from a late worker after this point.
            if self.index.collecting:
                self.job.update(phase="paused", active_seconds=self._elapsed(), message="服务已停止，请核对访问设置后继续。")
                try:
                    self._persist(job=self.job)
                    self._log("断点", "服务停止，断点已保存")
                except sqlite3.Error:
                    self._log("异常", "服务停止，暂停状态未保存", self.stage)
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
            if until:
                self.recovery = ""

    def _database(self, db, stage, operation, *, finishing=False, retry=True):
        """Retry only a local transaction. Release both locks before waiting."""
        self.stage = stage
        started = time.monotonic()
        while True:
            with self.lock:
                if self.closed or self.index.closed or (not finishing and self.cancel.is_set()):
                    raise Paused()
                attempt = time.monotonic()
                if self.db_wait and attempt - started >= DB_WAIT_LIMIT:
                    raise DatabaseTimeout(stage)
                try:
                    with db:
                        result = operation()
                except sqlite3.OperationalError as exc:
                    if not retry or not database_busy(exc):
                        raise
                    now = time.monotonic()
                    remaining = DB_WAIT_LIMIT - (now - started)
                    if remaining <= 0:
                        raise DatabaseTimeout(stage) from None
                    if not self.db_wait:
                        self._log("资料库", "资料库被占用，正在重试", stage)
                    self.db_wait = (stage, started)
                    self.recovery = ""
                else:
                    if self.db_wait:
                        self.recovery = f"资料库已恢复可用，{stage}成功。"
                        self._log("资料库", "占用解除，自动恢复成功", stage,
                                  elapsed=round((time.monotonic()-started)*1000))
                        self.db_wait = None
                    return result
            delay = min(remaining, max(0, DB_RETRY_INTERVAL - (now - attempt)))
            if finishing:
                # The pause itself needs a durable checkpoint even with cancel set.
                time.sleep(delay)
            elif self.cancel.wait(delay):
                raise Paused()

    def _rows(self, db, sql, args=()):
        return self._database(db, "读取 N 站目录", lambda: db.execute(sql, args).fetchall())

    def _request(self, db, path, label, *, detail=False):
        item = "作品详情" if detail else "标签" if path.startswith("tags/") else "作品列表"
        stage = "读取" + item
        target = item if detail else f"第 {self.job['next_page']} 页的{item}"
        self.stage = stage
        self.failure_kind = "invalid"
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
            if self.job.get("criteria", {}).get("target") == "sample":
                # Reserve every attempt, including retries, before leaving the machine.
                if self._used() >= self.job["criteria"]["budget"]:
                    raise BudgetReached()
                control = dict(self.control, sample_day=policy.today(), sample_used=self._used()+1)
                self._database(db, "保存采样预算", lambda: save(db, "control", control))
                self.control = control
                self.stage = stage
            self.last_request = time.monotonic()
            with self.lock:
                self._check()
                self.job["requests"] = self.job.get("requests", 0) + 1
            try:
                data = nh_api.fetch(path, self.api_key, self.index.network)
                self._check()
                self.failure_kind = "invalid"
                if attempt:
                    with self.lock:
                        self._check()
                        self.recovery = f"自动重试成功，已读取{target}。"
                    self._log("网络", "自动重试成功", stage, attempt=attempt+1)
                return data
            except nh_api.InvalidJSON as error:
                self._check()
                self.failure_kind = "invalid"
                self._log("网络", "响应无法解析", f"{stage} · {error}",
                          status=error.status, attempt=attempt+1)
                reason, delay = f"读取{target}时{error}", 5 * 2**attempt
            except HTTPError as error:
                code = error.code
                retry = error.headers.get("Retry-After") if error.headers else None
                error.close()
                self._check()
                self._log("网络", "源站返回异常状态", stage, status=code, attempt=attempt+1)
                if detail and code in (404, 410):
                    self.failure_kind = "unavailable"
                    return None
                self.failure_kind = "network" if code >= 500 else ""
                if code in (401, 403):
                    if path.startswith("tags/"):
                        raise SourceError(f"N 站拒绝读取{target}（HTTP {code}），请检查网络和代理设置。") from None
                    raise SourceError(f"N 站拒绝访问（HTTP {code}），请检查 API Key 和访问权限。") from None
                if code != 429 and not 500 <= code <= 599:
                    raise SourceError(f"N 站返回 HTTP {code}，请检查接口和代理设置。") from None
                reason = f"N 站返回 HTTP {code}"
                delay = retry_delay(retry, 60 * (attempt + 1)) if retry or code == 429 else 5 * 2**attempt
                if retry or code == 429:
                    cooldown = int(time.time() + delay) + 1
                    with self.lock:
                        self._check()
                        self.control["cooldown"] = cooldown
                    self._database(db, "保存限流时间", lambda: save(db, "control", self.control))
                    self._log("限流恢复", "已按源站要求等待", stage, status=code, until=cooldown)
                    self.stage = stage
            except (OSError, HTTPException) as error:
                self.failure_kind = "network"
                self._log("网络", "连接异常", stage+" · "+network_reason(error), attempt=attempt+1)
                reason, delay = "N 站连接失败或超时", 5 * 2**attempt
            if attempt == 2:
                raise SourceError(reason + "，连续 3 次未成功。请检查网络和访问设置后点「继续采集」。")
            delay = max(delay, self.last_request + interval - time.monotonic())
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
            for tid, kind, name in self._rows(db, f"SELECT id,kind,name FROM nh_tags WHERE id IN ({marks})", group):
                tags[tid] = (kind, name)
        absent = set(self.job.get("missing_tags",()))
        missing = [tid for tid in ids if tid not in tags and tid not in absent]
        for offset in range(0, len(missing), 100):
            group = missing[offset:offset+100]
            data = self._request(db, "tags/ids?ids=" + ",".join(map(str, group)),
                                 f"正在补充标签名称 {offset + 1}–{offset + len(group)} / {len(missing)}…")
            found = nh_api.tags(data, group)
            # Names can be reused even if collection is interrupted before the page commits.
            self._database(db, f"保存第 {self.job['next_page']} 页的标签", lambda:
                db.executemany("INSERT OR REPLACE INTO nh_tags VALUES(?,?,?)",
                               ((tid, kind, name) for tid, (kind, name) in found.items())))
            tags.update(found)
            absent.update(set(group)-found.keys())
            self.job["missing_tags"] = sorted(absent)[-1000:]
        return tags

    def _detail(self, db, nid):
        self.detail_id = nid
        data = self._request(db, f"galleries/{nid}", f"正在核对作品 {nid} 的上传时间…", detail=True)
        if data is None:
            return None
        detail = nh_api.detail(data, nid)
        thumb = data.get("thumbnail")
        if isinstance(thumb, dict) and (url := nh_thumbnail(thumb.get("path"))):
            self._database(db, "保存封面地址", lambda:
                db.execute("INSERT OR REPLACE INTO nh_covers VALUES(?,?)", (nid, url)))
        return detail

    @staticmethod
    def _issue(db, nid, kind, now):
        if kind:
            db.execute("INSERT OR REPLACE INTO nh_issues VALUES(?,?,?)", (nid, kind, now))
        else:
            db.execute("DELETE FROM nh_issues WHERE id=?", (nid,))

    def _listing(self, db, page):
        # Keep only public, validated fields for one interrupted page. Preserve
        # its observation time and discard it after a newer import or sync.
        pending = self.job.get("pending")
        if pending and pending.get("page")==page and 0<=time.time()-pending["at"]<PAGE_LIFETIME:
            rows,pages = nh_api.listing(pending,page)
            ids = json.dumps([r["id"] for r in rows])
            if not self._rows(db, """SELECT 1 FROM nh_details WHERE id IN (SELECT value FROM json_each(?))
                    AND (checked_at>? OR updated_at>?) LIMIT 1""",(ids,pending["at"],pending["at"])):
                self.job["reused"] = self.job.get("reused",0)+1
                return rows,pages,pending["at"]
        self.job.pop("pending",None)
        raw = self._request(db, f"galleries?page={page}&per_page={nh_api.PAGE_SIZE}", f"正在读取第 {page} 页…")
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
        prior = {row["id"]: row for row in self._rows(db,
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
                detail = self._detail(db, ids[-1])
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
        def store_page():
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
            for item in details:
                issue = "unavailable" if item[-1] == "unavailable" else "missing" if item[5] is None else ""
                self._issue(db, item[0], issue, observed_at)
            db.execute("UPDATE info SET total=total+?", (added,))
            summary = self.index.info
            changes = dict(total=summary["total"]+added, known=summary["known"]+known,
                           missing_dates=summary["missing_dates"]+missing_dates)
            if observed:
                changes["checked_at"] = observed_at
            return self._commit(db, progress, changes, finished)

        return self._database(db, f"保存第 {page} 页", store_page)

    def _date(self, db):
        job = self.job
        items = self._rows(db, """SELECT id,favorites FROM nh_details WHERE status='active'
            AND uploaded IS NULL ORDER BY id DESC LIMIT 1""")
        summary = self.index.info
        if not items:
            return self._database(db, "保存任务进度", lambda: self._commit(db, job, {}, True))
        nid, prior = items[0]
        detail = self._detail(db, nid)
        now = int(time.time())
        uploaded, count = detail or (None, None)
        changes = dict(missing_dates=summary["missing_dates"]-1)
        if count is not None:
            changes.update(known=summary["known"] + int(prior is None), checked_at=now)
        progress = dict(job, completed=job["completed"]+1, scanned=job["scanned"]+1,
                        pages=job["completed"]+summary["missing_dates"], observed=job["observed"]+int(count is not None),
                        unavailable=job["unavailable"]+int(not detail))
        def store_date():
            db.execute("""UPDATE nh_details SET uploaded=?,favorites=coalesce(?,favorites),
                checked_at=coalesce(?,checked_at),updated_at=?,status=? WHERE id=?""",
                (uploaded, count, now if count is not None else None, now,
                 "active" if detail else "unavailable", nid))
            self._issue(db, nid, "unavailable" if not detail else "missing" if count is None else "", now)
            return self._commit(db, progress, changes, not changes["missing_dates"])

        return self._database(db, "保存上传时间", store_date)

    def _prepare_smart(self, db):
        job = self.job
        criteria = job["criteria"]
        sql, args = policy.nh_candidates(criteria, job["as_of"], ordered=job["method"] == "detail")
        if criteria["target"] == "sample":
            sql += " LIMIT ?"
            args += (max(0, criteria["budget"]-self._used()),)
        self._progress("正在按预估条件保存待采集编号…")
        def freeze():
            db.execute("DELETE FROM nh_smart_queue")
            count = db.execute("INSERT INTO nh_smart_queue(id) "+sql, args).rowcount
            if not job["automatic"] and count != job["planned"]:
                raise SourceError("本地资料已变化，未发送请求。请结束任务并重新预估。")
            frozen = dict(job, planned=count, remaining_items=count, queue_ready=True)
            save(db, "job", frozen)
            return frozen
        self.job = self._database(db, "保存智能采集队列", freeze)

    def _smart(self, db):
        job = self.job
        target = job["criteria"]["target"]
        listed = job["method"] == "list"
        if not job["remaining_items"]:
            return self._database(db, "保存采样状态", lambda: self._commit(db, job, {}, True))
        page = job["next_page"]
        if listed:
            rows, pages, stamp = self._listing(db, page)
            ids = [row["id"] for row in rows]
            counts = {row["id"]: nh_api.favorites(row) for row in rows}
        else:
            ids = [r[0] for r in self._rows(db, "SELECT id FROM nh_smart_queue ORDER BY position LIMIT 1")]
            if not ids:
                raise SourceError("智能采集队列与断点不符，请检查备份或结束后重新预估。")
            pages, stamp = 0, int(time.time())
        # A signed merge or an archive refresh may have filled a gap while paused.
        prior = {row["id"]: row for row in self._rows(db, """SELECT q.id,w.title,w.jp,d.status,
            d.uploaded,d.favorites,d.checked_at FROM nh_smart_queue q JOIN works w ON w.id=q.id
            LEFT JOIN nh_details d ON d.id=q.id WHERE q.id IN (SELECT value FROM json_each(?))""",
            (json.dumps(ids),))}
        def needed(row):
            if target == "metadata":
                return row["uploaded"] is None
            if target == "missing":
                return row["favorites"] is None
            if target == "stale":
                return 0 < (row["checked_at"] or 0) < job["as_of"]-job["criteria"]["days"]*DAY
            return (row["checked_at"] or 0) <= job["as_of"]
        selected = [nid for nid, old in prior.items() if needed(old)]
        unavailable = False
        uploaded = None
        if not listed and selected:
            nid = selected[0]
            detail = self._detail(db, nid)
            stamp = int(time.time())
            unavailable = not detail
            uploaded, count = detail or (None, None)
            counts = {nid: count}
        def store():
            summary = self.index.info
            changes = dict(known=summary["known"], missing_dates=summary["missing_dates"])
            observed = gaps = 0
            for nid in selected:
                old, count = prior[nid], counts[nid]
                date = uploaded or old["uploaded"]
                status = "unavailable" if unavailable else "active"
                if count is not None:
                    observed += 1
                    changes["known"] += int(old["favorites"] is None)
                    changes["checked_at"] = max(stamp, summary.get("checked_at") or 0)
                if unavailable or (count is None and target != "metadata"):
                    gaps += 1
                changes["missing_dates"] += int(not date and not unavailable) - int(
                    old["uploaded"] is None and old["status"] == "active")
                db.execute("""INSERT INTO nh_details(id,english,japanese,uploaded,favorites,checked_at,updated_at,status)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET uploaded=excluded.uploaded,
                    favorites=coalesce(excluded.favorites,nh_details.favorites),
                    checked_at=coalesce(excluded.checked_at,nh_details.checked_at),
                    updated_at=excluded.updated_at,status=excluded.status""",
                    (nid, old["title"], old["jp"], date, count, stamp if count is not None else None, stamp, status))
                self._issue(db, nid, "unavailable" if unavailable else "missing" if count is None else "", stamp)
            removed = db.execute("""DELETE FROM nh_smart_queue WHERE id IN
                (SELECT value FROM json_each(?))""", (json.dumps(ids),)).rowcount
            left = job["remaining_items"] - removed
            finished = not left or listed and page >= pages
            progress = dict(job, completed=job["completed"]+1, scanned=job["scanned"]+len(selected),
                            observed=job["observed"]+observed, unavailable=job["unavailable"]+int(unavailable),
                            remaining_items=left, unresolved=job["unresolved"]+gaps,
                            skipped=job.get("skipped",0)+removed-len(selected))
            if listed:
                progress.update(last_ids=ids, pages=pages, next_page=page+1)
            return self._commit(db, progress, changes, finished)
        return self._database(db, "保存智能采集读数", store)

    def _commit(self, db, progress, changes, finished):
        """The page, counters, and next cursor must advance in one SQLite transaction."""
        # A failed COMMIT rolls back the transaction. Rebuild its sample from the
        # original cursor, and publish changes in memory only after success.
        progress = dict(progress)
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
            if progress.get("pages") and kind != "dates":
                control["list_pages"] = progress["pages"]
            if kind == "history":
                control["history_page"] = 1 if finished else progress["next_page"]
            label = f"刷新近 {progress['days']} 天" if "days" in progress else MODES[kind]
            message = label + ("完成。" if finished else f"本批完成，下批从第 {progress['next_page']} 页继续。")
            if kind == "smart":
                progress["unresolved"] += progress["remaining_items"]
                progress["remaining_items"] = 0
                db.execute("DELETE FROM nh_smart_queue")
                message = (policy.TARGETS[progress["criteria"]["target"]]
                           + f"已结束。实际请求 {progress.get('requests',0):,} 次，"
                             f"获得 {progress['observed']:,} 条收藏读数。")
                if progress["unresolved"]:
                    message += f"本批仍有 {progress['unresolved']:,} 部未补齐。"
                if progress.get("budget_reached"):
                    message += "今日采样请求预算已用完。"
                if progress["unresolved"] and progress["method"] == "list":
                    message += "列表可能有遗漏，请重新预估或按编号补查。"
            if progress["unavailable"]:
                message += f"其中 {progress['unavailable']} 部暂不可用，已保留原记录。"
            if kind not in ("dates","smart") and progress["observed"] < progress["scanned"]:
                message += f"有 {progress['scanned']-progress['observed']:,} 条未返回收藏数，已有读数保留。"
            progress.update(phase="completed", finished_at=now, message=message)
            progress.pop("last_ids", None)
            progress.pop("fingerprints",None)
            save(db, "control", control)
        else:
            progress["message"] = "本页已保存，等待下一次请求。" if kind != "dates" else "上传时间已保存，等待下一次请求。"
            if kind == "smart":
                progress["message"] = f"进度已保存，还剩 {progress['remaining_items']:,} 部待核对。"
        progress.pop("pending",None)
        interval = self.control.get("interval",DEFAULT_INTERVAL)
        step = time.monotonic()
        # Use recent committed work, excluding time spent paused or backing off.
        duration = max(interval,step-self.step_start-self.retry_wait)
        sample = (round(duration,3),progress["scanned"]-self.job["scanned"])
        progress["samples"] = [*progress.get("samples",[])[-11:],sample]
        progress["sample_interval"] = interval
        progress["active_seconds"] = self._elapsed()
        save(db, "job", progress)
        db.commit()
        self.step_start,self.retry_wait = step,0
        self.job = progress
        self.control = control
        self.index.info.update(changes)
        self.index.revision += 1
        self.detail_id = None
        self.failure_kind = ""
        if done or progress["completed"] % 20 == 0:
            self._log("断点", "任务完成" if done else "进度已保存", MODES[kind])
        if done:
            self.index.collecting = False
            self.wait_until = 0
        if done or progress["completed"] % 20 == 0:
            self.index.on_change()
        return done

    def _run(self):
        timed_out = False
        try:
            with closing(sqlite3.connect(self.index.path, timeout=DB_TIMEOUT)) as db:
                db.row_factory = sqlite3.Row
                self._database(db, "保存任务起点", lambda: save(db, "job", self.job))
                self._log("任务", "开始或继续采集", MODES[self.job["kind"]])
                step = {"dates": self._date, "smart": self._smart}.get(self.job["kind"], self._page)
                if self.job["kind"] == "smart" and not self.job["queue_ready"]:
                    self._prepare_smart(db)
                while True:
                    self._check()
                    try:
                        done = step(db)
                    except BudgetReached:
                        done = self._database(db, "保存采样结果", lambda:
                            self._commit(db, dict(self.job, budget_reached=True), {}, True))
                    if done:
                        return
        except Paused:
            message = "已暂停。"
        except DatabaseTimeout as exc:
            timed_out = True
            self._log("资料库", "等待超时，已停止采集", self.stage, elapsed=round(DB_WAIT_LIMIT*1000))
            message = f"{exc}时资料库持续被占用，等待 {DB_WAIT_LIMIT} 秒后已暂停。"
        except SourceError as exc:
            message = str(exc)
            self._log("异常", "接口请求或校验失败", self.stage)
        except (sqlite3.Error, OSError) as exc:
            message = storage_message(exc)
            self._log("异常", "本地读写失败", self.stage+" · "+message)
        except Exception:
            self._log("异常", "任务异常中断", self.stage)
            message = "采集未完成，请检查代理设置、目录和接口格式后继续。"
        self._finish(message, timed_out)

    def _finish(self, message, timed_out):
        """Keep the worker in charge until its last checkpoint attempt finishes."""
        with self.lock:
            self.scheduled = False
            self.sample_timer = None
            self.next_sample = 0
            self.wait_until = 0
            if self.closed:
                return
            paused = self.cancel.is_set() or timed_out
            if self.cancel.is_set():
                message = "已暂停。"
            point = "最近的断点" if self.job["kind"] in ("dates","smart") else f"第 {self.job['next_page']} 页"
            if self.db_wait:
                self._log("资料库", "等待结束", self.db_wait[0],
                          elapsed=round((time.monotonic()-self.db_wait[1])*1000))
                self.db_wait = None
            self._log("任务", "暂停采集" if paused else "采集失败", self.stage)
            final = dict(self.job, phase="paused" if paused else "failed", active_seconds=self._elapsed(),
                         message=message + (f"已保存进度，可从{point}继续。" if paused else ""))
            stage = "保存暂停状态" if paused else "保存失败状态"
            self.job.update(phase="pausing", message=f"已停止采集，正在{stage}…")
        unsaved = False
        try:
            with closing(sqlite3.connect(self.index.path, timeout=0 if timed_out else DB_TIMEOUT)) as db:
                def checkpoint():
                    if not paused and self.detail_id and self.failure_kind:
                        self._issue(db, self.detail_id, self.failure_kind, int(time.time()))
                    save(db, "control", self.control)
                    save(db, "job", final)
                # A timed-out write already spent its entire wait budget.
                self._database(db, stage, checkpoint, finishing=True, retry=not timed_out)
        except Paused:
            return  # close() owns the final checkpoint.
        except (DatabaseTimeout, sqlite3.Error, OSError) as exc:
            unsaved = True
            reason = "资料库仍被占用。" if isinstance(exc, DatabaseTimeout) else storage_message(exc)
            final["message"] = (message + ("" if timed_out or message == reason else reason)
                                + "本次状态未能保存，重启后请核对上次断点。")
        with self.lock:
            if self.closed:
                return
            self.db_wait = None
            self.checkpoint_unsaved = unsaved
            self.job = final
            self._log("断点", "本次状态未保存，须核对上次断点" if unsaved else "中断进度已保存")
            self.index.collecting = False
            self.index.on_change()
