"""Read-only client. No upload identity or legacy endpoint is used."""
from email.utils import parsedate_to_datetime
import hashlib
import math
from contextlib import closing, nullcontext
import sqlite3
import shutil
import errno
import sync_blocks
import sync_channels
import json
import os
import random
import re
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, ProxyHandler

from client_version import REPOSITORY
from network_settings import NoTestRedirect
from sync_pack import digest, verify
from sync_merge import setting, save, apply_packs

DEFAULTS = dict(endpoint="", check=True, automatic=False, failures=True, ex_enabled=True, nh_enabled=False, resume_quota=False)
OFFICIAL_FILE = "ExCatalog-Subscription.txt"
OFFICIAL_BASE = f"https://github.com/{REPOSITORY}/releases"
OFFICIAL_KEY_HASH = "433853b45b38e16d4cf339b5dc5920730ec5f3838721442f0ce28cc42d0df9e6"


CACHE_LIFETIME = 7 * 86400


def retry_time(headers):
    """Honor both Retry-After forms. Absence of an ETA never arms a download."""
    value = (headers or {}).get("Retry-After", "").strip()
    now = time.time()
    try:
        target = math.ceil(now + int(value)) if value.isdecimal() else int(parsedate_to_datetime(value).timestamp())
        if target <= now + 366 * 86400:
            return max(int(now)+1, target)
    except (ValueError, TypeError, OSError, OverflowError):
        pass
    return 0


def expire_cache(cache, protected):
    removed = errors = 0
    if not cache.is_dir() or cache.is_symlink() or cache.is_junction():
        return removed, errors
    cutoff = time.time() - CACHE_LIFETIME
    for path in cache.glob("*.part"):
        if not re.fullmatch("[a-f0-9]{64}",path.stem) or path.stem in protected:
            continue
        try:
            if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            errors += 1
    return removed, errors


