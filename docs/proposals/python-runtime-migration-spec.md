# HHCortex Python 迁移：runtime 包并行移植规范

本规范用于 `internal/runtime`（Go，113 个非测试文件 / 约 29.9k 行）到
`src/hhcortex/runtime/`（Python）的并行移植。所有子任务必须遵守。

## 1. 目标与行为基准

- Go 源码（`internal/runtime/*.go` 与 `internal/runtime/*_test.go`）是唯一行为标准；
  错误文案（含中文）、JSON 字段、协议事件名、边界条件逐字一致。
- 不修改任何 Go 源码、`internal/`、`cmd/`、`web/`、`chatbot/`、`local/`。
- 不修改其他泳道已/将拥有的文件；不碰 `src/hhcortex/runtime/__init__.py`（由集成方维护）。
- 仓库不是 git 仓库，直接落盘；不使用 git / worktree。

## 2. 包布局与命名约定（跨泳道契约）

- 包：`src/hhcortex/runtime/`（命名空间包，`__init__.py` 由集成方补）。
- 模块映射：Go 文件 `foo_bar.go` → `src/hhcortex/runtime/foo_bar.py`；
  唯一例外：`runtime.go` → `src/hhcortex/runtime/core.py`。
- 符号命名：
  - Go 函数 `NewFooBar` → `new_foo_bar`；方法同名转换（`Exec` → `exec`，`with_private_home_dir`）。
  - Go 类型 `FooBar` → `class FooBar`（PascalCase 不变）。
  - Go 常量/变量 `FooBar` → `FOO_BAR`（UPPER_SNAKE）；若常量来自已迁移的
    `hhcortex.domain.constants`，直接复用其原名（如 `AnalyticsUSDToCNY`）。
- 跨文件引用：从定义该符号的 Go 文件对应的 Python 模块导入，并使用上述转换后的名字。
  例：`from .core import CommandSpec, RunCredentials`。
- 其他 Python 包当前状态：
  - 已完成：`hhcortex.domain`、`hhcortex.locale`、`hhcortex.observability`、
    `hhcortex.procwatch`、`hhcortex.mcpserver`、`hhcortex.config`、`hhcortex.repo`。
  - 并行进行中（可能暂时缺少 `__init__.py` 或部分文件）：
    `hhcortex.mcpclient`、`hhcortex.gitwork`、`hhcortex.managedcli`、`hhcortex.gitegress`、
    `hhcortex.preview`、`hhcortex.botinteraction`、`hhcortex.evolution`、`hhcortex.runeval`。
  - 对进行中/未出现的同级模块，一律在**函数内部**延迟导入（`from .sandbox_manager import ...`），
    不要在建包阶段因缺模块而 ImportError；在报告中列出你假设的符号名。
- 异步约定：
  - 纯计算/解析/格式化函数保持同步 `def`。
  - 执行进程、文件大量 IO、网络、sleep/等待、驱动会话的生命周期方法使用 `async def`；
    进程输出/回调（Go 的 `EventSink`）在 Python 中是同步可调用对象 `Callable[[TelemetryEvent], None]`。
  - 原 Go 的 `context.Context` 参数可接受 `ctx` 可选参数并容忍 `None`；超时/取消用
    `asyncio` 或 `subprocess` 的 timeout 语义实现（若 Go 无特殊超时，不要擅自增加）。
  - 需要兼容 Go 约定的小工具（`_maybe_await`）可按需实现。
- 事件与模型：使用 `hhcortex.domain.models`（dataclass，snake_case 属性）与
  `hhcortex.domain` 辅助函数；序列化用 `to_wire()` / `json_text(...)` 保持 Go JSON 语义。
- 错误：定义 `class XxxError(Exception)` 或 `ValueError`/`RuntimeError` 子类；
  消息文本与 Go `errors.New(...)` / `fmt.Errorf(...)` 完全一致。
- 测试：
  - 测试文件：`tests/test_runtime_<lane>[_<topic>].py`，pytest-asyncio 为 auto 模式。
  - 中文/UTF-8 断言直接写；测试文件 UTF-8 无 BOM。
  - 运行：
    ```powershell
    $env:PYTHONPATH='src'
    python -m pytest -q tests/test_runtime_<lane>*.py
    python -m ruff check src/hhcortex/runtime tests/test_runtime_<lane>*.py
    ```
  - 只对你能跑通的测试计入结果；受其他泳道未完成模块阻塞的测试可标记
    `pytest.importorskip` 或说明原因，但不要伪造通过。
- ruff：line-length 120，target py312；避免 `raise AssertionError`（用 `assert`/`pytest.fail`）；
  未使用的 noqa 会被 `RUF100` 报错；每行不要超长。

## 3. 泳道与文件所有权

