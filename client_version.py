"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.7.2"
RELEASE_TITLE = "自定义最低评分与全新客户端图标"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.7.2 · 自定义最低评分与全新客户端图标

## v1.7.2 · 本次更新

- 「综合搜索」和「已记录」都能直接设置最低评分。可选常用分数，也可输入两位小数。填 4.25 会显示 E/EX 平均评分达到 4.25 分的作品，含 4.25 分。留空或填 0 表示不限。
- 可只按评分搜索，也可搭配标签、标题和收藏数。设置下限后会隐藏没有 E/EX 评分的作品，包括未匹配的 N 站作品。翻页、排序和套用搜索方案都会保留评分条件。
- Windows 客户端换用红色书本与金色书签组成的 E 图标，适配不同大小的任务栏和文件图标。

**Windows 升级**

可从 v1.7.1 直接更新。手动升级请先备份并退出，校验并完整解压 ZIP，替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停两站采集并关闭定时任务，完整备份后停服。核对 Python 3.14 和订阅依赖 PyNaCl，本版无新增依赖或数据迁移。保留资料和私有配置，更新源码与静态资源后重启。检查版本、搜索、队列和阅读状态，按需重填 Cookie 或 API Key，验证后手动继续。
"""
