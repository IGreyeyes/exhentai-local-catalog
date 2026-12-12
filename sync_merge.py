"""Apply verified subscriptions and their cursor in a single library transaction."""
import itertools
import json
import time

from sync_pack import BLOCK, decode, read_pack


def setting(db, key, default):
    row = db.execute("SELECT value FROM app_settings WHERE key=?", ("subscription_" + key,)).fetchone()
    return json.loads(row[0]) if row else default


def save(db, key, value):
    db.execute("INSERT OR REPLACE INTO app_settings VALUES(?,?)", ("subscription_" + key, json.dumps(value)))


def _undo(db, gids):
    # Never retract a record which has since been overwritten by a local user.
    db.execute("""DELETE FROM collection_failures WHERE job_id=0 AND gid IN (
        SELECT t.gid FROM subscription_applied t JOIN collection_failures e USING(gid)
        WHERE t.kind=2 AND t.stamp=e.failed_at AND t.gid IN (""" + gids + "))")
    match = """SELECT t.gid FROM subscription_applied t JOIN favorites f USING(gid)
        WHERE t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' AND t.gid IN (""" + gids + ")"
    db.execute("DELETE FROM rating_counts WHERE gid IN (" + match + ")")
    db.execute("CREATE TEMP TABLE revert AS SELECT * FROM subscription_applied WHERE gid IN (" + match + ")")
    db.execute("DELETE FROM favorites WHERE gid IN (SELECT gid FROM revert)")
    db.execute("""INSERT INTO favorites SELECT gid,old_count,old_stamp,host,owner,name FROM revert WHERE old_stamp IS NOT NULL""")
    db.execute("""INSERT INTO rating_counts SELECT gid,ratings,old_stamp,host FROM revert WHERE ratings IS NOT NULL""")
    db.execute("DROP TABLE revert")
    db.execute("DELETE FROM subscription_applied WHERE gid IN (" + gids + ")")


def _incoming(row):
    if row[1] == 1:
        gid, count, stamp, host, rating = decode(row)
        return gid, 1, stamp, host, count, rating, "", 0, ""
    gid, token, host, stamp, error, attempts = decode(row)
    return gid, row[1], stamp, host, None, None, token, attempts, error


def _batch(db, rows, failures, correction):
    db.execute("DELETE FROM incoming")
    db.executemany("INSERT INTO incoming VALUES(?,?,?,?,?,?,?,?,?)", map(_incoming, rows))
    if correction:
        _undo(db, "SELECT gid FROM incoming")
    elif any(row[1] == 0 for row in rows):
        _undo(db, "SELECT gid FROM incoming WHERE kind=0")
    db.execute("""DELETE FROM incoming WHERE kind=0 OR (kind=1 AND EXISTS(
        SELECT 1 FROM favorites f WHERE f.gid=incoming.gid AND f.checked_at>=incoming.stamp))""")
    db.execute("""DELETE FROM incoming WHERE kind=2 AND (? OR gid IN
        (SELECT e.gid FROM incoming i JOIN collection_failures e ON e.gid=i.gid)
        OR EXISTS(SELECT 1 FROM favorites f WHERE f.gid=incoming.gid))""", (not failures,))
    count, updates, failed = db.execute("""SELECT count(*),count(f.gid),coalesce(sum(i.kind=2),0)
        FROM incoming i LEFT JOIN favorites f USING(gid)""").fetchone()
    # Keep the pre-subscription value through successive updates, not a second copy of the full library.
    db.execute("""INSERT OR REPLACE INTO subscription_applied
        SELECT i.gid,i.kind,i.stamp,
        CASE WHEN t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' THEN t.old_count ELSE f.favorite_count END,
        CASE WHEN t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' THEN t.old_stamp ELSE f.checked_at END,
        CASE WHEN t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' THEN t.host ELSE f.source END,
        CASE WHEN t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' THEN t.owner ELSE f.collector_id END,
        CASE WHEN t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' THEN t.name ELSE f.collector_name END,
        CASE WHEN t.kind=1 AND t.stamp=f.checked_at AND f.collector_id='' THEN t.ratings ELSE r.rating_count END
        FROM incoming i LEFT JOIN favorites f USING(gid) LEFT JOIN subscription_applied t USING(gid)
        LEFT JOIN rating_counts r ON r.gid=f.gid AND r.source=f.source AND r.checked_at=f.checked_at""")
    db.execute("""INSERT OR REPLACE INTO favorites SELECT gid,amount,stamp,host,'','' FROM incoming WHERE kind=1""")
    db.execute("DELETE FROM rating_counts WHERE gid IN (SELECT gid FROM incoming WHERE kind=1)")
    db.execute("""INSERT INTO rating_counts SELECT gid,rating,stamp,host FROM incoming WHERE rating IS NOT NULL""")
    db.execute("""DELETE FROM collection_failures WHERE gid IN (SELECT gid FROM incoming WHERE kind=1)""")
    db.execute("""INSERT INTO collection_failures SELECT gid,token,host,stamp,error,attempts,0 FROM incoming WHERE kind=2""")
    return count - updates - failed, updates, failed


def apply_packs(db, packages, source, previous, failures, progress):
    db.execute("BEGIN IMMEDIATE")
    if setting(db, "cursor", {}) != previous:
        raise ValueError("资料库版本已变化，请重新检查更新。")
    db.execute("""CREATE TABLE IF NOT EXISTS subscription_applied(
        gid INTEGER PRIMARY KEY, kind, stamp, old_count, old_stamp, host, owner, name, ratings)""")
    if previous.get("source") != source:
        db.execute("DELETE FROM subscription_applied")
    db.execute("""CREATE TEMP TABLE incoming(gid INTEGER PRIMARY KEY,kind,stamp,host,amount,rating,token,attempts,error)""")
    added = updated = failed = done = 0
    total = sum(meta["records"] for _, meta in packages)
    for path, meta in packages:
        progress(done, total)
        start = done
        full_reset = meta["base"] == 0 and meta["correction"]
        if full_reset:
            _undo(db, "SELECT gid FROM subscription_applied")
        for batch in itertools.batched(read_pack(path), BLOCK):
            a, u, f = _batch(db, batch, failures, meta["correction"] and not full_reset)
            added += a
            updated += u
            failed += f
            done += len(batch)
            progress(done, total)
        if done - start != meta["records"]:
            raise ValueError("同步包记录数与清单不一致。")
    result = dict(source=source, version=packages[-1][1]["version"], failures=failures,
                  added=added, updated=updated, failed=failed, skipped=done-added-updated-failed,
                  time=int(time.time()))
    save(db, "cursor", result)
    return result
