"""Portable favorite-count snapshots, without catalog or personal library settings."""

from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import json
import re
import sqlite3
import struct
import zipfile
import zlib

from favorites import HOSTS
from collector_identity import read_identity, validate_collector
from client_version import APP_VERSION

FORMAT = "local-tag-catalog-favorite-counts"
VERSION = 3
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_JSON_EXPORT_BYTES = MAX_FILE_BYTES
MAX_PART_BYTES = 4 * 1024 * 1024
MAX_ZIP_PARTS = 256
JSON_SUFFIX = ".ehfavorites.json"
ZIP_SUFFIX = ".ehfavorites.zip"
ZIP_SIGNATURE = b"PK\x03\x04"
ZIP_END = struct.Struct("<4s4H2LH")
MAX_SQLITE_INTEGER = 2**63 - 1
MAX_TIMESTAMP = 253402300799
LEGACY_RECORD_FIELDS = {"gid", "favorite_count", "checked_at", "source"}
RECORD_FIELDS = LEGACY_RECORD_FIELDS | {"collector_id", "collector_name"}
FAILURE_FIELDS = {"gid", "token", "source", "failed_at", "attempts", "reason"}
FAILURE_REASONS = {
    "unavailable": "从分享文件导入：作品访问失败。",
    "network": "从分享文件导入：网络读取失败。",
    "access": "从分享文件导入：源站访问异常。",
    "parse": "从分享文件导入：收藏数解析失败。",
    "unknown": "从分享文件导入：抓取失败。",
}
ACCEPT_UPDATE = "i.favorite_count>f.favorite_count AND (i.origin_kind='other' OR i.checked_at>f.checked_at)"


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("收藏数文件包含重复字段，未导入。")
        result[key] = value
    return result


def _validate_record(item, number, version):
    fields = LEGACY_RECORD_FIELDS if version == 1 else RECORD_FIELDS
    if not isinstance(item, dict) or set(item) != fields:
        raise ValueError(f"第 {number} 条记录字段与收藏数文件版本不符。")
    for field, minimum, maximum in (("gid", 1, MAX_SQLITE_INTEGER), ("favorite_count", 0, MAX_SQLITE_INTEGER), ("checked_at", 1, MAX_TIMESTAMP)):
        value = item[field]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"第 {number} 条记录的 {field} 不是有效整数。")
    if not isinstance(item["source"], str) or item["source"] not in HOSTS:
        raise ValueError(f"第 {number} 条记录的源站不受支持。")
    if version == 1:
        item.update(collector_id="", collector_name="")
    try:
        validate_collector(item["collector_id"], item["collector_name"], allow_unknown=True)
    except ValueError as error:
        raise ValueError(f"第 {number} 条记录的采集者信息不正确：{error}") from error


def _validate_failure(item, number):
    if not isinstance(item, dict) or set(item) != FAILURE_FIELDS:
        raise ValueError(f"第 {number} 条失败记录字段不正确。")
    for field, minimum, maximum in (("gid", 1, MAX_SQLITE_INTEGER), ("failed_at", 1, MAX_TIMESTAMP), ("attempts", 0, MAX_SQLITE_INTEGER)):
        value = item[field]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"第 {number} 条失败记录的 {field} 不是有效整数。")
    if not isinstance(item["source"], str) or item["source"] not in HOSTS:
        raise ValueError(f"第 {number} 条失败记录的源站不受支持。")
    if not isinstance(item["token"], str) or (item["token"] and not re.fullmatch(r"[0-9a-fA-F]{10}", item["token"])):
        raise ValueError(f"第 {number} 条失败记录的作品访问标识不正确。")
    if not isinstance(item["reason"], str) or item["reason"] not in FAILURE_REASONS:
        raise ValueError(f"第 {number} 条失败记录的失败类型不正确。")


