# HHCortex Kubernetes 运行时改造规格

**状态**　按 HHCortex 0.4.5（Python 实现，`src/hhcortex`）与现有 `deploy/k8s` 部署整理，待实现与集群验收。参考文档：上游 Go 版 Kubernetes 运行时改造规格。本文覆盖 Python 平台、运行时适配器、Web 能力展示和部署清单。第 1～8 节描述实现契约，第 9～11 节规定上线流程、验收标准和待处理风险。

> **与参考实现（上游 Go 版）的主要差异**
>
> | 维度 | 上游参考实现（Go） | 本规格（HHCortex Python） |
> |---|---|---|
> | 代码形态 | Go，`internal/runtime`、`internal/kubecontainer` | Python，`src/hhcortex/runtime`、新增 `src/hhcortex/kubecontainer` |
> | 平台入口 | `hhcortex -role api/all` | `agentflow -role all -workspaces /data/workspaces`（`hhcortex.cli.agentflow:main`） |
> | 容器命令 seam | `container_command.go` 命令工厂 | 新增 `runtime/container_command.py`；29 个模块直接拼 `["docker", ...]`，统一经 `resolve_container_argv` 归一 |
> | 适配器可执行文件 | `/app/bin/hhcortex-kubernetes` | `agentflow-kubernetes`（`pyproject.toml [project.scripts]`，调用 `kubectl`） |
> | 部署命名 | ns `hhcortex`、PVC `hhcortex-data`、Service `hhcortex:8080` | ns `hhcortex`、PVC `hhcortex-data`、Service `hhcortex:8080`（NodePort 30091） |
> | 固定节点 | Downward API + RWO hostname 约束 | 现有本地 PV 固定在 `k8s-node02`，Pod/Job 用 `HHCORTEX_KUBE_NODE_NAME`（`spec.nodeName`）选节点 |
> | 镜像仓库 | 私有 overlay 占位 | 阿里云 ACR `crpi-y7ypcn8steiy6w0b.cn-shenzhen.personal.cr.aliyuncs.com/mlike_images/mlike_re`（拉取密钥 `hhcortex-registry`） |
> | 对话隔离开关 | `AGENTFLOW_ISOLATE_CONVERSATIONS` | 不需要：`repo/conversation_sandbox.py::resolve_conversation_sandbox` 空选择已回退 `GENERIC_DOCKER_SANDBOX_ID` |
> | 数据库 | MySQL（`hhcortex-mysql:3306`） | MySQL 8.4 `hhcortex-mysql:3306`（StatefulSet `hhcortex/hhcortex-mysql`） |
> | 普通对话/项目工作区入口 | `internal/runtime/conversation_process.go` | `runtime/conversation_process.py`、`runtime/conversation_sandbox.py`、`repo/conversation_sandbox.py` |

## 1. 改造目标与边界

在没有 Docker daemon、DinD 和宿主机运行时 socket 的集群中（当前 `hhcortex` 命名空间即如此），平台应能执行 SOP、普通对话、项目工作区、交互终端和浏览器操作。已有沙箱资产继续使用 `driver=docker`，Dockerfile 和上下文文件内嵌在资产中（`SandboxProfile.dockerfile`，`migrations/041_native_sandbox_inline_assets.sql` 已落地）。平台通过部署配置选择实际执行后端，用户无需批量修改工作流或重新选择驱动。

| 对象 | 改造后的职责 | 生命周期依据 |
|---|---|---|
| 平台 StatefulSet `hhcortex/hhcortex` | 单副本承载 API、引擎、Runner 连接、工具回调和 `kubectl` | 平台 Pod UID（已注入 `AGENTFLOW_INSTANCE_ID`）标识实例，替换实例时重新检查租约 |
| MySQL StatefulSet `hhcortex/hhcortex-mysql` | 保存业务状态、租约和资产 | 独立 PVC `hhcortex-mysql`，端点 `hhcortex-mysql:3306` |
| 工作区 Pod（`hh-sbx-*`） | 为一个逻辑沙箱提供常驻 `workspace` 容器 | 由适配器创建、查验、复用和回收，`restartPolicy: Never` |
| `browser` 容器 | 与 `workspace` 同 Pod（sidecar），共享网络和工作区 | 随 Pod 创建和销毁，浏览器绑定通过 Pod 注解单独解除 |
| BuildKit Job（`hh-bld-*`） | 仅构建并推送自定义镜像到 ACR | 由镜像标识去重，完成记录（Job 状态）用于缓存判定 |
| 数据 PVC `hhcortex-data`（`/data`） | 保存工作区、会话 HOME、CLI 缓存和附件 | 独立于 Pod，删除 Pod 不删除数据 |

执行粒度是逻辑沙箱。一次 run 可以涉及多个工作区，多次命令也可以共用一个 Pod。工作流重试、取消、租约和工作区代次仍由业务层（`engine/`、`runner/run_sandbox.py`）判断。禁止用 Job 自动重跑业务命令。范围不含平台多副本路由、存储高可用、通用 Docker 命令兼容或远端 Runner 集群化——Runner（`agentflow-runner`）仍按远端 Runner 模型运行，只是本机不再依赖 Docker。

## 2. 入口选择与兼容性

1. **部署配置**（`deploy/k8s/30-platform.yaml` 的 ConfigMap `hhcortex-config`）设置 `AGENTFLOW_CONTAINER_COMMAND: /usr/local/bin/agentflow-kubernetes`，把容器操作交给适配器。未设置时仍使用 `docker`（本机开发、`compose.yaml` 不受影响）。
   - HHCortex 没有上游参考实现的 `AGENTFLOW_LOCAL_SANDBOX`：`driver=docker` 的判定已经存在于 `domain/assets.py::validate_sandbox_assets` 与 `runtime/sandbox_manager.py::create_driver_sandbox`，无需新增“进入镜像路径”的开关。
2. **命令工厂**（新增 `src/hhcortex/runtime/container_command.py`）：
   - `container_backend() -> "docker" | "kubernetes"`：读取 `AGENTFLOW_CONTAINER_COMMAND`，按可执行文件基础名识别后端（`docker`、`docker.exe`、`agentflow-kubernetes`、`agentflow-kubernetes.exe`），未知名称报配置错误，不静默回退。
   - `container_executable() -> str`：配置了命令时返回该绝对路径（必须存在且可执行，否则启动时报错），否则返回 `shutil.which("docker") or "docker"`。
   - `resolve_container_argv(argv: list[str]) -> list[str]`：仅当 `argv[0] == "docker"` 时替换 `argv[0]`，其余原样返回。
   - 该配置仅由运维控制，不能从用户请求、工作区变量或沙箱 profile 选择可执行程序。
3. **改造调用点（必须全部经命令工厂，禁止各调用点自行读环境变量）**：

   | 现有调用点 | 现状 | 改造 |
   |---|---|---|
   | `runtime/sandbox_docker.py::_resolve_docker_executable` | `shutil.which("docker")` | 委派 `resolve_container_argv` |
   | `runtime/sandbox_docker_limits.py::_resolve_docker_executable` | 同上 | 委派 |
   | `runtime/sandbox_docker_orphans.py::_resolve_docker_executable` | 同上 | 委派 |
   | `runtime/process.py:525`（`spawn_argv[0] = shutil.which("docker")`） | 直接改写 argv | 改为 `resolve_container_argv(spawn_argv)`，适配器同样可被 `process.py` 作为 PTY 子进程启动（终端） |
   | `runtime/sandbox_docker.py::docker_available` / `docker_ready` | `which("docker")` / `docker version` | 改为 `container_executable()` + `version` 子命令（见 §4） |
   | `httpapi/server.py::_docker_ready_cached` | `which("docker")` + `docker version` | 改为命令工厂，60s 缓存保留；返回值语义变为“当前容器后端可执行” |
   | `runtime/browser.py::docker_available` | `which("docker")` | 改为命令工厂 |
   | `runner/daemon.py::_docker_lookpath` / `_run_docker` / `cleanup_docker_workspace` | 直接 `which("docker")` | 改为命令工厂；`ps -aq --filter name=^/agentflow-rt-` 适配器需支持 `ps -aq` + `name=` 过滤 |
   | `runtime/conversation_network.py::_docker_json` | `subprocess.run(["docker", ...])` | K8s 模式短路（§7），不调用 |
   | 其余 20+ 处 `["docker", ...]`（`browser_cdp.py`、`browser_devserver.py`、`browser_file.py`、`conversation_sandbox.py`、`conversation_process.py`、`git_workspace_tools.py`、`git_ssh_docker.py`、`materialize.py`、`mcp_call.py`、`cli_version.py`、`sandbox_image_cache.py`、`sandbox_dependency_cache.py`、`workspace_terminal_sandbox.py` 等） | 拼 `["docker", ...]` 后交给 `process.py` 或 `subprocess` | 由 `process.py` / `subprocess` 统一归一；任何直接 `asyncio.create_subprocess_exec("docker", ...)` 的旁路必须删除 |
