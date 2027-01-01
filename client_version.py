"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.9.1"
RELEASE_TITLE = "修复客户端更新重试时绕过系统代理的问题"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.9.1 · 修复客户端更新重试时绕过系统代理的问题

## v1.9.1 · 客户端更新

- 选择「跟随系统代理」后，检查更新、下载和刷新更新日志失败时，重试不再自动切到直连。
- 开启系统代理或更换端口后，下一次请求就会读取新设置，无需重启客户端。下载跳转到附件域名时也会重新判断连接方式。
- 更新窗口显示当前请求使用的系统代理、自定义代理或直接连接。下载时显示已下载量和总大小，中断后会提示重试次数和续传状态。

**Windows 升级**

旧版下载本次更新时仍使用旧逻辑。若反复卡住，请先开启系统代理，再退出并重新打开客户端。也可备份并退出后，校验并完整解压 ZIP，只替换 `ExCatalog.exe`、`_internal` 和说明文件，保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。

**Linux 源码升级**

从 v1.9.0 升级无需新增依赖或迁移数据。暂停采集和定时任务，等同步、索引和发布完成，核验完整备份后停服。保留资料、队列、日志、目录压缩包及私有配置，更新源码和静态资源后重启。核对版本、服务、搜索和采集断点，按需重填并验证登录信息，手动继续采集。失败时恢复旧程序和对应备份。
"""
