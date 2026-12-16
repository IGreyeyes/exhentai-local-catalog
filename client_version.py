"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.4"
RELEASE_TITLE = "采集诊断日志"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.4 · 采集诊断日志

## v1.5.4 · 本次更新

- 在「收藏数采集 → 采集诊断日志」查看中断、重试、冷却和每次自动恢复的时间与结果。可按分类筛选、翻页、刷新和复制当前页。
- 区分源站限流、HTTP 错误、代理隧道异常、TLS 失败和超时。记录请求耗时及是否经过代理，无法识别代理上游节点。
- 本地保留最近 5,000 条事件，不记录 Cookie、代理地址或作品链接。升级后开始记录，采集节奏与重试规则不变。

**Windows 升级**

可用「检查客户端更新」。手动升级请先备份并退出，校验并完整解压 ZIP，只替换程序、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

暂停采集、备份并停服。核对版本与 Python 3.14 环境，无新增依赖或资料库迁移。保留资料及私有配置，更新源码和静态资源，确保服务账户可写 `logs`。重启后检查服务、日志和队列，按提示重新填写 Cookie，验证后手动继续。
"""
