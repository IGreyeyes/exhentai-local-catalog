"""Persistent favorite counts and a single, deliberately paced metadata collector."""

from contextlib import contextmanager, nullcontext
from base64 import b64decode, b64encode
from collections import deque
from dataclasses import dataclass
from datetime import timezone
from html.parser import HTMLParser
from http.client import HTTPException
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4
import json
import hashlib
import logging
import math
import re
import secrets
import sqlite3
import observations
import daily_rank
import personal_library
import collection_policy as policy
import threading
import time

from collector_diagnostics import CollectorDiagnostics, network_reason
from collector_performance import CollectorPerformance, guard_settings
from collector_identity import read_identity, validate_collector
from credentials import _dpapi

HOSTS = {"exhentai.org", "e-hentai.org"}
REQUEST_INTERVALS = (0.5, 1, 1.5, 2, 2.5, 3)
DEFAULT_REQUEST_INTERVAL = 3
DEFAULT_AUTO_PAUSE = {"auto_pause_enabled": False, "auto_pause_work_minutes": 60.0, "auto_pause_rest_minutes": 10.0}
RATE_LIMIT_RETRY_DELAYS = (3600, 7200, 14400)


def auto_pause_settings(values, previous=None):
    result = {**DEFAULT_AUTO_PAUSE, **(previous or {})}
    result.update({key: values[key] for key in DEFAULT_AUTO_PAUSE if key in values})
    if not isinstance(result["auto_pause_enabled"], bool):
        raise ValueError("定时休息须为开关值。")
    for key, label in (("auto_pause_work_minutes", "连续采集时间"), ("auto_pause_rest_minutes", "休息时间")):
        value = result[key]
        try:
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError
            minutes = float(value)
            if not math.isfinite(minutes) or not 0.1 <= minutes <= 1440:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{label}须为 0.1～1440 分钟，可填写小数。") from None
        result[key] = minutes
    return result


def request_interval(value):
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError
        interval = float(value)
        if not math.isfinite(interval) or not 0.5 <= interval <= 3600:
            raise ValueError
        return interval
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("请求间隔须为 0.5～3600 秒，可填写小数。") from error


def validate_collector_proxy(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 for c in value):
        raise ValueError("代理地址格式不正确。")
    proxy = value.strip()
    if proxy:
        try:
            parsed = urlparse(proxy)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                    or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
                    or any(c.isspace() for c in proxy)):
                raise ValueError
            if parsed.port is not None and not 1 <= parsed.port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("代理请填写有效的 HTTP 代理地址，例如 http://127.0.0.1:7890；无需代理时可留空。") from None
    return proxy


def encode_collector_proxy(proxy):
    try:
        protected = b64encode(_dpapi(proxy.encode("utf-8"), True)).decode("ascii") if proxy else ""
    except (ValueError, OSError):
        raise ValueError("无法加密保存采集代理，请确认使用当前 Windows 用户；原设置已保留。") from None
    return json.dumps({"version": 1, "protected": protected})


JOIN_FAVORITES = " LEFT JOIN collected.favorites AS f ON f.gid = g.gid "
JOIN_RATINGS = " LEFT JOIN collected.rating_counts AS rc ON rc.gid = g.gid "
READING_STATES = {"none", "planned", "reading", "watched", "ignored"}


def gallery_url(host,gid,token):
    if host not in HOSTS or not isinstance(gid,int) or isinstance(gid,bool) or gid<=0 or not re.fullmatch(r"[0-9a-fA-F]{10}",str(token or "")):
        return None
    return f"https://{host}/g/{gid}/{token}/"


