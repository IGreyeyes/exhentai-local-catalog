"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.7"
RELEASE_TITLE = "加快「已记录」翻页，支持展开长标题"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.7 · 加快「已记录」翻页，支持展开长标题

## v1.5.7 · 本次更新

- 「已记录」在资料未变化时复用统计结果，并提前读取下一页的作品信息。查看全部记录并按收藏数排序时，优先按索引定位作品。
- 翻页时保留当前列表并显示进度。读取失败时提示原因，可直接重试。
- 「已记录」和「标签搜索」的缩略图标题最多显示三行。长标题可用书签下方的箭头展开或收起，点击标题仍打开源站。

**Windows 升级**

可用「检查客户端更新」。手动升级请先备份并退出，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停采集、备份并停服，核对版本与 Python 3.14 环境。无新增依赖或资料库迁移。保留资料和私有配置，更新源码与静态资源后重启，检查翻页、阅读状态和采集队列。按提示重填 Cookie，验证后手动继续。
"""