4. **沙箱管理器校验**（`runtime/sandbox_manager.py::_open`，在 `resolve_sandbox_driver` 之后）：`AGENTFLOW_REQUIRE_CONTAINER_SANDBOX=true` 且 `container_backend() == "kubernetes"` 时：
   - 拒绝非 `docker` driver（`native`/`seatbelt`/`bwrap` 在集群内无法执行），返回具体原因；
   - 拒绝 K8s 路径不支持的 profile 字段：`privileged=true`、`cpu_millicores/memory_mib/storage_mib != 0`、`read_only_root_fs=true`、`network_disabled=true`、`dependency_cache=true`（对应错误文案分别指出字段名）；
   - CPU/内存统一由部署配置提供（§5.1 的 `HHCORTEX_KUBE_*`）；
   - 失败必须返回具体原因，禁止切回平台本机执行或 `LocalSandbox`。
5. **服务端能力**（`httpapi/server.py::bootstrap` 的 `capabilities`）：由 `{"docker": docker}` 扩为 `{"docker": docker, "kubernetes": kubernetes}`。
   - `kubernetes = (container_backend() == "kubernetes") and adapter_ready()`；`docker = (container_backend() == "docker") and adapter_ready()`。即“配置为 K8s”和“当前能够执行”是两个独立判断：配置为 K8s 但适配器 `version` 失败时两者都为 `false`，不伪装成 `docker: true`。
   - `engine/sop_sandbox.py::_runtime_docker_ready` 与 Web 沙箱编辑器据此展示 Kubernetes Pod 与就绪状态；保存资产时保持原 `driver` 枚举（`docker`），不改库存值、不新增迁移。
6. **默认行为（Docker 默认关闭）**：`runtime/container_command.py::container_backend()` 在集群内（`KUBERNETES_SERVICE_HOST` 非空）且未配置 `AGENTFLOW_CONTAINER_COMMAND` / `AGENTFLOW_CONTAINER_BACKEND` 时默认返回 `kubernetes`；`require_container_sandbox()` 未显式配置时对 Kubernetes 后端默认 `true`。即系统部署到集群后默认使用 Kubernetes 运行节点、不依赖 Docker；集群外本地开发仍默认 `docker`。显式设置 `AGENTFLOW_CONTAINER_BACKEND=docker` 或命令 basename 为 `docker` 可在需要时回退本机 Docker，显式 `AGENTFLOW_REQUIRE_CONTAINER_SANDBOX=false` 可关闭严格校验。
7. **界面同步**：`web/app/assets.js` 依据 `capabilities.kubernetes` 将 `docker` 沙箱展示为「Kubernetes Pod」，隐藏 `native` 隔离选项以及 Kubernetes 不支持的字段（只读根文件系统、依赖下载缓存、特权模式、CPU/内存/存储上限），展示平台统一资源说明，保存时把这些字段归零；`web/app/sops.js` 的 LOOP 运行依赖按 `capabilities.kubernetes` 判定 Kubernetes 运行时是否就绪（不再要求 `capabilities.docker`）。`engine/sop_sandbox.py` 的沙箱适用性判断在 Kubernetes 严格模式下跳过含不支持字段的沙箱。

## 3. 从请求到工作区

```mermaid
sequenceDiagram
    participant E as 引擎或会话（engine/、runtime/conversation_process）
    participant R as Runtime（sandbox_manager / sandbox_docker）
    participant A as agentflow-kubernetes
    participant K as Kubernetes（ns hhcortex）
    E->>R: 请求沙箱并传入工作区身份（id、workspace=/data/workspaces/<dir>）
    R->>A: docker inspect 逻辑名称（agentflow-<id>）
    A->>K: 查询 Pod hh-sbx-<id> 并校验归属标签/注解
    alt 存在且满足复用条件
        A-->>R: 返回状态、挂载、镜像和启动时间
    else 确认缺失
        opt 自定义镜像未命中缓存
            R->>A: docker build -t <repo>:<image_id> <context>
            A->>K: 创建或等待 BuildKit Job hh-bld-<id>
            K-->>A: 构建及推送结果
        end
        R->>A: docker create + docker start（或 docker run）
        A->>K: 创建 Pod 并等待 Ready
    else 查询失败或归属不符
        A-->>R: 返回错误并中止
    end
    R->>A: docker exec（或 -it 交互式 exec）
    A->>K: kubectl exec 执行平台写入工作区的启动脚本
    K-->>E: 经适配器和运行时返回输出与结果
```

上图表示决策依赖，各入口可以提前准备镜像。已存在但代次、挂载或镜像不匹配时，交由工作区管理逻辑（`sandbox_docker.DockerSandbox.start(mode)` 的 `DOCKER_START_REUSE/RECREATE/REFRESH_GIT_TOOLS`）决定能否安全重建。**不得将查询超时解释为资源缺失**：适配器 `inspect` 把 apiserver 超时/拒绝（Forbidden、Unauthorized、连接失败）原样作为错误返回，只有 `NotFound` 才返回“不存在”。

| 入口 | 现有模块 | 选择与复用规则 | 结束时检查 |
|---|---|---|---|
| SOP / run | `engine/sop_sandbox.py`、`runner/run_sandbox.py::acquire_task_sandbox`、`sandbox_manager.Manager.acquire_run` | 解析冻结的沙箱配置（`RunnerSandboxSpec`）和工作区；默认 `generic-docker` 可走内置镜像（`AGENTFLOW_ISOLATED_IMAGE`） | 对照 run 租约（`runs` 表租约字段）和工作区代次，避免旧实例删除新工作区 |
| 普通 Main Bot 对话 | `repo/conversation_sandbox.py::resolve_conversation_sandbox`、`runtime/conversation_sandbox.py`、`runtime/conversation_process.py` | 空选择回退 `GENERIC_DOCKER_SANDBOX_ID`，不需要 `AGENTFLOW_ISOLATE_CONVERSATIONS` | 下一轮可从 PVC 读取同会话 HOME（`/data/conversations`、`~/.agentflow`），其他会话不可串用 |
| 项目对话 | `repo/conversation_sandbox.py::conversation_sandbox`、`httpapi/assistant_sandbox.py` | 使用显式工作区配置，按工作区身份查找已有沙箱 | 文件持久化（PVC subPath），重连前重新查验 Pod |
| 工作区终端 | `runtime/workspace_terminal_sandbox.py::docker_terminal_command` | 通过同一命令工厂执行 `exec -it`，沿用工作区环境和独立终端凭据（`_DOCKER_HOST_ENV_KEYS` 白名单改为 `HHCORTEX_KUBE_*` 白名单） | 断开终端只释放对应会话资源，回收前确认无其他使用者（`sandbox_manager.workspace_in_use`） |
| 浏览器 | `runtime/browser.py::ensure_docker_browser` | 识别逻辑名称后缀 `-browser`，定位同一 Pod 内的 `browser` 容器；Pod 预置 sidecar（§7） | 解绑浏览器只清注解，不删除 workspace 容器 |

## 4. 容器命令映射与异常语义

适配器 `hhcortex/kubecontainer/cli.py::main` 只实现平台调用的子集（参考文档命令表 + HHCortex 额外使用的 `tag`、`info`、`context inspect`、`ps -aq`）。资源名由逻辑名称稳定生成：

