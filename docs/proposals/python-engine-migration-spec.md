# HHCortex Python 迁移：engine 包并行移植规范

本规范用于 `internal/engine`（Go，70 个非测试文件 / 约 20.9k 行）到
`src/hhcortex/engine/`（Python）的并行移植。所有子任务必须遵守。

## 1. 目标与行为基准

- Go 源码（`internal/engine/*.go` 与 `*_test.go`）是唯一行为标准；
  错误文案（含中文）、JSON 字段、状态机、事件名、边界条件逐字一致。
- 不修改 Go 源码、`docs/`（本文件除外）、其他 Python 包。
- 仓库不是 git 仓库，直接落盘；不使用 git/worktree。
- 不要修改其他泳道的文件；`src/hhcortex/engine/__init__.py` 由 `eng_core`
  泳道创建并维护。

## 2. 包布局与 Mixin 约定

- 包：`src/hhcortex/engine/`。
- 模块映射：Go 文件 `foo_bar.go` → `src/hhcortex/engine/foo_bar.py`。
- **Engine 类由 `engine.py`（eng_core）定义**；其余每个模块定义一个
  mixin 类：

  ```python
  class RunOpsMixin:
      async def run_ops_xxx(self, ...): ...
  ```

  类名 = Go 文件名 PascalCase + `Mixin`（如 `node_execute.go` →
  `NodeExecuteMixin`，`run_ops.go` → `RunOpsMixin`）。`engine.py` 中的
  `Engine` 组合全部 mixin：按需 `from .run_ops import RunOpsMixin` 等。
- mixin 模块**不得在顶层导入 `engine.py`**（避免循环导入）；只可在
  `if TYPE_CHECKING:` 下导入 `Engine` 作类型注解。
- 跨模块调用：直接 `self.<method>(...)`、`self.<field>`（duck typing）。
  纯函数按 Go 文件归属导出（`snake_case`）。
- 命名：Go 导出/未导出函数一律 `snake_case`；类型 `PascalCase`；
  常量 `UPPER_SNAKE`（Go `ErrXxx` → `ERR_XXX` 或模块级异常类，错误消息逐字一致）。

## 3. Engine 共享属性契约（snake_case）

`engine.py` 的 `Engine.__init__(self, store=None, sandboxes=None, ...)` 至少提供
以下属性（Go struct 字段对应；互斥锁用 `asyncio.Lock` 或 `threading.Lock`，
Go 的 `map[string]context.CancelFunc` 用 `dict[str, asyncio.Task]`）：

- `repo`（`store` 别名保留兼容）、`sandboxes`、`runner`
- `mu`、`state_mu`、`running`（dict）、`run_env_mu`、`run_envs`（dict）
- `workspace_terminals`、`checkpoint_transfers`、`conversation_saves`
- `workspace_facts`（dict）、`cloud_pool`、`exec_locks`
- `node_exec_mu`、`node_execs`、`sub_mu`、`subs`、`runner_task_mu`、`runner_task_subs`
- `instance_id`、`workspace_host`、`lease_ttl`、`execute_runs`、`draining`、`claim_kick`
- 回调：`merge_into_branch`、`find_branch_mr`、`find_branch_mrs_into`
  （同时接受 Go 风格名 `MergeIntoBranch` 等，通过 property/别名）
- `knowledge`、`runner_dispatch_notify`、`runner_control_notify`、`run_control_notify`
- `control_role`、`control_url`、`control_token`、`workspace_control_base`、
  `fallback_worker_url`、`control_client`
- `platform_mcp_base`、`platform_mcp_token`、`preview`
- `obs_mu`、`obs_pending`、`obs_kick`
- 回调属性：`workspace_active`、`workspace_checkpoint_transport`、
  `select_sop_sandbox`、`generate_sop_work_branch`、`resolve_git_commit_identity`
- `maintenance_once`

`Engine` 构造签名：`Engine(store=None, sandboxes=None)`；
类方法/模块函数 `new(store, sandboxes) -> Engine`（`New` 的移植）。
`ErrExecutionDisabled = "run execution is disabled on this instance"` 对应
异常类 `ExecutionDisabledError`（`str()` 返回该文本）。

## 4. 异步与依赖约定

- 涉及 store/网络/进程/文件/等待的方法使用 `async def`；纯计算/解析/
  格式化函数保持同步 `def`。
- 已存在/并行中的包：`hhcortex.domain`、`hhcortex.locale`、`hhcortex.repo`、
  `hhcortex.observability`、`hhcortex.runtime`（`internal/runtime` 移植，
  模块名为 Go 文件 stem 的 snake_case，导入如 `from hhcortex.runtime.core import CommandSpec`）、
  `hhcortex.gitwork`、`hhcortex.knowledge`、`hhcortex.evolution`、
  `hhcortex.preview`、`hhcortex.managedcli`。其中并行中的包可能暂缺
  部分模块：在**函数内部延迟导入**，不要因 ImportError 导致本包导入失败。
