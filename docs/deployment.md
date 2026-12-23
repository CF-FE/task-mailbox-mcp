# 部署与接入

## 现行运维入口

2026-12-23 起，**升级、备份和排查信箱进程都从 JP 开始**。云端与桌面继续使用原 HTTPS 地址，无需重新登记客户端。见[本次核验](verification.md#2026-12-23-信箱迁至-jp)。

| 位置 | 职责与检查项 |
| --- | --- |
| Vultr | Caddy 保留原 MCP、OAuth 发现和回调、观测上报及回执路径。回环 `8766` 由 `migration-forward@8766.socket` 接收，转到 JP 私网同号端口。旧 `task-mailbox.service`、`task-mailbox-pg-forward.service` 应保持停用且禁用自启。 |
| JP | 同名转发 socket 仅允许 Vultr 私网来源，送到 `127.0.0.1:8766`。唯一运行的 `task-mailbox.service` 在此处理 OAuth、MCP 和观测请求。保留 `TASK_PLATFORM_WEB_ENABLED=false`。 |
| JP → Win | JP 的 `task-mailbox-pg-forward.service` 将本机回环 `25432` 经私网 SSH 转到 Win PostgreSQL 回环。观测和平台会话仍需这条链路。参见[接线与核验](../deployment/windows/README.md#vps-接线)。 |
| Mac | 本机监控继续通过局域网直读已授权的 Win 数据，不经过公网代理。 |

分别在两端执行以下只读检查。预期两端转发 socket 均为 `active`、`enabled`。按需激活的代理进程在空闲时可能退出。

```bash
systemctl show -p ActiveState,UnitFileState task-mailbox.service task-mailbox-pg-forward.service migration-forward@8766.socket
ss -lnt 'sport = :8766'
curl -fsS --max-time 10 http://127.0.0.1:8766/.well-known/oauth-authorization-server/mailbox
```

若 JP 正常而 Vultr 失败，依次查两端转发单元、EasyTier 路径及允许来源。两端正常但公网异常时查 Vultr 的 TLS 和路径匹配。保留现网逐路径授权范围，勿用仓库宽匹配示例覆盖现网。平台查询失败时另查 JP 的 SSH 转发、Win 服务、TLS 与 schema。只读 `mailbox_usage` 验证 SQLite，无法证明观测可用。

### 备份与恢复

- **先定位生产文件。** 在 JP 读取 `systemctl show task-mailbox -p MainPID,WorkingDirectory,FragmentPath,DropInPaths,EnvironmentFiles`。以运行进程最终加载的 `$TASK_MAILBOX_DATA_DIR/mailbox.sqlite3` 和 `$FASTMCP_HOME/bounded-oauth/` 为准。前者由 `sqlite-core.env` 覆盖基础配置。不要只备份旧默认目录或 Vultr 的停写副本。只提取必要的路径，不打印整份环境。
- **区分在线库副本与完整恢复点。** 单独在线复制 SQLite 用 SQLite backup API 写入新的受限目标。整套恢复点需协调 T5 与其他写入方，排空请求、停写后再保存数据库、完整 OAuth 目录及配套配置。保护 `/etc/task-mailbox/` 下的稳定签名材料、OAuth 配置、平台策略与连接、网关读者摘要及写者策略。单独受控保管 PG 转发专用凭据、固定主机身份与 TLS 根证书。记录在用发行清单、systemd 单元和覆盖文件、属主权限及 T5 路由 ACL。敏感材料加密保管，不进仓库。Win 观测库由该实例单独管理。
- **隔离恢复。** 对副本检查 SQLite 完整性及外键，在发行目录以匹配的解释器执行 `python -m platform_service.migrate sqlite-fingerprint --target "<副本路径>"`，比对同一时间点三表计数、摘要、游标与序列。核对 OAuth 文件清单及签名材料配对，避免在生产上启动第二个写者。由 T5 重新生成当前对账摘要，核对绑定、撤权和原结果版本，不能用旧运行时摘要恢复授权。
- 以上为操作步骤。切换时的摘要核对不代表已建立定时异机备份或通过整机恢复演练。

### 升级与回退

1. 在 JP 核对实际 `ExecStart`、工作目录、解释器、最后生效的 drop-in 和数据位置。现网代码与虚拟环境可来自不同发行目录。按固定提交准备独立候选及[平台依赖](../requirements-platform.lock.txt)，保留资源上限和读写边界。下文的基础安装脚本只适合新环境，不用于覆盖生产配置。
2. 先在隔离环境验证 Store、MCP、OAuth 存储、受限读取和 T5 路由。以信箱身份确认可通过 JP 的 `multica-mailbox-project.socket` 读取获准项目，并能读取路由目录与对账摘要。另以服务身份通过转发核验平台库版本和访问策略，避免只看 SSH 进程。
3. 核对在途，暂停关联写者并取得恢复点。停止 JP 上的原进程并确认退出，再切换应用版本。单元变更后执行 `systemctl daemon-reload`，仅启动目标实例。核对服务、监听及上述两端请求，再查公网 issuer、无凭据 MCP 的 401、原客户端 `mailbox_usage`、原任务版本及平台读取。按原号对账后恢复写入方。正常版本更新无需改 Vultr 路由。
4. 失败时先保留最新状态，优先让兼容的上一版在 JP 使用当前数据。跨主机退回须重新停写、迁回最新 SQLite 和 OAuth、核对游标及 T5 权限、解除原回环端口冲突后再切路由。禁止直接启动 Vultr 的旧写者或恢复冻结的 PostgreSQL 信箱表。旧凭据和授权仅盘点，轮换或撤销另按明确授权办理。

## 核心信箱切换

2026-12-09 起核心收发独立于观测库。以下统一库部署步骤仅供历史核查。保留平台 URL、访问策略、来源认证、OAuth 目录和签名密钥，保留平台转发及原 Web 开关。平台故障时单独告警，不能用平台查询代替信箱存活探测。

1. 在原服务账户、原平台环境以 python -m platform_service.migrate 执行 postgres-fingerprint。在独立空目录执行 reconcile-to-sqlite --new --target <目录>/mailbox.sqlite3 和 verify-to-sqlite --target <同文件>。核对三表计数和摘要、版本关联、游标与序列、配额、磁盘及日志空间。拒绝复用已有目标。
2. 确认唯一写者和在途，暂停相关 Worker 定时器，等待当前轮退出，优雅停止服务，核实进程和端口已释放。在另一新目录重新执行上一步导入与对账。任一检查失败则保持原配置，恢复原进程和定时器。
3. 在最后加载的环境文件同时指定 TASK_MAILBOX_STORAGE_ENGINE=sqlite、TASK_MAILBOX_DATA_DIR 为新目录、TASK_MAILBOX_SQLITE_MIN_CURSOR 为最终 max_event_cursor。原子启用配置，读回有效路径与游标，检查认证、历史 job、用量、原事件分页及观测，恢复原定时器。诊断工具同步加载最后的环境文件。禁止双写。
4. 回退前同样排空。用 sqlite-fingerprint --target <文件> 和 postgres-fingerprint 与切换收据对比，并重跑 verify-to-sqlite。仅全部相同才可撤去覆盖并恢复原服务。若已有新提交，保全当前 SQLite 及日志，优先在当前库修复或使用兼容版本。跨引擎回退须在隔离目标合并增量、核全表和序列并重新排空核验，禁止直接指回冻结库。

慢链路可在停写前从活动源构建候选。在数据库端对三表分别按稳定主键排序，对全部列序列化后的字节流取 SHA-256。仅在已确认没有额外事件序列时使用此捷径。断线后从已完整接收的偏移续读，逐表校验完整字节摘要，按原列顺序恢复类型，再由同一迁移校验器检查记录、关联、序列与目标摘要。不得把跨连接分段称为单事务快照。排空后用独立的新事务重取三表摘要、游标及序列状态，确认无活动写锁，与导入前和导入后全等才可启用独立新目录。差异、超时、校验缺失一律取消切换并恢复原服务。临时内容留在受限目录，验收后按授权清理。


2026-11-14 的 Web 部署修订：日常监控由 Mac 本机 `platform_service.local` 提供，只监听 `127.0.0.1:8767`，免登录、只读连接原 Win PostgreSQL。原 VPS 配置 `TASK_PLATFORM_WEB_ENABLED=false`，关闭页面／浏览器登录／查询／SSE，同时保留 MCP、原 OAuth 和来源上报／回执；缺省 `true` 仅用于兼容原部署。具体配置与当前回执见[本机监控](verification/local-monitor.md)。以下 VPS Web 登录步骤保留为旧部署或显式启用场景的说明，不应据此重新启用当前已关闭入口。

以下为首次安装和客户端接入参考。生产操作以[现行运维入口](#现行运维入口)为准。原信箱和平台升级的实测分别见[验证总览](verification.md)和 [PostgreSQL 部署验证](verification/postgres-platform.md)。本页描述部署步骤。

## 既有环境与本次落点

已回读的 JP 运行时为 Python 3.14.4、FastMCP 4.0.11、MCP 2.3.0、uvicorn 0.54.0。新服务使用独立源码目录、虚拟环境、状态目录和 systemd 单元，不向既有 Gitee 虚拟环境安装依赖。

| 项目 | 本次约束 |
| --- | --- |
| 既有 Gitee | 保留回环 `8765`、已登记 URL、认证和进程 |
| 新服务监听 | `127.0.0.1:8766`，首次启动前核端口未占用 |
| 外部 MCP 地址 | `https://<PUBLIC_HOST>/mailbox/mcp`；占位主机名，沿用原入口 |
| 公网入口 | 复用获准 HTTPS／反向代理能力，保留既有路径；不直接公开回环服务 |
| 持久数据 | 核心信箱使用 JP 本机 SQLite，观测平台使用 Win PostgreSQL，OAuth 状态及稳定密钥由 JP 加载 |
| 客户端 | 云端 Dot、Mac Codex／Kimi 使用同一个对外端点，各自完成 OAuth 授权 |

`<PUBLIC_HOST>`、`<APP_DIR>`、`<STATE_DIR>`、`<ENV_FILE>` 均为示意占位值。基础环境变量及单元参见 [.env.example](../.env.example)和 [systemd 模板](../deployment/task-mailbox.service)。HTTPS 路由以宿主既有入口的实际配置为准。

## 1. 只读预检

沿现有获准管理入口核对运行时、可用磁盘、时间同步、目标目录权限、监听端口及 HTTPS 代理配置。只读取所需配置项，不打印环境文件、令牌或私钥；公开报告仅保留脱敏结论。

核实新服务所需回环端口未占用，并定位现有 Gitee 与公网入口的真实管理方式。不要为新服务重启 Gitee、更换其 URL，或启动第二个冲突隧道。现有反向代理变更前保留受限备份，先做配置校验。

## 2. 独立安装与状态

将明确版本的本仓源码部署到独立应用目录，用独立虚拟环境安装本服务依赖。先在该目录执行：

```bash
python3 -m unittest discover -s tests -v
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tests/smoke_mcp.py
.venv/bin/python tests/smoke_oauth_storage.py
```

`smoke_mcp.py` 不接收参数；它使用临时回环端点与 StaticTokenVerifier 测试身份，只验证 MCP 协议与工具收发，不验证生产 OAuth 或真实云端客户端。

`smoke_oauth_storage.py` 使用临时目录验证加密持久化、稳定密钥重开和拒写预算，不读生产 OAuth 数据。VPS 独立新环境现已创建，实际占用 125212 KiB（约 122.3 MiB），主执行侧曾在该环境复跑两项 MCP／OAuth 存储测试通过；后续服务启动与客户端状态见[当前验证记录](verification.md)。

应用进程使用专用低权限运行身份，状态目录只允许该身份及获准管理员访问。原 SQLite 使用本机持久磁盘、rollback journal 和同步 FULL。

当前结果直接存 SQLite。服务没有额外结果文件双写，也不自动清理记录、重派任务或执行外部操作。容量不足时应明确写入失败。

可采用 [prepare-host.sh](../deployment/prepare-host.sh)准备独立运行账户、源码、虚拟环境和 systemd 单元，并将 [configure-private.py](../deployment/configure-private.py)复制到模板默认应用目录。准备脚本不启动或公开服务、不登记客户端；仅在新服务环境文件尚不存在时生成其独立签名密钥。不要为部署读取、复制或改写用户其他已有密钥；新服务 OAuth 配置按下节由公子在宿主 TTY 填入，登录授权由公子完成。

目标 Linux／Python 3.14.4 部署使用 [完整依赖锁定文件](../requirements.lock.txt)；准备脚本据此安装并禁用 pip 缓存。`requirements.txt` 用于开发环境，不更新既有 Gitee 环境。

## 资源预算与快照

2026-11-02 本轮单次快照：VPS 总 RAM 950.5 MiB、available 658.1 MiB，根盘空闲 13031.3 MiB，1 分钟负载约 0.13。既有 Gitee 虚拟环境约 120.3 MiB，属于已有环境，不是本服务安装量，也不作为可共享运行环境。该快照不能推导持续余量或多客户端容量。

| 配置 | 默认值 | 满额行为或适用范围 |
| --- | --- | --- |
| `TASK_MAILBOX_MAX_PAYLOAD_BYTES` | `1048576` | 单份规范化任务／结果字节数，超额拒绝 |
| `TASK_MAILBOX_MAX_DATABASE_BYTES` | `268435456` | SQLite 主数据库页预算，最小 64 KiB；页数上限使新增写入失败并回滚 |
| `TASK_MAILBOX_MAX_JOBS` | `10000` | 保存的 job 总数，包含已报告结果者；满额拒新 ID，原 ID 可查询／重传 |
| `TASK_MAILBOX_MAX_OAUTH_BYTES` | `8388608` | 专用 OAuth 后端目录的保守拒写字节预算，要求单进程唯一写者 |
| `TASK_MAILBOX_MAX_OAUTH_FILES` | `512` | 专用 OAuth 后端文件预算，不是宿主文件系统硬配额 |
| `TASK_MAILBOX_T5_RECONCILIATION_FILE` | 未设置 | 启用时填 Worker 原子发布的摘要绝对路径。文件由 root 持有，组为信箱进程主组，权限 `0640`。 |
| `TASK_MAILBOX_T5_ROUTING_DIR` | 未设置 | 启用逐单接管时填路由绝对路径。路由目录和 `bindings/` 归 root 所有，仅向需读服务授予遍历和读取。锁与绑定为 `0644 root:root`。 |

早期单笔试点通过 `/etc/task-mailbox/t5-writer.json` 保留原绑定。该文件包含 `schema_version`（整数 `1`）、试点 `job_id` 和 Worker 在本服务动态注册取得的 `client_id`，权限为 `0640 root:task-mailbox`。更改该静态绑定需先停对应写入并核清在途，重启信箱后复核。将 `job_id` 设为 `null` 可移除静态试点绑定并保留专用客户端身份。确认专用凭据已经撤销后才移除该文件。文件缺省时沿原认证处理，文件存在但无效时拒绝启动。

逐单接管沿用该专用 `client_id`。由受管进程在同一 `routing.lock` 上取得排他锁，再原子切换 `bindings/<sha256(job_id)>.json`。保留锁文件 inode。每条绑定须在原信箱写入之前发布并读回代数和摘要。回退先将受影响绑定置为 `drain`，禁止新下发并核清未回报，再按原证据将已清项置为 `returned`。切换全过程保留原事件号。旧单笔配置优先级保持，逐单绑定切换无需重启。

配额可配置，不自动扩额或清理旧数据。已有数据库超过新预算时明确拒绝，不靠删除历史腾空间。数据库写满后，读取已存结果和相同 ID 对账仍是保全路径，但不能假定还能新增结果、事件或读确认。

`mailbox_usage` 只读返回计数及 `page_count`、`page_size`、`allocated_bytes`、配置上限，不泄露内容或数据库路径。256 MiB 不是整个服务目录的总额；rollback journal、OAuth 磁盘状态、日志、源码与依赖另占空间。OAuth 写预算由后端预估余量后保守拒写，不驱逐既有记录；它依赖专用目录与单进程唯一写者，不能当成目录硬配额。OAuth 目录和 journald 仍需独立观察容量与保留策略，长期增长尚未验证。

## 3. 独立 OAuth 与持久认证状态

为本服务建立独立 GitHub OAuth 应用及精确回调地址。`TASK_MAILBOX_PUBLIC_BASE_URL` 使用 `https://<PUBLIC_HOST>/mailbox`，末尾不加 `/mcp`；MCP 端点为 base URL 加 `/mcp`，OAuth 回调为 base URL 加 `/auth/callback`。公共前缀为 `/mailbox`。不能直接复用 Gitee 的 client ID、client secret、回调或认证状态。

初次部署时先在 GitHub 创建独立 OAuth App，填写精确回调，再在 VPS 本地 TTY 使用交互辅助完成配置。本轮公子已完成这项配置；以下是可复用步骤，不是当前待办。按模板默认安装路径，命令为：

```bash
sudo /opt/task-mailbox/.venv/bin/python /opt/task-mailbox/configure-private.py
```

辅助会确认公共 base URL 与允许账号，通过 `getpass` 隐藏输入新 App secret，保留本服务已有签名密钥，并原子写入权限 `0600` 的私密环境文件。它不启动服务、不改公网路由。不要在聊天发送 App secret、令牌或私钥；执行者只需取得配置已完成的脱敏回执。这是实际缺失身份配置，完成后才能沿现有授权继续启动、路由与云端登记，无需重复申请已有部署许可。

签名密钥需要稳定保管，OAuth 持久值由 `oauth_storage.py` 用 Fernet 加密后保存到受限专用目录；加密密钥由稳定签名材料派生。重启时复用同一合法状态，不能每次启动随机换密钥或退回只存内存。配置文件、密钥和 OAuth 状态均不进入 PUBLIC 仓库。

OAuth 配置缺失、主体限制缺失或回调配置无效时，服务必须 fail closed。不要改成无认证模式来取得连通样本。任务数据中的 `sender`、`recipient`、授权描述和目标引用都不是认证身份；用 `whoami` 单独回读服务实际识别的主体。初版按获准单用户使用，不推定多租户隔离能力。

## 4. systemd 与回环服务

使用本仓提供的 systemd 配置模板，明确应用工作目录、独立解释器、受限环境文件、持久状态目录及运行身份。入口命令使用独立解释器运行 `server.py`，由环境文件提供有效配置。进程仅监听回环地址，当前端口为 `8766`；单元应保留错误退出信息，宿主 journald 保留量须有界。

模板设置 `MemoryHigh=192M`、`MemoryMax=256M`、`CPUQuota=50%`、`TasksMax=32`、`LimitNOFILE=256`。它们是保护上限，不表示服务只会使用某个固定资源量，也不证明在这些限制下已满足响应时间、恢复或长期稳定性。

主进程警告日志使用 `RotatingFileHandler`，每份 1 MiB，当前文件加两份备份约 3 MiB；应用不启用 HTTP access log。bootstrap 错误仍送 journald，单元限制日志速率但不能据此推定磁盘总量。配置错误退出码为 78，`RestartPreventExitStatus=78` 避免配置缺失时反复重启。

启动前先验证配置完整和目录权限。启动后分别读取单元状态、实际进程、回环监听及服务错误；`active` 或端口监听只代表进程层，不能代替 MCP 初始化、OAuth 或客户端工具调用。

systemd 的进程重启只恢复信箱服务，不触发任务执行，也不拉起 Mac／Herdr／模型。保留原任务与事件引用，应用重启不创建替代任务。

## 5. HTTPS 前缀与认证路由

沿既有 HTTPS 入口检查 `/mailbox/` 路由并保留 Gitee 路径。只有确需调整入口配置时才校验并按现有服务方式 reload。需要同时核实：

- 入口请求体的实际限制能容纳 MCP 包络，业务内容仍由 Store 核验单份字节上限。
- 外部 `/mailbox/mcp` 到回环 MCP 路径的前缀处理，避免重复或遗漏路径。
- OAuth 元数据、授权、令牌和回调地址采用正确的外部 HTTPS host／scheme／前缀。
- MCP 的认证挑战与授权服务器发现可由真实客户端读取，回调不会落到 Gitee 或其他应用。
- Streamable HTTP 的请求、会话与响应能穿过代理；HTTP 200 不能替代真实 MCP `initialize`、`tools/list` 和工具读写。

带前缀的 OAuth discovery 已在临时回环测试通过；本轮生产 HTTPS 的两类 discovery、受保护 MCP 的 401 挑战和无凭据 token POST 已实测。当前工具级回读见[验证记录](verification.md)。先验证未认证访问受到保护，再在用户完成授权后验证允许主体；不要在公开命令、截图、日志或报告中粘贴访问令牌。

## 6. 登记云端和 Mac 客户端

只有新 HTTPS 端点及 OAuth 路由已通过实际验证，才登记客户端。云端配置使用 `https://<PUBLIC_HOST>/mailbox/mcp`；本地 Codex／Kimi 也配置相同端点，各自使用原生客户端支持的 OAuth 登录机制。具体配置字段以当前客户端版本的实际 schema 为准，不把一份客户端配置机械复制给另一客户端。

各端模板与操作入口见 [clients/README.md](../clients/README.md)。模板不携带服务端 OAuth secret，不能将未替换的占位插件当成已连接服务。

登录与授权由公子在各自原生界面完成。分别回读云端、Codex 和 Kimi 的工具发现与 `whoami`，不能将本地发现冒称 Dot 发现，或将 OAuth 登录成功冒称全部工具可调用。

最后按 [双向验证步骤](verification.md#双向-nonce-验证)执行一轮数据闭环：Dot 提交，Mac 读取并回传，Dot 读取并核精确版本／摘要；再由 Mac 提交、Dot 回传、Mac 读取。分别记录调用者、原任务、版本与实际读取。只连接到 MCP 不会自动通知、唤醒或派发本地任务。

## 历史部署记录 · 协作平台切换到 PostgreSQL

2026-11-14 已完成统一 Win PostgreSQL 切换，当时生产使用 `TASK_MAILBOX_STORAGE_ENGINE=postgresql`。原信箱三表摘要和游标核对通过，原 SQLite 原位保留且不再生产写入。两次早期远端 smoke 的失败、定向补测与实际切换分别记在[首期验证](verification/platform-v1.md)，浏览器认证与 P95 仍待验。2026-12-09 起核心收发按页首方案独立运行。下列旧步骤不可套用到当前生产。

### 可选分阶段部署（仅适用于尚未迁移的 SQLite 实例）

1. 准备固定应用版本、[平台依赖锁定文件](../requirements-platform.lock.txt)和 [Web 生产构建](../web/README.md)。核对 VPS 到 Win 专用回环转发与 `verify-full` TLS。向测试进程私下注入独立 `_test` 库的 `TASK_PLATFORM_TEST_DATABASE_URL`，用固定解释器运行 `python tests/smoke_platform_postgres.py --sqlite-mailbox`。测试创建并清理本次专用临时 schema，测试库可保留其他 schema。测试凭据及目标不进入生产单元。
2. 从私有配置向迁移进程注入生产 `TASK_PLATFORM_DATABASE_URL`，在固定应用目录用独立解释器运行 `python -m platform_service.migrate upgrade`。本阶段只升级目标 schema，保留原 SQLite 的 jobs、events、results，不运行 `import-mailbox`。
3. 在既有 systemd 单元的 drop-in 中增加 `[Service]` 的 `EnvironmentFile=<PRIVATE_RUNTIME_ENV>`，保留原 OAuth 环境文件。私有 `runtime.env` 设置 `TASK_MAILBOX_STORAGE_ENGINE=sqlite`、`TASK_PLATFORM_DATABASE_URL`、`TASK_PLATFORM_ACCESS_FILE` 和 `TASK_PLATFORM_UI_ROOT`。访问策略按项目限定查看者和来源，Web 路径为包含 `index.html` 的绝对构建目录。切换前以实际服务身份核所需文件可读、每级父目录可遍历以及 PostgreSQL revision；root 预检不能替代该检查，环境文件中的凭据仍仅由 systemd 读取。
4. 沿原入口启动固定版本。同一 ASGI 应用提供 16 项 MCP 工具、平台 API 和 `/mailbox/ui/`，复用现有 HTTPS 前缀与 OAuth 回调。启动必须连通 PostgreSQL 并校验 Alembic revision。启动后原九项信箱工具读写同一原 SQLite，平台观测和 Web 会话使用 PostgreSQL。PG 不可用会影响平台路径，也可能阻止整服务启动或重启。
5. 回读原九项工具、已知 job／结果／游标和原 SQLite 单写入口，再验证新工具、项目权限、浏览器 OAuth、静态资源及 SSE。Mac 观测接入沿[原协调桥](../mac/README.md#可选的协作平台观测)办理。验收分别记录实际平台路径和延迟。

### 统一迁移（用于尚未迁移的实例）

在独立测试库以默认模式运行 `python tests/smoke_platform_postgres.py`，按实际失败部位修复和补测。`--unified-mailbox-gate` 可单独核跨 Store 数据库行锁、游标提交顺序和原九项 MCP 工具；它不覆盖迁移及 24 次并发写入，需与这些检查的既有通过证据分别记录。切换窗口暂停原信箱写入并排空事务，在已升级目标运行 `python -m platform_service.migrate import-mailbox --source "<ORIGINAL_SQLITE_FILE>"`。原位 SQLite 只读打开，事务导入 jobs、events、results 并对照计数、摘要和游标高水位。公子已排除数据库备份，保留原库，不生成备份或 dump。核对通过后才将 `TASK_MAILBOX_STORAGE_ENGINE` 改为 `postgresql`，沿原入口恢复并回归客户端。

信箱切到 PostgreSQL 后，`mailbox_usage` 返回 v2 诊断。256 MiB 是业务库告警阈值，单份内容和 job 数仍使用原硬上限。届时 PostgreSQL 成为唯一业务库，Mac SQLite 继续保留本地状态与待补传。

### MCP 全项目授权

如果某个已批准的账号需要默认访问全部项目，可在其私有来源配置开启 `all_projects: true`。该来源绑定 `mcp_login`，证据类型为 `self_report`，可上报的实体由 `entity_types` 指定。收到的上报仍按原批次和事件 ID 对账。这个标记同时授权该账号通过 MCP 查询配置及信箱记录中的项目，新项目的首笔上报也在授权内。使用同一 GitHub 账号的 MCP 会话共享这项权限。

启用后，`whoami.platform_access.all_projects` 为 `true`。`allowed_projects` 是策略中登记的项目目录，授权范围以 `all_projects` 为准。显式查询新项目概览时，没有数据会返回空概览。查询具体任务时，记录缺失仍返回 `NOT_FOUND`。省略项目查找任务时，读工具也会从信箱记录发现项目。修改私有策略并重启服务后，用原 OAuth 会话检查该标记、已登记项目及其原生观测。回退时恢复该来源的原配置，重启服务后复核生效范围。

### Multica 网关只读身份

在获准的工作区启用独立服务身份 `service:multica-mailbox-reader`。现有凭据沿用。新授权时在 JP 本地产生 `tmbr-` 加 32 个随机字节的十六进制值。持有原值的凭据文件交给网关的 systemd `LoadCredential`。信箱用单独的私有环境文件配置其 SHA-256、Multica 实例标识、原生工作区 UUID 和收件人。四项同时生效，留空或部分配置会拒绝启动。未设置四项时服务身份关闭。

网关通过原 HTTPS MCP 地址使用凭据。工具发现和调用限于 `whoami` 与 `get_job`。信箱收到精确 job ID 后，要求原件的实例、工作区、收件人及 `task-mailbox:original-job` 回程一致，并经本机 `/run/multica-mailbox-project.sock` 读取 UUID 对应的原生项目归属。新项目在原生归属确认后可读。项目不存在、归属证据不可用或原件越界时统一返回 `NOT_FOUND`。恢复或撤销通过移除私有读授权配置并重启信箱完成。上线需核对允许范围、越权拒绝、项目查询失败时关闭读取，以及原 OAuth 发现与原用户身份。

## 回退与保留

新路由或服务失败时，保全 SQLite、OAuth 状态和脱敏证据，停止受影响的新配置步骤。仅撤回本次新增的服务／路由，不删除既有 Gitee 或业务资源，不迁移 UNKNOWN 任务或更换执行入口。认证明确失败时保留原因，由原身份配置负责人处理。

历史跨引擎回退（2026-11-14）：信箱切到 PostgreSQL 后，只有确认 PostgreSQL 没有新增信箱提交时才可直接恢复原 SQLite 信箱。已有新增信箱提交时，以 PostgreSQL 为权威。需要切回时按 [ADR-001](decisions/001-task-collaboration-platform.md#切换过程)先停写，完成回迁、摘要和游标核对，并验证原 SQLite 页预算。平台观测数据保留在 PostgreSQL。

### 标准请示回报

启用受管标准件前由现有 Worker 按 Decision Service 有效登记在同一 routing.lock 下生成 authority.json，root:root 0644。标准回报在原写事务共享锁中复核有效期和作用域，投影缺失或已撤权拒写。切换时保留原绑定和事件，先验证投影、原结果及两端一致。回退须保留撤权检查，禁止仅换回忽略撤权的旧处理器。

### T5.6 工作区委托

若标准件投影包含新委托字段，publish_result 还要求相同项目的 active_jobs 包含当前 job、report_enabled 为真且 eligible_after 已生效。relay_enabled 可单独关闭。投影只供当前受管身份在原路由锁内核权，不能用于其他任务或签发核证。撤权先使原投影失效，已落库结果仍按原事件读回。兼容版本不能退到只校验项目且忽略工作区 job 约束的版本。

单件回报预检沿现有 get_job 随服务部署。核当前 systemd WorkingDirectory 和 ExecStart，以实际运行版本为基准，不能用安装根的历史 server.py。保留原数据库、OAuth、写者策略和运行限制。隔离测试后只切代码目录，读回原 job 的 report_check 与结果版本，禁止试写。回退撤销本次路径覆盖，重载并重启原服务，恢复后按原 job 核对结果，预检缺失时暂停依赖该判定的回报。

项目核收需将 project_return.py 与 server.py、service_reader.py 一起发布。先核原服务读者配置和项目归属套接字，无需修改收件人或 OAuth。停用时撤本次路径覆盖并重载原服务，保留历史 job 与事件。两端不匹配仅暂停新接续，不再发信箱。
