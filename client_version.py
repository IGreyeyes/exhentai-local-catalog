"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.2.14"
RELEASE_TITLE = "修复大型收藏数导出"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.2.14 · 修复大型收藏数导出

## v1.2.14 · 本次更新

- **修复大型收藏数导出失败。** 普通收藏数文件仍以 `.ehfavorites.json` 保存。当 JSON 超过 128 MiB 时，程序会自动分段压缩为一个 `.ehfavorites.zip`，保留收藏数和抓取失败记录。
- **支持直接导入压缩文件。** 在「资料库维护 → 收藏数导入导出」选择 ZIP，检查汇总后确认合并。接收方须使用 v1.2.14 或更新版本，旧版导出的 JSON 仍可导入。单个上传文件上限为 128 MiB。
- **修复 Windows 合并结果偶发报错。** 合并结束时，页面自动刷新与暂存信息清理可以正常衔接，避免记录已合并时仍显示查询失败。

**Windows 升级**

下载 `ExCatalog-Windows-x64.zip`，可用随附的 `SHA256SUMS.txt` 校验。完整解压后运行 `ExCatalog.exe`，需要 Windows x64 和 WebView2。

v1.1.0 及以上可通过「检查客户端更新」升级。v1.0.0 首次升级或旧版更新失败时，先备份并关闭应用，再手动替换程序、完整 `_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。安装失败时恢复旧程序。

**Linux 源码升级**

先暂停采集、备份资料并停止服务，留存旧版程序。核对目标版本 v1.2.14，沿用 Python 3.14 环境和现有资料库结构。更新源码时保留资料库、采集进度、阅读状态、日志、备份、作品目录压缩包、私有代理及 SSH / systemd 配置。

重启后核对版本、服务状态、资料与队列，确认收藏数导入导出页面可用。健康检查失败时停止新版，恢复旧版程序后重新启动。确认恢复运行后，按页面提示重新填写 Cookie 并验证，手动继续原采集任务。
"""
