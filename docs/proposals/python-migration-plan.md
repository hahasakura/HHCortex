# HHCortex 后端全量迁移 Python 计划

日期：2026-12-19。范围：将 `cmd/` + `internal/` 的 Go 后端（含 5 个可执行入口）等价迁移为 Python 实现，数据库结构、REST/SSE/WebSocket/MCP 协议、环境变量与部署形态保持兼容。`web/`、`chatbot/`、`e2e/`、`webtest/`、`local/`（已是 Python）不在此次转换范围内，前端零改动接入。

## 1. 目标与非目标

目标：

- 生产入口 `agentflow`（role=api / worker / all）、`agentflow-runner`、`agentflow-mcp`、`agentflow-gate-mcp`、`hhcortex-account` 由 Python 实现并提供同名可执行文件。
- 复用现有 MySQL 8.x 数据库（103 张表、72 个手工 SQL 迁移脚本），不破坏已有数据与密文格式（`lf1:<kid>:<base64(nonce||ciphertext)>`、`afp_` API Token、bcrypt 密码哈希、HMAC 会话 Cookie）。
- 572 条 HTTP 路由的路径、方法、状态码、错误 JSON、分页、SSE/WS 帧格式与 Go 版本一致。
- 289 个 `AGENTFLOW_*` / `HHCORTEX_*` 环境变量语义不变。

非目标：

- 不改前端交互、不重写数据库 schema、不更换外部协议。
- 迁移期间不删除 Go 源码与 Go 测试；待 Python 全量通过差分验证后再单独清理。

## 2. 迁移基线

| 项目 | 规模 |
|---|---|
| Go 源码 | 800 个文件，约 22.5 万行（30 个 `internal/` 包 + `cmd/`） |
| Go 测试 | 1,160 个文件，约 23.1 万行，约 4,945 个 `Test*`；无 cgo |
| HTTP 路由 | `internal/httpapi` 约 572 条注册（GET 222 / POST 222 / PUT 68 / DELETE 40 / Any 18 / PATCH 2） |
| 公开 MCP 能力 | `internal/application/operations.go` 共 117 个 Operation |
| 数据库 | 约 103 张表；`migrations/` 72 个 SQL；MySQL 为唯一生产数据源，SQLite 仅测试 |
| 环境变量 | 289 个 `AGENTFLOW_*` / `HHCORTEX_*` |
| 协议面 | REST、SSE、WebSocket（runner / browser / preview）、Streamable HTTP MCP、OTLP 采集、stdio MCP |
| 前端 | `web/`（embed 静态资源 + `native-chat`）、`chatbot/`（React/Vite） |
| 外部依赖 | Docker CLI、git、10 种 Agent CLI（CodeBuddy/Codex/Claude Code/OpenCode/Cursor/Kimi/Antigravity/Pi/DSH/ZCode）、飞书/钉钉/企微、TAPD/工蜂、GitHub |

源码体量分布（行）：`httpapi` 75k、`repo` 33k、`runtime` 30k、`engine` 21k、`domain` 15k、`knowledge` 12k、`runner` 7.7k、`evolution` 5.4k、`gitwork`/`botinteraction` 各 4.8k、`tracker` 3.7k、`preview` 2.9k、`managedcli` 2.1k，其余 < 2k。

## 3. 总体策略

采用**全量等价重写 + 双跑差分**：

1. Go 版本作为行为 oracle 保留在迁移期，Python 版本按模块切片交付，每片用移植后的测试 + 针对 Go 的 HTTP 差分验证。
2. 保持同一 MySQL schema 与同一套环境变量，允许 Go/Python 实例在灰度期交替指向同一数据库（共享表与租约字段）。
3. 保持 `httpapi` 直接持有 `engine`/`repo`/`runtime` 指针的进程内结构，不做绞杀者式跨进程拆分（`engine` ↔ `httpapi` 之间大量回调无法跨语言直调）。
4. 外部命令（docker、git、Agent CLI）继续以子进程方式调用，不复刻 SDK 行为。

## 4. 技术栈映射