| 泳道 | 拥有的 Go 文件（→ 同名 Python 模块，runtime.go→core.py） | 待移植 Go 测试（优先） |
|---|---|---|
| rt_sandbox | runtime.go, process.go, privileged_sandbox.go, remote_sandbox.go, sandbox_environment.go, sandbox_local.go, sandbox_manager.go, sandbox_process.go, sandbox_docker.go, sandbox_docker_limits.go, sandbox_docker_orphans.go, sandbox_docker_user.go, sandbox_image_cache.go, sandbox_dependency_cache.go, docker_build_progress.go, artifact_stat_linux.go, artifact_stat_darwin.go | process_events, process_sandbox_ctor, sandbox_*, docker_cases, isolated_image, docker_build_progress, remote_sandbox, artifact_stage, runtime_test（按主题摘录，不要求一次全量） |
| rt_workspace | materialize.go, managed_files.go, identifier.go, workspace_artifacts.go, workspace_checkpoint.go, workspace_checkpoint_transfer.go, workspace_edit.go, workspace_git.go, workspace_lock.go, workspace_locks.go, workspace_preparation.go, workspace_preview_service.go, workspace_remove.go, workspace_request_slots.go, workspace_terminal.go, workspace_terminal_sandbox.go, git_credential_helper.go, git_isolation.go, git_preparation_fallback.go, git_ssh.go, git_ssh_docker.go, git_workspace_http.go, git_workspace_scrub.go, git_workspace_tools.go, repository_cache.go, project_credentials.go, run_credentials_extra.go, run_git_credentials.go | workspace_*_test, checkpoint_*_test, git_*_test, materialize_*_test, managed_files_test, repository_cache_test, project_credentials_test, run_credentials_extra_test, run_git_credentials_test, artifact_stage_test |
| rt_agentcli | agent_cli.go, agent_cli_stream.go, agent_cli_antigravity_subagents.go, agent_cli_cursor_subagents.go, agent_cli_kimi_subagents.go, agent_cli_opencode.go, agent_cli_zcode.go, agy_models.go, claude_code_subagents.go, claude_install.go, cursor_install.go, cursor_models.go, cli_install_progress.go, cli_live_config.go, cli_ondemand.go, cli_script_install.go, cli_version.go, codex_sop.go, codex_sop_profile.go, codex_sop_trust.go, toolchain.go | agent_cli*_test, claude_install_test, cursor_models*_test, cli_*_test, codex_*_test, toolchain_*_test, sop_stability_regression_test |
| rt_providers | protocol.go, protocol_tools.go, provider.go, provider_agentcli.go, provider_claude.go, provider_codebuddy.go, provider_codex.go, provider_mock.go, runner.go, runner_login_antigravity.go, runner_login_antigravity_identity.go, runner_login_claude.go, runner_login_lease.go, runner_login_manager.go, managed_cli.go, claude_endpoint.go, codebuddy_background_stream.go, codebuddy_credential_error.go, codebuddy_credentials.go | provider_*_test, runner_login_*_test, managed_cli_test, prompt_stdin_test, executor_cases_test, protocol_tools_test, codebuddy_*_test, has_arg_test, edges_cases_test |
| rt_conv | conversation_approval.go, conversation_assets.go, conversation_docker_process.go, conversation_journal.go, conversation_login_models.go, conversation_network.go, conversation_process.go, conversation_runner_login.go, conversation_sandbox.go, conversation_zcode.go, gate_mcp.go, github_mcp.go, mcp_call.go, mcp_credentials.go, mcp_provision.go, platform_mcp.go, hooks.go, command_binding.go, skill_md.go, skill_tree.go, inert_text.go | conversation_*_test, gate_mcp_test, github_mcp_test, mcp_*_test, mcp_cli_cases_test, hooks_test, command_binding_*_test, skill_*_test, inert_text_test, terminal_result_test |
| rt_browser | browser.go, browser_agent.go, browser_cdp.go, browser_devserver.go, browser_file.go, browser_inspect.go, browser_view.go | browser*_test |

## 4. 已知关键跨泳道符号（统一命名）

- `core.py`：`EventSink`, `CredentialBinding` 及常量（`BIND_CODEBUDDY` 等，Go 名 `BindCodeBuddy`），
  `CodeBuddyCredential`, `RunCredentials`, `ProviderCredential`, `InvocationOptions`,
  `CommandSpec`（含 `with_private_home_dir`, `with_claude_bypass_accepted`, `with_mcp_startup_wait`）,
  `Sandbox` 协议/基类（`id`, `workspace`, `exec`, `close`）。
- `agent_cli.py`：`AGENT_CLI_KINDS`（Go `AgentCLIKinds`）、`AGENT_CLI_DEEP_SEEK`（Go `AgentCLIDeepSeek`）。
- `agent_cli_stream.py`：`new_agent_cli_translator(kind)`。
- `provider_agentcli.py`：`new_agent_cli_provider(kind)`。
- `provider.py`：`provider_for_kind(kind)`, `SandboxRequirements`, `CLIStateRequirement`,
  `prepare_provider_command(...)`, `provider_requirements(kind)`, `merge_sandbox_requirements(...)`。
- `protocol.py`：`ProtocolObserver`（`handle`, `finalize`, `visible_output`, `sop_result_error`,
  `code_buddy_sop_result_error`）, `observability_spec()`。
- `process.py`：`run_command(...)`, `wait_for_process_terminal_drain(...)`, `compact_command(...)`,
  `sensitive_process_environment_key(...)`。

## 5. 完成标准

1. 所拥有源文件全部落地，`python -m ruff check` 通过（允许最少、必要的 `noqa` 并注明原因）。
2. 核心纯逻辑有对应 pytest，已跑通的自测列表写入最终回复。
3. 最终回复报告：新增文件清单、已移植/通过的测试、未完成项、对其他泳道的符号假设。