"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.4.0"
RELEASE_TITLE = "全界面焕新与资料库维护重排"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.4.0 · 全界面焕新与资料库维护重排

## v1.4.0 · 本次更新

- **统一深浅色界面。** 重新整理搜索、书架、已记录、采集、网络代理、联系我们和启动窗口的布局与配色。表单、选中状态、弹窗和操作反馈采用统一样式。
- **资料库维护改用顶部导航。** 导入检查与合并结果放在一起，导出分享和采集身份分区展示；窄窗口自动改为单列。保留文件校验、确认和备份步骤。
- **重排更新日志和客户端公告。** 突出当前选中的版本，优化正文、列表和代码显示，保留合并公告与升级说明。记录页重新显示刷新入口。

**Windows 升级**

v1.1.0 及以上可用「检查客户端更新」。手动升级请先备份并退出，用 `SHA256SUMS.txt` 校验 `ExCatalog-Windows-x64.zip`，完整解压后替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。启动 `ExCatalog.exe`，失败时恢复旧程序。

**Linux 源码升级**

暂停采集、备份并停止服务，留存旧程序。核对 v1.4.0 和 Python 3.14，无新增依赖或数据库迁移。同步更新源码和静态资源，保留资料库、采集进度、阅读状态、日志、备份、目录压缩包、私有代理及 SSH / systemd 配置。

重启后检查版本、服务、资料、队列和各页面，失败时回退旧程序。按提示重新填写 Cookie、验证并手动继续。确认升级成功后再按策略保留最近一份完整回退快照。
"""
