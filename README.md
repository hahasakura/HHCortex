# HHCortex

**可自主部署的自进化 AI 软件交付平台 · Python 实现（0.4.5）**

HHCortex 面向研发团队，把「需求 → 澄清 → 派发 → 由编程 Agent 执行的 LOOP 流程 → 人工审批/验收 → MR 交付」沉淀为可复用、可度量、可进化的标准流程。Agent 负责执行，平台提供角色分工、沙箱隔离、脚本化质量门禁、检查点、完整留痕、资产进化（RSI）以及即时通讯协作；所有服务和数据都运行在自有环境，MIT 开源。

研发过程中真正执行工作的是外部编程 Agent CLI（CodeBuddy、Codex、Claude Code、OpenCode、Cursor CLI、Antigravity、Kimi Code、Pi、DeepSeek Harness、ZCode），HHCortex 负责它们外围的角色、沙箱、审批、留痕与编排。

> 本仓库内容与 HHCortex 0.4.5 发行版保持协议兼容：沿用同一套 MySQL schema、REST/SSE/WebSocket/MCP 协议、`AGENTFLOW_*` / `HHCORTEX_*` 环境变量和 6 个命令行入口，但后端服务由 Python 3.12+ 实现。

---

## 核心能力

| 领域 | 能力 |
| --- | --- |
| **LOOP 编排** | 以图（LOOP）描述交付流程：Agent 节点、脚本质量门禁、人工审批、MR 节点、子 LOOP 嵌套、条件路由与分支汇合；支持暂停/恢复、重试、返工、取消和工作区检查点恢复 |
| **AI 工作台** | 多轮对话与项目共享会话、子 Agent、附件与产物预览、侧边栏浏览器、工作区接管、审批模式（手动确认 / 帮我批准 / 自动） |
| **资产与注册表** | 角色（Role）、规则（Rule）、技能（Skill）、MCP、沙箱（Docker / native）、执行器与模型目录；资产版本、灰度、回放与回滚 |
| **RSI 资产进化** | 运行评分与问题诊断、候选改进回放、项目内灰度试验、成效对比、发布与回滚；所有改进经人工审核后生效 |
| **执行与沙箱** | 平台内置 Docker / native 沙箱、Kubernetes 运行时适配（`agentflow-kubernetes`）、独立执行机 Runner 与共享执行池；支持远程执行机更新与 CLI 管理 |
| **需求与交付** | 项目、需求、评论、澄清、任务派发；Git HTTPS/SSH 凭据管理；GitHub / 工蜂 MR/PR 跟踪与交付汇总 |
| **协作与自动化** | 定时任务（含 AI 定时任务）、知识库与个人连接器（Notion、飞书、WeKnora 等）、飞书 / 钉钉 / 企业微信 Bot 与通知、运行观测（OTLP） |
| **多语言与主题** | 中文 / English 界面切换，浅色 / 深色主题，偏好跨会话持久化 |

---

## 系统架构

```text
Web 工作台 (web/)  ·  原生聊天 (chatbot/)  ·  CLI / SDK  ·  MCP 客户端  ·  IM Bot
                              │  HTTP · SSE · WebSocket · MCP
                              ▼
                 httpapi (FastAPI + Uvicorn)
          ┌───────────────────┼────────────────────┐
       engine              domain                repo (MySQL 8.x)
   调度 / 租约 / LOOP    领域模型与业务规则     按领域拆分的 Repository
          │
          ▼
 runtime · runner · 沙箱（Docker / native / agentflow-kubernetes）
          │
          编程 Agent CLI · Git · GitHub / 工蜂 / TAPD · 飞书 / 钉钉 / 企微
```

### 技术栈

| 层 | 技术 |
| --- | --- |
| 后端 | Python 3.12+、FastAPI、Uvicorn、Pydantic v2、SQLAlchemy 2.0 async |
| 数据库 | MySQL 8.x（生产唯一数据源，驱动 `asyncmy`）；测试可用 SQLite（`aiosqlite`） |
| 前端 | `web/`：原生 JS / CSS 多页工作台，内置 vscode-web 与预览 UI；`chatbot/`：React 19 + Vite 6，构建到 `web/native-chat` |
| 测试 | pytest + pytest-asyncio（后端）、node:test（`webtest/`、`e2e/unit`）、Vitest（chatbot）、Playwright（`e2e/`） |
| 部署 | Kubernetes（`deploy/k8s/`）、Docker Compose（`compose.yaml` + `start.sh`） |

