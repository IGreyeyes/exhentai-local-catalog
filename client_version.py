"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.8.2"
RELEASE_TITLE = "修复 N 站采集遇到无效响应时立即中断的问题"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.8.2 · 修复 N 站采集遇到无效响应时立即中断的问题

## v1.8.2 · 本次更新

- N 站采集收到空响应、网页或无法解析的 JSON 时，最多自动重试 2 次。只重试当前请求，保留已取得的列表和标签，仍遵守请求间隔和采样预算。
- 任务区显示出错的步骤、重试倒计时和恢复结果。连续失败时显示已保存的断点，若保存失败会明确提示。诊断日志记录响应类型、HTTP 状态和尝试次数，不保存响应正文或密钥。
- 标签请求失败时不再提示更换 API Key。访问被拒绝或接口结构发生变化时停止采集，方便核查。要接着原任务采集，请点「继续采集」，不要点「结束任务」。

**Windows 升级**

可从 v1.8.1 直接更新。手动升级前请备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

独立采集服务器需更新源码才能生效。暂停两站采集，关闭定时任务，等同步和发布结束，完整备份并核验后停服。核对 Python 3.14、SQLite 和 PyNaCl，从 v1.8.1 升级无需新增依赖或迁移数据。保留资料、日志、备份、目录压缩包和私有配置，更新源码与静态资源后重启。核对版本、服务、搜索、阅读状态和两站断点，按需重填 Cookie 或 API Key，验证后手动继续采集。升级失败时恢复原程序和对应备份。
"""