def parse_snapshot(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_FILE_BYTES:
        raise ValueError("请选择不超过 128 MiB 的收藏数 JSON 文件。")
    try:
        payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError("收藏数文件不是有效的 UTF-8 JSON，或包含重复字段。") from error
    if not isinstance(payload, dict) or payload.get("format") != FORMAT or type(payload.get("version")) is not int or payload["version"] not in {1, 2, VERSION}:
        raise ValueError("收藏数文件格式或版本不受支持，请使用「导出收藏数和失败记录」生成的文件。")
    expected = {"format", "version", "exported_at", "records"} | ({"failures"} if payload["version"] == VERSION else set())
    if set(payload) != expected:
        raise ValueError("收藏数文件字段与版本不符，请重新导出。")
    if not isinstance(payload["exported_at"], str) or not isinstance(payload["records"], list):
        raise ValueError("收藏数文件的导出时间或记录列表格式不正确。")
    seen = set()
    for number, item in enumerate(payload["records"], 1):
        _validate_record(item, number, payload["version"])
        if item["gid"] in seen:
            raise ValueError(f"收藏数文件的作品 ID 重复（第 {number} 条），未导入。")
        seen.add(item["gid"])
    failures = payload.setdefault("failures", [])
    if not isinstance(failures, list):
        raise ValueError("抓取失败记录必须是列表。")
    seen = set()
    for number, item in enumerate(failures, 1):
        _validate_failure(item, number)
        if item["gid"] in seen:
            raise ValueError(f"失败记录的作品 ID 重复（第 {number} 条），未导入。")
        seen.add(item["gid"])
    return payload


def portable_failure_reason(error):
    """Export a fixed category, never raw exceptions containing local access settings."""
    text = str(error or "").lower()
    for reason, label in FAILURE_REASONS.items():
        if text == label.lower():
            return reason
    if any(word in text for word in ("cookie", "权限", "登录", "访问异常", "浏览器验证", "限流", "access denied", "forbidden", "http 403", "http 429")):
        return "access"
    if any(word in text for word in ("不可访问", "不可用", "不存在", "已下架", "unavailable", "http 404", "http 410")):
        return "unavailable"
    if any(word in text for word in ("网络", "连接", "超时", "connection", "timeout", "timed out", "network")):
        return "network"
    if any(word in text for word in ("解析", "未找到收藏", "收藏数字段", "parse")):
        return "parse"
    return "unknown"


def _export_records(db):
    rows = db.execute("SELECT gid,favorite_count,checked_at,source,collector_id,collector_name FROM favorites ORDER BY gid")
    for number, row in enumerate(rows, 1):
        item = dict(row)
        _validate_record(item, number, VERSION)
        yield item


def _export_failures(db):
    rows = db.execute("SELECT gid,token,source,failed_at,attempts,error FROM collection_failures ORDER BY gid")
    for number, row in enumerate(rows, 1):
        item = dict(row)
        if not re.fullmatch(r"[0-9a-fA-F]{10}", item["token"] or ""):
            item["token"] = ""
        item["reason"] = portable_failure_reason(item.pop("error"))
        _validate_failure(item, number)
        yield item


def _encode_json(item):
    return json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _write_json_snapshot(db, prefix):
    # Generate the ordinary JSON first. Each append is bounded by the legacy limit.
    size_limit = min(MAX_JSON_EXPORT_BYTES, MAX_FILE_BYTES)
    with BytesIO() as output:
        output.write(prefix + b',"records":[')
        for separator, rows in ((b'],"failures":[', _export_records(db)), (b"]}\n", _export_failures(db))):
            for number, item in enumerate(rows):
                row = _encode_json(item)
                if output.tell() + len(row) + 1 > size_limit:
                    return None
                if number:
                    output.write(b",")
                output.write(row)
            output.write(separator)
        if output.tell() <= size_limit:
            return output.getvalue()
        return None


def _part_name(number):
    return f"part-{number:04d}{JSON_SUFFIX}"


def _write_zip_snapshot(db, prefix):
    size_limit = min(MAX_FILE_BYTES, MAX_PART_BYTES)
    with BytesIO() as output:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=False) as archive:
            part = 0
            for start, finish, rows in (
                (b',"records":[', b'],"failures":[]}\n', _export_records(db)),
                (b',"records":[],"failures":[', b"]}\n", _export_failures(db)),
            ):
                part_start = prefix + start
                content = bytearray(part_start)
                for item in rows:
                    row = _encode_json(item)
                    if len(content) + 1 + len(row) + len(finish) > size_limit:
                        if len(content) == len(part_start):
                            raise ValueError("单条记录超过收藏数分卷支持的大小。")
                        part += 1
                        if part >= MAX_ZIP_PARTS:
                            raise ValueError("收藏数记录超过单个压缩包支持的大小。")
                        archive.writestr(_part_name(part), content + finish)
                        if output.tell() >= MAX_FILE_BYTES:
                            raise ValueError("收藏数 ZIP 压缩包超过 128 MiB。")
                        content = bytearray(part_start)
                    if len(content) != len(part_start):
                        content.append(ord(","))
                    content.extend(row)
                if len(content) != len(part_start):
                    part += 1
                    if part > MAX_ZIP_PARTS:
                        raise ValueError("收藏数记录超过单个压缩包支持的大小。")
                    archive.writestr(_part_name(part), content + finish)
        if output.tell() > MAX_FILE_BYTES:
            raise ValueError("收藏数 ZIP 压缩包超过 128 MiB。")
        return output.getvalue()