---

## 目录结构

```text
HHCortex/
├── src/hhcortex/          # Python 后端源码
│   ├── cli/               # 命令行入口（agentflow、runner、mcp、account 等）
│   ├── config/            # 端点与集成主机配置
│   ├── httpapi/           # HTTP / SSE / WebSocket / MCP 处理器（按领域拆分）
│   ├── engine/            # LOOP 图执行、调度、租约、检查点与交付
│   ├── domain/            # 领域模型与业务规则
│   ├── repo/              # MySQL 持久化（每个领域一个 Repository）
│   ├── runtime/           # 沙箱驱动、Agent CLI 适配、工作区与凭据
│   ├── runner/            # 独立执行机与执行池
│   ├── kubecontainer/     # Kubernetes 沙箱运行时适配器
│   ├── knowledge/         # 知识库与连接器
│   ├── evolution/         # 资产进化（RSI）
│   ├── botinteraction/    # 飞书 / 钉钉 / 企微 Bot 交互
│   ├── notification/      # 通知投递与保留策略
│   ├── tracker/           # 外部需求/PR 适配（GitHub、工蜂、TAPD）
│   ├── gitwork/           # Git 仓库、提交、MR 与凭据工具
│   ├── preview/           # 静态站点 / 工作区预览
│   ├── managedcli/        # Agent CLI 版本管理与更新
│   ├── mcpclient/ mcpserver/  # MCP 客户端与网关
│   ├── observability/     # OTLP 指标与追踪
│   ├── runeval/           # 运行评估与评分
│   ├── auth/ locale/      # 认证辅助与多语言
│   └── application/       # 平台 MCP 能力定义
├── web/                   # 静态 Studio / 工作台（含 vscode-web、previewui 等资产）
├── chatbot/               # React + Vite 原生聊天前端（输出到 web/native-chat）
├── internal/              # 共享运行时资产（国际化词典、预览注入脚本、浏览器资源、MCP 市场目录等）
├── migrations/            # 手工 SQL 迁移脚本（NNN_*.sql）与 seed 数据
├── deploy/k8s/            # Kubernetes 清单、Python 平台镜像 Dockerfile、部署文档
├── scripts/               # 安装、配置、构建、检查与测试脚本
├── tests/                 # 后端 pytest 测试套件（约 3,600+ 条用例）
├── webtest/               # web 前端 node:test 回归（jsdom）
├── e2e/                   # Playwright 平台实测套件（API / UI / 布局 / 公共）
├── docs/                  # 架构、部署、API、功能指南与设计提案
├── local/                 # HHCortex Local 本地版（已计划下线，平台版不受影响）
├── skills/ third_party/   # 可选技能与第三方材料
├── compose.yaml           # 发布镜像 Compose 栈（MySQL + platform）
├── compose.dev.yaml       # 源码构建叠加配置
├── start.sh               # Compose 安装 / 启停 / 升级脚本
└── Dockerfile             # 上游 Go 构建模板（Python 镜像请用 deploy/k8s/Dockerfile）
```

---

## 快速开始

### 方式一：本地开发运行（Python）

**前置条件**

- Python 3.12+
- MySQL 8.x（生产唯一数据源；仅跑单元测试可用 SQLite）
- Node.js 22+（构建 `chatbot/`、`webtest/`、`e2e/` 及管理内置 CLI 工具链时需要）
- 可选：Git、Docker（Docker 沙箱与容器镜像构建时需要）

**1. 安装依赖**

```bash
python -m venv .venv
source .venv/bin/activate            # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[mysql,dev]"
```

**2. 构建聊天前端（可选，使用 `/chatbot/` 原生对话时需要）**

```bash
bash scripts/build-chatbot.sh
# 或分步执行：
npm --prefix chatbot ci
npm --prefix chatbot run build       # 产物输出到 web/native-chat/
```

**3. 配置环境变量**

`agentflow` 启动时会自动读取当前目录、父目录或可执行文件同级的 `.env` 文件（参考 `.env.example`）：

