# 开发、源码运行与验证

本文面向开发者和需要运行源码的用户。桌面 exe 的下载与日常使用见 [README.md](README.md)，普通桌面用户无需安装 Python。

## 开发环境

- Windows 桌面开发与打包使用 Windows x64、Python 3.14 和 Windows Python 启动器；Linux 服务器端使用 Python 3.14 运行源码浏览器服务。
- 本地浏览依赖 Python 标准库，订阅验签和发布另需 PyNaCl；桌面和构建依赖使用 `requirements-desktop.txt`。
- 桌面运行需 WebView2。源码与 exe 共用业务逻辑，资源与个人资料路径由 `runtime_paths.py` 管理。
- 修改和测试时使用临时资料库；维护现有资料前先通过应用内备份保存副本。

## Windows 与 Linux 的持续兼容要求

后续所有更新同时面向 Windows 客户端和 Linux 服务器端，包括现有 Ubuntu 采集服务器。共享代码需检查依赖是否跨平台、路径与大小写、文件权限、代理设置、数据迁移以及进程重启后的任务恢复。Windows DPAPI、WebView2、原生文件选择和客户端安装更新应与通用服务隔离；Linux 使用适用的安全实现或在操作区域明确说明限制，不能退回明文保存凭据。

影响共享功能时，分别在 Windows 和真实 Linux 环境中，用临时资料库、模拟源站验证受影响的流程。报告分别列出通过、失败、平台专属跳过及尚未实测的项目；只在 Windows 通过或完成静态检查不代表 Linux 验证通过，不在正式服务器资料库中试采或试验更新。

新版交付除完整 Windows 客户端包外，还需说明 Linux 兼容性和服务器源码升级步骤：暂停采集并备份，核对版本、依赖与迁移要求，更新程序后重启并检查服务；保留数据、进度、阅读状态、日志、备份、目录压缩包、私有代理及 SSH / systemd 配置，准备失败回退。重启后按实际情况重新填写 Cookie、验证并由用户继续任务。准备发布文件不会自动升级线上服务器；只有用户明确要求更新服务器时才执行并核对结果。

## 首次安装与启动

以下步骤用于源码浏览器版。普通桌面用户按 [README.md](README.md) 获取完整 exe 发布包即可。

### 1. 获取项目代码

在 GitHub 仓库页面选择 **Code → Download ZIP**，解压到一个固定文件夹；也可以使用 GitHub Desktop 克隆仓库。

后文的“项目根目录”指直接包含 `app.py`、`prepare_database.py` 和 `启动搜索.cmd` 的文件夹。不要在 ZIP 压缩包内直接运行脚本。

### 2. 安装 Python

