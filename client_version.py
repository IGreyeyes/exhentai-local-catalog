"""Public release metadata. Bump the version and notes for every client release."""

APP_VERSION = "1.5.0"
RELEASE_TITLE = "收藏数只读订阅、同步进度与发布管理"
REPOSITORY = "IGreyeyes/exhentai-local-catalog"
PACKAGE_NAME = "ExCatalog-Windows-x64.zip"
RELEASE_NOTES = """# v1.5.0 · 收藏数只读订阅、同步进度与发布管理

## v1.5.0 · 本次更新

- **公共收藏数改为只读订阅。** 停用旧客户端上传和 Cloudflare 同步。配置订阅地址后默认自动检查，确认后下载，也可开启自动合并。
- **同步进度可见。** 显示下载量、速度、预计剩余时间和合并条数。支持暂停续传、取消、签名与文件校验。
- **按采集时间合并。** 在线和离线均接受较新的成功记录，同时间保留本地。默认补充缺失的失败记录，保留个人阅读状态。
- **新增服务器发布管理。** 支持匿名完整包、增量包、定时与手动发布、回退、公告和流量限制。公共下载默认关闭。

**Windows 升级**

先备份并退出，校验并解压完整 ZIP。保留 `data`、`logs`、`backups` 和 `e-hentai.db.zstd`。服务开放后，在「资料库维护 → 在线同步」填写管理员提供的订阅地址。无需迁移旧云端数据。

**Linux 源码升级**

暂停采集、备份并停服。核对 Python 3.14、Zstandard 和 PyNaCl，更新源码及静态资源，保留资料与私有配置。同步状态表自动创建。重启检查资料和队列，按需重填 Cookie、验证后手动继续。发布服务需另行配置。
"""
