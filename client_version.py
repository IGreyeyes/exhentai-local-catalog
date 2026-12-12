"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.1"
RELEASE_TITLE = "免填地址的官方订阅与同步进度"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.1 · 免填地址的官方订阅与同步进度

## v1.5.1 · 合并 v1.5.0 发布

- **默认使用官方订阅。** 在「资料库维护 → 在线同步」直接检查更新，确认后下载。支持缓存官方配置和切换自定义地址，保留已有自定义订阅。
- **收藏数改为只读同步。** 停用旧版上传和 Cloudflare 同步。首次下载完整包，后续优先下载增量包。支持验签、暂停续传、取消及下载和合并进度显示。
- **以采集时间为准。** 在线和离线均优先保留较新的成功记录，同时间保留本地。默认补充本地缺失的失败记录，保留个人阅读状态。
- **新增发布管理。** 支持匿名数据包、定时或手动发布、回退、公告和流量限制。

**Windows 升级**

备份并退出，校验并解压完整 ZIP，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。首次使用官方订阅需能访问 GitHub 发布附件，无需手动下载配置文件。

**Linux 源码升级**

暂停采集、备份并停服。核对 Python 3.14、Zstandard 和 PyNaCl，保留资料、私有配置及签名凭据。更新程序后重启，检查服务和队列，按需重填 Cookie、验证后手动继续。已有 v1.5.0 发布服务兼容新客户端。
"""
