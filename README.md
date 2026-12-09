# task-mailbox-mcp

本项目唯一维护仓固定为 **[CF-FE/task-mailbox-mcp](https://github.com/CF-FE/task-mailbox-mcp)**，源码、文档、Skill／插件和配置模板在本仓维护。工程 Issue 与 PR 可作为证据链接附在对应 Multica 任务。个人整合仓保留历史部署副本，后续更新从本仓固定版本交付。

持久任务信箱与协作监控服务。MCP 和观测上报部署在 VPS，监控 Web 独立部署在 Mac 本机。任务、事件与结果版本由 VPS 本机 SQLite 持久化，观测数据保留在 Win PostgreSQL。旧 Mac 协调桥的 SQLite 台账已归档。请求超时后按原 `job_id` 查询，重复传输沿稳定 ID 去重。

本机协作观测入口为 **http://127.0.0.1:8767/mailbox/ui/**，无需 GitHub 登录，只读访问配置中的项目。Web 经独立的 Mac→Win 局域网连接读取同一数据库。VPS 的页面、Web 登录、查询和 SSE 已关闭，原 MCP 与带来源认证的观测上报继续保留。[本机部署与验证](docs/verification/local-monitor.md)

```text
执行与协调  Multica 工作区 → Mike（OMP）
持久回执    Mike → Task Mailbox MCP → 原云端 Dot 读取并确认（实单验收见验证记录）
核心收发    Vultr 信箱服务 → 本机 SQLite
平台观测    来源上报 → win-work PostgreSQL 18.7
```

VPS 服务负责持久收发。2026-11-20 已从 Mac 卸载旧协调桥的运行组件，保留历史实现与原任务证据。此前由桥承担的会话观察、收件和结果补传可在[原桥说明](mac/README.md)及[Herdr 显式执行适配器](https://github.com/CF-FE/herdr-4-codexcloud/blob/main/docs/herdr-executor.md)中追溯。新流程的接入、读回、收件人确认和业务验收分别见[验证记录](docs/verification.md)。

2026-11-21 起以 **Multica 看板**为统一任务入口。项目状态、负责人、排期、里程碑和验收沿原 Multica Issue 核对。信箱保留原委派、回执和关联引用。[项目协作与历史关联](docs/projects.md)

重构方案见 [ADR-001：协作监控与数据共享平台](docs/decisions/001-task-collaboration-platform.md)（Accepted，2026-11-14）：统一业务数据库部署到 Win，新增 Web、角色／任务／工作流观测及配套 Skill；人工解阻接口后续启用。本轮不安排数据库备份，实际安装和部署以验证记录为准。

2026-11-20 已确认新工作流在 Multica 组织，信箱业务库继续留在 win-work。Mac 协调桥直接拆卸的范围、通知归属、腾讯云异常补报和待核读回执见 [已采纳的 ADR-001 局部修订](docs/decisions/001-task-collaboration-platform.md#2026-11-20-协调桥退役与-multica-汇报)。

## 组件名称

- **Task Mailbox**：VPS 持久信箱服务及桌面／云端使用的 MCP 插件。
- **Mac 协调桥（Mac Coordination Bridge）**：已退役的本地协调组件，曾负责会话感知、收件台账与结果补传。

## 工具与数据

| 工具 | 行为 |
| --- | --- |
| `submit_job` | 校验内容摘要并持久接收；同 ID 同内容返回原状态，不覆盖冲突内容 |
| `get_job` | 按原任务 ID 查询任务及已报告状态 |
| `list_events` | 按持久游标分页读取事件，可按收件者筛选 |
| `publish_result` | 用稳定事件 ID 保存小结果，产生不可变版本 |
| `get_result` | 读取指定结果版本或最新版本及 SHA-256 |
| `request_cancel` | 保存取消请求，不声明执行已停止 |
| `ack_result_read` | 确认精确版本与摘要，不代替业务验收或写权交还 |
| `whoami` | 返回服务识别的认证主体；任务内的身份文字不能代替认证 |
| `mailbox_usage` | 只读返回记录数、数据库分配页和配置上限，不返回内容或私密路径 |

默认每份任务或结果最大 1 MiB、SQLite 主数据库最大 256 MiB、最多保存 10000 个任务，均可配置。任务条数满额后拒绝新 ID，原 ID 仍可对账；数据库写满时明确失败，不删旧数据、不自动清理或扩额。256 MiB 只限制主数据库，rollback journal、OAuth 状态、日志和依赖另外占用空间。

OAuth 持久值由 `oauth_storage.py` 使用 Fernet 加密，密钥由本服务稳定签名材料派生；专用目录默认采用 8 MiB／512 文件的保守拒写预算，仅适用于单进程唯一写者，不是宿主文件系统硬配额。主进程日志按 1 MiB × 3 文件轮转，约 3 MiB；启动前错误仍进 journald，配置错误退出 78 且不自动重启。应用不启用 HTTP access log。

任务须包含固定 `job_id`、规范化 JSON 的 `payload_hash`，以及版本、来源任务、发件者、收件者、报告路由、显式目标和正文。字段与状态含义见 [SPEC.md](SPEC.md)。`submitted:` 为系统事件 ID 的保留前缀，客户端事件不能使用。

结果状态仅允许 `REPORTED_COMPLETED`、`REPORTED_FAILED`、`UNKNOWN`，表示调用方报告。服务不据此证明模型成功、业务完成或 Herdr 已执行。断线或超时先查原任务，不创建替代执行。

[1.2.0 接入合同](docs/implementation/agent-onboarding.md)说明执行实例上报、原批次回执、直接上下游查询及工作流作者授权。现场客户端与真实任务验证结果单独记录。

## 开发与部署

Store 测试只需 Python 3.10+ 标准库，在仓库根执行：

```bash
python3 -m unittest discover -s tests -v
```

MCP 运行依赖放入本服务的独立环境，按 [部署说明](docs/deployment.md)配置 OAuth、回环服务和反向代理，再分别登记云端与本地客户端。缺少有效 OAuth 配置时应拒绝启动，不退回公开无认证模式。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tests/smoke_mcp.py
.venv/bin/python tests/smoke_oauth_storage.py
```

MCP 测试使用临时回环端点和测试身份；OAuth 存储测试使用临时目录，均不能证明生产 OAuth。服务入口为 `server.py`；配置模板见 [.env.example](.env.example)、[systemd 单元](deployment/task-mailbox.service)和 [HTTPS 路由示例](deployment/caddy-route.example)。[宿主准备脚本](deployment/prepare-host.sh)只准备账户、独立环境与单元，不启动或公开服务；[客户端指引](clients/README.md)覆盖云端、Codex 与 Kimi。模板中的路径、域名和账户都是示意值，部署前按目标宿主核实。

VPS 运行时为 Python 3.14.4、FastMCP 4.0.11、MCP 2.3.0、uvicorn 0.54.0。本轮信箱已独立启动于回环 `8766`，通过共享 HTTPS 入口的 `/mailbox/` 路由；原 Gitee 回环 `8765` 保留。进程、路由、OAuth、各客户端与双向读取分别记录，当前状态见 [验证记录](docs/verification.md)。

systemd 模板设置 `MemoryHigh=192M`、`MemoryMax=256M`、`CPUQuota=50%`、`TasksMax=32`、`LimitNOFILE=256`，作为保护上限；生产占用、响应时间及长期容量尚未验证。

初次部署需创建独立 GitHub OAuth App，再在 VPS TTY 用 [configure-private.py](deployment/configure-private.py)隐藏输入 secret；不在聊天传递凭据。本轮配置已由公子完成，独立服务与 HTTPS 路由已启动。具体步骤见[部署说明](docs/deployment.md#3-独立-oauth-与持久认证状态)，客户端授权结果以验证记录为准。

目标 Linux／Python 3.14.4 环境的完整依赖见 [requirements.lock.txt](requirements.lock.txt)。宿主准备脚本按锁定文件安装并禁用 pip 缓存；其他开发平台须另核兼容性。

## 当前验证

VPS 提供 OAuth MCP 和来源上报，公网 Web 路由关闭。Mac 本机看板免登录，只读访问配置项目。观测上报和看板使用同一 Win PostgreSQL。核心收发独立运行，见[切换与回退](docs/deployment.md#核心信箱切换)。

实际运行版本、原信箱和平台观测的验证结果见[验证总览](docs/verification.md)，旧登录回执与早期 SQLite 验证保留在对应的历史章节。

本仓库公开。只提交源码、依赖声明、文档及占位配置；令牌、私钥、OAuth 密钥／状态、数据库、真实连接配置和原始宿主输出保存在各自受限运行目录。

本轮将已验证的 Mac 适配、Projects 关联和当前文档按固定提交完整交接回本仓；初始 `7d162860c10ac2d72719522be7fe01478f4747a3` 保留为历史基线。逐文件来源、排除项与本地适配摘要见 [docs/source-updates.json](docs/source-updates.json)，不建立自动同步或共享运行目录。
