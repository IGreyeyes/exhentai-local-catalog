"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.6"
RELEASE_TITLE = "修复弱网下客户端更新无法取消和退出的问题"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.6 · 修复弱网下客户端更新无法取消和退出的问题

## v1.5.6 · 本次更新

- 自动检查、手动检查、下载和重试时都可取消。更新弹窗中也可以按 Esc，取消后可重新检查或下载。
- 网络无响应时，关闭主窗口会停止本次更新，保存进度后退出。取消后不会自动安装，迟到的网络响应也不会重新弹窗。
- 点击「安装并重新打开」后，请等待安装完成。

**Windows 升级**

旧版更新仍可能卡住。建议先备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

本次修复仅涉及 Windows 客户端，服务器可不升级。如需同步版本，暂停采集、备份并停服，核对版本和 Python 3.14 环境。无新增依赖或资料库迁移。保留资料和私有配置，更新源码与静态资源后重启，检查服务和队列。按提示重填 Cookie，验证后手动继续。
"""
