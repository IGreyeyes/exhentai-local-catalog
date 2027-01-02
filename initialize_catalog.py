"""Validate the imported catalog and add indexes for local searches."""

from contextlib import closing
from datetime import datetime, timezone
import argparse
import json
import sqlite3
import time

from prepare_database import DEFAULT_DATABASE, inspect_database

RATING_INDEX = """gallery(CAST(rating AS REAL) DESC, gid DESC)
    WHERE removed=0 AND replaced=0 AND expunged=0"""


def initialize(path=DEFAULT_DATABASE, progress=None, step=None, *, cancelled=None, archive_sha256=None):
    inspect_database(path)
    started = time.monotonic()
    with closing(sqlite3.connect(path)) as db:
        if cancelled:
            db.set_progress_handler(lambda: int(cancelled()), 20000)
        print("Checking SQLite integrity...", flush=True)
        if step: step(2, "检查 SQLite 完整性")
        if progress: progress("检查 SQLite 完整性")
        check = [row[0] for row in db.execute("PRAGMA quick_check")]
        if check != ["ok"]:
            raise ValueError("作品目录未通过 SQLite 完整性检查，请核对压缩包。")
        db.execute("PRAGMA cache_size=-65536")
        for index, name, message, definition in (
            (3, "local_tid_gid", "建立标签查询索引", "gid_tid(tid, gid)"),
            (4, "local_posted_gid", "建立发布时间索引", "gallery(posted DESC, gid DESC)"),
            (4, "local_active_rating", "建立平均评分索引", RATING_INDEX),
        ):
            print(f"Preparing {name}...", flush=True)
            if step: step(index, message)
            if progress: progress(message)
            db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {definition}")
            db.commit()
        print("Updating query planner statistics...", flush=True)
        if step: step(5, "更新统计并清点作品记录")
        if progress: progress("更新查询统计并清点作品记录")
        db.execute("ANALYZE")
        db.commit()
        row = db.execute("SELECT COUNT(*), MIN(posted), MAX(posted), SUM(removed != 0), SUM(replaced != 0), SUM(expunged != 0) FROM gallery").fetchone()
        report = {
            "gallery_count": row[0],
            "tag_count": db.execute("SELECT COUNT(*) FROM tag").fetchone()[0],
            "earliest_posted": row[1],
            "latest_posted": row[2],
            "removed_count": row[3],
            "replaced_count": row[4],
            "expunged_count": row[5],
            "prepared_at": datetime.now(timezone.utc).isoformat(),
            "size_bytes": path.stat().st_size,
            "has_favorites": False,
            "source_url": "https://github.com/URenko/e-hentai-db/releases/tag/nightly",
        }
    if archive_sha256:
        report["archive_sha256"] = archive_sha256
    path.with_name("catalog_info.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)
    print(f"Ready in {time.monotonic() - started:.1f}s", flush=True)
    return report


if __name__ == "__main__":
    initialize()