| Go 现状 | Python 目标 |
|---|---|
| gin + net/http | FastAPI + Starlette + Uvicorn，Pydantic v2 |
| gorilla/websocket | Starlette WebSocket（uvicorn `wsproto`/`websockets`） |
| gorm + mysql / sqlite | SQLAlchemy 2.0 async + Alembic（生产 `asyncmy`，测试 `aiosqlite`） |
| goroutine / channel / mutex / keyedLocks | `asyncio`（TaskGroup、Queue、Lock、Event、cancel 传播）+ 少量 `asyncio.to_thread` |
| `os/exec` + `procwatch` | `asyncio.create_subprocess_exec`，进程组终止（Unix `setsid`/`killpg`） |
| creack/pty | 标准库 `pty`（Unix），Windows 用 `pywinpty` |
| bcrypt / AES-GCM / HMAC / SSH | `bcrypt`、`cryptography`、`hashlib`/`hmac`、`asyncssh` 或 `paramiko` |
| go-yaml / go-toml / go-keyring | PyYAML / `tomllib` + `tomli_w` / `keyring` |
| zstd / x/net/html / imaging | `zstandard` / `selectolax` 或 `lxml` / Pillow |
| 飞书 lark SDK / 钉钉 stream SDK | `lark-oapi` / `dingtalk-stream`（不足处薄封装实际用到的接口） |
| OTLP / SSE | `opentelemetry-sdk` / `StreamingResponse` |
| `//go:embed` | 包内数据文件（`importlib.resources`），`web/`、`docs/api/openapi.yaml` 直接随仓库分发 |
| `flag` + `log` | `argparse`/`click` + `logging` |

工程规范：Python 3.12+（当前环境 3.13），`pyproject.toml` + `uv`；`ruff`、`pytest` + `pytest-asyncio` + `httpx.AsyncClient`；MySQL 集成测试用容器。

## 5. 目标目录结构

```text
src/hhcortex/              # 对应 internal/
  config/                   # endpoints + integration_hosts
  apperr.py locale/         # 错误类型、平台语言与英文文案
  credcrypt.py cronexpr.py  # 凭证加解密、5 段 cron
  application/              # 公开 Operation 清单（MCP/HTTP 共用）
  domain/ repo/             # 359 个实体模型；领域 Repo（仅共享会话工厂）
  httpapi/                  # 按领域拆 Router
  engine/ runtime/ runner/  # LOOP 引擎、Docker 沙箱/Agent CLI、runner daemon
  knowledge/ evolution/ tracker/ botinteraction/ notification/ preview/
  schedule/ auth/ gitwork/ managedcli/ mcpserver/ mcpclient/ gatemcp/
  observability/ procwatch/ runeval/ notification/ ...
  cli/                      # 5 个入口的薄封装
tests/                      # 对应 Go 各包测试
docs/proposals/python-migration-plan.md   # 本文件
pyproject.toml
```

入口命令保持原名：`agentflow`、`agentflow-runner`、`agentflow-mcp`、`agentflow-gate-mcp`、`hhcortex-account`。

## 6. 分阶段计划

| 阶段 | 内容 | 验收 | 粗估 |
|---|---|---|---|
| P0 基线与骨架 | 冻结 OpenAPI/迁移脚本/schema；建立 `pyproject.toml`、测试与 lint 配置；确定双跑差分方法 | 工程可 `pytest` / `ruff` | 1–2 周 |
| P1 基础层与小入口 | `config`、`apperr`、`credcrypt`、`cronexpr`、`locale`、`application.operations`、`gatemcp`、`agentflow-gate-mcp`；`procwatch`、`agentflow-mcp` | 对应 Go 测试逐一移植通过；`agentflow-gate-mcp` 可被 sandbox 以 stdio 调用 | 2–4 周 |
| P2 数据层与核心 API | SQLAlchemy 模型（103 表）+ 领域 Repo；`domain` 359 实体；auth（本地 bcrypt 登录、HMAC 会话、Bearer Token、SSO 适配）；核心领域路由（users/projects/catalog/issues/tasks）；中间件（日志、安全头、CORS、gzip、语言、2MiB 限制、404/405 语义）；`hhcortex-account` | OpenAPI 覆盖 572 路由；核心切片通过 Go 差分与 MySQL 集成测试 | 4–6 周 |
| P3 编排引擎 | `engine`：LOOP 图执行、run 状态机、租约/心跳/恢复、并行分支、审批/打回/重试/暂停、SSE/wait/logs/artifacts、调度触发 | runs 全生命周期接口与事件流对照通过 | 5–7 周 |
| P4 Runtime 与沙箱 | Docker CLI 沙箱、镜像构建、Agent CLI 适配与凭证（10 种）、对话工作区、PTY 终端、浏览器 CDP、受管 CLI 安装更新 | 真实 Docker 集成测试通过（对应 142 个涉及 docker 的 Go 测试） | 5–7 周 |
| P5 Runner 与 gitwork | runner daemon（WS、任务租约、自更新 SHA-256、预览隧道）、`gitwork`、SSH、`managedcli`、`handover`（SIGHUP FD 继承 + systemd notify/drain）、`procwatch` | 注册→领取→执行→上报闭环；跨平台打包；热切换实测 | 3–4 周 |
| P6 外围领域 | `knowledge`（Obsidian/Notion/SiYuan/Feishu/WeKnora/MCP）、`botinteraction`（飞书/钉钉）、`tracker`（GitHub/工蜂/TAPD）、`notification`、`evolution`、`preview`、`runeval`、`observability`、`schedule`、`assistant` | 各领域接口差分一致 | 5–7 周 |
| P7 切换交付 | Dockerfile 多阶段 Python 构建、compose/start.sh/scripts 适配、e2e/webtest 跑通、压测与故障演练、回滚方案 | 全量回归绿灯，可替换镜像 | 2–4 周 |

