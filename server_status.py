"""Local operational status. Polling never contacts an origin or starts a job."""
from contextlib import closing
from http.client import HTTPException
import json
import os
import shutil
import sqlite3
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from client_version import APP_VERSION
from network_settings import NoTestRedirect
from nh_collector import MODES


DEFAULTS = {"recover_ex": False, "recover_nh": False, "attempts": 2, "minutes": 5, "notify": False}


def validate(settings):
    if (not isinstance(settings, dict) or settings.keys() != DEFAULTS.keys()
            or any(type(settings[key]) is not type(value) for key, value in DEFAULTS.items())
            or not 1 <= settings["attempts"] <= 5 or not 1 <= settings["minutes"] <= 120):
        raise ValueError("恢复次数须为 1～5 次，间隔须为 1～120 分钟。")
    return settings.copy()


def hook_address():
    # Only the service operator supplies the endpoint. Never accept a destination from the browser.
    url = os.getenv("EXCATALOG_ALERT_WEBHOOK", "").strip()
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname and parts.username is None and not parts.fragment:
            return url
    except ValueError:
        pass
    return ""


def ex_status(collector):
    # A covering index supplies the pending count. Avoid loading task URLs, queries or credentials.
    with closing(sqlite3.connect(collector.store.path.as_uri()+"?mode=ro",uri=True,timeout=0.3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        health = dict(db.execute("""SELECT key,value FROM collector_state
            WHERE key IN ('last_success','consecutive_failures')"""))
        job = db.execute("SELECT id,total,cached,state,message FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        pending = db.execute("SELECT count(*) FROM tasks WHERE job_id=? AND state='pending'",
                             (job["id"],)).fetchone()[0] if job else 0
    rate = eta = None
    phase = job["state"] if job else "idle"
    total = job["total"] if job else 0
    if phase == "running" and job["id"] == collector.session_job and collector.session_started is not None:
        elapsed = time.monotonic()-collector.session_started
        if elapsed >= 1 and collector.session_saved:
            rate = round(collector.session_saved*3600/elapsed)
            eta = round(pending*elapsed/collector.session_saved)
    wait = max(collector.network_retry_at, collector.cooldown_until)
    return dict(phase=phase, message=job["message"] if job else "", done=total-pending, total=total,
                unit="部", remaining=pending, cached=job["cached"] if job else 0,
                per_hour=rate, eta=eta if wait<=time.time() else None,
                last_success=health.get("last_success"), failures=health.get("consecutive_failures",0),
                wait_until=wait, verified=collector.verified, next_sample=collector.next_sample)


def nh_status(collector):
    state = collector.status(include_recent=False)
    job = state["job"] or {}
    kind = job.get("kind")
    by_id = kind == "dates" or kind == "smart" and job.get("method") == "detail"
    if kind == "tags":
        done, total, unit = job["scanned"], job["planned"], "个标签"
    elif by_id:
        done = job["completed"]
        total = job["planned"] if kind == "smart" else done+state["catalog"].get("missing_dates",0)
        unit = "部"
    else:
        done, total, unit = max(0, job.get("next_page",1)-1), job.get("pages",0), "页"
    return dict(phase="unknown" if state["error"] else job.get("phase","idle"),
                mode=MODES.get(kind,""), done=done, total=total, unit=unit, remaining=job.get("remaining"),
                per_hour=job.get("per_hour") if state["busy"] else None, eta=job.get("eta"),
                message=state["error"] or job.get("message",""), wait_until=state["wait_until"],
                failures=state["consecutive_failures"], last_success=state["last_success"],
                queued_tags=state["catalog"].get("queued_tags",0), missing_dates=state["catalog"].get("missing_dates",0),
                waiting_jobs=len(state["queue"]), date_used=state["date_used"], date_budget=state["date_budget"],
                tag_warning=job.get("tag_warning",""), request_counts=job.get("request_counts",{}),
                scheduled=state["scheduled"], verified=state["verification"].get("ok",False),
                checkpoint_unsaved=job.get("checkpoint_unsaved",False))


def resources(server):
    engine = server.maintenance.engine
    files = {"E/EX 目录": server.catalog.path, "收藏与阅读": server.catalog.favorites.path,
             "N 站目录": server.nh_index.path, "跨站索引": server.cross.path}
    result = {"sizes": {}, "disk": None, "backup": None, "warnings": []}
    try:
        usage = shutil.disk_usage(engine.data)
        result["disk"] = dict(free=usage.free,total=usage.total)
    except OSError:
        result["warnings"].append("暂时无法确认资料库所在磁盘的剩余空间。")
    for label, path in files.items():
        try:
            result["sizes"][label] = path.stat().st_size
        except FileNotFoundError:
            result["sizes"][label] = None
        except OSError:
            result["warnings"].append(label + "大小暂时无法确认。")
    try:
        inventory = engine.backup_inventory()
        latest = next(iter(inventory["backups"]), {})
        task = server.maintenance.state
        result["backup"] = dict(inventory["backup_summary"], last=latest.get("created_at"),
                                last_full=latest.get("include_catalog"), size=latest.get("size_bytes"),
                                phase=task.get("phase") if task.get("kind")=="backup" else None)
    except (OSError, ValueError):
        result["warnings"].append("无法读取备份清单，请检查备份目录和权限。")
    return result


class ServerMonitor:
    def __init__(self, server):
        self.server = server
        self.started = int(time.time())
        self.lock = threading.Lock()
        self.notices = {}
        self.warning = ""
        self.reload()
        if server.publisher:
            server.publisher.notice = self.publication
            server.publisher.webhook_ready = lambda: bool(hook_address())
        server.collector.on_interruption = lambda reason: self.interrupted("E/EX", reason)
        server.nh_collector.on_interruption = lambda reason: self.interrupted("N 站", reason)

    def reload(self):
        self.warning = ""
        try:
            with self.server.catalog.favorites.connection() as db:
                row = db.execute("SELECT value FROM app_settings WHERE key='server_monitor'").fetchone()
            settings = validate(json.loads(row[0])) if row else DEFAULTS.copy()
        except (sqlite3.Error, ValueError, TypeError, OSError):
            settings = DEFAULTS.copy()
            self.warning = "运行设置读取失败，已关闭额外恢复与通知，请核对后重新保存。"
        self._apply(settings)

    def _apply(self, settings):
        self.settings = settings
        for worker, key in ((self.server.collector, "recover_ex"), (self.server.nh_collector, "recover_nh")):
            worker.retry_policy = (settings["attempts"] if settings[key] else 0, settings["minutes"]*60)

    def configure(self, values):
        settings = validate(values)
        if settings["notify"] and not hook_address():
            raise ValueError("服务端尚未配置有效的 HTTPS 通知地址，设置未保存。")
        with self.server.catalog.favorites.connection() as db:
            db.execute("INSERT OR REPLACE INTO app_settings VALUES('server_monitor',?)", (json.dumps(settings),))
        self._apply(settings)
        self.warning = ""
        return dict(settings=settings, message="设置已保存。通知立即生效，网络恢复设置从下次开始或继续采集时生效。")

    def interrupted(self, site, reason):
        # The worker supplies a fixed category. No work ids, credentials or raw error text.
        self._notice(site, reason, self.settings["notify"], "中断")

    def publication(self, reason, enabled):
        self._notice("发布提醒" if reason.startswith("已超过") else "订阅发布", reason, enabled, "发布")

    def _notice(self, site, reason, enabled, kind):
        event = dict(site=site, reason=reason, at=int(time.time()))
        url = hook_address() if enabled else ""
        notice = dict(event, state="sending" if url else "local",
                      message=f"正在发送{kind}通知…" if url else f"已在本页记录{kind}结果。")
        with self.lock:
            self.notices[site] = notice
        if url:
            try:
                threading.Thread(target=self._send, args=(url, event, notice),
                                 name="collector-notice", daemon=True).start()
            except RuntimeError:
                notice.update(state="failed", message="通知发送任务未启动。")

    def _send(self, url, event, notice):
        try:
            request = Request(url, data=json.dumps(event, ensure_ascii=False).encode(),
                              headers={"Content-Type":"application/json; charset=utf-8"})
            with build_opener(self.server.network.handler(), NoTestRedirect()).open(request, timeout=10) as response:
                ok = 200 <= response.status < 300
                message = "通知端已接收。" if ok else f"通知端返回 HTTP {response.status}。"
                state = "sent" if ok else "failed"
        except HTTPError as error:
            error.close()
            state, message = "failed", f"通知未成功，通知端返回 HTTP {error.code}。"
        except (OSError, HTTPException, ValueError):
            state, message = "unknown", "发送结果暂无法确认，请核对通知端和网络设置。"
        with self.lock:
            notice.update(state=state, message=message)

    def status(self):
        server = self.server
        with server.catalog_gate:
            try:
                ex = ex_status(server.collector)
            except (sqlite3.Error, OSError):
                ex = dict(phase="unknown",message="E/EX 任务暂时无法读取，请检查资料库。")
            nh = nh_status(server.nh_collector)
        publication = (server.publisher.monitor_status() if server.publisher else
                       dict(available=False, message=server.publish_error or "本服务未启用订阅发布。"))
        with self.lock:
            notices = [notice.copy() for notice in self.notices.values()]
        return dict(now=int(time.time()), started=self.started, version=APP_VERSION, ex=ex, nh=nh,
                    resources=resources(server), publication=publication, settings=self.settings,
                    notices=notices, webhook_ready=bool(hook_address()), warning=self.warning)
