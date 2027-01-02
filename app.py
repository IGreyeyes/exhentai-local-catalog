"""Read-only local catalog search. Uses only the Python standard library."""

from bisect import bisect_left
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
import argparse
import base64
import binascii
import hashlib
import json
import math
import os
import re
import secrets
import select
import socket
import sqlite3
import threading
import time

from prepare_database import DEFAULT_DATABASE, inspect_database
from translations import SEARCH_ALIASES, Translations
from favorites import Collector, FavoriteStore, JOIN_FAVORITES, JOIN_RATINGS, gallery_url
from maintenance import LibraryMaintenance, MaintenanceManager, recover_import
from covers import CoverCache, CoverUnavailable, download_public_cover, normalize_cover_url, normalize_nh_cover
from client_version import APP_VERSION
from credentials import export_credentials, import_credentials
from favorite_transfer import JSON_SUFFIX, MAX_FILE_BYTES, ZIP_SIGNATURE, ZIP_SUFFIX
from collector_identity import MAX_IDENTITY_BYTES, parse_identity
from subscription import Subscription
from sync_publisher import configured_publisher
from network_settings import NetworkSettings
import nh_catalog
import observations
import dual_search
import personal_links
import link_history
import search_library
import insights
import rankings
import daily_rank
import discovery
import discovery_alerts
import personal_library
import recommendations
from cross_catalog import CrossIndex, cancel_query, query_progress
from nh_collector import NHCollector
from server_status import ServerMonitor
from release_history import ReleaseHistory
from runtime_paths import library_lock, library_root, resource_root

ROOT = library_root()
STATIC_ROOT = resource_root() / "static"
APP_ID = "local-tag-catalog-v1"
FAVORITE_RATING_SYSTEM = {
    "minimum_ratings": 20,
    "levels": [{"threshold": threshold, "label": label} for threshold, label in
               ((10, "杰作"), (7, "优秀"), (4, "良好"), (1, "一般"), (0, "冷门"))],
    "reference_url": "https://github.com/Mayriad/Mayriads-EH-Master-Script/wiki/Feature-descriptions#alternative-rating-system",
}
FAVORITE_RATING_RATIO = f"CASE WHEN rc.rating_count >= {FAVORITE_RATING_SYSTEM['minimum_ratings']} THEN CAST(f.favorite_count AS REAL) / rc.rating_count END"
SORTS = {
    "newest": "g.posted DESC, g.gid DESC",
    "oldest": "g.posted ASC, g.gid ASC",
    "rating": "CAST(g.rating AS REAL) DESC, g.gid DESC",
    "pages": "g.filecount DESC, g.gid DESC",
    "favorites": "(f.favorite_count IS NULL) ASC, f.favorite_count DESC, g.gid DESC",
    "favorites_per_rating": "favorite_rating_ratio DESC, g.gid DESC",
}
RECORD_SORTS = {
    "nh_desc":"nd.favorites DESC,f.gid DESC",
    "nh_asc":"nd.favorites ASC NULLS LAST,f.gid DESC",
    "recorded_desc":"f.recorded_at DESC, f.gid DESC",
    "recorded_asc":"f.recorded_at ASC, f.gid ASC",
    "favorites_desc":"(f.favorite_count IS NULL) ASC,f.favorite_count DESC, f.gid DESC",
    "favorites_asc":"(f.favorite_count IS NULL) ASC,f.favorite_count ASC, f.gid DESC",
    "favorites_per_rating":"favorite_rating_ratio DESC, f.gid DESC",
    "rating_desc":"CAST(g.rating AS REAL) DESC, f.gid DESC",
    "state_updated_desc":"(rs.state_updated_at IS NULL) ASC,rs.state_updated_at DESC,f.gid DESC",
}
ALIASES = {"l": "language", "lang": "language", "a": "artist", "g": "group", "c": "character", "p": "parody", "o": "other", "f": "female", "m": "male", "x": "mixed"}


def describe_favorite_rating(item):
    count, ratings = item["favorite_count"], item["rating_count"]
    if count is None or ratings is None:
        return {"state": "unknown", "value": None, "label": "未知"}
    if ratings == 0:
        return {"state": "unrated", "value": None, "label": "未评分"}
    if ratings < FAVORITE_RATING_SYSTEM["minimum_ratings"]:
        return {"state": "insufficient", "value": None, "label": "样本不足"}
    # Integer division avoids floating-point rounding at decimal and level boundaries.
    tenths = count * 10 // ratings
    label = next(level["label"] for level in FAVORITE_RATING_SYSTEM["levels"] if tenths >= level["threshold"] * 10)
    return {"state": "rated", "value": tenths / 10, "label": label}


@dataclass(frozen=True)
class SearchSelection:
    tags: tuple
    excluded_tags: tuple
    explicit_excluded_tags: tuple
    blacklist_tags: tuple
    title: str
    include_inactive: bool
    categories: tuple
    use_blacklist: bool
    tag_mode: str = "and"
    minimum_rating: float = 0


def exclusion_key(tags):
    """Stable identifier for a sorted selection, including persisted collector plans."""
    digest = hashlib.sha256(json.dumps(tags, ensure_ascii=False).encode()).hexdigest()[:32]
    return f"{len(tags)}.{digest}"


def inline_exclusions(tags):
    return len(tags) <= 24 and len(urlencode({"exclude_tag": tags}, doseq=True)) <= 4000


def public_collector_result(result):
    # Keep all names in jobs.query_json for resuming after a restart or catalog swap.
    # Both the preview and a job status can be displayed repeatedly by the client.
    owner = result.get("job") or result
    query = owner.get("query", {})
    tags = query.get("exclude_tag", [])
    if not inline_exclusions(tags):
        owner["query"] = {**query, "exclude_tag": [], "exclude_set": [exclusion_key(tags)]}
    return result


def parse_filters(text):
    # The request is already length-limited. Allow older clients to repeat
    # exclude_tag, without changing the field limit for unrelated parameters.
    query = parse_qs(text)
    if sum(len(values) for key, values in query.items() if key != "exclude_tag") > 64:
        raise ValueError("搜索条件过多。")
    return query


def normalized_tag(value):
    value = value.strip().lower().removesuffix("$").strip()
    if ":" in value:
        namespace, name = value.split(":", 1)
        value = ALIASES.get(namespace, namespace) + ":" + name.strip().strip('"').removesuffix("$")
    return value


