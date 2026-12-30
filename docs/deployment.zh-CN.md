# HHCortex 部署指南

[English](deployment.md)

本地开发用 [Python](#本地运行-python)，部署当前仓库的代码用 [Kubernetes](#kubernetes)。[Docker Compose](#docker-compose) 默认在 8090 端口运行上游 Go 发行版。根目录 Dockerfile 依赖本仓库缺少的 Go 源码，打包本地修改请使用 [Python Dockerfile](../deploy/k8s/Dockerfile)。

## 本地运行 Python

在仓库根目录用 Bash 执行以下命令。准备 Python 3.12 及以上版本、MySQL 8.x 及其客户端和 OpenSSL。可选的聊天前端构建还需要 Node.js 22 及以上版本和 npm。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[mysql]'
# 可选的聊天前端
bash scripts/build-chatbot.sh
```

### 配置服务

先创建数据库和用户，替换下方 DSN。仅在首次安装时生成密钥，安全保存并在重启和多副本部署时复用。恢复备份时使用原密钥。不要把密钥和数据提交到 Git。

```bash
export AGENTFLOW_MYSQL_DSN='hhcortex:REPLACE_ME@tcp(127.0.0.1:3306)/hhcortex'
export AGENTFLOW_SESSION_SECRET="$(openssl rand -hex 32)"
export AGENTFLOW_CREDENTIAL_KEYS="k$(date +%Y%m):$(openssl rand -base64 32)"
export AGENTFLOW_PROJECT_CREDENTIAL_KEY="$(openssl rand -base64 32)"
export AGENTFLOW_AUTH_REQUIRED=true AGENTFLOW_ALLOW_SIGNUP=false
export HHCORTEX_STATIC_ROOT="$PWD/web" HHCORTEX_DATA_DIR="$HOME/hhcortex-data"
mkdir -p "$HHCORTEX_DATA_DIR"
```

### 初始化 MySQL

**Python 启动时只执行增量 DDL。** 空库需先用上游 0.4.5 的 AutoMigrate 建表，可参考[基线初始化 Pod](../deploy/k8s/40-schema-bootstrap-pod.yaml)，也可以恢复兼容的备份。刚建好基线的库按以下顺序执行，连接参数要与 DSN 一致。升级或恢复已有库时先备份，逐个检查 SQL 文件头说明，只补缺失的变更。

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
  | mysql --default-character-set=utf8mb4 -h 127.0.0.1 -P 3306 -u hhcortex -p hhcortex
```

### 启动与验证

在同一个终端创建管理员并启动 API 和 worker。另开终端执行健康检查。

```bash
read -rs -p 'Admin password: ' pw; echo
printf '%s' "$pw" | hhcortex-account -user admin -admin
unset pw
agentflow -role all -addr 127.0.0.1:8080
```



```bash
curl -fsS http://127.0.0.1:8080/api/health
curl -fsS 'http://127.0.0.1:8080/api/health?ready=1'
```

访问 <http://127.0.0.1:8080> 登录。若就绪检查失败，检查服务日志、DSN 和基线表。按 Ctrl-C 停止服务。

## Kubernetes

从仓库根目录构建镜像并推送到集群可访问的仓库。将下方镜像地址和 StatefulSet 中的平台镜像改为同一个实际地址。

```bash
image=registry.example.com/team/hhcortex:my-build
docker build -f deploy/k8s/Dockerfile -t "$image" .
docker push "$image"
```

按[集群部署手册](../deploy/k8s/README.md)操作。先核对节点名、存储路径、镜像仓库和服务端口。创建命名空间、Secret 和持久卷，启动 MySQL，完成数据库初始化后再部署平台。使用 Kubernetes 沙箱时检查[运行时权限](../deploy/k8s/50-runtime-rbac.yaml)。

```bash
kubectl -n hhcortex rollout status statefulset/hhcortex --timeout=180s
kubectl -n hhcortex get pods
kubectl -n hhcortex logs hhcortex-0 --tail=100
```

在实际服务地址检查上述两个健康接口。修改 Secret 后重启 StatefulSet，再次确认就绪。

## Docker Compose

以下操作适用于上游发行版。准备 Docker、Compose、Python 3 和 curl。安装脚本会生成含密钥的 `.env`，启动 MySQL 和平台并安装观测列及初始数据。默认平台端口为 8090，MySQL 仅映射到 127.0.0.1:33315。首次在本机试用时可限制监听地址。

```bash
HHCORTEX_BIND=127.0.0.1 ./start.sh
./start.sh logs
```

另开终端检查就绪状态。端口冲突时调整 `.env` 中的 `AGENTFLOW_HTTP_PORT` 或 `HHCORTEX_MYSQL_PORT`，重新运行安装脚本。

```bash
curl -fsS 'http://127.0.0.1:8090/api/health?ready=1'
docker compose --profile platform ps
```

用 `./start.sh stop` 停止服务，`./start.sh` 再次启动。`./start.sh down` 删除容器并保留数据卷。曾使用源码构建的安装可用 `./start.sh release` 切回发布镜像。当前仓库的 Python 代码不会通过 `./start.sh dev` 构建。

### 离线安装与升级

联网机和目标机应使用相同版本的仓库和相同 CPU 架构。联网机运行 `./start.sh export-images hhcortex-images.tar`，将归档及对应版本源码一并传到目标机。

```bash
./start.sh load-images hhcortex-images.tar
HHCORTEX_OFFLINE=1 ./start.sh
```

离线模式会写入 `.env`，恢复联网时设为 0。私有仓库可设置 `HHCORTEX_IMAGE`、`HHCORTEX_MYSQL_IMAGE` 和 `AGENTFLOW_BROWSER_IMAGE`。自定义沙箱、CLI 和 MCP 的依赖也需提前准备。

升级前备份数据库、密钥和工作区，停止其他共用数据库的 API 和 worker。切换到目标发行标签，核对镜像覆盖项和[迁移清单](deployment.md#which-migrations-an-upgrade-needs)，按要求先执行手动迁移，再运行 `./start.sh pull`。仅执行 pull 会沿用当前配置固定的版本。

- 从旧版迁移 GitHub 凭据时，先执行 036，验证通过且回滚窗口结束后再执行 037。详见[凭据迁移](deployment.md#migrating-existing-github-credentials)。
- Compose 升级按需备份并执行沙箱迁移 041。回退到旧沙箱格式时先恢复迁移前的备份。042 扩展产物内容列，失败时查看 `docker compose --profile platform logs artifact-migration`。
- 外部 MySQL 需自行安排适用的迁移。生成列可能引起大表重建，预留维护窗口。内置 LOOP 更新顺序为 033、038、043、044，详见[模板更新](deployment.md#updating-existing-public-loops)。

## 账号与执行环境

- 首次开放访问前确认管理员已建立。面向非受信网络时关闭自助注册，在「平台管理 → 成员账号」添加或停用用户。平台适用于互信团队。
- 在「个人配置」按协议、主机和端口配置 Git 凭据，选择执行器和默认模型。GitHub 设备授权需要用户确认，多 API 实例应为 `/api/auth/github/*` 保持会话亲和性。CodeBuddy 密钥与网络环境必须匹配。
- 在实际执行任务的机器上检查 CLI 和网络连接。Python 镜像预装 Codex，其他 CLI 需单独确认。Runner 自行管理安装。企业微信通知还需配置机器人并检查服务用户能否执行 `wecom-cli --version`。
- API 与 worker 共用工作区时保持路径和 `AGENTFLOW_WORKSPACE_IDLE_TIMEOUT` 一致。启用托管 CLI 自动更新时，为 `AGENTFLOW_MANAGED_CLI_ROOT` 分配持久目录并预留旧版本空间。
- 上游 Compose 挂载宿主机 Docker 套接字。只为受信任的工作负载开启特权沙箱，按并发量规划 CPU、内存和磁盘。上线前用普通账号验证仓库拉取、任务执行和日志查看。

更多上游版本细节见英文参考中的[执行器](deployment.md#choosing-an-executor)、[沙箱](deployment.md#docker-sandboxes)、[机器人](deployment.md#chat-bots-wecom-feishu-dingtalk)、[执行节点](deployment.md#workers-and-runners)和[容器验收](deployment.md#isolated-container-acceptance)。
