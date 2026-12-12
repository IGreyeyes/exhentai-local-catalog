"""Signed, anonymous, independently compressed blocks for public downloads."""
from compression import zstd
import hashlib
import itertools
import json
import struct

from favorite_transfer import FAILURE_REASONS, portable_failure_reason

HOSTS = ("e-hentai.org", "exhentai.org")
REASONS = ("unavailable", "network", "access", "parse", "unknown")
BLOCK = 8192
# gid, kind (0 withdrawal, 1 success, 2 failure), time, host, count/token, ratings/attempts, reason
FIELDS = "QBQBQQB"
HEADER = struct.Struct("<II")
MAGIC = b"EXSYNC01"
LIMIT = 2**63 - 1


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def verify(envelope, key):
    try:
        from nacl.signing import VerifyKey
        from nacl.exceptions import BadSignatureError
    except ImportError:
        raise ValueError("缺少同步验签依赖 PyNaCl，请安装后重试。") from None
    try:
        info = envelope["manifest"]
        VerifyKey(bytes.fromhex(key)).verify(
            canonical(info), bytes.fromhex(envelope["signature"]))
        if info["format"] != 1:
            raise ValueError
        return info
    except (TypeError, ValueError, KeyError, BadSignatureError):
        raise ValueError("发布清单签名或格式不正确，未修改本地数据。") from None


def public_rows(db):
    # A successful snapshot takes precedence over a later unsuccessful refresh.
    rows = db.execute("""SELECT f.gid,1,f.checked_at,f.source,f.favorite_count,r.rating_count,NULL
        FROM favorites f LEFT JOIN rating_counts r
        ON r.gid=f.gid AND r.checked_at=f.checked_at AND r.source=f.source
        UNION ALL SELECT e.gid,2,e.failed_at,e.source,e.token,e.attempts,e.error
        FROM collection_failures e WHERE NOT EXISTS(SELECT 1 FROM favorites f WHERE f.gid=e.gid)
        ORDER BY 1""")
    for gid, kind, stamp, host, value, second, error in rows:
        if kind == 1:
            yield gid, kind, stamp, HOSTS.index(host), value, 0 if second is None else second + 1, 0
        else:
            token = int(value, 16) + 1 if value and len(value) == 10 else 0
            yield gid, kind, stamp, HOSTS.index(host), token, second, REASONS.index(portable_failure_reason(error))


def differences(before, after):
    old = next(before, None)
    for row in after:
        while old and old[0] < row[0]:
            yield (old[0], 0, 0, 0, 0, 0, 0)
            old = next(before, None)
        if row != old:
            yield row
        if old and old[0] == row[0]:
            old = next(before, None)
    while old:
        yield (old[0], 0, 0, 0, 0, 0, 0)
        old = next(before, None)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_pack(path, rows, progress=lambda n: None):
    counts = [0, 0, 0]
    with path.open("wb") as stream:
        stream.write(MAGIC)
        for batch in itertools.batched(rows, BLOCK):
            n = len(batch)
            for row in batch:
                counts[row[1]] += 1
            columns = zip(*batch, strict=True)
            raw = b"".join(struct.pack(f"<{n}{fmt}", *column)
                           for fmt, column in zip(FIELDS, columns, strict=True))
            encoded = zstd.compress(raw, level=6)
            stream.write(HEADER.pack(n, len(encoded)))
            stream.write(encoded)
            progress(sum(counts))
    return dict(bytes=path.stat().st_size, sha256=digest(path), records=sum(counts),
                successes=counts[1], failures=counts[2], removed=counts[0])


def read_pack(path):
    with path.open("rb") as stream:
        if stream.read(len(MAGIC)) != MAGIC:
            raise ValueError("同步包格式不匹配。")
        previous = 0
        while prefix := stream.read(HEADER.size):
            n, length = HEADER.unpack(prefix)
            if not 0 < n <= BLOCK or not 0 < length <= BLOCK * 48:
                raise ValueError("同步数据块大小异常。")
            decoder = zstd.ZstdDecompressor()
            expected = n * struct.calcsize("<" + FIELDS)
            raw = decoder.decompress(stream.read(length), expected + 1)
            if len(raw) != expected or not decoder.eof or decoder.unused_data:
                raise ValueError("同步数据块不完整。")
            columns, offset = [], 0
            for fmt in FIELDS:
                column = struct.Struct(f"<{n}{fmt}")
                columns.append(column.unpack_from(raw, offset))
                offset += column.size
            for row in zip(*columns):
                gid, kind, stamp, host, value, extra, reason = row
                if not (previous < gid <= LIMIT and kind <= 2 and host < len(HOSTS)
                        and (not kind or 0 < stamp <= 253402300799)
                        and value <= LIMIT and extra <= LIMIT + (kind == 1)
                        and (kind != 2 or value <= 2**40 and reason < len(REASONS))):
                    raise ValueError("同步记录字段或顺序不正确。")
                previous = gid
                yield row


def decode(row):
    gid, kind, stamp, host, value, second, reason = row
    if kind == 1:
        return gid, value, stamp, HOSTS[host], second - 1 if second else None
    token = f"{value - 1:010x}" if value else ""
    return gid, token, HOSTS[host], stamp, "在线同步：" + FAILURE_REASONS[REASONS[reason]].split("：")[-1], second
