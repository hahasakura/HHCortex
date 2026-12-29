# HHCortex Kubernetes 部署

本目录把 HHCortex 0.4.5（Python 实现）整套服务部署到 `k8s-master01 / k8s-node01 / k8s-node02` 集群（v1.32.13）。
实际部署使用 `k8s-credentials-handoff` 中的管理员 kubeconfig、ACR 账号与节点 SSH 账号完成。

## 当前部署结果（2026-12-29）

| 项目 | 值 |
| --- | --- |
| 命名空间 | `hhcortex`（与旧 `loopforge` 命名空间完全隔离） |
| 平台工作负载 | StatefulSet `hhcortex/hhcortex`（1/1 Running，`agentflow -role all`） |
| 平台镜像 | `crpi-y7ypcn8steiy6w0b.cn-shenzhen.personal.cr.aliyuncs.com/mlike_images/mlike_re:hhcortex-0.4.5-20261229-r5@sha256:e2c5f6d61220d532b239810609a0549809cf66141c4806f1a1e421c7b93e3fe0` |
| 数据库 | StatefulSet `hhcortex/hhcortex-mysql`（MySQL 8.4.13，库/账号 `hhcortex`） |
| 对外访问 | `http://192.168.213.131:30091`（NodePort 30091，三个节点 IP 均可访问） |
| 健康检查 | `GET /api/health`、`GET /api/health?ready=1` |
| 数据持久化 | node02 本地 PV：`/var/lib/hhcortex/data`（10Gi）、`/var/lib/hhcortex/mysql`（5Gi），StorageClass `hhcortex-local-retain` |
| 账号 | `admin`（平台管理员）；初始密码在交付消息中给出，仓库内不保存明文密码 |

## 文件说明

| 文件 | 用途 |
| --- | --- |
| `Dockerfile` | 平台 Python 镜像：Node 22 构建 `web/native-chat`，Python 3.12 运行时以 editable 方式安装 `.[mysql]` |
| `00-namespace.yaml` | 创建 `hhcortex` 命名空间 |
| `10-storage.yaml` | StorageClass、node02 本地 PV/PVC（数据与 MySQL） |
| `20-mysql.yaml` | MySQL Service 与 StatefulSet（探针使用 `hhcortex` 账号/库） |
| `30-platform.yaml` | ConfigMap `hhcortex-config`、Service（ClusterIP headless + NodePort 30091）、平台 StatefulSet |
| `40-schema-bootstrap-pod.yaml` | 一次性 Pod：借助上游 `loopforge:0.4.5` 的 gorm AutoMigrate 生成 0.4.5 基线表结构（Python 仓库只做增量 DDL，不携带基线 DDL） |
| `41-build-image-job.yaml` | 集群内 BuildKit 构建 Job：读取 node02 上 `loopforge-data` PVC 中的上下文，构建并推送镜像到 ACR |

Secret `hhcortex-registry`、`hhcortex-mysql`、`hhcortex-secrets` 由部署时用随机密钥生成，不随清单入库。

## 首次部署 / 重建步骤

以下命令在已设置 `KUBECONFIG` 指向集群管理员配置的终端执行：

```bash
kubectl apply -f deploy/k8s/00-namespace.yaml
# 在 node02 上准备本地 PV 目录
ssh root@192.168.213.133 'mkdir -p /var/lib/hhcortex/data /var/lib/hhcortex/mysql'
kubectl apply -f deploy/k8s/10-storage.yaml
```

创建 Secret（示例，密码请用随机值）：

```bash
kubectl -n hhcortex create secret docker-registry hhcortex-registry \
  --docker-server=crpi-y7ypcn8steiy6w0b.cn-shenzhen.personal.cr.aliyuncs.com \
  --docker-username='<ACR 用户名>' --docker-password='<ACR 密码>'

kubectl -n hhcortex create secret generic hhcortex-mysql \
  --from-literal=MYSQL_ROOT_PASSWORD='<root 密码>' \
  --from-literal=MYSQL_PASSWORD='<hhcortex 用户密码>' \
  --from-literal=MYSQL_USER=hhcortex --from-literal=MYSQL_DATABASE=hhcortex

kubectl -n hhcortex create secret generic hhcortex-secrets \
  --from-literal=AGENTFLOW_SESSION_SECRET="$(openssl rand -hex 32)" \
  --from-literal=AGENTFLOW_CREDENTIAL_KEYS="k$(date +%Y%m):$(openssl rand -base64 32)" \
  --from-literal=AGENTFLOW_PROJECT_CREDENTIAL_KEY="$(openssl rand -base64 32)" \
  --from-literal=AGENTFLOW_MYSQL_DSN='hhcortex:<hhcortex 用户密码>@tcp(hhcortex-mysql:3306)/hhcortex'
```