总工期约 22–30 周（4–5 人并行，约 24–36 人月）；测试移植（4,945 个用例）与源码几乎等量，必须计入排期。

## 7. 数据层与 SQL 兼容要点

- `repo.Open` 的生产语义：读取 `AGENTFLOW_MYSQL_DSN`（空则报错），自动补 `charset=utf8mb4&collation=utf8mb4_unicode_ci`、`parseTime` 等，连接池上限 32 / 空闲 8 / 30 分钟回收，然后只做**增量 DDL**（补缺失表、列、索引）；基线 schema、数据迁移、seed 一律手工执行 `migrations/NNN_*.sql`。Python 侧沿用同一约定：启动不 seed、不回填。
- MySQL 方言点单独封装：`JSON_UNQUOTE(JSON_EXTRACT(...))` 投影、`SELECT ... FOR UPDATE` 行锁、`UTC_TIMESTAMP(3)`/`NOW(6)`、`UNIX_TIMESTAMP(NOW(6)) * 1000000` 数据库时钟租约、错误 1213 死锁重试（6 次，5–160ms 退避）、`utf8mb4` 表选项。SQLite 只用于测试（对应 `OpenTest`）。
- 领域 Repo 只共享会话/引擎句柄；跨领域协作用构造期显式指针注入（`Store` 组合，不允许循环依赖）。
- 实体持久化方式保持"过滤/加锁列 + `payload` JSON 列"的混合模型；时间列名沿用 `created_at`/`updated_at` 且由写入方显式赋值（不启用数据库自动时间）。
- 凭证密文：`credcrypt` 使用 AES-256-GCM，输出 `lf1:<kid>:<base64(nonce||ciphertext)>`，AAD 绑定属主（如 `bot-1|feishu`）；首把 key 加密，所有列出的 key 可解密；未知 kid → `credential_key_missing`，篡改/格式错 → `credential_decrypt_failed`。
- 密码：bcrypt（cost 默认，6–72 字节限制）；未知用户也执行一次 bcrypt 防时序枚举。
- 会话 Cookie：`base64url(payload_json).hex(HMAC-SHA256(secret, b64))`，与 Go `auth.SignUser`/`ParseSignedUser` 逐字节一致。

## 8. 并发与进程模型

- 请求处理全部 async；CPU/阻塞点（bcrypt、PIL、文件哈希、同步 SDK）用 `asyncio.to_thread`。
- 后台循环（run 调度、租约续期、bot 轮询、同步任务、调度器、自更新检查）使用 `asyncio.create_task` 管理，统一受应用生命周期取消与 drain 控制。
- Go `context` 取消语义映射为 `asyncio.CancelledError` 与 `asyncio.timeout`；子进程终止必须覆盖进程组（git-remote-https、docker build helpers）。
- 跨实例互斥依赖数据库行锁/租约（见第 7 节），不依赖进程内锁；进程内 keyed lock 仍按 key 使用 `asyncio.Lock`。
- 热切换：SIGHUP 时新进程继承监听 FD（`AGENTFLOW_LISTEN_FD`）与就绪 FD（`AGENTFLOW_READY_FD`），Python 用 `socket.fromfd`、`signal`、`os.write` 与 `systemd` notify（`NOTIFY_SOCKET`）实现；`StatusText` 含 `handover` 以兼容部署脚本。
- 入口 role：`api`（HTTP + 控制面）、`worker`（`AGENTFLOW_CONTROL_URL` 接收中断、无 API 面）、`all`（二者合一）；端口基线 `AGENTFLOW_HTTP_PORT` 默认 8080，worker 控制面默认 `:8081`。