```dotenv
# MySQL 连接（唯一生产数据源）
AGENTFLOW_MYSQL_DSN=hhcortex:REPLACE_ME@tcp(127.0.0.1:3306)/hhcortex

# 会话 Cookie 签名密钥（必填，至少 64 位十六进制随机串）
AGENTFLOW_SESSION_SECRET=<openssl rand -hex 32>

AGENTFLOW_HTTP_PORT=8080
AGENTFLOW_AUTH_REQUIRED=true
AGENTFLOW_ALLOW_SIGNUP=false

# Web 静态资源根目录（指向本仓库 web/ 的绝对路径）
HHCORTEX_STATIC_ROOT=/abs/path/to/HHCortex/web
HHCORTEX_DATA_DIR=/abs/path/to/hhcortex-data

# Bot Secret / 项目凭据加密（格式：k<YYYYMM>:<base64 32 字节密钥>）
AGENTFLOW_CREDENTIAL_KEYS=k<YYYYMM>:<base64-32-byte-key>
AGENTFLOW_PROJECT_CREDENTIAL_KEY=<base64-32-byte-key>
```

**4. 准备数据库 schema**

MySQL 是唯一生产数据源。本仓库只负责启动时的增量 DDL，不携带 0.4.5 基线建表脚本：全新数据库需先用 0.4.5 基线 schema 初始化（例如由上游 0.4.5 发行版 AutoMigrate 生成，或导入已有部署备份），再按 [`deploy/k8s/README.md`](deploy/k8s/README.md) 的顺序应用基础迁移与 seed：

```bash
cat migrations/001_run_obs_generated_columns.sql \
    migrations/seed/001_public_catalog.sql \
    migrations/seed/002_welcome_project.sql \
    migrations/033_generic_sop_mr_node.sql \
    migrations/038_generic_sop_host_credentials.sql \
    migrations/043_loop_terminology.sql \
    migrations/044_product_delivery_review_rework.sql \
    migrations/054_assistant_activity_chunks.sql \
    migrations/055_assistant_skills_memory.sql \
    migrations/056_issue_attachments.sql \
    migrations/056_notification_delivery_mentions.sql \
  | mysql --default-character-set=utf8mb4 -u hhcortex hhcortex
```

**5. 创建管理员账号**

密码从标准输入读取（不出现在命令行参数中），长度 6–72 字节：

```bash
printf '%s' '<管理员密码>' | hhcortex-account -user admin -admin
```

**6. 启动服务**

```bash
agentflow -role all -addr :8080
```

`-role` 可取 `api`、`worker`、`all`（默认 `all`，即 API 与调度 Worker 同进程）。启动后访问：

- Web 工作台：`http://127.0.0.1:8080/`
- 产品官网：`http://127.0.0.1:8080/site/`，也可[独立预览和发布](web/site/README.md)
- 原生聊天：`http://127.0.0.1:8080/chatbot/`
- 健康检查：`GET /api/health`、`GET /api/health?ready=1`

### 方式二：Kubernetes 部署（当前生产形态）

`deploy/k8s/` 提供完整的 Python 平台镜像、MySQL、存储、引导与 RBAC 清单，包含：

- `Dockerfile`：Node 22 构建 `web/native-chat` + Python 3.12 运行时（editable 安装 `.[mysql]`，内置 `kubectl`）
- `00-namespace.yaml` → `50-runtime-rbac.yaml`：命名空间、存储、MySQL、平台 StatefulSet、schema 引导、镜像构建 Job、K8s 运行时 RBAC
- 无 Docker daemon 的集群通过 `AGENTFLOW_CONTAINER_COMMAND=/usr/local/bin/agentflow-kubernetes` 将 Docker CLI 子集转为 Kubernetes API 调用（工作区 Pod `hh-sbx-*`、浏览器 sidecar、构建 Job `hh-bld-*`）

部署步骤、Secret 创建、镜像构建、管理员初始化、日常运维与 K8s 沙箱上线前提见 [`deploy/k8s/README.md`](deploy/k8s/README.md)，运行时规格见 [`docs/proposals/kubernetes-runtime-spec.md`](docs/proposals/kubernetes-runtime-spec.md)。

### 方式三：Docker Compose

