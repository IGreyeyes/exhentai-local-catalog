"""Private publication controller. Only the separate download listener is proxied."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import threading
import time

from sync_pack import canonical, public_rows, read_pack, write_pack, differences, digest
from sync_distribution import Distribution
import sync_channels

ZONE = timezone(timedelta(hours=8))
DEFAULTS = dict(enabled=False, automatic=True, at="04:00", mbps=3, speed=250, slots=4,
                per_ip=1, daily=100, budget=300, warn=240, checks=5, notice="",
                share_nh=False, share_history=False)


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
        self.retry_at = 0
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
        config = {"share_nh":False,"share_history":False,**config}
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
            self._save(config=config)
            return self.status()

    def status(self):
        with self.lock:
            return dict(config=self.data["config"],history=self.data["history"],
                        channels={k:v["full"] for k,v in sync_channels.streams(self.data).items()},
                        message=self.message,running=self.running,processed=self.processed,
                        public_key=bytes(self.key.verify_key).hex(),preview=self.preview,
                        usage=self.downloads.usage())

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
                due = max(int(scheduled.timestamp()), int(now.timestamp()+max(0, self.retry_at-time.monotonic())))
            last = max([p["time"] for p in self.data["history"]]
                       + [c["full"]["time"] for c in self.data.get("channels", {}).values()], default=None)
            pending = None
            if self.preview is not None:
                pending = {"E/EX 读数": self.preview["records"]}
                pending.update({sync_channels.LABELS[k]: v["records"] for k,v in self.preview["channels"].items()})
            return dict(available=True, enabled=config["enabled"], automatic=config["automatic"],
                        at=config["at"], next_at=due, last=last, pending=pending, preview_at=self.preview_at,
                        operation=self.operation, running=self.running, message=self.message, processed=self.processed)

    def manifest(self):
        with self.lock:
            data = self.data
            if not data["history"]:
                return None
            info = dict(format=1,full=data["history"][0],deltas=data["deltas"],notice=data["config"]["notice"])
            if streams := sync_channels.streams(data):
                info["channels"] = streams
            return canonical(dict(manifest=info,signature=self.key.sign(canonical(info)).signature.hex()))

    def _schedule(self):
        while not self.stop.wait(30):
            now = datetime.now(ZONE)
            with self.lock:
                config = self.data["config"]
                if (config["automatic"] and not self.running and not self.busy() and time.monotonic() >= self.retry_at
                        and now.strftime("%H:%M") >= config["at"] and self.data["last_auto"] != str(now.date())):
                    self.start("auto")

    def start(self, mode, version=None):
        with self.lock:
            if self.running or self.busy() or self.stop.is_set():
                raise ValueError("正在发布或维护中，请稍后重试。")
            self.preview = None
            self.preview_at = None
            self.operation = mode
            self.running, self.processed, self.message = True, 0, "正在整理同步包…"
            self.worker = threading.Thread(target=self._work,args=(mode,version),daemon=True)
            self.worker.start()
            return self.status()

    def _work(self, mode, version):
        try:
            result = self._publish(mode,version)
        except Exception as error:
            self.retry_at = time.monotonic()+1800
            action = "待发布统计未完成" if mode == "preview" else "发布未完成"
            reason = str(error) if type(error) is ValueError else "请检查资料库、磁盘空间和发布目录权限。"
            result = action + "。" + reason
            # A failed snapshot can leave the already-built E/EX package here.
            for name in ("full.tmp", "delta.tmp"):
                try:
                    (self.root/name).unlink(missing_ok=True)
                except OSError:
                    result += "未能清理临时包，请检查发布目录权限。"
                    break
        finally:
            with self.lock:
                if self.preview is not None:
                    self.preview_at = int(time.time())
                self.message = result
                self.running = False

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
                return "已刷新待发布统计。"
            with self.lock:
                self._save(**changes)
                self._clean()
            if extra:
                return "已发布更新：" + "、".join(sync_channels.LABELS[name] for name in extra) + "。"
            return "没有数据变化，未生成新版本。"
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
            return "已刷新待发布统计。"
        with self.lock:
            if old:
                patch_path.replace(self.root/patch["sha256"])
            full_path.replace(self.root/full["sha256"])
            if mode == "rollback":
                changes["config"] = dict(self.data["config"],automatic=False)
            history = [full,*history][:7]
            self._save(history=history,deltas=deltas,**changes)
            self.preview = None
            self._clean()
        return f"已发布第 {new} 版。" + ("已暂停自动发布，请核对原资料库。" if mode=="rollback" else "")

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
