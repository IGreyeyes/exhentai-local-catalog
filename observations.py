"""Keep actual measurements (including zero) in the database that owns them."""
import hashlib


def install_versions(db, nh):
    """Counters advance in the same transaction as the relevant measurements."""
    fields = ({"native": ("nh_details", ("favorites","checked_at")),
               "uploaded": ("nh_details", ("uploaded",)),
               "covers": ("nh_covers", ("path",))} if nh else
              {"favorites": ("favorites", ("favorite_count","checked_at")),
               "ratings": ("rating_counts", ("rating_count",))})
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS search_changes(name TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
        for name,(table,columns) in fields.items():
            db.execute("INSERT OR IGNORE INTO search_changes VALUES(?,0)",(name,))
            changed = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in columns)
            present = " OR ".join(f"NEW.{c} IS NOT NULL" for c in columns)
            for event, condition in (("insert", "WHEN "+present), ("delete",""), ("update","WHEN "+changed)):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS version_{name}_{event} AFTER {event} ON {table}
                    {condition} BEGIN UPDATE search_changes SET revision=revision+1 WHERE name='{name}'; END""")


def versions(db, native=False):
    changes = dict(db.execute("SELECT name,revision FROM collected.search_changes"))
    if native:
        changes.update(db.execute("SELECT name,revision FROM nh.search_changes"))
        changes["works"] = db.execute("SELECT coalesce(max(seq),0) FROM nh.nh_dirty").fetchone()[0]
        changes["links"] = db.execute("SELECT value FROM cx.meta WHERE key='view_id'").fetchone()
        changes["links"] = changes["links"][0] if changes["links"] else ""
    return changes


def snapshot(values):
    return hashlib.blake2s(repr(values).encode(), digest_size=12).hexdigest()


def install(db, *, nh=False):
    # The trigger covers collection, offline import and signed subscription merges.
    # Seed once from the original timestamps, never from the time of migration.
    table, column, item = ("nh_details", "favorites", "id") if nh else ("favorites", "favorite_count", "gid")
    install_versions(db, nh)
    trigger = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='observe_update'").fetchone()
    if trigger and (not nh or "UPDATE OF" in trigger[0].upper()):
        db.execute("CREATE INDEX IF NOT EXISTS observed_at ON favorite_history(stamp)")
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS favorite_history(
            id INTEGER NOT NULL, stamp INTEGER NOT NULL, amount INTEGER NOT NULL CHECK(amount>=0),
            PRIMARY KEY(id,stamp)) WITHOUT ROWID""")
        db.execute("CREATE INDEX IF NOT EXISTS observed_at ON favorite_history(stamp)")
        if trigger:
            # A date repair or deferred tag lookup must not replay an old observation.
            db.execute("DROP TRIGGER observe_update")
        else:
            db.execute(f"""INSERT OR IGNORE INTO favorite_history
                SELECT {item},checked_at,{column} FROM {table}
                WHERE checked_at>0 AND {column} IS NOT NULL""")
        for event in ("insert", "update"):
            when = "UPDATE OF favorites,checked_at" if nh and event=="update" else event
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS observe_{event} AFTER {when} ON {table}
                WHEN NEW.checked_at>0 AND NEW.{column} IS NOT NULL
                BEGIN
                    INSERT INTO favorite_history VALUES(NEW.{item},NEW.checked_at,NEW.{column})
                    ON CONFLICT(id,stamp) DO UPDATE SET amount=excluded.amount;
                END""")


def history(db, schema, item, days, now):
    if not item:
        return []
    rows = db.execute(f"""SELECT stamp,amount FROM {schema}.favorite_history
        WHERE id=? AND stamp>=? AND stamp<=? ORDER BY stamp""",
                      (item, now-days*86400, now))
    return [{"at": stamp, "count": value} for stamp, value in rows]
