"""Private publication controller. Only the separate download listener is proxied."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time

from sync_pack import verify, canonical, public_rows, read_pack, write_pack, differences, digest
from sync_distribution import Distribution
import sync_blocks
import sync_channels

ZONE = timezone(timedelta(hours=8))
DEFAULTS = dict(enabled=False, automatic=True, at="04:00", mbps=3, speed=250, slots=4,
                per_ip=1, daily=100, budget=300, warn=240, checks=5, notice="",
                share_nh=False, share_history=False, notify_release=False, stale_hours=48)
INDEX_WAIT = 15 * 60
RETRY_INTERVAL = 30 * 60


def configured_publisher(root, store, busy, cross=None):
    port = os.environ.get("EXCATALOG_PUBLISH_PORT")
    if not port:
        return None
    from nacl.signing import SigningKey
    credential = Path(os.environ["CREDENTIALS_DIRECTORY"])/"sync.ed25519"
    return Publisher(root/"data"/"publication",store,SigningKey(credential.read_bytes()),
                     int(port),busy,cross=cross)


class Publisher:
    def __init__(self, root, store, key, port=0, busy=lambda:False, *, cross=None):
        self.root, self.store, self.key, self.busy = root,store,key,busy
        self.cross = cross
        root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.file = root/"publication.json"
        self.data = json.loads(self.file.read_bytes()) if self.file.exists() else dict(
            config=DEFAULTS.copy(), history=[], deltas=[], last_auto="")
        self.data["config"] = {**DEFAULTS,**self.data["config"]}
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.running, self.message, self.processed = False, "尚未操作。", 0
        self.worker = None
        self.data.setdefault("runs", [])
        self.data.setdefault("once_at", 0)
        self.data.setdefault("auto_retry", 0)
        self.data.setdefault("since", int(time.time()))
        self.notice = None
        self.webhook_ready = lambda: False
        self.schedule_message = ""
        self.preview = None
        self.preview_at = None
        self.operation = ""
        self.downloads = Distribution(self,port)
        threading.Thread(target=self._schedule,daemon=True).start()

    def _save(self, **changes):
        data = {**self.data, **changes}
        temp = self.file.with_suffix(".tmp")
        temp.write_bytes(canonical(data))
        temp.replace(self.file)
        self.data = data

    def configure(self, config):
        config = {"share_nh":False,"share_history":False,"notify_release":False,"stale_hours":48,**config}
        if config["notify_release"] and not self.webhook_ready():
            raise ValueError("请先在服务端配置 HTTPS 通知地址，设置未保存。")
        if set(config) != set(DEFAULTS) or any(type(config[k]) != type(v) for k,v in DEFAULTS.items()):
            raise ValueError("发布设置字段不正确。")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",config["at"]) or len(config["notice"]) > 500:
            raise ValueError("请检查发布时间和公告长度。")
        if (any(not 1 <= value <= 100000 for value in config.values() if type(value)==int)
                or config["warn"] > config["budget"] or config["per_ip"] > config["slots"]):
            raise ValueError("限制须为正整数，预警和单 IP 并发不能超过对应总量。")
        with self.lock:
            if self.running:
                raise ValueError("发布任务正在进行，请完成后再修改设置。")
            if config["enabled"] and not self.data["history"]:
                raise ValueError("请先完成首次发布，再开启公共下载。")
            reset = any(config[k] != self.data["config"][k] for k in ("automatic", "at"))
            self._save(config=config, auto_retry=0 if reset else self.data["auto_retry"])
            if reset:
                self.schedule_message = ""
            return self.status()

    def status(self):
        with self.lock:
            return dict(config=self.data["config"],history=self.data["history"],
                        channels={k:v["full"] for k,v in sync_channels.streams(self.data).items()},
                        message=self.message,running=self.running,processed=self.processed,
                        public_key=bytes(self.key.verify_key).hex(),preview=self.preview,
                        usage=self.downloads.usage(), runs=self.data["runs"], once_at=self.data["once_at"],
                        auto_retry=self.data["auto_retry"], schedule_message=self.schedule_message,
                        webhook_ready=self.webhook_ready(), operation=self.operation)

    def monitor_status(self):
        """A small snapshot with no signing material, private paths or download addresses."""
        with self.lock:
            now = datetime.now(ZONE)
            config = self.data["config"]
            due = None
            if config["automatic"]:
                hour, minute = map(int, config["at"].split(":"))
                scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if self.data["last_auto"] == str(now.date()):
                    scheduled += timedelta(days=1)
                due = max(self.data["auto_retry"] or int(scheduled.timestamp()), int(now.timestamp()))
            last = max([p["time"] for p in self.data["history"]]
                       + [c["full"]["time"] for c in self.data.get("channels", {}).values()], default=None)
            pending = None
            if self.preview is not None:
                pending = {"E/EX 读数": self.preview["records"]}
                pending.update({sync_channels.LABELS[k]: v["records"] for k,v in self.preview["channels"].items()})
            return dict(available=True, enabled=config["enabled"], automatic=config["automatic"],
                        at=config["at"], next_at=due, once_at=self.data["once_at"], last=last, pending=pending, preview_at=self.preview_at,
                        operation=self.operation, running=self.running, message=self.message, processed=self.processed)

    def manifest(self):
        with self.lock:
            return self._manifest(self.data)

    def _manifest(self, data):
        if not data["history"]:
            return None
        info = dict(format=1,full=data["history"][0],deltas=data["deltas"],notice=data["config"]["notice"])
        if streams := sync_channels.streams(data):
            info["channels"] = streams
        return canonical(dict(manifest=info,signature=self.key.sign(canonical(info)).signature.hex()))

    def schedule_once(self, when):
        """The browser sends a Beijing wall time or a relative delay in minutes."""
        with self.lock:
            if self.running or self.stop.is_set():
                raise ValueError("发布操作正在进行或服务正在停止，请稍后重试。")
            now = int(time.time())
            if when is None:
                due = 0
            elif type(when) is int and when in (5, 30):
                due = now + when * 60
            elif isinstance(when, str):
                try:
                    due = int(datetime.strptime(when, "%Y-%m-%dT%H:%M").replace(tzinfo=ZONE).timestamp())
                except (ValueError, OverflowError, OSError):
                    raise ValueError("请填写有效的北京时间。") from None
                if due <= now:
                    raise ValueError("单次发布时间必须晚于当前时间。")
            else:
                raise ValueError("请指定单次发布时间。")
            self._save(once_at=due)
            self.schedule_message = ""
            return self.status()

    def _notify(self, event):
        if self.notice:
            self.notice(event, self.data["config"]["notify_release"])

    def _schedule(self):
        while not self.stop.wait(5):
            try:
                self.tick()
            except (OSError, ValueError, sqlite3.Error):
                self.schedule_message = "计划状态暂时无法保存，请检查发布目录权限和磁盘空间。"

    def tick(self):
        now = datetime.now(ZONE)
        stamp = int(now.timestamp())
        with self.lock:
            if self.stop.is_set() or self.running:
                return
            data = self.data
            config = data["config"]
            last = max([p["time"] for p in data["history"]] +
                       [p["full"]["time"] for p in sync_channels.streams(data).values()], default=data["since"])
            if (config["automatic"] and stamp-last >= config["stale_hours"]*3600
                    and stamp-data.get("stale_notice", 0) >= 86400):
                self._save(stale_notice=stamp)
                self._notify(f"已超过 {config['stale_hours']} 小时未生成新发布包，请核对计划和待发布量。")
            once = 0 < data["once_at"] <= stamp
            daily = (config["automatic"] and data["last_auto"] != str(now.date()) and
                     (stamp >= data["auto_retry"] if data["auto_retry"] else now.strftime("%H:%M") >= config["at"]))
            if not (once or daily):
                return
            if self.busy():
                self.schedule_message = "已到发布时间，等待资料库维护结束。"
                return
            self.schedule_message = ""
            self.start("once" if once else "auto")

    def start(self, mode, version=None):
        with self.lock:
            if mode not in ("preview","publish","auto","once","rollback"):
                raise ValueError("发布操作不正确。")
            if self.running or self.busy() or self.stop.is_set():
                raise ValueError("正在发布或维护中，请稍后重试。")
            self.preview = None
            self.preview_at = None
            self.operation = mode
            self.running, self.processed, self.message = True, 0, "正在检查发布条件…"
            self.worker = threading.Thread(target=self._work,args=(mode,version),daemon=True)
            self.worker.start()
            return self.status()

    def wait_for_index(self):
        cross = self.cross
        if not cross or not cross.index.info.get("total"):
            raise ValueError("未找到可发布的 N 站目录，请检查目录和跨站索引。")
        deadline = time.monotonic() + INDEX_WAIT
        while cross.state["busy"] or cross.requested or cross.index.state["busy"]:
            self._progress(0)
            self.message = "正在等待跨站索引和 N 站目录就绪…"
            if time.monotonic() >= deadline:
                raise ValueError("等待跨站索引超时，原版本保留，请检查索引更新状态。")
            # The ordinary service tick is suspended while the publisher runs.
            cross.tick()
            self.stop.wait(0.25)
        if not cross.state["ready"] or not cross.path.is_file():
            raise ValueError("跨站索引尚未就绪，请检查并更新索引。")

    def _preflight(self, mode):
        self._progress(0)
        store = self.store()
        margin = 100*1024**2 + sum(p["bytes"] for p in self.data["history"][:1])
        margin += sum(p["full"]["bytes"] for p in sync_channels.streams(self.data).values())
        if mode not in ("rollback", "preview") and self.data["config"]["share_nh"]:
            margin += 3 * self.data.get("channels", {}).get("nh_catalog", {}).get("full", {}).get("bytes", 0)
        if shutil.disk_usage(self.root).free < margin:
            raise ValueError("发布目录磁盘空间不足，请为同步包和临时文件预留足够空间。")
        if mode != "rollback":
            if not store.path.is_file():
                raise ValueError("收藏资料库不存在，原版本保留。")
            with store.connection() as db:
                db.execute("SELECT gid FROM favorites LIMIT 1").fetchone()
                db.execute("SELECT gid FROM collection_failures LIMIT 1").fetchone()
            if self.data["config"]["share_nh"]:
                self.wait_for_index()

    def _verify(self, candidate):
        self.message = "正在复核签名、文件摘要和增量版本…"
        raw = self._manifest(candidate)
        if len(raw) > 256 * 1024:
            raise ValueError("发布清单超出客户端读取上限，原版本保留。")
        envelope = json.loads(raw)
        info = verify(envelope, bytes(self.key.verify_key).hex())
        seen = set()
        for feed in (info, *info.get("channels", {}).values()):
            expected = feed["full"]["version"]
            for delta in reversed(feed["deltas"]):
                if delta["version"] != expected or delta["base"] != expected-1:
                    raise ValueError("增量版本不连续，原版本保留。")
                if len(list(sync_channels.alternatives(delta))) != 1+("compact" in delta)+("fields" in delta):
                    raise ValueError("精简包版本与标准增量不一致，原版本保留。")
                expected -= 1
            if any(not sync_channels.valid_jump(feed, m) for m in feed.get("jumps", ())):
                raise ValueError("跨版本合并包与目录版本不一致，原版本保留。")
            if "blocks" in feed and not sync_blocks.valid(feed):
                raise ValueError("目录分块信息不完整，原版本保留。")
            for meta in sync_channels.packages_for_feed(feed):
                self._progress(0)
                path = self.root/meta["sha256"]
                if not path.is_file() or path.stat().st_size != meta["bytes"] or (
                        path.name not in seen and digest(path) != path.name):
                    raise ValueError("发布文件大小或摘要校验失败，原版本保留。")
                seen.add(path.name)

    def _record(self, mode, started, result, ok, changes):
        parts = {}
        if ok:
            for name, new in [("ex", changes), *changes.get("channels", {}).items()]:
                if name == "ex":
                    if "history" not in new:
                        continue
                    full = new["history"][0]
                else:
                    if new == self.data.get("channels", {}).get(name):
                        continue
                    full = new["full"]
                patch = new["deltas"][-1] if new["deltas"] else None
                unchanged = full == self.data.get("channels", {}).get(name, {}).get("full")
                parts[name] = dict(records=0 if unchanged else (patch or full)["records"], bytes=full["bytes"],
                                   delta_bytes=patch["bytes"] if patch else 0,
                                   compact_bytes=patch.get("compact",{}).get("bytes",0) if patch else 0,
                                   fields_bytes=patch.get("fields",{}).get("bytes",0) if patch else 0,
                                   blocks=len(new.get("blocks",{}).get("ranges",[])),
                                   jumps=sum(j["version"]==full["version"] for j in new.get("jumps",[])))
        now = int(time.time())
        run = dict(mode=mode, time=now, seconds=round(time.monotonic()-started, 2), ok=ok,
                   message=result, parts=parts, records=sum(p["records"] for p in parts.values()),
                   bytes=sum(p["bytes"] for p in parts.values()), delta_bytes=sum(p["delta_bytes"] for p in parts.values()))
        if mode == "once" or ok and mode == "rollback":
            changes["once_at"] = 0
        if ok and mode == "rollback":
            changes.update(config=dict(self.data["config"],automatic=False), auto_retry=0)
        if mode == "auto":
            changes["auto_retry"] = 0 if ok else now + RETRY_INTERVAL
        if parts:
            changes["stale_notice"] = 0
        self._save(runs=[run, *self.data["runs"]][:50], **changes)

    def _work(self, mode, version):
        started = time.monotonic()
        ok = False
        try:
            self._preflight(mode)
            result, changes = self._publish(mode,version)
            if mode != "preview":
                # Check the staged files before atomically exposing the signed manifest.
                self._verify({**self.data, **changes})
                with self.lock:
                    self._record(mode, started, result, True, changes)
            ok = True
        except Exception as error:
            action = "待发布统计未完成" if mode == "preview" else "发布未完成"
            reason = str(error) if type(error) is ValueError else "请检查资料库、磁盘空间和发布目录权限。"
            result = action + "。" + reason
            if mode != "preview":
                with self.lock:
                    try:
                        self._record(mode, started, result, False, {})
                    except OSError:
                        result += "未能保存发布记录。"
                        if mode == "auto":
                            self.data["auto_retry"] = int(time.time()) + RETRY_INTERVAL
                        if mode == "once":
                            self.data["once_at"] = 0
        finally:
            try:
                for name in ("full.tmp", "delta.tmp"):
                    (self.root/name).unlink(missing_ok=True)
                if mode != "preview":
                    self._clean()
            except OSError:
                result += "未能清理临时包，请检查发布目录权限。"
            with self.lock:
                if self.preview is not None:
                    self.preview_at = int(time.time())
                self.message = result
                self.running = False
            if mode != "preview":
                self._notify(("发布成功" if self.data["runs"][0]["parts"] else "发布检查成功，无数据变化")
                             if ok else "发布失败，请检查发布记录。")

    def _progress(self,n):
        if self.stop.is_set() or self.busy():
            raise ValueError("正在停止或维护，原版本保留。")
        self.processed = n

    def _publish(self, mode, version):
        history = self.data["history"]
        changes = dict(last_auto=str(datetime.now(ZONE).date())) if mode=="auto" else {}
        old = history[0] if history else None
        full_path, patch_path = self.root/"full.tmp", self.root/"delta.tmp"
        if mode=="rollback":
            match = next((x for x in history[1:] if x["version"] == version),None)
            if not match or digest(self.root/match["sha256"]) != match["sha256"]:
                raise ValueError("历史版本不可用或校验失败。")
            full = write_pack(full_path,read_pack(self.root/match["sha256"]),self._progress)
        else:
            with self.store().connection() as db:
                db.execute("BEGIN")
                full = write_pack(full_path,public_rows(db),self._progress)
        extra = {}
        if mode != "rollback":
            changes["channels"], extra = sync_channels.publish(self,mode=="preview")
        if old and full["sha256"] == old["sha256"]:
            full_path.unlink()
            if mode == "preview":
                self.preview = dict(records=0,successes=0,failures=0,removed=0,channels=extra)
                return "已刷新待发布统计。", {}
            if extra:
                return "已发布更新：" + "、".join(sync_channels.LABELS[name] for name in extra) + "。", changes
            if changes.get("channels",{}) != self.data.get("channels",{}):
                return "已为现有 N 站目录补发分块和日期包，目录版本不变。", changes
            return "没有数据变化，未生成新版本。", changes
        if not full["records"] and old:
            raise ValueError("资料库为空，已停止发布，原版本保留。")
        new = old["version"]+1 if old else 1
        now = int(time.time())
        full.update(base=0,version=new,time=now,mode=mode,
                    correction=mode=="rollback" or bool(old and old["correction"]))
        deltas = self.data["deltas"]
        if old:
            self._progress(0)
            self.message = "正在比较已发布的数据…"
            previous = self.root/old["sha256"]
            if digest(previous) != old["sha256"]:
                raise ValueError("上一版同步包校验失败。")
            patch = write_pack(patch_path,differences(read_pack(previous),read_pack(full_path)),self._progress)
            patch.update(base=new-1,version=new,correction=mode=="rollback")
            deltas = [*deltas,patch][-30:]
        if mode=="preview":
            self.preview = dict(patch if old else full, channels=extra)
            full_path.unlink()
            patch_path.unlink(missing_ok=True)
            return "已刷新待发布统计。", {}
        with self.lock:
            if old:
                patch_path.replace(self.root/patch["sha256"])
            full_path.replace(self.root/full["sha256"])
            history = [full,*history][:7]
            changes.update(history=history, deltas=deltas)
        return f"已发布第 {new} 版。" + ("已暂停自动发布，请核对原资料库。" if mode=="rollback" else ""), changes

    def _clean(self):
        keep = {m["sha256"] for m in sync_channels.packages(self.data,public=False)}
        for item in self.root.iterdir():
            if re.fullmatch("[a-f0-9]{64}",item.name) and item.name not in keep:
                try:
                    item.unlink()
                except OSError:
                    pass

    def close(self):
        self.stop.set()
        self.downloads.close()
        if self.worker:
            self.worker.join(timeout=10)
