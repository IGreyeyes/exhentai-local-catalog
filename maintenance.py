"""Local library maintenance and official Tag dictionary updates."""

from compression import zstd
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time

from initialize_catalog import initialize, RATING_INDEX
import catalog_download
import nh_catalog
from prepare_database import prepare, inspect_database
from favorites import FavoriteStore
from favorite_transfer import MAX_FILE_BYTES, ZIP_SIGNATURE, export_transfer, merge_transfer, preview_transfer
from collector_identity import export_identity, parse_identity, read_identity, validate_collector
from update_translations import check_latest, compare_version, latest_release, local_status, update
from runtime_paths import helper_command, library_root, resource_root

ROOT = library_root()
CATALOG_ZONE = timezone(timedelta(hours=8))
CATALOG_UPDATES = {"catalog-online", "catalog-local"}


def next_catalog_check(now):
    due = now.astimezone(CATALOG_ZONE).replace(hour=14, minute=0, second=0, microsecond=0)
    return int((due if due > now else due + timedelta(days=1)).timestamp())


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+"."+secrets.token_hex(4)+".partial")
    with temporary.open("x",encoding="utf-8") as output:
        json.dump(value,output,ensure_ascii=False,indent=2)
        output.flush()
        os.fsync(output.fileno())
    _rename_file(temporary, path, replace=True)


def _rename_file(source, target, *, replace=False, progress=None):
    # On Windows even a brief status read can block the catalog swap.
    delays = (0.05, 0.1, 0.2, 0.4, 0.8)
    for attempt in range(len(delays) + 1):
        try:
            if replace:
                os.replace(source, target)
            else:
                source.rename(target)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, 32, 33}:
                raise
            if attempt == len(delays):
                if progress:
                    raise ValueError("Windows 无法切换作品目录，请关闭占用目录文件的程序并检查修改权限后重试。") from error
                raise
            if progress:
                progress(f"Windows 暂时无法切换作品目录，正在重试（{attempt+1}/{len(delays)}）…")
            time.sleep(delays[attempt])


def read_json(path, default=None):
    try:return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:return default


def digest_file(path, cancelled=None):
    with Path(path).open("rb") as source:
        if not cancelled:
            return hashlib.file_digest(source,"sha256").hexdigest()
        digest = hashlib.sha256()
        while chunk := source.read(4 * 1024**2):
            if cancelled():
                raise InterruptedError("目录校验已中断。")
            digest.update(chunk)
        return digest.hexdigest()


def contained(path, root):
    path,root = Path(path).resolve(),Path(root).resolve()
    if path==root or not path.is_relative_to(root):
        raise ValueError("维护文件路径超出了项目范围。")
    return path


def sqlite_backup(source, destination, progress=None):
    destination.parent.mkdir(parents=True,exist_ok=True)
    last_report = 0
    def report(status, remaining, total):
        nonlocal last_report
        now = time.monotonic()
        if progress and (remaining == 0 or now-last_report >= 0.5):
            last_report = now
            progress(f"正在一致性备份 {source.name}：{total-remaining:,}/{total:,} 页（{(total-remaining)*100/max(total,1):.0f}%）")
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=30)) as original, closing(sqlite3.connect(destination)) as copied:
        original.backup(copied,pages=2048,sleep=0.05,progress=report)
        if progress:progress("正在检查备份数据库完整性："+source.name)
        if [row[0] for row in copied.execute("PRAGMA quick_check")] != ["ok"]:
            raise ValueError("备份数据库完整性检查失败，未标记为成功。")
        copied.execute("PRAGMA journal_mode=DELETE")


def checkpoint(path):
    with closing(sqlite3.connect(path,timeout=5)) as db:
        status = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if status[0]: raise ValueError("数据库仍有未结束的访问，请稍后应用更新。")
        if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
            raise ValueError("数据库仍被其他程序占用，暂时无法切换目录。")


def finish_backup_directory(temporary, progress):
    """Retry a Windows directory lock without recopying the verified backup."""
    final = temporary.with_name(temporary.name.removesuffix(".partial"))
    delays = (0.2, 0.4, 0.8, 1.6, 2.0)
    for attempt in range(len(delays) + 1):
        try:
            temporary.rename(final)
            return final
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, 32, 33}:
                raise
            if attempt == len(delays):
                raise ValueError("备份文件夹无法完成改名。请检查备份位置的写入和修改权限，关闭可能正在占用备份的程序后重试；未完成备份保留为 .partial，未计为成功备份。") from None
            progress(f"Windows 暂时拒绝备份文件夹改名，正在重试（{attempt+1}/{len(delays)}）…")
            time.sleep(delays[attempt])


def recover_import(catalog_path):
    """Recover an interrupted replacement before opening any catalog connections."""
    catalog_path = Path(catalog_path).resolve()
    restored = recover_restore(catalog_path)
    journal_path = catalog_path.with_name("catalog-swap.json")
    journal = read_json(journal_path)
    if not journal: return restored
    if Path(journal["catalog"]).resolve()!=catalog_path:
        raise ValueError("更新恢复记录与当前目录不一致，请保留文件并检查备份。")
    stage = contained(journal["stage"],catalog_path.parent/".maintenance")
    previous = stage/"previous"
    if journal["state"]!="committed":
        old = previous/"catalog.sqlite3"
        if old.exists():
            if catalog_path.exists():
                catalog_path.rename(stage/("interrupted-"+secrets.token_hex(4)+".sqlite3"))
            old.rename(catalog_path)
            info_path = catalog_path.with_name("catalog_info.json")
            old_info = previous/"catalog_info.json"
            if old_info.exists():
                if info_path.exists():info_path.rename(stage/("interrupted-info-"+secrets.token_hex(4)+".json"))
                old_info.rename(info_path)
            elif not journal["had_info"] and info_path.exists():
                info_path.rename(stage/("interrupted-info-"+secrets.token_hex(4)+".json"))
        elif journal["state"]!="planned":
            if journal.get("backup"):
                raise ValueError("无法自动找到回退目录，请使用更新前的完整备份恢复。")
            raise ValueError("无法自动找到旧版暂存目录，本次没有完整备份；请保留 data/.maintenance 中的资料并重新检查。")
        inspect_database(catalog_path)
    journal_path.unlink()
    return "上次目录切换已恢复。" if journal["state"]!="committed" else "上次目录更新已完成。"


RESTORE_FILES = {"favorites.sqlite3", "catalog.sqlite3", "nh-catalog.sqlite3", "catalog_info.json",
                 "tag-translations.json", "tag-translations-info.json"}


def recover_restore(catalog_path):
    catalog_path = Path(catalog_path).resolve()
    data = catalog_path.parent
    journal_path = data/"restore-swap.json"
    journal = read_json(journal_path)
    if not journal:return None
    stage = contained(journal["stage"],data/".maintenance")
    if journal["state"] != "committed":
        for item in reversed(journal["files"]):
            name = item["name"]
            if name not in RESTORE_FILES:raise ValueError("备份恢复记录包含未知文件，请保留文件并检查。")
            target, old = catalog_path if name=="catalog.sqlite3" else data/name, stage/"previous"/name
            if old.exists() or (not item["had_original"] and not (stage/"incoming"/name).exists()):
                if target.exists():
                    if target.suffix == ".sqlite3":checkpoint(target)
                    target.rename(stage/("interrupted-"+secrets.token_hex(4)+"-"+name))
                if old.exists():old.rename(target)
    journal_path.unlink()
    return "上次备份导入已完成。" if journal["state"] == "committed" else "上次备份导入已回退，原资料已恢复。"


