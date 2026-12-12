"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.3.0"
RELEASE_TITLE = "全新封面书架与阅读侧栏"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.3.0 · 全新封面书架与阅读侧栏

## v1.3.0 · 本次更新

- **全新封面书架。** 支持深浅色、三档封面大小和四种视图。点击封面查看详情，左右切换同页作品，点击标题仍可打开源站。
- **搜索与筛选更集中。** 在搜索栏选标签或输入标题，高级筛选可设置最低评分、排除标签并预览匹配数量。按搜索结果采集时沿用评分条件。
- **未采集也能标记。** 可直接标记待看、在看、看过或不看，从侧栏查看。阅读标记不会生成收藏数，也不会启动采集。
- **采集独立显示。** 从侧栏查看进度、进入采集工作区，保留原有验证、预估和确认流程。

**Windows 升级**

v1.1.0 及以上可用「检查客户端更新」。手动升级请先备份并关闭程序，用 `SHA256SUMS.txt` 校验 `ExCatalog-Windows-x64.zip`，完整解压后替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。启动 `ExCatalog.exe`，失败时恢复旧程序。保留原显示偏好，可切换到缩略图视图使用书架。

**Linux 源码升级**

暂停采集、备份并停止服务，留存旧程序。核对 v1.3.0 和 Python 3.14，无新增依赖或数据库迁移。同步更新源码和静态资源，保留资料库、采集进度、阅读状态、日志、备份、目录压缩包、私有代理及 SSH / systemd 配置。

重启后检查版本、服务、资料、队列、搜索和阅读状态，失败时回退旧程序。按提示重新填写 Cookie、验证并手动继续。确认升级成功后再按策略保留最近一份完整回退快照。
"""