```bash
kubectl apply -f deploy/k8s/20-mysql.yaml
kubectl -n hhcortex wait --for=condition=Ready pod/hhcortex-mysql-0 --timeout=150s
```

初始化基线 schema（全新数据库才需要）：

```bash
kubectl apply -f deploy/k8s/40-schema-bootstrap-pod.yaml
kubectl -n hhcortex logs -f hhcortex-schema-bootstrap   # 看到 "listening on http://localhost:8080" 即完成 AutoMigrate
kubectl -n hhcortex delete pod hhcortex-schema-bootstrap
```

应用基线补充迁移、种子目录与缺失列脚本（顺序与 `scripts/install-schema-extensions.sh` 一致，另加 Python 模型额外需要的 054/055/056）：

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
  | kubectl -n hhcortex exec -i hhcortex-mysql-0 -- sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql --default-character-set=utf8mb4 -u hhcortex hhcortex'
```

构建并推送平台镜像（源码有更新时重复此步；上下文放在 node02 的 `loopforge-data` PVC 的
`bootstrap/hhcortex-20261229/context` 目录，构建缓存位于同级 `cache`）：

```bash
kubectl apply -f deploy/k8s/41-build-image-job.yaml
kubectl -n loopforge wait --for=condition=complete job/hhcortex-build-platform --timeout=1800s
```

部署平台（`30-platform.yaml` 中的镜像已固定到当前 digest）：

```bash
kubectl apply -f deploy/k8s/30-platform.yaml
kubectl -n hhcortex rollout status statefulset/hhcortex --timeout=180s
```

创建管理员账号（密码从 stdin 读取，不出现在命令行参数中）：

```bash
printf '%s' '<管理员密码>' | kubectl -n hhcortex exec -i hhcortex-0 -c platform -- hhcortex-account -user admin -admin
# 让 admin 成为欢迎项目成员（首次执行时项目尚无 owner）
kubectl -n hhcortex exec -i hhcortex-mysql-0 -- sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql --default-character-set=utf8mb4 -u hhcortex hhcortex' < migrations/seed/002_welcome_project.sql
```

## 日常运维

```bash
# 状态与日志
kubectl -n hhcortex get pods,svc,pvc -o wide
kubectl -n hhcortex logs -f hhcortex-0 -c platform --tail=100

# 重启平台（重新读取 Secret/ConfigMap）
kubectl -n hhcortex delete pod hhcortex-0

# 重置管理员密码
printf '%s' '<新密码>' | kubectl -n hhcortex exec -i hhcortex-0 -c platform -- hhcortex-account -user admin -admin

# 访问验证
curl -s http://192.168.213.131:30091/api/health
curl -s 'http://192.168.213.131:30091/api/health?ready=1'
```

## 说明与已知限制

- 仓库根目录 `Dockerfile` 是上游 Go 构建模板；Python 实现的镜像由本目录 `deploy/k8s/Dockerfile` 构建。
- `AGENTFLOW_ALLOW_SIGNUP=false`，账号通过 `hhcortex-account` 显式创建；`admin` 已授予平台管理员角色并归属 `HHCortex 体验项目`。
- 平台以 `-role all` 单副本运行 API + 调度 worker；本集群节点使用 containerd，没有 Docker daemon，
  因此依赖 Docker socket 的容器沙箱 / 本地执行能力当前不可用，需另行接入 Runner 或提供 Docker 环境后再启用。
- `40-schema-bootstrap-pod.yaml` 与 `41-build-image-job.yaml` 均为一次性引导资源，首次部署后可按需清理；
  `hhcortex-schema-bootstrap` Pod 已在初始化完成后删除。
- 部署期间仓库发生过 `loopforge → hhcortex` 批量重命名：当前镜像（r3）基于重命名后的源码构建，
  数据库名/用户、包名与 CLI（`hhcortex-account`）均已对齐。