def retry_after_seconds(value, default=0):
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]+", value):
            return max(60, int(value))
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(60, math.ceil(retry_at.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return default


class CollectionPaused(Exception):
    def __init__(self, message, cooldown=0):
        super().__init__(message)
        self.cooldown = cooldown


class RateLimitPaused(CollectionPaused):
    """A source response that permits a delayed, single-item recovery check."""


class GalleryUnavailable(Exception):
    pass


class GalleryAccessUncertain(CollectionPaused):
    """An individual unavailable response that still needs browser confirmation."""
    pass


class RetryableFetch(Exception):
    pass


@dataclass(frozen=True)
class GalleryCounts:
    favorite_count: int
    rating_count: int | None = None


class FavoriteParser(HTMLParser):
    def __init__(self, element_id="favcount"):
        super().__init__(convert_charrefs=True)
        self.element_id = element_id
        self.depth = 0
        self.values = []
        self.current = []

    def handle_starttag(self, tag, attributes):
        if self.depth:
            if tag not in {"br", "img", "input", "hr", "meta", "link", "wbr"}:
                self.depth += 1
        elif dict(attributes).get("id") == self.element_id:
            self.depth = 1
            self.current = []

    def handle_endtag(self, tag):
        if tag in {"br", "img", "input", "hr", "meta", "link", "wbr"}:
            return
        if self.depth:
            self.depth -= 1
            if self.depth == 0:
                self.values.append("".join(self.current).strip())

    def handle_data(self, text):
        if self.depth:
            self.current.append(text)


class SourceNoticeParser(HTMLParser):
    """Read page notices without matching JavaScript, CSS or HTML comments."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.text = []

    def handle_starttag(self, tag, attributes):
        if tag in {"script", "style", "template"}:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()

    def handle_data(self, text):
        if not self.hidden:
            self.text.append(text)


def source_page_notice(html, gallery_fields=None):
    if gallery_fields is None:
        fields = FavoriteParser()
        fields.feed(html)
        gallery_fields = len(fields.values) == 1
    if "cf-chl-" in html.lower():
        return CollectionPaused("源站要求浏览器验证，已暂停。请在源站完成验证；程序不会自动处理验证页。")
    # A real gallery can quote access notices in its comments or description.
    # HTTP errors and structural challenge markers are checked independently.
    if gallery_fields:
        return None
    parser = SourceNoticeParser()
    parser.feed(html)
    lower = re.sub(r"\s+", " ", " ".join(parser.text)).lower()
    for marker, label in (("excessive pageloads", "页面访问过多"), ("too many requests", "请求过多"),
                          ("temporarily banned", "临时封禁"), ("ip address has been", "IP 受限")):
        if marker in lower:
            notice = RateLimitPaused("源站返回请求受限提示，已暂停并设置保护冷却。浏览器可打开同一作品后，可点击“浏览器已恢复，单次验证”检查客户端访问；请同时核对 Cookie 和代理。", 3600)
            notice.reason = label
            return notice
    if any(text in lower for text in ("just a moment...", "verify you are human", "checking your browser")):
        return CollectionPaused("源站要求浏览器验证，已暂停。请在源站完成验证；程序不会自动处理验证页。")
    if any(text in lower for text in ("please log in", "please login", "not logged in", "must be logged in", "must log in")):
        return CollectionPaused("源站要求登录，已暂停。请从浏览器中同一源站的作品页重新填写 Cookie，并核对客户端 HTTP 代理。")
    if "gallery not found" in lower:
        return GalleryUnavailable("源站提示 Gallery not found：未找到这部作品，可能已删除或回退到旧版本。")
    if "this gallery has been removed" in lower:
        return GalleryUnavailable("源站明确提示 This gallery has been removed：这部作品已移除。")
    if "this gallery is pining for the fjords" in lower:
        return GalleryUnavailable("源站提示 This gallery is pining for the fjords：这部作品已下架。")
    if any(text in lower for text in ("gallery not available", "this gallery is unavailable", "this gallery is not available")):
        return GalleryAccessUncertain("源站返回 Gallery Not Available / 作品不可用提示，且没有收藏数字段；尚不能确认作品已删除。若浏览器可打开同一链接，请核对该源站的三项 Cookie 和客户端 HTTP 代理。若浏览器也无法打开，可确认不可访问并跳过。")
    return None


def parse_favorite_count(html, expected_gid=None):
    if expected_gid is not None:
        identity = re.search(r"\b(?:var|let|const)\s+gid\s*=\s*(\d+)", html)
        if identity and int(identity[1]) != int(expected_gid):
            raise CollectionPaused("返回了其他作品的页面，已暂停以避免写错收藏数。")
    parser = FavoriteParser()
    parser.feed(html)
    notice = source_page_notice(html, gallery_fields=len(parser.values) == 1)
    if notice:
        raise notice
    if len(parser.values) != 1:
        raise CollectionPaused("未找到可靠的收藏数字段，可能是登录失效、提示页或页面格式变化。请检查源站访问。")
    value = parser.values[0].strip()
    if value.casefold() == "never":
        return 0
    if value.casefold() == "once":
        return 1
    match = re.fullmatch(r"(\d+|\d{1,3}(?:,\d{3})+)(?:\s+times?)?", value, re.I)
    if not match:
        raise CollectionPaused("收藏数字段格式无法识别，已暂停；没有把未知值记为零。")
    digits = match[1].replace(",", "").lstrip("0") or "0"
    if len(digits) > 19 or int(digits) > 2**63 - 1:
        raise CollectionPaused("收藏数超出可保存范围，已暂停；没有覆盖已有收藏数。")
    return int(digits)


def parse_gallery_counts(html, expected_gid=None):
    """Validate favorites first; a missing or malformed rating count stays unknown."""
    count = parse_favorite_count(html, expected_gid)
    parser = FavoriteParser("rating_count")
    parser.feed(html)
    ratings = None
    if len(parser.values) == 1 and re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", parser.values[0]):
        digits = parser.values[0].replace(",", "")
        if len(digits) <= 19:
            value = int(digits)
            if value <= 2**63 - 1:
                ratings = value
    return GalleryCounts(count, ratings)


class SameGalleryRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        old, new = urlparse(request.full_url), urlparse(newurl)
        if new.scheme != "https" or new.hostname != old.hostname or new.path.rstrip("/") != old.path.rstrip("/"):
            error = CollectionPaused("源站跳转到了登录页或其他地址，已停止请求。请检查登录状态。")
            error.redirect_status = code
            raise error
        return super().redirect_request(request, fp, code, message, headers, newurl)


def diagnostic_reason(error, trace):
    """Map response types to fixed labels only, including errors from test transports."""
    status = trace.get("status")
    if isinstance(error, RateLimitPaused):
        if status == 429:
            return "源站限流"
        return "网页提示" + getattr(error, "reason", "请求受限")
    if isinstance(error, GalleryAccessUncertain):
        return "作品访问受限，未确认删除"
    if isinstance(error, GalleryUnavailable):
        return "作品已移除或未找到"
    if isinstance(error, RetryableFetch):
        if status and status >= 500:
            return "源站服务异常"
        return "网络响应中断或不完整"
    if status in (401, 403):
        return "源站拒绝访问"
    if "浏览器验证" in str(error):
        return "需要浏览器验证"
    if "未找到可靠" in str(error):
        return "未识别到收藏数字段"
    if "登录" in str(error):
        return "登录或跳转异常"
    return "源站响应或页面解析异常"


def fetch_favorites(settings, gid, token, network=None):
    if settings["host"] not in HOSTS or not re.fullmatch(r"[0-9a-fA-F]{10}", str(token)):
        raise GalleryUnavailable("作品链接信息无效。")
    url = f"https://{settings['host']}/g/{int(gid)}/{token}/"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/132.0.0.0 Safari/537.36", "Accept": "text/html", "Accept-Encoding": "identity"}
    if settings.get("cookies"):
        headers["Cookie"] = settings["cookies"]
    handlers = [SameGalleryRedirect()]
    if network is not None:
        handlers.append(network.handler(legacy_proxy=settings.get("proxy", "")))
    elif settings.get("proxy"):
        handlers.append(ProxyHandler({"https": settings["proxy"], "http": settings["proxy"]}))
    opener = build_opener(*handlers)
    trace = settings.get("_trace", {})
    request = Request(url, headers=headers)
    try:
        with opener.open(request, timeout=25) as response:
            status = getattr(response, "status", None)
            if type(status) is int:
                trace["status"] = status
            retry_after = response.headers.get("Retry-After", "")
            if "text/html" not in response.headers.get("Content-Type", "").lower():
                raise CollectionPaused("源站没有返回作品网页，请检查账号权限及 Cookie。")
            content = response.read(4 * 1024 * 1024 + 1)
            if len(content) > 4 * 1024 * 1024:
                raise CollectionPaused("作品页面大小异常，已暂停。")
            remaining = getattr(response, "length", None)
            if type(remaining) is int and remaining > 0:
                raise RetryableFetch("作品网页未完整接收，请检查网络或代理后重试。")
        try:
            return parse_gallery_counts(content.decode("utf-8", errors="replace"), gid)
        except RateLimitPaused as error:
            error.cooldown = max(error.cooldown, retry_after_seconds(retry_after))
            raise
    except HTTPError as error:
        code = error.code
        trace["status"] = code
        retry_after = error.headers.get("Retry-After", "")
        if code in {404, 410}:
            try:
                content = error.read(4 * 1024 * 1024 + 1)
                remaining = getattr(error.fp, "length", None)
                if type(remaining) is int and remaining > 0:
                    raise RetryableFetch("源站错误响应未完整接收，请检查网络或代理后重试。")
                notice = source_page_notice(content.decode("utf-8", errors="replace")) if len(content) <= 4 * 1024 * 1024 else None
            except (HTTPException, URLError, TimeoutError, ConnectionError, OSError):
                raise RetryableFetch("源站错误响应接收中断，请检查网络或代理后重试。") from None
            finally:
                error.close()
            if notice:
                if isinstance(notice, GalleryUnavailable):
                    raise GalleryUnavailable(f"{notice}（HTTP {code}）") from None
                if isinstance(notice, RateLimitPaused):
                    notice.cooldown = max(notice.cooldown, retry_after_seconds(retry_after))
                    trace["reason"] = diagnostic_reason(notice, trace)
                raise type(notice)(f"{notice}（HTTP {code}）", notice.cooldown) from None
            raise GalleryAccessUncertain(f"源站返回 HTTP {code}，但未确认作品已删除；未将本条记为作品失败。若浏览器可打开同一链接，请核对 Cookie、账号权限及客户端 HTTP 代理；浏览器也无法打开时，可确认不可访问并跳过。") from None
        error.close()
        if code == 429:
            cooldown = retry_after_seconds(retry_after, default=900)
            raise RateLimitPaused("源站限流（HTTP 429），已暂停；冷却结束后可手动继续。", cooldown) from None
        if code in {401, 403}:
            raise CollectionPaused(f"源站拒绝访问（HTTP {code}），请检查登录状态、权限或浏览器验证。") from None
        if code >= 500:
            failure = RetryableFetch(f"源站暂时不可用（HTTP {code}）。")
            failure.retry_after = retry_after_seconds(retry_after)
            raise failure from None
        raise CollectionPaused(f"源站返回 HTTP {code}，已暂停。") from None
    except CollectionPaused as error:
        if hasattr(error, "redirect_status"):
            trace["status"] = error.redirect_status
        raise
    except HTTPException:
        raise RetryableFetch("网络响应中断或格式异常，请检查网络或代理后重试。") from None
    except (URLError, TimeoutError, ConnectionError, OSError) as error:
        trace["reason"] = network_reason(error)
        if trace["reason"] in ("TLS 证书校验失败", "代理认证失败（HTTP 407）"):
            raise CollectionPaused(trace["reason"] + "，请核对网络设置后继续。") from None
        raise RetryableFetch("网络连接失败或超时，请检查系统代理或网络。") from None
    finally:
        trace["proxied"] = request.has_proxy() or bool(getattr(request, "_tunnel_host", None))


def collection_error_details(error):
    """Only expose fixed error labels, never exception text or traceback locals."""
    error_type = type(error)
    kind = error_type.__name__ if error_type.__module__ in {"builtins", "sqlite3", "http.client"} else "Exception"
    code = getattr(error, "sqlite_errorcode", None)
    sqlite_codes = {
        sqlite3.SQLITE_BUSY: ("SQLITE_BUSY", "资料库暂时被占用，请等待当前资料库操作结束后再继续。"),
        sqlite3.SQLITE_LOCKED: ("SQLITE_LOCKED", "资料库暂时被锁定，请等待当前资料库操作结束后再继续。"),
        sqlite3.SQLITE_FULL: ("SQLITE_FULL", "资料库所在磁盘空间不足，请释放空间后再继续。"),
        sqlite3.SQLITE_READONLY: ("SQLITE_READONLY", "资料库无法写入，请检查文件夹的写入权限。"),
        sqlite3.SQLITE_IOERR: ("SQLITE_IOERR", "资料库读写失败，请检查磁盘状态与写入权限。"),
        sqlite3.SQLITE_CORRUPT: ("SQLITE_CORRUPT", "资料库可能损坏，请保留现有文件并核对备份。"),
        sqlite3.SQLITE_NOTADB: ("SQLITE_NOTADB", "资料库格式异常，请保留现有文件并核对备份。"),
    }
    label, advice = sqlite_codes.get(code & 0xff if type(code) is int else None,
                                    ("", "可预估后继续；若重复出现，请反馈此提示中的错误类型与阶段。"))
    return kind, label, advice


class FavoriteStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS favorites (
                    gid INTEGER PRIMARY KEY, favorite_count INTEGER NOT NULL CHECK(favorite_count >= 0),
                    checked_at INTEGER NOT NULL, source TEXT NOT NULL,
                    collector_id TEXT NOT NULL DEFAULT '', collector_name TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, query_json TEXT NOT NULL, host TEXT NOT NULL,
                    state TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, message TEXT NOT NULL DEFAULT '',
                    cooldown_until INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    job_id INTEGER NOT NULL, gid INTEGER NOT NULL, token TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '', PRIMARY KEY(job_id,gid)
                );
                CREATE INDEX IF NOT EXISTS task_queue ON tasks(job_id,state,gid);
                CREATE TABLE IF NOT EXISTS collector_state (key TEXT PRIMARY KEY,value INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS manual_owner ON app_settings(value) WHERE key GLOB 'nh_link:*';
                CREATE TABLE IF NOT EXISTS link_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, stamp INTEGER NOT NULL,
                    planned INTEGER NOT NULL, applied INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS link_edits (
                    batch INTEGER, gid INTEGER, rejected_id INTEGER, prior INTEGER, value INTEGER,
                    undone INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(batch,gid,rejected_id)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS link_edits_gid ON link_edits(gid,batch) WHERE undone=0;
                CREATE INDEX IF NOT EXISTS favorites_checked_gid ON favorites(checked_at DESC,gid DESC);
                CREATE INDEX IF NOT EXISTS favorites_count_gid ON favorites(favorite_count DESC,gid DESC);
                CREATE TABLE IF NOT EXISTS rating_counts (
                    gid INTEGER PRIMARY KEY, rating_count INTEGER NOT NULL CHECK(rating_count >= 0),
                    checked_at INTEGER NOT NULL, source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cloud_self_snapshots (
                    gid INTEGER PRIMARY KEY, collector_id TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cloud_applied (
                    gid INTEGER PRIMARY KEY, payload TEXT NOT NULL, original TEXT
                );
                CREATE TABLE IF NOT EXISTS cloud_upload_ack (
                    gid INTEGER PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cloud_upload_snapshots (
                    gid INTEGER PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS collection_failures (
                    gid INTEGER PRIMARY KEY,token TEXT NOT NULL,source TEXT NOT NULL,
                    failed_at INTEGER NOT NULL,error TEXT NOT NULL,attempts INTEGER NOT NULL,
                    job_id INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS failures_date_gid ON collection_failures(failed_at DESC,gid DESC);
                CREATE INDEX IF NOT EXISTS failures_job_gid ON collection_failures(job_id,gid);
                CREATE TABLE IF NOT EXISTS record_status (
                    gid INTEGER PRIMARY KEY,
                    state TEXT NOT NULL DEFAULT 'none' CHECK(state IN ('none','planned','reading','watched','ignored')),
                    opened_count INTEGER NOT NULL DEFAULT 0 CHECK(opened_count >= 0),
                    first_opened_at INTEGER,
                    last_opened_at INTEGER,
                    state_updated_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS record_status_state_gid ON record_status(state,gid DESC);
                CREATE INDEX IF NOT EXISTS record_status_opened_gid ON record_status(last_opened_at DESC,gid DESC);
            """)
            observations.install(db)
            daily_rank.install(db)
            personal_library.install(db)
            columns = {row[1] for row in db.execute("PRAGMA table_info(favorites)")}
            for column in ("collector_id", "collector_name"):
                if column not in columns:
                    db.execute(f"ALTER TABLE favorites ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            # Legacy counts may include imported data, so their authors remain unknown.
            db.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES('collector_id',?)", (str(uuid4()),))
            db.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES('collector_name','')")
            db.execute("""INSERT OR IGNORE INTO app_settings(key,value)
                SELECT 'collector_identity_initialized',CASE WHEN value='' THEN '0' ELSE '1' END
                FROM app_settings WHERE key='collector_name'
            """)
            read_identity(db)
            # Deactivate legacy upload tracking without deleting a user's old data.
            for table in ("favorites", "rating_counts"):
                for event in ("insert", "update", "delete"):
                    db.execute(f"DROP TRIGGER IF EXISTS cloud_dirty_{table}_{event}")
            if "selection_json" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN selection_json TEXT NOT NULL DEFAULT '{}'")
            if "priority" not in {row[1] for row in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
            if "current_round" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN current_round INTEGER NOT NULL DEFAULT 1")
            if "round_no" not in {row[1] for row in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN round_no INTEGER NOT NULL DEFAULT 1")
            if "failure_reused" not in {row[1] for row in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN failure_reused INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE INDEX IF NOT EXISTS task_priority_queue ON tasks(job_id,state,priority,gid DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS task_round_queue ON tasks(job_id,round_no,state,priority)")
            db.execute("CREATE INDEX IF NOT EXISTS task_attempted_gid ON tasks(gid,attempts)")
            if db.execute("SELECT 1 FROM app_settings WHERE key='failure_records_migrated'").fetchone() is None:
                # Old queues did not store per-item timestamps. Their task update time is the fallback.
                db.execute("""
                    INSERT OR IGNORE INTO collection_failures(gid,token,source,failed_at,error,attempts,job_id)
                    SELECT t.gid,t.token,j.host,j.updated_at,t.error,t.attempts,t.job_id
                    FROM tasks AS t JOIN jobs AS j ON j.id=t.job_id
                    WHERE t.state='failed'
                      AND NOT EXISTS(SELECT 1 FROM tasks AS newer WHERE newer.gid=t.gid AND newer.job_id>t.job_id AND newer.state IN ('done','failed','skipped'))
                      AND NOT EXISTS(SELECT 1 FROM favorites AS f WHERE f.gid=t.gid AND f.checked_at>j.updated_at)
                    ORDER BY t.job_id DESC
                """)
                db.execute("INSERT INTO app_settings(key,value) VALUES('failure_records_migrated','1')")

    def collector_identity(self):
        with self.connection() as db:
            return read_identity(db)

    def set_collector_name(self, name, initialize=False):
        if not isinstance(name, str):
            raise ValueError("采集者昵称必须是文本。")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            identity = read_identity(db)
            updated = validate_collector(identity["collector_id"], name.strip())
            initialized = db.execute("SELECT value FROM app_settings WHERE key='collector_identity_initialized'").fetchone()
            if initialize and initialized and initialized[0] == '1' and updated != identity:
                raise ValueError("采集身份已生成，请点击「修改昵称」修改；已有 ID 不会重新生成。")
            identity = updated
            self._set_identity(db, identity)
        return identity

    def set_collector_identity(self, identity, expected_id):
        identity = validate_collector(**identity)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if read_identity(db)["collector_id"] != expected_id:
                raise ValueError("当前采集身份已变化，请重新检查身份文件。")
            self._set_identity(db, identity)
        return identity

    @staticmethod
    def _set_identity(db, identity):
        db.executemany("UPDATE app_settings SET value=? WHERE key=?", ((value, key) for key, value in identity.items()))
        db.execute("INSERT INTO app_settings(key,value) VALUES('collector_identity_initialized','1') ON CONFLICT(key) DO UPDATE SET value='1'")
        db.execute("UPDATE favorites SET collector_name=? WHERE collector_id=?", (identity["collector_name"], identity["collector_id"]))

    def get_tag_blacklist(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM app_settings WHERE key='tag_blacklist'").fetchone()
        if row is None:
            return []
        try:
            values = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(values, list):
            return []
        return [value for value in values if isinstance(value, str) and 0 < len(value) <= 200]

    def set_tag_blacklist(self, tags):
        values = sorted(set(tags))
        with self.connection() as db:
            db.execute(
                "INSERT INTO app_settings(key,value) VALUES('tag_blacklist',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(values, ensure_ascii=False, separators=(",", ":")),),
            )
        return values

    def get_record_view(self):
        return self._get_display_view("records_view")

    def get_search_view(self):
        return self._get_display_view("search_view")

    def _get_display_view(self, key):
        with self.connection() as db:
            row = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if row[0] == "minimal-tags":
            return "minimal"
        return row[0] if row[0] in ("minimal", "compact", "extended", "thumbnails") else None

    def set_record_view(self, view):
        return self._set_display_view("records_view", view)

    def set_search_view(self, view):
        return self._set_display_view("search_view", view)

    def _set_display_view(self, key, view):
        if view not in ("minimal", "compact", "extended", "thumbnails"):
            raise ValueError("请选择有效的显示方式。")
        with self.connection() as db:
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, view))
        return view

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path.as_uri(), uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def save(self, gid, count, host, rating_count=None):
        with self.connection() as db:
            self._save(db, gid, count, host, rating_count)

    @staticmethod
    def _save(db, gid, count, host, rating_count=None):
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError("Invalid favorite count")
        if rating_count is not None and (type(rating_count) is not int or not 0 <= rating_count <= 2**63 - 1):
            raise ValueError("Invalid rating count")
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        identity = read_identity(db)
        checked_at = int(time.time())
        db.execute("""INSERT INTO favorites(gid,favorite_count,checked_at,source,collector_id,collector_name)
            VALUES (?,?,?,?,?,?) ON CONFLICT(gid) DO UPDATE SET
            favorite_count=excluded.favorite_count,checked_at=excluded.checked_at,source=excluded.source,
            collector_id=excluded.collector_id,collector_name=excluded.collector_name
        """, (gid,count,checked_at,host,identity["collector_id"],identity["collector_name"]))
        if rating_count is not None:
            db.execute("""INSERT INTO rating_counts(gid,rating_count,checked_at,source) VALUES(?,?,?,?)
                ON CONFLICT(gid) DO UPDATE SET rating_count=excluded.rating_count,
                    checked_at=excluded.checked_at,source=excluded.source
            """, (gid,rating_count,checked_at,host))
        snapshot = {"gid": gid, "favorite_count": count, "rating_count": rating_count,
                    "checked_at": checked_at, "source": host, **identity}
        db.execute("INSERT INTO cloud_self_snapshots VALUES(?,?,?) ON CONFLICT(gid) DO UPDATE SET collector_id=excluded.collector_id,payload=excluded.payload",
                   (gid,identity["collector_id"],json.dumps(snapshot,ensure_ascii=False,sort_keys=True,separators=(",", ":"))))
        db.execute("DELETE FROM collection_failures WHERE gid=?",(gid,))

    @staticmethod
    def _save_failure(db,gid,token,host,error,attempts,job_id):
        db.execute("""INSERT INTO collection_failures VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(gid) DO UPDATE SET token=excluded.token,source=excluded.source,
            failed_at=excluded.failed_at,error=excluded.error,attempts=excluded.attempts,job_id=excluded.job_id
        """,(gid,token,host,int(time.time()),str(error),attempts,job_id))

    def mark_opened(self, gid):
        if isinstance(gid, bool) or not isinstance(gid, int) or gid <= 0:
            raise ValueError("作品 ID 不正确。")
        now = int(time.time())
        with self.connection() as db:
            if db.execute("SELECT 1 FROM favorites WHERE gid=? UNION ALL SELECT 1 FROM collection_failures WHERE gid=? UNION ALL SELECT 1 FROM record_status WHERE gid=? AND state!='none'", (gid,gid,gid)).fetchone() is None:
                raise ValueError("这条作品还没有采集记录。")
            db.execute("""
                INSERT INTO record_status(gid,state,opened_count,first_opened_at,last_opened_at)
                VALUES (?,'none',1,?,?)
                ON CONFLICT(gid) DO UPDATE SET
                    opened_count=record_status.opened_count+1,
                    first_opened_at=COALESCE(record_status.first_opened_at,excluded.first_opened_at),
                    last_opened_at=excluded.last_opened_at
            """, (gid, now, now))
            row = db.execute("SELECT * FROM record_status WHERE gid=?", (gid,)).fetchone()
        return dict(row)

    def set_reading_state(self, gids, state, *, from_catalog=False):
        if state not in READING_STATES:
            raise ValueError("请选择有效的阅读状态。")
        if not isinstance(gids, list) or not 1 <= len(gids) <= 1000:
            raise ValueError("每次可标记 1～1000 条记录。")
        if any(isinstance(gid, bool) or not isinstance(gid, int) or gid <= 0 for gid in gids):
            raise ValueError("作品 ID 列表不正确。")
        unique = list(dict.fromkeys(gids))
        placeholders = ",".join("?" for _ in unique)
        now = time.time()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            found = {row[0] for row in db.execute(f"SELECT gid FROM favorites WHERE gid IN ({placeholders}) UNION SELECT gid FROM collection_failures WHERE gid IN ({placeholders})", (*unique,*unique))}
            missing = [gid for gid in unique if gid not in found]
            if missing and not from_catalog:
                marked = {row[0] for row in db.execute(f"SELECT gid FROM record_status WHERE state!='none' AND gid IN ({placeholders})", unique)}
                missing = [gid for gid in missing if gid not in marked]
                if missing:
                    raise ValueError(f"有 {len(missing)} 条作品还没有采集记录。")
            previous = dict(db.execute(f"SELECT state,COUNT(*) FROM record_status WHERE gid IN ({placeholders}) GROUP BY state", unique))
            previous["none"] = previous.get("none", 0) + len(unique) - sum(previous.values())
            state_changes = {value: (len(unique) if value == state else 0) - previous.get(value, 0)
                             for value in sorted(READING_STATES)}
            db.executemany("""
                INSERT INTO record_status(gid,state,state_updated_at) VALUES (?,?,?)
                ON CONFLICT(gid) DO UPDATE SET state=excluded.state,state_updated_at=excluded.state_updated_at
            """, ((gid, state, now) for gid in unique))
            rows = [dict(row) for row in db.execute(f"SELECT * FROM record_status WHERE gid IN ({placeholders}) ORDER BY gid", unique)]
        return {"updated": len(rows), "state": state, "items": rows, "state_changes": state_changes}

    def remember_cooldown(self, until):
        with self.connection() as db:
            db.execute("INSERT INTO collector_state VALUES ('cooldown_until',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (int(until),))

    def remember_cooldown_probe(self, until):
        with self.connection() as db:
            db.execute("INSERT INTO collector_state VALUES ('cooldown_probe_after',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (int(until),))

    @staticmethod
    def clear_cooldown(db):
        db.execute("UPDATE collector_state SET value=0 WHERE key IN ('cooldown_until','cooldown_probe_after')")
        db.execute("UPDATE jobs SET cooldown_until=0,message=CASE WHEN state='paused' THEN '源站访问验证成功，冷却已解除。原任务保持暂停，请重新预估并确认继续。' ELSE message END WHERE cooldown_until>0")

    def latest(self):
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                return None
            result = dict(row)
            counts = dict(db.execute("SELECT state,COUNT(*) FROM tasks WHERE job_id=? GROUP BY state", (row["id"],)))
            reused_failures = db.execute(
                "SELECT SUM(failure_reused) FROM tasks WHERE job_id=? AND state='failed'", (row["id"],)
            ).fetchone()[0] if counts.get("failed") else 0
            result.update(pending=counts.get("pending",0), succeeded=counts.get("done",0), failed=counts.get("failed",0),
                          reused_failures=reused_failures)
            result["cached"] += counts.get("skipped",0)
            result["query"] = json.loads(result.pop("query_json"))
            result["selection"] = json.loads(result.pop("selection_json","{}"))
            result["collection_mode"] = result["selection"].get("collection_mode","full")
            if result["collection_mode"] == "rounds":
                current = dict(db.execute("""
                    SELECT COUNT(*) AS total,
                           SUM(state='pending') AS pending,SUM(state='done') AS succeeded,
                           SUM(state='failed') AS failed,SUM(state='skipped') AS cached
                    FROM tasks WHERE job_id=? AND round_no=?
                """, (row["id"],row["current_round"])).fetchone())
                current = {key:value or 0 for key,value in current.items()}
                unfinished = db.execute("SELECT COUNT(DISTINCT round_no) FROM tasks WHERE job_id=? AND round_no<=? AND state='pending'",(row["id"],row["current_round"])).fetchone()[0]
                remaining = db.execute("SELECT COUNT(*) FROM tasks WHERE job_id=? AND round_no>? AND state='pending'",(row["id"],row["current_round"])).fetchone()[0]
                total_rounds = result["selection"]["round_count"]
                result["round_progress"] = {
                    "current":row["current_round"],"total":total_rounds,"active":current,
                    "completed":min(total_rounds,row["current_round"])-unfinished,"remaining":remaining,
                }
            result["recent_errors"] = []
            for entry in db.execute("SELECT gid,token,error,attempts,round_no,failure_reused FROM tasks WHERE job_id=? AND state='failed' ORDER BY failure_reused ASC,gid DESC LIMIT 5", (row["id"],)):
                item=dict(entry)
                item["source_url"]=gallery_url(row["host"],item["gid"],item.pop("token"))
                result["recent_errors"].append(item)
            return result


class Collector:
    def __init__(self, catalog, fetcher=fetch_favorites, on_completed=None, network=None):
        self.catalog, self.store, self.fetcher = catalog, catalog.favorites, fetcher
        if network is not None and fetcher is fetch_favorites:
            self.fetcher = lambda settings, gid, token: fetch_favorites(settings, gid, token, network=network)
        self.diagnostics = CollectorDiagnostics(catalog.path)
        self.on_completed = on_completed
        self.lock = threading.RLock()
        self.thread = None
        self.interrupt = threading.Event()
        self.settings = None
        self.verified = False
        self.verification_unavailable = set()
        self.verification_issues = {}
        self.last_request = 0.0
        self.response_times = deque(maxlen=20)
        self.session_requests = 0
        self.session_saved = 0
        self.session_started = None
        self.session_elapsed = None
        self.session_job = None
        self.preview_data = None
        self.next_sample = 0
        self.sample_notice = ""
        self.cooldown_until = 0
        self.cooldown_probe_after = 0
        self.saved_proxy, self.proxy_error = "", ""
        self.schedule = None
        self.rate_limit_recovery = None
        self.retry_policy = (0, 0)
        self.network_retry_at = 0
        self.on_interruption = lambda reason: None
        with self.store.connection() as db:
            saved_proxy = db.execute("SELECT value FROM app_settings WHERE key='collector_proxy'").fetchone()
            if saved_proxy:
                try:
                    document = json.loads(saved_proxy[0])
                    if document["version"] != 1:
                        raise ValueError
                    protected = b64decode(document["protected"], validate=True)
                    self.saved_proxy = validate_collector_proxy(_dpapi(protected, False).decode("utf-8") if protected else "")
                except (ValueError, OSError, KeyError, TypeError, AttributeError):
                    self.proxy_error = "无法恢复已保存的采集代理，请重新填写或清空后保存。"
            saved = db.execute("SELECT value FROM app_settings WHERE key='collector_interval'").fetchone()
            if saved is None:
                previous = db.execute("SELECT selection_json FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
                raw_interval = json.loads(previous[0]).get("interval") if previous else None
            else:
                raw_interval = json.loads(saved[0])
            try:
                self.saved_interval = request_interval(raw_interval)
            except ValueError:
                self.saved_interval = DEFAULT_REQUEST_INTERVAL
            saved = db.execute("SELECT value FROM app_settings WHERE key='collector_retry_previous_failures'").fetchone()
            self.saved_retry_previous_failures = bool(saved and saved[0]=='true')
            saved = db.execute("SELECT value FROM app_settings WHERE key='collector_auto_pause'").fetchone()
            try:
                self.saved_auto_pause = auto_pause_settings(json.loads(saved[0]) if saved else {})
            except (ValueError, TypeError):
                self.saved_auto_pause = DEFAULT_AUTO_PAUSE.copy()
            saved = db.execute("SELECT value FROM app_settings WHERE key='collector_auto_resume_rate_limit'").fetchone()
            self.saved_auto_resume_rate_limit = bool(saved and saved[0] == "true")
            saved = db.execute("SELECT value FROM app_settings WHERE key='collector_slow_guard'").fetchone()
            try:
                guard = guard_settings(json.loads(saved[0])) if saved else None
            except (ValueError, TypeError):
                guard = None
            self.performance = CollectorPerformance(self.diagnostics.path, guard)
            interrupted = db.execute("UPDATE jobs SET state='paused',message='服务重启后已暂停。请重新配置并验证登录信息，再继续。' WHERE state IN ('running','preparing') RETURNING id").fetchall()
            row = db.execute("SELECT MAX(cooldown_until) FROM jobs").fetchone()
            self.cooldown_until = row[0] or 0
            stored = db.execute("SELECT value FROM collector_state WHERE key='cooldown_until'").fetchone()
            self.cooldown_until = max(self.cooldown_until,stored[0] if stored else 0)
            stored = db.execute("SELECT value FROM collector_state WHERE key='cooldown_probe_after'").fetchone()
            self.cooldown_probe_after = stored[0] if stored else 0

        for job in interrupted:
            self.diagnostics.record("任务", "服务重启，未完成的任务已暂停", job=job[0])

    def status(self):
        with self.lock:
            job = self.store.latest()
            if job and job["id"] == self.session_job:
                elapsed = (self.session_elapsed if self.session_elapsed is not None
                           else max(0,time.monotonic()-self.session_started))
                rate = self.session_saved / elapsed if elapsed >= 1 and self.session_saved else None
                job.update(session_requests=self.session_requests, per_hour=round(rate*3600) if rate else None,
                           eta=round(job["pending"]/rate) if rate and job["state"]=="running" else None)
            settings = self.settings or (job.get("selection",{}) if job else {})
            issue = self.verification_issues[next(reversed(self.verification_issues))] if self.verification_issues else None
            schedule = self.schedule if job and job["state"] == "running" else None
            if self.rate_limit_recovery and self.rate_limit_recovery["phase"] in {"waiting", "checking"}:
                schedule = None
            return {
                "diagnostic_warning": self.diagnostics.write_error,
                "performance": self.performance.state(),
                "configured": bool(self.settings), "verified": self.verified,
                "verification_unavailable": len(self.verification_unavailable),
                "verification_deferred": len(self.verification_issues),
                "verification_issue": {key:issue[key] for key in ("id","gid","url","error","in_queue")} if issue else None,
                "has_credentials": bool(settings.get("cookies")),
                "host": settings.get("host","exhentai.org"), "interval": (self.settings or {}).get("interval",self.saved_interval),
                "proxy": settings.get("proxy",self.saved_proxy), "saved_proxy": self.saved_proxy, "proxy_error": self.proxy_error,
                "refresh_days": settings.get("refresh_days",7),
                "recent_days": settings.get("recent_days",7),
                "skip_existing": settings.get("skip_existing",False),
                "collection_mode": settings.get("collection_mode","rounds"),
                "smart": settings.get("smart",policy.DEFAULTS),
                "next_sample": self.next_sample, "sample_notice": self.sample_notice,
                "batch_size": settings.get("batch_size",1000),
                "rating_priority": settings.get("rating_priority",False),
                "retry_previous_failures": (self.settings or {}).get("retry_previous_failures",self.saved_retry_previous_failures),
                **{key: (self.settings or {}).get(key, value) for key, value in self.saved_auto_pause.items()},
                "auto_resume_rate_limit": self.saved_auto_resume_rate_limit,
                "rate_limit_recovery": self.rate_limit_recovery,
                "network_retry_at": self.network_retry_at,
                "schedule": {key: value for key, value in schedule.items() if key != "deadline"} | {"remaining_seconds": max(0, schedule["deadline"]-time.monotonic())} if schedule else None,
                "busy": bool(self.thread and self.thread.is_alive()),
                "cooldown_until": self.cooldown_until, "cooldown_probe_after": self.cooldown_probe_after, "job": job,
            }

    def configure_performance(self, values):
        guard = guard_settings(values)
        with self.lock:
            with self.store.connection() as db:
                db.execute("""INSERT INTO app_settings(key,value) VALUES('collector_slow_guard',?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (json.dumps(guard),))
            self.performance.configure(guard)
        return {"guard": guard}

    def _pause_if_slow(self, job_id):
        with self.lock:
            if self.interrupt.is_set() or not self.performance.should_pause():
                return False
            message = ("降速保护已暂停采集。连续 3 组各 100 条成功请求的响应中位数达到 "
                       f"{self.performance.guard['threshold_ms']} 毫秒。已保留队列，请检查网络和源站后手动继续。")
            with self.store.connection() as db:
                changed = db.execute("""UPDATE jobs SET state='paused',message=?,updated_at=?
                                      WHERE id=? AND state='running'""", (message,int(time.time()),job_id)).rowcount
            if changed:
                self.performance.suspend("guard", self.performance.guard["threshold_ms"])
                self.diagnostics.record("任务", "触发降速保护，采集暂停", job=job_id, reason="成功响应持续偏慢")
                self.on_interruption("成功响应持续偏慢")
            return True

    def save_proxy(self, value):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("请先暂停采集，再修改采集代理。")
            proxy = validate_collector_proxy(value)
            encoded = encode_collector_proxy(proxy)
            with self.store.connection() as db:
                db.execute("INSERT INTO app_settings(key,value) VALUES('collector_proxy',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (encoded,))
            self.saved_proxy, self.proxy_error = proxy, ""
            return {"proxy": proxy, "saved": True}

    def configure(self, values):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("请先暂停采集，等待当前请求结束后再修改设置。")
            host = values.get("host","exhentai.org")
            if host not in HOSTS:
                raise ValueError("请选择 ExHentai 或 E-Hentai。")
            cookies = []
            reuse = self.settings and self.settings["host"] == host and not any(str(values.get(name,"")).strip() for name in ("ipb_member_id","ipb_pass_hash","igneous"))
            for name in ("ipb_member_id","ipb_pass_hash","igneous"):
                value = str(values.get(name,"")).strip()
                if any(character in value for character in "\r\n;\x00") or len(value)>2048 or not value.isascii():
                    raise ValueError("Cookie 值格式不正确。请只填写对应的 Value。")
                if value:
                    cookies.append(f"{name}={value}")
                elif host == "exhentai.org" and not reuse:
                    raise ValueError(f"ExHentai 需要填写 {name}。")
            if values.get("ipb_member_id") and not str(values["ipb_member_id"]).strip().isdigit():
                raise ValueError("ipb_member_id 应为数字。")
            if self.proxy_error and "proxy" not in values:
                raise ValueError(self.proxy_error)
            proxy = validate_collector_proxy(values.get("proxy", self.saved_proxy))
            interval = request_interval(values.get("interval",self.saved_interval))
            raw_days = values.get("refresh_days",7)
            if isinstance(raw_days,bool) or not re.fullmatch(r"[0-9]+",str(raw_days)):
                raise ValueError("缓存刷新天数须为整数。")
            days = int(raw_days)
            if not 1 <= days <= 3650:
                raise ValueError("刷新周期须为 1～3650 天。")
            skip_existing = values.get("skip_existing",False)
            if not isinstance(skip_existing,bool):
                raise ValueError("跳过已采集选项须为开关值。")
            mode=values.get("collection_mode",self.settings.get("collection_mode","full") if self.settings else "full")
            if mode not in {"rounds","batch","full","rating_full","recent","smart"}:raise ValueError("请选择有效的采集模式。")
            smart = policy.options(values.get("smart",{}))
            recent_days = values.get("recent_days", 7)
            if type(recent_days) is not int or not 1 <= recent_days <= 3650:
                raise ValueError("刷新范围须为 1～3650 的整数天数。")
            raw_batch=values.get("batch_size",100)
            if isinstance(raw_batch,bool) or not re.fullmatch(r"[0-9]+",str(raw_batch)) or not 1 <= int(raw_batch) <= 100000:
                raise ValueError("每轮 / 每批数量须为 1～100000 的整数。")
            batch_size=int(raw_batch)
            rating_priority=values.get("rating_priority",False)
            if not isinstance(rating_priority,bool):
                raise ValueError("评分优先选项须为开关值。")
            retry_previous_failures=values.get("retry_previous_failures",self.saved_retry_previous_failures)
            if not isinstance(retry_previous_failures,bool):
                raise ValueError("重新采集之前的失败项须为开关值。")
            auto_pause = auto_pause_settings(values, self.saved_auto_pause)
            auto_resume_rate_limit = values.get("auto_resume_rate_limit", self.saved_auto_resume_rate_limit)
            if not isinstance(auto_resume_rate_limit, bool):
                raise ValueError("限流后自动继续须为开关值。")
            if mode == "rating_full":
                rating_priority = True
            elif mode in ("recent","smart"):
                rating_priority = False
            cookie_header = self.settings["cookies"] if reuse else "; ".join(cookies)
            same_access = self.settings and all(self.settings.get(key)==value for key,value in (("host",host),("cookies",cookie_header),("proxy",proxy)))
            encoded_proxy = encode_collector_proxy(proxy)
            with self.store.connection() as db:
                db.execute("INSERT INTO app_settings(key,value) VALUES('collector_interval',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(interval),))
                db.execute("INSERT INTO app_settings(key,value) VALUES('collector_proxy',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (encoded_proxy,))
                db.execute("INSERT INTO app_settings(key,value) VALUES('collector_retry_previous_failures',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(retry_previous_failures),))
                db.execute("INSERT INTO app_settings(key,value) VALUES('collector_auto_pause',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(auto_pause),))
                db.execute("INSERT INTO app_settings(key,value) VALUES('collector_auto_resume_rate_limit',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(auto_resume_rate_limit),))
            self.saved_proxy, self.proxy_error = proxy, ""
            self.saved_interval = interval
            self.saved_retry_previous_failures = retry_previous_failures
            self.saved_auto_pause = auto_pause
            self.saved_auto_resume_rate_limit = auto_resume_rate_limit
            self.rate_limit_recovery = None
            self.settings = {"host":host,"cookies":cookie_header,"proxy":proxy,"interval":interval,"refresh_days":days,"skip_existing":skip_existing,"collection_mode":mode,"batch_size":batch_size,"rating_priority":rating_priority,"retry_previous_failures":retry_previous_failures,"auto_resume_rate_limit":auto_resume_rate_limit,**auto_pause}
            self.settings["recent_days"] = recent_days
            self.settings["smart"] = smart
            if self.next_sample:
                self.stop_sample("设置已变更，每日采样已关闭。")
            self.verified = bool(self.verified and same_access)
            self.preview_data = None
            if not same_access:
                self.response_times.clear()
                self.verification_unavailable.clear()
                self.verification_issues.clear()
        return self.status()

    def _fetch(self, settings, gid, token, trace):
        started = time.monotonic()
        try:
            count = self.fetcher({**settings, "_trace": trace}, gid, token)
        except (CollectionPaused, GalleryUnavailable, RetryableFetch) as error:
            trace.setdefault("reason", diagnostic_reason(error, trace))
            raise
        finally:
            elapsed = max(0, time.monotonic() - started)
            trace["elapsed"] = round(elapsed * 1000)
        self.response_times.append(elapsed)
        return count if isinstance(count, GalleryCounts) else GalleryCounts(count)

    def _new_scope(self, query, now):
        mode = self.settings["collection_mode"]
        if mode in ("rating_full","smart"):
            return {"scope": ["library"]}
        if mode == "recent":
            return {"scope": ["recent"], "until": [str(now)], "recent_days": [str(self.settings["recent_days"])]}
        return query

    def _eligibility(self, cutoff, mode, saved=None):
        if mode == "smart":
            criteria = (saved or self.settings)["smart"]
            now = (saved or {}).get("as_of", cutoff+self.settings["refresh_days"]*86400)
            eligible, args = policy.ex_filter(criteria, now, self.settings["host"], saved=saved is not None)
            if saved is None and self.verification_unavailable and criteria["target"] != "failed":
                eligible = ("("+eligible+") AND NOT (g.gid IN (SELECT value FROM json_each(?)) AND "
                            + self._matching_failure("g")+")")
                args = (*args, json.dumps(sorted(self.verification_unavailable)), self.settings["host"])
            return eligible, args
        if mode == "recent":
            return "1", ()
        if self.settings.get("skip_existing"):
            return "f.gid IS NULL", ()
        return "(f.checked_at IS NULL OR f.checked_at < ?)", (cutoff,)

    @staticmethod
    def _matching_failure(alias):
        return f"EXISTS(SELECT 1 FROM main.collection_failures AS failure WHERE failure.gid={alias}.gid AND failure.token={alias}.token AND failure.source=?)"

    @classmethod
    def _reuse_failures(cls, db, job_id, host):
        # Preserve the actual request time and attempts when reusing a saved failure.
        db.execute("""UPDATE tasks SET state='failed',failure_reused=1,
            attempts=(SELECT attempts FROM collection_failures AS failure WHERE failure.gid=tasks.gid),
            error=(SELECT error FROM collection_failures AS failure WHERE failure.gid=tasks.gid)
            WHERE job_id=? AND state='pending' AND """+cls._matching_failure("tasks"), (job_id,host))
        db.execute("""UPDATE collection_failures SET job_id=? WHERE source=? AND EXISTS(
            SELECT 1 FROM tasks WHERE tasks.job_id=? AND tasks.gid=collection_failures.gid
                AND tasks.token=collection_failures.token AND tasks.state='failed' AND tasks.failure_reused=1)""", (job_id,host,job_id))

    @staticmethod
    def _candidate_sql(where,eligible,rating_priority=False):
        ordering = "attempted ASC,rating DESC,gid DESC" if rating_priority else "known ASC,attempted ASC,year_rank ASC,(year=0) ASC,year DESC"
        return """
            WITH candidates AS (
                SELECT g.gid,g.token,CAST(g.rating AS REAL) AS rating,
                       CASE WHEN g.posted>0 THEN COALESCE(CAST(strftime('%Y',g.posted,'unixepoch','+8 hours') AS INTEGER),0) ELSE 0 END AS year,
                       CASE WHEN f.gid IS NULL THEN 0 ELSE 1 END AS known,
                       EXISTS(SELECT 1 FROM main.tasks AS previous WHERE previous.gid=g.gid AND previous.attempts>0) AS attempted
                FROM catalog.gallery AS g LEFT JOIN main.favorites AS f ON f.gid=g.gid
                WHERE ("""+where+") AND "+eligible+"""
            ), ranked AS (
                SELECT *,ROW_NUMBER() OVER(PARTITION BY known,attempted,year ORDER BY rating DESC,gid DESC) AS year_rank
                FROM candidates
            )
            SELECT gid,token,year,known,ROW_NUMBER() OVER (ORDER BY """+ordering+""" )-1 AS priority
            FROM ranked ORDER BY priority
        """

    @classmethod
    def _batch_candidates(cls,db,where,params,eligible,extra,limit,rating_priority=False):
        # SQL ranks the whole eligible catalog; only the previewed round enters memory.
        sql=cls._candidate_sql(where,eligible,rating_priority)+" LIMIT ?"
        return [dict(row) for row in db.execute(sql,(*params,*extra,limit))]

    @staticmethod
    def _candidate_signature(items):
        if items is None:return None
        value=json.dumps([(item["gid"],item["token"],item["year"],item["known"]) for item in items],separators=(",",":"))
        return hashlib.sha256(value.encode()).hexdigest()

    def _require_ready(self, verification=False, recover_cooldown=False):
        if not self.settings:
            raise ValueError("请先配置源站与登录信息。")
        if not verification and not self.verified:
            raise ValueError("请先点击“随机验证源站访问”或“验证原任务的源站访问”，确认可以读取收藏数。")
        if time.time() < self.cooldown_until and not (verification and recover_cooldown):
            raise ValueError("源站冷却时间尚未结束，请稍后再试。")

    def _saved_rating_verification_row(self, db, job_id, scope, scope_params, skip, excluded_params, work):
        deadline = time.monotonic() + 15
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        try:
            has_failed = db.execute(
                "SELECT 1 FROM tasks WHERE job_id=? AND state='failed' LIMIT 1", (job_id,)
            ).fetchone()
            sample = " FROM (" + scope + ") AS eligible_sample WHERE "
            if not has_failed and not db.execute(*work).fetchone():
                return None

            last_task = db.execute(
                "SELECT gid FROM tasks WHERE job_id=? ORDER BY gid DESC LIMIT 1", (job_id,)
            ).fetchone()
            last_favorite = db.execute("SELECT gid FROM favorites ORDER BY gid DESC LIMIT 1").fetchone()
            last_gid = max(last_task[0] if last_task else 0, last_favorite[0] if last_favorite else 0)
            if last_gid <= 0:
                return None
            pivot = last_gid - secrets.randbelow(last_gid)
            sample += skip + " AND needs_collection=?"
            has_cached = last_favorite is not None or db.execute(
                "SELECT 1 FROM tasks WHERE job_id=? AND state IN ('done','skipped') LIMIT 1", (job_id,)
            ).fetchone()
            for needs_collection in ((0, 1) if has_cached else (1,)):
                args = (*scope_params, *excluded_params, needs_collection)
                # The primary IDs are ordered in both branches. Restrict the first
                # lookup to a small range before applying the scope and cache filters.
                row = db.execute(
                    "SELECT *" + sample + " AND gid BETWEEN ? AND ? ORDER BY gid DESC LIMIT 1",
                    (*args, max(1, pivot - 2047), pivot),
                ).fetchone()
                if row is None:
                    # Sparse IDs or filters may empty the window. A short-circuit
                    # lookup still finds a candidate elsewhere without sorting it.
                    row = db.execute("SELECT *" + sample + " LIMIT 1", args).fetchone()
                if row is not None:
                    return row
            return None
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                raise ValueError("在资料库挑选验证作品时超时。请稍后重新验证源站访问。") from None
            raise

    def _verification_candidate(self, query, cutoff, excluded, retry_failed=False):
        excluded_params=(json.dumps(sorted(excluded)),) if excluded else ()
        job=None
        mode=self.settings.get("collection_mode")
        if query is None:
            with self.store.connection() as db:
                job=db.execute("SELECT id,state,host,current_round,query_json,selection_json FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
            if not job or job["state"] not in {"paused","awaiting_next","completed_with_errors"}:
                raise ValueError("当前没有需要继续验证的已保存任务。")
            if job["host"]!=self.settings["host"]:
                raise ValueError("请切换回创建任务时使用的源站。")
            selection = json.loads(job["selection_json"])
            mode=selection.get("collection_mode","full")
            eligible, eligibility_params = self._eligibility(cutoff, mode, selection)
            target=job["current_round"]+(job["state"]=="awaiting_next")
            _,where,params=self.catalog.collection_plan(json.loads(job["query_json"]))
            cache_source = "main.favorites AS f CROSS JOIN catalog.gallery AS g ON g.gid=f.gid" if mode=="rating_full" else "catalog.gallery AS g JOIN main.favorites AS f ON f.gid=g.gid"
            scope="SELECT t.gid,t.token,CASE WHEN t.state IN ('pending','failed') AND "+eligible+" THEN 1 ELSE 0 END AS needs_collection,t.job_id,t.state AS task_state FROM tasks AS t LEFT JOIN favorites AS f ON f.gid=t.gid WHERE t.job_id=? AND t.round_no<=? UNION ALL SELECT g.gid,g.token,0 AS needs_collection,0 AS job_id,'' AS task_state FROM "+cache_source+" WHERE ("+where+") AND NOT EXISTS(SELECT 1 FROM tasks AS queued WHERE queued.job_id=? AND queued.gid=g.gid)"
            scope_params=(*eligibility_params,job["id"],target,*params,job["id"])
        else:
            eligible, eligibility_params = self._eligibility(cutoff, mode)
            query = self._new_scope(query, int(time.time()))
            _,where,params=self.catalog.collection_plan(query)
            scope="SELECT g.gid,g.token,("+eligible+") AS needs_collection,0 AS job_id,'' AS task_state FROM catalog.gallery AS g LEFT JOIN main.favorites AS f ON f.gid=g.gid WHERE ("+where+")"
            scope_params=(*eligibility_params,*params)
        skip_previous_failures = mode=="rating_full" and not (retry_failed or self.settings.get("retry_previous_failures",False))
        if mode == "smart":
            scope = "SELECT * FROM ("+scope+") WHERE needs_collection=1"
        if skip_previous_failures:
            scope="SELECT * FROM ("+scope+") AS sample WHERE sample.task_state<>'failed' AND NOT "+self._matching_failure("sample")
            scope_params+=(self.settings["host"],)
        skip="gid NOT IN (SELECT value FROM json_each(?))" if excluded else "1=1"
        with self.store.connection() as db:
            db.execute("ATTACH DATABASE ? AS catalog",(self.catalog.path.as_uri()+"?mode=ro",))
            # Keep the eligibility check and selection in the same snapshot while
            # cloud sync or an import may update favorite records.
            db.execute("BEGIN")
            if job is not None and mode=="rating_full":
                task_states = "t.state='pending'" if skip_previous_failures else "t.state IN ('pending','failed')"
                work_sql = ("SELECT 1 FROM tasks AS t INDEXED BY task_queue LEFT JOIN favorites AS f ON f.gid=t.gid "
                            "WHERE t.job_id=? AND t.round_no<=? AND " + task_states + " AND " + eligible)
                work_params = (job["id"],target,*eligibility_params)
                if skip_previous_failures:
                    work_sql += " AND NOT " + self._matching_failure("t")
                    work_params += (self.settings["host"],)
                row=self._saved_rating_verification_row(db,job["id"],scope,scope_params,skip,excluded_params,
                                                       (work_sql+" LIMIT 1",work_params))
                if row is None:
                    return None,job["id"]
                return dict(row),row["job_id"] if row["needs_collection"] else 0
            # A zero-work plan still avoids source requests. Cache samples are used
            # only to establish access when actual queued work remains.
            work=db.execute("SELECT COALESCE(SUM(needs_collection),0) FROM ("+scope+")",scope_params).fetchone()[0]
            if not work:return None,job["id"] if job else 0
            counts=db.execute("SELECT COUNT(*),COALESCE(SUM(needs_collection=0),0) FROM ("+scope+") WHERE "+skip,(*scope_params,*excluded_params)).fetchone()
            size=counts[1] or counts[0]
            if not size:return None,job["id"] if job else 0
            prefer_cache=" AND needs_collection=0" if counts[1] else ""
            # Count plus a uniform random offset avoids sorting a large catalog by
            # RANDOM(), and never changes the persistent collection priority.
            row=db.execute("SELECT * FROM ("+scope+") WHERE "+skip+prefer_cache+" ORDER BY gid DESC LIMIT 1 OFFSET ?",(*scope_params,*excluded_params,secrets.randbelow(size))).fetchone()
            row=dict(row)
            # The recent queue refreshes even fresh counts. A successful probe
            # must not add a second measurement before the user confirms it.
            row["probe_only"] = mode in ("recent", "smart")
        return row,row["job_id"] if row["needs_collection"] and row["task_state"] in {"pending","failed"} else 0

    def verify(self, query, retry_unavailable=False, recover_cooldown=False):
        with self.lock:
            if not isinstance(retry_unavailable,bool):
                raise ValueError("重新验证失败作品选项须为开关值。")
            if not isinstance(recover_cooldown,bool):
                raise ValueError("冷却恢复验证选项须为开关值。")
            self._require_ready(verification=True,recover_cooldown=recover_cooldown)
            if self.thread and self.thread.is_alive():
                raise ValueError("采集任务尚未停止，请等待当前请求结束。")
            recovering = self.cooldown_until > time.time()
            if recovering and time.time() < self.cooldown_probe_after:
                raise ValueError("恢复验证每分钟最多一次，请稍后再试；原冷却仍保留。")
            if retry_unavailable:
                self.verification_unavailable.clear()
                self.verification_issues.clear()
            self.preview_data=None
            cutoff=int(time.time())-self.settings["refresh_days"]*86400
            unavailable=[]
            retry_in=0
            for attempt in range(1 if recovering else 3):
                if attempt:
                    delay=self.settings["interval"]-(time.monotonic()-self.last_request)
                    if delay>15:
                        retry_in=math.ceil(delay)
                        break
                excluded=self.verification_unavailable | self.verification_issues.keys()
                row,job_id=self._verification_candidate(query,cutoff,excluded,retry_failed=retry_unavailable)
                if row is None:
                    if unavailable:break
                    if excluded and self._verification_candidate(query,cutoff,(),retry_failed=retry_unavailable)[0] is not None:
                        raise ValueError("当前范围内的待验证作品已全部尝试，没有其他可验证作品；本次未向源站发送请求。请在浏览器核对访问异常作品，确实打不开时可确认不可访问并跳过；处理访问问题后可点击“重新验证失败作品”。原队列和已成功数据保留。")
                    return {"verified":self.verified,"no_request":True,"message":"当前条件没有需要抓取的作品，未向源站发送请求。可先预估查看跳过数量。"}
                delay=max(0,self.settings["interval"]-(time.monotonic()-self.last_request))
                if not attempt and delay:
                    raise ValueError("距离上次请求太近，请稍后再验证。")
                if delay:time.sleep(delay)
                if recovering:
                    self.cooldown_probe_after=math.ceil(time.time()+60)
                    self.store.remember_cooldown_probe(self.cooldown_probe_after)
                self.last_request=time.monotonic()
                self.verified=False
                trace = {}
                action = "冷却期间手动验证" if recovering else "手动验证"
                try:
                    count=self._fetch(self.settings,row["gid"],row["token"],trace)
                except GalleryAccessUncertain as error:
                    self.diagnostics.record("验证", action+"待确认", job=job_id, **trace)
                    self.verification_issues[row["gid"]]={"id":secrets.token_urlsafe(24),"gid":row["gid"],"token":row["token"],"job_id":job_id,"host":self.settings["host"],"url":gallery_url(self.settings["host"],row["gid"],row["token"]),"error":str(error),"in_queue":bool(row["needs_collection"])}
                    raise ValueError(f"验证已停止：{error}\n作品链接：{gallery_url(self.settings['host'],row['gid'],row['token'])}\n再次点击验证会尝试其他候选，本条暂未记为失败；若已在浏览器确认打不开，请点击“确认不可访问并跳过”。") from None
                except CollectionPaused as error:
                    self.cooldown_until=max(self.cooldown_until,time.time()+error.cooldown)
                    self.store.remember_cooldown(self.cooldown_until)
                    self.diagnostics.record("限流恢复" if isinstance(error, RateLimitPaused) else "验证",
                                            action+"未通过", job=job_id, until=math.ceil(self.cooldown_until) if error.cooldown else 0, **trace)
                    raise ValueError(f"验证已停止：{error}\n作品链接：{gallery_url(self.settings['host'],row['gid'],row['token'])}") from None
                except GalleryUnavailable as error:
                    with self.store.connection() as db:
                        task=db.execute("SELECT attempts FROM tasks WHERE job_id=? AND gid=?",(job_id,row["gid"])).fetchone() if job_id else None
                        attempts=(task[0] if task else 0)+1
                        if job_id:
                            db.execute("UPDATE tasks SET state='failed',failure_reused=0,attempts=?,error=? WHERE job_id=? AND gid=?",(attempts,str(error),job_id,row["gid"]))
                        self.store._save_failure(db,row["gid"],row["token"],self.settings["host"],error,attempts,job_id)
                    self.diagnostics.record("验证", action+"遇到不可用作品", job=job_id, **trace)
                    self.verification_unavailable.add(row["gid"])
                    unavailable.append({"gid":row["gid"],"url":gallery_url(self.settings["host"],row["gid"],row["token"]),"error":str(error)})
                    continue
                except RetryableFetch as error:
                    self.diagnostics.record("网络", action+"请求失败", job=job_id, **trace)
                    raise ValueError(str(error)) from None
                finally:
                    self.last_request=time.monotonic()
                save_sample = row["needs_collection"] and not row.get("probe_only")
                if save_sample:
                    with self.store.connection() as db:
                        self.store._save(db,row["gid"],count.favorite_count,self.settings["host"],count.rating_count)
                        if job_id and json.loads(db.execute("SELECT selection_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0]).get("collection_mode")=="rating_full":
                            db.execute("UPDATE tasks SET state='done',failure_reused=0,attempts=attempts+1,error='' WHERE job_id=? AND gid=?", (job_id,row["gid"]))
                if self.cooldown_until:
                    with self.store.connection() as db:
                        self.store.clear_cooldown(db)
                    self.cooldown_until=0
                    self.cooldown_probe_after=0
                self.verified=True
                self.diagnostics.record("验证", action+"成功", job=job_id, **trace)
                return {"verified":True,"gid":row["gid"],"favorite_count":count.favorite_count,"rating_count":count.rating_count,"unavailable":unavailable,"verification_only":not save_sample,"cooldown_cleared":recovering}
            last=unavailable[-1]
            if retry_in:
                next_step=f"采集间隔还需等待约 {retry_in} 秒，请稍后再点击验证其他作品。"
            else:
                has_more=self._verification_candidate(query,cutoff,self.verification_unavailable | self.verification_issues.keys(),retry_failed=retry_unavailable)[0] is not None
                next_step="再次点击验证将尝试其他待处理作品，不会重复本次失败作品。" if has_more else "当前范围没有其他可验证作品；请先在浏览器核对失败作品，处理后点击“重新验证失败作品”。"
            reasons="\n".join(f"作品 ID {item['gid']}：{item['error']}" for item in unavailable)
            if recovering:
                next_step="原冷却仍保留；恢复验证每分钟最多一次。请先核对 Cookie、代理和作品链接，再手动验证。"
            raise ValueError(f"本次验证的 {len(unavailable)} 条作品均不可访问，已记录到失败列表。{next_step}\n{reasons}\n最后一条作品：{last['url']}")

    def skip_unavailable(self, issue_id):
        """Record only a displayed uncertain gallery after explicit user confirmation."""
        with self.lock:
            self._require_ready(verification=True)
            if self.thread and self.thread.is_alive():
                raise ValueError("请先暂停采集，等待当前请求结束后再确认跳过。")
            issue=next((item for item in self.verification_issues.values() if isinstance(issue_id,str) and item["id"]==issue_id),None)
            if not issue or issue["host"]!=self.settings["host"]:
                raise ValueError("这条访问异常提示已失效，请重新验证后再确认跳过。")
            job_id=issue["job_id"]
            if job_id:
                job=self.store.latest()
                if not job or job["id"]!=job_id or job["host"]!=issue["host"] or job["state"] not in {"paused","awaiting_next","completed_with_errors"}:
                    raise ValueError("原任务已变化，请重新验证原任务后再确认跳过。")
            message="用户已在浏览器确认该作品不可访问，已跳过；未判定作品已删除。原访问提示："+issue["error"]
            with self.store.connection() as db:
                task=db.execute("SELECT token,state,attempts FROM tasks WHERE job_id=? AND gid=?",(job_id,issue["gid"])).fetchone() if job_id else None
                if job_id and (not task or task["token"]!=issue["token"] or task["state"] not in {"pending","failed"}):
                    raise ValueError("这条任务记录已变化，请重新验证后再确认跳过。")
                attempts=(task["attempts"] if task else 0)+1
                if job_id:
                    db.execute("UPDATE tasks SET state='failed',failure_reused=0,attempts=?,error=? WHERE job_id=? AND gid=?",(attempts,message,job_id,issue["gid"]))
                    db.execute("UPDATE jobs SET updated_at=? WHERE id=?",(int(time.time()),job_id))
                self.store._save_failure(db,issue["gid"],issue["token"],issue["host"],message,attempts,job_id)
            self.verification_unavailable.add(issue["gid"])
            del self.verification_issues[issue["gid"]]
            self.preview_data=None
            consequence="它将从待采集队列跳过；" if issue["in_queue"] else "这是已有记录的访问样本，原任务队列和已有收藏数保留；"
            return {**self.status(),"message":f"已确认作品 ID {issue['gid']} 不可访问并记录失败，本次未向源站发送请求。{consequence}请继续验证其他作品，再预估并继续原任务。以后可单独预估重试失败项。"}

    @staticmethod
    def _sample_used(db):
        state = dict(db.execute("SELECT key,value FROM collector_state WHERE key IN ('sample_day','sample_used')"))
        return state.get("sample_used",0) if state.get("sample_day") == policy.today() else 0

    @staticmethod
    def _smart_sql(where, eligible, criteria, now):
        order = ("NOT EXISTS(SELECT 1 FROM rating_counts rc WHERE rc.gid=g.gid) DESC,"
                 " coalesce(f.checked_at,0), g.posted DESC, g.gid DESC")
        if criteria["target"] == "sample":
            order = policy.sample_sql(criteria, now, nh=False)[1]
        return f"""SELECT g.gid,g.token,f.gid IS NULL AS unseen FROM catalog.gallery g
            LEFT JOIN main.favorites f ON f.gid=g.gid WHERE ({where}) AND ({eligible})
            ORDER BY {order} LIMIT ?"""

    def _plan(self, query, operation, now, *, estimating=False):
        if not self.settings:
            raise ValueError("请先应用采集设置。")
        if self.thread and self.thread.is_alive():
            raise ValueError("请等待当前采集请求结束，再预估任务。")
        if operation not in {"start","next_batch","next_round","resume","retry"}:
            raise ValueError("无效的采集操作。")
        job = self.store.latest()
        estimate_only = bool(estimating and operation == "start" and job and job["state"] == "paused")
        if operation in {"start","next_batch"}:
            if job and job["state"] in {"running","paused","preparing","awaiting_next"} and not estimate_only:
                raise ValueError("请先继续或结束当前任务，再建立新任务。")
            if operation=="next_batch":
                if not job or job["collection_mode"]!="batch" or self.settings.get("collection_mode")!="batch":
                    raise ValueError("请先完成一批采集，并使用分批模式追加下一批。")
                query=job["query"]
            else:
                query = self._new_scope(query, now)
            canonical,where,params = self.catalog.collection_plan(query)
            source = "catalog.gallery AS g LEFT JOIN main.favorites AS f ON f.gid=g.gid"
        else:
            allowed = {"awaiting_next"} if operation=="next_round" else {"paused","awaiting_next","completed_with_errors"} if operation=="retry" else {"paused"}
            if not job or job["state"] not in allowed:
                raise ValueError("当前没有可继续或重试的任务。")
            if operation=="next_round" and (job["collection_mode"]!="rounds" or job["current_round"]>=job["round_progress"]["total"]):
                raise ValueError("当前没有可继续的下一轮。")
            if job["host"] != self.settings["host"]:
                raise ValueError("请切换回创建任务时使用的源站。")
            canonical = job["query"]
            retry_saved=operation=="retry" or (operation=="resume" and job["collection_mode"]=="rating_full" and self.settings.get("retry_previous_failures",False))
            states = "('pending','failed')" if retry_saved else "('pending')"
            where,params = f"t.job_id=? AND t.state IN {states}",(job["id"],)
            if job["collection_mode"]=="rounds":
                if operation=="next_round":
                    where+=" AND t.round_no=?"
                    params+=(job["current_round"]+1,)
                else:
                    where+=" AND t.round_no<=?"
                    params+=(job["current_round"],)
            source = "tasks AS t LEFT JOIN main.favorites AS f ON f.gid=t.gid"
        candidates=None
        reused_failures=0
        mode=self.settings.get("collection_mode","full") if operation in {"start","next_batch"} else job["collection_mode"]
        new_task = operation in {"start","next_batch"}
        saved = None if new_task else job["selection"]
        eligible,extra = self._eligibility(now - self.settings["refresh_days"] * 86400, mode, saved)
        criteria = (saved or self.settings).get("smart") if mode == "smart" else None
        used = 0
        rating_priority=self.settings.get("rating_priority",False) if operation in {"start","next_batch"} else bool(job.get("selection",{}).get("rating_priority",False))
        with self.store.connection() as db:
            db.execute("ATTACH DATABASE ? AS catalog",(self.catalog.path.as_uri()+"?mode=ro",))
            db.execute("BEGIN")
            if mode == "smart":
                total, known, pending, never_seen = db.execute(
                    "SELECT count(*),count(gid),count(*) FILTER (WHERE needed),"
                    "count(*) FILTER (WHERE needed AND gid IS NULL) FROM (SELECT f.gid,("+eligible+
                    ") AS needed FROM "+source+" WHERE "+where+" LIMIT -1)", (*extra,*params)).fetchone()
            else:
                total = db.execute("SELECT COUNT(*) FROM " + source + " WHERE " + where,params).fetchone()[0]
                pending,never_seen = db.execute("SELECT COUNT(*),SUM(f.gid IS NULL) FROM " + source + " WHERE ("+where+") AND "+eligible,(*params,*extra)).fetchone()
                known=db.execute("SELECT COUNT(f.gid) FROM "+source+" WHERE "+where,params).fetchone()[0]
            eligible_total=pending
            skipped=total-pending
            if mode=="rating_full" and operation!="retry" and not self.settings.get("retry_previous_failures",False):
                request_eligible=eligible+" AND NOT "+self._matching_failure("g" if operation=="start" else "t")
                pending,never_seen=db.execute("SELECT COUNT(*),SUM(f.gid IS NULL) FROM "+source+" WHERE ("+where+") AND "+request_eligible,(*params,*extra,self.settings["host"])).fetchone()
                reused_failures=eligible_total-pending
                eligible_total=pending
            if criteria and criteria["target"] == "sample":
                used = self._sample_used(db)
                limit = max(0, criteria["budget"]-used)
                if pending > limit:
                    if not new_task:
                        raise ValueError("今日剩余采样预算不足以继续该队列。请次日继续，或结束后按剩余预算重新预估。")
                    pending = limit
                    never_seen = (db.execute("SELECT sum(unseen) FROM ("+
                        self._smart_sql(where, eligible, criteria, now)+")", (*params,*extra,limit)).fetchone()[0]
                        if limit else 0)
            if operation in {"start","next_batch"} and mode in {"batch","rounds"}:
                candidates=self._batch_candidates(db,where,params,eligible,extra,self.settings["batch_size"],rating_priority)
                pending=len(candidates)
                never_seen=sum(not item["known"] for item in candidates)
            years={}
            for item in candidates or []:years[item["year"]]=years.get(item["year"],0)+1
        selection=job.get("selection",{}) if job else {}
        round_number=1 if new_task else job["current_round"]+(operation=="next_round")
        queue_total=eligible_total if new_task else job["total"]
        round_count=math.ceil(queue_total/self.settings["batch_size"]) if new_task and mode=="rounds" else selection.get("round_count",0)
        deferred=eligible_total-pending if new_task else (job["round_progress"]["remaining"]-(total if operation=="next_round" else 0)) if mode=="rounds" else 0
        return {"smart":criteria, "as_of":now, "sample_used":used, "estimate_only":estimate_only,
                "canonical":canonical,"where":where,"params":params,"eligible":eligible,"eligibility_params":extra,"total":total,"pending":pending,"skipped":skipped,"never_seen":never_seen or 0,"refresh_count":pending-(never_seen or 0),"job_id":job["id"] if operation!="start" else None,
                "collection_mode":mode,"batch_size":self.settings["batch_size"] if operation in {"start","next_batch"} else selection.get("batch_size"),
                "scope_total":total if operation in {"start","next_batch"} else selection.get("scope_total",job["total"]),
                "scope_known":known if new_task else None,"eligible_total":eligible_total,"deferred":deferred,"reused_failures":reused_failures,
                "queue_total":queue_total,"round_count":round_count,"round_number":round_number,
                "candidates":candidates,"candidate_signature":self._candidate_signature(candidates),"year_breakdown":[{"year":year,"count":count} for year,count in sorted(years.items(),reverse=True)],"rating_priority":rating_priority}

    def preview(self, query, operation="start"):
        with self.lock:
            if not self.settings:
                raise ValueError("请先应用采集设置。")
            now = int(time.time())
            plan = self._plan(query,operation,now,estimating=True)
            if operation in {"start","next_batch"} and not plan["total"]:
                if plan["collection_mode"] == "recent":
                    raise ValueError(f"本地目录近 {self.settings['recent_days']} 天没有符合条件的作品。请检查目录更新时间和标签黑名单，或扩大天数。")
                raise ValueError("整个目录没有符合采集规则的作品，请检查目录和标签黑名单。" if plan["collection_mode"] in ("rating_full","smart") else "当前搜索没有匹配作品。")
            samples = list(self.response_times)
            response_seconds = sum(samples)/len(samples) if samples else 2.0
            interval = self.settings["interval"]
            active_seconds = plan["pending"]*(interval+response_seconds)
            rest_seconds = max(0, math.ceil(active_seconds/(self.settings["auto_pause_work_minutes"]*60))-1)*self.settings["auto_pause_rest_minutes"]*60 if self.settings["auto_pause_enabled"] else 0
            identifier = secrets.token_urlsafe(24)
            self.preview_data = {**plan,"id":identifier,"operation":operation,"as_of":now,"settings":self.settings.copy(),"expires":time.monotonic()+600}
            return {
                "estimate_only":plan["estimate_only"],"preview_id":identifier,"operation":operation,"total":plan["total"],"pending":plan["pending"],"skipped":plan["skipped"],"reused_failures":plan["reused_failures"],"retry_previous_failures":self.settings.get("retry_previous_failures",False),
                "never_seen":plan["never_seen"],"refresh_count":plan["refresh_count"],"interval":interval,"refresh_days":self.settings["refresh_days"],"skip_existing":self.settings["skip_existing"],
                "interval_seconds":math.ceil(plan["pending"]*interval),"estimated_seconds":math.ceil(active_seconds+rest_seconds),"estimated_rest_seconds":math.ceil(rest_seconds),
                **{key:self.settings[key] for key in DEFAULT_AUTO_PAUSE},
                "response_seconds":round(response_seconds,3),"response_samples":len(samples),"estimate_basis":"measured" if samples else "assumed",
                "expires_at":int(time.time())+600,"query":plan["canonical"],"host":self.settings["host"],
                "smart":plan["smart"], "sample_used":plan["sample_used"],
                **{key:plan[key] for key in ("collection_mode","batch_size","scope_total","scope_known","eligible_total","deferred","year_breakdown","rating_priority","queue_total","round_count","round_number")},
            }

    def _confirmed_plan(self, query, preview_id, operation):
        preview = self.preview_data
        if not preview or not isinstance(preview_id,str) or not secrets.compare_digest(preview["id"],preview_id) or preview["operation"]!=operation:
            raise ValueError("请先预估耗时，再点击确认采集。")
        if preview.get("estimate_only"):
            raise ValueError("本次仅供预估，原任务和断点未变。结束原任务后请重新预估。")
        if (time.monotonic()>preview["expires"] or self.settings!=preview["settings"]
                or preview.get("smart") and policy.today(preview["as_of"]) != policy.today()):
            self.preview_data = None
            raise ValueError("预估已过期或设置已变化，请重新预估。")
        plan = self._plan(query,operation,preview["as_of"])
        if any(plan[key]!=preview[key] for key in ("canonical","total","pending","skipped","reused_failures","never_seen","job_id","candidate_signature","collection_mode","batch_size","rating_priority","round_number","queue_total")):
            self.preview_data = None
            raise ValueError("搜索范围、缓存或队列已变化，请重新预估后确认。")
        if plan["pending"]:
            self._require_ready()
        self.preview_data = None
        return plan

    def start(self, query, preview_id=None, operation="start", *, repeat=False):
        with self.lock:
            if operation not in {"start","next_batch"}:raise ValueError("无效的新任务操作。")
            plan = self._confirmed_plan(query,preview_id,operation)
            if type(repeat) is not bool or repeat and not (
                    plan["smart"] and plan["smart"]["target"] == "sample" and self.verified):
                raise ValueError("开启每日采样前请选择收藏历史采样，并验证访问。")
            canonical,where,params = plan["canonical"],plan["where"],plan["params"]
            now = int(time.time())
            with self.store.connection() as db:
                db.execute("ATTACH DATABASE ? AS catalog", (self.catalog.path.as_uri()+"?mode=ro",))
                batched=plan["collection_mode"]=="batch"
                rounds=plan["collection_mode"]=="rounds"
                total = plan["queue_total"] if rounds else plan["pending"] if batched or plan["smart"] else plan["total"]
                selection={key:plan[key] for key in ("collection_mode","batch_size","scope_total","scope_known","eligible_total","deferred","year_breakdown","rating_priority","round_count")}
                selection.update(scope_skipped=plan["skipped"],**{key:self.settings[key] for key in ("interval","refresh_days","skip_existing","retry_previous_failures",*DEFAULT_AUTO_PAUSE)})
                if plan["collection_mode"] == "recent":
                    selection["recent_days"] = self.settings["recent_days"]
                if plan["smart"]:
                    selection.update(smart=plan["smart"], as_of=plan["as_of"])
                cursor = db.execute("INSERT INTO jobs(query_json,host,state,total,created_at,updated_at,selection_json) VALUES (?,?,'running',?,?,?,?)", (json.dumps(canonical,ensure_ascii=False),self.settings["host"],total,now,now,json.dumps(selection,ensure_ascii=False)))
                job_id = cursor.lastrowid
                if plan["smart"]:
                    sql = self._smart_sql(where, plan["eligible"], plan["smart"], plan["as_of"])
                    db.execute("""INSERT INTO tasks(job_id,gid,token,priority)
                        SELECT ?,gid,token,row_number() OVER () FROM ("""+sql+")",
                        (job_id,*params,*plan["eligibility_params"],plan["pending"]))
                elif rounds:
                    # Freeze the full queue in SQLite without loading a large Tag into Python memory.
                    sql=self._candidate_sql(where,plan["eligible"],plan["rating_priority"])
                    db.execute("INSERT INTO tasks(job_id,gid,token,priority,round_no) SELECT ?,gid,token,priority,CAST(priority / ? AS INTEGER)+1 FROM ("+sql+")",(job_id,plan["batch_size"],*params,*plan["eligibility_params"]))
                elif batched:
                    db.executemany("INSERT INTO tasks(job_id,gid,token,priority) VALUES (?,?,?,?)",[(job_id,item["gid"],item["token"],index) for index,item in enumerate(plan["candidates"])])
                elif plan["collection_mode"] == "recent":
                    db.execute("""INSERT INTO tasks(job_id,gid,token,priority)
                        SELECT ?,g.gid,g.token,ROW_NUMBER() OVER (ORDER BY g.posted DESC,g.gid DESC)
                        FROM catalog.gallery AS g WHERE """+where,(job_id,*params))
                elif plan["collection_mode"] == "rating_full":
                    db.execute("""INSERT INTO tasks(job_id,gid,token,priority)
                        SELECT ?,g.gid,g.token,ROW_NUMBER() OVER (ORDER BY CAST(g.rating AS REAL) DESC,g.gid DESC)
                        FROM catalog.gallery AS g LEFT JOIN main.favorites AS f ON f.gid=g.gid
                        WHERE ("""+where+") AND "+plan["eligible"],(job_id,*params,*plan["eligibility_params"]))
                elif plan["rating_priority"]:
                    db.execute("""INSERT INTO tasks(job_id,gid,token,priority)
                        SELECT ?,g.gid,g.token,ROW_NUMBER() OVER (
                            ORDER BY EXISTS(SELECT 1 FROM main.tasks AS previous WHERE previous.gid=g.gid AND previous.attempts>0) ASC,
                                     CAST(g.rating AS REAL) DESC,g.gid DESC
                        )
                        FROM catalog.gallery AS g LEFT JOIN main.favorites AS f ON f.gid=g.gid
                        WHERE ("""+where+") AND "+plan["eligible"],(job_id,*params,*plan["eligibility_params"]))
                else:
                    db.execute("INSERT INTO tasks(job_id,gid,token) SELECT ?,g.gid,g.token FROM catalog.gallery AS g LEFT JOIN main.favorites AS f ON f.gid=g.gid WHERE (" + where + ") AND "+plan["eligible"], (job_id,*params,*plan["eligibility_params"]))
                queued = db.execute("SELECT COUNT(*) FROM tasks WHERE job_id=?", (job_id,)).fetchone()[0]
                if plan["smart"] and queued != plan["pending"]:
                    raise ValueError("智能采集范围已变化，未启动任务，请重新预估。")
                if plan["collection_mode"]=="rating_full" and not self.settings.get("retry_previous_failures",False):
                    self._reuse_failures(db,job_id,self.settings["host"])
                elif self.verification_unavailable and plan["collection_mode"] not in ("rating_full","smart"):
                    db.execute("""UPDATE tasks SET state='failed',
                        attempts=(SELECT attempts FROM collection_failures AS failure WHERE failure.gid=tasks.gid),
                        error=(SELECT error FROM collection_failures AS failure WHERE failure.gid=tasks.gid)
                        WHERE job_id=? AND gid IN (SELECT value FROM json_each(?)) AND EXISTS(
                            SELECT 1 FROM collection_failures AS failure WHERE failure.gid=tasks.gid AND failure.token=tasks.token AND failure.source=?)""",
                        (job_id,json.dumps(sorted(self.verification_unavailable)),self.settings["host"]))
                    db.execute("UPDATE collection_failures SET job_id=? WHERE gid IN (SELECT gid FROM tasks WHERE job_id=? AND state='failed')",(job_id,job_id))
                pending = db.execute("SELECT COUNT(*) FROM tasks WHERE job_id=? AND state='pending'", (job_id,)).fetchone()[0]
                failed = queued-pending
                message="正在采集收藏数。" if pending else "当前待处理作品均已记录失败，可单独预估重试。" if failed else "按当前跳过规则，全部作品均可复用已有数据，无需发送请求。"
                if plan["smart"] and not pending:
                    message = "没有符合条件的作品，无需发送请求。" if not plan["eligible_total"] else "今日采样请求预算已用完，未发送请求。"
                if plan["reused_failures"]:
                    message+=f" 已沿用 {plan['reused_failures']} 条失败记录，未重新请求；可单独预估重试失败项。"
                db.execute("UPDATE jobs SET cached=?,state=?,message=? WHERE id=?", (total-queued,"running" if pending else "completed_with_errors" if failed else "completed",message,job_id))
                self.verification_issues={gid:{**issue,"job_id":job_id} for gid,issue in self.verification_issues.items() if db.execute("SELECT 1 FROM tasks WHERE job_id=? AND gid=? AND token=? AND state='pending'",(job_id,gid,issue["token"])).fetchone()}
            if repeat:
                self.next_sample = now + policy.DAY
                self.sample_notice = "已开启每日采样，本次服务停止或采集暂停后关闭。"
            elif self.next_sample:
                self.stop_sample("手动启动了其他任务，每日采样已关闭。")
            if pending:
                self._launch(job_id)
        return self.status()

    def next_batch(self,preview_id=None):
        return self.start({},preview_id,operation="next_batch")

    def next_round(self,preview_id=None):
        with self.lock:
            plan=self._confirmed_plan({},preview_id,"next_round")
            with self.store.connection() as db:
                self._skip_cached(db,plan)
                db.execute("UPDATE jobs SET current_round=?,state='running',message='正在采集下一轮。',updated_at=? WHERE id=?",(plan["round_number"],int(time.time()),plan["job_id"]))
            self._launch(plan["job_id"])
        return self.status()

    @staticmethod
    def _skip_cached(db,plan):
        db.execute("UPDATE tasks SET state='skipped',failure_reused=0,error='' WHERE job_id=? AND gid IN (SELECT t.gid FROM tasks AS t LEFT JOIN main.favorites AS f ON f.gid=t.gid WHERE ("+plan["where"]+") AND NOT "+plan["eligible"]+")",(plan["job_id"],*plan["params"],*plan["eligibility_params"]))

    def _launch(self, job_id):
        self.interrupt.clear()
        self.rate_limit_recovery = None
        self.network_retry_at = 0
        self.thread = threading.Thread(target=self._run, args=(job_id,self.settings.copy()), daemon=True, name="favorite-collector")
        self.thread.start()

    def stop_sample(self, reason="已关闭每日采样，当前任务保持原状。"):
        with self.lock:
            self.next_sample = 0
            self.sample_notice = reason

    def run_due_sample(self):
        """Only a confirmed daily sample can arm this in-memory timer."""
        with self.lock:
            if not self.next_sample or time.time() < self.next_sample or self.thread and self.thread.is_alive():
                return
            try:
                job = self.store.latest()
                if (not self.verified or not job or job["state"] != "completed" or
                        job["selection"].get("smart",{}).get("target") != "sample"):
                    self.stop_sample("访问未验证或上次任务未成功完成，每日采样已关闭。")
                    return
                preview = self.preview({})
                self.start({}, preview["preview_id"], repeat=True)
            except (ValueError, OSError, sqlite3.Error):
                self.stop_sample("每日采样启动失败，已关闭。请核对访问设置、任务与资料库。")
                self.diagnostics.record("异常", "每日采样未能启动")

    def pause(self, cancel=False, *, cause="手动暂停"):
        with self.lock:
            if self.next_sample:
                self.stop_sample("已暂停或结束任务，每日采样已关闭。")
            self.preview_data = None
            self.interrupt.set()
            self.network_retry_at = 0
            self.schedule = None
            message = "任务已结束，已采集数据保留。" if cancel else "任务已暂停；当前请求若已发出，会等待它结束。"
            recovery = self.rate_limit_recovery
            if recovery and recovery["phase"] in {"waiting", "checking"}:
                message = f"已取消限流后的自动继续。{message}"
                self._set_rate_limit_recovery("cancelled", recovery["attempt"], message)
            else:
                self.rate_limit_recovery = None
            with self.store.connection() as db:
                # A shutdown or maintenance pause must preserve an earlier source failure.
                eligible = "('running','paused','awaiting_next')" if cancel else "('running')"
                changed = db.execute("UPDATE jobs SET state=?,message=?,updated_at=? WHERE id=(SELECT MAX(id) FROM jobs) "
                                     f"AND state IN {eligible} RETURNING id",
                                     ("cancelled" if cancel else "paused",message,int(time.time()))).fetchone()
            if changed:
                stopped = recovery and recovery["phase"] in {"waiting", "checking"}
                self.diagnostics.record("限流恢复" if stopped else "任务", "手动结束任务" if cancel else cause,
                                        job=changed["id"], reason="已取消自动恢复" if stopped else "",
                                        attempt=recovery["attempt"] if stopped else 0)
        return self.status()

    def resume(self, retry_failed=False, preview_id=None):
        with self.lock:
            operation = "retry" if retry_failed else "resume"
            plan = self._confirmed_plan({},preview_id,operation)
            job = self.store.latest()
            with self.store.connection() as db:
                self._skip_cached(db,plan)
                retry_saved=retry_failed or (plan["collection_mode"]=="rating_full" and self.settings.get("retry_previous_failures",False))
                if retry_saved:
                    db.execute("UPDATE tasks SET state='pending',failure_reused=0,attempts=0,error='' WHERE job_id=? AND state='failed' AND round_no<=?", (job["id"],job["current_round"]))
                elif plan["collection_mode"]=="rating_full":
                    self._reuse_failures(db,job["id"],self.settings["host"])
                db.execute("UPDATE jobs SET state='running',message='正在继续采集。',updated_at=? WHERE id=?", (int(time.time()),job["id"]))
            self._launch(job["id"])
        return self.status()

    def _wait_for_request(self, job_id, settings, retry_after=0):
        """Wait without holding SQLite transactions or the controller lock during rest."""
        while not self.interrupt.is_set():
            now = time.monotonic()
            with self.lock:
                schedule = self.schedule
                if self.interrupt.is_set():
                    return False
                if schedule and now >= schedule["deadline"]:
                    resting = schedule["phase"] == "collecting"
                    message = "定时休息中，倒计时结束后自动继续当前队列；可手动暂停或结束任务。" if resting else "定时休息结束，已自动继续当前队列。"
                    with self.store.connection() as db:
                        updated = db.execute("UPDATE jobs SET message=?,updated_at=? WHERE id=? AND state='running'", (message,int(time.time()),job_id)).rowcount
                    if not updated:
                        return False
                    if resting:
                        self.performance.suspend("resting", math.ceil(time.time()+settings["auto_pause_rest_minutes"]*60))
                    self.diagnostics.record("任务", "定时休息开始" if resting else "休息结束，继续采集", job=job_id,
                                            until=math.ceil(time.time()+settings["auto_pause_rest_minutes"]*60) if resting else 0)
                    self.schedule = schedule = {**schedule, "phase": "resting" if resting else "collecting",
                        "deadline": time.monotonic()+settings["auto_pause_rest_minutes" if resting else "auto_pause_work_minutes"]*60,
                        "completed_rests": schedule["completed_rests"]+(0 if resting else 1)}
            if schedule and schedule["phase"] == "resting":
                delay = max(0, schedule["deadline"]-time.monotonic())
            else:
                delay = max(0, self.last_request+settings["interval"]-time.monotonic(), retry_after-time.monotonic())
                if delay <= 0:
                    return not self.interrupt.is_set()
                if not schedule:
                    return not self.interrupt.wait(delay)
                if schedule:
                    delay = min(delay, max(0, schedule["deadline"]-time.monotonic()))
            if self.interrupt.wait(delay):
                return False
        return False

    def _set_rate_limit_recovery(self, phase, attempt, message, retry_at=0):
        self.rate_limit_recovery = {"phase": phase, "attempt": attempt, "max_attempts": len(RATE_LIMIT_RETRY_DELAYS),
                                    "message": message, "retry_at": retry_at}

    def _record_source_pause(self, job_id, error, attempts, trace, delay=None, checking=False):
        with self.lock:
            if self.interrupt.is_set():
                delay = None
            now = time.time()
            source_delay = getattr(error, "cooldown", 0)
            if source_delay or delay is not None:
                self.verified = False
                self.cooldown_until = max(self.cooldown_until, math.ceil(now + max(source_delay, delay or 0)))
                self.store.remember_cooldown(self.cooldown_until)
            self.preview_data = None
            if self.interrupt.is_set():
                self.diagnostics.record("限流恢复" if checking else "任务", "停止期间收到请求异常",
                                        job=job_id, attempt=attempts if checking else 0, **trace)
                return None
            if delay is not None:
                message = f"源站限制请求，正在冷却。到期后将进行第 {attempts + 1} 次单条验证。"
                self._set_rate_limit_recovery("waiting", attempts + 1, message, self.cooldown_until)
            elif attempts:
                if isinstance(error, RateLimitPaused):
                    message = f"本次采集的 {attempts} 次自动恢复尝试已用完。{error}"
                else:
                    message = f"限流后的单条验证未成功，采集已暂停。{error} 请验证源站访问后手动继续。"
                self._set_rate_limit_recovery("stopped", attempts, message)
            else:
                message = str(error)
            with self.store.connection() as db:
                db.execute("UPDATE jobs SET state=?,message=?,cooldown_until=?,updated_at=? WHERE id=? AND state='running'",
                           ("running" if delay is not None else "paused", message, self.cooldown_until, int(now), job_id))
                self._count_failure(db)
            limited = isinstance(error, RateLimitPaused)
            if checking:
                self.diagnostics.record("限流恢复", "自动验证未通过", job=job_id, attempt=attempts, **trace)
            if delay is not None:
                title = "冷却后将自动验证"
            elif limited and attempts:
                title = "恢复次数已用完，采集暂停"
            else:
                title = "采集暂停"
            self.diagnostics.record("限流恢复" if limited or checking else "异常", title, job=job_id,
                                    attempt=attempts + 1 if delay is not None else attempts,
                                    until=self.cooldown_until if self.cooldown_until > now else 0,
                                    **({} if checking else trace))
            if delay is None:
                self.on_interruption("源站限流" if limited else "访问或响应异常")
            return max(0, self.cooldown_until - now) if delay is not None else None

    @staticmethod
    def _count_failure(db):
        db.execute("""INSERT INTO collector_state VALUES('consecutive_failures',1)
            ON CONFLICT(key) DO UPDATE SET value=value+1""")

    def _wait_rate_limit(self, seconds):
        # Use the monotonic clock so a wall-clock adjustment cannot shorten the wait.
        deadline = time.monotonic() + seconds
        while not self.interrupt.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            if self.interrupt.wait(min(remaining, 14400)):
                return False
        return False

    def _run(self, job_id, settings):
        phase = "读取任务"
        saved = 0
        recovery_attempts = 0
        recovery_wait = None
        checking_recovery = False
        retry_limit, network_delay = self.retry_policy
        extra_attempts = 0
        self.session_requests = self.session_saved = 0
        self.session_started = time.monotonic()
        self.session_elapsed = None
        self.session_job = job_id
        try:
            with self.lock:
                if self.interrupt.is_set():
                    return
                self.diagnostics.record("任务", "开始或继续采集", job=job_id,
                                        reason=f"{settings['host']} · 间隔 {settings['interval']:g} 秒")
                if settings.get("auto_pause_enabled") and not self.interrupt.is_set():
                    self.schedule = {"job_id":job_id, "phase":"collecting", "deadline":time.monotonic()+settings["auto_pause_work_minutes"]*60,
                        "work_minutes":settings["auto_pause_work_minutes"], "rest_minutes":settings["auto_pause_rest_minutes"], "completed_rests":0}
            retry_after = 0
            with self.store.connection() as db:
                job=db.execute("SELECT * FROM jobs WHERE id=?",(job_id,)).fetchone()
                selection=json.loads(job["selection_json"])
                smart = selection.get("smart",{})
                sampling = smart.get("target") == "sample"
                rounds=selection.get("collection_mode")=="rounds"
                round_limit=job["current_round"] if rounds else 1
            while not self.interrupt.is_set():
                if recovery_wait is not None:
                    phase = "等待限流冷却"
                    if not self._wait_rate_limit(recovery_wait):
                        return
                    with self.lock:
                        if self.interrupt.is_set():
                            return
                        recovery_attempts += 1
                        message = f"正在进行第 {recovery_attempts} 次限流恢复验证，只请求当前队列中的一条作品。"
                        self._set_rate_limit_recovery("checking", recovery_attempts, message)
                    self.diagnostics.record("限流恢复", "开始自动验证", job=job_id, attempt=recovery_attempts)
                    checking_recovery = True
                    recovery_wait = None
                phase = "读取队列"
                with self.store.connection() as db:
                    row = db.execute("SELECT * FROM tasks WHERE job_id=? AND state='pending' AND round_no<=? ORDER BY priority ASC,gid DESC LIMIT 1", (job_id,round_limit)).fetchone()
                    if row is None:
                        failed = db.execute("SELECT COUNT(*) FROM tasks WHERE job_id=? AND state='failed'", (job_id,)).fetchone()[0]
                        batch=selection.get("collection_mode")=="batch"
                        message=("本批已处理完，有失败项；可以重试或追加下一批。" if failed else "本批采集完成，可查看已记录作品，或预估并追加下一批。") if batch else ("任务已处理完，但有失败项；可以重试失败项。" if failed else "所有待采集项均已成功，收藏数已保存。")
                        has_next=rounds and round_limit<selection["round_count"]
                        if smart:
                            message = policy.TARGETS[smart["target"]]+f"已结束，本次保存 {saved:,} 条读数，队列失败 {failed:,} 条。"
                            if smart["target"] == "metadata":
                                gaps = db.execute("""SELECT count(*) FROM tasks t LEFT JOIN rating_counts r
                                    ON r.gid=t.gid WHERE job_id=? AND r.gid IS NULL""",(job_id,)).fetchone()[0]
                                message += f" 本批仍有 {gaps:,} 部缺评分人数。"
                        if rounds:
                            message=f"第 {round_limit} 轮已处理完。"+("已自动停止，进度已保存；点击“继续下一轮”后才会继续。" if has_next else "全部轮次已处理完，进度已保存。")+(f"有 {failed} 条失败项，可单独重试。" if failed else "")
                        updated=db.execute("UPDATE jobs SET state=?,message=?,updated_at=? WHERE id=? AND state='running'", ("awaiting_next" if has_next else "completed_with_errors" if failed else "completed",message,int(time.time()),job_id)).rowcount
                if row is None:
                    self.performance.suspend()
                    if updated:
                        self.diagnostics.record("任务", "本轮结束，等待继续" if has_next else "任务处理结束",
                                                job=job_id, reason=f"本次成功 {saved} 条，任务累计失败 {failed} 条")
                    if updated and not has_next and self.on_completed:
                        try:self.on_completed(job_id)
                        except Exception:pass
                    return
                if self._pause_if_slow(job_id):
                    return
                phase = "等待请求或定时休息"
                if self.interrupt.is_set() or (not checking_recovery and not self._wait_for_request(job_id, settings, retry_after)):
                    return
                retry_after = 0
                self.network_retry_at = 0
                trace = None
                outcome = "other"
                is_retry = checking_recovery or row["attempts"] > 0
                try:
                    if sampling:
                        with self.store.connection() as db:
                            db.execute("BEGIN IMMEDIATE")
                            used = self._sample_used(db)
                            if used >= smart["budget"]:
                                db.execute("""UPDATE jobs SET state='paused',updated_at=?,message=?
                                    WHERE id=? AND state='running'""", (int(time.time()),
                                    "今日采样请求预算已用完，剩余队列已暂停。可于次日继续。",job_id))
                                self.diagnostics.record("任务", "今日采样预算已用完，保留断点", job=job_id)
                                return
                            db.executemany("INSERT OR REPLACE INTO collector_state VALUES(?,?)",
                                           (("sample_day",policy.today()), ("sample_used",used+1)))
                    phase = "读取网页"
                    self.performance.before(settings["host"], settings["interval"])
                    trace = {}
                    self.session_requests += 1
                    count = self._fetch(settings, row["gid"], row["token"], trace)
                    phase = "保存收藏数"
                    with self.lock if checking_recovery else nullcontext():
                        resumed = checking_recovery and not self.interrupt.is_set()
                        with self.store.connection() as db:
                            self.store._save(db,row["gid"],count.favorite_count,settings["host"],count.rating_count)
                            db.execute("""INSERT OR REPLACE INTO collector_state VALUES
                                ('last_success',?),('consecutive_failures',0)""", (int(time.time()),))
                            db.execute("UPDATE tasks SET state='done',failure_reused=0,attempts=attempts+1,error='' WHERE job_id=? AND gid=?", (job_id,row["gid"]))
                            db.execute("UPDATE jobs SET updated_at=? WHERE id=?", (int(time.time()),job_id))
                            if resumed:
                                self.store.clear_cooldown(db)
                                message = "限流后的单条验证成功，已自动继续原采集队列。"
                                db.execute("UPDATE jobs SET message=? WHERE id=?", (message, job_id))
                            elif extra_attempts:
                                db.execute("""UPDATE jobs SET message='网络已恢复，正在继续原采集队列。'
                                    WHERE id=? AND state='running'""", (job_id,))
                        saved += 1
                        outcome = "saved"
                        self.session_saved = saved
                        if resumed:
                            self.diagnostics.record("限流恢复", "自动验证成功，继续原队列", job=job_id,
                                                    attempt=recovery_attempts, **trace)
                            self.cooldown_until = self.cooldown_probe_after = 0
                            self.verified = True
                            self._set_rate_limit_recovery("succeeded", recovery_attempts, message)
                            if self.schedule:
                                self.schedule = {**self.schedule, "phase": "collecting",
                                                 "deadline": time.monotonic() + settings["auto_pause_work_minutes"] * 60}
                        elif checking_recovery:
                            self.diagnostics.record("限流恢复", "验证成功，已按要求停止", job=job_id,
                                                    attempt=recovery_attempts, **trace)
                        elif row["attempts"]:
                            self.diagnostics.record("网络", "重试成功", job=job_id, attempt=row["attempts"]+1, **trace)
                        if saved == 1 or saved % 100 == 0:
                            self.diagnostics.record("任务", f"本次已成功采集 {saved} 条", job=job_id, **trace)
                    with self.lock:
                        self.verification_issues.pop(row["gid"],None)
                    checking_recovery = False
                    extra_attempts = 0
                except (RetryableFetch, GalleryUnavailable, GalleryAccessUncertain) as error:
                    outcome = ("server" if (trace.get("status") or 0) >= 500 else "network") if isinstance(error, RetryableFetch) else "unavailable"
                    if checking_recovery:
                        phase = "保存限流恢复结果"
                        self._record_source_pause(job_id, error, recovery_attempts, trace, checking=True)
                        return
                    phase = "保存失败记录"
                    attempts = row["attempts"]+1
                    recover = isinstance(error, RetryableFetch) and attempts >= 3 and retry_limit
                    if recover and extra_attempts >= retry_limit:
                        with self.store.connection() as db:
                            self._count_failure(db)
                            changed = db.execute("""UPDATE jobs SET state='paused',updated_at=?,message=?
                                WHERE id=? AND state='running'""", (int(time.time()),
                                f"网络恢复已尝试 {retry_limit} 次，仍未成功。已暂停，当前作品留在原队列。",job_id)).rowcount
                        if changed:
                            self.diagnostics.record("异常", "网络恢复次数已用完，已暂停", job=job_id,
                                                    attempt=extra_attempts, **trace)
                            self.on_interruption("网络连接异常")
                        return
                    terminal = isinstance(error, (GalleryUnavailable, GalleryAccessUncertain)) or attempts >= 3 and not recover
                    delay = max(settings["interval"], getattr(error, "retry_after", 0), network_delay if recover else 10*attempts)
                    message = str(error) + (" 已记录失败项，继续后续队列。" if terminal else " 正在等待后重试。")
                    if recover:
                        extra_attempts += 1
                        self.network_retry_at = math.ceil(time.time()+delay)
                        message = f"等待网络恢复（{extra_attempts}/{retry_limit}），将重试当前作品，可手动暂停。"
                    elif terminal:
                        extra_attempts = 0
                    with self.store.connection() as db:
                        self._count_failure(db)
                        db.execute("UPDATE tasks SET state=?,attempts=?,error=? WHERE job_id=? AND gid=?", ("failed" if terminal else "pending",attempts,str(error),job_id,row["gid"]))
                        if terminal:self.store._save_failure(db,row["gid"],row["token"],settings["host"],error,attempts,job_id)
                        db.execute("UPDATE jobs SET message=?,updated_at=? WHERE id=? AND state='running'", (message,int(time.time()),job_id))
                    self.diagnostics.record("网络" if isinstance(error, RetryableFetch) else "作品",
                                            "已记为失败项" if terminal else "等待网络恢复" if recover else "请求失败，等待重试", job=job_id,
                                            attempt=attempts, until=0 if terminal else math.ceil(time.time()+delay),
                                            **trace)
                    if terminal:
                        with self.lock:
                            self.verification_issues.pop(row["gid"],None)
                    if not terminal or getattr(error, "retry_after", 0):
                        retry_after = time.monotonic()+delay
                except CollectionPaused as error:
                    phase = "保存暂停状态"
                    if isinstance(error, RateLimitPaused):
                        outcome = "limited"
                    delay = None
                    if (isinstance(error, RateLimitPaused) and settings.get("auto_resume_rate_limit")
                            and recovery_attempts < len(RATE_LIMIT_RETRY_DELAYS)):
                        delay = RATE_LIMIT_RETRY_DELAYS[recovery_attempts]
                    attempts = recovery_attempts if checking_recovery or isinstance(error, RateLimitPaused) else 0
                    recovery_wait = self._record_source_pause(job_id, error, attempts, trace, delay, checking_recovery)
                    if recovery_wait is None:
                        return
                finally:
                    self.last_request = time.monotonic()
                    if trace is not None:
                        self.performance.record(outcome, trace, retry=is_retry, waiting=bool(retry_after))
                        if recovery_wait is not None:
                            self.performance.suspend("cooldown", self.cooldown_until)
        except Exception as error:
            kind, code, advice = collection_error_details(error)
            # Do not log exception messages, response bodies, URLs, credentials or paths.
            line = 0
            trace = error.__traceback__
            while trace:
                if Path(trace.tb_frame.f_code.co_filename).name == Path(__file__).name:
                    line = trace.tb_lineno
                trace = trace.tb_next
            logging.getLogger(__name__).error("Collector paused: type=%s phase=%s sqlite=%s line=%s", kind, phase, code or "none", line)
            self.diagnostics.record("异常", "采集异常停止", job=job_id, reason=f"{phase} · {code or kind}",
                                    attempt=recovery_attempts if checking_recovery else 0)
            if not self.interrupt.is_set():
                self.on_interruption("资料库异常" if isinstance(error,sqlite3.Error) else "采集异常中断")
            message = f"采集遇到错误（{code or kind}；阶段：{phase}），已暂停；已有收藏数和队列保留。{advice}"
            with self.lock:
                recovery = self.rate_limit_recovery
                if recovery and recovery["phase"] in {"waiting", "checking"}:
                    self._set_rate_limit_recovery("stopped", recovery["attempt"], message)
            try:
                with self.store.connection() as db:
                    db.execute("UPDATE jobs SET state='paused',message=?,updated_at=? WHERE id=? AND state='running'", (message,int(time.time()),job_id))
            except sqlite3.Error as pause_error:
                kind, code, _ = collection_error_details(pause_error)
                logging.getLogger(__name__).error("Collector pause state could not be saved: type=%s sqlite=%s", kind, code or "none")
        finally:
            self.performance.suspend()
            with self.lock:
                self.network_retry_at = 0
                if self.next_sample:
                    try:
                        with self.store.connection() as db:
                            ok = db.execute("SELECT 1 FROM jobs WHERE id=? AND state='completed'", (job_id,)).fetchone()
                    except sqlite3.Error:
                        ok = False
                    if not ok:
                        self.stop_sample("采样任务未全部成功，每日采样已关闭。请核对任务。")
                self.session_elapsed = time.monotonic() - self.session_started
                self.schedule = None

    def close(self):
        self.pause(cause="服务关闭，采集暂停")
        if self.thread:
            self.thread.join(timeout=30)