从 [Python 官方下载页面](https://www.python.org/downloads/)安装 Python 3.14，并确保安装了 Windows Python 启动器，使 `py` 命令可用。

双击脚本会自动检查是否能启动 Python 3.14。未安装或启动器不可用时，窗口会显示安装提示；完成安装后重新双击即可。只安装其他 Python 版本或只有 `python` 命令时，这些脚本不能直接启动。

### 3. 下载作品目录

打开 [URenko/e-hentai-db 的 nightly 发布页](https://github.com/URenko/e-hentai-db/releases/tag/nightly)，下载 **`e-hentai.db.zstd`**，放到项目根目录。

使用 SQLite 格式的 `.zstd` 包，旧 MySQL 包不再更新。若浏览器保存为 `e-hentai.db (1).zstd` 等名称，请先整理为准确的 `e-hentai.db.zstd`。保留一份原始压缩包副本便于重新准备数据。

此时目录应类似：

```text
exhentai/
├─ app.py
├─ prepare_database.py
├─ initialize_catalog.py
├─ 首次安装.cmd
├─ 启动搜索.cmd
├─ static/
└─ e-hentai.db.zstd        # 自行下载，不在代码仓库中
```

### 4. 双击首次安装

双击项目根目录的 **`首次安装.cmd`**，保持窗口打开并等待。程序会依次：

1. 检查 Python 3.14 与本地压缩包。
2. 流式解压为 `data/catalog.sqlite3`，检查数据库结构。
3. 检查 SQLite 完整性、建立查询索引并生成目录概况。
4. 本地没有词库时下载官方中文词库。
5. 启动本地服务，在默认浏览器打开搜索页面。

**`启动搜索.cmd` 也具备相同的首次准备能力**，没有资料库时会自动准备，准备完成后的日常启动直接打开网页。已有作品目录、收藏资料和词库会保留，不会因为再次双击就重新覆盖。

大目录的解压、检查与索引需要等待，窗口会显示当前阶段。中断建索引后可以再次双击继续准备；中断解压留下 `.partial` 时，先按提示核对并另存未完成文件，再重新准备。避免同时开启多个准备窗口。

词库下载失败会显示提示并继续启动英文标签搜索。之后进入 **资料库维护 → 中文词库 → 安装中文词库**即可补装。后续更换作品目录按 [README 的常用操作](README.md#常用操作)进入维护页检查并应用，不要重新执行底层解压来覆盖旧库。

### 5. 确认可用

默认浏览器会打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)。

确认页面已连接本地服务、显示作品记录数与标签数，再输入 `language:chinese`，从建议中选中并点击 **搜索资料库**。能看到结果，就完成了首次准备。

首次准备完成后，日常使用只需双击启动脚本，无需重复解压和建索引。

```mermaid
flowchart TD
    A[获取代码并安装 Python 3.14] --> B[下载作品目录到项目根目录]
    B --> C[双击首次安装.cmd]
    C --> D[自动解压、检查并建立索引]
    D --> E[自动准备中文词库<br/>下载失败可在网页补装]
    E --> F[启动本地服务]
    F --> G[组合标签并搜索全部匹配作品]
    G --> H{是否需要收藏数}
    H -->|只查询元数据| I[浏览结果并打开源站]
    H -->|需要| J[配置访问并验证一条作品]
    J --> K[预估并确认开始采集]
    K --> L[查看记录和标记阅读状态]
    L --> M[备份资料并停止服务]
    I --> M
```

## 构建桌面发布包

### 官方订阅配置（v1.5.1 起）

客户端默认使用官方订阅，已有自定义地址或 EXCATALOG_SUBSCRIPTION 仍然优先。GitHub 正式 Release 另附 `ExCatalog-Subscription.txt`，UTF-8 单行内容形如 `https://sync.example.invalid:8080/excatalog-sync#公钥`，井号后是 64 位十六进制发布公钥。该附件独立于客户端 ZIP，管理员单独维护，不进源码。只放公开地址和公钥，不允许放私钥、账号、认证头或用户数据。

客户端先读取最新正式版附件。如果找不到，兼容回查 v1.5.1 的同名附件。换地址时更新公开附件，保留原签名密钥。验签公钥的 SHA256 指纹内置于 subscription.py，计算对象为小写十六进制公钥的 ASCII 文本。轮换密钥需要随新版客户端更新指纹。清单验证成功后缓存地址，手动检查会重新获取配置。

共用现有 HTTPS 站点时，将独立片段放在对应的 server 块内。保留原站点及其他服务的 include，避免直接替换整个站点。仅将 GET 清单和包请求交给独立的分发端口，禁止透传站点登录信息。测试通过后平滑重载 Nginx。

```nginx
location = /excatalog-sync { return 404; }
location ^~ /excatalog-sync/ {
    if ($uri !~ "^/excatalog-sync/(manifest|packs/[0-9a-f]{64})$") { return 404; }
    if ($request_method != GET) { return 405; }
    proxy_pass http://127.0.0.1:18766/;
    proxy_pass_request_body off;
    proxy_pass_request_headers off;
    proxy_set_header Host 127.0.0.1:18766;
    proxy_set_header Content-Length "";
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header Range $http_range;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 90s;
    proxy_intercept_errors off;
    default_type application/octet-stream;
    add_header X-Content-Type-Options nosniff always;
}
```

v1.5.0 发布服务与本次客户端兼容，已部署的发布服务无需为官方订阅入口重启。测试环境设置 EXCATALOG_NO_BACKGROUND_SYNC=1 可关闭后台定时器，仍可在模拟服务上手动检查并同步。

### v1.7.1 搜索、索引与个人选择

- 从 v1.7.0 升级无需手动改表。新索引先写入 data/cross-index.build.sqlite3，分批保存两站游标和已比对位置。只有核对目录来源、匹配关系和统计后才替换完整索引。版本不符或目录切换时重新建立，N 站后续变动继续用变更序号增量核对。确认服务用户可在资料目录新建、重命名文件，磁盘可同时容纳两份索引。
- edition_match.py 先按标题和页数缩小候选，再用原字段核对语言、署名、章节和版本。仅相似的候选不自动合并。personal_links.py 只迁移个人编号、仅搜索设置和否决项，search_library.py 只保存搜索条件。两者沿用资料库设置，不随分发端上传。恢复个人备份后需核对绑定和标记。
- 组合筛选先按各站标签检索，再按关联关系去重和排除。分页缓存只保留有限窗口，资料变更后失效。N 站采集可复用已校验但尚未提交的列表，重启保持暂停。同步在下载前和合并前估算磁盘用量，按批写入，完整重放只撤回缺失的订阅来源记录。
- 专项测试使用 python -B -X utf8 -m unittest discover -s tests -p "test_catalog_171.py" -v。正式交付仍需双平台全部回归及客户端升级、失败回退和隐私检查。

### v1.7.0 双站搜索与订阅

- 两站的 `favorite_history` 分别保存在 `favorites.sqlite3` 和 `nh-catalog.sqlite3`。迁移用已有的 `checked_at` 建立初始读数，后续由同一事务内的触发器追加。相同编号和时间戳只留一条，缺失值不入表。旧版导出的 E/EX 分享文件仍兼容。N 站历史和进度需完整备份。
- `cross_catalog.py` 在 `data/cross-index.sqlite3` 中建立可重建索引。首次运行索引标题、页数和 N 站标签。E/EX 目录替换后重读标题并核对候选内容摘要，N 站按变更序号定位新旧标题关联。单独刷新收藏数不会触发整库重新匹配。标题键只用于缩小候选范围，最终比对原字段。自动匹配必须在两个方向都唯一。个人设置仍在 `app_settings`，不会发布。
- `dual_search.py` 在分页前合并记录、过滤和排序。可用来源为 `ex`、`nh`、`all`、`both`、`ex_only`、`nh_only`。阅读表中正数对应 E/EX，负数仅表示未匹配的 N 站记录。关联变更后按当前关系临时汇总，队列和站点 API 始终使用原站正编号。封面缓存在 `data/nh-covers`，只向固定缩略图域名发起无凭据请求。
- `insights.py` 计算单站榜、双站百分位均值、增长及新作榜。增长仅比较两端新鲜度合格的真实读数。排行榜取全库前 10、30 或 100 条。自动和手动匹配的版本均可参与，未知收藏数不参与。
- 原签名清单继续包含格式 1 的 E/EX 完整包和增量链。可选的 `channels` 分别提供 N 站目录、最新收藏数、自动候选对应关系及两站各自的最近 93 天读数。各分项分别编号和选择增量链，共用签名、SHA-256、Range 续传和下载限额。仅在同版本匹配输入摘要一致且候选唯一时复用发布端自动匹配。客户端检验所有下载，再用同一 SQLite 连接附加 N 站目录，在事务中合并。取消或写入失败回滚，避免覆盖较新的本地收藏数。
- 服务器的 N 站分发与历史分发默认关闭。先确认上游授权、适用条件与署名，再按需启用。不要把数据库、代理、密钥、个人绑定、阅读记录或日志直接暴露给分发端。预览包大小后核对单 IP 每日限额、月流量和磁盘空间。N 站内容变化无需 E/EX 版本变化即可发布。原来的历史回退只影响 E/EX 收藏数。清单和包沿用原两个下载路径，无需为新页面开放管理接口。

```mermaid
flowchart LR
  A[E/EX 目录和收藏数] --> C[按候选版本核对]
  B[N 站目录和收藏数] --> C
  A --> D[按原采集时间记录读数]
  B --> D
  C --> E[自动匹配索引]
  C --> F[按授权发布分项订阅]
  D --> F
  F --> G[客户端验签与合并]
  G --> E
  E --> H[结合本地手动绑定]
  H --> I[跨站搜索、排序和阅读]
  D --> J[收藏趋势与排行]
  H --> J
```

**Ubuntu 源码升级与回退**

1. 暂停 E/EX、N 站任务，关闭定时采集与每日采样，等待审核批次、目录更新、发布、同步和当前请求完成。记录版本、各队列与断点、收藏数和阅读状态统计。完成包含目录的资料备份并停服，建立升级回退快照，核对文件摘要与 SQLite 完整性。
2. 确认 Python 3.14 含 SQLite 和 `compression.zstd`。订阅与发布沿用 PyNaCl，没有新增第三方依赖。保留程序目录下的资料、日志、备份、压缩包、私有代理和发布配置，保留 SSH 与 systemd 配置。只更新程序源码、静态资源与说明文件，保留原有文件所有者及写入权限。
3. 通过原 systemd 服务重启。核对本机状态接口、两站采集页、跨站匹配、订阅和日志。确认版本为 v1.8.8、索引就绪、队列和阅读记录保留，检查本地推荐、收藏夹和新作提醒。从 v1.8.2 升级时自动建立本地标签队列并导入旧库已有的未解析编号，无需手工迁移。日期回填由用户启动。用双站更新时间条件检查筛选与结果，确认采样和定时开关均处于关闭状态。Cookie 和 API Key 按需重填并验证，人工继续，不能自动启动真实采集。
4. 如失败，停服并恢复上一版程序和对应快照，重新检查。只有新快照校验、服务健康和资料队列核对成功且已记录对应结果后，才按服务器现有 `ops/upgrade-backup-policy.json` 运行 `ops/retain-upgrade-backups.py --apply`。仅轮换旧的受管升级快照，保留最近一份完整回退，普通资料备份和手动备份不参与。

**隔离验证**

Windows 与 Linux 均可执行 `python -B -X utf8 -m unittest discover -s tests -p "test_dual*.py" -v`。所有目录、读数和源站响应均由测试生成。界面样本用 `python -X utf8 tests/visual_dual_server.py` 启动，按回车退出。完整回归应另跑 `python -B -X utf8 -m unittest discover -s tests -v`。打包后运行 `tests/verify_packaged.py` 验证独立程序及内嵌 WebView2。

### 订阅发布、采集队列与断点续传（v1.8.8，合并 v1.8.6 和 v1.8.7）

- 从 v1.8.5 升级不增加依赖。暂停两站和采样，检查单次发布、每日发布和自动续传，避免维护期间到期。保留整个发布目录、systemd 凭据、代理、日志和资料。首次载入 N 站目录时补建 nh_waiting_items，按需建立 nh_date_repair 和 nh_date_gaps。备份和恢复时包含 N 站目录。旧版本不了解新队列，回退需搭配升级前的完整快照。
- N 站仅有一个网络工作线程。当前断点和等待队列存放于 nh_state，不包含访问凭据。智能采集预估确认后冻结待采编号，切换时在同一事务内转移断点与待采编号。日期与智能日期任务按服务本地日共用预算，网络重试前也要预留一次。重启不会自动开启真实采集。
- 发布端在 publication.json 中保存单次计划、每日失败后的重试时间和最近 50 次操作。签名、文件长度、SHA256 和增量连续性均核对成功后才替换清单。订阅通知与采集中断通知共用 EXCATALOG_ALERT_WEBHOOK，分别开启，不写入发布清单。
- 订阅清单仍为格式 1，原有分项仍为 EXCH170。签名清单中每个 nh_catalog 标准增量可附带一个 compact 描述，编码为 dates-v1。EXCH188 仅用于匹配基线的精简增量，三列记录依次为编号、0、上传时间。标题、标签等其他变化仍保留完整行。无精简包、缺失基线或增量较大时沿用原来的增量或完整包。旧客户端可忽略新字段。
- 服务端仍执行下载额度与限流，反向代理需透传 Range、Content-Range、Retry-After。可选透传 X-ExCatalog-Limit 与 X-ExCatalog-Range。启用恢复后，到期先重新验签并计算下载计划，再复用摘要一致的断点。旧客户端与新客户端共用下载配额。
- 预览、普通发布和每日计划分别验证。验收时用临时库、模拟源站和临时签名密钥测试任务切换、重启及旧客户端兼容性。真实发布端的单次计划会改变公共下载，不能用于代替隔离测试。

### N 站日期和标签升级

v1.8.3～v1.8.5 合并交付。升级时包括新增的 `nh_tags.py`、`server_status.py` 和 `static/server-status.*`。首次打开旧库时需要写权限。完整资料备份包含 N 站数据库、标签队列和断点，普通资料备份不含 N 站库。

月度文件以 `UPLOAD_DATE` 为准，支持 Unix 秒和日期时间字符串，未写时区时按 UTC 解析。已用同一版本上游 SQLite 的整数时间核对，部分旧文件的 `FORMATTED_DATE` 领先 7 小时，不参与回填。回填按月提交，进度保存在 `nh_date_repair`。旧导入器的月度缓存会在正式更新目录时重新核对。仅补空日期不会改写收藏数的采样时间，沿用现有 `nh_catalog` 签名通道分发。

列表保存时将待补标签编号写入 `nh_tag_queue`，按作品保留尚未解析完整的标签关系 `nh_tag_pending`。名称入库、作品标签和署名更新、移除队列项在同一事务内完成。原有索引变更记录负责增量刷新。重启后不会自行补查，手动继续即可。队列与通知设置均不随公开订阅分发。

### 采集中断通知

可选。管理员在服务的私有环境中提供 `EXCATALOG_ALERT_WEBHOOK`，使用接收 JSON POST 的 HTTPS 地址。不要将实际地址写入仓库、客户端、日志或公开配置。应用不提供浏览器填写地址的接口。重启服务后在「服务器运行状态」勾选中断通知并保存。测试请使用隔离环境与模拟接收端。

通知仅发送 `site`、`reason` 和 Unix 秒 `at`。接收端需直接返回 2xx，程序沿用联网代理，不跟随重定向。超时或断线时结果未确认，程序不自动重发。页面按站点保留本次服务最近一次异常和发送结果。未配置时只显示本地记录。若要停用外发，取消勾选并保存。服务重启或人工暂停不会主动发送。

### 订阅发布与 N 站采集并发（v1.8.1）

- 仅在开启 N 站分发后，自动发布、手动发布和预览才会创建快照。`sync_channels.py` 从只读连接每批复制 512 个 SQLite 页，源库可继续写入。若写入导致复制两次重新开始，则只在余下复制期间保持一个读事务，按批检查 20 秒上限。整个复制过程按批检查 120 秒上限，停止或维护时中止。采集器原有 60 秒本地重试策略不变。
- 临时目录由服务账号在 N 站资料库旁创建，创建前检查主库大小及 100 MiB 写入余量，同步包另留空间。关闭源库连接后才挂接只读副本。目录、收藏数与历史读数取自同一副本，自动匹配仍来自就绪索引。只导出原有公开字段。快照不在下载目录内，不加入清单。用完先关闭连接再清理临时目录，兼容 Windows 文件占用规则。
- 快照失败时保留上次已发布的清单和订阅包，发布页提示处理方法。自动发布失败按原有策略稍后重试。仅更新订阅客户端不会改变发布端行为。无需修改日志模式、代理、依赖、采集间隔或分发格式。
- 通过 `tests/test_dual_sync.py` 核对采集保存与发布并发、同一份快照中的目录和历史读数、持续写入、超时释放、WAL、预览、失败清理、旧订阅和下次增量。使用临时资料库与模拟接口，不在生产资料库试写。

### 个性化推荐与作品发现（v1.8.0，合并 v1.7.6 至 v1.7.8）

本次没有新增第三方包。原有目录、任务队列和打开方式继续使用。首次打开个人资料库会创建 `folders`、`folder_works`、`discovery_rules`、`discovery_seen`、`discovery_events`、`recommendation_feedback` 等本地表。公开同步使用原有字段清单，不发布这些内容。保留 `favorites.sqlite3` 和一致的 WAL 快照，勿用公共订阅替代个人备份。使用 v1.7.5 及更早的代码无法管理新增个人数据。

```mermaid
flowchart TD
  A[关注作者或社团] --> C[仅在本地建立基准]
  B[对保存的方案开启提醒] --> C
  C --> D[保存命中过的两站原始编号]
  E[目录更新、采集完成、同步或重启] --> F{相关数据有变化}
  F -->|有| G[按原条件核对已匹配版本]
  F -->|无| H[沿用上次结果]
  I[立即检查] --> G
  D --> J[检查两站编号是否首次命中]
  G --> J
  J --> K[排除黑名单、看过和不看]
  K --> L[合并同一作品的来源并更新本地提醒]
```

- `discovery_alerts.py` 通过独立的只读连接检查数据版本，采集和同步空闲时每 15 秒核对一次。相对日期条件按小时复查，可手动立即检查。只对依赖变化的规则重跑查询。按 32,768 个原始编号分块保存压缩位图，同时记录匹配两端，关闭再开启时重新建立基准。每条规则的基准、提醒和检查状态同时提交。检索结束后先关闭读连接，兼容从回退日志形式的备份恢复。资料切换等待正在执行的检索离开。
- `personal_library.py` 按原站编号保存收藏关系，读取时合并当前有效绑定。夹内搜索在临时表限定范围并单独统计查询计划所需的行数。原生导出只在 Windows 桌面启用，浏览器使用文件下载。导入同名合并、重复编号跳过，内容错误整批回滚。收藏夹导出限制 32 MiB，更大资料使用完整备份。
- `recommendations.py` 从最多 400 部近期正向样本、关注标签、索引中的相关作品、近期更新和热门记录抽取候选。双站使用较高的实际收藏读数和可比增量，不直接相加。按标签 30、作者社团 25、阅读与收藏习惯 20、热度 10、增长 10 和近期作品 5 加权，另计主动降低权重的反馈。约 7 天增长沿用 7 至 8 天前的实测基线，要求末次读数在 24 小时内。结果最多 240 部，每页 24 部。没有训练、上传或远程推理。
- `discovery.py` 提供作者与社团统计、阅读统计和个人页面数据。阅读状态取有效配对中最近的标记，打开次数相加。统计只使用本地记录。签名订阅、共享收藏数与站点采集均沿用既有格式。连续滚动只保留最近 5 页卡片，选择集合独立保留。
- 执行 `python -B -X utf8 -m unittest discover -s tests -p "test_discovery.py" -v` 验证基准、筛选、撤销、导入、完整恢复及本机接口。另跑 `test_dual_sync.py` 验证签名更新触发提醒、个人数据留在原库。完整包验证覆盖桌面和仅 E/EX 环境的发现页面。

### 跨站匹配审核与智能纠错（v1.7.8）

- 已安装 N 站目录的用户从旧版升级时，跨站索引格式由 2 升至 3。确保新旧索引可以同时存放。后台分段重建，进度文件沿用原有机制。无需下载目录或连接源站。旧格式的订阅候选摘要不再复用，本地重新评估后才可自动关联。
- `edition_match.py` 与 `cross_catalog.py` 分别负责版本判断与候选发现。宽范围查找允许缺页数、相差一页或同系列的版本，常见系列按原始章节和页数细分。查找键不参与最终确认。新增的 `review_index.py` 预存每对依据，并在正向和反向关联确定后生成整组分级。N 站按变更序号定位旧标题、新标题和反向关联，仅收藏变化不会改变候选分级。E/EX 目录切换时完整重建。
- `match_review.py` 通过单独的只读连接查询审核列表。数量和相邻页编号按索引版本复用，按收藏数排序时还核对读数变化。卡片数据始终重新读取。封面只走原有的按需获取和代理路径。
- `match_batch.py` 将预览的编号与索引版本绑定，确认、否决和撤销分批提交。每批提交与 `link_history.py` 的个人记录使用同一事务。中途取消保留已提交部分。后续选择冲突时按作品跳过。个人记录保存在 `favorites.sqlite3` 的 `link_batches`、`link_edits`，不会进入公共订阅或个人绑定 JSON。备份恢复后可核对记录。
- `python -B -X utf8 -m unittest discover -s tests -p "test_match_review.py" -v` 检查冲突、批量操作、索引更新、编号筛选、回退和本地接口。原有双站采集、目录、同步和阅读记录测试继续执行。

```mermaid
flowchart LR
  A[采集或同步] --> B{版本资料变化}
  B -->|仅收藏数变化| C[更新读数和排序]
  B -->|标题、页数、署名或状态变化| D[复核相关作品与反向关联]
  D --> E{已有人工选择}
  E -->|有| F[保留选择，矛盾时提示复查]
  E -->|无| G[双向唯一且依据充分才自动关联]
  G --> H[其余候选进入待确认]
  H --> I[核对并预览批量操作]
  I --> J[分批保存个人选择和撤销记录]
```

### 智能采集与数据完整性（v1.7.7，合并 v1.7.6）

- 采集目标和采样条件由 `collection_policy.py` 校验。E/EX 沿用 `jobs`、`tasks`、`collection_failures`，保存原筛选和采样时间。N 站增加 `nh_smart_queue` 与 `nh_issues`，按页或作品事务推进断点。历史目录切换时保留队列，换机或恢复要使用包含 N 站目录的完整备份。每日预算保存在各站本地状态中，重复开关仅在内存中。新队列须由新版继续，回退旧版请保留当前文件并使用升级前的完整快照。
- 原有收藏数和历史读数表结构不变。两端增加 `search_changes` 及触发器，在同一写事务内区分读数、评分人数、上传时间和封面变化。跨站索引以提交后的关联版本区分有效改动。分页预读只保存编号和排序键，卡片重新读取数据和阅读标记。统计请求通过 `X-Search-Time` 沿用页面时间边界，并按 `read_version` 核对数据版本。
- `ex_updated` 与 `nh_updated` 支持 `missing`、`day`、`week`、`stale`、`custom` 和 `unmatched`。自定义起止日期为各自的 `_from`、`_to`，采用服务本地日期，按当日零点至结束日期次日零点前判断。数据质量接口 `GET /api/reading-quality` 复用增长榜的基准点算法。一次统计只使用同一个读取事务。
- `rating-check` 读取评分索引状态。补建与目录替换互斥，使用 SQLite 事务建立、分析及检查索引。取消只接受当前任务的编号，提交开始后不再接受取消。个人表和跨站匹配不参与重建。
- 没有新增第三方运行依赖，不切换现有日志模式。N 站诊断使用独立本地日志，既有 DPAPI、WebView2 和安装器仍隔离在 Windows。Linux 继续按原服务账号运行，检查资料库、日志、备份及临时目录可写，凭据不以明文持久化。
- 新增 `tests/test_smart_collection.py`、`tests/test_readings_177.py`。在临时目录用模拟源站验证请求选择、失败类型、暂停和续接、预算、计划失效、导入、历史基准、筛选和索引回滚。完整回归另含 v1.7.6 搜索专项。

### 搜索与筛选（v1.7.6）

- `GET /api/search` 默认返回作品和完整统计。页面用请求头 `X-Search-View: page` 先获取作品和准确总数。当响应含 `coverage_pending` 时，再用相同筛选条件请求 `/api/search/coverage`。切换查询会中断上次请求，旧结果不能更新列表。匹配总数变化时提示刷新。
- 空条件下按当前已提交的跨站索引统计有效条目，单独处理手动绑定但 N 站不可用的作品。日期排序沿用 E/EX 日期优先、缺失时取对应 N 站日期的规则，单独浏览 N 站仅用 N 站日期。已知值按选定方向排列，同值按 E/EX 和 N 站编号降序，缺失值在末尾。预读窗口保存排序值和编号，便于向前或向后定位。
- 作品页、预估和覆盖率各用独立只读连接。同一请求的 SQLite 进度回调检测连接断开，保留 30 秒查询上限。替换目录、提交订阅、恢复备份和启用重建索引前等待相关读取结束。原索引仍可读。跨站索引下次更新时补建不可用作品的局部索引，新准备的 E/EX 目录额外建立有效作品的评分索引。原 E/EX 库不因升级被改写。无需手动迁移或新增依赖。
- 两端使用 `python -B -X utf8 -m unittest discover -s tests -p "test_search_176.py" -v` 运行专项测试，覆盖六种来源、排序交界、翻页、旧索引、黑名单、统计分离、取消和维护互斥。完整交付仍执行全量测试及 Windows 便携包验证。

### N 站采集与跨站索引并发（v1.7.5）

- 跨站比对通过独立的只读连接按批查询 N 站作品和订阅匹配依据。读取一批后即释放读锁，语言、作者比对和统计不占用 N 站库。沿用现有索引格式与变更序号，保留每 20 页及任务结束时的更新请求。
- 采集线程只对 SQLite 的 `BUSY` 和 `LOCKED` 类错误重试，包括事务提交时的占用。等待前回滚事务并释放任务锁，网络请求与解析均在重试之外。作品、读数、计数与下一页在一个事务中提交，成功后才更新内存进度和速度样本。暂停会中断等待，随后单独保存暂停状态。占用超时直接停止，最后一次状态写入不会再等待一整轮。
- 没有新增依赖、表结构或日志模式切换。从 v1.7.4 升级时保留 N 站库和跨站索引，已有失败或暂停的任务需手动继续。断点无法写入时，下次启动仍把磁盘上的运行中任务当作暂停处理。访问凭据不写入断点。
- 用 `python -B -X utf8 -m unittest discover -s tests -p "test_nh*.py" -v` 检查占用、磁盘错误、限流、暂停和续接。用 `python -B -X utf8 -m unittest discover -s tests -p "test_dual*.py" -v` 核对索引比对期间采集提交、双站搜索、同步与恢复。测试仅使用临时资料库和模拟源站。

### N 站采集与旧目录兼容（v1.6.0 起）

- `/nh-collector` 与 `/api/nh/collector` 沿用本机服务、同源检查和操作令牌。历史导入与 N 站 API 采集互斥，和 E/EX 队列分开运行。API 只读固定的列表、标签和详情接口，使用现有网络代理设置。密钥仅在内存中，按需放在作品请求头中，拒绝跳转，不导入登录文件。
- `data/nh-catalog.sqlite3` 保留旧版 `works` 索引。首次保存 N 站设置或启动采集时按需创建 `nh_details`、`nh_tags` 和 `nh_state`。历史目录更新先构建临时库，合并 API 记录、标签缓存和断点，检查通过后再切换。v1.5.9 目录可以直接采集，首次手动更新历史文件会为旧的索引补录原始标题和日期。
- 一页作品和下一页进度在同一事务提交。列表无对应项不能证明下架。详情查询明确返回 404 或 410 时暂时排除自动匹配，保留手动绑定。重新在列表读到该作品可恢复自动匹配。收藏数以最后一次已知值为准，缺值不覆盖旧读数。
- 全量备份经 SQLite 在线备份接口包含当前 N 站库，普通资料备份不包含。恢复完整备份前先暂停两站任务并关闭定时采集。恢复后检查两个站点的进度、收藏数与阅读状态，重填所需访问凭据再手动继续。只更新 E/EX 目录不会替换 N 站库。完整 N 站数据库文件不会进入订阅包。v1.7 的分项订阅仅导出明确列出的公共字段。
- 用 `python -B -X utf8 -m unittest discover -s tests -p "test_nh*.py"` 跑临时目录、回环模拟接口、限流续接、历史合并和恢复测试。用 `node tests/visual_nh_links.cjs` 检查界面。可在命令末尾加解压版 `ExCatalog.exe` 的路径验证客户端静态资源与设置，此模式不会发起真实 N 站请求。

### 只读同步与 Ubuntu 部署（v1.5.0 起）

普通用户不运行下载服务。使用 Python 3.14（含 `compression.zstd` 和 SQLite），在服务专用虚拟环境安装 `PyNaCl==1.6.2`。运行 `python -m unittest discover -s tests -p test_subscription.py` 进行临时库、回环模拟分发验证。旧版 cloudflare 目录及其测试仅供历史追溯，不部署，不从旧公共库导入。

1. 先暂停采集、完成备份并核验可恢复性，停服。保留旧版程序、data、logs、backups、目录压缩包、私有代理、SSH 和 systemd 配置。更新程序源码和 static，核对客户端版本与上述依赖。订阅游标和纠正记录随资料库保存，无需人工 SQL。不要用新空库覆盖原库。
2. 在服务器上使用 systemd-creds 和主机密钥加密一个新的 32 字节随机 Ed25519 种子，设置仅管理员可读并单独安全备份，勿写入仓库或发给用户。仅首次生成，例如以管理员执行 `openssl rand 32 | systemd-creds encrypt --name=sync.ed25519 - /etc/credstore.encrypted/sync.ed25519`。已有凭据切勿覆盖。需要支持加密凭据的 systemd，不能用明文文件代替。
3. 在私有采集服务的 systemd 覆盖配置 [Service] 中添加 `LoadCredentialEncrypted=sync.ed25519:/etc/credstore.encrypted/sync.ed25519` 和 `Environment=EXCATALOG_PUBLISH_PORT=18766`。只在管理机配置。管理页面沿用本机回环和私有 SSH 转发，严禁把采集服务端口、资料库或发布目录映射到公网。
4. daemon-reload 并重启服务，检查服务状态、资料条数、阅读状态和采集队列；按实际状态重填 Cookie 并验证，手动确认后才继续采集。打开「资料库维护 → 在线同步」查看发布管理。可用「上传本地数据」进入已有的文件检查、预览及确认合并流程，确认后返回发布。发布对象是当前服务器资料库全部成功记录和无成功值的失败项，失败项包括匹配链接的作品标识、尝试次数和通用类别。不会发送原始报错或身份信息。
5. 首次发布后先保持公共下载关闭。使用单独的 HTTPS 站点，仅反代只读监听端口；覆盖客户端提供的 IP 头以正确限额。站点示例：

```nginx
location / {
    proxy_pass http://127.0.0.1:18766;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 90s;
}
```

6. 确认仅 /manifest 和 /packs/摘要 可下载，管理 API 均不可访问。开启下载并用临时客户端核对签名、下载和合并进度。订阅地址为 HTTPS 站点根地址、一个 # 和管理页显示的 64 位十六进制发布公钥，须通过可信途径发给用户。也可在客户端启动环境设置 EXCATALOG_SUBSCRIPTION。私钥不可外发。默认北京时间每天 04:00 发布，无变更不生成新版本；额外手动发布不影响定时任务。保留最近 7 个完整版本和 30 个增量；回退发布修订版本并暂停自动发布，需另行修正源库。同步流量预算按自然月、日限额按北京时间结算，只计本服务的数据包流量，不替代云厂商账单。
7. 检查失败时关闭公网下载，停服，恢复旧程序、备份库和原 systemd 配置后重启核对。升级快照仅在完整性、服务、资料与队列检查成功且记录成功标记后，依照 ops/upgrade-backup-policy.json 使用 ops/retain-upgrade-backups.py --apply 保留最近一份完整受管快照；失败不轮换。

v1.1.21 的可信候选批量审批由管理页一次确认后连续请求 `/v3/admin/pending/approve-trusted`。预览固定 max_id，按候选 id 推进 after，每批最多 5 条；每个 INSERT / DELETE 同时检查来源仍可信、候选 payload 和 checked_at 与本批读取值一致，并按公共采集时间保留较新记录。删除的过时候选与新公开数分别以 RETURNING 行计数，审计和写入同批事务完成。页面可停止后续请求，错误后保留已完成批次；新增候选不进入原范围，跳过的改变记录可重新读取后处理。`tests/cloud_sync_fixture.mjs` 提供临时内存 D1 适配器，`tests/visual_trusted_pending.cjs` 验证真实管理 HTML、确认取消、正常完成、停止与失败后继续及小窗口，不访问生产服务。

构建机需 Windows x64、Python 3.14 和 Windows Python 启动器。普通用户不需要这些开发工具。

```powershell
powershell -ExecutionPolicy Bypass -File build_desktop.ps1
```

旧发布目录中的 EXE 正在运行时，使用项目内的独立程序输出目录，避免构建器清理正在运行的目录：

```powershell
powershell -ExecutionPolicy Bypass -File build_desktop.ps1 -ProgramOutputRoot build/release-check
py -3.14 -X utf8 tests/verify_packaged.py --program-directory build/release-check/ExCatalog
```

这会将文件夹版程序放入指定目录，公开 ZIP、SHA256SUMS.txt 和发布正文仍输出到 `dist/`；ZIP 内目录保持 `ExCatalog/`。独立输出路径必须位于项目内，不能包含个人资料。

脚本创建独立 `.venv-desktop`，安装固定版本依赖并输出：

- `dist/ExCatalog/ExCatalog.exe`：完整文件夹版中的启动程序。
- `dist/ExCatalog-Windows-x64.zip`：可分发的完整程序包。
- `dist/SHA256SUMS.txt`：压缩包的 SHA-256 校验值。
- `dist/RELEASE_NOTES.md`：可复制到 GitHub Releases 的中文更新说明。

构建前扫描将上传的源码；打包后扫描 ZIP、内置 ZIP 和 exe 中的解压 Python 模块，检查本机用户路径、明显密钥及个人资料文件。任何检查失败都不能上传。另可运行 `.venv-desktop\Scripts\python.exe -X utf8 verify_release.py --package dist/ExCatalog-Windows-x64.zip`。

构建不会收集 `data`、`logs`、`backups` 或作品压缩包。若发布输出目录已有用户资料，脚本会拒绝覆盖，请先另存资料。

源码桌面启动：

```powershell
.venv-desktop\Scripts\python.exe desktop.py
```

也可双击 `启动桌面.cmd`。源码与 `.venv-desktop` 环境齐备时，该入口优先运行当前源码，并显式使用原项目资料目录；不再因 `dist/ExCatalog` 里留有旧 EXE 而启动旧版。独立输出目录中的完整程序仍可直接运行，需使用原资料时传入 `--data-root`。启动前关闭旧窗口，不在真实资料库里做验证试验。

打包后的隔离验证（需要先完成构建）：

```powershell
py -3.14 -X utf8 tests/verify_packaged.py
```

该脚本使用临时测试资料，移除子进程 PATH 中的 Python，验证实际 exe 的 WebView2 页面、导出、备份与正常退出。直接运行 `ExCatalog.exe --verify-desktop "D:\检查结果.json"` 也可生成桌面隔离验证报告及页面截图。以上验证不使用真实账号和个人资料。

## 命令行用法

以下命令都在项目根目录执行。

### 常用命令

```powershell
# 自动完成首次准备并打开网页
py -3.14 launch.py

# 需要逐项处理时，手动准备作品目录
py -3.14 prepare_database.py
py -3.14 initialize_catalog.py

# 更新词库
py -3.14 update_translations.py

# 启动服务并打开浏览器
py -3.14 launch.py

# 启动服务但不打开浏览器
py -3.14 launch.py --no-browser

# 停止默认端口上的服务
py -3.14 launch.py --stop

# 在线轻量 / 完整备份
py -3.14 -X utf8 maintenance.py backup
py -3.14 -X utf8 maintenance.py backup --full

# 导入根目录中已经下载的新版压缩包
py -3.14 -X utf8 maintenance.py import
```

`initialize_catalog.py` 的命令行入口使用默认 `data/catalog.sqlite3`，没有自定义路径参数；维护页会为候选目录调用同一初始化逻辑。

### 前台运行与自定义端口

```powershell
# 在当前终端运行，便于查看启动错误
py -3.14 app.py

# 自定义端口示例
py -3.14 app.py --port 8766
```

自定义端口示例的页面地址为 [http://127.0.0.1:8766](http://127.0.0.1:8766)。`launch.py`、双击脚本和命令行维护工具固定使用 **8765**，不会自动连接自定义端口；使用自定义端口时，通过该端口的网页维护 / 停止服务，或在前台终端按 Ctrl+C 结束。

### 可选校验与路径参数

```powershell
# 使用其他位置的压缩包，仍解压到默认数据库
py -3.14 prepare_database.py --source "D:\Catalog\e-hentai.db.zstd"

# 将下面占位文字替换为可信来源提供的 64 位校验值
py -3.14 prepare_database.py --sha256 "压缩包的SHA-256值"
py -3.14 update_translations.py --sha256 "词库压缩包的SHA-256值"
```

上面两条 `--sha256` 命令是模板，执行前替换占位文字。也可用 PowerShell 检查本地文件：

```powershell
Get-FileHash .\e-hentai.db.zstd -Algorithm SHA256
```

校验需要与可信来源公布的值比较，只有自己计算出的值不能证明下载文件与来源一致。

`prepare_database.py` 另有 `--database`，`app.py` 也支持 `--database`，词库更新支持 `--url`；这些是高级入口。普通使用保持默认路径，便于启动脚本、索引初始化和维护功能协同工作；不要用底层解压命令替代已有目录的维护更新流程。

## 项目结构与数据文件

```text
exhentai/
├─ desktop.py                  # 内嵌窗口与打包后的辅助入口
├─ desktop_service.py          # 桌面服务启动与安全退出
├─ runtime_paths.py            # 程序资源与用户资料路径、服务互斥
├─ ExCatalog.spec              # Windows 文件夹版打包配置
├─ build_desktop.ps1           # 固定依赖、构建与生成发布包
├─ requirements-desktop.txt    # 桌面及构建依赖版本
├─ app.py                      # 本地 HTTP 服务、搜索、已记录与维护接口
├─ launch.py                   # 后台启动、打开页面、停止默认服务
├─ first_run.py                # 首次解压、建索引与词库准备
├─ prepare_database.py         # Zstandard 流式解压与表结构检查
├─ initialize_catalog.py       # SQLite 检查、索引与目录概况
├─ translations.py             # 译名解析、命名空间与标签建议
├─ update_translations.py      # 检查官方版本、校验并更新中文词库
├─ favorites.py                # 收藏数解析、缓存、队列、失败与阅读状态
├─ favorite_transfer.py        # 收藏数导出、版本兼容及按采集身份和增量合并
├─ collector_identity.py       # 采集者 ID、昵称校验与跨设备身份文件
├─ credentials.py              # Windows DPAPI 登录文件导入 / 导出
├─ covers.py                   # 公开封面代理与本地缓存
├─ maintenance.py              # 备份、恢复、新目录准备与切换
├─ static/                     # 搜索、记录、维护页面及样式和脚本
├─ tests/                      # Python 单元测试与浏览器回归脚本
├─ 首次安装.cmd
├─ 启动搜索.cmd
├─ 停止搜索.cmd
├─ 备份资料库.cmd
├─ 完整备份资料库.cmd
├─ 导入新版目录.cmd
├─ README.md
├─ THIRD_PARTY_NOTICES.md
├─ .gitignore
├─ e-hentai.db.zstd             # 自行下载；Git 忽略
├─ data/                       # 本地资料；Git 忽略
├─ logs/                       # 日志与运行信息；Git 忽略
└─ backups/                    # 默认备份位置；Git 忽略
```

| 文件 / 目录 | 用途 | 处理建议 |
| --- | --- | --- |
| `data/catalog.sqlite3` | 基础作品目录与本地查询索引 | 可重新导入；更新优先使用维护页 |
| `data/catalog_info.json` | 作品数、标签数、日期、初始化摘要 | 与当前目录配套保存 |
| **`data/favorites.sqlite3`** | 采集身份、收藏数及原采集者、失败、队列、阅读状态、点开次数与黑名单 | **个人资料核心文件，优先做好备份** |
| `data/tag-translations.json` | 中文词库 | 可单独更新，备份包含 |
| `data/tag-translations-info.json` | 词库来源、版本与校验摘要 | 随词库保存 |
| `data/tag-translations-check.json` | 最近一次官方版本检查结果 | 本机状态，不进入资料备份 |
| `data/tag-translations.previous.json` | 上一份词库 | 更新成功时生成，不在应用备份清单内 |
| `data/maintenance-settings.json` | 备份位置与自动备份配置 | 本机配置；网页恢复保留当前设置 |
| `data/covers/`、`data/covers.sqlite3` | 封面文件与缓存索引 | 可重新生成，不进入资料备份 |
| `data/.maintenance/` | 目录更新与备份恢复的暂存区 | 维护失败时先核对，不要在任务执行中清理 |
| `data/prepared-favorites-import.json` | 已校验收藏数文件的暂存信息 | 本机状态，不进入资料备份 |
| `logs/server.log` | 后台启动与运行诊断 | 启动失败时查看，不上传 |
| `logs/server-8765.json` | 本次默认服务的运行信息与本地操作令牌 | 程序管理，不上传或分享 |
| `backups/` 或自定义位置 | 带校验清单的独立备份 | 与源码分开保存，不上传个人备份 |
| `*.ehcred` | 加密登录文件 | 单独保管，换机时重新配置 |
| `*.ehfavorites.json` | 单独导出的收藏数文件 | 可用于合并迁移，Git 默认忽略 |
| `*.ehcollector.json` | 自己的采集身份与昵称 | 在自己的设备间迁移 ID，Git 默认忽略 |

不要在服务运行中直接复制单个 SQLite 主文件当作完整备份：已经提交的数据可能仍在 WAL 中。使用网页或备份脚本可以得到一致性副本。

## 开发与验证

同步及其单元测试需要 PyNaCl；桌面版额外依赖 pywebview / Python.NET，固定版本见 `requirements-desktop.txt`。修改源码后重新启动相应入口，桌面发布包需要重新构建。

运行 Python 单元测试：

```powershell
py -3.14 -m unittest discover -s tests -v
```

测试使用临时目录 / 数据库、模拟源站响应，覆盖查询、标签汉化、收藏数解析与缓存、预估确认、分批 / 分轮队列、失败记录、阅读状态、采集身份生成与迁移、原采集者转存、自己 / 他人 / 未知采集者的合并规则、旧版文件兼容、封面处理、加密登录文件、在线备份、目录更新回退、恢复与停止服务等行为，不需要真实账号或真实采集。真实源站访问需在本地页面通过 **验证并读取一条**单独确认。

v1.2.13 定时休息通过 `app_settings.collector_auto_pause` 保存非敏感开关及分钟数，无新增依赖或表结构迁移。运行中的定时休息保持原任务的 `running` 标记，由独立 `schedule` 状态区分采集和休息；使用单调时钟计时，休息时释放锁与数据库连接，暂停事件可立即中断。当前请求保存完毕后才进入休息，队列结束优先于休息；重启沿用原有暂停恢复规则，不保存自动唤醒计划。重试等待保留独立的最早请求时间，休息结束不会绕过重试间隔。

`tests/test_auto_pause.py` 使用临时资料库和本机回环模拟源站，覆盖设置校验及保存、循环休息、请求保存边界、手动暂停 / 结束 / 关闭、限流停止、服务重启续接、轮次停止、请求间隔与重试等待及 HTTP 搜索 / 采集。v1.2.13 在 Windows 和 QEMU 启动的真实 Alpine Linux 3.24（Linux 6.18、Python 3.14）中均通过上述 11 项及分轮、分批、评分全库相关测试，Linux 合计 47 项。Ubuntu 线上服务器未改动，Ubuntu 的部署、systemd 重启和私有代理尚未在该服务器实测；Windows DPAPI 登录文件、原生文件选择和更新安装不属于 Linux 验证范围。服务器升级仍须按前述备份、保留配置、重启检查及手动验证后续接流程执行。

`tests/visual_*.cjs` 与 `tests/visual_collector_server.py` 是浏览器回归辅助脚本，使用 Node.js / Playwright 等额外开发工具，不属于普通运行依赖，也不会随上述 `unittest` 命令执行。部分脚本包含本机测试环境路径，运行前需按自己的环境调整。

`tests/test_rating_library_collection.py` 与 `tests/visual_rating_library.cjs` 验证无需搜索的 `rating_full` 模式：固定全库范围及黑名单快照、评分和同分顺序、无评分位置、缓存跳过、预估确认、随机验证、暂停重启、原队列恢复及窄窗口。队列通过 SQLite 排序写入，完整候选不载入 Python 列表；恢复任务使用已保存的 `scope=library` 范围和任务优先级。

`tests/visual_favorites_share.cjs` 在 Git 忽略的 `logs/` 下创建独立模拟资料库并保留截图，验证折叠教程、导出文件对应的数量与原抓取时间范围、复制标题 / 正文、手动复制回退、取消 / 保存失败后清除旧信息、空文件、旧后台兼容及小窗口排版。收藏数 JSON 采用 version 3，保留 v2 的 `records` 成功快照并新增 `failures` 列表，仍导入 v1 / v2。失败仅包含 GID、源站、作品 token、原失败时间、尝试次数和固定失败类型，不复制原始报错或原设备 job_id。分享摘要分别描述成功与失败数量和时间，通过 `X-Favorite-Share-Info` 传回浏览器或桌面保存桥接，不重新读取可能已变化的资料库。

`tests/test_failure_transfer.py` 与 `tests/visual_failure_transfer.cjs` 使用两份独立临时资料库验证成功 / 失败共同迁移、刷新失败保留成功值、仅失败文件、目录暂缺链接、重复导入、旧文件、严格字段校验、跨列表同 GID、成功与失败冲突及同事务回滚。预览和写入均计算合并后实际保留的成功快照，再只接受时间严格更新的失败；导入预览的 `rules_version` 为 3，旧预览需重查。新建失败记录使用 job_id=0，不创建或复制任务队列。

## 发布新版客户端

遵循 `AGENTS.md` 的持续要求。每次用户功能更新：同步递增 `client_version.py` 的版本并填写中文更新内容，更新用户 README 与 `RELEASE_NOTES.md`，运行单元测试、构建脚本与隔离 exe 验证。

收藏数/评分数排序的分母来自作品页 `rating_count` 元素，采集收藏数时一并读取，保存在个人数据库的 `rating_counts` 表中，并保留独立的采集时间。基础目录与收藏数分享文件均不包含评分人数；导入收藏数不会覆盖本地分母，资料库备份与恢复包含该表。`tests/test_favorite_ratio.py` 验证解析、一次请求读取两个计数、验证与队列保存、小数除法、稳定分页、缺失 / 零值、旧记录和分享兼容、备份恢复；浏览器回归与打包 WebView2 隔离验证覆盖两页的新排序及四种视图。

用户在 GitHub Desktop 中检查并提交源码后，在本仓库 Releases 创建与客户端版本一致的正式版本标签，复制 `dist/RELEASE_NOTES.md` 的内容，上传 `dist/ExCatalog-Windows-x64.zip` 和 `dist/SHA256SUMS.txt`。GitHub 自动记录上传资产的 SHA-256 digest，应用更新器会读取并核对它。只上传上述公开发布文件，不要上传整个项目文件夹、日志、数据、备份或构建中间文件。发布完成后，通过客户端检查更新，核对版本号与资产名称。

客户端更新说明的已读版本保存在 `data/client-update-state.json`，属于本机配置，不写入发布包。安装器只替换允许清单内的程序文件，下载包含个人资料、路径穿越、重复成员、链接或校验不符时拒绝安装。

v1.1.22 的公共历史随 `static/release-history.json` 打包，`release_history.py` 将其与当前版本及可选 GitHub 分页历史合并。合并公告内的已确认版本单独列出并标注来源，未单独发布的版本不填发布日期。`/api/release-history` 只读内置日志，`/api/release-history/refresh` 要求本机会话令牌及正确 Origin；网络刷新不占资料库门锁。桌面检查更新共享该历史，按当前版本与目标版本的开区间／闭区间筛选正式版说明；安装后的未读说明按此前 acknowledged_version 汇总。刷新失败不阻断已验证的更新资产。`static/release-notes.js` 只用 DOM 文本节点渲染公开 Markdown，不插入原始 HTML或执行内容，链接仅支持无账号密码的 HTTP / HTTPS。回归包含跨版本范围、合并来源、分页与预发布、离线保留、请求授权及安全渲染。

v1.1.18 的客户端更新优先使用 HTTP/HTTPS 系统／环境代理，遇到临时网络错误后交替尝试直连，总计最多 4 次请求，重试等待 1、2、4 秒。下载通过 Range 续传，严格检查 Content-Range 的起点、总长度与范围；服务端返回完整响应时清空旧下载并重新计算 SHA-256。连接中断和提前结束可重试，范围、大小、校验、证书及本地文件错误不自动重试。所有重试耗尽后清理暂存区，保持旧程序和个人资料。`tests/test_client_updates.py` 使用临时安装目录、模拟响应及本机 HTTP 断流服务验证这些行为。

记录页显示方式保存在 `data/favorites.sqlite3` 的 `app_settings` 表的 `records_view` 配置项中；前端通过 `/api/preferences` 读取，通过受本机操作令牌保护的 `/api/records/view` 保存。旧网页缓存仅作为首次迁移来源，数据库设置优先，桌面 WebView2 继续使用临时浏览环境。打包验证会启动两个独立 exe 进程使用同一临时资料库，确认第二次启动恢复缩略图。

搜索结果复用 `static/gallery-cards.js` 的卡片和记录页样式；显示方式独立保存为 `search_view`，通过受本机操作令牌保护的 `/api/search/view` 更新。`tests/visual_search_views.cjs` 使用临时模拟资料库，验证四种视图、完整分组标签、零收藏与未知值、原采集者、源站切换、分页、标签筛选和新浏览器恢复独立设置，并在 `logs/` 保存大窗口和小窗口截图。`test_favorite_transfer.py` 覆盖旧目录缺失作品的分享导入、真实目录准备 / 切换 / 重载及重启后的自动 GID 匹配。

客户端启动更新检查由 `ClientUpdater` 的内存状态管理，每个桌面进程只启动一次后台查询；页面切换读取同一次结果。自动通知在本次运行中只领取一次，未读的本版本说明先显示。自动检查失败保持安静，手动检查仍可重试；启动检查不创建下载暂存区。`tests/visual_startup_updates.cjs` 使用模拟版本响应验证无新版、有新版、未读说明、离线及检查中切换页面的情况，打包隔离验证也使用模拟响应检查每个 exe 进程只请求一次。

`github_release_page.py` 解析公开最新正式发布页及 `expanded_assets` 附件列表。客户端更新 API 403 / 429 后，验证本仓库的正式 Latest 标签、附件所属列表、指定 ZIP 的 GitHub digest，再通过 HEAD 核对精确字节大小；页面脚本不作为公告文本，外仓库、预发布、重复或缺失 digest、无效大小均拒绝。已确认限流时按恢复时间在进程内暂缓 API 请求，公开页面继续遵守原代理及网络重试规则。`tests/test_update_rate_limit.py`、启动弹窗浏览器回归和打包验证覆盖回退、恢复、中文错误、重新检查及继续拒绝错误 SHA-256；检查不下载 ZIP 正文。

客户端 v1.1.16 的上传与下载独立配置：cloud_enabled 表示已启用的方向总开关，cloud_download_enabled 单独保存下载选择，旧 cloud_enabled 仅在尚无独立下载设置时作为兼容默认。v1.1.17 起未配置用户的上传和下载均默认不勾选，已保存的选择在重启后恢复；上传必须确认分享并保存。客户端公告确认后返回维护页引导地址，cloud_upload_guide_seen 在实际上传页面呈现后保存，中途退出会继续引导。

## 上传者昵称验证

`POST /api/cloud-sync/settings` 可附 `uploader_name`，本地持久保存；旧请求省略该字段时保留已有昵称。`POST /v3/register` 可附同名字段，服务端更新相同凭证绑定的来源名称；旧登记请求保留已有来源昵称。登记响应保持原三字段，兼容 v3 旧客户端。无 D1 表结构迁移。

验证覆盖昵称保存与进程重启、状态轮询不覆盖未保存输入、已确认队列不重传、空资料库已登记来源改名、断网重试、原采集者保留，以及凭证、封禁、昵称长度和控制字符检查；全部使用临时资料库和模拟服务。

## 批量上传与增量队列

上传事务采用 JSON 数组和集合 SQL，50 条与 5 条均使用五条事务语句；审批仍限制每批 5 条。额度表由 Worker 自动补建，设置需管理员认证并与操作审计一起提交。限流响应提供 Retry-After、X-Upload-Limit-Scope 和 X-Upload-Remaining，客户端保留确认并在剩余日额度不足整批时缩小批次。

本地资料修改触发器登记 dirty GID；快照与确认触发器维护有索引的上传队列。首次迁移保留旧确认，包含清理旧孤立快照，随后只序列化变化记录。`node tests/benchmark_cloud_upload.mjs` 使用临时内存 SQLite 与模拟时间验证 16505 条的请求数；不访问生产服务，也不衡量互联网速度。后台额度界面验证使用 `node tests/visual_cloud_policy.cjs`。

## 按来源与勾选批量审核

新批量接口使用集合 SQL，每批最多 50 条；默认基于当前公共快照排除异常，审批在事务内校验来源非封禁、原候选内容和公共时间。勾选请求携带 ID 及来源与完整 payload 的 SHA256 指纹，匹配页面版本后再核对事务版本。拒绝只删除匹配候选，审计与候选变更在同一事务。按来源使用候选 ID 上限和游标，新增候选不进入当前范围。原可信来源一键审批保留每批 5 条及原兼容接口。

`node tests/visual_pending_review.cjs` 在内存 SQLite 模拟服务中验证跨 100 条、默认保留异常、取消、完成首批后停止、重新继续、按来源拒绝、勾选批准与拒绝，以及小窗口布局。`tests/test_cloud_sync_worker.mjs` 覆盖指纹变化、事务前封禁、同作品最新候选、失败回滚、鉴权与字段校验。

## 上传前差异检查

Worker 用公共快照的采集时间判断是否跳过，元数据检查不扣日记录额度，仍需上传凭证、来源非封禁及频率配额。公共纠正状态接口分页返回 GID 和修订号；普通新快照不会使旧免上传确认失效，纠正、换库与历史回退触发重查。纠正前的旧快照提交时回到待审，默认批量审核保留。

客户端保存免上传确认与原 payload、dataset、revision、验证时间，并维护五分钟内的需要上传摘要结果；响应完整验证后才写确认。立即同步与 24 小时过期重查，数据在检查过程中变化时依靠 payload 匹配与 dirty 队列继续处理。`node tests/benchmark_upload_preflight.mjs` 用内存 SQLite、模拟时间验证 10000/15000/8000 场景的请求数和日上传条数，不访问生产服务或衡量互联网速度。

## 发布与公告范围

准备新版前先核对 GitHub 正式 Release 与工作区待发布版本，自动整合尚未发布的改动；已提交源码或存在 Tag 不作为正式发布依据，日期仅使用实际发布信息。Release 正文、RELEASE_NOTES 与客户端安装前后公告仅保留本次或实际合并版本及升级说明，不附历史更新概览、不聚合已发布的其他中间版本。完整历史保留在 release-history.json 和更新日志页面。尚未发布的本次版本可继续整理文案并重新构建同一版本，避免为公告编辑生成额外空版本。
