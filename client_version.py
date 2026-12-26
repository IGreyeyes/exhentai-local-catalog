"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.6.0"
RELEASE_TITLE = "N 站增量采集与收藏数补全"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.6.0 · N 站增量采集与收藏数补全

## v1.6.0 · 本次更新

- 侧栏新增「N 站采集」。可导入历史目录，已有目录可直接使用。先用「增量更新」补近期作品，再用「历史补全」批量获取收藏数。
- 显示收藏数覆盖率、最近采集结果和任务进度。未知收藏数与 0 分开统计，也可单独补齐上传时间。
- 支持暂停、断点继续和定时采集。可按日刷新近 7 天、按周刷新近 30 天的作品。遇到限流会等待，连续失败后保留断点。
- N 站任务独立运行，不改变 E/EX 收藏数、阅读状态和手动绑定。完整备份包含已安装的 N 站目录和任务进度。

**使用说明**

定时采集默认关闭，服务重启后需手动开启。若匿名访问被拒绝，请在「访问设置」填写 N 站 API Key。密钥仅在当前服务内存中使用。本版不分发 N 站订阅数据。

**Windows 升级**

可用「检查客户端更新」。手动升级请先备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停采集、备份并停服，核对版本及 Python 3.14 环境。无新增依赖，N 站目录按需自动扩展。保留资料和私有配置，更新源码与静态资源后重启，检查服务、两个站点的任务进度和阅读状态。按需重填 Cookie 或 API Key，验证后手动继续。
"""
