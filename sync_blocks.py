"""Reusable N catalog columns. Only signed public fields leave the publisher."""
from compression import zstd
from contextlib import ExitStack
import hashlib
import json
import re

from nh_api import integer
from sync_pack import digest

# Order is identical to the ten payload fields in EXCH170 nh_catalog rows.
COLUMNS = (
    "coalesce(d.english,w.title,''),coalesce(d.japanese,w.jp,''),coalesce(w.pages,0)",
    "coalesce(w.lang,''),coalesce(w.artist,''),coalesce(w.circle,''),coalesce(d.tags,'{}')",
    "d.uploaded",
    "coalesce(d.status,'archive')='unavailable',c.path",
)
WIDTHS = (3, 4, 1, 2)
DATE = 2
MAX_ID = 999_999_999_999
SPAN = 32768
MAX_BLOCKS = 64
MAX_LINE = 256 * 1024
ENCODING = "columns-v1"


def catalog_rows(db, where="", args=()):
    return db.execute(f"""SELECT w.id,0,{','.join(COLUMNS)} FROM nh.works w
        LEFT JOIN nh.nh_details d ON d.id=w.id LEFT JOIN nh.nh_covers c ON c.id=w.id
        {where} ORDER BY w.id""", args)


def _columns(db, schema, low, high, groups):
    # SQLite serializes just the public projection, in a deterministic ID order.
    # A client stores canonical CDN URLs while old catalogs can store relative paths.
    columns = (*COLUMNS[:-1], "coalesce(d.status,'archive')='unavailable',substr(c.path,instr(c.path,'galleries/'))")
    expr = ",".join(f"json_array(w.id,{columns[n]})" for n in groups)
    return db.execute(f"""SELECT {expr} FROM {schema}.works w
        LEFT JOIN {schema}.nh_details d ON d.id=w.id LEFT JOIN {schema}.nh_covers c ON c.id=w.id
        WHERE w.id BETWEEN ? AND ? ORDER BY w.id""", (low, high))


def _line(value):
    return value.encode("utf-8") + b"\n"


def _header(high, group):
    return f"EXCL189 {high} {group}\n".encode()


def build(db, root, full, progress):
    """Regenerate ID/date columns even when the old pre-repair snapshot is gone."""
    largest = db.execute("SELECT max(id) FROM nh.works").fetchone()[0]
    span = SPAN
    while largest > MAX_BLOCKS * span:
        span *= 2
    ranges = []
    paths = [root / f"catalog-{n}.tmp" for n in range(len(COLUMNS))]
    total = 0
    try:
        for low in range(1, largest + 1, span):
            high = low + span - 1
            if high >= largest:
                high = MAX_ID
            count = 0
            sums = [hashlib.sha256() for _ in COLUMNS]
            with ExitStack() as stack:
                outputs = [stack.enter_context(zstd.open(p, "wb", level=5)) for p in paths]
                for n, out in enumerate(outputs):
                    out.write(_header(high, n))
                for values in _columns(db, "nh", low, high, range(len(COLUMNS))):
                    for out, h, value in zip(outputs, sums, values):
                        raw = _line(value)
                        h.update(raw)
                        out.write(raw)
                    count += 1
                    total += 1
                    if total % 2048 == 0:
                        progress(total)
            groups = []
            for path, h in zip(paths, sums):
                sha = digest(path)
                groups.append(dict(bytes=path.stat().st_size, sha256=sha, plain=h.hexdigest()))
                target = root / sha
                if target.is_file() and digest(target) == sha:
                    path.unlink()
                else:
                    path.replace(target)
            ranges.append(dict(end=high, records=count, groups=groups))
        progress(total)
        if total != full["records"]:
            raise ValueError("N 站分块与目录条数不一致。")
        return dict(encoding=ENCODING, version=full["version"], ranges=ranges)
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


