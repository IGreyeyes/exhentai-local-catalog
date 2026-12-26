"""Lazy, cookie-free cover downloads cached on local disk."""

from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import hashlib
import re
import os
import secrets
import sqlite3
import threading
import time

SOURCE_HOSTS = {"ehgt.org", "s.exhentai.org", "exhentai.org"}
PUBLIC_HOST = "ehgt.org"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
FAILURE_TTL = 60
MANUAL_RETRY_INTERVAL = 5


class CoverUnavailable(Exception):
    def __init__(self, message, retry_after=FAILURE_TTL, retry_blocked=False):
        super().__init__(message)
        self.retry_after = max(1, min(86400, int(retry_after)))
        self.retry_blocked = retry_blocked


def retry_delay(value, default):
    """Honor a server's Retry-After without accepting an unbounded wait."""
    try:
        seconds = int(value) if str(value).strip().isdigit() else parsedate_to_datetime(value).timestamp() - time.time()
        return max(FAILURE_TTL, min(86400, int(seconds)))
    except (TypeError, ValueError, OverflowError, AttributeError):
        return default


def normalize_cover_url(value):
    """Map known thumbnail hosts to the public thumbnail host; reject every other target."""
    if not isinstance(value, str) or len(value) > 4096:
        raise CoverUnavailable("封面地址无效。")
    parsed = urlparse(value.strip())
    if parsed.scheme != "https" or parsed.hostname not in SOURCE_HOSTS or parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise CoverUnavailable("封面地址不属于允许的公开图片域名。")
    if not parsed.path.startswith("/") or parsed.path in {"", "/"}:
        raise CoverUnavailable("封面路径无效。")
    return urlunparse(("https", PUBLIC_HOST, parsed.path, "", "", ""))


def detect_image(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise CoverUnavailable("远程响应不是支持的缩略图格式。")


def nh_thumbnail(path):
    """Accept only a native thumbnail path, never an arbitrary remote URL."""
    if not isinstance(path, str):
        return None
    match = re.fullmatch(r"(?:https://t[1-4]?\.nhentai\.net)?/?(galleries/([0-9]{1,18})/(?:thumb|cover)\.(?:jpg|png|webp|gif))", path)
    if match:
        return f"https://t{1 + int(match[2])%4}.nhentai.net/{match[1]}"


def normalize_nh_cover(value):
    url = nh_thumbnail(value)
    if not url:
        raise CoverUnavailable("这部作品暂无 N 站缩略图。")
    return url


class PublicCoverRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        target = urlparse(newurl)
        if target.scheme != "https" or target.hostname != PUBLIC_HOST or target.username or target.password or target.port not in {None, 443}:
            raise CoverUnavailable("封面服务器跳转到了未允许的地址。")
        return super().redirect_request(request, fp, code, message, headers, newurl)


def cover_request(url):
    return Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/132.0.0.0 Safari/537.36",
        "Accept": "image/webp,image/png,image/jpeg,image/gif;q=0.8,*/*;q=0.1",
        "Accept-Encoding": "identity",
    })


def read_cover_response(response):
    """Share the same bounded image checks between display and connection tests."""
    declared = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if declared and not declared.startswith("image/"):
        raise CoverUnavailable("封面服务器没有返回图片。")
    content_length = response.headers.get("Content-Length", "")
    if content_length.isdigit() and int(content_length) > MAX_IMAGE_BYTES:
        raise CoverUnavailable("封面文件超过大小限制。")
    data = response.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise CoverUnavailable("封面文件超过大小限制。")
    content_type, extension = detect_image(data)
    return data, content_type, extension


