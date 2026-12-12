"""Read-only client. No upload identity or legacy endpoint is used."""
import hashlib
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

DEFAULTS = dict(endpoint="", check=True, automatic=False, failures=True)
OFFICIAL_FILE = "ExCatalog-Subscription.txt"
OFFICIAL_BASE = f"https://github.com/{REPOSITORY}/releases"
OFFICIAL_KEY_HASH = "433853b45b38e16d4cf339b5dc5920730ec5f3838721442f0ce28cc42d0df9e6"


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


def plan(info, version):
    full = info["full"]
    if version == full["version"]:
        return []
    if version > full["version"]:
        raise ValueError("服务器版本低于本地，请等待管理员发布修订版本。")
    if version:
        changes = []
        for delta in info["deltas"]:
            if delta["base"] == version:
                version = delta["version"]
                changes.append(delta)
        if version == full["version"] and sum(d["bytes"] for d in changes) < full["bytes"]:
            return changes
    return [full]


class Subscription:
    def __init__(self, store, gate, busy, network=None, start=True):
        self.store, self.gate, self.busy, self.network = store, gate, busy, network
        self.lock = threading.RLock()
        self.interrupt, self.stop = threading.Event(), threading.Event()
        self.state = dict(running=False, phase="idle", message="", remote=None)
        self.thread = None
        self.default = {**DEFAULTS, "endpoint": os.getenv("EXCATALOG_SUBSCRIPTION", "")}
        self.reload()
        if start:
            self.timer = threading.Thread(target=self._schedule, daemon=True)
            self.timer.start()

    def reload(self):
        with self.store().connection() as db, self.lock:
            self.config = setting(db, "config", self.default)
            self.cursor = setting(db, "cursor", {})
            self.cached = setting(db, "official", {})
            self.state.update(remote=None, message="", phase="idle", cache_fallback=False)
            self.due = time.monotonic() + random.randrange(3, 30)

    def _schedule(self):
        while not self.stop.wait(2):
            with self.lock:
                if time.monotonic() >= self.due and not self.state["running"] and not self.busy():
                    self.due = time.monotonic() + random.randrange(72000, 86400)
                    if self.config["check"] and self.state["phase"] != "paused":
                        try:
                            self.trigger("auto")
                        except ValueError:
                            self.due = time.monotonic() + 60

    def status(self):
        with self.lock:
            return {**self.state, **self.config, "local":self.cursor,
                    "official":not self.config["endpoint"], "official_cached":bool(self.cached)}

    def configure(self, data):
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
            self.config = data
            self.state.update(remote=None, phase="idle", message="同步设置已保存。", cache_fallback=False)
            self.due = time.monotonic() + random.randrange(72000, 86400)
            return self.status()

    def trigger(self, action):
        with self.lock:
            if action in ("pause", "cancel"):
                if not self.state["running"] or self.state["phase"] == "committing":
                    raise ValueError("操作已经结束或正在提交，请核对同步结果。")
                self.cancel = action == "cancel"
                self.interrupt.set()
                self.state.update(message="正在取消…" if self.cancel else "正在暂停…")
                return self.status()
            if self.state["running"] or self.busy():
                raise ValueError("请先等待同步、采集或资料库维护完成。")
            self.interrupt.clear()
            self.cancel = False
            self.state.update(phase="checking", running=True, message="正在检查更新…", done=0, total=0, speed=0)
            self.thread = threading.Thread(target=self._run, args=(action,), daemon=True)
            self.thread.start()
            return self.status()

    def _progress(self, phase, message, done=0, total=0, speed=0):
        with self.lock:
            if self.interrupt.is_set() or self.stop.is_set():
                raise Interrupted
            if self.busy():
                raise ValueError("资料库正在采集或维护，请结束后继续同步。")
            self.state.update(phase=phase, message=message, done=done, total=total, speed=speed)

    def _open(self, url, offset=0):
        proxy = self.network.handler() if self.network else ProxyHandler({})
        headers = {"Range":f"bytes={offset}-"} if offset else {}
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
        offset = path.stat().st_size if path.exists() else 0
        if offset > size:
            path.unlink()
            offset = 0
        deadline = time.monotonic()+300
        failures = 0
        while offset < size:
            try:
                self._progress("download","正在下载", prior+offset,total)
                with self._open(url+"/packs/"+sha,offset) as response:
                    if response.status == 200:
                        offset = 0
                    elif response.status != 206 or response.headers.get("Content-Range") != f"bytes {offset}-{size-1}/{size}":
                        raise ValueError("服务器返回的断点位置不正确。")
                    if response.headers.get("Content-Length") != str(size-offset):
                        raise ValueError("下载大小与发布清单不一致。")
                    start, initial = time.monotonic(), offset
                    with path.open("ab" if offset else "wb") as stream:
                        while offset < size:
                            data = response.read(min(16384, size-offset))
                            if not data:
                                raise ConnectionError
                            stream.write(data)
                            offset += len(data)
                            rate = int((offset-initial)/max(.05,time.monotonic()-start))
                            self._progress("download","正在下载",prior+offset,total,rate)
            except HTTPError as error:
                error.close()
                delay = int(error.headers.get("Retry-After","5"))
                if error.code != 429 or delay > 90 or time.monotonic()+delay > deadline:
                    raise
                for remaining in range(max(1,delay),0,-1):
                    self._progress("waiting", f"服务器繁忙，{remaining} 秒后重试。",prior+offset,total)
                    if self.interrupt.wait(1):
                        raise Interrupted
            except (OSError, HTTPException):
                failures += 1
                if failures > 2:
                    raise
                self._progress("waiting","连接中断，稍后从断点重试。",prior+offset,total)
                self.interrupt.wait(2)
        self._progress("verify","正在校验同步包…",prior+offset,total)
        if offset != size or digest(path) != sha:
            path.unlink(missing_ok=True)
            raise ValueError("同步包 SHA256 校验失败，已丢弃损坏的文件。")

    def _run(self, action):
        files = []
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
            packages = plan(info,version)
            # Trust a new location only after it serves a correctly signed manifest.
            if self.pending_endpoint:
                self._progress("checking", "已验证官方订阅清单。")
                with self.gate, self.store().connection() as db:
                    if setting(db, "config", self.default) != config:
                        raise ValueError("订阅已变化，请重新检查。")
                    cache = dict(endpoint=self.pending_endpoint, time=int(time.time()))
                    save(db, "official", cache)
                self.cached = cache
            total = sum(p["bytes"] for p in packages)
            with self.lock:
                self.state["remote"] = dict(**info["full"], size=total, notice=info["notice"],
                                            delta=bool(packages and packages[0]["base"]))
            if not packages:
                self._progress("current","已是最新版本。")
                return
            if action == "check" or action == "auto" and not config["automatic"]:
                self._progress("ready","发现新数据，等待确认下载。")
                return
            cache = self.store().path.parent/"sync-cache"
            cache.mkdir(exist_ok=True)
            received = 0
            for meta in packages:
                if not re.fullmatch("[0-9a-f]{64}",meta["sha256"]) or not 0 < meta["bytes"] <= 256*1024**2:
                    raise ValueError("同步包标识或大小不正确。")
                path = cache/(meta["sha256"]+".part")
                files.append((path,meta))
                self._fetch(url,meta,path,received,total)
                received += meta["bytes"]
            self._progress("merge","正在准备合并…")
            with self.gate, self.store().connection() as db:
                if setting(db, "config",self.default) != config:
                    raise ValueError("订阅已变化，请重新检查。")
                result = apply_packs(db, files, source, previous, config["failures"],
                    lambda n, size:self._progress("merge","正在合并",n,size))
                self._progress("committing","正在提交资料库…")
            with self.lock:
                self.cursor = result
                self.state["remote"]["size"] = 0
                self.state.update(phase="done",message="同步成功。",done=1,total=1)
        except Interrupted:
            with self.lock:
                self.state.update(phase="cancelled" if self.cancel else "paused",
                                  message="已取消，未合并。" if self.cancel else "已暂停，下载进度已保留。")
        except HTTPError as error:
            error.close()
            delay = error.headers.get("Retry-After","")
            msg = {403:"公共下载已关闭。",404:"暂无可用版本，请稍后重新检查。",
                   429:"服务器繁忙或已达下载限额。",503:"公共下载暂不可用。"}.get(error.code,"下载服务返回错误。")
            if delay.isdecimal():
                msg += f" 可在 {delay} 秒后重试。"
            self.state.update(phase="error",message=msg)
        except Exception as error:
            message = str(error) if type(error) is ValueError else "连接或资料写入失败，请检查网络、磁盘空间和订阅地址。"
            self.state.update(phase="error",message=message+" 本地资料未更改。")
        finally:
            if self.state["phase"] in ("done","cancelled"):
                for path,_ in files:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
            with self.lock:
                self.state["running"] = False

    def close(self):
        self.stop.set()
        self.interrupt.set()
        if self.thread:
            self.thread.join(timeout=22)
