"""Read-only loopback listener behind a trusted TLS reverse proxy."""
from collections import Counter, deque
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import ipaddress
import sync_channels
import math
import re
import sqlite3
import threading
import time

ZONE = timezone(timedelta(hours=8))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reject(self, status, delay=0, reason=None):
        self.send_response(status)
        self.send_header("Content-Length","0")
        if reason:
            self.send_header("X-ExCatalog-Limit",reason)
        if delay:
            self.send_header("Retry-After",str(delay))
        self.end_headers()

    def do_GET(self):
        try:
            self.connection.settimeout(15)
            self.server.distribution.serve(self)
        except (ConnectionError, TimeoutError):
            pass


class Distribution:
    def __init__(self, owner, port):
        self.owner = owner
        self.http = ThreadingHTTPServer(("127.0.0.1",port),Handler)
        self.http.distribution = self
        self.active = Counter()
        self.small_waiting_until = 0
        self.checks = Counter()
        self.minute = None
        self.sent = deque()
        self.db = sqlite3.connect(owner.root/"traffic.sqlite3",check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS traffic(day,client,bytes,hits,PRIMARY KEY(day,client))""")
        self.day = None
        self._rollover()
        threading.Thread(target=self.http.serve_forever,daemon=True).start()

    def _rollover(self):
        now = datetime.now(ZONE)
        day = str(now.date())
        if day != self.day:
            self.day = day
            self.month = self.db.execute("SELECT coalesce(sum(bytes),0) FROM traffic WHERE day>=?",(day[:7],)).fetchone()[0]
            rows = self.db.execute("SELECT client,bytes,hits FROM traffic WHERE day=?",(day,)).fetchall()
            self.totals = Counter({k:v for k,v,h in rows})
            self.hits = sum(h for k,v,h in rows)
            with self.db:
                self.db.execute("DELETE FROM traffic WHERE day<?",(day[:7],))
        return now

    def usage(self):
        self._rollover()
        while self.sent and self.sent[0][0] < time.monotonic()-1:
            self.sent.popleft()
        return dict(hits=self.hits, day=sum(self.totals.values()), month=self.month,
                    active=self.active.total(), speed=sum(v for t,v in self.sent))

    def _record(self,client,size,hit):
        with self.db:
            self.db.execute("""INSERT INTO traffic VALUES(?,?,?,?) ON CONFLICT(day,client)
                DO UPDATE SET bytes=bytes+excluded.bytes,hits=hits+excluded.hits""",(self.day,client,size,hit))
        self.totals[client] += size
        self.month += size
        self.hits += hit
        self.sent.append((time.monotonic(),size))

    def serve(self, request):
        try:
            ip = str(ipaddress.ip_address(request.headers.get("X-Real-IP",request.client_address[0])))
        except ValueError:
            return request.reject(400)
        owner = self.owner
        with owner.lock:
            cfg = owner.data["config"]
            if not cfg["enabled"]:
                return request.reject(403)
            now = self._rollover()
            client = hashlib.sha256((self.day+ip).encode()).hexdigest()
            if request.path == "/manifest":
                minute = int(time.time()//60)
                if self.minute != minute:
                    self.minute = minute
                    self.checks.clear()
                self.checks[client] += 1
                if self.checks[client] > cfg["checks"]:
                    return request.reject(429,60-int(time.time()%60),"checks")
                body = owner.manifest()
                if not body:
                    return request.reject(404)
                request.send_response(200)
                request.send_header("Cache-Control","no-store")
                request.send_header("Content-Type","application/json")
                request.send_header("Content-Length",str(len(body)))
                request.end_headers()
                request.wfile.write(body)
                return
            meta = next((m for m in sync_channels.packages(owner.data)
                         if request.path=="/packs/"+m["sha256"]),None)
            if not meta:
                return request.reject(404)
            size = meta["bytes"]
            header = request.headers.get("Range","bytes=0-")
            match = re.fullmatch(r"bytes=(\d{1,10})-",header)
            if not match or int(match[1]) >= size:
                return request.reject(416)
            offset = int(match[1])
            midnight = now.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)
            monthly = cfg["budget"]*10**9 - self.month
            daily = cfg["daily"]*10**6 - self.totals[client]
            resumable = request.headers.get("Range") and (meta.get("channel") or request.headers.get("X-ExCatalog-Range") == "1")
            if monthly <= 0 or (not resumable and monthly < size-offset):
                reset = (now.replace(day=1)+timedelta(days=32)).replace(day=1,hour=0,minute=0,second=0)
                return request.reject(429,math.ceil((reset-now).total_seconds()),"monthly")
            if daily <= 0 or (not resumable and daily < size-offset):
                return request.reject(429,math.ceil((midnight-now).total_seconds()),"daily")
            # A full N archive may be larger than a day's allowance. Send
            # only the authorized range, so tomorrow's request can resume.
            end = min(size,offset+daily,offset+monthly)
            # Give a waiting incremental download first chance at the next free slot.
            if self.active[client] >= cfg["per_ip"]:
                return request.reject(429,1)
            if self.active.total() >= cfg["slots"]:
                if meta["base"]:
                    self.small_waiting_until = time.monotonic()+4
                return request.reject(429,3 if meta["base"] else 10)
            if not meta["base"] and time.monotonic() < self.small_waiting_until and self.active.total() >= cfg["slots"]-1:
                return request.reject(429,5)
            if meta["base"]:
                self.small_waiting_until = 0
            stream = (owner.root/meta["sha256"]).open("rb")
            self.active[client] += 1
        try:
            with stream:
                stream.seek(offset)
                partial = offset or end<size
                request.send_response(206 if partial else 200)
                request.send_header("Content-Length",str(end-offset))
                request.send_header("Accept-Ranges","bytes")
                request.send_header("Cache-Control","no-store")
                if partial:
                    request.send_header("Content-Range",f"bytes {offset}-{end-1}/{size}")
                request.end_headers()
                hit = 1
                while data := stream.read(min(8192,end-stream.tell())):
                    with owner.lock:
                        cfg = owner.data["config"]
                        if (not cfg["enabled"] or owner.stop.is_set()
                                or meta.get("channel") and not sync_channels.visible(cfg,meta["channel"])):
                            return
                        self._rollover()
                        if self.totals[client]+len(data)>cfg["daily"]*10**6 or self.month+len(data)>cfg["budget"]*10**9:
                            return
                        rate = min(cfg["speed"]*1000/self.active[client],cfg["mbps"]*125000/self.active.total())
                    if owner.stop.wait(len(data)/rate):
                        return
                    with owner.lock:
                        cfg = owner.data["config"]
                        if (not cfg["enabled"] or self.totals[client]+len(data)>cfg["daily"]*10**6
                                or self.month+len(data)>cfg["budget"]*10**9
                                or meta.get("channel") and not sync_channels.visible(cfg,meta["channel"])):
                            return
                        self._record(client,len(data),hit)
                        hit = 0
                    request.wfile.write(data)
        finally:
            with owner.lock:
                self.active[client] -= 1
                if not self.active[client]:
                    del self.active[client]

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        with self.owner.lock:
            self.db.close()