def _share_info(exported_at, records, failures):
    record_count, oldest_checked_at, newest_checked_at = records
    failure_count, oldest_failed_at, newest_failed_at = failures
    return {
        "record_count": record_count,
        "oldest_checked_at": oldest_checked_at,
        "newest_checked_at": newest_checked_at,
        "failure_count": failure_count,
        "oldest_failed_at": oldest_failed_at,
        "newest_failed_at": newest_failed_at,
        "exported_at": exported_at,
        "client_version": APP_VERSION,
    }


def _export(favorites_path, *, allow_archive):
    path = Path(favorites_path).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        exported_at = datetime.now(timezone.utc).isoformat()
        prefix = _encode_json({"format": FORMAT, "version": VERSION, "exported_at": exported_at})[:-1]
        raw = _write_json_snapshot(db, prefix)
        if raw is None:
            if not allow_archive:
                raise ValueError("收藏数 JSON 文件超过 128 MiB，请改用压缩包导出。")
            raw = _write_zip_snapshot(db, prefix)
        records = db.execute("SELECT COUNT(*),MIN(checked_at),MAX(checked_at) FROM favorites").fetchone()
        failures = db.execute("SELECT COUNT(*),MIN(failed_at),MAX(failed_at) FROM collection_failures").fetchone()
    return raw, records[0], _share_info(exported_at, records, failures)


def export_snapshot(favorites_path):
    raw, count, _ = _export(favorites_path, allow_archive=False)
    return raw, count


def export_transfer(favorites_path):
    return _export(favorites_path, allow_archive=True)


def snapshot_share_info(raw):
    """Describe the exact exported snapshot without adding fields to its format."""
    payload = json.loads(raw)
    times = [item["checked_at"] for item in payload["records"]]
    failed_times = [item["failed_at"] for item in payload.get("failures", [])]
    return _share_info(payload["exported_at"], (len(times), min(times, default=None), max(times, default=None)),
                       (len(failed_times), min(failed_times, default=None), max(failed_times, default=None)))