## 9. 协议兼容清单

- REST 错误结构、状态码映射：`apperr.Kind`（Invalid→400、NotFound→404、Conflict→409、Forbidden→403、Unavailable/Upstream→对应 5xx）由 HTTP 层统一映射并在 `fields` 附加冲突 id 等字段。
- SSE：`text/event-stream` 事件名、心跳、断线重连与"任务不随客户端断开而取消"的语义；MCP Streamable HTTP 的 SSE 响应解析（`Accept: text/event-stream` 且 q>0）。
- WebSocket：runner（注册/心跳/任务/取消/日志）、browser CDP relay、preview 隧道帧格式。
- stdio MCP：`agentflow-gate-mcp` 逐行 JSON-RPC（`initialize`/`ping`/`tools/list`/`tools/call`，`notifications/*` 静默忽略，非法请求返回 `-32602` 且 `id:null`）；结果文件用 `O_EXCL` 保证只允许提交一次，`0600` 权限、`0700` 目录。
- 多语言：请求语言优先级 `X-HHCortex-Language` > `hhcortex_lang` Cookie > `Accept-Language`（q 值排序，通配符/未指定不表态，默认中文）；`messages.en.json` 210 条文案表保持同源。
- 文件名/静态资源：`web.Files` 与 `docs/api/openapi.yaml`、`deploy/bind-cli.sh`、`runtime/dsh_*.mjs`、`mcp_market_catalog.json` 等等价嵌入或随包分发。

## 10. 测试与验收

- Go 测试逐文件对照移植到 `tests/`，断言内容与错误文案保持一致（含中文错误文案）；每个包迁移即移植其测试。
- 差分测试：同一请求分别打向 Go 实例与 Python 实例（共享同一 MySQL 数据快照或各自初始化），比较状态码、响应头关键项、JSON 规范化结果；SSE/WS 比较帧序列。
- 覆盖率：沿用 CI 门槛（原 `scripts/coverage-go.sh --min 85`，对应 Python `pytest --cov` 不低于 85%）。
- 集成测试：MySQL 容器跑 repo 集成；Docker 可用环境跑沙箱、镜像构建与 Agent CLI 适配测试。
- E2E：复用 `e2e/`（Playwright）与 `webtest/`，确认前端零改动可用。

## 11. 部署与交付改造

- `Dockerfile`：Go 构建阶段替换为 Python 依赖安装（uv 生成可复现环境或 wheel 层）+ Node 构建前端阶段保留；运行镜像安装 docker CLI、git 等外部依赖。
- 二进制交付：runner / gate-mcp / mcp / account 用 PyInstaller（或 zipapp+独立 Python 运行时）按 linux/darwin × amd64/arm64 产出，沿用 `scripts/build-binaries.sh` 命名与校验流程。
- `compose.yaml`、`start.sh`、`scripts/*.sh`：健康检查 `/api/health?ready=1`、端口映射 8090→8080、`AGENTFLOW_MYSQL_DSN` 连接串兼容（`user:pass@tcp(host:port)/db` 形式可在 Python 入口兼容解析或改为标准 URL，二选一需在发布说明中明确）。
- 版本与变更记录：`CHANGELOG.md` 新增迁移段落；`docs/proposals/python-migration-plan.md` 持续更新进度。

## 12. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 并发/取消语义差异 | 长任务挂起、重复调度、停机丢任务 | asyncio 超时/取消作用域逐一对照；租约全部走数据库时钟；故障注入测试停机与断流 |
| 572 路由行为细节 | 前端/CLI 集成回归 | 以 Go 为 oracle 的差分测试而非人工比对；错误文案与状态码纳入断言 |
| 测试移植量巨大 | 进度失控 | 按包随源码同步移植；公共 fixture 模板化；差分测试优先覆盖高频路由 |
| SQL 方言与 gorm 行为 | 数据错乱、锁失效 | 方言封装集中；MySQL 容器集成测试覆盖 JSON 提取、行锁、死锁重试、时间精度 |
| 外部 SDK 能力差异 | 飞书/钉钉/工蜂功能回退 | 先做接口能力清单核对；只薄封装实际调用的接口，保持请求/响应模型 |
| Agent CLI 协议漂移 | 沙箱内执行失败 | 保留现有 CLI 调用方式与协议解析；真实 CLI 版本矩阵测试 |
| 二进制打包与自更新 | runner 无法升级 | PyInstaller 产物按平台产出并做 SHA-256 自替换实测 |
| 双份代码并存期 | 修改不同步 | 冻结 Go 侧功能改动（仅修致命 bug 并同步 Python）；按阶段清理 |

