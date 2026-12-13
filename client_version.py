"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.3"
RELEASE_TITLE = "服务器作品目录在线更新"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.3 · 服务器作品目录在线更新

## v1.5.3 · 本次更新

- **服务器直接下载作品目录。** 在「资料库维护 → 作品目录」点击「立即更新」，服务器从 GitHub 下载新版，无需本地上传。
- **自动更新默认关闭。** 开启后每天北京时间 14:00 检查，有新版才更新。下载按字节、更新按步骤分别显示进度。
- **默认不备份。** 新包校验通过后替换旧压缩包，可选更新前完整备份。切换会暂停采集，保留收藏数、阅读状态和原队列，之后需手动继续。

**Windows 升级**

可用「检查客户端更新」。手动升级请备份并退出，校验并完整解压 ZIP，只替换程序和说明文件。桌面客户端保留本地导入方式。

**Linux 源码升级**

暂停采集、备份并停服。核对版本和依赖，本次无新增依赖或数据迁移。保留资料及私有配置，更新源码和静态资源，重启后检查服务及队列。按需重填 Cookie，验证后手动继续。
"""
