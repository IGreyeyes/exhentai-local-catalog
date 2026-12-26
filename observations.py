"""Keep actual measurements (including zero) in the database that owns them."""


def install(db, *, nh=False):
    # The trigger covers collection, offline import and signed subscription merges.
    # Seed once from the original timestamps, never from the time of migration.
    table, column, item = ("nh_details", "favorites", "id") if nh else ("favorites", "favorite_count", "gid")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='observe_update'").fetchone():
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS favorite_history(
            id INTEGER NOT NULL, stamp INTEGER NOT NULL, amount INTEGER NOT NULL CHECK(amount>=0),
            PRIMARY KEY(id,stamp)) WITHOUT ROWID""")
        db.execute(f"""INSERT OR IGNORE INTO favorite_history
            SELECT {item},checked_at,{column} FROM {table}
            WHERE checked_at>0 AND {column} IS NOT NULL""")
        for event in ("insert", "update"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS observe_{event} AFTER {event} ON {table}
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
