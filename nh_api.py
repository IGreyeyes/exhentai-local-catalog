"""Fixed, read-only N API v2 endpoints. Only metadata crosses this boundary."""
import json
from urllib.request import ProxyHandler, Request, build_opener

from client_version import APP_VERSION, REPOSITORY
from network_settings import NoTestRedirect


BASE = "https://nhentai.net/api/v2/"
PAGE_SIZE = 100
MAX_BODY = 8 << 20


class SourceError(ValueError):
    """Safe to display. Never include raw responses, request headers or credentials."""


def fetch(path, api_key, network):
    request = Request(BASE + path, headers={
        "User-Agent": f"ExCatalog/{APP_VERSION} (https://github.com/{REPOSITORY})",
        "Accept": "application/json", "Accept-Encoding": "identity",
    })
    if api_key and path.startswith("galleries"):
        request.add_unredirected_header("Authorization", "Key " + api_key)
    proxy = network.handler() if network is not None else ProxyHandler()
    with build_opener(proxy, NoTestRedirect()).open(request, timeout=20) as response:
        data = response.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise SourceError("N 站返回的数据过大，当前进度已保留。")
    try:
        value = json.loads(data)
        if not isinstance(value, (dict, list)):
            raise ValueError()
        return value
    except (ValueError, RecursionError):
        raise SourceError("N 站未返回有效的 JSON，请检查连接或 API Key。") from None


def integer(n, minimum=1, maximum=2**63 - 1):
    return type(n) is int and minimum <= n <= maximum


def favorites(row):
    count = row.get("num_favorites")
    if count is not None and not integer(count, 0):
        raise SourceError("N 站收藏数格式异常，本页未写入。")
    return count


def listing(data, page):
    rows = data.get("result") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not integer(data.get("num_pages"), 0) or len(rows) > PAGE_SIZE:
        raise SourceError("N 站列表格式有变化，本页未写入。")
    pages = data["num_pages"]
    if not rows or page > pages or data.get("per_page", PAGE_SIZE) != PAGE_SIZE:
        raise SourceError("N 站列表为空或分页已变化，请核对接口后继续。")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not integer(row.get("id"), 1, 999999999999) or row["id"] in seen:
            raise SourceError("N 站作品编号缺失或重复，本页未写入。")
        seen.add(row["id"])
        if (not isinstance(row.get("english_title"), str)
                or not isinstance(row.get("japanese_title"), (str, type(None)))
                or not (row["english_title"].strip() or (row.get("japanese_title") or "").strip())
                or not integer(row.get("num_pages"), 0)
                or not isinstance(row.get("tag_ids", []), list)
                or not all(integer(tag) for tag in row.get("tag_ids", []))):
            raise SourceError("N 站标题、页数或标签格式异常，本页未写入。")
        favorites(row)
    return rows, pages


def tags(data, requested):
    if not isinstance(data, list) or len(data) > len(requested):
        raise SourceError("N 站标签列表格式异常，本页未写入。")
    result = {}
    for tag in data:
        if (not isinstance(tag, dict) or not integer(tag.get("id")) or tag["id"] not in requested
                or not isinstance(tag.get("type"), str) or not isinstance(tag.get("name"), str)):
            raise SourceError("N 站标签信息异常，本页未写入。")
        result[tag["id"]] = (tag["type"], tag["name"])
    return result


def detail(data, nid):
    if (not isinstance(data, dict) or not integer(data.get("id")) or data["id"] != nid
            or not integer(data.get("upload_date"), 1, 253402300799)):
        raise SourceError("N 站详情缺少匹配的编号或上传时间，已保留断点。")
    return data["upload_date"], favorites(data)