class LibraryMaintenance:
    def __init__(self,catalog_path,project_root,network=None):
        self.network = network
        self.catalog_path = Path(catalog_path).resolve()
        self.root = Path(project_root).resolve()
        contained(self.catalog_path,self.root)
        self.data = self.catalog_path.parent
        settings = read_json(self.data/"maintenance-settings.json",{})
        self.backups = self.backup_directory(settings.get("backup_directory", ""))
        self.staging = self.data/".maintenance"
        self.prepared_file = self.data/"prepared-import.json"
        self.restore_file = self.data/"prepared-restore.json"
        self.translation_check_path = self.data/"tag-translations-check.json"
        self.translation_signature = None
        self.translation_local = {}
        self.translation_check_memory = None
        self.prepared_favorites_file = self.data/"prepared-favorites-import.json"
        self.prepared_favorites_lock = threading.Lock()

    def rating_status(self):
        with closing(sqlite3.connect(self.catalog_path.as_uri()+"?mode=ro",uri=True)) as db:
            present = any(r[1] == "local_active_rating" for r in db.execute("PRAGMA index_list(gallery)"))
            rows = db.execute("SELECT count(*) FROM gallery").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
        # Account for rating, gid, rowid and B-tree overhead. Temporary sort
        # files and the rollback journal may use additional space.
        estimate = 0 if present else max(page_size, rows*24)
        return dict(present=present, total=rows, estimate=estimate, free=shutil.disk_usage(self.data).free)

    def build_rating_index(self, cancel, step):
        step(1, "正在检查目录和可用空间…")
        status = self.rating_status()
        if status["present"]:
            return dict(message="平均评分索引已存在，无需重复建立。", present=True, added=0)
        if status["free"] < status["estimate"]:
            raise ValueError("磁盘剩余空间不足，请释放空间后再试。")
        before = self.catalog_path.stat().st_size
        with closing(sqlite3.connect(self.catalog_path.as_uri()+"?mode=rw",uri=True,timeout=5)) as db:
            db.set_progress_handler(lambda: int(cancel.is_set()),10000)
            try:
                db.execute("BEGIN IMMEDIATE")
                step(2, "正在按评分整理有效作品并建立索引…")
                db.execute("CREATE INDEX local_active_rating ON "+RATING_INDEX)
                step(3, "正在核对索引和目录完整性…")
                db.execute("ANALYZE local_active_rating")
                if db.execute("PRAGMA quick_check(gallery)").fetchone()[0] != "ok":
                    raise ValueError("目录检查未通过，索引未提交。")
                db.execute("""SELECT gid FROM gallery INDEXED BY local_active_rating
                    WHERE removed=0 AND replaced=0 AND expunged=0
                    ORDER BY CAST(rating AS REAL) DESC,gid DESC LIMIT 1""").fetchone()
                step(4, "正在提交已核对的评分索引…")
                db.set_progress_handler(None,0)
                db.commit()
            except sqlite3.Error as error:
                if cancel.is_set() and getattr(error,"sqlite_errorcode",0)==sqlite3.SQLITE_INTERRUPT:
                    raise InterruptedError("已取消补建，原目录和个人资料保留。") from None
                reason = {"SQLITE_FULL":"磁盘空间不足","SQLITE_BUSY":"目录被占用",
                          "SQLITE_READONLY":"目录不可写","SQLITE_LOCKED":"目录被占用"}.get(
                              getattr(error,"sqlite_errorname",""),"请核对目录权限、完整性和剩余空间")
                raise ValueError(f"未能补建平均评分索引，{reason}。") from None
            finally:
                db.set_progress_handler(None,0)
                if db.in_transaction:
                    db.rollback()
        return dict(message="平均评分索引已补建并通过检查，无需重新导入目录。", present=True,
                    added=max(0,self.catalog_path.stat().st_size-before))

    def export_favorites(self):
        return export_transfer(self.data/"favorites.sqlite3")

    def collector_identity(self):
        return self.collector_identity_status()["collector_identity"]

    def collector_identity_status(self):
        path = self.data/"favorites.sqlite3"
        if not path.is_file():
            return {"collector_identity": None, "collector_identity_initialized": False}
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=10)) as db:
            db.execute("BEGIN")
            identity = read_identity(db)
            row = db.execute("SELECT value FROM app_settings WHERE key='collector_identity_initialized'").fetchone()
            return {"collector_identity": identity, "collector_identity_initialized": row[0] == '1' if row else bool(identity["collector_name"])}

    def set_collector_name(self, name, initialize=False):
        return FavoriteStore(self.data/"favorites.sqlite3").set_collector_name(name, initialize=initialize)

    def import_collector_identity(self, identity, expected_id, progress=lambda message: None):
        identity = validate_collector(**identity)
        if self.collector_identity()["collector_id"] != expected_id:
            raise ValueError("当前采集身份已变化，请重新检查身份文件。")
        progress("切换采集身份前正在备份当前资料…")
        backup = self.backup(False, "采集身份切换前自动备份", progress)
        FavoriteStore(self.data/"favorites.sqlite3").set_collector_identity(identity, expected_id)
        self.clear_prepared_favorites()
        return {"identity": identity, "backup": backup, "message": "采集身份已迁移；已有记录的采集者 ID 保留，之后自行采集使用新身份。采集计划保持暂停。"}

    def stage_favorites(self, raw):
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_FILE_BYTES:
            raise ValueError("请选择非空且不超过 128 MiB 的收藏数 JSON 或 ZIP 文件。")
        self.staging.mkdir(parents=True, exist_ok=True)
        suffix = ".zip" if raw.startswith(ZIP_SIGNATURE) else ".json"
        path = contained(self.staging/("favorites-"+secrets.token_hex(12)+suffix), self.staging)
        with path.open("xb") as output:
            output.write(raw)
        self.clear_prepared_favorites()
        return str(path)

    def read_staged_favorites(self, path):
        with contained(path, self.staging).open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if 0 < size <= MAX_FILE_BYTES:
                raw = source.read(size + 1)
                if len(raw) == size:
                    return raw
        raise ValueError("暂存收藏数文件的大小不正确，请重新选择文件。")

    def prepare_favorites(self, path, task_id, progress=lambda message: None):
        path = contained(path, self.staging)
        progress("正在校验收藏数文件，并按作品 ID 与采集者身份检查记录…")
        raw = self.read_staged_favorites(path)
        summary, exported_at = preview_transfer(self.data/"favorites.sqlite3", self.catalog_path, raw)
        result = {"id": secrets.token_hex(12), "task_id": task_id, "stage": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "exported_at": exported_at, "summary": summary, "rules_version": 3}
        with self.prepared_favorites_lock:
            save_json(self.prepared_favorites_file, result)
        return result

    def clear_prepared_favorites(self):
        # Windows can deny unlink or replacement while a status poll reads the file.
        with self.prepared_favorites_lock:
            self.prepared_favorites_file.unlink(missing_ok=True)

    def prepared_favorites(self):
        with self.prepared_favorites_lock:
            result = read_json(self.prepared_favorites_file)
        if result and result.get("rules_version") == 3 and contained(result["stage"], self.staging).is_file():
            return result
        return None

    def import_favorites(self, identifier, on_merged=lambda: None, progress=lambda message: None):
        ready = self.prepared_favorites()
        if not ready or not isinstance(identifier, str) or not secrets.compare_digest(ready["id"], identifier):
            raise ValueError("请先选择并检查收藏数文件，再确认合并。")
        raw = self.read_staged_favorites(ready["stage"])
        if hashlib.sha256(raw).hexdigest() != ready["sha256"]:
            raise ValueError("已检查的收藏数文件发生变化，请重新检查。")
        progress("合并前正在备份当前收藏资料…")
        backup = self.backup(False, "收藏数合并前自动备份", progress)
        progress("正在按作品 ID、采集者身份和收藏数合并…")
        summary = merge_transfer(self.data/"favorites.sqlite3", raw)
        on_merged()
        self.clear_prepared_favorites()
        failures = summary["failures"]
        return {"summary": summary, "backup": backup, "message": f"合并成功：成功收藏数新增 {summary['added']:,} 条，更新 {summary['updated']:,} 条，保留现有 {summary['kept']:,} 条；失败记录新增 {failures['added']:,} 条，更新 {failures['updated']:,} 条，跳过 {failures['kept']:,} 条。原抓取与失败时间已保留，当前采集计划保持暂停。"}

    def translation_status(self):
        paths = [self.data/"tag-translations.json", self.data/"tag-translations-info.json"]
        signature = tuple((path.stat().st_mtime_ns, path.stat().st_size) if path.is_file() else None for path in paths)
        if signature != self.translation_signature:
            self.translation_local = local_status(paths[0])
            self.translation_signature = signature
        local = dict(self.translation_local)
        try:
            checked = self.translation_check_memory if self.translation_check_memory is not None else read_json(self.translation_check_path, {})
        except (OSError, ValueError):
            checked = {}
        if not isinstance(checked, dict):
            checked = {}
        matches = checked and checked.get("dictionary_sha256") == local.get("dictionary_sha256")
        state = checked.get("state", "unchecked") if matches else "unchecked" if local.get("available") else "not_installed"
        return {"local": local, "state": state, "latest": checked.get("latest"), "checked_at": checked.get("checked_at", "")}

    def save_translation_check(self, result):
        self.translation_check_memory = result
        try:
            save_json(self.translation_check_path, result)
        except OSError:
            result["message"] += " 本次结果已显示，但检查记录未能保存；请检查磁盘空间与文件权限。"

    def check_translations(self, progress=lambda message: None):
        progress("正在查询官方中文词库版本…")
        result = check_latest(self.data/"tag-translations.json", network=self.network)
        self.save_translation_check(result)
        return result

    def update_translations(self, reload_translations, progress=lambda message: None):
        progress("正在核对官方最新词库版本…")
        destination = self.data/"tag-translations.json"
        latest = latest_release(network=self.network)
        if compare_version(local_status(destination), latest) == "up_to_date":
            changed = False
            # Also reload when a CLI update has already installed the same release.
            reload_translations()
        else:
            update(latest["download_url"], latest.get("archive_sha256") or None, destination, release=latest, progress=progress, on_installed=reload_translations, network=self.network)
            changed = True
        local = local_status(destination)
        result = {"state": "up_to_date", "latest": latest, "checked_at": datetime.now(timezone.utc).isoformat(), "dictionary_sha256": local["dictionary_sha256"], "changed": changed, "message": "中文词库更新成功，已立即生效。已打开的搜索和记录页刷新后即可显示新译名。" if changed else "当前词库已是官方最新版本，并已载入；无需重复下载。"}
        self.save_translation_check(result)
        self.translation_signature = None
        return result

    def backup_directory(self, value):
        if not isinstance(value,str) or len(value)>4096:raise ValueError("备份位置格式不正确。")
        if not value.strip():return self.root/"backups"
        path = Path(value.strip()).expanduser()
        if not path.is_absolute():raise ValueError("请输入备份文件夹的完整路径，例如 D:\\EX备份。")
        path = path.resolve()
        if path==self.root or path==self.data or path.is_relative_to(self.data) or path.is_relative_to(self.root/"static"):
            raise ValueError("请选择独立备份文件夹，不能使用程序或数据文件夹。")
        if getattr(sys,"frozen",False) and (path==Path(sys.executable).resolve().parent or path.is_relative_to(resource_root())):
            raise ValueError("请选择独立备份文件夹，不能使用程序运行文件夹。")
        if path.exists() and not path.is_dir():raise ValueError("备份位置必须是文件夹。")
        return path

    def backup(self,include_catalog=False,reason="手动备份",progress=lambda message:None):
        self.backups.mkdir(parents=True,exist_ok=True)
        name = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")+("-full-" if include_catalog else "-data-")+secrets.token_hex(3)
        temporary = self.backups/(name+".partial")
        temporary.mkdir()
        files = []
        sources = [(self.data/"favorites.sqlite3","data/favorites.sqlite3")]
        if include_catalog:
            sources.insert(0,(self.catalog_path,"data/catalog.sqlite3"))
            sources.append((self.data/"nh-catalog.sqlite3", "data/nh-catalog.sqlite3"))
        required_space = sum(path.stat().st_size for path,_ in sources if path.exists())+100*1024**2
        if shutil.disk_usage(self.backups).free<required_space:
            raise ValueError("磁盘剩余空间不足，暂时无法创建这份备份。")
        for source,relative in sources:
            if source.exists():
                source=contained(source,self.root)
                progress("正在一致性备份 "+source.name)
                destination = temporary/relative
                sqlite_backup(source,destination,progress)
                files.append(relative)
        metadata = ["catalog_info.json","tag-translations.json","tag-translations-info.json","maintenance-settings.json"]
        for name in metadata:
            source = self.data/name
            if source.exists():
                source=contained(source,self.root)
                value = read_json(source)
                destination = temporary/"data"/name
                save_json(destination,value)
                files.append("data/"+name)
        progress("备份程序文件并校验备份内容")
        for source in self.root.iterdir():
            if source.is_file() and (source.suffix in {".py",".cmd"} or source.name in {"README.md","THIRD_PARTY_NOTICES.md",".gitignore"}):
                source=contained(source,self.root)
                shutil.copy2(source,temporary/source.name)
                files.append(source.name)
        if getattr(sys, "frozen", False):
            progress("备份桌面程序运行文件")
            program_files = [Path(sys.executable)]
            internal = Path(sys.executable).parent / "_internal"
            if internal.is_dir():
                program_files.extend(path for path in internal.rglob("*") if path.is_file())
            required = sum(path.stat().st_size for path in program_files)
            if shutil.disk_usage(temporary).free < required + 100*1024**2:
                raise ValueError("磁盘剩余空间不足，无法备份桌面程序。")
            last_program_report=0
            for index,source in enumerate(program_files,1):
                now=time.monotonic()
                if now-last_program_report>=0.5 or index==len(program_files):
                    progress(f"正在备份桌面程序文件 {index}/{len(program_files)}")
                    last_program_report=now
                relative = source.relative_to(Path(sys.executable).parent)
                destination = temporary / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
                files.append(relative.as_posix())
        static = self.root/"static"
        if static.is_dir():
            for source in static.iterdir():
                if source.is_file() and source.suffix in {".js",".css",".html",".svg"}:
                    source=contained(source,self.root)
                    (temporary/"static").mkdir(exist_ok=True)
                    shutil.copy2(source,temporary/"static"/source.name)
                    files.append("static/"+source.name)
        entries = []
        last_file_report=0
        for index,name in enumerate(files,1):
            now=time.monotonic()
            if now-last_file_report>=0.5 or index==len(files):
                progress(f"正在校验备份文件 {index}/{len(files)}：{name}")
                last_file_report=now
            entries.append({"path":name,"size":(temporary/name).stat().st_size,"sha256":digest_file(temporary/name)})
        manifest = {
            "format":1,"complete":True,"created_at":datetime.now(timezone.utc).isoformat(),
            "include_catalog":include_catalog,"reason":reason,
            "files":entries,
        }
        manifest["size_bytes"] = sum(item["size"] for item in manifest["files"])
        save_json(temporary/"manifest.json",manifest)
        progress("正在完成备份…")
        final = finish_backup_directory(temporary, progress)
        return {"path":str(final),"name":final.name,**{key:manifest[key] for key in ("created_at","include_catalog","reason","size_bytes")}}

    def backup_inventory(self):
        counts={"total":0,"full":0,"data":0}
        if not self.backups.is_dir():return {"backups":[],"backup_summary":counts}
        items=[]
        for folder in sorted(self.backups.iterdir(),reverse=True):
            if not folder.is_dir() or folder.name.endswith(".partial"):continue
            try:
                manifest=read_json(contained(folder,self.backups)/"manifest.json")
                if isinstance(manifest,dict) and manifest.get("complete") is True:
                    counts["total"]+=1
                    counts["full" if manifest.get("include_catalog") else "data"]+=1
                    if len(items)<10:
                        items.append({"name":folder.name,"path":str(folder),**{key:manifest.get(key) for key in ("created_at","include_catalog","reason","size_bytes")}})
            except (OSError,ValueError):continue
        return {"backups":items,"backup_summary":counts}

    def list_backups(self):
        return self.backup_inventory()["backups"]

    def prepare_restore(self, folder, include_catalog=False, progress=lambda message:None):
        if not isinstance(folder,str) or not folder.strip():raise ValueError("请选择或填写含 manifest.json 的备份文件夹。")
        source = Path(folder.strip()).expanduser()
        if not source.is_absolute():raise ValueError("请输入备份文件夹的完整路径。")
        source = source.resolve()
        if source.name.endswith(".partial"):raise ValueError("这份备份尚未完成，无法导入。")
        manifest = read_json(source/"manifest.json")
        if not isinstance(manifest,dict) or manifest.get("format")!=1 or manifest.get("complete") is not True:
            raise ValueError("未找到有效的完整备份清单 manifest.json。")
        entries = manifest.get("files")
        if not isinstance(entries,list) or not entries:raise ValueError("备份文件清单为空或格式不正确。")
        if include_catalog and not manifest.get("include_catalog"):raise ValueError("这份备份没有作品目录，请取消同时恢复作品目录。")
        self.restore_file.unlink(missing_ok=True)
        verified={}
        for item in entries:
            if not isinstance(item,dict):raise ValueError("备份文件清单格式不正确。")
            name=item.get("path")
            if not isinstance(name,str) or "\\" in name or ":" in name or name.startswith("/") or ".." in name.split("/") or name in verified:
                raise ValueError("备份清单包含不安全或重复的路径。")
            path=contained(source/name,source)
            progress("校验备份文件："+name)
            if not path.is_file() or path.stat().st_size!=item.get("size") or digest_file(path)!=item.get("sha256"):
                raise ValueError("备份文件缺失或校验失败："+name)
            verified[name]=path
        if "data/favorites.sqlite3" not in verified:raise ValueError("备份未包含收藏资料库，无法导入。")
        names=["favorites.sqlite3","tag-translations.json","tag-translations-info.json"]
        if include_catalog:
            if "data/catalog.sqlite3" not in verified:raise ValueError("完整备份缺少作品目录。")
            names += ["catalog.sqlite3","catalog_info.json","nh-catalog.sqlite3"]
        required = sum(verified["data/"+name].stat().st_size for name in names if "data/"+name in verified)
        if shutil.disk_usage(self.data).free<required+100*1024**2:raise ValueError("磁盘空间不足，无法准备备份导入。")
        identifier=secrets.token_hex(12)
        stage=contained(self.staging/("restore-"+identifier),self.staging)
        incoming=stage/"incoming";incoming.mkdir(parents=True)
        progress("暂存已校验的备份资料")
        for name in names:
            original=verified.get("data/"+name)
            if original is None:continue
            target=incoming/name
            if name.endswith(".sqlite3"):sqlite_backup(original,target)
            else:
                value=read_json(original)
                if not isinstance(value,dict):raise ValueError("备份资料格式不正确："+name)
                save_json(target,value)
        favorites=incoming/"favorites.sqlite3"
        with closing(sqlite3.connect(favorites)) as db:
            for query in ("SELECT gid,favorite_count,checked_at,source FROM favorites LIMIT 1", "SELECT id,state FROM jobs LIMIT 1", "SELECT job_id,gid,token,state FROM tasks LIMIT 1"):
                try:db.execute(query).fetchall()
                except sqlite3.DatabaseError as error:raise ValueError("备份收藏资料库的结构不正确。") from error
        store=FavoriteStore(favorites)
        with store.connection() as db:
            db.execute("UPDATE jobs SET state='paused',message='从备份导入后已暂停，请确认登录设置后继续。' WHERE state IN ('running','preparing')")
            summary={"favorites":db.execute("SELECT COUNT(*) FROM favorites").fetchone()[0],"reading_states":db.execute("SELECT COUNT(*) FROM record_status WHERE state!='none'").fetchone()[0],"jobs":db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]}
        checkpoint(favorites)
        if include_catalog:
            inspect_database(incoming/"catalog.sqlite3")
            if (incoming/"nh-catalog.sqlite3").exists():
                try:
                    native = incoming/"nh-catalog.sqlite3"
                    summary["nh_total"] = nh_catalog.metadata(native)["total"]
                    # A restored backup can have the same origin and older change
                    # sequence numbers. Never reuse a later derived index with it.
                    with closing(sqlite3.connect(native)) as db, db:
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name='nh_generation'").fetchone():
                            db.execute("UPDATE nh_generation SET value=hex(randomblob(16))")
                except (OSError, TypeError, ValueError, sqlite3.Error):
                    raise ValueError("备份中的 N 站目录结构不正确。") from None
            if not (incoming/"catalog_info.json").exists():
                with closing(sqlite3.connect(incoming/"catalog.sqlite3")) as db:
                    info={"gallery_count":db.execute("SELECT COUNT(*) FROM gallery").fetchone()[0],"tag_count":db.execute("SELECT COUNT(*) FROM tag").fetchone()[0],"latest_posted":db.execute("SELECT MAX(posted) FROM gallery").fetchone()[0]}
                save_json(incoming/"catalog_info.json",info)
        result={"id":identifier,"stage":str(stage),"source":str(source),"created_at":manifest.get("created_at"),"include_catalog":include_catalog,"summary":summary,"files":[{"name":path.name,"sha256":digest_file(path)} for path in sorted(incoming.iterdir()) if path.is_file()]}
        save_json(self.restore_file,result)
        return result

    def prepared_restore(self):
        result=read_json(self.restore_file)
        if result and (contained(result["stage"],self.staging)/"incoming"/"favorites.sqlite3").is_file():return result
        return None

    def restore(self,identifier,reload_catalog=lambda:None,progress=lambda message:None):
        ready=self.prepared_restore()
        if not ready or not isinstance(identifier,str) or not secrets.compare_digest(ready["id"],identifier):
            raise ValueError("请先检查备份，再确认导入。")
        stage=contained(ready["stage"],self.staging)
        for item in ready["files"]:
            if item["name"] not in RESTORE_FILES or digest_file(stage/"incoming"/item["name"])!=item["sha256"]:
                raise ValueError("准备好的备份资料发生变化，请重新检查。")
        progress("导入前自动备份当前资料")
        backup=self.backup(ready["include_catalog"],"备份导入前自动备份",progress)
        (stage/"previous").mkdir()
        target_path=lambda name:self.catalog_path if name=="catalog.sqlite3" else self.data/name
        files=[{"name":item["name"],"had_original":target_path(item["name"]).exists()} for item in ready["files"]]
        journal={"stage":str(stage),"state":"planned","files":files,"backup":backup["path"]}
        journal_path=self.data/"restore-swap.json"
        for item in files:
            target=target_path(item["name"])
            if target.exists() and target.suffix==".sqlite3":checkpoint(target)
        save_json(journal_path,journal)
        try:
            progress("正在导入收藏数、阅读状态、采集进度和词库")
            for item in files:
                name=item["name"];target=target_path(name)
                if item["had_original"]:target.rename(stage/"previous"/name)
                (stage/"incoming"/name).rename(target)
            reload_catalog()
            journal["state"]="committed";save_json(journal_path,journal)
        except Exception:
            recover_restore(self.catalog_path)
            reload_catalog()
            raise
        self.restore_file.unlink(missing_ok=True)
        self.prepared_file.unlink(missing_ok=True)
        journal_path.unlink(missing_ok=True)
        return {"backup":backup,"summary":ready["summary"],"include_catalog":ready["include_catalog"],"message":"备份已导入，采集任务保持暂停。导入前的资料已自动备份："+backup["path"]}

    def prepare_archive(self,expected_sha256="",progress=lambda message:None,*,online_stage=None,source=None,step=None,cancelled=None):
        source=contained(source or self.root/"e-hentai.db.zstd",self.root)
        if not source.is_file():raise ValueError("请先将新版 e-hentai.db.zstd 放到项目文件夹中。")
        if expected_sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}",expected_sha256):
            raise ValueError("SHA-256 应为 64 位十六进制字符，也可以留空。")
        if online_stage is None:
            self.prepared_file.unlink(missing_ok=True)
        progress("计算压缩包校验值")
        source_stat=source.stat()
        archive_hash=expected_sha256 if online_stage else digest_file(source)
        if expected_sha256 and archive_hash!=expected_sha256.lower():raise ValueError("压缩包校验值不匹配，请重新下载后再试。")
        current_info=read_json(self.data/"catalog_info.json",{})
        if current_info.get("archive_sha256")==archive_hash:
            return {"same_archive":True,"message":"这个压缩包已经应用过，无需重复导入。"}
        free=shutil.disk_usage(self.root).free
        required = self.catalog_path.stat().st_size + 512*1024**2
        if online_stage is None:
            required += self.catalog_path.stat().st_size + source_stat.st_size
        if free<required:
            raise ValueError("剩余空间不足以同时保存新版暂存目录和旧版备份。")
        identifier=secrets.token_hex(12)
        stage=online_stage or contained(self.staging/identifier,self.root)
        if online_stage is None:
            stage.mkdir(parents=True)
        candidate=stage/"catalog.sqlite3"
        if step:step(1,"正在解压新版目录")
        progress("正在解压新版目录，现有资料库仍可使用")
        try:
            prepare(source,candidate,None,progress=lambda size:progress(f"正在解压新版目录，已解压 {size/1024**3:.2f} GiB"),cancelled=cancelled)
            report=initialize(candidate,progress=progress,step=step,cancelled=cancelled)
        except (zstd.ZstdError, EOFError):
            raise ValueError("目录压缩包不完整或格式错误，请重新下载 e-hentai.db.zstd。当前目录已保留。") from None
        except sqlite3.DatabaseError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xff
            if code == sqlite3.SQLITE_INTERRUPT:
                raise
            reason = {sqlite3.SQLITE_FULL:"暂存目录或索引所需空间不足",
                      sqlite3.SQLITE_READONLY:"暂存目录不可写",sqlite3.SQLITE_BUSY:"目录文件正被占用",
                      sqlite3.SQLITE_NOTADB:"解压结果不是有效的 SQLite 目录",
                      sqlite3.SQLITE_CORRUPT:"解压后的目录已损坏"}.get(code,"目录检查或建索引失败，请核对文件和磁盘权限")
            raise ValueError(reason+"，当前目录已保留。") from None
        if not report["gallery_count"] or not report["tag_count"]:
            raise ValueError("新版目录为空，未替换当前资料库。")
        checkpoint(candidate)
        if step:step(6,"校验准备结果")
        progress("校验准备结果")
        if source.stat().st_size!=source_stat.st_size or source.stat().st_mtime_ns!=source_stat.st_mtime_ns or digest_file(source,cancelled)!=archive_hash:
            raise ValueError("准备过程中压缩包发生变化，请重新检查新文件。")
        report.update(archive_sha256=archive_hash,archive_size=source_stat.st_size,size_bytes=candidate.stat().st_size)
        save_json(stage/"catalog_info.json",report)
        result={"id":identifier,"stage":str(stage),"archive_sha256":archive_hash,"catalog_sha256":digest_file(candidate,cancelled),"old":current_info,"new":report,"same_archive":False,"prepared_at":datetime.now(timezone.utc).isoformat()}
        result["older"]=(report.get("latest_posted") or 0)<(current_info.get("latest_posted") or 0)
        result["fewer_records"]=report["gallery_count"]<(current_info.get("gallery_count") or 0)
        if online_stage is None:
            save_json(self.prepared_file,result)
        return result

    def prepared(self):
        result=read_json(self.prepared_file)
        if result and (contained(result["stage"],self.staging)/"catalog.sqlite3").is_file():return result
        return None

    def apply(self,identifier,allow_older=False,reload_catalog=lambda:None,progress=lambda message:None,create_backup=True,backup_created=lambda backup:None,*,online=None,cancelled=None,before_switch=None):
        if not isinstance(create_backup,bool):raise ValueError("备份选项须为开关值。")
        prepared=online or self.prepared()
        if not prepared or not isinstance(identifier,str) or not secrets.compare_digest(prepared["id"],identifier):
            raise ValueError("没有匹配的暂存目录，请重新从本地压缩包更新。")
        stage=contained(prepared["stage"],self.staging)
        candidate=stage/"catalog.sqlite3"
        current=read_json(self.data/"catalog_info.json",{})
        older=(prepared["new"].get("latest_posted") or 0)<(current.get("latest_posted") or 0)
        if older and not allow_older:raise ValueError("候选目录的最新作品日期较旧，未自动回退；如确有需要，请勾选允许较旧快照。")
        progress("正在校验已准备的新版目录")
        if digest_file(candidate,cancelled)!=prepared["catalog_sha256"]:raise ValueError("准备好的目录发生变化，请重新准备。")
        backup=None
        if create_backup:
            progress("更新前自动创建完整备份")
            backup=self.backup(True,"目录更新前自动备份",progress)
            backup_created(backup)
            progress("旧版完整备份已完成："+backup["path"])
        else:
            progress("本次跳过备份，正在准备切换作品目录")
        previous=stage/"previous"
        previous.mkdir()
        info_path=self.data/"catalog_info.json"
        journal_path=self.data/"catalog-swap.json"
        journal={"catalog":str(self.catalog_path),"stage":str(stage),"backup":backup["path"] if backup else "","state":"planned","had_info":info_path.exists()}
        checkpoint(self.catalog_path)
        checkpoint(candidate)
        if before_switch:
            before_switch()
        save_json(journal_path,journal)
        try:
            progress("切换作品目录；收藏数与词库继续保留")
            _rename_file(self.catalog_path, previous/"catalog.sqlite3", progress=progress)
            if info_path.exists():
                _rename_file(info_path, previous/"catalog_info.json", progress=progress)
            journal["state"]="old_moved";save_json(journal_path,journal)
            _rename_file(candidate, self.catalog_path, progress=progress)
            _rename_file(stage/"catalog_info.json", info_path, progress=progress)
            journal["state"]="installed";save_json(journal_path,journal)
            reload_catalog()
            journal["state"]="committed";save_json(journal_path,journal)
        except Exception:
            recover_import(self.catalog_path)
            reload_catalog()
            if candidate.is_file() and previous.is_dir() and not any(previous.iterdir()):
                previous.rmdir()  # The original candidate is still ready for another attempt.
            raise
        # Keep temporary originals until the new catalog is loaded and the switch is committed.
        warning=""
        try:
            for name in ("catalog.sqlite3","catalog_info.json"):
                path=contained(previous/name,self.staging)
                if path.is_file():path.unlink()
            if online is None:
                self.prepared_file.unlink(missing_ok=True)
            journal_path.unlink()
        except OSError:
            warning="部分旧版暂存文件未能清理，请保留暂存资料。"
        backup_message="旧版完整备份已保存："+backup["path"] if backup else "本次未创建备份。"
        return {"backup":backup,"old":current,"new":prepared["new"],"message":"作品目录更新完成，新版已生效。收藏数、阅读状态、采集进度和中文词库已保留。"+backup_message+warning}