def snapshot_parts(raw):
    """Read the legacy JSON or each validated JSON segment from an export archive."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_FILE_BYTES:
        raise ValueError("请选择不超过 128 MiB 的收藏数文件。")
    if not raw.startswith(ZIP_SIGNATURE):
        yield parse_snapshot(raw)
        return

    bad_archive = "收藏数 ZIP 压缩包损坏或格式不受支持，请重新导出。"
    if len(raw) < ZIP_END.size:
        raise ValueError(bad_archive)
    signature, disk, directory_disk, disk_parts, parts, directory_size, directory_at, comment = ZIP_END.unpack_from(raw, len(raw) - ZIP_END.size)
    if (signature != b"PK\x05\x06" or disk or directory_disk or comment or disk_parts != parts
            or not 0 < parts <= MAX_ZIP_PARTS or not 0 < directory_size <= parts * 256
            or directory_at + directory_size != len(raw) - ZIP_END.size):
        raise ValueError(bad_archive)

    exported_at = None
    last_gid = {"records": 0, "failures": 0}
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) != parts or members[0].header_offset != 0:
                raise ValueError(bad_archive)
            for number, member in enumerate(members, 1):
                if (member.orig_filename != _part_name(number) or member.flag_bits & 1
                        or member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or not 0 < member.file_size <= MAX_PART_BYTES):
                    raise ValueError(bad_archive)
                payload = parse_snapshot(archive.read(member))
                if exported_at is None:
                    exported_at = payload["exported_at"]
                if payload["version"] != VERSION or payload["exported_at"] != exported_at:
                    raise ValueError("收藏数分卷的格式或导出时间不一致。")
                for kind, previous in last_gid.items():
                    for item in payload[kind]:
                        if item["gid"] <= previous:
                            raise ValueError("收藏数分卷的作品 ID 重复或未按顺序排列。")
                        previous = item["gid"]
                    last_gid[kind] = previous
                yield payload
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError) as error:
        raise ValueError(bad_archive) from error


def _insert_records(db, records, own_id):
    def values():
        for item in records:
            collector_id = item.get("collector_id", "")
            origin = "unknown" if not collector_id else "own" if collector_id == own_id else "other"
            yield (item["gid"], item["favorite_count"], item["checked_at"], item["source"], collector_id, item.get("collector_name", ""), origin)
    db.executemany("INSERT INTO incoming_favorites VALUES(?,?,?,?,?,?,?)", values())


def _summary(db):
    row = db.execute(f"""
        SELECT COUNT(*),
               SUM(f.gid IS NULL),
               SUM(f.gid IS NOT NULL AND ({ACCEPT_UPDATE})),
               SUM(f.gid IS NOT NULL AND i.origin_kind!='other' AND i.checked_at<=f.checked_at),
               SUM(f.gid IS NOT NULL AND (i.origin_kind='other' OR i.checked_at>f.checked_at) AND i.favorite_count<=f.favorite_count),
               SUM(i.origin_kind='own'),SUM(i.origin_kind='other'),SUM(i.origin_kind='unknown')
        FROM incoming_favorites AS i LEFT JOIN main.favorites AS f ON f.gid=i.gid
    """).fetchone()
    total, added, updated, older, not_increased, own, other, unknown = (value or 0 for value in row)
    return {"total": total, "added": added, "updated": updated, "kept": older + not_increased, "kept_older_or_equal_time": older, "kept_count_not_increased": not_increased, "own_records": own, "other_records": other, "unknown_records": unknown}


def _prepare_incoming(db, parts):
    own_id = read_identity(db)["collector_id"]
    db.execute("""CREATE TEMP TABLE incoming_favorites(
        gid INTEGER PRIMARY KEY,favorite_count INTEGER NOT NULL,checked_at INTEGER NOT NULL,source TEXT NOT NULL,
        collector_id TEXT NOT NULL,collector_name TEXT NOT NULL,origin_kind TEXT NOT NULL)
    """)
    db.execute("""CREATE TEMP TABLE incoming_failures(
        gid INTEGER PRIMARY KEY,token TEXT NOT NULL,source TEXT NOT NULL,failed_at INTEGER NOT NULL,
        attempts INTEGER NOT NULL,error TEXT NOT NULL)
    """)
    exported_at = None
    for payload in parts:
        exported_at = payload.get("exported_at")
        _insert_records(db, payload["records"], own_id)
        db.executemany("INSERT INTO incoming_failures VALUES(?,?,?,?,?,?)",
                       ((item["gid"],item["token"],item["source"],item["failed_at"],item["attempts"],FAILURE_REASONS[item["reason"]])
                        for item in payload["failures"]))

    db.execute(f"""CREATE TEMP TABLE accepted_favorites AS
        SELECT i.* FROM incoming_favorites AS i LEFT JOIN main.favorites AS f ON f.gid=i.gid
        WHERE f.gid IS NULL OR ({ACCEPT_UPDATE})
    """)
    db.execute("CREATE UNIQUE INDEX accepted_favorite_gid ON accepted_favorites(gid)")
    # Compare failures with the successful snapshot that the merge will retain.
    db.execute("""CREATE TEMP TABLE accepted_failures AS
        SELECT i.* FROM incoming_failures AS i
        LEFT JOIN main.favorites AS f ON f.gid=i.gid
        LEFT JOIN accepted_favorites AS a ON a.gid=i.gid
        LEFT JOIN main.collection_failures AS e ON e.gid=i.gid
        WHERE i.failed_at>COALESCE(a.checked_at,f.checked_at,0)
          AND (e.gid IS NULL OR i.failed_at>e.failed_at)
    """)
    db.execute("CREATE UNIQUE INDEX accepted_failure_gid ON accepted_failures(gid)")
    return exported_at


def _failure_summary(db):
    row = db.execute("""SELECT COUNT(*),
        SUM(a.gid IS NOT NULL AND e.gid IS NULL),SUM(a.gid IS NOT NULL AND e.gid IS NOT NULL),
        SUM(i.failed_at<=COALESCE(s.checked_at,f.checked_at,0)),
        SUM(i.failed_at>COALESCE(s.checked_at,f.checked_at,0) AND e.gid IS NOT NULL AND e.failed_at>=i.failed_at)
        FROM incoming_failures AS i
        LEFT JOIN accepted_failures AS a ON a.gid=i.gid
        LEFT JOIN main.collection_failures AS e ON e.gid=i.gid
        LEFT JOIN main.favorites AS f ON f.gid=i.gid
        LEFT JOIN accepted_favorites AS s ON s.gid=i.gid
    """).fetchone()
    total, added, updated, newer_success, newer_failure = (value or 0 for value in row)
    return {"total":total,"added":added,"updated":updated,"kept":newer_success+newer_failure,
            "kept_newer_success":newer_success,"kept_newer_or_equal_failure":newer_failure}


def preview_snapshot(favorites_path, catalog_path, records, failures=()):
    return _preview(favorites_path, catalog_path, ({"records": records, "failures": failures},))[0]


def preview_transfer(favorites_path, catalog_path, raw):
    return _preview(favorites_path, catalog_path, snapshot_parts(raw))


def _preview(favorites_path, catalog_path, parts):
    path = Path(favorites_path).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        db.execute("ATTACH DATABASE ? AS catalog", (Path(catalog_path).resolve().as_uri() + "?mode=ro",))
        db.execute("PRAGMA temp_store=FILE")
        db.execute("BEGIN")
        exported_at = _prepare_incoming(db, parts)
        result = _summary(db)
        result["failures"] = _failure_summary(db)
        result["missing_catalog"] = db.execute("SELECT COUNT(*) FROM (SELECT gid FROM incoming_favorites UNION SELECT gid FROM incoming_failures) AS i LEFT JOIN catalog.gallery AS g ON g.gid=i.gid WHERE g.gid IS NULL").fetchone()[0]
    return result, exported_at


def merge_snapshot(favorites_path, records, failures=()):
    return _merge(favorites_path, ({"records": records, "failures": failures},))


def merge_transfer(favorites_path, raw):
    return _merge(favorites_path, snapshot_parts(raw))


def _merge(favorites_path, parts):
    with closing(sqlite3.connect(favorites_path, timeout=30)) as db:
        try:
            db.execute("PRAGMA temp_store=FILE")
            db.execute("BEGIN IMMEDIATE")
            _prepare_incoming(db, parts)
            result = _summary(db)
            result["failures"] = _failure_summary(db)
            db.execute("""INSERT INTO favorites(gid,favorite_count,checked_at,source,collector_id,collector_name)
                SELECT gid,favorite_count,checked_at,source,collector_id,collector_name FROM accepted_favorites WHERE 1
                ON CONFLICT(gid) DO UPDATE SET favorite_count=excluded.favorite_count,checked_at=excluded.checked_at,
                    source=excluded.source,collector_id=excluded.collector_id,collector_name=excluded.collector_name
            """)
            # Keep failures newer than the imported success, and all rejected records' failures.
            db.execute("""DELETE FROM collection_failures WHERE EXISTS(
                SELECT 1 FROM accepted_favorites AS i WHERE i.gid=collection_failures.gid AND i.checked_at>=collection_failures.failed_at
            )""")
            db.execute("""INSERT INTO collection_failures(gid,token,source,failed_at,error,attempts,job_id)
                SELECT gid,token,source,failed_at,error,attempts,0 FROM accepted_failures WHERE 1
                ON CONFLICT(gid) DO UPDATE SET token=excluded.token,source=excluded.source,
                    failed_at=excluded.failed_at,error=excluded.error,attempts=excluded.attempts
            """)
            db.commit()
        except Exception:
            db.rollback()
            raise
    return result