| 对象 | 命名 | 说明 |
|---|---|---|
| 逻辑名（容器名） | `agentflow-<safe_id(id)>`（`DOCKER_SANDBOX_PREFIX`，`safe_id` 截断 48 字符，总长 ≤57） | 保持与 Docker 驱动一致，Pod 注解 `hhcortex.dev/logical-name` 保存原始逻辑名 |
| 工作区 Pod | `hh-sbx-<safe_id(id)>`（7+48=55 ≤ 63） | `runtime/sandbox_docker.py::docker_container_name` 结果去掉 `agentflow-` 前缀后拼 `hh-sbx-`，确定性生成，禁止手工拼接排查 |
| 构建 Job | `hh-bld-<safe_id(image_id)>`（7+48=55） | `image_id` 取 `sandbox_docker._df_id(dockerfile)`，与 `prepare_dockerfile_build_context` 的 `context_id` 同源 |
| 浏览器 | 不做独立 Pod | 容器名固定 `browser`，同 Pod 内通过 `docker run --name <base>-browser --network container:<base>` 转为注解（§7） |

排查时以标签 `hhcortex.dev/managed-by: hhcortex-runtime`、`hhcortex.dev/role: sandbox|build`、`hhcortex.dev/logical-name` 反查，不手工拼名称。

| 命令（平台视角） | K8s 行为 | 返回或异常 |
|---|---|---|
| `version --format {{.Server.Version}}` | 在目标命名空间列出受管 Pod（`kubectl get pods -l hhcortex.dev/managed-by=hhcortex-runtime -o name`）；成功只输出固定版本串（如 `kubernetes`） | 成功不能证明有创建、exec 或推送权限；Forbidden 时返回非零 |
| `create ...` | 解析参数（镜像、env、workdir、mount、security、profile），生成并提交 Pod | 输出逻辑名。Pod 提交后即可调度，不能假设处于停止状态 |
| `start` / `run -d` | `start` 等 Pod `Ready`（workspace 容器），`run` 合并创建和等待 | 等待上限 180s（`HHCORTEX_KUBE_WAIT_READY_TIMEOUT`），控制命令外层 185s。超时后先查资源状态；`Pending` 且事件含 ImagePullBackOff/Insufficient cpu 时把原因带回报错 |
| `inspect --type container --format ...` / `inspect -f ...` | 从 Pod 状态及注解还原镜像、挂载、运行状态、启动时间、UID；对 `<name>-browser` 读取基础 Pod 的绑定注解与 `browser` 容器状态 | 仅支持平台实际用到的格式串：`{{.Id}}`、`{{.Image}}`、`{{.State.Running}}`、`{{index .Config.Labels "..."}}`、`{{json .NetworkSettings.Networks}}` 等（按实现清单逐条列在 `client.py::FORMAT_SUPPORT`）。权限错误、连接错误原样向上传递 |
| `ps -q` / `ps -aq` + `--filter name=<re>` / `--format ...` | 只列 `hhcortex.dev/managed-by=hhcortex-runtime` 且 `role=sandbox` 的 Pod，按逻辑名正则过滤；`-q` 输出逻辑名（`agentflow-<id>`）而非 Pod 名，保持上层 `sandbox_docker_orphans` / `cleanup_docker_workspace` 的字符串语义 | 不返回非受管 Pod；不返回 Build Job |
| `exec [-i] [-t] [-w dir] [-u user] [-e K=V] <name\|name-browser> <argv...>` | 按逻辑名选择 `workspace` 或 `browser` 容器，写入启动脚本后 `kubectl exec`（§5.3） | stdin/TTY 透传；退出码透传；`-i` 缺失且命令需要 stdin 时报错而不是挂起 |
| `logs [--tail N] <name\|name-browser>` | `kubectl logs -c workspace\|browser`，默认最后 20 行 | 容器未启动时返回空而不是失败 |
| `rm -f <name>` | 主沙箱删除 Pod 并等待消失，最多 45s，`NotFound` 视为成功；`<name>-browser` 只清除绑定注解；兼容名称后缀 `-scripts`（`LEGACY_DOCKER_SCRIPT_SUFFIX`）直接跳过返回成功 | 删除超时返回错误，不吞掉；不删除 PVC |
| `image inspect <image>` | 检查内置可信镜像前缀（`HHCORTEX_KUBE_TRUSTED_IMAGE_PREFIXES`，默认 ACR 平台/浏览器前缀 + 构建仓库）或构建记录（`hh-bld-*` Job 状态） | 未命中返回 `No such image`，供 `ensure_docker_image` 决定是否构建 |
| `pull <image>` | 仅校验 `<image>` 含仓库路径（首段含 `.` 或 `:` 且含 `/`），返回成功并提示由 kubelet 拉取 | 不能据此断言拉取成功；无仓库路径直接报错 |
| `build -t <image> <context_dir>` | 对应 `ensure_docker_image`：把 `<context_dir>`（`prepare_dockerfile_build_context` 产出的 `<workspace>/.agentflow/docker/<context_id>`）映射为 PVC subPath，进入 §6 状态机创建/等待 Job | 失败返回 Job 名与最后 120 行日志；成功即可用 `<repo>:<image_id>` |
| `tag <legacy> <image>` | 无操作成功（兼容 `ensure_docker_image` 的 legacy retag 分支；旧标签不映射） | 成功 |
| `images` / `rmi -f <image>` | 枚举或删除受管构建记录（`hh-bld-*` Job）；`rmi` 限定 `agentflow-img-` 与 `agentflow-tmp-` 前缀（`DOCKER_TEMP_IMAGE_PREFIX`），仓库镜像不删（另行清理 ACR） | 非受管前缀报错 |
| `info --format {{json .DriverStatus}}` | 返回固定 JSON（驱动名 `kubernetes`，资源上限取 `HHCORTEX_KUBE_*`） | 供 `sandbox_docker_limits.read_docker_sandbox_limits` 识别；K8s 路径下该函数在上层已被 §2.4 拦截 |
| `context inspect --format ...` | 返回 `HHCORTEX_KUBE_KUBECONFIG` 或 `in-cluster` | 供 `sandbox_dependency_cache` 识别；依赖缓存开关在 §2.4 已拒绝 |

**归属校验**（新增 `kubecontainer/client.py::verify_owned_pod`）：读取单个工作区时核对 ① `hhcortex.dev/managed-by=hhcortex-runtime`；② `hhcortex.dev/role=sandbox`；③ 注解 `hhcortex.dev/logical-name` 可解析且与请求逻辑名完全一致；④ 注解 `hhcortex.dev/mounts` 为合法 JSON 且全部位于数据根下。任意一项失败均拒绝操作（返回明确错误“资源不属于本平台/逻辑名不匹配”）。列表只查询受管沙箱。**归属检查不能替代业务层的用户授权和代次检查**。

错误分类（`kubecontainer/client.py::classify_error`）：

| kubectl/apis 返回 | 适配器语义 |
|---|---|
| `NotFound` / `No resources found` | 不存在 |
| `AlreadyExists` | 并发创建，转为等待（仅 build/create） |
| `Forbidden` / `Unauthorized` | 权限错误，原样向上，禁止当作缺失 |
| 连接失败 / 超时 / `Unable to connect to the server` | 连接错误，原样向上，禁止当作缺失、禁止回退本机 |

## 5. Pod、挂载与执行凭据

### 5.1 工作区模板

`kubecontainer/pod.py::build_pod_spec` 生成模板；两个容器均以 `/workspace` 为工作目录，用 `sh` 常驻等待 `exec`，捕获 TERM/INT：

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: hh-sbx-<safe_id(id)>
  namespace: hhcortex
  labels:
    hhcortex.dev/managed-by: hhcortex-runtime
    hhcortex.dev/role: sandbox
    hhcortex.dev/logical-name: agentflow-<safe_id(id)>
  annotations:
    hhcortex.dev/logical-name: agentflow-<safe_id(id)>   # 原始逻辑名，归属校验用
    hhcortex.dev/image: <resolved image ref>
    hhcortex.dev/mounts: '[{"source":"/data/workspaces/<ws>","target":"/workspace","readOnly":false}]'
    hhcortex.dev/started-at: "<RFC3339>"
