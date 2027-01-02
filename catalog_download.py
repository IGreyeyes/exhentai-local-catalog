"""Download the fixed upstream nightly archive through the library's network route."""

from hashlib import sha256
from http.client import HTTPException
import json
import os
import re
import shutil
import time
from urllib.error import HTTPError
from urllib.request import Request

from network_settings import network_urlopen


ARCHIVE = "e-hentai.db.zstd"
RELEASE_URL = "https://api.github.com/repos/URenko/e-hentai-db/releases/tags/nightly"
ARCHIVE_URL = "https://github.com/URenko/e-hentai-db/releases/download/nightly/" + ARCHIVE


def latest_archive(network):
    request = Request(RELEASE_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "ExCatalog"})
    try:
        with network_urlopen(request, timeout=30, network=network) as response:
            release = json.loads(response.read(2 * 1024 * 1024))
    except HTTPError as error:
        raise ValueError(f"GitHub 目录检查失败（HTTP {error.code}），请稍后重试。") from None
    except (OSError, HTTPException, ValueError):
        raise ValueError("无法读取 GitHub 目录版本，请检查网络和代理。") from None
    if isinstance(release, dict) and release.get("tag_name") == "nightly" and not release.get("draft"):
        for item in release.get("assets") or []:
            if not isinstance(item, dict) or item.get("name") != ARCHIVE:
                continue
            digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(item.get("digest")))
            size = item.get("size")
            if not digest or type(size) is not int or size <= 0:
                raise ValueError("GitHub 未提供有效的目录大小或 SHA-256，已停止更新。")
            return size, digest[1]
    raise ValueError("GitHub nightly 暂无可用的作品目录压缩包。")


def download(destination, size, expected, network, publish, stopping):
    if shutil.disk_usage(destination.parent).free < size + 512 * 1024**2:
        raise ValueError("可用空间不足，无法下载新目录。")
    received = 0
    last_report = time.monotonic()
    last_bytes = 0
    digest = sha256()
    with destination.open("xb") as output:
        for attempt in range(3):
            if stopping():
                raise InterruptedError("目录下载已中断。")
            headers = {"User-Agent": "ExCatalog", "Accept-Encoding": "identity"}
            if received:
                headers["Range"] = f"bytes={received}-"
            try:
                with network_urlopen(Request(ARCHIVE_URL, headers=headers), timeout=60, network=network) as response:
                    if response.status == 206:
                        if response.headers.get("Content-Range") != f"bytes {received}-{size-1}/{size}":
                            raise ValueError("下载续传范围与目录不一致，请重新检查。")
                    elif response.status == 200:
                        if received:
                            output.seek(0)
                            output.truncate()
                            received = 0
                            last_bytes = 0
                            digest = sha256()
                    else:
                        raise ValueError("目录下载响应异常。")
                    while received < size:
                        if stopping():
                            raise InterruptedError("目录下载已中断。")
                        chunk = response.read(min(512 * 1024, size - received))
                        if not chunk:
                            raise ConnectionError("下载不完整")
                        if stopping():
                            raise InterruptedError("目录下载已中断。")
                        output.write(chunk)
                        digest.update(chunk)
                        received += len(chunk)
                        now = time.monotonic()
                        if now - last_report >= 0.75 or not last_bytes:
                            speed = int((received-last_bytes)/max(now-last_report, 0.001))
                            last_report, last_bytes = now, received
                            publish("正在下载新版作品目录…", downloaded=received, speed=speed)
                    if response.read(1):
                        raise ValueError("下载内容超过公布的文件大小。")
                break
            except InterruptedError:
                raise
            except (OSError, HTTPException) as error:
                if attempt == 2 or received == size:
                    reason = f"HTTP {error.code}" if isinstance(error, HTTPError) else "请检查网络、代理和可用空间"
                    raise ValueError(f"作品目录下载失败，{reason}。旧压缩包和目录已保留。") from None
                publish(f"下载中断，准备第 {attempt+1} 次重试…", downloaded=received, speed=0)
                time.sleep(2 ** attempt)
        if digest.hexdigest() != expected:
            raise ValueError("下载文件的 SHA-256 与 GitHub 不符。旧压缩包和目录已保留。")
        output.flush()
        os.fsync(output.fileno())
    publish("压缩包已下载并通过校验。", downloaded=size, speed=0)
