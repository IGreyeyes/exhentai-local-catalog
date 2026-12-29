"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.8.9"
RELEASE_TITLE = "在线同步按需下载与跨版本合并"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.8.9 · 在线同步按需下载与跨版本合并

## v1.8.9 · 在线同步

- N 站目录支持字段增量。只改标题、页数、标签或封面地址时，可只传变动字段。目录和自动匹配还可合并最近两版或三版的重复改动。收藏数和历史读数仍按原规则保留。
- 遇到大批日期补缺、增量断档或完整目录更小时，客户端可在本机按作品编号和字段核对分块，跳过相同内容。只缺日期时可只下载日期分块，不上传本地资料。
- 选包时扣除已有下载进度。在线同步会分项显示下载方式、选用完整包的原因和节省的流量，混合同步单独标明。
- 修复后台服务与发布任务同时检查跨站索引时，可能在索引线程启动前就开始等待的问题。

**Windows 升级**

可从 v1.8.8 直接更新。手动升级前请备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

新格式需发布端升级并成功发布一次，旧客户端仍可使用原有包。暂停两站采集和定时任务，等同步、索引和发布结束，完整备份并核验后停服。核对 Python 3.14、SQLite 和 PyNaCl，从 v1.8.8 升级无需新增依赖或迁移资料库。保留资料、发布目录和私有配置，更新源码及静态资源后重启。检查版本、服务、搜索、阅读状态、两站断点和发布计划，按需重填并验证 Cookie 或 API Key，手动继续采集。失败时恢复旧程序和对应快照。
"""