def like_literal(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class RecordReader:
    """One read-only connection, used only under the server's catalog_gate."""

    def __init__(self):
        self.db = None
        self._reset(None)

    def _reset(self, version):
        self.version = version
        self.summary = self.count = self.pages = None

    def refresh(self, db, cross=None):
        if cross is not None:
            version = ("dual",cross.version())
            if version != self.version:
                self._reset(version)
            return
        # data_version can only be compared on the same SQLite connection.
        version = (db.execute("PRAGMA main.data_version").fetchone()[0],
                   db.execute("PRAGMA collected.data_version").fetchone()[0])
        if version != self.version:
            self._reset(version)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        self._reset(None)


class Catalog:
    def __init__(self, path, translations_path=None):
        self.path = Path(path).resolve()
        inspect_database(self.path)
        self.favorites = FavoriteStore(self.path.with_name("favorites.sqlite3"))
        self.slots = threading.BoundedSemaphore(2)
        info_path = self.path.with_name("catalog_info.json")
        if info_path.exists():
            self.info = json.loads(info_path.read_text(encoding="utf-8"))
        else:
            with self.connection() as db:
                self.info = {
                    "gallery_count": db.execute("SELECT COUNT(*) FROM gallery").fetchone()[0],
                    "tag_count": db.execute("SELECT COUNT(*) FROM tag").fetchone()[0],
                    "latest_posted": db.execute("SELECT MAX(posted) FROM gallery").fetchone()[0],
                }
        with self.connection() as db:
            self.tag_ids = dict(db.execute("SELECT name, id FROM tag"))
            self.has_thumb = any(row[1] == "thumb" for row in db.execute("PRAGMA table_info(gallery)"))
            self.rating_index = any(row[1] == "local_active_rating" for row in db.execute("PRAGMA index_list(gallery)"))
        self.available_tags = self.tag_ids.keys()
        self._exclusion_sets = OrderedDict()
        self._exclusions_lock = threading.Lock()
        self._last_coverage = None
        self.translations = Translations(translations_path or self.path.with_name("tag-translations.json"), self.available_tags)
        self._tag_orders = None
        self.cross = None

    @contextmanager
    def connection(self, reader=None):
        db = reader.db if reader is not None else None
        if db is None:
            db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5,
                                 check_same_thread=reader is None)
            db.row_factory = sqlite3.Row
            db.execute("ATTACH DATABASE ? AS collected", (self.favorites.path.as_uri()+"?mode=ro",))
            db.execute("PRAGMA query_only=ON")
            if reader is not None:
                reader.db = db
        try:
            db.set_progress_handler(query_progress(), 10000)
            yield db
        finally:
            if reader is None:
                db.close()
            else:
                db.set_progress_handler(None, 0)
                db.rollback()  # Never pin a WAL snapshot between pages.

    def namespaces(self, native=False):
        values = {} if native else dict(self.translations.tag_namespaces)
        if self.cross and self.cross.state["ready"]:
            values.update(self.cross.namespaces)
        return values

    def status(self):
        return {**self.info, "app_id": APP_ID, "has_favorites": True, "ready": True,
                "translations": self.translations.status(), "tag_namespaces": self.namespaces(),
                "favorite_rating_system": FAVORITE_RATING_SYSTEM}

    def cover_source(self, gid):
        if isinstance(gid, bool) or not isinstance(gid, int) or gid <= 0:
            raise ValueError("作品 ID 不正确。")
        with self.connection() as db:
            try:
                row = db.execute("SELECT thumb FROM gallery WHERE gid=?", (gid,)).fetchone()
            except sqlite3.OperationalError as error:
                if "no such column: thumb" in str(error).lower():
                    raise ValueError("当前作品目录没有封面地址，请先更新作品目录。") from None
                raise
        if row is None or not row[0]:
            raise ValueError("当前作品目录没有这张封面。")
        return row[0]

    def suggest(self, query, hidden_namespaces=()):
        query = normalized_tag(query)[:200]
        namespaces = self.translations.tag_namespaces
        hidden = {key.strip().lower() for key in hidden_namespaces} & namespaces.keys()
        if not query or len(hidden) == len(namespaces):
            return {"items": [], "labels": {}}
        sql = "SELECT name FROM tag WHERE name LIKE ? ESCAPE '\\'"
        if hidden:
            # Filter before LIMIT so a common hidden prefix cannot crowd out other matches.
            sql += (" AND CASE WHEN instr(name, ':') > 0 THEN lower(substr(name, 1, instr(name, ':') - 1))"
                    " ELSE '_' END NOT IN (" + ",".join("?" for _ in hidden) + ")")
        sql += " ORDER BY name LIMIT ?"
        with self.connection() as db:
            pattern = like_literal(query) + "%"
            names = [row[0] for row in db.execute(sql, (pattern, *hidden, 12))]
            if len(names) < 12 and ":" not in query:
                extra = db.execute(sql, ("%:" + pattern, *hidden, 24))
                names = list(dict.fromkeys(names + [row[0] for row in extra]))[:12]
        translated = self.translations.matches(query, hidden_namespaces=hidden)
        names = list(dict.fromkeys(translated + names))[:12]
        return {"items": names, "labels": self.translations.labels(names)}

    def tag_labels(self, tags):
        if len(tags) > 24 or any(len(tag) > 200 for tag in tags):
            raise ValueError("标签数量或长度超出限制。")
        return {"labels": dual_search.labels(self,tags)}

    def _matching_tags(self, query):
        order = query.get("sort", ["popular"])[0]
        namespace = query.get("namespace", [""])[0].lower()
        initial = query.get("initial", [""])[0].lower()
        term = query.get("q", [""])[0].strip().casefold().replace("：", ":")
        if order not in {"popular", "az"} or (initial and not re.fullmatch("[a-z#]", initial)):
            raise ValueError("请选择有效的标签排序方式和首字母。")
        native = query.get("tag_site",["ex"])[0]=="nh"
        if native and (not self.cross or not self.cross.state["ready"]):
            raise ValueError("N 站索引尚未就绪，请先在跨站匹配中查看进度。")
        if namespace and namespace not in (self.cross.namespaces if native else self.translations.tag_namespaces):
            raise ValueError("标签类别不存在，请重置筛选。")
        if len(term) > 200:
            raise ValueError("标签关键词不能超过 200 个字符。")
        # Built on first visit under catalog_gate. A catalog swap creates a new
        # Catalog, while translation changes need no recount or reordering.
        if native:
            orders = self.cross.tag_orders()
        elif self._tag_orders is None:
            rows = []
            with self.connection() as db:
                counts = dict(db.execute("SELECT tid, COUNT(DISTINCT gid) FROM gid_tid GROUP BY tid"))
                for tag, tid in self.tag_ids.items():
                    prefix, sep, name = tag.partition(":")
                    rows.append((tag, prefix.lower() if sep else "_",
                                 (name if sep else tag).casefold(), counts.get(tid, 0)))
            rows.sort(key=lambda row: (row[2], row[0]))
            self._tag_orders = {"az": rows, "popular": sorted(rows, key=lambda row: -row[3])}

        rows = (orders if native else self._tag_orders)[order]
        if namespace:
            rows = [row for row in rows if row[1] == namespace]
        if initial == "#":
            rows = [row for row in rows if not "a" <= row[2][:1] <= "z"]
        elif initial:
            rows = [row for row in rows if row[2].startswith(initial)]
        if term:
            names = self.cross.tag_names if native else self.translations.catalog_names
            prefix, sep, keyword = term.partition(":")
            if sep:
                prefix = ALIASES.get(prefix, self.translations.namespace_keys.get(prefix, prefix))
                rows = [row for row in rows if row[1] == prefix]
                term = keyword.strip()
            rows = [row for row in rows if term in row[2] or term in names.get(row[0], "").casefold()
                    or any(term in alias for alias in SEARCH_ALIASES.get(row[0], ()))]
        return rows

    def browse_tags(self, query):
        try:
            page = max(1, int(query.get("page", ["1"])[0]))
            limit = min(120, max(1, int(query.get("limit", ["60"])[0])))
        except ValueError:
            raise ValueError("页码和每页标签数必须是整数。") from None
        rows = self._matching_tags(query)
        native = query.get("tag_site",["ex"])[0]=="nh"
        names = self.cross.tag_names if native else self.translations.names
        blocked = self.exclusion_set(query.get("exclude_set", [""])[0])
        pages = max(1, math.ceil(len(rows) / limit))
        page = min(page, pages)
        items = []
        for tag, ns, _, count in rows[(page - 1) * limit:page * limit]:
            index = bisect_left(blocked, tag)
            items.append({"tag": tag, "namespace": ns, "name": names.get(tag, ""),
                          "count": count, "excluded": index < len(blocked) and blocked[index] == tag})
        return {"items": items, "total": len(rows), "page": page, "pages": pages, "limit": limit,
                "namespaces": self.cross.namespaces if native else self.translations.tag_namespaces}

    def _resolve_tags(self, values, *, native=False):
        extra = self.cross.tags if native and self.cross else ()
        if not isinstance(values, (list, tuple)) or any(not isinstance(tag, str) for tag in values):
            raise ValueError("请提供有效的标签列表。")
        result = set()
        for value in values:
            if not value.strip():
                continue
            if value in self.available_tags or value in extra:
                result.add(value)
                continue
            if len(value) > 200:
                raise ValueError("标签不能超过 200 个字符。")
            tag = self.translations.resolve(normalized_tag(value))
            if tag not in self.available_tags and dual_search.native_name(tag) in extra:
                tag = dual_search.native_name(tag)
            if tag not in self.available_tags and tag not in extra:
                raise ValueError(f"数据库中没有这个标签：{tag}。请从标签建议中选择完整名称。")
            result.add(tag)
        return result

    def exclusion_set(self, key):
        if key == "":
            return ()
        with self._exclusions_lock:
            if not isinstance(key, str) or key not in self._exclusion_sets:
                raise ValueError("这组排除标签已失效，请清除后重新选择。")
            self._exclusion_sets.move_to_end(key)
            return self._exclusion_sets[key]

    def edit_exclusions(self, payload):
        """Keep large temporary selections out of URLs, browser history and SQL parameter lists."""
        visible = payload.get("visible", [])
        if not isinstance(visible, list) or len(visible) > 120 or any(not isinstance(tag, str) for tag in visible):
            raise ValueError("标签页内容无效，请重新加载。")
        selected = set(self.exclusion_set(payload.get("base", "")))
        selected.update(self._resolve_tags(payload.get("add", []), native=True))
        skipped = 0
        if "all" in payload:
            filters = payload["all"]
            if not isinstance(filters, dict) or any(
                    key not in {"sort", "namespace", "initial", "q", "tag_site"} or not isinstance(value, str)
                    for key, value in filters.items()):
                raise ValueError("全选条件无效，请重新筛选。")
            matches = self._matching_tags({key: [value] for key, value in filters.items()})
            keep = self._resolve_tags(payload.get("keep", []), native=True)
            for tag, *_ in matches:
                if tag in keep:
                    skipped += 1
                else:
                    selected.add(tag)
        selected.difference_update(self._resolve_tags(payload.get("remove", []), native=True))
        tags = tuple(sorted(selected))
        key = ""
        if not inline_exclusions(tags):
            key = exclusion_key(tags)
            # Entries share the catalog's strings. A sorted tuple takes only
            # one pointer per tag and can be reused directly on every page.
            with self._exclusions_lock:
                self._exclusion_sets[key] = tags
                # Keep the return destination available even after many individual edits.
                original = payload.get("original")
                if isinstance(original, str) and original in self._exclusion_sets:
                    self._exclusion_sets.move_to_end(original)
                self._exclusion_sets.move_to_end(key)
                while len(self._exclusion_sets) > 32:
                    self._exclusion_sets.popitem(last=False)
        return {"key": key, "tags": [] if key else list(tags), "count": len(tags), "skipped": skipped,
                "checked": [tag for tag in visible if tag in selected]}

    def _filter_info(self, selection, query, items):
        key = query.get("exclude_set", [""])[0]
        extra = selection.explicit_excluded_tags
        if key:
            extra = sorted(self._resolve_tags(query["exclude_tag"], native=True).difference(self.exclusion_set(key))) if query.get("exclude_tag") else ()
        blocked = selection.excluded_tags
        scope = ""
        if not inline_exclusions(blocked):
            scope = key if key and len(blocked) == len(self.exclusion_set(key)) else exclusion_key(blocked)
        return {
            "exclude_tags": list(extra),
            "exclude_count": len(blocked),
            "exclude_scope": scope,
            "tag_labels": self.translations.labels([*selection.tags, *extra, *selection.blacklist_tags,
                                                    *(tag for item in items for tag in item["tags"])]),
        }

    def build_filter(self, db, tags, title, include_inactive, categories, excluded_tags=(), tag_mode="and", minimum_rating=0, *, probe=False):
        clauses, params, resolved = [], [], []
        for name in tags:
            row = db.execute("SELECT id, name FROM tag WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise ValueError(f"数据库中没有这个标签：{name}。请从标签建议中选择完整名称。")
            count = (db.execute("SELECT COUNT(*) FROM gid_tid WHERE tid = ?", (row[0],)).fetchone()[0]
                     if len(tags) > 1 and tag_mode != "or" and not probe else 0)
            resolved.append((count, row[0]))
        resolved.sort()
        if resolved and tag_mode == "or":
            placeholders = ",".join("?" for _ in resolved)
            clauses.append(f"EXISTS (SELECT 1 FROM gid_tid WHERE gid=g.gid AND tid IN ({placeholders}))"
                           if probe else f"g.gid IN (SELECT gid FROM gid_tid WHERE tid IN ({placeholders}))")
            params.extend(tid for _, tid in resolved)
        elif resolved:
            if not probe:
                clauses.append("g.gid IN (SELECT gid FROM gid_tid WHERE tid = ?)")
                params.append(resolved.pop(0)[1])
            for _, tid in resolved:
                clauses.append("EXISTS (SELECT 1 FROM gid_tid AS gt WHERE gt.gid = g.gid AND gt.tid = ?)")
                params.append(tid)
        if excluded_tags:
            excluded_ids = [self.tag_ids[name] for name in excluded_tags if name in self.tag_ids]
            # Probe the few tags on each gallery, not every excluded ID for each gallery.
            # Unary + keeps SQLite on the gid prefix of the (gid,tid) index.
            clauses.append("NOT EXISTS (SELECT 1 FROM gid_tid AS excluded WHERE excluded.gid=g.gid "
                           "AND +excluded.tid IN (SELECT value FROM json_each(?)))")
            params.append(json.dumps(excluded_ids, separators=(",", ":")))
        if title:
            clauses.append("(g.title LIKE ? ESCAPE '\\' OR g.title_jpn LIKE ? ESCAPE '\\')")
            params.extend(["%" + like_literal(title) + "%"] * 2)
        if not include_inactive:
            clauses.extend(["g.removed = 0", "g.replaced = 0", "g.expunged = 0"])
        if categories:
            placeholders = ",".join("?" for _ in categories)
            clauses.append(f"g.category IN ({placeholders})")
            params.extend(categories)
        if minimum_rating:
            clauses.append("CAST(g.rating AS REAL) >= ?")
            params.append(minimum_rating)
        return " AND ".join(clauses) or "1", tuple(params)

    @lru_cache(maxsize=128)
    def count(self, where, params, active_tag=None):
        with self.connection() as db:
            if active_tag is not None:
                db.execute("ATTACH DATABASE ? AS cx", (self.cross.path.as_uri()+"?mode=ro",))
                return dual_search.edition_tag_count(db,active_tag)
            return db.execute("SELECT COUNT(*) FROM gallery AS g WHERE " + where, params).fetchone()[0]

    def _search_filter(self, db, s, *, probe=False):
        return self.build_filter(db, s.tags, s.title, s.include_inactive, s.categories,
                                 s.excluded_tags, s.tag_mode, s.minimum_rating, probe=probe)

    def _search_count(self, s, where, params):
        # The edition index contains exactly the active E IDs. It is much
        # smaller than gallery, and can be reused across reading-state changes.
        tag = None
        if (len(s.tags)==1 and not (s.title or s.categories or s.minimum_rating or s.excluded_tags
                                    or s.include_inactive) and self.cross and self.cross.state["ready"]):
            tag = self.tag_ids[s.tags[0]]
        return self.count(where, params, tag)

    def _search_coverage(self, db, where, params, total, part, now):
        # These statistics do not depend on the current page or sort order.
        # Only reuse them when changes by other connections can be detected.
        generation = self.cross.revision if self.cross else 0
        key = (generation,tuple(sorted(observations.versions(db).items())),where,params,total)
        read_version = observations.snapshot(key)
        cached = self._last_coverage
        if key and cached and key == cached[0] and time.monotonic()-cached[1] < 90:
            return cached[2]
        if part == "page" and total:
            return {"coverage_pending": True, "read_version":read_version, "read_at":now}
        known, fresh, oldest, newest, rated = (0,0,None,None,0)
        if total:
            known, fresh, oldest, newest, rated = db.execute(f"""
                SELECT count(f.favorite_count),count(*) FILTER(WHERE f.checked_at>=?),
                       min(f.checked_at),max(f.checked_at),count({FAVORITE_RATING_RATIO})
                FROM gallery g {JOIN_FAVORITES} {JOIN_RATINGS} WHERE {where}""",
                (now-7*86400,*params)).fetchone()
        stats = {
            "read_version":read_version, "read_at":now,
            "favorite_coverage": dict(known=known,total=total,fresh=fresh,fresh_days=7,
                                      oldest_checked_at=oldest,newest_checked_at=newest,
                                      complete=total>0 and known==total),
            "favorite_rating_ratio_coverage": {"known":rated,"total":total},
        }
        if key:
            self._last_coverage = (key,time.monotonic(),stats)
        return stats

    def _favorite_page(self, db, selection, offset, limit):
        # Limit the probe so a sparse tag never causes random reads across
        # the whole catalog. A short page needs the normal unknown-value tail.
        where,params = self._search_filter(db,selection,probe=True)
        rows = db.execute(f"""SELECT g.gid FROM (
                SELECT gid,favorite_count FROM collected.favorites
                ORDER BY favorite_count DESC,gid DESC LIMIT 10000
            ) f CROSS JOIN gallery g ON g.gid=f.gid
            WHERE {where} ORDER BY f.favorite_count DESC,f.gid DESC LIMIT ? OFFSET ?""",
            (*params,limit,offset)).fetchall()
        return tuple(row[0] for row in rows)

    def selection(self, query, allow_empty=False, apply_blacklist=True, native=False):
        tag_mode = query.get("tag_mode", ["and"])[0]
        if tag_mode not in {"and", "or"}:
            raise ValueError("标签匹配方式请选择 AND（全部满足）或 OR（任意满足）。")
        tags = tuple(sorted(self._resolve_tags(query.get("tag", []), native=native)))
        explicit = self._resolve_tags(query.get("exclude_tag", []), native=native)
        group = self.exclusion_set(query.get("exclude_set", [""])[0])
        explicit_excluded = tuple(sorted(explicit.union(group))) if explicit else group
        title = query.get("title", [""])[0].strip()
        if len(tags) > 12 or len(title) > 200:
            raise ValueError("最多同时包含 12 个标签，标题关键词不超过 200 个字符。")
        minimum = dual_search.minimum_rating(query)
        if not allow_empty and not (tags or title or minimum):
            raise ValueError("请添加标签、输入标题关键词或设置最低评分。")
        raw_use_blacklist = query.get("use_blacklist", ["1"])[0]
        if raw_use_blacklist not in {"0", "1"}:
            raise ValueError("黑名单开关值不正确。")
        use_blacklist = apply_blacklist and raw_use_blacklist == "1"
        blacklist = tuple(tag for tag in self.favorites.get_tag_blacklist() if tag in self.available_tags or native and self.cross and tag in self.cross.tags) if use_blacklist else ()
        excluded = tuple(sorted(set(blacklist).union(explicit_excluded))) if blacklist else explicit_excluded
        conflict = sorted(set(tags).intersection(excluded))
        if conflict:
            raise ValueError(f"同一个标签不能同时包含和排除：{conflict[0]}。")
        include_inactive = query.get("include_inactive", ["0"])[0] == "1"
        raw_categories = query.get("category", [])
        if len(raw_categories) > 12 or any(not isinstance(value, str) or len(value) > 40 for value in raw_categories):
            raise ValueError("无效的作品分类。")
        categories = tuple(sorted(set(value for value in raw_categories if value)))
        return SearchSelection(tags, excluded, explicit_excluded, blacklist, title, include_inactive, categories, use_blacklist, tag_mode, minimum)

    def preview_count(self, query):
        if self.cross and dual_search.uses_cross(query):
            return dual_search.search(self.cross, query, count_only=True)
        selection = self.selection(query)
        if not self.slots.acquire(timeout=2):
            raise TimeoutError("正在处理其他查询，请稍后重试。")
        try:
            with self.connection() as db:
                where, params = self._search_filter(db,selection)
            return {"total": self._search_count(selection,where,params)}
        finally:
            self.slots.release()

    def tag_suggestion_preferences(self):
        with self.favorites.connection() as db:
            row = db.execute("SELECT value FROM app_settings WHERE key='tag_suggestions'").fetchone()
        if row:
            try:
                saved = json.loads(row[0])
                if (isinstance(saved, dict) and isinstance(saved.get("show_prefix"), bool)
                        and isinstance(saved.get("hidden_namespaces"), list)):
                    return {"show_prefix": saved["show_prefix"], "hidden_namespaces": [
                        key for key in self.namespaces() if key in saved["hidden_namespaces"]
                    ]}
            except ValueError:
                pass
        return {"show_prefix": True, "hidden_namespaces": []}

    def preferences(self):
        tags = tuple(tag for tag in self.favorites.get_tag_blacklist() if tag in self.available_tags or self.cross and tag in self.cross.tags)
        return {"tag_blacklist": list(tags), "tag_labels": self.translations.labels(tags),
                "tag_suggestions": self.tag_suggestion_preferences(),
                "records_view": self.favorites.get_record_view(), "search_view": self.favorites.get_search_view()}

    def set_preferences(self, payload):
        if "tag_suggestions" in payload:
            settings = payload["tag_suggestions"]
            if set(payload) != {"tag_suggestions"} or not isinstance(settings, dict) or not isinstance(settings.get("show_prefix"), bool):
                raise ValueError("请单独提交有效的标签候选设置。")
            hidden = settings.get("hidden_namespaces")
            if not isinstance(hidden, list) or any(not isinstance(key, str) or key not in self.namespaces() for key in hidden):
                raise ValueError("标签类别无效，请刷新页面后重试。")
            saved = {"show_prefix": settings["show_prefix"], "hidden_namespaces": list(dict.fromkeys(hidden))}
            with self.favorites.connection() as db:
                db.execute("INSERT INTO app_settings(key,value) VALUES('tag_suggestions',?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(saved),))
            return {"tag_suggestions": saved}
        values = payload.get("tag_blacklist")
        if not isinstance(values, list):
            raise ValueError("标签黑名单必须是列表，最多保存 200 项。")
        if "exclude_set" in payload:
            values = list(self.exclusion_set(payload["exclude_set"])) + values
        if any(not isinstance(value, str) or not value.strip() or len(value) > 200 for value in values):
            raise ValueError("黑名单标签格式不正确。")
        tags = tuple(sorted(self._resolve_tags(values, native=True)))
        if len(tags) > 200:
            raise ValueError("持久黑名单最多保存 200 项，本次临时排除不受影响。")
        self.favorites.set_tag_blacklist(tags)
        self.count.cache_clear()
        return {"tag_blacklist": list(tags), "tag_labels": self.translations.labels(tags)}

    @staticmethod
    def _record_summary(db, now, reader, marks_table="collected.record_status"):
        # The seven-day counter can change even without a database write.
        if reader and reader.summary:
            start, expires, summary, saved = reader.summary
            if start <= now < expires:
                return summary, saved

        # Count disjoint groups. Only the missing-metadata check needs to visit
        # the full catalog in gid order. The other joins start from smaller tables.
        saved, missing = db.execute("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE g.gid IS NULL)
            FROM collected.favorites AS f NOT INDEXED LEFT JOIN gallery AS g ON g.gid=f.gid
        """).fetchone()
        failed, failed_only, failed_missing, failed_at = db.execute("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE f.gid IS NULL),
                   COUNT(*) FILTER (WHERE f.gid IS NULL AND g.gid IS NULL), MAX(e.failed_at)
            FROM collected.collection_failures AS e
            LEFT JOIN collected.favorites AS f ON f.gid=e.gid
            LEFT JOIN gallery AS g ON g.gid=e.gid
        """).fetchone()
        marks = db.execute(f"""
            SELECT COUNT(*) FILTER (WHERE f.gid IS NULL AND e.gid IS NULL) AS extra,
                   COUNT(*) FILTER (WHERE f.gid IS NULL AND e.gid IS NULL AND g.gid IS NULL) AS missing,
                   MAX(r.state_updated_at) FILTER (WHERE f.gid IS NULL AND e.gid IS NULL) AS marked_at,
                   COUNT(*) FILTER (WHERE r.opened_count>0) AS opened,
                   COUNT(*) FILTER (WHERE r.state='planned') AS planned,
                   COUNT(*) FILTER (WHERE r.state='reading') AS reading,
                   COUNT(*) FILTER (WHERE r.state='watched') AS watched,
                   COUNT(*) FILTER (WHERE r.state='ignored') AS ignored
            FROM {marks_table} AS r
            LEFT JOIN collected.favorites AS f ON f.gid=r.gid
            LEFT JOIN collected.collection_failures AS e ON e.gid=r.gid
            LEFT JOIN gallery AS g ON g.gid=r.gid
            WHERE r.state!='none' OR f.gid IS NOT NULL OR e.gid IS NOT NULL
        """).fetchone()
        missing_native = 0
        if marks_table == "live_marks":
            missing_native = db.execute("""SELECT count(*) FROM live_marks r JOIN nh.works w ON w.id=-r.gid
                WHERE r.gid<0 AND r.state!='none'""").fetchone()[0]
        week = 7 * 86400
        recent, oldest = db.execute(
            "SELECT COUNT(*),MIN(checked_at) FROM collected.favorites WHERE checked_at>=?", (now-week,)
        ).fetchone()
        checked = db.execute("SELECT MAX(checked_at) FROM collected.favorites").fetchone()[0]
        success_at = db.execute("""
            SELECT MAX(f.checked_at) FROM collected.favorites AS f
            WHERE NOT EXISTS (SELECT 1 FROM collected.collection_failures AS e WHERE e.gid=f.gid)
        """).fetchone()[0]
        total = saved + failed_only + marks["extra"]
        states = {key: marks[key] for key in ("planned","reading","watched","ignored")}
        states["none"] = total - sum(states.values())
        summary = {
            "total": total, "recent_7_days": recent, "last_checked_at": checked,
            "missing_metadata": missing + failed_missing + marks["missing"] - missing_native,
            "opened": marks["opened"], "states": states,
            "successful": saved + failed_only - failed, "failed": failed,
            "last_recorded_at": max((stamp for stamp in (success_at, failed_at, marks["marked_at"])
                                     if stamp is not None), default=None),
        }
        if reader:
            reader.summary = (now, oldest + week + 1 if oldest is not None else math.inf, summary, saved)
        return summary, saved

    @staticmethod
    def _favorite_page_ids(db, sort, limit, offset, saved, marks_table="collected.record_status"):
        # Counts surviving a failed refresh still belong in the ranked portion.
        direction = "DESC" if sort == "favorites_desc" else "ASC"
        ids = []
        if offset < saved:
            ids = [row[0] for row in db.execute(
                f"SELECT gid FROM collected.favorites ORDER BY favorite_count {direction},gid DESC LIMIT ? OFFSET ?",
                (limit, offset))]
        if len(ids) < limit:
            ids.extend(row[0] for row in db.execute(f"""
                SELECT e.gid FROM collected.collection_failures AS e
                WHERE NOT EXISTS (SELECT 1 FROM collected.favorites AS f WHERE f.gid=e.gid)
                UNION ALL
                SELECT r.gid FROM {marks_table} AS r WHERE r.state!='none'
                    AND NOT EXISTS (SELECT 1 FROM collected.favorites AS f WHERE f.gid=r.gid)
                    AND NOT EXISTS (SELECT 1 FROM collected.collection_failures AS e WHERE e.gid=r.gid)
                ORDER BY gid DESC LIMIT ? OFFSET ?
            """, (limit - len(ids), max(0, offset - saved))))
        return ids

    def recorded(self, query, reader=None):
        """List one record per collected work, retaining failures and earlier successful counts."""
        started=time.monotonic()
        use_cross = bool(self.cross and self.cross.state["ready"])
        selection=self.selection(
            {key:query[key] for key in ("tag","exclude_tag","exclude_set","category","tag_mode","min_rating") if key in query},
            allow_empty=True,apply_blacklist=False,native=use_cross,
        )
        tags=selection.tags
        text=query.get("q",[""])[0].strip()
        source=query.get("source",[""])[0]
        age=query.get("age",["all"])[0]
        reading_state=query.get("state",["all"])[0]
        opened=query.get("opened",["all"])[0]
        collection=query.get("collection",["all"])[0]
        job_text=query.get("job_id",[""])[0]
        if job_text and (not job_text.isascii() or not job_text.isdigit() or not 1<=int(job_text)<=9223372036854775807):raise ValueError("采集任务 ID 不正确。")
        job_id=int(job_text) if job_text else None
        sort=query.get("sort",["favorites_desc"])[0]
        if len(text)>200:raise ValueError("搜索关键词最多 200 个字符。")
        if source not in {"","exhentai.org","e-hentai.org","nhentai.net"}:raise ValueError("请选择有效的采集来源。")
        if age not in {"all","7d","30d","90d","older30"}:raise ValueError("请选择有效的记录时间范围。")
        if reading_state not in {"all","none","planned","reading","watched","ignored"}:raise ValueError("请选择有效的阅读状态。")
        if opened not in {"all","yes","no"}:raise ValueError("请选择有效的点开状态。")
        if collection not in {"all","success","failed"}:raise ValueError("请选择有效的采集状态。")
        if (sort in {"nh_desc","nh_asc"} or source=="nhentai.net") and not use_cross:
            raise ValueError("请先准备 N 站目录和跨站索引。")
        if sort not in RECORD_SORTS:raise ValueError("请选择有效的记录排序方式。")
        try:
            page=max(1,int(query.get("page",["1"])[0]))
            limit=min(100,max(1,int(query.get("limit",["40"])[0])))
        except ValueError as error:raise ValueError("页码和每页数量必须是整数。") from error
        if not self.slots.acquire(timeout=2):raise TimeoutError("正在处理其他查询，请稍后重试。")
        now=int(time.time())
        try:
            native_marks = False
            if use_cross:
                with self.favorites.connection() as prefs:
                    native_marks = bool(prefs.execute("SELECT 1 FROM record_status WHERE gid<0 LIMIT 1").fetchone())
            extended = use_cross and (native_marks or sort in ("nh_desc","nh_asc") or source=="nhentai.net"
                                      or any(t not in self.tag_ids for t in (*tags,*selection.excluded_tags)))
            context = self.cross.connection(temp=True) if extended else self.connection(reader)
            with context as db:
                if not extended:
                    db.execute("BEGIN")
                if reader:
                    reader.refresh(db,self.cross if extended else None)
                marks_table = "collected.record_status"
                if native_marks:
                    dual_search.prepare_marks(db)
                    marks_table = "live_marks"
                summary, saved = self._record_summary(db, now, reader, marks_table)
                records_cte=f"""WITH recorded AS (
                    SELECT f.gid,f.favorite_count,f.checked_at,f.source AS last_success_source,f.collector_id,f.collector_name,
                           COALESCE(e.source,f.source) AS source,COALESCE(e.failed_at,f.checked_at) AS recorded_at,
                           CASE WHEN e.gid IS NULL THEN 'success' ELSE 'failed' END AS collection_status,
                           e.failed_at,e.error,e.attempts AS failure_attempts,e.job_id,e.token AS failure_token
                    FROM collected.favorites AS f LEFT JOIN collected.collection_failures AS e ON e.gid=f.gid
                    UNION ALL
                    SELECT e.gid,NULL,NULL,NULL,'','',e.source,e.failed_at,'failed',e.failed_at,e.error,e.attempts,e.job_id,e.token
                    FROM collected.collection_failures AS e WHERE NOT EXISTS(SELECT 1 FROM collected.favorites AS f WHERE f.gid=e.gid)
                    UNION ALL
                    SELECT r.gid,NULL,NULL,NULL,'','',CASE WHEN r.gid<0 THEN 'nhentai.net' ELSE 'exhentai.org' END,
                        r.state_updated_at,'marked',NULL,NULL,NULL,NULL,NULL
                    FROM {marks_table} AS r WHERE r.state!='none'
                        AND NOT EXISTS(SELECT 1 FROM collected.favorites AS f WHERE f.gid=r.gid)
                        AND NOT EXISTS(SELECT 1 FROM collected.collection_failures AS e WHERE e.gid=r.gid)
                ) """
                joined=f" FROM recorded AS f LEFT JOIN {marks_table} AS rs ON rs.gid=f.gid LEFT JOIN gallery AS g ON g.gid=f.gid "
                if extended:
                    joined += """ LEFT JOIN cx.links l ON l.gid=f.gid
                        LEFT JOIN nh.nh_details nd ON nd.id=coalesce(l.nid,-f.gid) """
                if extended and (tags or selection.categories or selection.excluded_tags):
                    where,values=dual_search.record_filter(self,db,selection)
                else:
                    where,values=self.build_filter(db,tags,"",True,selection.categories,selection.excluded_tags,
                                                   selection.tag_mode,selection.minimum_rating)
                clauses=[where];params=list(values)
                if text:
                    pattern="%"+like_literal(text)+"%"
                    if text.isascii() and text.isdigit() and len(text)<=19 and int(text)<=9223372036854775807:
                        clauses.append("(f.gid=? OR g.title LIKE ? ESCAPE '\\' OR g.title_jpn LIKE ? ESCAPE '\\')")
                        params.extend([int(text),pattern,pattern])
                    else:
                        clauses.append("(g.title LIKE ? ESCAPE '\\' OR g.title_jpn LIKE ? ESCAPE '\\')")
                        params.extend([pattern,pattern])
                    if extended:
                        clauses[-1] = "(" + clauses[-1] + " OR nd.id=? OR nd.english LIKE ? ESCAPE '\\' OR nd.japanese LIKE ? ESCAPE '\\')"
                        params.extend([int(text) if text.isascii() and text.isdigit() and len(text)<=12 else None,pattern,pattern])
                if source=="nhentai.net":
                    clauses.append("(f.gid<0 OR l.nid IS NOT NULL)")
                elif source:
                    clauses.append("f.source=?")
                    params.append(source)
                if collection!="all":clauses.append("f.collection_status=?");params.append(collection)
                if job_id is not None:clauses.append("f.job_id=?");params.append(job_id)
                if age!="all":
                    days=30 if age=="older30" else int(age[:-1])
                    clauses.append("f.recorded_at < ?" if age=="older30" else "f.recorded_at >= ?")
                    params.append(now-days*86400)
                if reading_state!="all":clauses.append("COALESCE(rs.state,'none')=?");params.append(reading_state)
                if opened!="all":clauses.append("COALESCE(rs.opened_count,0)>0" if opened=="yes" else "COALESCE(rs.opened_count,0)=0")
                condition=" WHERE "+" AND ".join(clauses)
                unfiltered = clauses == ["1"]
                count_key = (condition, tuple(params))
                if unfiltered:
                    total = summary["total"]
                elif reader and reader.count and reader.count[0] == count_key:
                    total = reader.count[1]
                else:
                    total = db.execute(records_cte+"SELECT COUNT(*)"+joined+condition,params).fetchone()[0]
                    if reader:
                        reader.count = (count_key, total)
                pages=max(1,math.ceil(total/limit));page=min(page,pages)
                offset = (page-1)*limit
                page_key = (count_key, sort, limit)
                if not total:
                    rows = []
                elif reader and reader.pages and reader.pages[0] == page_key and page in reader.pages[1]:
                    rows = reader.pages[1][page]
                else:
                    # Read a bounded window in both directions, without any cover requests.
                    first = max(1,page-3) if reader else page
                    offset = (first-1)*limit
                    window = min(total-offset, (page-first+5 if reader else 1)*limit)
                    if unfiltered and sort in ("favorites_desc","favorites_asc"):
                        params = self._favorite_page_ids(db, sort, window, offset, saved, marks_table)
                        condition = " WHERE f.gid IN (" + ",".join("?" for _ in params) + ")"
                        offset = 0
                    sql = records_cte + f"""
                        SELECT f.*,rc.rating_count,rc.checked_at AS rating_checked_at,
                               {FAVORITE_RATING_RATIO} AS favorite_rating_ratio,
                               COALESCE(rs.state,'none') AS reading_state,COALESCE(rs.opened_count,0) AS opened_count,
                               rs.first_opened_at,rs.last_opened_at,rs.state_updated_at,g.gid AS catalog_gid,
                               g.token,g.title,g.title_jpn,g.category,g.posted,g.filecount,g.rating,g.removed,g.replaced,g.expunged
                        {joined} LEFT JOIN collected.rating_counts AS rc ON rc.gid=f.gid
                        {condition} ORDER BY {RECORD_SORTS[sort]} LIMIT ? OFFSET ?
                    """
                    batch = db.execute(sql, (*params, window, offset)).fetchall()
                    at = (page-first)*limit
                    rows = batch[at:at+limit]
                    if reader:
                        reader.pages = (page_key, {first+i//limit:batch[i:i+limit] for i in range(0,len(batch),limit)})
                items=[]
                for row in rows:
                    item=dict(row)
                    item["favorite_rating"] = describe_favorite_rating(item)
                    item["metadata_available"]=item.pop("catalog_gid") is not None
                    item["cover_path"] = f"/api/cover/{item['gid']}?v={APP_VERSION}" if item["metadata_available"] else None
                    failure_token=item.pop("failure_token")
                    token=str((failure_token if item["collection_status"]=="failed" else None) or item.get("token") or "")
                    item.pop("token",None)
                    item["has_saved_count"]=item["favorite_count"] is not None
                    item["tags"]=[entry[0] for entry in db.execute("SELECT t.name FROM gid_tid AS gt JOIN tag AS t ON t.id=gt.tid WHERE gt.gid=? ORDER BY t.name",(item["gid"],))] if item["metadata_available"] else []
                    item["source_url"]=gallery_url(item["source"],item["gid"],token) if item["gid"]>0 else None
                    if extended:
                        dual_search.enrich(db,item)
                    items.append(item)
        finally:self.slots.release()
        return {
            "items":items,"total":total,"page":page,"pages":pages,"limit":limit,"tags":list(tags),"categories":list(selection.categories),"category":selection.categories[0] if len(selection.categories)==1 else "","sort":sort,"collection":collection,"job_id":job_id,
            "tag_mode":selection.tag_mode,
            "collector_identity":self.favorites.collector_identity(),
            "summary":summary,
            **self._filter_info(selection, query, items),
            "elapsed_ms":round((time.monotonic()-started)*1000),"snapshot_at":now,
        }

    def collection_plan(self, query):
        scope = query.get("scope", ["search"])[0]
        library = scope in ("library", "recent")
        if scope == "recent":
            days = int(query.get("recent_days", ["0"])[0])
            until = int(query.get("until", ["0"])[0])
            if not 1 <= days <= 3650 or not 1 <= until <= 253402300799:
                raise ValueError("请重新选择刷新范围并预估。")
        if not library and dual_search.changes_scope(query):
            raise ValueError("采集任务只接受 E/EX 目录条件，请清除跨站与收藏数筛选后再预估。")
        if library:
            # A saved full-library plan keeps its resolved blacklist, independently
            # of the search form and later blacklist edits.
            query = {key: query[key] for key in ("exclude_tag", "use_blacklist") if key in query}
        selection = self.selection(query, allow_empty=library)
        with self.connection() as db:
            where, params = self.build_filter(
                db, selection.tags, selection.title, selection.include_inactive,
                selection.categories, selection.excluded_tags,
                selection.tag_mode, selection.minimum_rating,
            )
        canonical = {
            "tag":list(selection.tags), "exclude_tag":list(selection.excluded_tags),
            "use_blacklist":["0"], "title":[selection.title],
            "include_inactive":["1" if selection.include_inactive else "0"],
            "category":list(selection.categories),
            "tag_mode":[selection.tag_mode],
        }
        if selection.minimum_rating:
            canonical["min_rating"] = [str(selection.minimum_rating)]
        if library:
            canonical["scope"] = [scope]
        if scope == "recent":
            canonical.update(recent_days=[str(days)], until=[str(until)])
            where = "g.posted BETWEEN ? AND ? AND (" + where + ")"
            params = (until - days * 86400, until, *params)
        return canonical, where, params

    def search(self, query, *, part="full"):
        if self.cross and dual_search.uses_cross(query):
            return dual_search.search(self.cross, query, part=part)
        started = time.monotonic()
        selection = self.selection(query)
        sort = query.get("sort", ["newest"])[0]
        if sort not in SORTS:
            raise ValueError("请选择已支持的排序方式。")
        try:
            page = max(1, int(query.get("page", ["1"])[0]))
            limit = min(100, max(1, int(query.get("limit", ["40"])[0])))
        except ValueError as exc:
            raise ValueError("页码和每页数量必须是整数。") from exc
        if part != "coverage" and not self.slots.acquire(timeout=2):
            raise TimeoutError("正在处理其他查询，请稍后再试。")
        try:
            with self.connection() as db:
                db.execute("BEGIN")
                where, params = self._search_filter(db,selection)
                total = self._search_count(selection,where,params)
                now = int(query["_read_at"][0]) if "_read_at" in query else int(time.time())
                stats = self._search_coverage(db,where,params,total,part,now)
                if part == "coverage":
                    return {"total":total, **stats}
                pages = max(1, math.ceil(total / limit))
                page = min(page, pages)
                ordered = sort in ("newest","oldest") or (
                    sort == "rating" and self.rating_index and not selection.include_inactive)
                offset = (page-1)*limit
                if selection.tags and ordered and total > 5000 and page*limit <= total//4:
                    # A broad tag would otherwise materialize and sort millions
                    # of rows. Probe tags in index order until this page is full.
                    where,params = self._search_filter(db,selection,probe=True)
                elif sort == "favorites" and selection.tags and total > 5000 and page*limit <= 10000:
                    # Read the selected IDs and the cards from the same WAL snapshot.
                    ids = self._favorite_page(db,selection,offset,limit)
                    if len(ids)==limit:
                        where = "g.gid IN (" + ",".join("?" for _ in ids) + ")"
                        params,offset = ids,0
                sql = "SELECT g.gid,g.token,g.title,g.title_jpn,g.category,g.posted,g.filecount,g.rating,g.removed,g.replaced,g.expunged,f.favorite_count,f.checked_at AS favorite_checked_at,f.source AS favorite_source,f.collector_id,f.collector_name,rc.rating_count,rc.checked_at AS rating_checked_at," + FAVORITE_RATING_RATIO + " AS favorite_rating_ratio FROM gallery AS g" + JOIN_FAVORITES + JOIN_RATINGS + "WHERE " + where
                sql += " ORDER BY " + SORTS[sort] + " LIMIT ? OFFSET ?"
                rows = db.execute(sql, params + (limit, offset)).fetchall()
                items = []
                for row in rows:
                    item = dict(row)
                    state = db.execute("SELECT state FROM collected.record_status WHERE gid=?", (row["gid"],)).fetchone()
                    item["reading_state"] = state[0] if state else "none"
                    item["favorite_rating"] = describe_favorite_rating(item)
                    item["cover_path"] = f"/api/cover/{row['gid']}?v={APP_VERSION}"
                    item["tags"] = [t[0] for t in db.execute("SELECT t.name FROM gid_tid AS gt JOIN tag AS t ON t.id=gt.tid WHERE gt.gid=? ORDER BY t.name", (row["gid"],))]
                    token = str(item.pop("token"))
                    item["gallery_path"] = f"/g/{row['gid']}/{token}/" if re.fullmatch(r"[0-9a-fA-F]{10}", token) else None
                    items.append(item)
        finally:
            if part != "coverage":
                self.slots.release()
        return {
            "items": items, "total": total, "page": page, "pages": pages,
            "limit": limit, "tags": list(selection.tags), "categories": list(selection.categories),
            "blacklist_tags": list(selection.blacklist_tags),
            "use_blacklist": selection.use_blacklist, "sort": sort, "tag_mode": selection.tag_mode,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "has_favorites": True, "include_inactive": selection.include_inactive,
            "collector_identity": self.favorites.collector_identity(),
            **stats,
            **self._filter_info(selection, query, items),
        }


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, catalog):
        self.catalog = catalog
        self.shutdown_token = secrets.token_urlsafe(32)
        self.action_token = secrets.token_urlsafe(32)
        project_root = catalog.path.parent.parent if catalog.path.parent.name=="data" else catalog.path.parent
        self.network = NetworkSettings(project_root)
        self.nh_index = nh_catalog.NHIndex(project_root / "data", self.network)
        self.nh_collector = NHCollector(self.nh_index)
        self.nh_collector.reset_access()
        self.cross = catalog.cross = CrossIndex(catalog, self.nh_index)
        self.nh_covers = CoverCache(project_root/"data"/"nh-covers",project_root/"data"/"nh-covers.sqlite3",
                                    downloader=lambda url: download_public_cover(url, network=self.network),
                                    normalize=normalize_nh_cover)
        self.release_history = ReleaseHistory(network=self.network)
        self.catalog_gate = threading.RLock()
        # Coverage scans use their own read-only connection. Serialize them with
        # file replacement, without queuing interactive searches behind a scan.
        self.overview_gate = threading.Lock()
        self.record_reader = RecordReader()
        super().__init__(address, Handler)
        self.collector = Collector(catalog, network=self.network)
        self.cover_cache = CoverCache(project_root/"data"/"covers", project_root/"data"/"covers.sqlite3",
                                      downloader=lambda url: download_public_cover(url, network=self.network))
        self.maintenance = MaintenanceManager(LibraryMaintenance(catalog.path,project_root,network=self.network),self.exclusive_maintenance,self.reload_catalog,self.reload_translations,self.invalidate_collection_preview)
        self.collector.on_completed = self.maintenance.on_collection_completed
        def store():
            return self.catalog.favorites

        def busy():
            return self.maintenance.stopping or self.maintenance.state.get("busy", False)

        self.publisher = None
        self.publish_error = ""
        try:
            self.publisher = configured_publisher(project_root, store, busy, self.cross)
        except (OSError, KeyError, ValueError, ImportError, sqlite3.Error):
            self.publish_error = "发布服务未启动，请检查签名凭据、依赖、监听端口和目录权限。"
        def sync_busy():
            thread = self.collector.thread
            return busy() or bool(thread and thread.is_alive())

        self.cloud_sync = Subscription(store, self.catalog_gate, sync_busy, self.network,
                                       start=not self.publisher and not self.publish_error
                                       and os.getenv("EXCATALOG_NO_BACKGROUND_SYNC") != "1", index=self.nh_index)
        self.maintenance.sync_running = lambda: bool(
            self.cloud_sync.state["running"] or (self.publisher and self.publisher.running)
            or self.nh_index.state["busy"])
        self.catalog_schedule_check = 0
        self.sample_worker = None
        self.alerts = discovery_alerts.AlertWorker(self.cross)
        self.board_worker = rankings.BoardWorker(self.cross)
        self.monitor = ServerMonitor(self)

    def _run_due_sample(self):
        with self.catalog_gate:
            if (not self.maintenance.stopping and not self.maintenance.state.get("busy")
                    and not self.maintenance.sync_running()):
                self.collector.run_due_sample()

    def service_actions(self):
        if not self.maintenance.stopping and not self.maintenance.state.get("busy"):
            due = self.collector.next_sample
            if (due and time.time() >= due and not self.maintenance.sync_running()
                    and not (self.collector.thread and self.collector.thread.is_alive())
                    and not (self.sample_worker and self.sample_worker.is_alive())):
                self.sample_worker = threading.Thread(target=self._run_due_sample, daemon=True, name="daily-sample")
                self.sample_worker.start()
            n_sync = self.cloud_sync.state["running"] and self.cloud_sync.config["nh_enabled"]
            if not n_sync and not (self.publisher and self.publisher.running):
                self.nh_collector.tick()
                self.cross.tick()
                if not self.cloud_sync.state["running"] and not self.cross.state["busy"]:
                    self.board_worker.tick(self.nh_collector.scheduled)
                if (not self.cloud_sync.state["running"] and not self.nh_index.collecting
                        and not self.nh_index.state["busy"] and not self.cross.state["busy"]
                        and not (self.collector.thread and self.collector.thread.is_alive())):
                    self.alerts.tick()
        if time.monotonic() >= self.catalog_schedule_check:
            self.catalog_schedule_check = time.monotonic() + 30
            try:
                self.maintenance.check_catalog_schedule(datetime.now(timezone.utc))
            except (OSError, ValueError) as error:
                self.maintenance.schedule_error = f"自动更新未启动，将重试。{error}"

    def cover_test_url(self, gid=None):
        with self.catalog_gate:
            if gid is not None:
                if not re.fullmatch(r"[1-9]\d{0,17}", str(gid)):
                    raise ValueError("作品 ID 不正确。")
                try:
                    return normalize_cover_url(self.catalog.cover_source(int(gid)))
                except CoverUnavailable as error:
                    raise ValueError(str(error)) from None
            recent = self.cover_cache.latest_failed_source()
            if recent:
                return recent
            with self.catalog.connection() as db:
                if "thumb" not in {row[1] for row in db.execute("PRAGMA table_info(gallery)")}:
                    raise ValueError("当前作品目录没有封面地址，请先更新作品目录。")
                rows = db.execute("SELECT thumb FROM gallery ORDER BY gid DESC LIMIT 20").fetchall()
            for row in rows:
                try:
                    return normalize_cover_url(row[0])
                except (CoverUnavailable, ValueError):
                    continue
        raise ValueError("当前没有可测试的封面，请从需要检查的作品旁进入测试。")

    @contextmanager
    def exclusive_maintenance(self):
        with self.catalog_gate, self.overview_gate:
            if self.cross.batch.state["busy"]:
                raise ValueError("正在执行匹配审核，请等待本批完成或取消后再维护。")
            restoring_nh = self.maintenance.state.get("kind") == "restore" and any(
                item["name"] == "nh-catalog.sqlite3"
                for item in (self.maintenance.engine.prepared_restore() or {}).get("files", []))
            if restoring_nh and (self.nh_index.collecting or self.nh_index.state["busy"] or self.nh_collector.scheduled
                                 or self.nh_index.verifying or self.nh_index.syncing):
                raise ValueError("请先暂停 N 站采集、关闭定时采集并等待目录任务结束。")
            if self.cross.state["busy"]:
                self.cross.stop()
                self.cross.thread.join()
            # Join the index worker before taking the gates it uses to publish.
            with self.nh_index.pause_searches():
                self.cross.release_reader()
                self.record_reader.close()  # Release both files before Windows replaces them.
                self.collector.pause(cause="资料库维护，采集暂停")
                thread=self.collector.thread
                if thread and thread.is_alive():
                    thread.join(timeout=35)
                    if thread.is_alive():raise ValueError("采集请求尚未结束，请稍后重新应用更新。")
                indexing = self.maintenance.state.get("kind") == "rating-build"
                if indexing:
                    before = self.cross._stamp()
                try:
                    yield
                finally:
                    if indexing:
                        # Adding an index changes the file timestamp, not the
                        # underlying editions. Avoid rebuilding millions of links.
                        with self.catalog.connection() as db:
                            self.catalog.rating_index = any(row[1]=="local_active_rating"
                                for row in db.execute("PRAGMA index_list(gallery)"))
                        if self.cross.state["ready"] and before != self.cross._stamp():
                            try:
                                with closing(sqlite3.connect(self.cross.path)) as db,db:
                                    db.execute("UPDATE meta SET value=? WHERE key='e' AND value=?",
                                               (self.cross._stamp(),before))
                            except sqlite3.Error:
                                self.cross.request()
                    if restoring_nh:
                        with self.nh_index.lock:
                            self.nh_index.refresh()
                            self.nh_index.state.update(phase="idle", message="", done=0, months=0)
                            self.nh_collector.reset_access()
                            self.cross.reload(self.catalog)

    def reload_catalog(self):
        self.record_reader.close()
        catalog=Catalog(self.catalog.path)
        self.catalog.count.cache_clear()
        self.catalog=catalog
        catalog.cross = self.cross
        self.cross.reload(catalog)
        self.alerts.wake()
        self.collector.catalog=catalog
        self.collector.store=catalog.favorites
        self.monitor.reload()
        self.collector.preview_data=None
        if hasattr(self, "cloud_sync"):
            self.cloud_sync.reload()
        with catalog.favorites.connection() as db:
            stored=db.execute("SELECT value FROM collector_state WHERE key='cooldown_until'").fetchone()
            cooldown=db.execute("SELECT MAX(cooldown_until) FROM jobs").fetchone()[0] or 0
        self.collector.cooldown_until=max(self.collector.cooldown_until,cooldown,stored[0] if stored else 0)

    def reload_translations(self):
        with self.catalog_gate:
            translations = Translations(self.catalog.path.with_name("tag-translations.json"), self.catalog.available_tags)
            if not translations.status()["available"]:
                raise ValueError("新版词库无法载入，原词库已保留。")
            self.catalog.translations = translations
            self.cross.orders = None
            with self.collector.lock:
                self.collector.preview_data = None

    def invalidate_collection_preview(self):
        with self.collector.lock:
            self.collector.preview_data = None

    def request_stop(self):
        self.maintenance.reserve_stop()
        threading.Thread(target=self.shutdown,daemon=True).start()

    def server_close(self):
        if hasattr(self, "board_worker"):
            self.board_worker.close()
        if hasattr(self, "alerts"):
            self.alerts.close()
        if hasattr(self, "cross"):
            self.cross.close()
        if hasattr(self, "nh_collector"):
            self.nh_collector.close()
        if hasattr(self, "nh_index"):
            self.nh_index.close()
        if getattr(self, "publisher", None):
            self.publisher.close()
        if hasattr(self,"cloud_sync"):
            self.cloud_sync.close()
        if hasattr(self,"maintenance"):
            self.maintenance.close()
        if hasattr(self,"collector"):
            self.collector.close()
        with self.catalog_gate, self.overview_gate:
            self.record_reader.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalTagCatalog/1"

    def _disconnected(self):
        # AbortController closes the loopback HTTP request. Only inspect this
        # socket, so another tab's search or preview cannot cancel this one.
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            return bool(ready) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _add_links(self, result):
        cross = self.server.cross
        if cross.state["ready"]:
            if "site" not in result and not any("match_mode" in i for i in result["items"]):
                with cross.connection() as db:
                    for item in result["items"]:
                        dual_search.enrich(db, item)
            result["tag_labels"].update(dual_search.labels(self.server.catalog, [
                tag for i in result["items"] for tag in i["tags"]]))
        else:
            self.server.nh_index.resolve(result["items"], self.server.catalog.favorites)
        result["cross"] = cross.status()
        result["nh_catalog"] = self.server.nh_index.status()
        return result

    def _search(self, path, query):
        index = self.server.nh_index
        preview = path == "/api/search/count"
        coverage = path == "/api/search/coverage"
        query.pop("_read_at",None)
        if coverage and (stamp := self.headers.get("X-Search-Time")):
            if not re.fullmatch("[0-9]{1,11}",stamp) or not 0 <= int(time.time())-int(stamp) <= 600:
                self.reply({"coverage_stale":True})
                return
            query["_read_at"] = [stamp]
        gate = index.preview_gate if preview else index.coverage_gate if coverage else index.search_gate
        with cancel_query.set(self._disconnected), gate:
            if self._disconnected():
                return
            catalog = self.server.catalog
            try:
                if preview:
                    result = catalog.preview_count(query)
                elif coverage:
                    result = catalog.search(query, part="coverage")
                else:
                    part = "page" if self.headers.get("X-Search-View") == "page" else "full"
                    result = self._add_links(catalog.search(query, part=part))
            except sqlite3.OperationalError:
                if self._disconnected():
                    return
                raise
        if not self._disconnected():
            self.reply(result)

    def reply(self, data, content_type="application/json; charset=utf-8", status=200):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def reply_file(self, path, content_type, cache_control="private, max-age=86400"):
        try:
            size = path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            with path.open("rb") as source:
                while block := source.read(256 * 1024):
                    self.wfile.write(block)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def cover_unavailable(self, query):
        # The card can show the placeholder and retry controls on image error.
        # Existing direct image links continue to receive the SVG placeholder.
        if query.get("fallback") != ["local"]:
            self.reply_file(STATIC_ROOT / "cover-placeholder.svg", "image/svg+xml", "no-store")
            return
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()

    def reply_attachment(self, body, filename, record_count=None, share_info=None):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        if record_count is not None:
            self.send_header("X-Favorite-Record-Count", str(record_count))
        if share_info is not None:
            self.send_header("X-Favorite-Share-Info", json.dumps(share_info, separators=(",", ":")))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        if self.headers.get("Host", "").split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
            self.reply({"error": "请通过本机地址访问。"}, status=403)
            return
        if len(self.path) > 12000:
            self.reply({"error": "查询内容过长。"}, status=414)
            return
        request = urlparse(self.path)
        try:
            search_paths = ("/api/search", "/api/search/count", "/api/search/coverage")
            query = (parse_filters(request.query) if request.path in ("/api/records", *search_paths)
                     else parse_qs(request.query, max_num_fields=64))
            if request.path in search_paths:
                self._search(request.path, query)
            elif request.path.startswith("/api/discovery/"):
                section = request.path.removeprefix("/api/discovery/")
                if section == "status":
                    self.reply(dict(self.server.alerts.state))
                else:
                    with cancel_query.set(self._disconnected):
                        result = discovery.read(self.server.cross,section,query)
                    if section in ("alerts","rules"):
                        result["status"] = dict(self.server.alerts.state)
                    self.reply(result)
            elif request.path in ("/api/collector/diagnostics", "/api/nh/diagnostics"):
                worker = self.server.nh_collector if request.path == "/api/nh/diagnostics" else self.server.collector
                self.reply(worker.diagnostics.page(query.get("category", [""])[0], query.get("before", [""])[0]))
            elif request.path == "/api/collector/performance":
                if set(query) - {"hours", "end"} or any(len(v) != 1 or not re.fullmatch(r"[0-9]{1,12}", v[0]) for v in query.values()):
                    raise ValueError("请检查采集性能的时间范围。")
                self.reply(self.server.collector.performance.report(
                    int(query.get("hours", ["24"])[0]), int(query.get("end", ["0"])[0])))
            elif request.path == "/api/network":
                self.reply(self.server.network.status())
            elif request.path == "/api/network/cover":
                self.reply({"url": self.server.cover_test_url(parse_qs(request.query).get("gid", [None])[0])})
            elif request.path == "/api/cloud-sync":
                self.reply({**self.server.cloud_sync.status(), "admin": bool(self.server.publisher),
                            "publish_error": self.server.publish_error})
            elif request.path == "/api/publish" and self.server.publisher:
                self.reply(self.server.publisher.status())
            elif request.path == "/api/server-status":
                self.reply(self.server.monitor.status())
            elif request.path == "/api/release-history":
                self.reply(self.server.release_history.info())
            elif request.path == "/api/maintenance":
                self.reply({**self.server.maintenance.status(), "rating_index":self.server.catalog.rating_index,
                            "cover_cache": self.server.cover_cache.stats(),
                            "nh_cover_cache": {**self.server.nh_covers.stats(), "public_host":"nhentai.net"}})
            elif request.path == "/api/nh/status":
                sync = self.server.cloud_sync.status()
                self.reply({**self.server.nh_index.status(), "subscription": {
                    "publisher":bool(self.server.publisher or self.server.publish_error),
                    "enabled":sync["nh_enabled"], "running":sync["running"] and sync["nh_enabled"],
                    "unavailable":bool((sync.get("remote") or {}).get("nh_missing"))},
                    "maintenance_busy":bool(self.server.maintenance.state.get("busy"))})
            elif request.path == "/api/nh/collector":
                self.reply(self.server.nh_collector.status())
            elif request.path == "/api/nh/tracking":
                nid = insights.identifier(query["nid"][0]) if "nid" in query else None
                self.reply(self.server.nh_collector.tracking(nid))
            elif request.path == "/api/reading-quality":
                with cancel_query.set(self._disconnected):
                    self.reply(insights.reading_quality(self.server.cross,site_filter=insights.value(query,"site","all")))
            elif request.path == "/api/cross/status":
                with self.server.overview_gate:
                    overview = insights.quality(self.server.cross)
                self.reply(overview)
            elif request.path == "/api/cross/review":
                self.reply(dict(self.server.cross.status(), nh_total=self.server.nh_index.info.get("total",0)))
            elif request.path == "/api/cross/batch":
                self.reply(self.server.cross.batch.status())
            elif request.path == "/api/cross/history":
                with self.server.catalog_gate:
                    self.reply(link_history.history(self.server.catalog.favorites,query))
            elif request.path == "/api/cross/matches":
                with cancel_query.set(self._disconnected):
                    self.reply(insights.matches(self.server.cross,query))
            elif request.path in ("/api/trend", "/api/ranking"):
                with cancel_query.set(self._disconnected):
                    method = insights.trend if request.path=="/api/trend" else insights.ranking
                    self.reply(method(self.server.cross, query))
            elif match := re.fullmatch(r"/api/nh/cover/([1-9][0-9]{0,11})(/status)?", request.path):
                try:
                    with self.server.nh_index.lock:
                        uri = self.server.nh_index.path.as_uri()+"?mode=ro"
                        with closing(sqlite3.connect(uri, uri=True)) as db:
                            row = db.execute("SELECT path FROM nh_covers WHERE id=?", (int(match[1]),)).fetchone()
                    if not row:
                        raise ValueError()
                    if match[2]:
                        self.reply(self.server.nh_covers.info(row[0]))
                    else:
                        self.reply_file(*self.server.nh_covers.get(row[0]))
                except (ValueError, sqlite3.Error, CoverUnavailable):
                    if match[2]:
                        self.reply({"status":"unavailable","retry_after":0,"blocked":False})
                    else:
                        self.cover_unavailable(query)
            elif match := re.fullmatch(r"/api/cover/(\d{1,18})/status", request.path):
                try:
                    with self.server.catalog_gate:
                        source = self.server.catalog.cover_source(int(match[1]))
                    self.reply(self.server.cover_cache.info(source))
                except (ValueError, CoverUnavailable):
                    self.reply({"status": "unavailable", "retry_after": 0, "blocked": False})
            elif match := re.fullmatch(r"/api/cover/(\d{1,18})", request.path):
                gid = int(match[1])
                try:
                    with self.server.catalog_gate:
                        source = self.server.catalog.cover_source(gid)
                    path, content_type = self.server.cover_cache.get(source)
                    self.reply_file(path, content_type)
                except (ValueError, CoverUnavailable):
                    self.cover_unavailable(query)
            elif request.path.startswith("/api/"):
                with self.server.catalog_gate:
                    if request.path == "/api/status":
                        self.reply({**self.server.catalog.status(),"action_token":self.server.action_token,
                                    "nh_catalog":self.server.nh_index.status(), "cross": self.server.cross.status()})
                    elif request.path == "/api/collector":
                        self.reply(public_collector_result(self.server.collector.status()))
                    elif request.path == "/api/preferences":
                        self.reply({**self.server.catalog.preferences(),
                                    "title_links": nh_catalog.preferences(self.server.catalog.favorites)})
                    elif request.path == "/api/tags":
                        site = query.get("site", ["ex"])[0]
                        term, hide = query.get("q", [""])[0], query.get("hide_namespace", ())
                        self.reply(self.server.catalog.suggest(term, hide) if site == "ex"
                                   else dual_search.suggest(self.server.cross,term,hide,site))
                    elif request.path == "/api/tags/browse":
                        self.reply(self.server.catalog.browse_tags(query))
                    elif request.path == "/api/tag-labels":
                        self.reply(self.server.catalog.tag_labels(query.get("tag", [])))
                    elif request.path == "/api/records":
                        self.reply(self._add_links(self.server.catalog.recorded(query, self.server.record_reader)))
                    else:self.reply({"error":"接口不存在。"},status=404)
            else:
                files = {"/": ("index.html", "text/html"), "/records": ("records.html", "text/html"), "/records/": ("records.html", "text/html"), "/maintenance": ("maintenance.html", "text/html"), "/maintenance/": ("maintenance.html", "text/html"), "/maintenance.css": ("maintenance.css", "text/css"), "/service.js": ("service.js", "text/javascript"), "/records.js": ("records.js", "text/javascript"), "/records.css": ("records.css", "text/css"), "/app.js": ("app.js", "text/javascript"), "/collector.js": ("collector.js", "text/javascript"), "/maintenance.js": ("maintenance.js", "text/javascript"), "/style.css": ("style.css", "text/css"), "/favicon.svg": ("favicon.svg", "image/svg+xml"), "/cover-placeholder.svg": ("cover-placeholder.svg", "image/svg+xml")}
                files["/platform.js"] = ("platform.js", "text/javascript")
                files["/gallery-cards.js"] = ("gallery-cards.js", "text/javascript")
                files["/nh-links.js"] = ("nh-links.js", "text/javascript")
                files["/nh-collector"] = files["/nh-collector/"] = ("nh-collector.html", "text/html")
                files["/nh-collector.js"] = ("nh-collector.js", "text/javascript")
                files["/server-status"] = files["/server-status/"] = ("server-status.html", "text/html")
                files["/server-status.js"] = ("server-status.js", "text/javascript")
                files["/server-status.css"] = ("server-status.css", "text/css")
                files["/smart-collection.js"] = ("smart-collection.js", "text/javascript")
                files["/collector-performance.js"] = ("collector-performance.js", "text/javascript")
                files["/collector-performance.css"] = ("collector-performance.css", "text/css")
                files["/nh-collector.css"] = ("nh-collector.css", "text/css")
                files["/tag-suggestions.js"] = ("tag-suggestions.js", "text/javascript")
                files["/tag-exclusions.js"] = ("tag-exclusions.js", "text/javascript")
                files["/tags"] = files["/tags/"] = ("tags.html", "text/html")
                files["/tags.js"] = ("tags.js", "text/javascript")
                files["/tags.css"] = ("tags.css", "text/css")
                files["/cover-retry.js"] = ("cover-retry.js", "text/javascript")
                files["/client-updates.css"] = ("client-updates.css", "text/css")
                files["/cloud-sync.js"] = ("cloud-sync.js", "text/javascript")
                files["/network-settings.js"] = ("network-settings.js", "text/javascript")
                files["/network-settings.css"] = ("network-settings.css", "text/css")
                files["/contact"] = ("contact.html", "text/html")
                files["/contact/"] = ("contact.html", "text/html")
                files["/contact.css"] = ("contact.css", "text/css")
                files["/qq-group-qr.png"] = ("qq-group-qr.png", "image/png")
                files["/changelog"] = ("changelog.html", "text/html")
                files["/changelog/"] = ("changelog.html", "text/html")
                files["/changelog.css"] = ("changelog.css", "text/css")
                files["/shelf.js"] = ("shelf.js", "text/javascript")
                for page in ("ranking","trends","matches"):
                    files["/"+page] = files["/"+page+"/"] = ("insights.html","text/html")
                for page in ("recommendations","alerts","following","folders","creator","statistics"):
                    files["/"+page] = files["/"+page+"/"] = ("discovery.html","text/html")
                files["/discovery.js"] = ("discovery.js","text/javascript")
                files["/library-tools.js"] = ("library-tools.js","text/javascript")
                files["/discovery.css"] = ("discovery.css","text/css")
                for name in ("trends.js","insights.js","dual.css","insights.css","review.js","review-dialog.js","review.css"):
                    files["/"+name] = (name, "text/javascript" if name.endswith(".js") else "text/css")
                files["/shelf.css"] = ("shelf.css", "text/css")
                files["/icons.svg"] = ("icons.svg", "image/svg+xml")
                files["/workspace.css"] = ("workspace.css", "text/css")
                files["/workspace.js"] = ("workspace.js", "text/javascript")
                files["/changelog.js"] = ("changelog.js", "text/javascript")
                files["/release-notes.js"] = ("release-notes.js", "text/javascript")
                if request.path not in files:
                    self.reply({"error": "页面不存在。"}, status=404)
                    return
                filename, mime = files[request.path]
                self.reply((STATIC_ROOT / filename).read_bytes(), mime if mime.startswith("image/") else mime + "; charset=utf-8")
        except ValueError as exc:
            self.reply({"error": str(exc)}, status=400)
        except (sqlite3.OperationalError, TimeoutError):
            self.reply({"error": "查询耗时较长或数据库正忙，请添加更具体的标签后重试。"}, status=503)
        except Exception:
            self.reply({"error": "查询遇到错误，请检查本地服务日志。"}, status=500)
            import traceback
            traceback.print_exc()

    def do_POST(self):
        if self.path == "/api/shutdown":
            token = self.headers.get("X-Local-Token", "")
            if not secrets.compare_digest(token, self.server.shutdown_token):
                self.reply({"error": "请求未授权。"}, status=403)
                return
            try:
                self.server.maintenance.reserve_stop()
            except ValueError as error:
                self.reply({"error":str(error)},status=409)
                return
            self.reply({"stopping": True})
            threading.Thread(target=self.server.shutdown,daemon=True).start()
            return
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host.split(":",1)[0] not in {"127.0.0.1","localhost"} or (origin and origin != "http://"+host) or not secrets.compare_digest(self.headers.get("X-Catalog-Token", ""),self.server.action_token):
            self.reply({"error": "页面会话已更新或请求来源不正确，请刷新本地页面后重试。"},status=403)
            return
        try:
            if self.path == "/api/maintenance/favorites-prepare":
                if self.headers.get_content_type() not in {"application/octet-stream", "application/json"}:
                    raise ValueError("请选择收藏数 JSON 或 ZIP 文件。")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_FILE_BYTES:
                    raise ValueError("收藏数文件须为 1 字节～128 MiB。")
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("收藏数文件上传不完整，请重新选择。")
                self.reply(self.server.maintenance.prepare_favorites_upload(raw))
                return
            if self.headers.get_content_type() != "application/json":
                raise ValueError("请求必须使用 JSON 格式。")
            length = int(self.headers.get("Content-Length","0"))
            max_body = 128 * 1024 * 1024 if self.path == "/api/tags/exclusions" else 32000
            if self.path == "/api/discovery/folders":
                max_body = personal_library.MAX_IMPORT + 1024
            if self.path in {"/api/cross/decisions","/api/cross/preview"}:
                max_body = personal_links.MAX_BYTES + 1024
            if not 0 < length <= max_body:
                raise ValueError("请求内容大小不正确。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload,dict):
                raise ValueError("请求格式不正确。")
            if self.path == "/api/ranking/backfill":
                if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                    raise ValueError("资料库正在维护或停止服务，请稍后再试。")
                with cancel_query.set(self._disconnected):
                    result = daily_rank.backfill(self.server.cross,payload,time.time())
            elif self.path == "/api/server-status":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                        raise ValueError("正在维护资料库或停止服务，请稍后再试。")
                    if set(payload) == {"settings"}:
                        result = self.server.monitor.configure(payload["settings"])
                    elif payload == {"action":"preview"} and self.server.publisher:
                        self.server.publisher.start("preview")
                        result = self.server.publisher.monitor_status()
                    else:
                        raise ValueError("运行设置或发布操作无效。")
            elif self.path.startswith("/api/discovery/"):
                section = self.path.removeprefix("/api/discovery/")
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                        raise ValueError("资料库正在维护或停止，请稍后再试。")
                    cross = self.server.cross
                    if section == "export" and not payload:
                        body,count = personal_library.export_folders(self.server.catalog.favorites)
                        self.reply_attachment(body,"personal.ehfolders.json",count)
                        return
                    if section == "folders":
                        result = personal_library.change(cross,payload)
                    elif section == "feedback":
                        result = recommendations.feedback(cross,payload)
                    elif section == "alerts":
                        if payload.get("action") == "check":
                            result = self.server.alerts.tick(force=True)
                        elif payload.get("action") == "read":
                            result = discovery_alerts.mark_open(cross,payload.get("work"))
                        else:
                            result = discovery_alerts.manage(cross,payload)
                            if payload.get("action") in ("watch","follow"):
                                self.server.alerts.wake()
                                self.server.alerts.tick()
                    else:
                        raise ValueError("请选择有效的个人资料操作。")
            elif self.path == "/api/search/library":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                        raise ValueError("请等待资料库维护完成。")
                    result = search_library.manage(self.server.catalog,payload)
                    if "saved" in result and payload.get("action") != "remember":
                        watches = discovery.read(self.server.cross,"rules",{})["rules"]
                        result["watches"] = [w["ref"] for w in watches if w["kind"]=="filter" and w["enabled"]]
            elif self.path == "/api/cross/batch" and set(payload)=={"cancel"}:
                result = self.server.cross.batch.stop(payload["cancel"])
            elif self.path in {"/api/cross/decisions","/api/cross/export","/api/cross/preview","/api/cross/batch"}:
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                        raise ValueError("请等待资料库维护完成。")
                    if self.server.cross.batch.state["busy"]:
                        raise ValueError("正在批量审核，请等待本批完成或取消。")
                    if self.path == "/api/cross/export":
                        if payload:
                            raise ValueError("导出个人绑定无需额外参数。")
                        body,count = personal_links.export(self.server.catalog.favorites)
                        self.reply_attachment(body,"personal.ehlinks.json",count)
                        return
                    if self.path == "/api/cross/preview":
                        result = self.server.cross.batch.preview(payload)
                    else:
                        result = (self.server.cross.batch.start(payload) if self.path=="/api/cross/batch"
                                  else personal_links.apply(self.server.cross,payload))
                        self.server.record_reader.close()
            elif self.path == "/api/cross/index":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                        raise ValueError("请等待资料库维护完成。")
                    if payload == {"action":"cancel"}:
                        result = self.server.cross.stop()
                    elif payload in ({"action":"update"}, {"action":"rebuild"}):
                        result = self.server.cross.start(rebuild=payload["action"]=="rebuild")
                    else:
                        raise ValueError("请选择有效的索引操作。")
            elif self.path == "/api/nh/thumbnail":
                if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                    raise ValueError("请等待资料库维护完成。")
                if set(payload)!={"id"} or type(payload["id"]) is not int:
                    raise ValueError("请提供有效的 N 站作品编号。")
                result = self.server.nh_collector.verify(payload["id"])
            elif self.path == "/api/nh/collector" and payload == {"action":"verify"}:
                if self.server.maintenance.stopping or self.server.maintenance.state.get("busy"):
                    raise ValueError("请等待资料库维护完成。")
                result = self.server.nh_collector.verify()
            elif self.path == "/api/nh/collector":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:
                        raise ValueError("服务正在停止，请重新启动后再操作。")
                    collector = self.server.nh_collector
                    action = payload.pop("action", None)
                    if action == "configure":
                        result = collector.configure(payload)
                    elif action in ("plan","estimate") and set(payload)=={"options"}:
                        result = collector.plan(payload["options"],preview=action=="estimate")
                    elif action=="track" and set(payload)=={"nid","enabled"}:
                        if type(payload["enabled"]) is not bool:
                            raise ValueError("请明确是否追踪该作品。")
                        result = collector.tracking(payload["nid"],payload["enabled"])
                    elif action == "preview" and set(payload) <= {"criteria","direct"} and "criteria" in payload:
                        result = collector.preview(payload["criteria"], payload.get("direct",False))
                    elif action == "confirm" and set(payload) <= {"preview_id","repeat","enqueue","priority"} and "preview_id" in payload:
                        if type(payload.get("enqueue",False)) is not bool:
                            raise ValueError("请明确是否加入队列。")
                        result = collector.confirm(payload["preview_id"], payload.get("repeat",False),
                                                   enqueue=payload.get("enqueue",False),rank=payload.get("priority"))
                    elif action == "enqueue" and "kind" in payload and set(payload) <= {"kind","days","priority"}:
                        result = collector.enqueue(payload["kind"],days=payload.get("days"),rank=payload.get("priority"))
                    elif action == "queue" and set(payload) == {"ticket","priority"}:
                        result = collector.edit_queue(payload["ticket"],payload["priority"])
                    elif action == "schedule" and set(payload) == {"enabled"}:
                        result = collector.schedule(payload["enabled"])
                    elif action == "windows" and set(payload) == {"daily", "weekly"}:
                        result = collector.set_windows(payload["daily"], payload["weekly"])
                    elif action == "start" and set(payload) == {"kind", "days"} and payload["kind"] == "recent":
                        result = collector.start("recent", days=payload["days"])
                    elif action == "start" and set(payload) == {"kind"} and isinstance(payload["kind"], str):
                        result = collector.start(payload["kind"])
                    elif action in ("pause", "resume", "end") and not payload:
                        result = {"pause": collector.pause, "resume": collector.start, "end": collector.end}[action]()
                    else:
                        raise ValueError("N 站采集操作或参数不正确。")
            elif self.path in {"/api/nh/check", "/api/nh/update", "/api/nh/repair-dates", "/api/nh/cancel", "/api/nh/preferences", "/api/nh/bind"}:
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:
                        raise ValueError("服务正在停止，请重新启动后再操作。")
                    index = self.server.nh_index
                    if self.path == "/api/nh/preferences":
                        result = nh_catalog.preferences(self.server.catalog.favorites, payload)
                    elif self.path == "/api/nh/bind":
                        if self.server.cross.batch.state["busy"] or self.server.maintenance.state.get("busy"):
                            raise ValueError("正在批量审核或维护资料库，完成后再绑定。")
                        if not index.status()["available"]:
                            raise ValueError("请先下载 N 站目录。")
                        result = nh_catalog.bind(self.server.catalog, payload)
                        try:
                            self.server.cross.override_changed()
                        except (sqlite3.Error,OSError):
                            self.server.cross.request()
                            result["notice"] = "个人设置已保存，索引刷新结果暂时无法确认。请更新匹配后核对。"
                        self.server.record_reader.close()
                        cross = self.server.cross
                        if "notice" not in result and cross.state["ready"] and not cross.state["busy"]:
                            with cross.connection() as db:
                                summary = dual_search.enrich(db,{"gid":result["gid"]})
                                mark = dual_search.effective(db,result["gid"],summary["nid"])
                                result["summary"] = {"nid":summary["nid"],"favorites":summary["nh_favorites"],
                                    "native":summary["native"],"match_mode":summary["match_mode"],"nh":summary["nh"],
                                    "reading_state":mark["state"] if mark else "none"}
                                if result["id"] and not summary["nid"]:
                                    result["notice"] = "已保存绑定。当前目录未收录此编号，暂时仅用于直达。"
                        else:
                            result.setdefault("notice","已保存选择，索引更新后将应用到搜索结果。")
                    elif self.path == "/api/nh/cancel":
                        if payload and (set(payload)!={"plan_id"} or not isinstance(payload["plan_id"],str)):
                            raise ValueError("取消目录操作的参数不正确。")
                        result = index.stop(payload.get("plan_id"))
                    else:
                        if self.server.maintenance.state.get("busy"):
                            raise ValueError("已有维护任务正在运行，请等待完成。")
                        if self.server.cross.state["busy"]:
                            raise ValueError("跨站索引正在更新，请稍后再试或先取消索引任务。")
                        if self.path == "/api/nh/update":
                            if set(payload)!={"plan_id"} or not isinstance(payload["plan_id"],str):
                                raise ValueError("请先检查历史目录，核对下载量后再确认。")
                            result = index.start(plan_id=payload["plan_id"])
                        elif payload:
                            raise ValueError("目录操作不接受额外参数。")
                        else:
                            result = index.start(check_only=self.path == "/api/nh/check",
                                                 dates_only=self.path == "/api/nh/repair-dates")
            elif self.path == "/api/tags/exclusions":
                with self.server.catalog_gate:
                    result = self.server.catalog.edit_exclusions(payload)
            elif self.path == "/api/covers/repair":
                if payload or self.server.maintenance.stopping:
                    raise ValueError("请在资料库运行时重新整理封面缓存。")
                result = {"ex":self.server.cover_cache.repair(),"nh":self.server.nh_covers.repair()}
            elif self.path == "/api/covers/retry":
                if payload:
                    raise ValueError("重试封面不接受额外选项。")
                if self.server.maintenance.stopping:
                    raise ValueError("服务正在停止，请重新启动后再操作。")
                result = self.server.cover_cache.retry_failed()
                native = self.server.nh_covers.retry_failed(throttle=False)
                for key in ("cleared","waiting"):
                    result[key] += native[key]
            elif self.path == "/api/network/settings":
                with self.server.catalog_gate, self.server.collector.lock:
                    collector = self.server.collector
                    if self.server.maintenance.stopping:
                        raise ValueError("服务正在停止，请重新启动后再操作。")
                    if collector.thread and collector.thread.is_alive():
                        raise ValueError("请先暂停采集，等待当前请求结束后再修改代理设置。")
                    if self.server.nh_index.collecting or self.server.nh_index.verifying:
                        raise ValueError("请先暂停 N 站采集，等待当前请求结束后再修改代理设置。")
                    result = self.server.network.save(payload)
                    collector.verified = False
                    collector.preview_data = None
                    collector.response_times.clear()
                    collector.verification_unavailable.clear()
                    collector.verification_issues.clear()
                    self.server.cover_cache.retry_failed(throttle=False)
                    self.server.nh_covers.retry_failed(throttle=False)
                    self.server.nh_collector.reset_access(clear_key=False)
            elif self.path == "/api/network/test":
                if set(payload) not in ({"settings", "target"}, {"settings", "target", "cover_url"}) or "cover_url" in payload and payload["target"] != "cover":
                    raise ValueError("连接测试参数不正确。")
                cover_url = None
                if payload["target"] == "cover":
                    try:
                        cover_url = normalize_cover_url(payload["cover_url"]) if "cover_url" in payload else self.server.cover_test_url()
                    except CoverUnavailable as error:
                        raise ValueError(str(error)) from None
                    cover_state = self.server.cover_cache.info(cover_url)
                    if cover_state["blocked"]:
                        raise ValueError(f"封面服务器仍要求等待，请约 {cover_state['retry_after']} 秒后再测试；可先核对代理设置。")
                with self.server.collector.lock:
                    collector = self.server.collector
                    if payload["target"] in ("e-hentai", "exhentai"):
                        if collector.cooldown_until > time.time():
                            raise ValueError("源站仍处于保护冷却，可选择 GitHub 测试网络；恢复源站请使用采集区的单次验证。")
                        if collector.thread and collector.thread.is_alive():
                            raise ValueError("请先暂停采集，再测试源站连接。")
                result = self.server.network.test(payload["settings"], payload["target"], cover_url)
            elif self.path == "/api/release-history/refresh":
                if payload:
                    raise ValueError("刷新发布记录不接受额外选项。")
                result = self.server.release_history.refresh()
            elif self.path.startswith("/api/cloud-sync/") and not self.server.publisher:
                action = self.path.removeprefix("/api/cloud-sync/")
                if action == "settings":
                    result = self.server.cloud_sync.configure(payload)
                elif action in ("now", "check", "cancel", "pause", "resume_later") and not payload:
                    result = self.server.cloud_sync.trigger(action)
                else:
                    raise ValueError("在线同步操作不正确。")
            elif self.path.startswith("/api/publish/") and self.server.publisher:
                action = self.path.removeprefix("/api/publish/")
                publisher = self.server.publisher
                if action == "settings":
                    result = publisher.configure(payload)
                elif action == "schedule" and set(payload) == {"when"}:
                    result = publisher.schedule_once(payload["when"])
                elif action in ("publish", "preview") and not payload:
                    result = publisher.start(action)
                elif action == "rollback" and set(payload) == {"version"}:
                    result = publisher.start(action, payload["version"])
                else:
                    raise ValueError("发布操作不正确。")
            elif self.path.startswith("/api/maintenance/"):
                manager=self.server.maintenance
                if self.path == "/api/maintenance/rating-check" and not payload:
                    if manager.stopping or manager.state.get("busy"):
                        raise ValueError("请等待维护结束后再检查索引。")
                    with self.server.catalog_gate:
                        result = manager.engine.rating_status()
                elif self.path == "/api/maintenance/rating-build" and not payload:
                    result = manager.start("rating-build")
                elif self.path == "/api/maintenance/rating-cancel" and set(payload)=={"id"}:
                    result = manager.cancel_rating(payload["id"])
                elif self.path == "/api/maintenance/catalog-settings":
                    result=manager.configure_catalog(payload)
                elif self.path == "/api/maintenance/catalog-online":
                    if payload:
                        raise ValueError("在线更新使用固定的官方目录，不接受额外参数。")
                    result=manager.start("catalog-online")
                elif self.path == "/api/maintenance/catalog-local":
                    if set(payload) - {"sha256","allow_older"}:
                        raise ValueError("本地更新仅接受校验值和旧版快照选项。")
                    result=manager.start("catalog-local",expected_sha256=payload.get("sha256",""),
                                         allow_older=payload.get("allow_older",False))
                elif self.path == "/api/maintenance/catalog-cancel" and set(payload)=={"id"}:
                    result=manager.cancel_catalog(payload["id"])
                elif self.path in {"/api/maintenance/collector-name", "/api/maintenance/collector-identity-create"}:
                    if set(payload) != {"collector_name"}:
                        raise ValueError("请只填写采集者昵称。")
                    result = manager.set_collector_name(payload["collector_name"], initialize=self.path.endswith("-create"))
                elif self.path == "/api/maintenance/collector-identity-export":
                    if payload:
                        raise ValueError("导出采集身份不接受额外选项。")
                    self.reply_attachment(manager.export_collector_identity(), "collector-identity.ehcollector.json")
                    return
                elif self.path in {"/api/maintenance/collector-identity-check", "/api/maintenance/collector-identity-import"}:
                    checking = self.path.endswith("-check")
                    if set(payload) != ({"file"} if checking else {"file", "expected_id"}):
                        raise ValueError("请选择并检查采集身份文件后再确认迁移。")
                    encoded = payload["file"]
                    if not isinstance(encoded, str) or len(encoded) > 4*((MAX_IDENTITY_BYTES+2)//3):
                        raise ValueError("采集身份文件超过 16 KiB 或格式不正确。")
                    try:
                        raw = base64.b64decode(encoded, validate=True)
                    except (binascii.Error, ValueError):
                        raise ValueError("采集身份文件编码不正确。") from None
                    if checking:
                        result = manager.check_collector_identity(raw)
                    else:
                        result = manager.start("collector-identity-import", identity=parse_identity(raw), expected_collector_id=payload["expected_id"])
                elif self.path == "/api/maintenance/favorites-export":
                    if payload:
                        raise ValueError("导出收藏数不接受额外选项。")
                    body, count, share_info = manager.export_favorites()
                    from datetime import datetime, timezone
                    suffix = ZIP_SUFFIX if body.startswith(ZIP_SIGNATURE) else JSON_SUFFIX
                    filename = "favorites-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ") + suffix
                    self.reply_attachment(body, filename, count, share_info)
                    return
                elif self.path == "/api/maintenance/favorites-import":
                    if set(payload) != {"prepared_id"}:
                        raise ValueError("请使用已检查的收藏数文件确认合并。")
                    result=manager.start("favorites-import",identifier=payload["prepared_id"])
                elif self.path in {"/api/maintenance/translations-check", "/api/maintenance/translations-update"}:
                    if payload:
                        raise ValueError("词库操作不接受自定义下载地址或额外选项。")
                    result=manager.start(self.path.rsplit("/",1)[1])
                elif self.path.endswith("/backup"):
                    result=manager.start("backup",include_catalog=payload.get("include_catalog",False))
                elif self.path.endswith("/prepare"):
                    result=manager.start("prepare",expected_sha256=payload.get("sha256",""))
                elif self.path.endswith("/apply"):
                    result=manager.start("apply",identifier=payload.get("prepared_id",""),allow_older=payload.get("allow_older",False),create_backup=payload.get("create_backup",True))
                elif self.path.endswith("/settings"):
                    result=manager.configure(payload.get("backup_on_completion"),payload.get("backup_directory"))
                elif self.path.endswith("/prepare-restore"):
                    result=manager.start("prepare-restore",restore_path=payload.get("path",""),include_catalog=payload.get("include_catalog",False))
                elif self.path.endswith("/restore"):
                    result=manager.start("restore",identifier=payload.get("prepared_id",""))
                elif self.path.endswith("/pick-directory"):
                    result=manager.choose_directory(payload.get("purpose"),payload.get("initial",""))
                elif self.path.endswith("/stop"):
                    manager.reserve_stop()
                    with self.server.catalog_gate:
                        self.server.collector.close()
                    self.reply({"stopping":True})
                    threading.Thread(target=self.server.shutdown,daemon=True).start()
                    return
                else:
                    self.reply({"error":"接口不存在。"},status=404)
                    return
            elif self.path == "/api/search/mark":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:
                        raise ValueError("服务正在停止，请重新启动后再操作。")
                    gid = payload.get("gid")
                    if self.server.cross.state["ready"]:
                        result = dual_search.mark(self.server.cross,[gid],payload.get("state"),search=True)
                    elif type(gid) is not int or not 0 < gid < 2**63:
                        raise ValueError("作品 ID 不正确。")
                    else:
                        catalog = self.server.catalog
                        with catalog.connection() as db:
                            if not db.execute("SELECT 1 FROM gallery WHERE gid=?", (gid,)).fetchone():
                                raise ValueError("作品已不在目录中，请重新搜索。")
                        result = catalog.favorites.set_reading_state([gid], payload.get("state"), from_catalog=True)
            elif self.path == "/api/search/view":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:raise ValueError("服务正在停止，请重新启动后再操作。")
                    if set(payload) != {"view"}:
                        raise ValueError("请只提交搜索结果显示方式。")
                    result={"search_view":self.server.catalog.favorites.set_search_view(payload["view"])}
            elif self.path.startswith("/api/records/"):
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:raise ValueError("服务正在停止，请重新启动后再操作。")
                    if self.path.endswith("/opened"):
                        gid=payload.get("gid")
                        if isinstance(gid,bool) or not isinstance(gid,int):raise ValueError("作品 ID 不正确。")
                        result = (dual_search.mark(self.server.cross,[gid],None,opened=True)
                                  if self.server.cross.state["ready"] else self.server.catalog.favorites.mark_opened(gid))
                    elif self.path.endswith("/state"):
                        result = (dual_search.mark(self.server.cross,payload.get("gids"),payload.get("state"))
                                  if self.server.cross.state["ready"] else
                                  self.server.catalog.favorites.set_reading_state(payload.get("gids"),payload.get("state")))
                    elif self.path == "/api/records/view":
                        if set(payload) != {"view"}:
                            raise ValueError("请只提交记录页显示方式。")
                        result={"records_view":self.server.catalog.favorites.set_record_view(payload["view"])}
                    else:
                        self.reply({"error":"接口不存在。"},status=404)
                        return
            elif self.path == "/api/preferences":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:raise ValueError("服务正在停止，请重新启动后再操作。")
                    result=self.server.catalog.set_preferences(payload)
            elif self.path == "/api/credentials/export":
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:raise ValueError("服务正在停止，请重新启动后再操作。")
                    with self.server.collector.lock:
                        body=export_credentials(self.server.collector.settings)
                self.reply_attachment(body,"exhentai-login.ehcred")
                return
            elif self.path == "/api/credentials/import":
                encoded=payload.get("file")
                options=payload.get("settings",{})
                if not isinstance(encoded,str) or len(encoded)>45000 or not isinstance(options,dict):
                    raise ValueError("登录文件或采集设置格式不正确。")
                try:
                    raw=base64.b64decode(encoded,validate=True)
                except (binascii.Error,ValueError):
                    raise ValueError("登录文件编码不正确。") from None
                credentials=import_credentials(raw)
                allowed={"interval","refresh_days","recent_days","skip_existing","collection_mode","batch_size","rating_priority","retry_previous_failures","auto_pause_enabled","auto_pause_work_minutes","auto_pause_rest_minutes","auto_resume_rate_limit","smart"}
                if any(key not in allowed for key in options):
                    raise ValueError("采集设置包含不支持的字段。")
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:raise ValueError("服务正在停止，请重新启动后再操作。")
                    result=self.server.collector.configure({**options,**credentials})
            elif self.path.startswith("/api/collector/"):
                with self.server.catalog_gate:
                    if self.server.maintenance.stopping:raise ValueError("服务正在停止，请重新启动后再操作。")
                    collector=self.server.collector
                    if self.path == "/api/collector/settings":
                        result=collector.configure(payload)
                    elif self.path == "/api/collector/performance":
                        result=collector.configure_performance(payload)
                    elif self.path == "/api/collector/proxy":
                        if set(payload) != {"proxy"}:
                            raise ValueError("请只提交采集代理地址。")
                        result=collector.save_proxy(payload["proxy"])
                    elif self.path == "/api/collector/skip_unavailable":
                        result=collector.skip_unavailable(payload.get("issue_id"))
                    elif self.path in {"/api/collector/verify","/api/collector/start","/api/collector/preview"}:
                        query_text=payload.get("query","")
                        if not isinstance(query_text,str) or len(query_text)>12000:raise ValueError("搜索条件不正确。")
                        query=parse_filters(query_text)
                        if self.path.endswith("verify"):
                            if not isinstance(payload.get("use_job",False),bool):raise ValueError("任务验证选项须为开关值。")
                            result=collector.verify(None if payload.get("use_job") else query,payload.get("retry_unavailable",False),payload.get("recover_cooldown",False))
                        elif self.path.endswith("preview"):result=collector.preview(query,payload.get("operation","start"))
                        else:result=collector.start(query,payload.get("preview_id"),repeat=payload.get("repeat",False))
                    elif self.path == "/api/collector/stop_sample" and not payload:
                        collector.stop_sample()
                        result=collector.status()
                    elif self.path.endswith("/pause"):result=collector.pause()
                    elif self.path.endswith("/resume"):result=collector.resume(preview_id=payload.get("preview_id"))
                    elif self.path.endswith("/retry"):result=collector.resume(retry_failed=True,preview_id=payload.get("preview_id"))
                    elif self.path.endswith("/next_batch"):result=collector.next_batch(preview_id=payload.get("preview_id"))
                    elif self.path.endswith("/next_round"):result=collector.next_round(preview_id=payload.get("preview_id"))
                    elif self.path.endswith("/cancel"):result=collector.pause(cancel=True)
                    else:
                        self.reply({"error":"接口不存在。"},status=404)
                        return
                    result = public_collector_result(result)
            else:
                self.reply({"error":"接口不存在。"},status=404)
                return
            self.reply(result)
        except (ValueError,TypeError,OverflowError) as error:
            self.reply({"error":str(error)},status=400)
        except (sqlite3.Error, OSError) as error:
            if self.path in {"/api/nh/collector", "/api/nh/thumbnail"}:
                self.reply({"error":nh_catalog.storage_message(error)}, status=503)
                return
            if isinstance(error, OSError):
                self.reply({"error":"操作未完成，请检查本地服务状态。"},status=500)
                return
            self.reply({"error":"数据库正在处理其他任务，请稍后再试。"},status=503)
        except Exception:
            self.reply({"error":"操作未完成，请检查本地服务状态。"},status=500)

    def log_message(self, format, *args):
        # Keep search terms and artwork metadata out of request logs.
        if args and len(args) > 1 and str(args[1]) not in {"200", "304"}:
            print(f"HTTP {args[1]}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    args = parser.parse_args()
    root = args.database.resolve().parent.parent if args.database.parent.name == "data" else args.database.resolve().parent
    with library_lock(root):
        serve(args, root)


def serve(args, root):
    recovery=recover_import(args.database)
    if recovery:print(recovery,flush=True)
    catalog = Catalog(args.database)
    server = Server(("127.0.0.1", args.port), catalog)
    runtime = root / "logs" / f"server-{server.server_port}.json"
    runtime.parent.mkdir(parents=True, exist_ok=True)
    runtime.parent.mkdir(exist_ok=True)
    runtime.write_text(json.dumps({"port": server.server_port, "token": server.shutdown_token}), encoding="utf-8")
    print(f"Ready: http://127.0.0.1:{server.server_port} | {catalog.info['gallery_count']:,} catalog records", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if runtime.exists():
            saved = json.loads(runtime.read_text(encoding="utf-8"))
            if saved.get("token") == server.shutdown_token:
                runtime.unlink()


if __name__ == "__main__":
    main()