def download_public_cover(url, opener=None, network=None):
    """Fetch a public thumbnail. The request intentionally has no Cookie or Authorization header."""
    handlers = [PublicCoverRedirect()]
    if network is not None:
        handlers.append(network.handler())
    opener = opener or build_opener(*handlers)
    request = cover_request(url)
    try:
        with opener.open(request, timeout=25) as response:
            return read_cover_response(response)
    except HTTPError as error:
        code = error.code
        retry_header = error.headers.get("Retry-After") if error.headers else None
        blocked = code == 429 or bool(retry_header)
        delay = retry_delay(retry_header, 300) if blocked else (3600 if code in {404, 410} else FAILURE_TTL)
        error.close()
        raise CoverUnavailable(f"封面服务器返回 HTTP {code}。", delay, blocked) from None
    except (URLError, TimeoutError, ConnectionError, OSError, HTTPException):
        raise CoverUnavailable("封面下载失败或超时。") from None


class CoverCache:
    def __init__(self, root, index_path=None, downloader=download_public_cover, interval=0.25, concurrency=3,
                 normalize=normalize_cover_url):
        self.normalize = normalize
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = Path(index_path or self.root.with_name("covers.sqlite3")).resolve()
        self.downloader = downloader
        self.interval = max(0.0, float(interval))
        self.slots = threading.BoundedSemaphore(max(1, int(concurrency)))
        self.rate_lock = threading.Lock()
        self.next_request_at = 0.0
        self.stripes = [threading.Lock() for _ in range(64)]
        self.retry_lock = threading.Lock()
        self.retry_generation = 0
        self.next_manual_retry_at = 0.0
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS covers (
                    source_hash TEXT PRIMARY KEY, source_url TEXT NOT NULL,
                    relative_path TEXT, content_type TEXT, size_bytes INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL CHECK(status IN ('ok','failed')),
                    checked_at INTEGER NOT NULL, error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS covers_status_checked ON covers(status,checked_at DESC);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(covers)")}
            for name, default in (("retry_seconds", FAILURE_TTL), ("retry_blocked", 0)):
                if name not in columns:
                    db.execute(f"ALTER TABLE covers ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.index_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def key(url):
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def _safe_path(self, relative_path):
        path = (self.root / relative_path).resolve()
        if not path.is_relative_to(self.root):
            raise CoverUnavailable("封面缓存路径无效。")
        return path

    def _cached(self, key, now):
        with self.connection() as db:
            row = db.execute("SELECT * FROM covers WHERE source_hash=?", (key,)).fetchone()
        if row is None:
            return None
        if row["status"] == "failed":
            if now - row["checked_at"] < row["retry_seconds"]:
                raise CoverUnavailable(row["error"] or "封面暂时不可用。", row["retry_seconds"], bool(row["retry_blocked"]))
            return None
        path = self._safe_path(row["relative_path"])
        if not path.is_file() or path.stat().st_size != row["size_bytes"]:
            return None
        return path, row["content_type"]

    def _wait_for_slot(self):
        with self.rate_lock:
            now = time.monotonic()
            delay = max(0, self.next_request_at - now)
            if delay:
                time.sleep(delay)
            self.next_request_at = time.monotonic() + self.interval

    def get(self, source):
        url = self.normalize(source)
        key = self.key(url)
        lock = self.stripes[int(key[:2], 16) % len(self.stripes)]
        with lock:
            with self.retry_lock:
                generation = self.retry_generation
            now = int(time.time())
            cached = self._cached(key, now)
            if cached:
                return cached
            try:
                with self.slots:
                    self._wait_for_slot()
                    data, content_type, extension = self.downloader(url)
                relative = Path(key[:2]) / f"{key}.{extension}"
                destination = self._safe_path(relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary = destination.with_name(destination.name + "." + secrets.token_hex(4) + ".partial")
                try:
                    with temporary.open("xb") as output:
                        output.write(data)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temporary, destination)
                finally:
                    if temporary.exists():
                        temporary.unlink()
                with self.connection() as db:
                    db.execute("""
                        INSERT INTO covers(source_hash,source_url,relative_path,content_type,size_bytes,status,checked_at,error)
                        VALUES (?,?,?,?,?,'ok',?,'')
                        ON CONFLICT(source_hash) DO UPDATE SET source_url=excluded.source_url,
                        relative_path=excluded.relative_path,content_type=excluded.content_type,
                        size_bytes=excluded.size_bytes,status='ok',checked_at=excluded.checked_at,error=''
                    """, (key, url, str(relative), content_type, len(data), now))
                return destination, content_type
            except CoverUnavailable as error:
                with self.retry_lock:
                    # An old request must not restore a failure cleared by retry or a proxy change.
                    # Server-requested waits remain binding even for requests already in flight.
                    if generation == self.retry_generation or error.retry_blocked:
                        with self.connection() as db:
                            db.execute("""
                                INSERT INTO covers(source_hash,source_url,status,checked_at,error,retry_seconds,retry_blocked)
                                VALUES (?,?,'failed',?,?,?,?)
                                ON CONFLICT(source_hash) DO UPDATE SET source_url=excluded.source_url,status='failed',
                                checked_at=excluded.checked_at,error=excluded.error,
                                retry_seconds=excluded.retry_seconds,retry_blocked=excluded.retry_blocked
                            """, (key, url, int(time.time()), str(error), error.retry_after, int(error.retry_blocked)))
                raise

    def retry_failed(self, throttle=True):
        """Release ordinary failures; preserve successful images and server cooldowns."""
        with self.retry_lock:
            now = time.monotonic()
            if throttle and now < self.next_manual_retry_at:
                raise ValueError("请间隔至少 5 秒再重试封面。")
            with self.connection() as db:
                cleared = db.execute("DELETE FROM covers WHERE status='failed' AND (retry_blocked=0 OR checked_at+retry_seconds<=?)", (int(time.time()),)).rowcount
                waiting = db.execute("SELECT COUNT(*) FROM covers WHERE status='failed'").fetchone()[0]
            self.retry_generation += 1
            if throttle:
                self.next_manual_retry_at = now + MANUAL_RETRY_INTERVAL
        return {"cleared": cleared, "waiting": waiting}

    def repair(self):
        """Drop stale index entries only. Never unlink cover files or shorten a cooldown."""
        stale = []
        with self.connection() as db:
            for key, relative, size, checked in db.execute("""
                    SELECT source_hash,relative_path,size_bytes,checked_at FROM covers WHERE status='ok'"""):
                try:
                    if relative and self._safe_path(relative).stat().st_size == size:
                        continue
                except (FileNotFoundError, CoverUnavailable):
                    pass
                stale.append((key,checked,size))
            db.executemany("""DELETE FROM covers WHERE status='ok' AND source_hash=?
                AND checked_at=? AND size_bytes=?""",stale)
            db.execute("DELETE FROM covers WHERE status='failed' AND checked_at+retry_seconds<=?",
                       (int(time.time()),))
            return db.total_changes

    def info(self, source):
        key = self.key(self.normalize(source))
        with self.connection() as db:
            row = db.execute("SELECT status,checked_at,retry_seconds,retry_blocked FROM covers WHERE source_hash=?", (key,)).fetchone()
        if row is None:
            return {"status": "unknown", "retry_after": 0, "blocked": False}
        remaining = max(0, row["checked_at"] + row["retry_seconds"] - int(time.time())) if row["status"] == "failed" else 0
        return {"status": row["status"], "retry_after": remaining, "blocked": bool(row["retry_blocked"] and remaining)}

    def latest_failed_source(self):
        with self.connection() as db:
            rows = db.execute("SELECT source_url FROM covers WHERE status='failed' ORDER BY checked_at DESC LIMIT 10").fetchall()
        for row in rows:
            try:
                return self.normalize(row[0])
            except (CoverUnavailable, ValueError):
                continue
        return None

    def stats(self):
        with self.connection() as db:
            row = db.execute("SELECT SUM(status='ok'),COALESCE(SUM(CASE WHEN status='ok' THEN size_bytes ELSE 0 END),0),SUM(status='failed'),MAX(CASE WHEN status='ok' THEN checked_at END) FROM covers").fetchone()
        return {"cached": row[0] or 0, "size_bytes": row[1] or 0, "failed": row[2] or 0, "last_cached_at": row[3], "directory": str(self.root), "uses_credentials": False, "public_host": PUBLIC_HOST}
