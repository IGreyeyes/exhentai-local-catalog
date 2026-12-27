"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.7.5"
RELEASE_TITLE = "修复 N 站历史补全因资料库占用而中断的问题"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.7.5 · 修复 N 站历史补全因资料库占用而中断的问题

## v1.7.5 · 本次更新

- 跨站匹配改为分批读取 N 站作品，减少对采集写入的影响。保留每 20 页更新索引的频率和原有请求间隔。索引更新期间保存的手动绑定、仅搜索或恢复自动匹配等选择，会随本轮索引一起生效。
- N 站资料库被占用时，采集器会自动重试本地读写，最长等待 60 秒。重试期间不会重复请求已取得的列表、标签或详情。任务区会显示等待时间和恢复结果。
- 等待期间可以暂停。保存暂停状态遇到占用也会重试。超时后停止采集，保留上次已提交的进度。若本次状态未能保存，界面会明确提醒。磁盘空间不足、权限异常和资料库损坏分别提示。

**Windows 升级**

可从 v1.7.4 直接更新。手动升级请先备份并退出，校验并完整解压 ZIP，替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停两站采集，关闭定时任务，完整备份并核验后停服。核对 Python 3.14 和 PyNaCl，本版无新增依赖或数据库迁移。保留资料与私有配置，更新源码和静态资源后重启。核对版本、搜索、两站断点和阅读状态，按需重填 Cookie 或 API Key，验证后点「继续采集」。要保留断点，请勿点「结束任务」。
"""