class Interrupted(Exception):
    pass


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlsplit(newurl)
        if parts.scheme != "https" or parts.netloc not in {
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"
        }:
            raise ValueError("官方订阅配置的下载地址不受信任。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def address(value):
    try:
        url, key = value.strip().rsplit("#", 1)
        parts = urlsplit(url)
        if ((parts.scheme == "https" or parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1"))
                and parts.hostname and not parts.username and not parts.password and not parts.query
                and not parts.fragment and re.fullmatch("[0-9a-f]{64}", key)):
            return url.rstrip("/"), key
    except ValueError:
        pass
    raise ValueError("请填写管理员提供的完整 HTTPS 订阅地址（包含 # 后的发布公钥）。")


def official_address(value):
    try:
        url, key = address(value)
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.port != 0 and not parts.username and "@" not in parts.netloc
                and not any(c.isspace() or c == "\\" for c in value)
                and hashlib.sha256(key.encode()).hexdigest() == OFFICIAL_KEY_HASH):
            return url, key
    except (ValueError, AttributeError, TypeError):
        pass
    raise ValueError("官方订阅地址或发布公钥不匹配，未连接下载服务。")


def fetch_official(network):
    proxy = network.handler() if network else ProxyHandler({})
    opener = build_opener(proxy, ReleaseRedirect())
    # Later releases can replace the descriptor without rebuilding older clients.
    for path in ("latest/download", "download/v1.5.1"):
        try:
            with opener.open(f"{OFFICIAL_BASE}/{path}/{OFFICIAL_FILE}", timeout=10) as response:
                raw = response.read(2049)
            if len(raw) > 2048:
                raise ValueError("官方订阅配置大小异常。")
            return raw.decode("utf-8-sig").strip()
        except HTTPError as error:
            error.close()
            if error.code != 404:
                raise
    raise ValueError("官方订阅配置尚未发布，请稍后重试。")


def _cached(cache, meta):
    if cache is None or not re.fullmatch("[0-9a-f]{64}",meta["sha256"]):
        return 0
    path = cache / (meta["sha256"]+".part")
    size = path.stat().st_size if path.is_file() else 0
    return size if size <= meta["bytes"] else 0


def _downloads(packages):
    """Two revisions can have identical contents. Apply both, fetch the file once."""
    seen = set()
    for p in packages:
        if p["sha256"] not in seen:
            seen.add(p["sha256"])
            yield p


def _cost(packages, cache):
    # Network bytes first. Prefer less work and fewer requests for equal transfers.
    files = list(_downloads(packages))
    size = sum(p["bytes"] for p in files)
    remaining = size - sum(_cached(cache, p) for p in files)
    return remaining, size, len(files)


def _route(info, version, cache):
    """Cheapest continuous route through standard, compact and merged increments."""
    full = info["full"]
    if version == full["version"]:
        return [], "current", None
    if version > full["version"]:
        raise ValueError("服务器版本低于本地，请等待管理员发布修订版本。")
    if not version:
        return [full], "first", None
    edges = [m for d in info["deltas"] if d["version"] == d["base"]+1
             for m in sync_channels.alternatives(d)]
    edges.extend(j for j in info.get("jumps",()) if sync_channels.valid_jump(info,j))
    best = {version: ((0,0,0), [])}
    for m in sorted(edges, key=lambda p:p["base"]):
        if m["base"] not in best or m["version"] > full["version"]:
            continue
        cost, route = best[m["base"]]
        if not any(prev["sha256"] == m["sha256"] for prev in route):
            cost = (cost[0]+m["bytes"]-_cached(cache,m), cost[1]+m["bytes"], cost[2]+1)
        if m["version"] not in best or cost < best[m["version"]][0]:
            best[m["version"]] = cost, [*route, m]
    if full["version"] not in best:
        return [full], "gap", None
    cost, route = best[full["version"]]
    if cost < _cost([full],cache):
        return route, "delta", None
    return [full], "cached" if cost[1] < full["bytes"] else "smaller", cost[0]


def plan(info, version, cache=None):
    return _route(info,version,cache)[0]


def _describe(feed, start, packages, cache, reason, alternative):
    full = feed["full"]
    remaining, size, count = _cost(packages,cache)
    mode = "current" if start==full["version"] else ("blocks" if reason=="blocks" else
                        "delta" if reason=="delta" else "full")
    return dict(mode=mode, reason=reason, start=start, version=full["version"], records=full["records"],
                alternative=alternative, time=full["time"],
                size=size, remaining=remaining, full_size=full["bytes"], parts=count, delta=mode=="delta",
                saved=max(0,full["bytes"]-size) if mode!="current" else 0,
                merged=mode=="delta" and any(m["version"]>m["base"]+1 for m in packages),
                fields=any(m.get("encoding")==sync_channels.FIELDS for m in packages),
                compact=any(m.get("encoding")=="dates-v1" for m in packages),
                dates_only=mode=="blocks" and bool(packages) and all(m["column"]==sync_blocks.DATE for m in packages))


# Allow for the expanded records, indexes and SQLite transaction journals.
# These per-row budgets are estimates. Compressed length alone is misleading
# for titles with repeated tags and histories containing many small numbers.
ROW_SPACE = {"ex":512,"nh_catalog":1600,"nh_counts":224,"nh_matches":128,
             "ex_history":64,"nh_history":64,"ex_daily":256*1024,"nh_daily":256*1024}


def space_plan(folder, packages):
    working = 0
    counted = set()
    for meta in packages:
        size,name = meta["bytes"],meta["channel"]
        if (not re.fullmatch("[0-9a-f]{64}",meta["sha256"])
                or not 0<size<=(256 if name=="ex" else 1024)*1024**2
                or not 0<=meta["records"]<=sync_channels.MAX_ROWS):
            raise ValueError("同步包标识或大小不正确。")
        if meta.get("encoding") == sync_blocks.ENCODING:
            if meta["end"] not in counted:
                working += meta["records"]*ROW_SPACE[name]
                counted.add(meta["end"])
        else:
            working += max(2*size,meta["records"]*ROW_SPACE[name])
    download = _cost(packages,folder/"sync-cache")[0]
    free = shutil.disk_usage(folder).free
    needed = download + working + (16*1024**2 if packages else 0)
    return dict(remaining=download,required=needed,free=free,enough=free>=needed)


def require_space(plan):
    if not plan["enough"]:
        raise ValueError(f"磁盘空间不足，预计需要 {plan['required']/1024**2:,.1f} MiB，"
                         f"剩余 {plan['free']/1024**2:,.1f} MiB。已保留下载进度，腾出空间后请重试。")


class Subscription:
    def __init__(self, store, gate, busy, network=None, start=True, *, index=None):
        self.index = index
        self.store, self.gate, self.busy, self.network = store, gate, busy, network
        self.lock = threading.RLock()
        self.interrupt, self.stop = threading.Event(), threading.Event()
        self.state = dict(running=False, phase="idle", message="", remote=None)
        self.thread = None
        self.repair_catalog = False
        self.default = {**DEFAULTS, "endpoint": os.getenv("EXCATALOG_SUBSCRIPTION", "")}
        self.reload()
        if start:
            self.timer = threading.Thread(target=self._schedule, daemon=True)
            self.timer.start()

    def reload(self):
        with self.store().connection() as db, self.lock:
            self.config = {**self.default, **setting(db, "config", {})}
            self.extra = setting(db, "extra", {})
            self.cursor = setting(db, "cursor", {})
            self.cached = setting(db, "official", {})
            self.state["summary"] = setting(db, "summary", {})
            self.deferred = setting(db, "retry", {})
            self.state.update(remote=None, message="", phase="idle", cache_fallback=False,
                              done=0,total=0,speed=0,component_size=0,component_done=0,part=0,parts=0,
                              retry_at=0, cache_bytes=0, component="", resumable=False, cleaned=0, clean_errors=0)
            if self.deferred:
                self._show_deferred()
            self.due = time.monotonic() + random.randrange(3, 30)

    def _schedule(self):
        while not self.stop.wait(2):
            self.tick()

    def tick(self):
        with self.lock:
            if self.stop.is_set() or self.state["running"] or self._blocked():
                return
            try:
                if self.state["phase"] == "limited":
                    if time.time() >= self.deferred["at"]:
                        self.trigger("now")
                    return
                if self.state.get("retry_at", 0) > time.time() or self.state["phase"] == "paused":
                    return
                if time.monotonic() >= self.due:
                    self.due = time.monotonic() + random.randrange(72000, 86400)
                    if self.config["check"] and (self.config["ex_enabled"] or self.config["nh_enabled"]):
                        self.trigger("auto")
            except (ValueError, OSError, sqlite3.Error):
                self.due = time.monotonic() + 60
                self.state.update(message="暂时无法启动订阅任务，请核对资料库和同步设置。")

    def _show_deferred(self):
        d = self.deferred
        for key in ("component_size","component_done","part","parts"):
            self.state[key] = d.get("progress",{}).get(key,0)
        self.state.update(phase="limited", retry_at=d["at"], resumable=True, message=d["reason"]+" 已安排自动续传。",
                          component=d["component"], cache_bytes=d["cached"], done=d["done"], total=d["total"], speed=0)

    def _save_deferred(self, value):
        with self.store().connection() as db:
            save(db, "retry", value)

    def _clear_deferred(self, cancel=False):
        if self.state["phase"] == "limited":
            self._save_deferred({})
        if cancel:
            cache = self.store().path.parent/"sync-cache"
            for sha in self.deferred.get("files",[]):
                if re.fullmatch("[a-f0-9]{64}",sha) and not cache.is_symlink() and not cache.is_junction():
                    try:
                        (cache/(sha+".part")).unlink(missing_ok=True)
                    except OSError:
                        self.state["clean_errors"] += 1
        self.deferred = {}
        self.state.update(retry_at=0, resumable=False)

    def status(self):
        with self.lock:
            return {**self.state, **self.config, "local":self.cursor, "components":self.extra,
                    "official":not self.config["endpoint"], "official_cached":bool(self.cached)}

    def _blocked(self):
        if self.busy():
            return True
        n = self.index
        return bool(n and self.config["nh_enabled"] and (n.state["busy"] or n.collecting or n.verifying or n.indexing))

    def configure(self, data):
        data = {"ex_enabled":True,"nh_enabled":False,"resume_quota":False,**data}
        if set(data) != set(DEFAULTS) or any(type(data[k]) is not type(v) for k,v in DEFAULTS.items()):
            raise ValueError("订阅设置不正确。")
        data["endpoint"] = data["endpoint"].strip()
        if data["endpoint"]:
            address(data["endpoint"])
        with self.gate, self.lock:
            if self.state["running"] or self.busy():
                raise ValueError("请先等待同步、采集或资料库维护完成。")
            with self.store().connection() as db:
                save(db, "config", data)
                save(db, "retry", {})
            self.deferred = {}
            self.state.update(retry_at=0, resumable=False, component="", cache_bytes=0)
            self.config = data
            message = ("同步设置已保存。" if data["ex_enabled"] or data["nh_enabled"]
                       else "两站订阅已关闭。已下载的资料和同步进度保留。")
            self.state.update(remote=None, phase="idle", message=message, cache_fallback=False)
            self.due = time.monotonic() + random.randrange(72000, 86400)
            return self.status()

    def trigger(self, action):
        with self.lock:
            if action == "resume_later":
                if self.state["running"] or not self.deferred or self.state["phase"] != "error":
                    raise ValueError("当前没有可预约的限额续传任务。")
                self._save_deferred(self.deferred)
                self._show_deferred()
                return self.status()
            if action in ("pause", "cancel"):
                if not self.state["running"] and self.deferred:
                    self._clear_deferred(cancel=action=="cancel")
                    if action == "cancel":
                        self.state.update(phase="cancelled", message="已取消续传，未合并。", cache_bytes=0)
                    else:
                        self.state.update(phase="paused", message="已暂停自动续传，下载进度已保留。")
                    return self.status()
                if not self.state["running"] or self.state["phase"] == "committing":
                    raise ValueError("操作已经结束或正在提交，请核对同步结果。")
                self.cancel = action == "cancel"
                self.interrupt.set()
                self.state.update(message="正在取消…" if self.cancel else "正在暂停…")
                return self.status()
            if not self.config["ex_enabled"] and not self.config["nh_enabled"]:
                raise ValueError("两站订阅均已关闭，请先勾选要同步的站点并保存。")
            if self.state["running"] or self._blocked():
                raise ValueError("请先等待同步、采集或资料库维护完成。")
            if self.deferred:
                self._clear_deferred()
            self.interrupt.clear()
            self.cancel = False
            self.due = time.monotonic() + random.randrange(72000, 86400)
            self.state.update(component="",cache_bytes=0,component_done=0,component_size=0,part=0,parts=0,
                              retry_at=0,resumable=False,cleaned=0,clean_errors=0)
            self.state.update(phase="checking", running=True, remote=None, message="正在检查更新…", done=0, total=0, speed=0)
            self.thread = threading.Thread(target=self._run, args=(action,), daemon=True)
            self.thread.start()
            return self.status()

    def _progress(self, phase, message, done=0, total=0, speed=0):
        with self.lock:
            if self.interrupt.is_set() or self.stop.is_set():
                raise Interrupted
            if self._blocked():
                raise ValueError("资料库正在采集或维护，请结束后继续同步。")
            self.state.update(phase=phase, message=message, done=done, total=total, speed=speed)
            if phase in ("download","waiting","verify"):
                self.state.update(component_done=done-self.prior, cache_bytes=done+self.future_cached)

    def _open(self, url, offset=0):
        proxy = self.network.handler() if self.network else ProxyHandler({})
        headers = {"Range":f"bytes={offset}-", "X-ExCatalog-Range":"1"} if offset or "/packs/" in url else {}
        return build_opener(proxy, NoTestRedirect()).open(Request(url, headers=headers),timeout=20)

    def _resolve(self, config, action):
        if config["endpoint"]:
            return address(config["endpoint"])
        cache = self.cached
        if cache and action != "check" and 0 <= time.time() - cache["time"] < 86400:
            return official_address(cache["endpoint"])
        self._progress("checking", "正在获取官方订阅配置…")
        try:
            endpoint = fetch_official(self.network)
        except (OSError, HTTPException, ValueError) as error:
            if not cache:
                if type(error) is ValueError:
                    raise
                raise ValueError("无法获取官方订阅配置，请检查 GitHub 连接和代理设置。") from None
            self.state.update(cache_fallback=True)
            return official_address(cache["endpoint"])
        result = official_address(endpoint)
        self._progress("checking", "正在检查官方数据版本…")
        self.pending_endpoint = endpoint
        return result

    def _fetch(self, url, meta, path, prior, total):
        size, sha = meta["bytes"], meta["sha256"]
        label = sync_channels.LABELS.get(meta.get("channel"),"E/EX 收藏数")
        offset = path.stat().st_size if path.exists() else 0
        if offset > size:
            path.unlink()
            offset = 0
        self.prior = prior
        self.future_cached -= offset
        with self.lock:
            self.state.update(component=label,component_size=size,component_done=offset)
        deadline = time.monotonic()+300
        failures = 0
        while offset < size:
            try:
                self._progress("download","正在下载"+label+"…", prior+offset,total)
                with self._open(url+"/packs/"+sha,offset) as response:
                    end = size
                    if response.status == 200:
                        offset = 0
                    elif response.status == 206:
                        parts = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",response.headers.get("Content-Range",""))
                        if (not parts or int(parts[1])!=offset or int(parts[3])!=size
                                or not offset <= int(parts[2]) < size):
                            raise ValueError("服务器返回的断点位置不正确。")
                        end = int(parts[2])+1
                    else:
                        raise ValueError("服务器返回的断点位置不正确。")
                    if response.headers.get("Content-Length") != str(end-offset):
                        raise ValueError("下载大小与发布清单不一致。")
                    start, initial = time.monotonic(), offset
                    read = getattr(response,"read1",response.read)
                    reported = 0
                    with path.open("ab" if offset else "wb") as stream:
                        while offset < end:
                            if self.interrupt.is_set() or self.stop.is_set():
                                raise Interrupted
                            data = read(min(256*1024 if reported else 16*1024,end-offset))
                            if not data:
                                raise ConnectionError
                            stream.write(data)
                            offset += len(data)
                            now = time.monotonic()
                            if not reported or now-reported>=.12 or offset==end:
                                rate = int((offset-initial)/max(.05,now-start))
                                self._progress("download","正在下载"+label+"…",prior+offset,total,rate)
                                reported = now
            except HTTPError as error:
                error.close()
                reset = retry_time(error.headers)
                delay = max(1, reset-int(time.time()))
                if (error.code != 429 or not reset or delay > 90 or time.monotonic()+delay > deadline
                        or (error.headers or {}).get("X-ExCatalog-Limit") in ("daily","monthly")):
                    raise
                for remaining in range(max(1,delay),0,-1):
                    self._progress("waiting", f"服务器繁忙，{remaining} 秒后重试。",prior+offset,total)
                    if self.interrupt.wait(1):
                        raise Interrupted
            except (OSError, HTTPException) as error:
                if getattr(error,"errno",None)==errno.ENOSPC:
                    raise ValueError("磁盘空间不足，已保留下载进度，腾出空间后请重试。") from None
                offset = path.stat().st_size if path.exists() else 0
                failures += 1
                if failures > 2:
                    raise
                self._progress("waiting","连接中断，稍后从断点重试。",prior+offset,total)
                self.interrupt.wait(2)
        self._progress("verify","正在校验同步包…",prior+offset,total)
        if offset != size or digest(path) != sha:
            path.unlink(missing_ok=True)
            raise ValueError("同步包 SHA256 校验失败，已丢弃损坏的文件。")

    def _catalog_plan(self, feed, start, cache, path):
        route, reason, alternative = _route(feed,start,cache)
        full = feed["full"]
        remaining = _cost(route,cache)[0]
        # A small incremental download is faster than scanning a large local catalog.
        if (not start or not remaining or not sync_blocks.valid(feed)
                or reason=="delta" and remaining < min(4*1024**2, full["bytes"]//3)):
            return route, reason, alternative

        def progress(done):
            self._progress("checking", f"正在核对本地 N 站目录分块… 已检查 {done:,} 条",done,full["records"])

        progress(0)
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
            db.execute("BEGIN")
            parts = sync_blocks.compare(db,feed["blocks"],progress)
        if _cost(parts,cache) < _cost(route,cache):
            return parts, "blocks", None
        return route, reason, alternative

    def _run(self, action):
        files = []
        committed = False
        try:
            config = self.config
            self.state.update(cache_fallback=False)
            self.pending_endpoint = None
            url, key = self._resolve(config, action)
            source = hashlib.sha256(key.encode()).hexdigest()
            previous = self.cursor
            same = previous.get("source") == source
            version = previous.get("version",0) if same else 0
            if config["failures"] and not previous.get("failures"):
                version = 0
            with self._open(url+"/manifest") as response:
                info = verify(json.loads(response.read(256*1024)),key)
            folder = self.store().path.parent
            cache = folder/"sync-cache"
            packages = []
            ex = blocks = None
            if config["ex_enabled"]:
                part, why, alternative = _route(info,version,cache)
                if not version and previous.get("version"):
                    why = "failures" if same else "source"
                ex = _describe(info,version,part,cache,why,alternative)
                packages.extend(dict(m,channel="ex") for m in part)
            components = info.get("channels",{})
            states = self.extra
            planned = {}
            n_path = self.index.path if self.index else self.store().path.with_name("nh-catalog.sqlite3")
            n_cursor = {}
            if config["nh_enabled"] and n_path.exists():
                with closing(sqlite3.connect(n_path.as_uri()+"?mode=ro",uri=True)) as db:
                    row = db.execute("SELECT value FROM nh_state WHERE key='subscription'").fetchone()
                    if row:
                        n_cursor = json.loads(row[0])
            missing = config["nh_enabled"] and not {"nh_catalog","nh_counts","nh_matches"}.issubset(components)
            if missing and not config["ex_enabled"]:
                raise ValueError("该订阅尚未提供 N 站目录和收藏数。")
            for name in sync_channels.LABELS:
                native = name.startswith("nh_")
                if name not in components or (native and (missing or not config["nh_enabled"])) or (not native and not config["ex_enabled"]):
                    continue
                state = states.get(name,{})
                start = state.get("version",0) if state.get("source")==source else 0
                reset = native and (state != n_cursor.get(name) or name=="nh_catalog" and self.repair_catalog)
                if reset:
                    start = 0
                feed = components[name]
                if name=="nh_catalog":
                    part, why, alternative = self._catalog_plan(feed,start,cache,n_path)
                    if why == "blocks":
                        blocks = feed["blocks"]
                else:
                    part, why, alternative = _route(feed,start,cache)
                if not start and state.get("version"):
                    why = "reset" if reset else "source"
                planned[name] = _describe(feed,start,part,cache,why,alternative)
                packages.extend(dict(m,channel=name) for m in part)
            warning = " 该订阅尚未提供 N 站数据，本次仅检查 E/EX。" if missing else ""
            # Trust a new location only after it serves a correctly signed manifest.
            if self.pending_endpoint:
                self._progress("checking", "已验证官方订阅清单。")
                with self.gate, self.store().connection() as db:
                    if {**self.default,**setting(db, "config", {})} != config:
                        raise ValueError("订阅已变化，请重新检查。")
                    official = dict(endpoint=self.pending_endpoint, time=int(time.time()))
                    save(db, "official", official)
                self.cached = official
            downloads = list(_downloads(packages))
            total = sum(p["bytes"] for p in downloads)
            protected = {m["sha256"] for feed in (info,*components.values())
                         for m in sync_channels.packages_for_feed(feed)}
            cleaned, errors = expire_cache(cache, protected)
            space = space_plan(folder,packages)
            self.future_cached = total-space["remaining"]
            routes = [*planned.values(), *([ex] if ex else [])]
            modes = {p["mode"] for p in routes if p["mode"]!="current"}
            mode = "mixed" if len(modes)>1 else next(iter(modes),"current")
            savings = sum(p["saved"] for p in routes)
            with self.lock:
                self.state.update(cleaned=cleaned,clean_errors=errors,cache_bytes=self.future_cached)
                self.state["remote"] = dict(**info["full"], size=total, space=space, notice=info["notice"]+warning,
                    channels=planned, ex=ex, download_mode=mode, saved=savings, nh_missing=missing, delta=mode=="delta",
                    latest_time=max((p["time"] for p in routes),default=info["full"]["time"]))
            if not packages and not blocks:
                self._progress("current","已是最新版本。"+warning)
                return
            if action == "check" or action == "auto" and not config["automatic"]:
                self._progress("ready", "本地分块与服务器一致，确认同步后更新版本记录。" if not packages else
                               "发现新数据，等待确认下载。" if space["enough"] else
                               "发现新数据，磁盘空间不足。腾出空间后请重新检查。")
                return
            require_space(space)
            cache.mkdir(exist_ok=True)
            received = 0
            for number,meta in enumerate(downloads, 1):
                self.state.update(part=number,parts=len(downloads))
                path = cache/(meta["sha256"]+".part")
                files.append((path,meta))
                self._fetch(url,meta,path,received,total)
                received += meta["bytes"]
            self._progress("merge","正在复核可用磁盘空间…")
            space = space_plan(folder,packages)
            with self.lock:
                self.state["remote"]["space"] = space
            require_space(space)
            self._progress("merge","正在准备合并…")
            paths = {m["sha256"]:path for path,m in files}
            standard = [(paths[m["sha256"]],m) for m in packages if m["channel"]=="ex"]
            extra = [(paths[m["sha256"]],m) for m in packages if m["channel"]!="ex"]
            n_changed = bool(blocks) or any(m["channel"].startswith("nh_") for _,m in extra)
            result = previous
            summary = dict(ex_added=0,ex_updated=0,added=0,updated=0,repaired=0,withdrawn=0,counts=0,history=0,
                           mode=mode, size=total, saved=savings)
            updated = dict(states)
            with self.gate, (self.index.pause_searches() if self.index else nullcontext()):
                self._progress("merge","正在检查本地资料…")
                if n_changed and self.index:
                    with self.index.lock:
                        if self.index.collecting or self.index.state["busy"] or self.index.verifying or self.index.indexing:
                            raise ValueError("N 站资料正在更新，请稍后继续同步。")
                        if n_path.exists() and not self.index.info["available"]:
                            raise ValueError("N 站目录不可用，请先检查或恢复目录。")
                        self.index.syncing = True
                created = n_changed and not n_path.exists()
                try:
                    with self.store().connection() as db:
                        db.execute("PRAGMA cache_size=-32768")
                        if n_changed:
                            sync_channels.attach(db,n_path)
                            db.execute("PRAGMA nh.cache_size=-49152")
                        if ({**self.default, **setting(db,"config",{})} != config or
                                setting(db,"extra",{}) != states):
                            raise ValueError("订阅已变化，请重新检查。")
                        if standard:
                            result = apply_packs(db,standard,source,previous,config["failures"],
                                lambda n,size:self._progress("merge","正在合并 E/EX 收藏数…",n,size))
                            summary.update(ex_added=result["added"], ex_updated=result["updated"])
                        else:
                            db.execute("BEGIN IMMEDIATE")
                        if n_changed:
                            check = db.execute("SELECT value FROM nh.nh_state WHERE key='subscription'").fetchone()
                            if (json.loads(check[0]) if check else {}) != n_cursor:
                                raise ValueError("N 站同步版本已变化，请重新检查。")
                        if extra or blocks:
                            versions = {}
                            sync_channels.apply(db,extra,versions,lambda name,n,size:
                                self._progress("merge","正在合并"+sync_channels.LABELS[name]+"…",n,size),summary,
                                blocks=blocks)
                            for name, revision in versions.items():
                                updated[name] = dict(source=source,version=revision,time=int(time.time()))
                                if name.startswith("nh_"):
                                    n_cursor[name] = updated[name]
                            save(db,"extra",updated)
                            if n_changed:
                                db.execute("INSERT OR REPLACE INTO nh.nh_state VALUES('subscription',?)",
                                           (json.dumps(n_cursor),))
                        summary["time"] = int(time.time())
                        save(db, "summary", summary)
                        self._progress("committing","正在提交资料库…")
                    committed = True
                finally:
                    if created and not committed:
                        n_path.unlink(missing_ok=True)
                    if n_changed and self.index:
                        with self.index.lock:
                            self.index.syncing = False
                            if committed:
                                self.index.refresh()
                                self.index.on_change()
            with self.lock:
                self.cursor, self.extra = result, updated
                if "nh_catalog" in planned:
                    self.repair_catalog = False
                self.state["remote"]["size"] = 0
                for part in routes:
                    part["size"] = 0
                    part["mode"] = "current"
                self.state.update(phase="done",message="同步成功。"+warning,done=1,total=1,summary=summary,
                                  cache_bytes=0,component="")
        except sync_channels.MissingBase as error:
            self.repair_catalog = True
            self.state.update(phase="error",message=str(error)+" 本地资料未更改。")
        except Interrupted:
            with self.lock:
                self.state.update(phase="cancelled" if self.cancel else "paused",
                                  message="已取消，未合并。" if self.cancel else "已暂停，下载进度已保留。")
        except HTTPError as error:
            error.close()
            if self.interrupt.is_set() or self.stop.is_set():
                self.state.update(phase="cancelled" if self.cancel else "paused",
                                  message="已取消，未合并。" if self.cancel else "已暂停，下载进度已保留。")
                return
            at = retry_time(error.headers) if error.code == 429 else 0
            reason = (error.headers or {}).get("X-ExCatalog-Limit")
            msg = {403:"公共下载已关闭。",404:"暂无可用版本，请稍后重新检查。",
                   429:{"monthly":"已达服务器月度下载限额。","daily":"已达今日下载限额。",
                        "checks":"已达清单检查限额。"}.get(reason,"服务器繁忙或已达下载限额。"),
                   503:"公共下载暂不可用。"}.get(error.code,"下载服务返回错误。")
            if not at and error.code == 429:
                msg += " 服务端未提供有效的恢复时间，请稍后手动重试。"
            if self.state.get("cache_bytes"):
                msg += " 已保留下载进度，可继续同步。"
            with self.lock:
                self.state.update(phase="error",message=msg,retry_at=at,speed=0)
                if at and (action=="now" or action=="auto" and config["automatic"]):
                    self.deferred = dict(at=at,reason=msg,component=self.state["component"],
                                         cached=self.state["cache_bytes"],done=self.state["done"],
                                         progress={k:self.state[k] for k in ("component_size","component_done","part","parts")},
                                         total=self.state["total"],files=[m["sha256"] for _,m in files])
                    self.state["resumable"] = True
                    if config["resume_quota"] and not self.interrupt.is_set():
                        try:
                            self._save_deferred(self.deferred)
                            self._show_deferred()
                        except (OSError, sqlite3.Error):
                            self.state["message"] += " 自动续传预约未保存，请手动重试。"
        except Exception as error:
            if committed:
                with self.lock:
                    self.cursor, self.extra = result, updated
                    self.state.update(phase="done", summary=summary, remote=None, done=1, total=1,
                                      message="资料已保存，但刷新目录未完成。请重新打开客户端核对搜索结果。")
                return
            message = str(error) if type(error) is ValueError else "连接或资料写入失败，请检查网络、磁盘空间和订阅地址。"
            self.state.update(phase="error",message=message+" 本地资料未更改。")
        finally:
            settled = self.state["phase"] in ("done","cancelled")
            if settled:
                for path,_ in files:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        self.state["clean_errors"] += 1
            with self.lock:
                if settled:
                    self.state.update(cache_bytes=0,component="")
                elif files and self.state["phase"] in ("paused","error"):
                    # The final read can have been written between two progress reports.
                    try:
                        sizes = [path.stat().st_size if path.is_file() else 0 for path,_ in files]
                        self.state.update(cache_bytes=sum(sizes)+self.future_cached,component_done=sizes[-1])
                        if self.state["phase"]=="paused":
                            self.state.update(done=sum(sizes),total=self.state["remote"]["size"])
                    except OSError:
                        self.state["message"] += " 缓存大小暂无法确认。"
                self.state["running"] = False

    def close(self):
        self.stop.set()
        self.interrupt.set()
        if self.thread:
            self.thread.join(timeout=22)