spec:
  restartPolicy: Never
  automountServiceAccountToken: false     # 工作区 Pod 不挂平台 SA 令牌
  enableServiceLinks: false
  terminationGracePeriodSeconds: 15
  nodeSelector:
    kubernetes.io/hostname: <HHCORTEX_KUBE_NODE_NAME>   # 当前为 k8s-node02（本地 RWO PV）
  imagePullSecrets:
    - name: hhcortex-registry
  containers:
    - name: workspace
      image: <resolved image ref>
      workingDir: /workspace
      command: ["sh", "-c", "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done"]
      env:                                 # 来自 profile.environment + 平台注入，仅白名单
        - name: HOME
          value: /workspace
      securityContext:
        runAsUser: 0
        runAsGroup: 0
        allowPrivilegeEscalation: false
        capabilities: { drop: ["ALL"] }
        seccompProfile: { type: RuntimeDefault }
      resources:
        requests: { cpu: 250m, memory: 256Mi }
        limits:   { cpu: "2",  memory: 4Gi }
      volumeMounts:
        - name: workspace
          mountPath: /workspace
          subPath: workspaces/<ws>
        - name: tmp
          mountPath: /tmp
    - name: browser                          # 仅当 AGENTFLOW_BROWSER_IMAGE 非空且 AGENTFLOW_BROWSER != off
      image: <AGENTFLOW_BROWSER_IMAGE>
      workingDir: /workspace
      env:
        - name: AGENTFLOW_BROWSER_OUTPUT
          value: /workspace/.agentflow/browser
        - name: AGENTFLOW_BROWSER_SCALE
          value: "<browser_device_scale()>"
      securityContext:
        runAsUser: 0
        runAsGroup: 0
        allowPrivilegeEscalation: false
        capabilities: { drop: ["ALL"] }
        seccompProfile: { type: RuntimeDefault }
      resources:
        requests: { cpu: 100m, memory: 256Mi }
        limits:   { cpu: "1",  memory: 2Gi }
      volumeMounts:
        - name: workspace
          mountPath: /workspace
          subPath: workspaces/<ws>
        - name: tmp
          mountPath: /tmp
        - name: dshm
          mountPath: /dev/shm
  volumes:
    - name: workspace
      persistentVolumeClaim: { claimName: hhcortex-data }
    - name: tmp
      emptyDir: { sizeLimit: 1Gi }
    - name: dshm
      emptyDir: { medium: Memory, sizeLimit: 512Mi }
```

- 自定义镜像需支持 UID/GID 0、`sh`、`sleep` 和启动脚本所需的基础工具。两个容器均禁止提权、丢弃全部 capabilities、使用 `RuntimeDefault` seccomp（与现有 `deploy/k8s/30-platform.yaml` 的平台容器一致再加 `runAsUser: 0`）。
- 资源默认值可由部署配置覆盖（四项均用 `HHCORTEX_KUBE_` 前缀，见附录 B）：`HHCORTEX_KUBE_CPU_REQUEST`、`CPU_LIMIT`、`MEMORY_REQUEST`、`MEMORY_LIMIT`；浏览器对应 `HHCORTEX_KUBE_BROWSER_*`。启用浏览器后按两个容器合计评估调度容量（250m+100m、256Mi+256Mi 起步）。
- 默认禁止注入 `serviceAccountName`、`hostPath`、`hostNetwork`、`hostPID`、`privileged`。适配器只按固定模板生成 Pod，**不接受**来自调用方的任意 securityContext 字段。

### 5.2 数据边界

1. 平台把 `hhcortex-data` 挂到 `/data`（`30-platform.yaml` 现有 `volumeMounts.data.mountPath: /data`，工作区根为 `-workspaces /data/workspaces`）。适配器要求 `HHCORTEX_KUBE_DATA_ROOT`（默认 `/data`）、`HHCORTEX_KUBE_DATA_PVC`（默认 `hhcortex-data`）、`HHCORTEX_KUBE_NAMESPACE` 均非空且为绝对路径。
2. **挂载源必须是数据根下的绝对子路径**：拒绝根本身（`/data`）、越界路径（`/etc`、`/var/run/docker.sock`、相对路径）、任何 `..` 段、以及 `realpath` 解析后逃逸数据根的符号链接。拒绝重复挂载目标路径。平台侧 `/data/workspaces/<ws>` 转为 PVC 相对 `subPath: workspaces/<ws>`，保留目标路径（`/workspace`）和只读标志，容器内访问 `/workspace`。
3. 运行时负责选择属于当前工作区的源路径（`sandbox_manager.Manager.run_workspace` / `_open` 传入的 `workspace`）。根目录校验本身无法区分同一 PVC 内的两个租户，因此适配器还校验：Pod 的 `hhcortex.dev/logical-name` 与请求一致、工作区目录名与逻辑名后缀一致（`workspaces/<ws>` 中 `<ws>` 必须等于 `safe_id(id)` 或该沙箱的 `dir_name`）。浏览器 sidecar 仅挂当前工作区（同一 subPath）及自己的临时卷，输出到 `/workspace/.agentflow/browser`。
4. Git 认证使用 HTTPS 或 SSH（`runtime/git_credentials_helper.py`、`git_ssh_docker.py`、`git_workspace_tools.py`）。旧 Pod 缺少更新后的只读 Git 工具（`/workspace/.agentflow/runtime/tools`）时，走 `DOCKER_START_REFRESH_GIT_TOOLS`：等任务和终端结束后回收重建 Pod，保留 PVC。镜像更新或浏览器开关变更同理（`DockerSandbox.recreate`）。

### 5.3 单次 exec

新增 `kubecontainer/exec.py::run_exec`。流程：

1. 解析 `exec` 参数（`-i`、`-t`、`-w`、`-u`、`-e`、容器名、`argv`）；`-u` 仅允许 `0`/`root`（K8s 侧固定 `runAsUser: 0`），其他值报错。先确认 Pod 归属（§4）和容器名（`workspace`/`browser`）。
2. 平台侧工作区目录 = `<HHCORTEX_KUBE_DATA_ROOT>/workspaces/<ws>`（与 Pod 内 `/workspace` 是同一 PVC subPath）。用 `os.open` 的 `O_CREAT|O_EXCL|O_NOFOLLOW` 在工作区 `.agentflow/runtime/kubernetes-exec/` 下创建随机名脚本（`secrets.token_hex(16).sh`），目录模式 `0700`、文件 `0600`，并用 `os.path.realpath` 限制在目录内（对应参考文档的 `os.OpenRoot`）。
3. 校验环境变量名（拒绝空、`=`、NUL；`-e K=V` 的 K 只允许 `[A-Za-z_][A-Za-z0-9_]*`）；先 `export`（值用 `shlex.quote`），再 `cd <workdir>`（`shlex.quote`），最后 `exec <argv...>`（每个参数 `shlex.quote`）。脚本第一行先 `rm -f "$0"` 再执行；平台在命令结束（含异常）后再次尽力删除脚本。
4. `kubectl` 参数只包含：`exec -n <ns> [-i] [-t] <pod> -c <workspace|browser> -- sh <脚本在 Pod 内的绝对路径>`。**环境变量、凭据、模型 key、Git token 不进入 kubectl argv**，只写入脚本文件；脚本仅存活于受信工作区且执行前自删。
5. PTY：`-t` 时由 `process.py` 以伪终端方式启动适配器子进程（`workspace_terminal_sandbox.py::docker_terminal_command` 生成的 `["docker","exec","-it",...]` 经命令工厂替换），适配器把 `-it` 透传给 `kubectl exec -it`。控制环境只按白名单传递：`KUBECONFIG`/`HHCORTEX_KUBE_*`/`HOME`（替代现有 `_DOCKER_HOST_ENV_KEYS`），模型与 Git 凭据单独经脚本绑定；禁止将凭据写入 Pod 注解、命令 URL 或诊断输出。
6. 已知残余风险：同 UID 的共享工作区进程仍可能在脚本执行前读到文件，平台异常退出也可能留下脚本文件（启动脚本会自删，平台结束后再扫一次）。需按可信工作区管理，并在 P0 项验收（§11）。

## 6. 镜像构建与缓存状态机

内置隔离镜像由 `AGENTFLOW_ISOLATED_IMAGE` 提供（`sandbox_docker.isolated_runtime_image_env`），K8s 部署下必须设置为 ACR 镜像引用（如 `crpi-.../mlike_images/mlike_re:hhcortex-runtime-0.4.5`），并出现在 `HHCORTEX_KUBE_TRUSTED_IMAGE_PREFIXES` 中；`image inspect` 对可信前缀直接成功，不访问仓库。自定义资产由 `prepare_dockerfile_build_context` 生成构建上下文（`<workspace>/.agentflow/docker/<context_id>`），`ensure_docker_image` 调 `docker build -t <image> <context_dir>`；适配器把 `<image>` 映射为 `HHCORTEX_KUBE_BUILD_REPOSITORY:<image_id>`（默认仓库 `crpi-.../mlike_images/mlike_re-sbx`，`image_id` 即 `<context_id>`），由 BuildKit Job 读取 PVC 上的构建上下文并推送。

Job 模板（`kubecontainer/build.py::build_job_spec`）：

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: hh-bld-<safe_id(image_id)>
  namespace: hhcortex
  labels:
    hhcortex.dev/managed-by: hhcortex-runtime
    hhcortex.dev/role: build
    hhcortex.dev/logical-name: <image_id>
spec:
  backoffLimit: 0
  activeDeadlineSeconds: 2400
  template:
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      nodeSelector:
        kubernetes.io/hostname: <HHCORTEX_KUBE_NODE_NAME>
      imagePullSecrets:
        - name: hhcortex-registry
      containers:
        - name: buildkit
          image: <HHCORTEX_KUBE_BUILDKIT_IMAGE>   # docker.m.daocloud.io/moby/buildkit:v0.20.2
          command: ["buildctl-daemonless.sh"]
          args:
            - build
            - --frontend dockerfile.v0
            - --local context=/context
            - --local dockerfile=/context
            - --output type=image,name=<HHCORTEX_KUBE_BUILD_REPOSITORY>:<image_id>,push=true
          securityContext:
            privileged: true
          resources:
            requests: { cpu: 500m, memory: 1Gi }
            limits:   { cpu: "3",  memory: 3Gi }
          volumeMounts:
            - name: data
              mountPath: /context
              readOnly: true
              subPath: workspaces/<ws>/.agentflow/docker/<context_id>
            - name: data
              mountPath: /var/lib/buildkit
              subPath: buildkit-cache/<context_id>
            - name: registry
              mountPath: /root/.docker
              readOnly: true
      volumes:
        - name: data
          persistentVolumeClaim: { claimName: hhcortex-data }
        - name: registry
          secret:
            secretName: <HHCORTEX_KUBE_REGISTRY_SECRET>   # hhcortex-registry-push
            items: [{ key: .dockerconfigjson, path: config.json }]
```

