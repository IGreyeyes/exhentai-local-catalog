"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.9"
RELEASE_TITLE = "作品标题支持 N 站直达与搜索"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.9 · 作品标题支持 N 站直达与搜索

## v1.5.9 · 本次更新

- 「标签搜索」和「已记录」新增 N 站打开方式。无需下载 N 站目录，点击标题即可搜索。打开搜索结果不计入作品的「已点开」次数。
- 在「资料库维护 → 作品目录」可下载或更新 N 站目录，支持取消和断点续传。下载后可选「优先直达」或「始终搜索」。未匹配到可靠版本时自动搜索。
- 作品详情可输入 N 站编号或链接手动绑定，也可为单部作品选择「仅搜索」或「恢复自动」。原有 E/EX 采集来源、收藏数和阅读状态保持不变。

**Windows 升级**

可用「检查客户端更新」。手动升级请先备份并退出，校验并完整解压 ZIP，只替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。N 站目录可选，无需重新下载原作品目录。

**Linux 源码升级**

暂停采集、备份并停服，核对版本和 Python 3.14 环境。无新增依赖，无需迁移原资料库。保留资料与私有配置，更新源码和静态资源后重启，检查服务、作品跳转、阅读状态及采集队列。按提示重填 Cookie，验证后手动继续。
"""