- `repo.Store` 等价物为 `MysqlStore`（`store.runs`/`store.catalog`/... 领域 Repo）；
  所有方法的 Go 名转为 snake_case。若缺少某个 repo 方法，在最终报告中列出，
  不要修改 `src/hhcortex/repo/`。
- Go `context.Context` 参数可接受可选 `ctx`；超时/取消用 `asyncio`。
- `domain` 模型是 dataclass（snake_case 属性 + `to_wire()` / `from_wire()`）。
  Go JSON 序列化语义用 `to_wire()`；必要时自行 `json.dumps(..., ensure_ascii=False, separators=(",", ":"), sort_keys=True)`。

## 5. 泳道与文件所有权

| 泳道 | 拥有的 Go 文件（→ 同名 Python 模块） | 建议优先移植的 Go 测试 |
|---|---|---|
| eng_core | engine.go, run_ops.go, run_state.go, lifecycle.go, run_start.go, run_control.go, run_recovery.go, run_preflight.go, run_environment.go, run_events.go, execution_scope.go, observability.go, engine_observe.go, undelivered_work.go, parallel_exec.go, workflow_graph.go, workflow_routing.go, workflow_runner_binding.go, cloud_pool.go, human_context.go, bot_control.go, workspace_busy.go, workspace_owner.go, prompt.go | engine_test.go（按主题摘录，不要求一次全量）, run_lease_test.go, lifecycle_test.go, core_cases_test.go, state_helpers_cases_test.go, prompt_helpers_test.go, workflow_routing_test.go, cloud_pool_helpers_test.go, run_recovery_test.go, run_control_test.go, execution_scope*_test.go, observability*_test.go |
| eng_node | node_execute.go, node_outcome.go, node_outputs.go, artifacts.go, assets.go, issue_assets.go, sop_executors.go, sop_node.go, sop_sandbox.go, sop_work_branch.go, gate_submit.go, gate_mr.go, gate_bind.go, legacy_handoff.go, align.go, runner_align.go, integrate.go, runner_integrate.go, browser.go, evolution_replay.go, evolution_canary.go, shared_schedule_assets.go, conversation_sop.go | integrate_test.go, sop_executors_test.go, sop_node_test.go, sop_idle_reclaim_test.go, gate_*_test.go, node_*_test.go, artifacts*_test.go, assets*_test.go, browser*_test.go, evolution_*_test.go, align*_test.go, legacy_handoff*_test.go |
| eng_workspace | repository_workspace.go, conversation_workspace.go, conversation_workspace_save.go, workspace_cleanup.go, workspace_preparation.go, workspace_checkpoint_stream.go, workspace_checkpoint_transport.go, workspace_artifacts.go, workspace_restore.go, workspace_preview_service.go, conversation_push.go, conversation_cli.go, chat_workspace.go, clarify_workspace.go, repository_patch.go, repository_cache.go, git_preparation_fallback.go, git_auth.go, project_credentials.go, codebuddy_auth.go, runner_dispatch.go, runner_auto_assign.go, runner_executor_support.go | conversation_workspace_test.go, workspace_*_test.go, runner_auto_assign_test.go, runner_dispatch_test.go, transport_events_cases_test.go, preview_finalizer_test.go, repository_*_test.go, git_*_test.go |

## 6. 测试与完成标准

- 测试文件：`tests/test_engine_core*.py`、`tests/test_engine_node*.py`、
  `tests/test_engine_workspace*.py`（UTF-8 无 BOM，pytest-asyncio auto）。
- 运行：`$env:PYTHONPATH='src'; python -m pytest -q tests/test_engine_<lane>*.py`
  与 `python -m ruff check src/hhcortex/engine tests/test_engine_<lane>*.py`。
- ruff：line-length 120，target py312；未使用的 noqa 会报错（RUF100）；
  避免 `raise AssertionError`；`pytest.raises` 只在 `async def` 中使用。
- Go 的 `engine_test.go` 极大（173KB），按主题摘录代表性用例并全部运行通过；
  依赖 Docker / 真实外部 CLI 的用例可 `pytest.skip` 并注明原因。
- 完成标准：所拥有源文件全部落地、ruff 通过、测试尽量运行通过（被其他泳道
  未完成模块阻塞的用例可 skip 并说明）。最终回复列出：文件清单、测试结果、
  对其它泳道的符号假设/缺口。