| 查询结果（`Job` 状态 / 记录） | 本次请求的动作 |
|---|---|
| 已成功（`status.succeeded >= 1`，且记录中仓库引用与当前标识一致） | 复用记录，不重复构建。仓库若已清理该标签，需使缓存失效（删除记录 Job）后重建 |
| 正在构建（`status.active >= 1` 且未失败） | 等待同一个 Job，不再创建；轮询周期 2s，总等待不超过 `activeDeadlineSeconds` |
| 已失败（`status.failed >= 1` 或超过 deadline） | 等待删除旧 Job（`propagationPolicy=Background`），再创建新 Job |
| NotFound | 创建 Job；并发创建返回 `AlreadyExists` 时转为等待 |
| 其他查询错误（Forbidden/连接失败/解析失败） | 立即返回，禁止推断为首次构建 |

- 失败时尝试读取 `kubectl logs job/hh-bld-<id> --tail=120 -c buildkit` 附带在错误中，并返回 Job 名；成功后工作区使用仓库引用 `<repo>:<image_id>`。
- 创建者上下文取消时，适配器尝试异步删除该 Job（仅在本次创建成功时），其他等待者可能同时受到影响，与参考文档一致。
- 构建容器使用特权模式（`privileged: true`）。**只有可信代码和受控操作员可使用此部署方式**（对齐 §11 P0：无法保证时禁用自定义构建入口，`AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD=true` 时 `build` 直接返回“自定义镜像构建已禁用”，并验证无法绕过）。
- 推送认证通过 `HHCORTEX_KUBE_REGISTRY_SECRET` 挂载到 `/root/.docker/config.json`；工作区 Pod 拉取凭据用 `HHCORTEX_KUBE_IMAGE_PULL_SECRETS`（`hhcortex-registry`）。生产建议拆分为推送（写）与只读拉取两份凭据，基础阶段可两处共用 `hhcortex-registry`。
- 部署侧已有的一次性工具 Job `deploy/k8s/41-build-image-job.yaml`（在 ns `hhcortex`、用 `hhcortex-data` 构建平台镜像）是**上线工具**，不是运行时构建 Job；运行时 Job 一律在 ns `hhcortex`、用 `hhcortex-data`、带 `hhcortex.dev/role=build` 标签。

## 7. 浏览器与平台回调

- 平台配置 `AGENTFLOW_BROWSER_IMAGE` 后（K8s 下必须显式配置，如 `crpi-.../mlike_images/mlike_re-browser:0.4.5`——集群内不能走 `browser_image_name()` 的本地 `docker build` 分支），创建 Pod 时预置 `browser` sidecar。设置 `AGENTFLOW_BROWSER=off` 可关闭。开关或镜像变更需重建已有 Pod 才能改变容器组成（`DockerSandbox.recreate`）。
- 兼容请求 `--network container:<base>`：仅允许名称为 `<base>-browser` 且镜像与 `AGENTFLOW_BROWSER_IMAGE` 相符（`browser.py::ensure_docker_browser` 的 `docker run -d --name <base>-browser --network container:<base> ...`）。适配器不在 K8s 中创建容器，而是给基础 Pod 写绑定注解 `hhcortex.dev/browser-binding=<run_id>`（run_id 来自 `BROWSER_RUN_LABEL` 参数，对应 `<run_id>`）；`docker rm -f <base>-browser` 只清除该注解；`docker exec <base>-browser ...`（`wait_docker_browser_ready` 的 `node -e probe`）路由到同 Pod `browser` 容器。若 Pod 模板未含 `browser` 容器（`AGENTFLOW_BROWSER_IMAGE` 未配或为 off），返回明确错误“工作区 Pod 未启用浏览器 sidecar，需重建 Pod”。
- 浏览器与开发服务器通过 Pod 内 `localhost` 通信，CDP relay（`runtime/browser_cdp.py`）通过容器 `exec` 连接（`kubectl exec -c browser`）。
- 跨 Pod 调用不能使用 workspace 的 localhost 指代平台。清单（`30-platform.yaml`）通过 `status.podIP` 注入 `AGENTFLOW_CONVERSATION_RELAY_HOST`，ConfigMap 设置 `AGENTFLOW_CONVERSATION_DOCKER_NETWORK: kubernetes`；`runtime/conversation_network.py::conversation_docker_access` 在 `network == "kubernetes"` 且 `host` 为合法 IP（由 `status.podIP` 注入）时直接返回 `(host, "kubernetes", None)`，不执行 `docker inspect`/`docker ps`。`AGENTFLOW_REQUIRE_CONTAINER_SANDBOX=true` 时若两者缺失必须报错，不得回退 `host.docker.internal`。
- 工具回调使用带会话令牌的 `/internal/agent-tools/{token}/mcp`（`httpapi/agent_tool_native.py:85` 已实现；`inflight.py` 仅暴露该前缀），日志需隐藏令牌（`redact` 钩子）。
- 平台 MCP 地址使用 Service 地址 `http://hhcortex:8080`（ConfigMap `AGENTFLOW_PLATFORM_MCP_URL` 已配置）。验收时分别验证 Service DNS 和到平台 Pod 的回调连通性。平台替换会改变 Pod IP，已有连接和回调需要重新建立。

## 8. 调度、权限与可用性

基础清单用 Downward API 注入：命名空间（`metadata.namespace` → `HHCORTEX_KUBE_NAMESPACE`）、节点名（`spec.nodeName` → `HHCORTEX_KUBE_NODE_NAME`）、Pod IP（`status.podIP` → `AGENTFLOW_CONVERSATION_RELAY_HOST`）；实例 UID 已有 `AGENTFLOW_INSTANCE_ID`。现有 `10-storage.yaml` 的 PV 为本地 RWO（`/var/lib/hhcortex/data`、`nodeAffinity: k8s-node02`），所以工作区 Pod 和构建 Job 用 `kubernetes.io/hostname: <HHCORTEX_KUBE_NODE_NAME>` 选择平台所在节点；部署前确认 `spec.nodeName` 与 PV 的 `nodeAffinity` 标签值一致（当前均为 `k8s-node02`）。MySQL 使用独立卷 `hhcortex-mysql`。节点故障时需要恢复节点或从备份恢复。将来采用 RWX（如 NFS/CSI）后可去掉 `nodeSelector`、改设 `HHCORTEX_KUBE_NODE_NAME=""`，再验证跨节点读写和权限。