```bash
./start.sh              # 安装 / 启动后台服务（compose.yaml，固定 GHCR 发布镜像）
./start.sh logs         # 查看平台日志
./start.sh stop         # 停止容器，保留数据卷
./start.sh pull         # 升级镜像并迁移
./start.sh dev          # 使用 compose.dev.yaml 从当前检出源码构建
./start.sh release      # 切回发布镜像
```

默认对外端口 `8090`（`AGENTFLOW_HTTP_PORT`），MySQL 映射到 `127.0.0.1:33315`。`compose.yaml` 固定的是上游发布镜像（`ghcr.io/tencent/hhcortex:0.4.5`），根目录 `Dockerfile` 是上游 Go 构建模板；**本仓库 Python 实现的平台镜像由 [`deploy/k8s/Dockerfile`](deploy/k8s/Dockerfile) 构建**。

---

## 命令行入口

| 命令 | 说明 |
| --- | --- |
| `agentflow` | 平台服务：`-role api\|worker\|all`、`-addr`、`-workspaces`、`-mysql-dsn`；管理动作 `-credential-action status\|reencrypt`、`-cli-action status\|update\|rollback`、`-browser-image` |
| `agentflow-runner` | 独立执行机 / 执行池 Runner |
| `agentflow-mcp` | 平台 MCP 服务入口 |
| `agentflow-gate-mcp` | 结构化 gate 结果 MCP 入口 |
| `agentflow-kubernetes` | Kubernetes 沙箱容器适配器（`version` 等子命令） |
| `hhcortex-account` | 创建/启停本地账号：`-user <login>`、`-admin`、`-disable` / `-enable`，密码从 stdin 读取 |

---

## 配置速查

| 环境变量 | 说明 |
| --- | --- |
| `AGENTFLOW_ROLE` | 进程角色：`api`、`worker`、`all`（默认 `all`，可被 `-role` 覆盖） |
| `AGENTFLOW_HTTP_PORT` | API 监听端口（默认 `8080`，可被 `-addr` 覆盖） |
| `AGENTFLOW_MYSQL_DSN` | MySQL DSN，如 `user:pass@tcp(host:3306)/hhcortex`（可被 `-mysql-dsn` 覆盖） |
| `AGENTFLOW_SESSION_SECRET` | 会话 Cookie 签名密钥，服务启动必填 |
| `AGENTFLOW_AUTH_REQUIRED` | 是否强制登录（未显式设置时默认 `true`） |
| `AGENTFLOW_ALLOW_SIGNUP` | 是否允许自助注册（`false` 时由 `hhcortex-account` 显式建号） |
| `AGENTFLOW_SECURE_COOKIES` | HTTPS 部署时设为 `true` |
| `AGENTFLOW_CREDENTIAL_KEYS` | Bot Secret 的 AES-256-GCM 密钥环，格式 `k<YYYYMM>:<base64 32 字节>`，随数据库备份保存 |
| `AGENTFLOW_PROJECT_CREDENTIAL_KEY` | 项目凭据加密密钥 |
| `HHCORTEX_STATIC_ROOT` | `web/` 静态资源绝对路径 |
| `HHCORTEX_DATA_DIR` | 数据目录（会话、CLI、附件等） |
| `AGENTFLOW_PLATFORM_MCP_URL` | 执行容器 / Runner 回连平台的地址 |
| `AGENTFLOW_CONTAINER_COMMAND` | 容器命令适配器；K8s 集群设为 `/usr/local/bin/agentflow-kubernetes` |
| `AGENTFLOW_ISOLATED_IMAGE` | LOOP / 会话隔离沙箱使用的镜像 |
| `AGENTFLOW_BROWSER_IMAGE` | 浏览器 sidecar 镜像（未配置时工作区 Pod 不带 browser sidecar） |
| `AGENTFLOW_ASSISTANT_MODEL` / `AGENTFLOW_ASSISTANT_MODELS` | 平台助手默认模型 / 可选模型列表（逗号分隔） |
| `AGENTFLOW_GONGFENG_HOST` / `AGENTFLOW_TAPD_HOST` | 可选：受管 Git 托管域名 / TAPD Web 域名 |

更多变量（约 289 个 `AGENTFLOW_*` / `HHCORTEX_*`）及其语义见 `.env.example`、[`docs/deployment.md`](docs/deployment.md) 和 [`deploy/k8s/30-platform.yaml`](deploy/k8s/30-platform.yaml) 的 ConfigMap。

