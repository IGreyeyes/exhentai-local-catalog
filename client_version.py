"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.2.17"
RELEASE_TITLE = "已记录新增屏蔽标签与目录缺失提示"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.2.17 · 已记录新增屏蔽标签与目录缺失提示

## v1.2.17 · 本次更新

- **已记录支持屏蔽标签。** 在「标签筛选」旁输入中文或英文标签，点击「筛选记录」。命中任一屏蔽标签就会隐藏，可与 AND / OR 筛选组合。仅影响当前筛选，不删除记录，不改搜索黑名单。缺少目录信息的记录无法按标签屏蔽。
- **目录缺失时给出更新入口。** 「已记录」显示全库缺失数量，相关卡片可直接前往「作品目录」。已有采集结果保留，新目录收录后会自动匹配，无需重新采集。

**Windows 升级**

v1.1.0 及以上可用「检查客户端更新」。手动升级请先备份并关闭程序，用 `SHA256SUMS.txt` 校验 `ExCatalog-Windows-x64.zip`，完整解压后替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。运行 `ExCatalog.exe`，失败时恢复旧程序。升级客户端不会自动更新作品目录。

**Linux 源码升级**

暂停采集、备份资料并停止服务，留存旧程序。核对 v1.2.17 和 Python 3.14，无新增依赖或数据库迁移。更新源码时保留资料库、采集进度、阅读状态、日志、备份、目录压缩包、私有代理及 SSH / systemd 配置。

重启后检查版本、服务、资料、队列及「已记录」筛选，失败时回退旧程序。按页面提示重新填写 Cookie、验证并手动继续采集。确认升级成功后再按策略保留最近一份完整回退快照。
"""
