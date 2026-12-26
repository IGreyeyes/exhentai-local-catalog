"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.8"
RELEASE_TITLE = "排除标签不限数量，支持跨页全选"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.8 · 排除标签不限数量，支持跨页全选

## v1.5.8 · 本次更新

- 「全部标签」「标签搜索」和「已记录」不再限制临时排除的标签数量。包含标签仍最多 12 个，持久黑名单仍最多 200 项。
- 在「全部标签」切到「排除」，点击「全选」即可选中当前筛选结果的所有页。已包含的标签会跳过，也可以再点单个标签取消排除。
- 大批排除项合并显示数量，翻页和返回时保留选择。全选不会修改黑名单或启动采集。

**Windows 升级**

可用「检查客户端更新」。手动升级请先备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停采集、备份并停服，核对版本与 Python 3.14 环境。无新增依赖或资料库迁移。保留资料和私有配置，更新源码与静态资源后重启，检查服务、标签筛选、阅读状态和采集队列。按提示重填 Cookie，验证后手动继续。
"""
