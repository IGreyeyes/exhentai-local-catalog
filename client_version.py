"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.5"
RELEASE_TITLE = "全部标签浏览与多选"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.5 · 全部标签浏览与多选

## v1.5.5 · 本次更新

- 从侧栏、标签搜索或「已记录」打开「全部标签」，按热门或 A–Z 浏览。支持按类别、英文首字母和中英文关键词查找。
- 每个标签旁显示全库作品数，包含历史版本和已移除记录。未翻译的标签显示原文。
- 支持跨页多选、包含和排除，可选全部匹配或任一匹配。应用后回到原页面筛选，保留其他筛选条件。不会修改黑名单或启动采集。

**Windows 升级**

可用「检查客户端更新」。手动升级请先备份并退出，校验并完整解压 ZIP，只替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停采集、备份并停服。核对版本与 Python 3.14 环境，本次无新增依赖或资料库迁移。保留资料和私有配置，更新源码及静态资源后重启，检查服务、标签页和队列。按提示重新填写 Cookie，验证后手动继续。
"""