class MaintenanceManager:
    def __init__(self,engine,exclusive,reload_catalog,reload_translations=None,on_favorites_merged=None):
        self.engine,self.exclusive,self.reload_catalog=engine,exclusive,reload_catalog
        self.reload_translations = reload_translations or (lambda: None)
        self.on_favorites_merged = on_favorites_merged or (lambda: None)
        self.lock=threading.RLock()
        self.state_path=engine.data/"maintenance-state.json"
        self.settings_path=engine.data/"maintenance-settings.json"
        self.history_path=engine.data/"maintenance-history.json"
        self.history=read_json(self.history_path,[])
        self.catalog_history_path=engine.data/"catalog-update-history.json"
        self.catalog_history=read_json(self.catalog_history_path,[task for task in self.history if task.get("kind") in CATALOG_UPDATES | {"prepare","apply"}])
        self.settings={"backup_on_completion":False,**read_json(self.settings_path,{})}
        self.catalog_cancel = threading.Event()
        self.schedule_error = ""
        self.sync_running = lambda: False
        self.state=read_json(self.state_path,{"kind":"","phase":"idle","message":"维护工具已就绪。","busy":False})
        if self.state.get("busy"):
            self.state.update(busy=False,phase="interrupted",message="上次维护被中断，旧数据和暂存文件已保留；请重新检查。")
            if self.state["kind"] in CATALOG_UPDATES and re.fullmatch("[0-9a-f]{16}", self.state.get("id","")):
                self.clear_online_stage()
                self.state["message"]="上次目录更新被中断，请核对当前目录后重试。"
                self.state["can_cancel"]=False
        self.thread=None
        self.stopping=False
        self.pending_auto=None
        self.picker_lock=threading.Lock()
        self.exporting_favorites = False
        self.rating_cancel = threading.Event()

    def choose_directory(self,purpose,initial=""):
        if purpose not in {"backup","restore"}:raise ValueError("文件夹选择用途不正确。")
        if not isinstance(initial,str) or len(initial)>4096:raise ValueError("文件夹路径格式不正确。")
        with self.lock:
            if self.stopping or self.state.get("busy"):raise ValueError("请等待维护完成后再选择文件夹。")
            if not self.picker_lock.acquire(blocking=False):raise ValueError("文件夹选择窗口已打开，请先完成选择。")
        try:
            # Run Tk in its own process: the HTTP handler and background server have no GUI event loop.
            script="""import json,sys,tkinter as tk
from tkinter import filedialog
root=tk.Tk()
root.withdraw()
root.attributes('-topmost',True)
try:
    path=filedialog.askdirectory(parent=root,title=sys.argv[1],initialdir=sys.argv[2],mustexist=sys.argv[3]=='restore')
    print(json.dumps({'path':path},ensure_ascii=False))
finally:
    root.destroy()
"""
            initial_path=Path(initial).expanduser() if initial.strip() else self.engine.backups
            while not initial_path.is_dir() and initial_path!=initial_path.parent:initial_path=initial_path.parent
            flags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0
            title="选择备份保存位置" if purpose=="backup" else "选择要导入的备份文件夹"
            if getattr(sys,"frozen",False):
                with tempfile.TemporaryDirectory(prefix="folder-picker-",dir=self.engine.data) as folder:
                    result_path=Path(folder)/"result.json"
                    command=helper_command("--pick-directory",result_path,title,initial_path,purpose)
                    result=subprocess.run(command,capture_output=True,text=True,encoding="utf-8",timeout=300,creationflags=flags)
                    if result.returncode or not result_path.is_file():raise ValueError("无法打开文件夹选择窗口，请直接粘贴文件夹的完整路径。")
                    return json.loads(result_path.read_text(encoding="utf-8"))
            command=[sys.executable,"-X","utf8","-c",script,title,str(initial_path),purpose]
            result=subprocess.run(command,capture_output=True,text=True,encoding="utf-8",timeout=300,creationflags=flags)
            if result.returncode:raise ValueError("无法打开文件夹选择窗口，请直接粘贴文件夹的完整路径。")
            return json.loads(result.stdout)
        except subprocess.TimeoutExpired as error:
            raise ValueError("文件夹选择已超时，请重新选择或直接粘贴完整路径。") from error
        finally:self.picker_lock.release()

    def status(self):
        with self.lock:
            try:catalog_size=self.engine.catalog_path.stat().st_size
            except FileNotFoundError:catalog_size=0
            try:catalog_size += (self.engine.data/"nh-catalog.sqlite3").stat().st_size
            except OSError:pass
            return {**self.state,"online_catalog":True,"catalog_schedule_error":self.schedule_error,
                    "settings":dict(self.settings),"recent_tasks":list(self.history),"catalog_tasks":list(self.catalog_history),
                    "catalog_info":read_json(self.engine.data/"catalog_info.json",{}),"backup_directory":str(self.engine.backups),"default_backup_directory":str(self.engine.root/"backups"),"archive_path":str(self.engine.root/"e-hentai.db.zstd"),"archive_exists":(self.engine.root/"e-hentai.db.zstd").is_file(),"catalog_size":catalog_size,"prepared":self.engine.prepared(),"prepared_restore":self.engine.prepared_restore(),**self.engine.backup_inventory(),"translations":self.engine.translation_status(),"prepared_favorites":self.engine.prepared_favorites(),**self.engine.collector_identity_status()}

    def set_collector_name(self, name, initialize=False):
        with self.lock:
            if self.stopping or self.state.get("busy"):
                raise ValueError("请等待维护完成后再修改采集者昵称。")
            self.engine.set_collector_name(name, initialize=initialize)
            return self.status()

    def export_collector_identity(self):
        with self.lock:
            if self.stopping or self.state.get("busy"):
                raise ValueError("请等待维护完成后再导出采集身份。")
            return export_identity(self.engine.collector_identity())

    def check_collector_identity(self, raw):
        with self.lock:
            if self.stopping or self.state.get("busy"):
                raise ValueError("请等待维护完成后再检查采集身份。")
            return {"identity": parse_identity(raw), "current_id": self.engine.collector_identity()["collector_id"]}

    def export_favorites(self):
        with self.lock:
            if self.stopping or self.state.get("busy"):
                raise ValueError("请等待维护完成后再导出收藏数。")
            if self.exporting_favorites:
                raise ValueError("正在导出收藏数，请等待本次导出完成。")
            self.exporting_favorites = True
        try:
            return self.engine.export_favorites()
        finally:
            with self.lock:
                self.exporting_favorites = False

    def prepare_favorites_upload(self, raw):
        with self.lock:
            if self.stopping or self.state.get("busy"):
                raise ValueError("请等待维护完成后再检查收藏数文件。")
            if self.exporting_favorites:
                raise ValueError("请等待收藏数导出完成后再检查文件。")
            path = self.engine.stage_favorites(raw)
            return self.start("favorites-prepare", favorites_path=path)

    def publish(self,message,**updates):
        with self.lock:
            self.state.update(message=message,updated_at=datetime.now(timezone.utc).isoformat(),**updates)
            save_json(self.state_path,self.state)

    def configure(self,enabled=None,backup_directory=None):
        if enabled is not None and not isinstance(enabled,bool):raise ValueError("自动备份选项须为开关值。")
        with self.lock:
            if self.stopping:raise ValueError("服务正在停止，暂时不能修改设置。")
            if self.state.get("busy"):raise ValueError("维护任务正在运行，请完成后再修改备份设置。")
            settings=dict(self.settings)
            if enabled is not None:settings["backup_on_completion"]=enabled
            directory=self.engine.backups
            if backup_directory is not None:
                directory=self.engine.backup_directory(backup_directory)
                directory.mkdir(parents=True,exist_ok=True)
                settings["backup_directory"]=str(directory)
            save_json(self.settings_path,settings)
            self.settings=settings
            self.engine.backups=directory
        return self.status()

    def configure_catalog(self, options):
        if not options or set(options) - {"catalog_auto", "catalog_backup"} or not all(isinstance(x, bool) for x in options.values()):
            raise ValueError("请提交有效的目录更新开关。")
        with self.lock:
            if self.stopping or self.state.get("busy"):
                raise ValueError("请等待维护任务结束后再修改目录设置。")
            settings = {**self.settings, **options}
            if "catalog_auto" in options:
                settings["catalog_due"] = next_catalog_check(datetime.now(CATALOG_ZONE)) if options["catalog_auto"] else None
            save_json(self.settings_path, settings)
            self.settings = settings
            self.schedule_error = ""
        return self.status()

    def check_catalog_schedule(self, now):
        with self.lock:
            due = self.settings.get("catalog_due")
            if (not self.settings.get("catalog_auto") or not due or now.timestamp() < due
                    or self.stopping or self.state.get("busy") or self.exporting_favorites or self.sync_running()):
                return
            # Persist the next run so a restart cannot repeat the same daily update.
            settings = {**self.settings, "catalog_due":next_catalog_check(now)}
            save_json(self.settings_path, settings)
            self.settings = settings
            self.schedule_error = ""
            try:
                self.start("catalog-online", automatic=True)
            except ValueError:
                # A sync or N archive job may have started while saving the next deadline.
                if not self.state.get("busy"):
                    self.settings = {**settings, "catalog_due":due}
                    save_json(self.settings_path, self.settings)
                raise

    def clear_online_stage(self):
        stage = self.engine.staging/("online-"+self.state["id"])
        if not (self.engine.data/"catalog-swap.json").exists() and not self.engine.staging.is_symlink() and not stage.is_symlink():
            shutil.rmtree(stage, ignore_errors=True)

    def cancel_catalog(self, identifier):
        with self.lock:
            if (not self.state.get("busy") or self.state["kind"] not in CATALOG_UPDATES
                    or self.state.get("id") != identifier or not self.state.get("can_cancel")):
                raise ValueError("该次目录更新已结束或正在切换，不能再取消，请核对结果。")
            self.catalog_cancel.set()
            self.publish("正在取消，等待当前请求或备份结束…", phase="cancelling", can_cancel=False)
        return self.status()

    def update_catalog(self, create_backup, *, local=False, expected_sha256="", allow_older=False):
        engine = self.engine
        info = read_json(engine.data/"catalog_info.json", {})
        archive = engine.root/catalog_download.ARCHIVE
        if archive.is_symlink() or engine.staging.is_symlink():
            raise ValueError("目录压缩包不能是符号链接。")

        def cancelled():
            return self.stopping or self.catalog_cancel.is_set()

        def check():
            if cancelled():
                raise InterruptedError("目录更新已中断。")

        def progress(message, **updates):
            with self.lock:
                if not self.catalog_cancel.is_set():
                    self.publish(message, **updates)

        def step(number, message):
            check()
            progress(message, update_step=number)

        if local:
            if not archive.is_file():
                raise ValueError("未找到 e-hentai.db.zstd，请核对本地压缩包位置。")
            if expected_sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
                raise ValueError("SHA-256 应为 64 位十六进制字符，也可以留空。")
            progress("正在校验本地压缩包…")
            size = archive.stat().st_size
            expected = digest_file(archive, cancelled)
            if expected_sha256 and expected_sha256.lower() != expected:
                raise ValueError("本地压缩包的 SHA-256 不匹配，已保留当前目录。")
            reuse = True
        else:
            size, expected = catalog_download.latest_archive(engine.network)
            check()
            if info.get("archive_sha256") == expected:
                return {"same_archive":True, "message":"当前作品目录已是最新版，无需下载或切换。"}
            progress("正在核对已有压缩包…", download_size=size)
            reuse = archive.is_file() and archive.stat().st_size == size and digest_file(archive, cancelled) == expected
        check()
        if reuse:
            progress("已复用本地压缩包。", download_size=size, downloaded=size, reused=True)
            if info.get("archive_sha256") == expected:
                return {"same_archive":True, "message":"这个压缩包已经应用过，无需重复导入。"}

        # Only this job owns the staging directory. Retain it if recovery still needs it.
        stage = contained(engine.staging/("online-"+self.state["id"]), engine.data)
        stage.mkdir(parents=True)
        source = archive if reuse else stage/catalog_download.ARCHIVE

        def commit():
            # Serialize the cancellation deadline with the request handler.
            with self.lock:
                check()
                self.publish("正在切换作品目录…", update_step=8, can_cancel=False)
            if not reuse:
                _rename_file(source, archive, replace=True, progress=progress)

        try:
            if not reuse:
                catalog_download.download(source, size, expected, engine.network, progress, cancelled)
            check()
            prepared = engine.prepare_archive(expected, progress, online_stage=stage, source=source,
                                              step=step, cancelled=cancelled)
            if prepared["older"] and not (local and allow_older):
                raise ValueError("新目录的最新作品日期比现有目录旧，已保留当前目录。")
            step(7, "正在暂停 E/EX 采集并等待当前请求结束…")
            with self.exclusive():
                with self.lock:
                    self.state["collector_paused"]=True
                check()
                return engine.apply(prepared["id"], allow_older=local and allow_older,
                                    reload_catalog=self.reload_catalog, progress=progress,
                                    create_backup=create_backup, online=prepared, cancelled=cancelled,
                                    backup_created=lambda b:self.publish("旧版完整备份已完成。", backup=b),
                                    before_switch=commit)
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", 0) == sqlite3.SQLITE_INTERRUPT:
                check()
            raise
        finally:
            self.clear_online_stage()

    def cancel_rating(self, identifier):
        with self.lock:
            if (not self.state.get("busy") or self.state["kind"] != "rating-build"
                    or self.state.get("id") != identifier or self.state.get("step",0) >= 4):
                raise ValueError("该补建任务已结束或正在提交，请核对结果。")
            self.rating_cancel.set()
            self.publish("正在取消补建并回滚本次修改…",phase="cancelling")
        return self.status()

    def rating_step(self, number, message):
        with self.lock:
            if self.rating_cancel.is_set():
                raise InterruptedError("已取消补建，原目录和个人资料保留。")
            self.publish(message,step=number)

    def start(self,kind,include_catalog=False,expected_sha256="",identifier="",allow_older=False,reason="手动备份",restore_path="",favorites_path="",identity=None,expected_collector_id="",create_backup=True,automatic=False):
        with self.lock:
            if self.stopping:raise ValueError("服务正在停止，暂时不能启动维护。")
            if self.state.get("busy"):raise ValueError("已有维护任务正在运行，请等待完成。")
            # Backups are read-only against the active library and may start automatically.
            if self.exporting_favorites and kind != "backup":
                raise ValueError("请等待收藏数导出完成后再启动此维护任务。")
            if kind in CATALOG_UPDATES:
                if self.sync_running():
                    raise ValueError("请等待同步、发布或 N 站目录任务结束。")
                create_backup=self.settings.get("catalog_backup",False)
                self.catalog_cancel.clear()
            elif kind == "rating-build":
                if self.sync_running():
                    raise ValueError("请等待同步、发布或 N 站目录任务结束。")
                self.rating_cancel.clear()
            elif kind not in {"backup","prepare","apply","prepare-restore","restore","translations-check","translations-update","favorites-prepare","favorites-import","collector-identity-import"}:raise ValueError("未知维护操作。")
            if kind == "collector-identity-import":
                if not isinstance(identity, dict):raise ValueError("请先检查采集身份文件。")
                identity = validate_collector(**identity)
                if self.engine.collector_identity()["collector_id"] != expected_collector_id:
                    raise ValueError("当前采集身份已变化，请重新检查身份文件。")
            if not isinstance(create_backup,bool) or not isinstance(include_catalog,bool) or not isinstance(allow_older,bool) or not isinstance(expected_sha256,str) or not isinstance(restore_path,str):raise ValueError("维护选项格式不正确。")
            self.state={"kind":kind,"phase":"running","message":"正在准备维护任务…","busy":True,"id":secrets.token_hex(8),"started_at":datetime.now(timezone.utc).isoformat(),"create_backup":create_backup}
            task_id=self.state["id"]
            if kind in CATALOG_UPDATES:
                self.state.update(automatic=automatic, downloaded=0, update_step=0, can_cancel=True,
                                  message="正在读取本地压缩包…" if kind=="catalog-local" else "正在查询 GitHub 最新作品目录…")
            save_json(self.state_path,self.state)
            self.thread=threading.Thread(target=self._run,args=(kind,include_catalog,expected_sha256,identifier,allow_older,reason,restore_path,favorites_path,identity,expected_collector_id,create_backup),daemon=False,name="catalog-maintenance")
            self.thread.start()
        return {**self.status(),"requested_id":task_id}

    def finish(self,message,phase,result=None):
        with self.lock:
            if self.state["kind"] in CATALOG_UPDATES:
                if self.catalog_cancel.is_set():
                    message,phase,result="已取消更新，当前作品目录和个人资料已保留。","cancelled",None
                elif phase=="interrupted":
                    message="目录更新被中断，请核对当前目录后重试。"
                if self.state.get("collector_paused"):
                    message+=" 如需继续 E/EX 采集，请手动继续。"
                self.state.update(can_cancel=False, speed=0)
            finished={**self.state,"message":message,"phase":phase,"result":result,"busy":False,"updated_at":datetime.now(timezone.utc).isoformat()}
            self.history=(self.history+[finished])[-10:]
            save_json(self.history_path,self.history)
            if finished["kind"] in CATALOG_UPDATES | {"prepare","apply"}:
                history=self.catalog_history+[finished]
                last_apply=next((task for task in reversed(history) if task["kind"] in CATALOG_UPDATES | {"apply"} and task.get("phase")=="completed" and (task.get("result") or {}).get("new")),None)
                self.catalog_history=history[-10:]
                if last_apply and last_apply not in self.catalog_history:
                    self.catalog_history=[last_apply]+self.catalog_history[-9:]
                save_json(self.catalog_history_path,self.catalog_history)
            self.publish(message,phase=phase,result=result,busy=False)

    def _run(self,kind,include_catalog,expected_sha256,identifier,allow_older,reason,restore_path,favorites_path,identity,expected_collector_id,create_backup):
        try:
            if kind in CATALOG_UPDATES:
                result=self.update_catalog(create_backup,local=kind=="catalog-local",
                                           expected_sha256=expected_sha256,allow_older=allow_older)
                message=result["message"]
            elif kind=="favorites-prepare":
                result=self.engine.prepare_favorites(favorites_path,self.state["id"],self.publish)
                message="收藏数文件已校验，请核对新增、更新和保留数量，再确认合并。"
            elif kind=="translations-check":
                result=self.engine.check_translations(self.publish)
                message=result["message"]
            elif kind=="translations-update":
                result=self.engine.update_translations(self.reload_translations,self.publish)
                message=result["message"]
            elif kind=="backup":
                result=self.engine.backup(include_catalog,reason,self.publish)
                message="备份完成："+result["path"]
            elif kind=="prepare":
                result=self.engine.prepare_archive(expected_sha256,self.publish)
                message=result.get("message","新版目录已准备好，请核对信息后选择应用方式。")
            elif kind=="prepare-restore":
                result=self.engine.prepare_restore(restore_path,include_catalog,self.publish)
                message="备份已校验，请核对内容后确认导入。"
            else:
                self.publish("正在暂停采集并等待当前请求结束")
                with self.exclusive():
                    if kind=="rating-build":
                        result=self.engine.build_rating_index(self.rating_cancel,self.rating_step)
                    elif kind=="favorites-import":result=self.engine.import_favorites(identifier,self.on_favorites_merged,self.publish)
                    elif kind=="collector-identity-import":
                        result=self.engine.import_collector_identity(identity,expected_collector_id,self.publish)
                        self.on_favorites_merged()
                    elif kind=="restore":result=self.engine.restore(identifier,self.reload_catalog,self.publish)
                    else:result=self.engine.apply(identifier,allow_older,self.reload_catalog,self.publish,create_backup,lambda backup:self.publish("旧版完整备份已完成："+backup["path"],backup=backup))
                message=result["message"]
            self.finish(message,"completed",result)
        except InterruptedError as error:
            self.finish(str(error),"cancelled" if kind=="rating-build" and self.rating_cancel.is_set() else "interrupted")
        except Exception as error:
            self.finish("维护未完成："+str(error),"failed")
        finally:
            with self.lock:
                pending=self.pending_auto
                if pending is not None and self.settings.get("backup_on_completion") and not self.stopping and not self.state.get("busy"):
                    self.pending_auto=None
                    self.start("backup",reason=f"采集任务 {pending} 完成后自动备份")

    def on_collection_completed(self,job_id):
        with self.lock:
            if not self.settings.get("backup_on_completion") or self.stopping:return
            if self.state.get("busy"):
                self.pending_auto=job_id
            else:
                self.start("backup",reason=f"采集任务 {job_id} 完成后自动备份")

    def reserve_stop(self):
        with self.lock:
            if self.state.get("busy"):raise ValueError("维护任务正在运行，请完成后再停止服务。")
            if self.exporting_favorites:raise ValueError("收藏数正在导出，请完成后再停止服务。")
            if self.picker_lock.locked():raise ValueError("文件夹选择窗口已打开，请先完成选择再停止服务。")
            self.stopping=True

    def close(self):
        with self.lock:
            self.stopping=True
        if self.thread and self.thread.is_alive():self.thread.join()