**RBAC**（新增 `deploy/k8s/50-runtime-rbac.yaml`；对齐参考文档 `access.yaml`）：

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: hhcortex-platform
  namespace: hhcortex
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: hhcortex-runtime
  namespace: hhcortex
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "watch", "create", "delete", "patch"]
  - apiGroups: [""]
    resources: ["pods/exec"]
    verbs: ["get", "create"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  - apiGroups: ["batch"]
    resources: ["jobs"]
    verbs: ["get", "list", "watch", "create", "delete"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: hhcortex-platform-runtime
  namespace: hhcortex
subjects:
  - kind: ServiceAccount
    name: hhcortex-platform
    namespace: hhcortex
roleRef:
  kind: Role
  name: hhcortex-runtime
  apiGroup: rbac.authorization.k8s.io
```

没有直接读取 `Secret` 的权限。**创建 Pod 仍具备间接挂载命名空间资源的能力**（可从 `hhcortex-secrets` 挂环境变量），而当前 `hhcortex-secrets` 与运行负载同处 `hhcortex` 命名空间。缓解要求（P0）：① 运行时命名空间尽量与平台密钥分离（若迁移到独立命名空间 `hhcortex-runtime`，需将 `hhcortex-data` 也建在该命名空间；MVP 阶段可接受同命名空间，但必须加 ②）；② 用准入策略（ValidatingAdmissionPolicy / Kyverno）限制 ServiceAccount `hhcortex-platform` 只能创建带 `hhcortex.dev/managed-by=hhcortex-runtime` 标签、且模板不含 `secretKeyRef` 的 Pod/Job；③ 验收 K09 检查伪造 Pod 请求被拒绝。

**平台 StatefulSet 改动**（`deploy/k8s/30-platform.yaml`）：加 `serviceAccountName: hhcortex-platform`、`automountServiceAccountToken: true`（平台需要 token 调 apiserver）；ConfigMap 增加 `AGENTFLOW_CONTAINER_COMMAND`、`AGENTFLOW_REQUIRE_CONTAINER_SANDBOX: "true"`、`AGENTFLOW_CONVERSATION_DOCKER_NETWORK: kubernetes`、`AGENTFLOW_ISOLATED_IMAGE`、`AGENTFLOW_BROWSER_IMAGE`、`HHCORTEX_KUBE_*`；`env` 增加 Downward API 三项。镜像 `Dockerfile` 增加 `kubectl`（与集群 v1.32.13 对齐的 1.32.x 静态二进制，放入 `/usr/local/bin/kubectl`），控制台脚本 `agentflow-kubernetes` 由 `pip install -e .` 自动安装到 `/usr/local/bin/`。

| 场景 | 平台行为 | 运维判断 |
|---|---|---|
| 启动或存活检查 | `/api/health`（现有，返回 `{"pid","role","status":"ok"}`） | 进程存活与依赖可用分开判断 |
| 接流量检查 | `/api/health?ready=1`（现有探针路径，现状 `Server.ready` 只查数据库 1.0s）：改为先检查排空状态（`AGENTFLOW_DRAIN_TIMEOUT=120s`），再用 2s 上下文检查数据库，再按当前后端检查容器命令：`agentflow-kubernetes version`（2s 上下文，docker 模式为 `docker version`） | 成功 200，依赖不可用或执行端异常 503。`bootstrap.capabilities` 的 `docker`/`kubernetes` 布尔值与之一致。另做真实创建和 `exec` 冒烟（K02） |
| 平台终止 | 应用排空 120s（现有 `AGENTFLOW_DRAIN_TIMEOUT`），Pod 宽限 150s（现有 `terminationGracePeriodSeconds: 150`） | 观察就绪摘流、租约与未完成任务，避免双写 |
| 平台重建 | 独立任务 Pod 和 PVC 可继续存在 | 重新核对业务归属和代次。Pod 存活不能证明上次 exec 已成功或终端可恢复 |

## 9. 发布、升级与回退

1. **冻结与备份**　记录当前平台镜像（`hhcortex-0.4.5-20261229-r6` digest）、`hhcortex-config`、`hhcortex-secrets` 版本、MySQL 版本（8.4.13）、在运行的沙箱（`kubectl -n hhcortex get pods -l hhcortex.dev/managed-by=hhcortex-runtime`；首次上线时无）。备份：`mysqldump` 导出 `hhcortex` 库 + 在 node02 打包 `/var/lib/hhcortex/data` 与 `/var/lib/hhcortex/mysql`，验证可恢复。本改造**不新增表/列**，无新迁移脚本（若后续需要记录实例元数据，下一个可用序号为 057，注意现有 056 有两个同名序号文件需先统一）。
2. **准备镜像**　① 平台镜像：`deploy/k8s/Dockerfile` 增加 kubectl 与新的 `src/hhcortex` 代码，用现有 `41-build-image-job.yaml`（改 tag）或本机 BuildKit 构建并推 ACR；② 隔离运行时镜像（含 `sh`/`sleep`/基础工具与只读 Git 工具），推 ACR 并预热到 `k8s-node02`（`crictl pull` 或先起一个测试 Pod）；③ 浏览器镜像：从 `src/hhcortex/runtime/browser_assets` 构建（`BROWSER_ASSET_NAMES`、`AGENTFLOW_BROWSER_NPM_REGISTRY`），推 ACR 为 `mlike_re-browser:<tag>`；④ 在 ACR 创建构建仓库 `mlike_re-sbx` 并生成推送凭据 `hhcortex-registry-push`（或复用 `hhcortex-registry`）；⑤ 确认平台镜像内 `kubectl version --client` 与集群 v1.32.13 兼容。
3. **准备基础资源**　`kubectl apply -f deploy/k8s/50-runtime-rbac.yaml`；创建 Secret `hhcortex-registry-push`；在 `hhcortex-config` 写入附录 B 的配置；确认 `AGENTFLOW_ISOLATED_IMAGE`、`AGENTFLOW_BROWSER_IMAGE` 为 ACR 引用；确认 PV/PVC 回收策略仍为 `Retain`（`10-storage.yaml` 已设置）。
4. **部署与初始化**　`kubectl apply -f deploy/k8s/30-platform.yaml` 后 `rollout status statefulset/hhcortex`；等待就绪并核对 `/api/bootstrap` 返回 `capabilities.kubernetes=true`。检查 `kubectl -n hhcortex auth can-i create pods --as=system:serviceaccount:hhcortex:hhcortex-platform` 为 `yes` 且 `get secrets` 为 `no`。
5. **接入流量**　保持 `AGENTFLOW_ALLOW_SIGNUP=false`、`AGENTFLOW_AUTH_REQUIRED=true`；HTTPS 环境打开 `AGENTFLOW_SECURE_COOKIES`（当前 NodePort 明文阶段保持 `false`）；验证 SSE、WebSocket 和长请求超时（NodePort 直连，无 Ingress 超时；若加 Ingress 需单独确认）。通过第 10 节验收后开放业务流量。
6. **回退触发**　持续无法就绪、工作区串用、凭据暴露、重复执行或持久化校验失败时停止新任务并摘流（缩容或改 `readiness`）。记录 Pod、Job、租约和代次；隔离受影响资源（给平台 Pod 打 `hhcortex.dev/quarantine=true` 并暂停新任务），凭据暴露时轮换 `hhcortex-secrets` 与 ACR 凭据。
7. **回退执行**　排空并停止新版本写入；在 `hhcortex-config` 删除 `AGENTFLOW_CONTAINER_COMMAND`、`AGENTFLOW_REQUIRE_CONTAINER_SANDBOX` 并恢复上一版镜像 digest（回退到 Docker 驱动在本集群不可用，因此实际回退目标是“关闭 K8s 运行时、停止新任务”，而不是切回本机 Docker）；清理运行资源：`kubectl -n hhcortex delete pods,jobs -l hhcortex.dev/managed-by=hhcortex-runtime`（数据在 PVC 上，不删 PVC）。若迁移不兼容，在隔离环境恢复同一备份点的数据库和文件，核对切换后新增数据，再切回。禁止双版本同时写库或批量删除 PVC。重新验证登录、已有工作区、单次执行和取消后恢复流量。

## 10. 验收矩阵

每项记录版本、测试环境、业务 ID、Pod 名/UID 或 Job 名、预期与实际结果。仅保存脱敏证据。以下为执行计划，**未标记为已通过**。

| 编号 | 操作 | 通过标准 |
|---|---|---|
| K01 | 分别用未配置命令（本机 docker 环境）和 `AGENTFLOW_CONTAINER_COMMAND=agentflow-kubernetes` 打开同一沙箱 | 后端展示正确（`capabilities.docker`/`kubernetes`），资产仍为 `docker`；非 docker driver 和特权/配额字段在 `AGENTFLOW_REQUIRE_CONTAINER_SANDBOX=true` 下被拒绝 |
| K02 | 用内置镜像（`AGENTFLOW_ISOLATED_IMAGE`）运行 SOP，再执行第二条命令 | 无构建 Job，符合复用条件时 Pod UID 一致，退出码和输出正确 |
| K03 | 并发提交相同自定义 Dockerfile，再修改内容重试 | 相同 `<context_id>` 共用一个 `hh-bld-*` Job，内容变化使用新标识，工作区可拉取 `<repo>:<image_id>` 产物 |
| K04 | 构造失败构建并再次请求，另测取消 | 失败可定位（Job 名 + 120 行日志），后续请求重建，取消后核对 Job 和并发等待者结果 |
| K05 | 普通对话写 HOME 标记（`/root` 或 `/workspace` 映射），跨轮读取并切换会话 | 同会话可见，其他会话不可见，CLI 在任务 Pod（`hh-sbx-*`）内执行 |
| K06 | 工作区写文件，开 TTY（`docker exec -it` 经适配器）修改，删除工作区 Pod 后重建 | 终端操作同一目录（`/workspace`），新 Pod UID 不同，持久文件保留（同一 PVC subPath），临时卷（`/tmp`）内容消失 |
| K07 | 启动开发服务器并用浏览器访问（同 Pod `localhost`），随后解绑 | 同 Pod 访问成功，产物在 `/workspace/.agentflow/browser` 可见，解绑只清 `hhcortex.dev/browser-binding` 不删除主容器。关闭浏览器（`AGENTFLOW_BROWSER=off`）后新 Pod 无边车 |
| K08 | 从任务发起带 stdin 的工具回调（`/internal/agent-tools/{token}/mcp`），另用错误令牌；另验证 `AGENTFLOW_CONVERSATION_RELAY_HOST=status.podIP` 下工作区可回调平台 | 有效请求收到预期返回，错误令牌无法执行工具；`kubectl logs` 中不出现令牌 |
| K09 | 用假凭据执行命令，检查 Pod spec、apiserver 审计参数、启动脚本目录 | 假凭据未出现在 kubectl argv、Pod 注解、事件中；脚本已清理；Pod 无 `serviceAccountToken` 挂载；根挂载 `/data` 和越界链接被拒；伪造 `hhcortex-secrets` 挂载的 Pod 创建请求被准入策略拒绝 |
| K10 | 模拟 API 拒绝（无权限 SA）、归属不符（篡改标签/注解）、拉取失败（错误镜像 tag）、Ready 超时（不存在节点/超小配额） | 错误可区分（Forbidden/归属不符/ImagePullBackOff/超时），无误删、重复创建或本机回退 |
| K11 | 在任务期间排空并替换平台（删 Pod 触发 StatefulSet 重建），模拟数据库中断 | `/api/health?ready=1` 返回 503，`/api/health` 独立返回 200；恢复后核对租约，无重复业务副作用；旧 Pod 留下的 `hh-sbx-*` 未被误删 |
| K12 | 在隔离环境演练升级和回退（删除 `AGENTFLOW_CONTAINER_COMMAND`、清理运行资源、恢复镜像） | 原始资产、会话文件和数据库记录可读，回退后可完成新任务（本机 Docker 或重新开启 K8s 路径） |

从仓库根目录执行以下检查（Python 侧，不接触真实集群）：

```sh
pytest tests/test_kubecontainer -q
pytest tests/test_runtime_container_command.py tests/test_runtime_sandbox_docker.py \
       tests/test_runtime_sandbox_limits_cache.py tests/test_runtime_sandbox_orphans.py \
       tests/test_runtime_sandbox_cases.py -q
```

第二组仅在配置好 `hhcortex-data` PVC、ACR 仓库、回调网络和 RBAC 的集群环境执行（会实际创建集群资源）：

```sh
HHCORTEX_TEST_KUBERNETES=1 pytest tests/test_runtime_kubernetes_live.py -v -q --timeout=3600 \
  -k 'conversation_isolation or custom_image_relay_and_persistence'
```

检查输出是否有 SKIP。单元测试（`tests/test_kubecontainer/`：模板生成、命名、归属校验、exec 脚本引用、状态机）只能覆盖部分矩阵；滚动替换、故障注入、凭据检查及备份恢复需要独立证据。

## 11. 上线前待确认项

| 优先级 | 责任方 | 决策与完成条件 |
|---|---|---|
| P0 | 平台与安全 | 明确可提交 Dockerfile 和使用特权构建的主体。当前平台允许任意项目成员编辑含 `dockerfile` 的沙箱配置，K8s 下这会直接触发特权 BuildKit Job。无法保证可信来源时设置 `AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD=true` 禁用自定义构建入口，并验证无法绕过 |
| P0 | 运维 | 明确存储故障恢复时间和可接受的数据损失（本地 PV 固定在 `k8s-node02`，节点故障即不可用），记录实际恢复演练结果；准备 `hhcortex-registry-push` 推送凭据并确认 ACR 仓库 `mlike_re-sbx` 权限 |
| P0 | 运行时 | 验证平台异常退出期间的租约接管、旧回调失效（`status.podIP` 变更）、遗留 exec 脚本和工作区代次保护。不得仅凭 Pod Running 自动重放命令 |
| P0 | 安全 | 解决 §8 的“Pod 创建可间接挂载 `hhcortex-secrets`”问题：迁移运行时到独立命名空间（含独立 PVC）或落地准入策略限制 `hhcortex-platform` 可创建的 Pod/Job 模板 |
| P1 | 构建与运维 | 统一 `hh-bld-*` Job 记录与 ACR 标签保留策略，验证“记录存在但镜像已删除”时的缓存失效恢复流程；确认平台镜像与三个沙箱镜像（隔离/浏览器/自定义）预热到 `k8s-node02` |
| P1 | 平台 | `workspace_terminal_sandbox.py`、`browser_cdp.py`、`git_workspace_tools.py` 等 20+ 处直接 `["docker", ...]` 调用点全部经命令工厂；多副本前解决 Runner 连接、工具会话及回调路由，完成跨实例验证前维持单副本 |

## 附录 A　实现切片（新增/修改文件清单）

**新增**

| 文件 | 职责 |
|---|---|
| `src/hhcortex/runtime/container_command.py` | `container_backend()`、`container_executable()`、`resolve_container_argv()`、`container_ready()` |
| `src/hhcortex/kubecontainer/__init__.py` | 包入口 |
| `src/hhcortex/kubecontainer/cli.py` | `main(argv)`：`version/create/start/run/inspect/ps/exec/logs/rm/image/pull/build/images/rmi/tag/info/context inspect` 分发；stdin/stdout/TTY 透传；退出码透传 |
| `src/hhcortex/kubecontainer/client.py` | `kubectl(args, timeout)` 子进程封装、`classify_error`、`verify_owned_pod`、`FORMAT_SUPPORT`（支持的 `--format` 模板白名单） |
| `src/hhcortex/kubecontainer/names.py` | `logical_name()`、`pod_name()`、`job_name()`、`context_subpath()`、标签/注解键常量 |
| `src/hhcortex/kubecontainer/pod.py` | `build_pod_spec()`（固定模板，不接受调用方 securityContext）、资源默认值读取、镜像引用解析、浏览器 sidecar 条件 |
| `src/hhcortex/kubecontainer/exec.py` | `run_exec()`：归属校验→脚本落盘（O_EXCL/0700/0600）→`kubectl exec`→清理 |
| `src/hhcortex/kubecontainer/build.py` | `run_build()`：上下文 subPath 映射、Job 模板、状态机（2s 轮询、120 行日志、取消清理）、缓存记录查询 |
| `src/hhcortex/kubecontainer/inspect.py` | 从 Pod 状态/注解还原 `DockerWorkspaceInspection` 字段（image、mounts、running、startedAt、id） |
| `src/hhcortex/kubecontainer/settings.py` | `HHCORTEX_KUBE_*` 环境变量解析与校验（namespace/PVC/data root/node name 必填） |
| `deploy/k8s/50-runtime-rbac.yaml` | ServiceAccount `hhcortex-platform`、Role `hhcortex-runtime`、RoleBinding |
| `tests/test_kubecontainer/`、`tests/test_runtime_container_command.py`、`tests/test_runtime_kubernetes_live.py` | 单元测试与 `HHCORTEX_TEST_KUBERNETES=1` 门控的实测 |

**修改**

| 文件 | 改动 |
|---|---|
| `pyproject.toml` | `[project.scripts]` 增加 `agentflow-kubernetes = "hhcortex.kubecontainer.cli:main"` |
| `deploy/k8s/Dockerfile` | 安装 `kubectl` 1.32.x 静态二进制到 `/usr/local/bin/kubectl` |
| `deploy/k8s/30-platform.yaml` | `serviceAccountName`、`automountServiceAccountToken: true`、ConfigMap 新配置、Downward API 三项 env、探针路径不变 |
| `runtime/sandbox_docker.py` | `_resolve_docker_executable`、`docker_available`、`docker_ready` 委派命令工厂；`ensure_docker_image` 的 `build`/`tag` 路径经适配器（无需改调用形态） |
| `runtime/sandbox_docker_limits.py` / `sandbox_docker_orphans.py` | `_resolve_docker_executable` 委派 |
| `runtime/process.py` | `spawn_argv[0]` 改用 `resolve_container_argv` |
| `runtime/sandbox_manager.py` | `_open` 中增加 K8s 路径 profile 校验（privileged/limits/read_only_root_fs/network_disabled/dependency_cache/non-docker） |
| `runtime/workspace_terminal_sandbox.py` | `docker_terminal_command` 经命令工厂；控制环境白名单从 `_DOCKER_HOST_ENV_KEYS` 扩展 `HHCORTEX_KUBE_*` |
| `runtime/conversation_network.py` | `conversation_docker_access` 在 `network == "kubernetes"` 时短路返回注入的 `host`，不调用 `_docker_json` |
| `runtime/browser.py` | `docker_available` 经命令工厂；`ensure_docker_browser` 对 sidecar 的 inspect/run/rm/exec 语义由适配器承接；K8s 后端拒绝无 `AGENTFLOW_BROWSER_IMAGE` 的本地构建分支 |
| `httpapi/server.py` | `_docker_ready_cached` 经命令工厂并改名为容器后端就绪；`ready` 增加排空状态 + 2s 数据库检查 + 2s 适配器检查；`bootstrap.capabilities` 增加 `kubernetes` |
| `engine/sop_sandbox.py` | `_runtime_docker_ready` 读取容器后端就绪结果（含 `kubernetes`） |
| `runner/daemon.py` | `_docker_lookpath`/`_run_docker`/`cleanup_docker_workspace` 经命令工厂，`ps -aq --filter name=^/agentflow-rt-` 由适配器支持 |
| `docs/deployment.md`、`deploy/k8s/README.md` | 增加 K8s 运行时开关、RBAC、镜像预热与回退步骤 |

## 附录 B　配置变量全表

**平台/运行时开关（`hhcortex-config`）**

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENTFLOW_CONTAINER_COMMAND` | 空（用 docker） | 设为 `/usr/local/bin/agentflow-kubernetes` 进入 K8s 运行时 |
| `AGENTFLOW_REQUIRE_CONTAINER_SANDBOX` | `false` | `true` 时拒绝非 docker driver 和 K8s 不兼容 profile 字段，禁止本机回退 |
| `AGENTFLOW_CONVERSATION_DOCKER_NETWORK` | 空 | K8s 设为 `kubernetes` |
| `AGENTFLOW_CONVERSATION_RELAY_HOST` | 空 | K8s 由 `status.podIP` 注入 |
| `AGENTFLOW_ISOLATED_IMAGE` | 空 | K8s 下必须为 ACR 引用 |
| `AGENTFLOW_BROWSER_IMAGE` | 空 | K8s 下必须为 ACR 引用；空或 `AGENTFLOW_BROWSER=off` 则 Pod 无浏览器 sidecar |
| `AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD` | `false` | 禁用自定义 Dockerfile 构建（P0 兜底） |

**适配器设置（`HHCORTEX_KUBE_*`）**

| 变量 | 默认 | 说明 |
|---|---|---|
| `HHCORTEX_KUBE_NAMESPACE` | Downward API | 目标命名空间（当前 `hhcortex`） |
| `HHCORTEX_KUBE_NODE_NAME` | Downward API `spec.nodeName` | 平台 Pod 与构建 Job 的 `nodeSelector`（当前 `k8s-node02`） |
| `HHCORTEX_KUBE_DATA_PVC` | `hhcortex-data` | 工作区与构建上下文 PVC |
| `HHCORTEX_KUBE_DATA_ROOT` | `/data` | 平台侧数据根（挂载点） |
| `HHCORTEX_KUBE_KUBECTL` | `kubectl` | kubectl 路径 |
| `HHCORTEX_KUBE_KUBECONFIG` | 空（in-cluster） | 仅本机联调使用，不写入清单 |
| `HHCORTEX_KUBE_WAIT_READY_TIMEOUT` | `180s` | `start`/`run` 等待 Pod Ready 上限 |
| `HHCORTEX_KUBE_RM_TIMEOUT` | `45s` | 删除 Pod 等待上限 |
| `HHCORTEX_KUBE_CPU_REQUEST` / `CPU_LIMIT` | `250m` / `2` | workspace 容器 |
| `HHCORTEX_KUBE_MEMORY_REQUEST` / `MEMORY_LIMIT` | `256Mi` / `4Gi` | workspace 容器 |
| `HHCORTEX_KUBE_BROWSER_CPU_REQUEST` / `CPU_LIMIT` | `100m` / `1` | browser 容器 |
| `HHCORTEX_KUBE_BROWSER_MEMORY_REQUEST` / `MEMORY_LIMIT` | `256Mi` / `2Gi` | browser 容器 |
| `HHCORTEX_KUBE_BUILD_REPOSITORY` | ACR `mlike_re-sbx` | 自定义镜像仓库（`<repo>:<image_id>`） |
| `HHCORTEX_KUBE_BUILDKIT_IMAGE` | `docker.m.daocloud.io/moby/buildkit:v0.20.2` | 构建 Job 镜像（节点已缓存） |
| `HHCORTEX_KUBE_REGISTRY_SECRET` | `hhcortex-registry-push` | 构建 Job 推送凭据（`.dockerconfigjson`） |
| `HHCORTEX_KUBE_IMAGE_PULL_SECRETS` | `hhcortex-registry` | 工作区 Pod / 构建 Job 拉取凭据 |
| `HHCORTEX_KUBE_TRUSTED_IMAGE_PREFIXES` | 空（额外前缀，逗号分隔；默认取 `AGENTFLOW_ISOLATED_IMAGE`、`AGENTFLOW_BROWSER_IMAGE`） | `image inspect` 对可信前缀直接成功；构建仓库镜像不走该前缀，改为查询 `hh-bld-*` Job 记录 |
| `HHCORTEX_KUBE_POLL_INTERVAL` | `2s` | 构建 Job 轮询周期 |
| `HHCORTEX_KUBE_BUILD_DEADLINE` | `2400s` | `activeDeadlineSeconds` |

## 附录 C　与现有 `deploy/k8s` 清单的对应关系

| 现有文件 | 本改造后的变化 |
|---|---|
| `00-namespace.yaml` | 不变（`hhcortex`，`pod-security.kubernetes.io/enforce: baseline`） |
| `10-storage.yaml` | 不变（StorageClass `hhcortex-local-retain`、PV `hhcortex-data-pv`/`hhcortex-mysql-pv` 固定在 `k8s-node02`） |
| `20-mysql.yaml` | 不变 |
| `30-platform.yaml` | 增加 SA/Token、ConfigMap 新配置、Downward API env；`AGENTFLOW_DRAIN_TIMEOUT=120s`、`terminationGracePeriodSeconds: 150`、探针已存在 |
| `40-schema-bootstrap-pod.yaml` | 仅首次建库使用，与运行时无关 |
| `41-build-image-job.yaml` | 上线工具（当前在 ns `hhcortex`、用 `hhcortex-data`），与运行时 `hh-bld-*` Job 分开；改 tag 后可复用构建平台镜像 |
| `50-runtime-rbac.yaml` | **新增**：ServiceAccount、Role、RoleBinding（§8） |