"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.3.1"
RELEASE_TITLE = "优化搜索概况与采集任务布局"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.3.1 · 优化搜索概况与采集任务布局

## v1.3.1 · 本次更新

- **搜索首页更简洁。** 用资料库概况替换大块空白提示，直接查看已收录作品、可检索标签和最新作品发布日。
- **采集进度更清楚。** 分栏展示总量、缓存、成功、失败和待处理数量，评分全库任务另列沿用的失败记录。任务范围与策略可展开查看，已结束的任务不再提示续采。
- **重新整理采集设置。** 源站登录与代理分区，定时休息和限流续采改用开关，统一浅色和深色模式的背景、进度条及提示样式。原采集规则和保存的设置不变。

**Windows 升级**

v1.1.0 及以上可用「检查客户端更新」。手动升级请先备份并关闭程序，用 `SHA256SUMS.txt` 校验 `ExCatalog-Windows-x64.zip`，完整解压后替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。启动 `ExCatalog.exe`，失败时恢复旧程序。

**Linux 源码升级**

暂停采集、备份并停止服务，留存旧程序。核对 v1.3.1 和 Python 3.14，无新增依赖或数据库迁移。同步更新源码和静态资源，保留资料库、采集进度、阅读状态、日志、备份、目录压缩包、私有代理及 SSH / systemd 配置。

重启后核对版本、服务、资料及队列，检查搜索和采集页。失败时回退旧程序。按提示重新填写 Cookie、验证并手动继续。确认升级成功后再按策略保留最近一份完整回退快照。
"""
