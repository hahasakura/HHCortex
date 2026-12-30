# HHCortex Kubernetes 部署

本目录把 HHCortex 0.4.5（Python 实现）整套服务部署到 `k8s-master01 / k8s-node01 / k8s-node02` 集群（v1.32.13）。
实际部署使用 `k8s-credentials-handoff` 中的管理员 kubeconfig、ACR 账号与节点 SSH 账号完成。

## 当前部署结果（2026-12-29）

| 项目 | 值 |
| --- | --- |
| 命名空间 | `hhcortex` |
| 平台工作负载 | StatefulSet `hhcortex/hhcortex`（1/1 Running，`agentflow -role all`） |
| 平台镜像 | `crpi-y7ypcn8steiy6w0b.cn-shenzhen.personal.cr.aliyuncs.com/mlike_images/mlike_re:hhcortex-0.4.5-20261229-r7@sha256:4359031868ec9e5e7676cf9b77671b255790c3c57842260315d749f1917762e1` |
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
| `40-schema-bootstrap-pod.yaml` | 一次性 Pod：借助上游 0.4.5（Go）镜像的 gorm AutoMigrate 生成 0.4.5 基线表结构（Python 仓库只做增量 DDL，不携带基线 DDL） |
| `41-build-image-job.yaml` | 集群内 BuildKit 构建 Job：读取 node02 上构建数据 PVC 中的上下文，构建并推送镜像到 ACR |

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

构建并推送平台镜像（源码有更新时重复此步；上下文放在 node02 上旧命名空间构建数据 PVC 的
`bootstrap/hhcortex-20261229/context` 目录，构建缓存位于同级 `cache`）：

```bash
kubectl apply -f deploy/k8s/41-build-image-job.yaml
kubectl -n hhcortex wait --for=condition=complete job/hhcortex-build-platform --timeout=1800s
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

## Kubernetes 沙箱运行时

规格见 `docs/proposals/kubernetes-runtime-spec.md`。集群没有 Docker daemon，平台通过
`AGENTFLOW_CONTAINER_COMMAND=/usr/local/bin/agentflow-kubernetes` 把 Docker CLI 子集转成
apiserver 调用（工作区 Pod `hh-sbx-*`、浏览器 sidecar、构建 Job `hh-bld-*`）。

上线前置条件：

1. 先应用 RBAC，平台 StatefulSet 使用 `hhcortex-platform` ServiceAccount：

   ```bash
   kubectl apply -f deploy/k8s/50-runtime-rbac.yaml
   ```

2. 平台镜像需包含 `kubectl`（本目录 `Dockerfile` 已安装，构建参数 `KUBECTL_VERSION`）。
3. 用新镜像构建并推送平台镜像后 `kubectl apply -f deploy/k8s/30-platform.yaml`。
4. 自定义沙箱镜像构建使用 ACR 仓库 `mlike_images/mlike_re-sbx`（需预先创建）与推送凭据
   Secret `hhcortex-registry-push`（`.dockerconfigjson`）；未配置时自定义 Dockerfile 构建会失败，
   内置隔离镜像路径不受影响。
5. 内置隔离镜像与浏览器镜像必须先推送并预热到 `k8s-node02`，然后在 `hhcortex-config`
   中取消注释 `AGENTFLOW_ISOLATED_IMAGE` / `AGENTFLOW_BROWSER_IMAGE`（未配置浏览器镜像时，
   工作区 Pod 不带 `browser` sidecar，浏览器功能不可用）。
6. 无法保证 Dockerfile 来源可信时设置 `AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD=true`。

验证：

```bash
kubectl -n hhcortex auth can-i create pods --as=system:serviceaccount:hhcortex:hhcortex-platform   # yes
kubectl -n hhcortex auth can-i get secrets --as=system:serviceaccount:hhcortex:hhcortex-platform    # no
kubectl -n hhcortex exec hhcortex-0 -c platform -- agentflow-kubernetes version                     # kubernetes
kubectl -n hhcortex get pods -l hhcortex.dev/managed-by=hhcortex-runtime -o wide
curl -s http://192.168.213.131:30091/api/bootstrap | grep -o '"capabilities":{[^}]*}'
```

回退：设置 `AGENTFLOW_CONTAINER_COMMAND` 为空并停止新任务（本集群没有 Docker daemon，
回退目标是停用 K8s 运行时而不是切回本机 Docker）；运行资源用
`kubectl -n hhcortex delete pods,jobs -l hhcortex.dev/managed-by=hhcortex-runtime` 清理，
PVC `hhcortex-data` 保留。

## 说明与已知限制

- 仓库根目录 `Dockerfile` 是上游 Go 构建模板；Python 实现的镜像由本目录 `deploy/k8s/Dockerfile` 构建。
- `AGENTFLOW_ALLOW_SIGNUP=false`，账号通过 `hhcortex-account` 显式创建；`admin` 已授予平台管理员角色并归属 `HHCortex 体验项目`。
- 平台以 `-role all` 单副本运行 API + 调度 worker；本集群节点使用 containerd，没有 Docker daemon，
  沙箱执行依赖上述 `agentflow-kubernetes` 适配器（见「Kubernetes 沙箱运行时」）。
- `40-schema-bootstrap-pod.yaml` 与 `41-build-image-job.yaml` 均为一次性引导资源，首次部署后可按需清理；
  `hhcortex-schema-bootstrap` Pod 已在初始化完成后删除。
- 部署期间仓库完成过一次整体重命名：当前镜像基于重命名后的源码构建，数据库名/用户、包名与 CLI（`hhcortex-account`）均已对齐。