def command_line():
    from urllib.request import Request,urlopen
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["backup","import"])
    parser.add_argument("--full",action="store_true",help="Include the large base catalog in backups")
    options=parser.parse_args()
    command=helper_command("--ensure-service") if getattr(sys,"frozen",False) else [sys.executable,str(resource_root()/"launch.py"),"--no-browser"]
    subprocess.run(command,cwd=ROOT,check=True)
    root="http://127.0.0.1:8765"
    with urlopen(root+"/api/status") as response:token=json.load(response)["action_token"]
    def post(action,payload):
        request=Request(root+"/api/maintenance/"+action,data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","X-Catalog-Token":token})
        with urlopen(request,timeout=30) as response:return json.load(response)
    def wait(task_id):
        last=""
        while True:
            with urlopen(root+"/api/maintenance",timeout=30) as response:state=json.load(response)
            completed=next((task for task in state.get("recent_tasks",[]) if task["id"]==task_id),None)
            if completed:
                print(completed["message"],flush=True)
                if completed["phase"]!="completed":raise RuntimeError(completed["message"])
                return completed
            if state["message"]!=last:print(state["message"],flush=True);last=state["message"]
            if state["id"]!=task_id:raise RuntimeError("Maintenance task changed. Check the web maintenance panel.")
            time.sleep(1)
    if options.action=="backup":
        task=post("backup",{"include_catalog":options.full});wait(task["requested_id"])
    else:
        task=post("prepare",{});state=wait(task["requested_id"])
        if state.get("result",{}).get("same_archive"):return
        candidate=state["result"]
        if candidate["older"]:raise RuntimeError("This is an older snapshot. Review it in the web maintenance panel.")
        print(f"New catalog records: {candidate['new']['gallery_count']:,}. Backing up and applying...",flush=True)
        task=post("apply",{"prepared_id":candidate["id"]});wait(task["requested_id"])


if __name__=="__main__":
    try:command_line()
    except Exception as error:
        print(str(error),file=sys.stderr)
        raise SystemExit(1)
