"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.8.1"
RELEASE_TITLE = "修复订阅发布导致 N 站采集暂停的问题"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.8.1 · 修复订阅发布导致 N 站采集暂停的问题

## v1.8.1 · 本次更新

- 修复自动发布、手动发布和刷新待发布统计时，N 站采集可能因资料库被长时间占用而暂停的问题。打包和比较增量时使用独立快照，采集可继续保存标签、收藏数和断点。
- N 站目录、收藏数和历史读数来自同一份快照。快照完成后采到的数据会在下次发布时纳入。订阅格式和采集请求间隔保持不变。
- 发布管理页显示快照进度。资料库频繁写入时，采集可能短暂等待。空间不足、权限异常或快照超时时会提示原因，保留上次成功发布的版本。

**Windows 升级**

可从 v1.8.0 直接更新。手动升级前请备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

修复需在发布服务器上更新源码才能生效。暂停两站采集，关闭定时任务，等发布结束，完整备份并核验后停服。核对 Python 3.14、SQLite 和 PyNaCl，从 v1.8.0 升级无需新增依赖或迁移数据。开启 N 站发布时，除同步包外，请预留一份 N 站资料库的空间和 100 MiB 余量。保留资料和私有配置，更新源码与静态资源后重启。核对版本、服务、搜索、阅读状态和两站断点，按需重填 Cookie 或 API Key，验证后手动继续采集。要保留断点，请勿点「结束任务」。
"""