## 13. 当前进度

- [x] P0：完成现状盘点、技术选型、本计划落盘、`pyproject.toml` 与测试骨架。
- [x] P1（基础层与小入口）：`config`、`apperr`、`credcrypt`、`cronexpr`、`locale`、`application.operations`、`gatemcp`、`agentflow-gate-mcp`、`procwatch`、`mcpserver`/`agentflow-mcp`、`repo` 基础层（连接/DSN 归一化/增量 DDL/bcrypt 本地账号/平台管理员白名单与授予撤销/停用启用）+ `hhcortex-account`、`auth` 会话 Cookie 签发校验，均已实现并移植 Go 测试（`pytest` 覆盖各包，`ruff` 通过）。
  - 说明：`repo` 当前只落地用户/本地账号/平台管理员部分，其余领域 Repo 归入 P2；`auth` 当前只落地 HMAC 会话 Cookie，本地密码登录、Bearer Token 与 SSO 适配归入 P2。
- [ ] P2（进行中）：SQLAlchemy 模型（103 表）+ 其余领域 Repo、`domain` 实体、完整 `auth`、核心 HTTP 路由与中间件、`agentflow` 入口。
  - 已完成：`domain.models`（由 Go 结构体生成的 358 个 dataclass 与 wire 编解码）、`domain.constants`（401 个导出常量）、全部领域辅助模块（`issue`/`project`/`mr`/`workflow`/`assets`/`mcp_masking`/`platform_settings`/`bot_mentions`/`conflict_blocks`/`clone_url`/`https_host`/`metrics`/`ids`/`user`/`analytics`/`assistant`/`assistant_diagnostics`/`artifact_blob`/`bot_clarify`/`bot_identity`/`bot_node_question`/`catalog`/`evolution`/`knowledge`/`knowledge_legacy`/`knowledge_ref`/`notification`/`notification_template`/`notification_workflow`/`preview`/`preview_build`/`preview_detect`/`repository_preview`/`run`/`run_eval`/`run_timing`/`runner`/`runner_workspace`/`schedule_execution`/`shared_schedule`/`space`/`token_pricing`/`workspace_preview_service`），对应 pytest 已移植并通过。
  - 已完成：`repo.schema`（由 Go gorm 行结构生成的 109 张 SQLite 测试表 + 129 个索引，全部可在 SQLite 执行）；`open_test` 已切换为全量 schema + 固定测试密钥环 + `seedTestDefaults`/`seedTestGenericDocker` 种子（developer/reviewer/基线对齐角色、内置执行器、test-native/skillhub-native/generic-docker 沙箱、工程/安全/审查规则、三个技能、GitHub MCP、同步配置、demo-owner 用户、platform 项目）；新增 `seed_test_generic_templates` 对应 Go `SeedTestGenericTemplates`（后端/产品/前端三套通用模板）。
  - 已完成领域 Repo：`users`（用户/本地密码/平台管理员，以及 `domain.User` 全量字段：`user_configs` 凭据槽、CLI 模型目录、Codex/Claude Code/CodeBuddy/Agent CLI 凭据合并、Cursor 换 Key 清目录、助手默认执行器回退、Gongfeng OAuth 保存与登录不丢凭据）、`catalog`（agents/rules/skills/MCP/executors/sandboxes/repositories/sync_config/定义修订快照与 Agent 还原、workflows 写入与发布/还原、generic_templates 读写与角色编辑、共享与通知校验）、`projects`（列表/详情/成员版本令牌/归档恢复/所有者回填 issue 责任人、加入申请与审批/撤回）、`business_domains`（业务域字典 + 项目归属 CAS + 历史）、`engine_instances`（worker 心跳与过期注册表）、`git_credentials`（HTTP(S) 凭据编辑与托管凭据、SSH 密钥、平台 HTTP/HTTPS/SSH 主机信任 CAS）、`tokens`（API Token 封存、仅所有者可显性读取、五分钟节流更新 last_used_at、吊销）、`tasks`（主键幂等预留/状态对账/释放）、`platform_settings`（单行设置）、`issues`（需求/评论/镜像/附件/依赖图/关闭与删除边界、同步覆盖保交付字段、Tracker 绑定还原）、`knowledge`（知识库连接器 CRUD、跨用户 ID 劫持拒绝、密钥/配置结构 CAS）、`previews`（站点后端并发编辑、存档认领、会话令牌、blob 存取）、`schedule_jobs`（日程任务读写/停用 CAS/删除级联、执行历史写入与 200 条裁剪、按小时统计、7×24 双窗口概览、看板分页与转义字符搜索、遗留 running 收敛）、`bot_credentials`（Bot 密钥封存/读取、路由 AAD 绑定、`-credential-action` 重加密报告）。
  - 新增基础设施：`gongfeng`（工蜂 OAuth 授权/交换/刷新/用户名，httpx 实现）；`domain.git_ssh`（SSH 远程地址解析、`host:port` 归一化、私钥校验）。
  - 已验证：修复 SQLAlchemy 2.0.49 asyncmy `do_ping` 兼容问题，并在远端 `10.118.22.179:13306` 的真实 MySQL 5.7 上通过 `open_store` 连接验证。
  - 已完成领域 Repo（续）：`runners`（注册/续期/在线状态/共享项目/运行名额/CLI 模型/特权沙箱）、`project_credentials`（AES-256-GCM 与 Go `NewGCMWithRandomNonce` 兼容）、`catalog` 文件存储（skill/MCP 文件快照与限额）、`runs` 主干（读写/租约/事件游标/指标/分页/持久化）、`run_admission`（平台与执行机器名额、排队、取消、清理释放）、`run_auto_admission`（弹性 project-auto 队列与升级）、`runs_extra`（工作区、节点、blob、工件、评测、SOP 检测、侧边栏）、`workspace_checkpoints`（租约 begin/renew/handoff/finish、占用中释放、空闲回收、恢复绑定、内联与分块快照归档、失败退避）、`rooms`（房间列表/过滤与创建时间保留、消息分页倒序解码与 limit 截断、主时间线与线程时间线、dispatch 卡片与附件引用扫描、线程计数、房间信号）、`spaces`（需求空间/成员、产物版本递增与 `ArtifactConflictError` 冲突文案、修订历史去 body、跨空间隔离、删除级联、运行线程）、`insights`（来源凭据创建/列出/过期与吊销、执行幂等入库与 `InsightConflictError`、按项目/用户/时间过滤）、`bot_identities`（并入 `UsersRepo`：发送者名称缓存、绑定链接签发/认领/确认/撤销、尝试上限与过期、过期清理批次）。
  - 新增测试：`test_repo_runs.py`、`test_repo_superseded_runs.py`、`test_repo_runs_conversation.py`、`test_repo_run_pages.py`、`test_repo_run_workspace_edit.py`、`test_repo_run_timing.py`（含 `run_artifact_blobs_test.go` 的中断上传与缺失 blob）、`test_repo_run_admission.py`、`test_repo_run_admission_mysql.py`（MySQL 门控，移植 `run_admission_mysql_test.go` 全部 5 例）、`test_repo_run_evals_mysql.py`（移植 `run_evals_mysql_test.go`）、`test_repo_workspace_checkpoints.py`（SQLite + MySQL 门控，移植 checkpoint 租约/分块/提交回执 3 个 Go 测试文件）、`test_repo_workspace_leases.py`（未变行触摸、后台保存抢占与围栏、租约续期戳与 `SET timestamp` 数据库时钟判定、恢复中断围栏）、`test_repo_knowledge.py`（连接器隔离/密钥 CAS/配置结构 CAS/用量计数与事件过滤/裁剪，含 MySQL 门控的并发计数）、`test_repo_previews.py`、`test_repo_schedule_jobs.py`（移植 `schedule_jobs_test.go`、`schedule_job_executions_test.go`、`schedule_job_execution_stats_test.go`、`schedule_job_execution_usage_test.go`）、`test_repo_bot_credentials.py`（密钥轮换与重加密幂等、路由 AAD 绑定）、`test_repo_rooms.py`（移植 `rooms_decode_test.go` 的 ID 回填与坏 payload 跳过，含房间/消息/时间线/信号）、`test_repo_spaces.py`、`test_repo_insights.py`（移植 `insights_test.go` 的入库幂等与冲突部分，analytics 合并留给 analytics 模块）、`test_repo_bot_identities.py`（移植 `bot_identities_test.go` 4 例：名称缓存、双方身份与重放拒绝、过期与尝试上限、清理保留期）。
  - 关键修复：`run_auto_admission` 改为按值传参（Go 结构体值语义），修复弹性队列升级返回空列表；`retry_deadlock` 退避对齐 Go `RetryDeadlock`（6 次、5–80ms，高次数调用也会封顶），避免到期重试等待数分钟；`lock_admission_gate` 在 MySQL 上改用 `INSERT ... ON DUPLICATE KEY UPDATE` 直接取排他锁，消除 `INSERT IGNORE` + `SELECT ... FOR UPDATE` 的共享锁升级死锁（24 并发写从 374s 降到 4s）；`save_artifact_blob` 支持任意 file-like 流并保留“重复键返回已存在 blob”的回退。
  - 当前测试规模：`python -m pytest -q` 617 passed / 36 skipped（未设 MySQL DSN，约 95s）；设置 `AGENTFLOW_TEST_MYSQL_DSN` 后 rooms/spaces/insights/bot_identities 的 mysql 参数用例再跑一遍（均按 sqlite+mysql 双参数编写），`python -m ruff check src tests` 全绿。
  - 环境注意：工作区快照分块行单块 ≤4 MiB，MySQL 需 `max_allowed_packet ≥ 16MB`（5.7 默认 4MB，8.4 默认 64MB）；远端测试库已 `SET GLOBAL max_allowed_packet = 67108864`。
  - 已移植 Go 测试：`workflow_publish_test.go`、`generic_store_test.go`、`issues_test.go`、`issue_images_test.go`、`issue_attachments_test.go`、`issues_delete_state_test.go`、`issues_delete_test.go`（runs 以原始 SQL 插入，待 `RunsRepo` 落地替换）、`issue_dependencies_test.go`、`project_join_requests_test.go`、`engine_instances_test.go`、`provider_credentials_test.go`（用户凭据与 CLI 目录部分）、`gongfeng_credential_test.go`、`mysql_live_test.go` 的 Git 凭据/SSH 密钥片段、`run_admission_test.go`、`run_admission_mysql_test.go`、`run_evals_mysql_test.go`、`run_artifact_blobs_test.go`、`run_pages_test.go`、`run_timing_test.go`、`group_run_view_test.go`、`workspace_checkpoints_test.go`、`workspace_checkpoint_chunks_test.go`、`workspace_checkpoint_publish_test.go`、`workspace_lease_rows_test.go`、`workspace_background_save_test.go`、`workspace_lease_renewal_stamp_test.go`、`workspace_lease_clock_mysql_test.go`、`workspace_lease_take_clock_mysql_test.go`、`knowledge_test.go`、`knowledge_secret_cas_test.go`、`knowledge_usage_test.go`、`preview_site_backends_test.go`、`schedule_jobs_test.go`、`schedule_job_executions_test.go`、`schedule_job_execution_stats_test.go`、`schedule_job_execution_usage_test.go`、`bot_credentials_test.go`（密钥与路由部分）；`issues_delete_test.go` 等已改用 `RunsRepo`/`put_run` fixture，不再直接写 runs 表。
  - 当前进度（2026-12-26）：`repo`、`domain`、`auth`、`httpapi`（含基础层与全部领域 handler）、`engine`、`runtime`、`runner`、`knowledge`、`tracker`、`botinteraction`、`gitwork`、`preview`、`managedcli`、`evolution` 均已落盘，`cli/agentflow.py`、`cli/agentflow_runner.py` 启动入口已建立；测试 221 文件 / `pytest --collect-only` 收集 2,604 条；`ruff check src tests` 全绿；剩余工作主要是补齐测试移植、刷新全量 pytest/MySQL 基线并清理临时文件。详细快照见 `docs/proposals/python-migration-progress.md`。
- [ ] P3–P7：主体实现已随并行泳道落地，验收收口（测试补齐、全量基线与 MySQL 实连验证）进行中。
- 已知限制：本机未安装 Go 工具链，Go 对照单测/差分测试暂未在本机执行；MySQL 实连（`asyncmy`）已在远端 `10.118.22.179:13306` 的 MySQL 5.7 上验证（含行锁、死锁重试、DATETIME(3) 精度与 4 MiB 分块写入）。