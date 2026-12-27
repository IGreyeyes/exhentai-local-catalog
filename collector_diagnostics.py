"""Small local event journal, independent of catalog transactions and sync."""
from contextlib import closing
from pathlib import Path
from urllib.error import URLError
import socket
import sqlite3
import ssl
import time


def network_reason(error):
    cause = error.reason if isinstance(error, URLError) else error
    if isinstance(cause, ssl.SSLCertVerificationError):
        return "TLS 证书校验失败"
    if isinstance(cause, ssl.SSLError):
        return "TLS 握手或传输失败"
    if isinstance(cause, socket.gaierror):
        return "域名解析失败"
    if isinstance(cause, TimeoutError):
        return "网络连接或读取超时"
    if isinstance(cause, ConnectionRefusedError):
        return "连接被拒绝"
    if isinstance(cause, ConnectionResetError):
        return "连接被重置"
    if isinstance(cause, OSError) and str(cause).startswith("Tunnel connection failed:"):
        if str(cause).startswith("Tunnel connection failed: 407 "):
            return "代理认证失败（HTTP 407）"
        return "代理隧道建立失败"
    return "网络连接失败"


class CollectorDiagnostics:
    LIMIT = 5000
    PAGE = 50
    GROUPS = ("任务", "验证", "限流恢复", "网络", "作品", "异常")

    def __init__(self, catalog_path, *, nh=False):
        parent = Path(catalog_path).parent
        root = parent.parent if parent.name == "data" else parent
        self.path = root / "logs" / ("nh-collector-diagnostics.sqlite3" if nh else "collector-diagnostics.sqlite3")
        if nh:
            self.GROUPS = (*self.GROUPS, "资料库", "断点")
        self.write_error = ""

    def _open(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600)
        return sqlite3.connect(self.path, timeout=0.25)

    def record(self, group, title, *, job=0, reason="", status=None, proxied=None,
               elapsed=None, attempt=0, until=0):
        # Only callers' fixed labels and scalar measurements. Never serialize
        # settings, request URLs, exception messages or source content.
        try:
            with closing(self._open()) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, at INTEGER, category TEXT, title TEXT,
                    job INTEGER, reason TEXT, status INTEGER, proxied INTEGER,
                    elapsed INTEGER, attempt INTEGER, until INTEGER)""")
                row = db.execute("INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?)",
                                 (int(time.time()), group, title,
                                  job, reason, status, proxied, elapsed, attempt, until))
                if row.lastrowid > self.LIMIT:
                    db.execute("DELETE FROM events WHERE id<=?", (row.lastrowid - self.LIMIT,))
        except (OSError, sqlite3.Error, OverflowError):
            self.write_error = "部分诊断日志未能写入，请检查日志目录权限和磁盘空间。采集仍按原策略运行。"

    def page(self, category="", before=""):
        if category and category not in self.GROUPS:
            raise ValueError("无效的日志分类。")
        if before and not (before.isascii() and before.isdigit() and len(before) <= 18):
            raise ValueError("无效的日志位置。")
        result = {"events": [], "more": False, "warning": self.write_error}
        try:
            if not self.path.exists():
                return result
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=0.5)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("""SELECT * FROM events WHERE id < ?
                                     AND (?='' OR category=?) ORDER BY id DESC LIMIT ?""",
                                  (int(before) if before else 2**63-1, category, category, self.PAGE+1)).fetchall()
            result.update(events=[dict(row) for row in rows[:self.PAGE]], more=len(rows)>self.PAGE)
        except (OSError, sqlite3.Error):
            raise ValueError("无法读取采集诊断日志，请检查日志目录权限或稍后重试。") from None
        return result