---

## 测试与质量检查

| 范围 | 命令 |
| --- | --- |
| 后端全量单测 | `pytest -q`（约 3,600+ 条；设置 `AGENTFLOW_TEST_MYSQL_DSN` 可启用 MySQL 相关用例） |
| 后端定向回归 | `pytest -q tests/test_engine_core_engine.py tests/test_httpapi_core_server.py` |
| 代码检查 | `ruff check src tests` |
| 聊天前端测试 | `npm --prefix chatbot test`（覆盖率：`npm --prefix chatbot run coverage`） |
| Web 前端回归 | `cd webtest && npm ci && npm test` |
| 端到端实测 | 见 [`e2e/README.md`](e2e/README.md)：`cd e2e && npm ci && npx playwright install chromium && ./run.sh unit\|layout\|api\|ui` |
| 前端构建（含单测） | `bash scripts/build-chatbot.sh` |
| 发布前检查 | `python3 scripts/check-public.py`、`bash scripts/scan-secrets.sh` |

> 说明：真实模型、Docker、数据库与外部系统用例需要显式配置环境变量后启用，未配置时自动跳过；请区分「通过 / 失败 / 跳过 / 未运行」。

---

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | 仓库分层约定（repo / handler / 迁移与 seed / 前端设计参考） |
| [`docs/architecture.md`](docs/architecture.md) | 架构与目录职责概览 |
| [`docs/deployment.md`](docs/deployment.md) | 部署、Runner、模型执行器、升级与迁移说明 |
| [`docs/api/README.md`](docs/api/README.md) / [`docs/api/openapi.yaml`](docs/api/openapi.yaml) | HTTP API 约定与 OpenAPI 定义 |
| [`docs/im-channels.md`](docs/im-channels.md) | 飞书 / 钉钉 / 企业微信 Bot、通知与数据保留策略 |
| [`docs/KNOWLEDGE_USER_GUIDE.md`](docs/KNOWLEDGE_USER_GUIDE.md) | 个人知识库与连接器使用指南 |
| [`docs/sop-conditional-routing.md`](docs/sop-conditional-routing.md) | LOOP 条件路由与分支汇合 |
| [`docs/rsi-workbench.md`](docs/rsi-workbench.md) | RSI 资产进化工作台 |
| [`docs/proposals/kubernetes-runtime-spec.md`](docs/proposals/kubernetes-runtime-spec.md) | Kubernetes 沙箱运行时规格 |
| [`docs/proposals/python-migration-plan.md`](docs/proposals/python-migration-plan.md) / [`python-migration-progress.md`](docs/proposals/python-migration-progress.md) | Go → Python 后端迁移计划与进度记录 |
| [`deploy/k8s/README.md`](deploy/k8s/README.md) | Kubernetes 首次部署、重建、运维与沙箱运行时说明 |
| [`e2e/README.md`](e2e/README.md) | 平台实测套件与验收环境变量 |
| [`design.md`](design.md) | 前端视觉与交互设计参考 |
| [`CHANGELOG.md`](CHANGELOG.md) | 版本发布与升级说明 |
| [`CONTRIBUTING.zh-CN.md`](CONTRIBUTING.zh-CN.md) | 参与贡献流程与检查项 |
| [`SECURITY.zh-CN.md`](SECURITY.zh-CN.md) | 安全政策与漏洞报告 |
| [`local/README.md`](local/README.md) | HHCortex Local（已计划下线，仅保留历史兼容） |

---

## 贡献与许可

- 开始修改前请阅读 [`AGENTS.md`](AGENTS.md) 与 [`CONTRIBUTING.zh-CN.md`](CONTRIBUTING.zh-CN.md)，保留 `engine` / `repo` / `handler` 的分层边界；修复行为问题时附带回归测试，并说明 schema 与 Runner 协议兼容性。
- 提交信息遵循 Conventional Commits；PR 不应包含凭据、内部基础设施、员工权限默认值或生产数据。
- 本项目以 **MIT** 许可开源（Copyright © 2026 Tencent）。第三方组件及其许可见 [`LICENSE`](LICENSE) 与 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)；前端设计参考 Grasp（MIT）与 Harness UI（MIT），许可与来源说明见 [`design.md`](design.md)。