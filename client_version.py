"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.2"
RELEASE_TITLE = "标签候选可隐藏前缀、按类别显示"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.2 · 标签候选可隐藏前缀、按类别显示

## v1.5.2 · 本次更新

- **隐藏中英文前缀。** 取消勾选输入框上方的「显示前缀」，候选列表只显示标签名和原文。
- **按类别选择候选。** 例如，取消勾选「艺术家」、保留「角色」，搜索 `big` 时就不会列出艺术家，仍能看到匹配的角色。
- **搜索和「已记录」共用设置。** 排除标签和屏蔽标签也适用。默认显示全部类别和前缀，选择保存在当前资料库。已选标签和作品筛选条件不变。

**Windows 升级**

可用「检查客户端更新」。手动升级请备份并退出，校验并完整解压 ZIP，只替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停采集、备份并停服。核对版本和依赖，本次无新增依赖或数据迁移。保留资料及私有配置，更新源码和静态资源后重启，检查服务和队列。按需重填 Cookie，验证后手动继续。
"""
