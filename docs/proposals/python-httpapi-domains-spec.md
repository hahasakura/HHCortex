# HHCortex Python 迁移：httpapi 领域泳道规范

本规范建立在 `docs/proposals/python-httpapi-migration-spec.md`（基础层契约）之上。
所有 httpapi 领域并行泳道必须遵守两份规范与 Go 源码行为标准。

## 1. 通用规则

- Go 源码（`internal/httpapi/*.go` 与对应 `*_test.go`）是唯一行为标准：路由路径、
  HTTP 方法、状态码、JSON 字段与 key 顺序、错误文案（含中文）、鉴权与项目可见性
  检查、分页与查询参数解析逐字一致。
- 不修改 Go 文件、`docs/`、`src/hhcortex/httpapi/` 下非本泳道文件、其他 Python 包
  以及 `server.py` / `__init__.py` / `gin_helpers.py` 等基础层文件。
- 包：`src/hhcortex/httpapi/`。Go 文件 `foo_bar.go` → `src/hhcortex/httpapi/foo_bar.py`
  （同目录扁平，不开子包）。
- 命名：函数/方法 `snake_case`，类型 `PascalCase`，常量 `UPPER_SNAKE`；
  handler 类按 Go struct 命名：`authHandlers` → `AuthHandlers`，
  `issuesHandlers` → `IssuesHandlers`，`assistantHandlers` → `AssistantHandlers` 等。
- 顶层只导入标准库、Starlette/FastAPI 与 `hhcortex.httpapi` 兄弟模块（`gin_helpers`
  为 `gh`、`auth_context`、`project_access` 等）；对 `hhcortex.domain`、`repo`、
  `engine`、`runtime`、`knowledge`、`evolution` 等其他包一律**延迟导入/调用时导入**，
  容忍模块缺失与同步/异步两种方法（用 `gh.await_maybe`）。
- 测试：`tests/test_httpapi_<lane>*.py`，UTF-8 无 BOM，pytest asyncio auto。
  使用 `hhcortex.repo.open_test()`（SQLite）与 `create_app(server)` +
  `httpx.ASGITransport`（参考 `tests/test_httpapi_core_*.py`），fake 依赖替代
  engine/runtime 等外部服务；不要依赖真实外部网络/MySQL/Docker。
- ruff：`line-length=120`、`target py312`；未使用 noqa 会报错（RUF100）；
  避免 `raise AssertionError`；`pytest.raises` 只在 `async def` 中使用。
- 每条泳道可自行决定单文件内 handler 与纯 helper 的组织；拒绝使用未实现的外部
  依赖时，用 duck typing 并注明假设。

## 2. 路由注册契约

每个包含 HTTP handler 的模块**必须导出**：

```python
def register_routes(server: Server) -> None:
    ...  # 通过 server.get/post/put/delete/patch/any 注册本模块负责的全部路由
```

- 路由 handler 可以是同步或 async 函数/绑定方法；签名 `(request, server)`、
  `(request)` 或 `()` 均可（基础层 `_invoke_handler` 自动识别）。
- handler 返回值：Starlette `Response` 原样返回；`None` → `200 {"ok":true}`；
  其他 JSON 可序列化值 → `gh.json_response`。
- 领域 handler 实例保存在 `server.handlers[<domain>]`，同时挂为 `server.<domain>`
  属性（基础层允许任意属性）。同一领域跨模块共享同一实例：
  `handler = server.handlers.get("issues") or IssuesHandlers(server, ...)`。
- 跨领域协作者（如 `issues` 持有 `tasks`/`stream`）通过 `getattr(server, ...)`
  或 `server.handlers.get(...)` 显式获取，缺失时不崩溃（延迟导入模块并构造或跳过
  可选副作用）；需要写入 `server` 时用 `server.handlers.setdefault(...)`。
- 集成方会创建一个中央注册模块，按安全顺序逐一 `import <module>; module.register_routes(server)`。
  因此模块导入本身不得有副作用，也不得依赖其它泳道模块已先注册。
- assistant 领域由 3 条泳道并行：`assistant.py` 定义 `AssistantHandlers`，动态组合
  所有 `assistant_*.py` 中定义的 `<PascalStem>Mixin`（如 `assistant_approval.py` →
  `AssistantApprovalMixin`；可用 `try/except ImportError` 动态拼接 bases）。
  每个 `assistant_*.py` 模块定义自己的 Mixin 并导出 `register_routes(server)`（取
  `server.handlers["assistant"]`，如果不存在则延迟构造 `AssistantHandlers(server)`）。
- 其他领域若跨多个文件且属同一泳道，由泳道内部自行组织 handler 类与
  `register_routes`，只需保证每个有路由的模块都可被安全单独调用 `register_routes`。

## 3. 常用基础层 API（见基础层规范）

- `gh.json_response(payload, status_code=200, headers=None)`、
  `gh.respond(err=None)`、`gh.HTTPError(status, message)`、
  `gh.not_found_text()`、`gh.text_response(...)`、`gh.empty_response(...)`。
- `await gh.decode(request, target=None, limit=2*1024*1024)`、
  `await gh.decode_optional(...)`、`await gh.peek_json(...)`、`gh.query(request, name, default="")`、
  `gh.header(request, name, default="")`、`gh.go_json_marshal(value)`。
- `auth_context`：`request_user(request, allow_bearer=True, server=None)`、
  `require_login(...)`、`is_platform_admin(request, server)`、
  `await platform_admin_write(request, server)`、`await require_write_origin(request)`、
  `set_request_user`、`state_user`、`current_user`、`lang_text`、
  `AUTH_COOKIE_NAME`、`protected_access_path` 等。
- `project_access`：`require_project_writer`、`require_project_reader`、
  `require_platform_admin`、`filter_visible_projects`、`workflow_visible` 等。
- 响应中 Go `map` 形态的 JSON 需按 key 字典序构造 dict；Go struct 形态按 Go
  struct 字段声明顺序（`gh.go_json_marshal` 保留插入顺序；检查 `_wire_value` /
  `to_wire()` 行为）。

## 4. 完成标准

- 本泳道拥有的全部 Go 非测试文件都有对应 Python 模块并可成功 import。
- 每个有路由的模块可独立调用 `register_routes(new_server(...))` 不抛异常。
- 移植对应 Go 测试（`*_test.go`）中的核心/纯逻辑/HTTP 契约用例到
  `tests/test_httpapi_<lane>*.py` 并全部通过；依赖 Docker/真实外部服务的用例可
  `pytest.skip` 并写明原因，其余不得跳过。
- 运行：
  `$env:PYTHONPATH='src'; python -m pytest -q tests/test_httpapi_<lane>*.py`
  （PowerShell 下用 `Get-ChildItem tests\test_httpapi_<lane>*.py | % FullName` 展开）
  与 `python -m ruff check src/hhcortex/httpapi tests/test_httpapi_<lane>*.py`。
- 最终报告：创建的文件、测试 passed/skipped、跨包符号假设/缺口、未完成部分。