def valid(feed):
    blocks = feed.get("blocks")
    if not isinstance(blocks, dict) or blocks.get("encoding") != ENCODING:
        return False
    full = feed["full"]
    ranges = blocks.get("ranges")
    if (full.get("channel") != "nh_catalog" or blocks.get("version") != full["version"]
            or not isinstance(ranges, list) or not 1 <= len(ranges) <= MAX_BLOCKS):
        return False
    last = total = 0
    for block in ranges:
        if (not isinstance(block, dict) or not integer(block.get("end"), last+1, MAX_ID)
                or not integer(block.get("records"), 0, block["end"]-last)
                or not isinstance(block.get("groups"), list) or len(block["groups"]) != len(COLUMNS)):
            return False
        for group in block["groups"]:
            if (not isinstance(group, dict) or not integer(group.get("bytes"), 1, 1024**3)
                    or not all(isinstance(group.get(k), str) and re.fullmatch("[a-f0-9]{64}", group[k])
                               for k in ("plain", "sha256"))):
                return False
        last = block["end"]
        total += block["records"]
    return last == MAX_ID and total == full["records"]


def packages(blocks):
    for block in blocks["ranges"]:
        for n, group in enumerate(block["groups"]):
            yield dict(group, channel="nh_catalog", version=blocks["version"], base=0,
                       records=block["records"], encoding=ENCODING, end=block["end"], column=n)


def compare(db, blocks, progress):
    """Compare locally. Never send catalog rows, IDs or hashes in a check request."""
    need = set()
    low = 1
    done = 0
    for block in blocks["ranges"]:
        sums = [hashlib.sha256() for _ in COLUMNS]
        for values in _columns(db, "main", low, block["end"], range(len(COLUMNS))):
            for h, value in zip(sums, values):
                h.update(_line(value))
            done += 1
            if done % 2048 == 0:
                progress(done)
        for n, (h, group) in enumerate(zip(sums, block["groups"])):
            if h.hexdigest() != group["plain"]:
                need.add((block["end"], n))
        low = block["end"] + 1
    progress(done)
    return [p for p in packages(blocks) if (p["end"], p["column"]) in need]


def read_range(db, files, block, low, progress):
    """Recheck all reused columns under the merge transaction before committing."""
    high = block["end"]
    paths = {n: files[high, n] for n in range(len(COLUMNS)) if (high, n) in files}
    keep = [n for n in range(len(COLUMNS)) if n not in paths]
    sums = [hashlib.sha256() for _ in COLUMNS]
    local = _columns(db, "nh", low, high, keep) if keep else None
    last = low - 1
    with ExitStack() as stack:
        streams = {n: stack.enter_context(zstd.open(path, "rb")) for n, path in paths.items()}
        if any(s.readline(100) != _header(high, n) for n, s in streams.items()):
            raise ValueError("N 站分块的编号范围或列类型不匹配。")
        for i in range(block["records"]):
            if i % 2048 == 0:
                progress(i)
            values = next(local, None) if local is not None else ()
            if values is None:
                raise ValueError("本地 N 站目录在核对后发生变化，请重新检查。")
            raw = {n: _line(value) for n, value in zip(keep, values)}
            for n, stream in streams.items():
                line = stream.readline(MAX_LINE + 1)
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    raise ValueError("N 站分块记录过长或不完整。")
                raw[n] = line
            for n, h in enumerate(sums):
                h.update(raw[n])
            if not paths:
                continue
            if paths.keys() == {DATE}:
                # Reused metadata already has a signed digest. Avoid parsing titles,
                # tags and covers for every work during a large date repair.
                pair = json.loads(raw[DATE].decode("utf-8"))
                if (not isinstance(pair, list) or len(pair)!=2 or not integer(pair[0],last+1,high)
                        or not raw[0].startswith(f"[{pair[0]},".encode())):
                    raise ValueError("日期分块与本地作品编号不一致。")
                last = pair[0]
                if pair[1] is not None:
                    yield [pair[0],0,pair[1]]
                continue
            row = []
            for n, width in enumerate(WIDTHS):
                item = json.loads(raw[n].decode("utf-8"))
                if (not isinstance(item, list) or len(item) != width + 1
                        or not integer(item[0], last+1, high) or row and row[0] != item[0]):
                    raise ValueError("N 站分块的作品编号或列数不一致。")
                if not row:
                    row = [item[0], 0]
                row.extend(item[1:])
            last = row[0]
            yield row
        if any(s.read(1) for s in streams.values()) or local is not None and next(local, None) is not None:
            raise ValueError("N 站分块条数与清单不一致，请重新检查。")
        if any(h.hexdigest() != g["plain"] for h, g in zip(sums, block["groups"])):
            raise ValueError("N 站分块或本地资料已变化，请重新检查。")
