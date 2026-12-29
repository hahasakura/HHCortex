# HHCortex Python 迁移：httpapi 基础层并行移植规范

本规范用于 `internal/httpapi` 基础层（Go）到 `src/hhcortex/httpapi/`（Python）
的并行迁移。各领域泳道在本基础层之上注册自己的 handler 与路由，必须遵守本
契约；Go 源码与 Go 测试是唯一行为标准。

## 1. 目标与行为基准

- 目标包：`src/hhcortex/httpapi/`。
- Go 行为的逐字节要求：JSON 字段名与顺序（Go `encoding/json` 对 `map` 按 key
  字典序输出）、HTTP 状态码、错误体形态 `{"error":"..."}`、中文错误文案、
  `Content-Type`、鉴权失败响应头、静态文件响应头与 SPA 回退行为。
- 不修改 Go 源码、`docs/proposals/python-migration-plan.md` 与其他 Python 包
  （`repo`、`domain`、`engine`、`auth`、`locale` 等）。
- 其他 Python 包可能并行开发中：`hhcortex.httpapi` 的模块顶层只允许导入标准
  库、Starlette / FastAPI 和本包兄弟模块；对其他 `hhcortex.*` 的依赖必须在
  函数内部或调用时**延迟导入**，并用 `getattr` / duck typing 容忍部分缺失的
  模块与异步/同步两种 repo 方法。
- 测试使用 `hhcortex.repo.open_test()`（SQLite）与 FastAPI `TestClient` 或
  `httpx.ASGITransport`；不依赖 MySQL 或真实外部服务。

## 2. 包布局与 Go 文件映射

| Go 文件 | Python 模块 | 说明 |
|---|---|---|
| `server.go` | `server.py` | `Server`、路由注册/匹配、`create_app`、`new_server`、服务级端点、静态/SPA 分发、中间件装配 |
| `gin_helpers.go` | `gin_helpers.py` | Go JSON/响应/错误/解码/查询辅助、`HTTPError`、`respond`、日志/安全头/CORS/Gzip 中间件 |
| `auth_tokens.go`（共享部分） | `auth_context.py` | 请求用户解析、Cookie/Bearer、平台管理员判定、鉴权与 Basic Auth 中间件、管理员写入校验 |
| `project_write_access.go` | `project_access.py` | 项目可见性/写权限、run/asset 写守卫中间件、请求体 peek/replay |
| `platform_public_url.go` | `platform_public_url.py` | `/api/platform/public-url` GET/PUT/DELETE |
| `studio.go` | `studio.py` | 静态资源、SPA 入口文件构建戳记、`/chatbot/` 资源 |
| `language.go` | `language.py` | 语言协商中间件、`Content-Language`/`Vary`、英文错误重写与失败信息本地化 |
| `trailing_slash_compat.go` | `trailing_slash_compat.py` | master 时代 `/api/<entity>/` 尾斜杠兼容语义 |
| `binary_artifact.py` | `binary_artifact.py` | 受限路径二进制产物下载与 sha256 元数据 |
| `feature_model.go` | `feature_model.py` | CLI 模型/engine 归一化与功能默认模型解析（含 engine 辅助） |
| `inflight.go` | `inflight.py` | 进程内长任务计数、`Background` 生命周期、`AgentToolHandler` 前缀代理 |
| `platform_release.go` | `server.py`（`platform_release`） | `/api/platform/release` 门控；GitHub 轮询缓存见第 7 节 |
| `studio.go` / 其他共享常量 | 各对应模块 | — |

包入口 `src/hhcortex/httpapi/__init__.py` 导出：

```python
from hhcortex.httpapi import HandlerBase, Server, create_app, new_server
```

命名规则：Go 导出/未导出函数一律 `snake_case`；类型保持 `PascalCase`；常量
`UPPER_SNAKE`；Go map 形态的响应必须按 key 字典序手工插入（Python dict 与
`go_json_marshal` 保留插入顺序，而 Go `encoding/json` 自动排序）。

## 3. `Server` 与路由注册契约

### 3.1 构造

```python
Server(
    store=None, engine=None, sync=None,
    basic_user="", basic_pass="",
    *,
    schedule=None, auth_client=None, notifications=None,
    static_root=None,
    env_public_url=None,      # str 或 callable() -> str
    docker_ready=None,        # bool 或 callable() -> bool / awaitable
    bind_script_path=None,
    openapi_path=None,
    release_version=None,
    register_service_routes=True,
    **extra,                  # 任意领域附加依赖，直接 setattr
)
```

- `Server` 可在没有 `engine`/`sync`/`store` 时构造；`store` 与 `repo` 为同一
  对象的属性别名（`server.repo` 可读写，`server.store` 为内部主属性）。
- `server.handlers` 是领域 handler 实例字典（`server.handlers["issues"] = ...`），
  `Server` 本身允许挂任意属性（`server.issues = issues_handler`），供跨领域
  显式注入与测试替换。
- `new_server(...)` 构造并注册服务级路由，参数与 `Server` 相同。
- `create_app(server=None) -> FastAPI`：`server=None` 时内部调用 `new_server()`；
  `redirect_slashes=False`、`docs_url=None`、`redoc_url=None`、`openapi_url=None`；
  所有 HTTP 方法经 `Route("/{path:path}")` 进入 `Server` 的实时路由表，因此
  app 创建后仍可继续 `add_route`。

### 3.2 中间件顺序（外 → 内）

与 Go `gin.Engine` 的包装顺序一致：

1. `LoggingMiddleware`
2. `SecurityHeadersMiddleware`
3. `CorsMiddleware`
4. `GzipMiddleware`
5. `RequestLanguageMiddleware`
6. `UserAccessAuthMiddleware`
7. `BasicAuthMiddleware`（仅 `basic_user` 与 `basic_pass` 都非空时）
8. `RunWriteGuardMiddleware`
9. `AssetWriteGuardMiddleware`

异常处理：`HTTPError` / `AppError` / 其他异常统一经 `gh.respond` 渲染；未匹配路径
先走尾斜杠兼容，再走 `studio.serve_studio_file`；路径匹配但方法不匹配返回
`405 {"error":"method not allowed"}`（不带 `Allow` 头）。

### 3.3 路由注册

```python
server.add_route(method, path, handler, *, name=None)
server.get(path, handler=None, *, name=None)   # 也支持 @server.get("/x") 装饰器
server.post/put/delete/patch/any(...)
```

- `method` 支持单字符串、逗号分隔、可迭代对象、`"ANY"` / `"*"`。
- 路径语法沿用 Gin：`:id` 匹配单段，`*path` 匹配剩余（含前导 `/` 的 catch-all）。
- handler 调用约定：按签名自动以 `handler(request, server)`、`handler(request)`
  或 `handler()` 调用；兼容同步与异步函数（`await_maybe`）。
- 返回值：
  - Starlette `Response` 原样返回；
  - `None` → `gh.respond(None)` 即 `200 {"ok":true}`；
  - `bytes`/`bytearray` → 200 原始字节；
  - 其他 JSON 可序列化值 → `gh.json_response`（`gh._wire_value` 支持 `to_wire()`、
    dataclass、Enum）。
- 匹配优先级：精确方法 > 非通配 > 静态段更多 > 参数更少 > 模板更长 > 注册顺序。
- `server.match_route_path(method, path)` 返回 `(template, params)` 或 `None`，
  供 `RunWriteGuardMiddleware` / `AssetWriteGuardMiddleware` 判断模板。

服务级路由（`_register_service_routes`）：

- `GET /api/health`：`?ready=1` 走数据库 ping（1 秒超时）；否则
  `{"pid":...,"role":"api","status":"ok"}`（key 排序）。
- `GET /runners/health`、`GET /api/capabilities`、`GET /api/openapi.yaml`、
  `GET /api/bootstrap`、`GET /api/observability/spec`、
  `POST /api/otel/*path`（仅本机回环、仅 `*/v1/traces`、gzip 解码上限 16 MiB）、
  `GET/PUT/DELETE /api/platform/public-url`、`GET /api/platform/release`、
  `GET /runners/install.sh`、`GET /deploy/bind-cli.sh`。

## 4. Handler 基类与领域泳道约定

`HandlerBase` 是可选基类（不强制继承）：

```python
from hhcortex.httpapi import HandlerBase, Server

class IssuesHandlers(HandlerBase):
    def __init__(self, server: Server, tasks, stream):
        super().__init__(server, tasks=tasks, stream=stream)

    async def issues(self, request):
        ...
        return gh.json_response(payload)
```

- 每个领域一个 handler 类（或一组普通类）；每个 Go handler struct 对应一个
  领域类，跨领域协作通过构造参数显式注入（如 `issues` 持有 `tasks`/`stream`），
  不在 `Server` 上新增领域方法。
- `HandlerBase.__init__(server, /, **dependencies)` 保存 `server`、`store`、
  `engine`，并按键名挂载显式依赖。
- 路由表统一在 `Server` 装配处注册，或在领域模块提供 `register_routes(server)`
  辅助函数中通过 `server.get/post/...` 注册。
- handler 接受 `Request` 并使用 `gin_helpers` 的响应/解码工具；如需请求体
  peek/replay（守卫中间件已读）使用 `request.scope["hhcortex_body"]` 缓存，
  `gin_helpers._read_body_limited` 已自动利用。

## 5. `gin_helpers` 公共 API

- 序列化/响应：
  - `go_json_marshal(value) -> str`：紧凑 JSON、保留 UTF-8、转义
    `<`/`>`/`&`/`\u2028`/`\u2029`，模拟 Go `encoding/json`。
  - `json_response(payload, status_code=200, headers=None) -> Response`：
    `Content-Type: application/json; charset=utf-8`。
  - `empty_response(status_code, headers=None)`、
    `not_found_text()`（`404 page not found\n` + `text/plain; charset=utf-8`）、
    `text_response(...)`。
  - `HTTPError(status, message)`：精确 HTTP 错误；`respond(err=None)` 统一入
    口（`None -> 200 {"ok":true}`；`HTTPError` 保状态；`AppError` 按 kind 映射
    404/409/403/503/502；执行被禁用 → 403；其余 → 400）。
  - `go_html_escape(text)`、`go_quote(text)`、`clip_run_text(value, n)`。
- 解码：
  - `parse_json(raw)`、`await decode(request, target=None, limit=2 MiB)`、
    `await decode_limit(request, target=None, limit=...)`、
    `await decode_optional(...)`、`await peek_json(...)`。
  - 空体 `EOF`；畸形输入按 Go 报错文案（如
    `invalid character '}' looking for beginning of value`、`unexpected EOF`）；
    超限消息 `http: request body too large`（`decode*` 400，`peek_json` 413）。
  - `target` 支持 `from_wire` 类方法或 callable 转换器，转换异常 → 400。
- 请求辅助：`query(request, name, default="")`（Go 取首个值）、
  `header(request, name, default="")`、`is_loopback_addr(remote)`、
  `scope_client_addr(scope)`、`knowledge_stream_path(path)`、
  `redact_agent_tool_path(path)`。
- 中间件类：`LoggingMiddleware`、`SecurityHeadersMiddleware`（按路径设置 CSP /
  `X-Frame-Options` / 静态缓存头）、`CorsMiddleware`（同源放行、跨源 403、所有
  OPTIONS 204）、`GzipMiddleware`（不压缩 HEAD/websocket/流式与 otel/知识库
  流下载，压缩时用 `Vary: Accept-Encoding` 并移除 `Content-Length`）。
- 异步兼容：`maybe_await`、`await_maybe`。

## 6. `auth_context` 公共 API 与鉴权语义

- 常量：`AUTH_COOKIE_NAME = "agentflow_user"`、
  `ACCOUNT_DISABLED_MESSAGE = "账号已停用，请联系平台管理员"`、
  `AUTH_SESSION_TTL_SECONDS = 7*24*3600`、`INSIGHT_INGEST_PATH`、`ZERO_TIME`。
- 环境：`auth_required()`（`AGENTFLOW_AUTH_REQUIRED`，Go `ParseBool` 语义，解析
  失败按 false）、`scheduler_enabled()`（默认 true，非法值 true）。
- 路径分类：`protected_access_path(path)`、`is_knowledge_oauth_callback_path(path)`、
  `is_runner_agent_path(path)`。
- Token/Cookie：`bearer_token(request) -> (raw, ok)`、`domain_user_to_auth(user)`、
  `request_user(request, allow_bearer=True, server=None)`、
  `preview_local_auth_user(server)`、`annotate_user(server, user)`、
  `is_platform_admin(request, server=None)`、`interactive_token_owner(request, server)`。
  - Bearer 存在时优先校验 API token（sha256 哈希查
    `store.tokens.active_api_token_by_hash`），失败直接视为未登录，不回退 Cookie；
  - Cookie 由 `server.auth_client.parse_signed_user`（未注入时延迟调用
    `hhcortex.auth.client.new_client_from_env()`）验签；过期/停用/游客回退
    `preview_local_auth_user` 或视为未登录；
  - 命中 `store.users.user_by_login_name` 时用存储用户刷新 id/staff/姓名/部门；
  - 解析到的用户在请求 scope state 的 `hhcortex_user` 键缓存
    （`set_request_user` / `state_user` / `current_user` / `require_login`）。
- 管理员写入校验：`lang_text(request, zh, en)`、
  `await platform_admin_write(request, server)`（返回 403 `Response` 或 `None`）、
  `await require_write_origin(request)`（Bearer 直接放行；Cookie 必须
  `Origin` 与 `Host` 同源，否则 403 `{"error":"invalid request origin"}`）。
- 中间件：
  - `UserAccessAuthMiddleware`：OPTIONS 放行；先解析用户；当 `auth_required()`
    且路径受保护且无用户时返回 `401 {"error":"authentication required"}` +
    `WWW-Authenticate: Bearer realm="AgentFlow"`。
  - `BasicAuthMiddleware`：豁免 `/api/insights/v1/ingest`、`/runners/`、
    `/internal/agent-tools/`、回环来源的 `/api/otel/`；失败返回
    `401 {"error":"authentication required"}` +
    `WWW-Authenticate: Basic realm="AgentFlow"`。

## 7. 其他基础模块契约

- `project_access.py`：`require_project_writer`、`require_project_reader`、
  `require_platform_admin`、`project_member_writes`、`project_writer_allowed`、
  `project_read_allowed`、`visible_project_id_set`、`filter_visible_projects`、
  `workflow_visible`、`asset_owner`、`require_asset_writer`、`allow_stored_asset`、
  `run_project_id`，以及 `RunWriteGuardMiddleware` / `AssetWriteGuardMiddleware`。
  中文拒绝文案与 Go 逐字一致；资源不存在或“开放项目”（无 owner 且无成员）按
  Go 语义放行。
- `trailing_slash_compat.py`：`API_TRAILING_SLASH_405`、
  `trailing_slash_entity(rest)`、`await master_trailing_slash_compat(request, server)`。
  仅处理 `/api/` 前缀且以 `/` 结尾的路径；`/api/auth/tokens/` 的 DELETE 无用户
  返回 401 `请先登录后管理个人 Token`，有用户返回 400 `Token ID 不能为空`。
- `studio.py`：`serve_studio_file(request, static_root=None)`、
  `stamp_studio_index`、`inject_build_commit`、`studio_release_version`、
  `studio_build_date`、`build_commit`、`commit_source`、`default_static_root`。
  静态根默认 `HHCORTEX_STATIC_ROOT` 或仓库 `web/`；`/`、`/index.html`、
  `/vscode.html`、`/login.html` 每次请求实时读取并注入内容哈希/meta/build 标记；
  `/chatbot/` 指向 `native-chat/`，8 位内容哈希资产设置一年 immutable 缓存；
  目录无尾斜杠返回 301（保留 query）。
- `language.py`：`request_language(request)`、`contains_han(message)`、
  `english_error_message(message, status)`、`localize_assistant_failure(lang, failure)`、
  `RequestLanguageMiddleware`。仅对 `/api/` 设置 `Content-Language`
  （`zh-CN`/`en`）与三个 `Vary` 头；英文请求下只重写状态码 ≥400 且
  `Content-Type` 为 `application/json` 的响应体中的 `error` 字段（保留其余字段
  并按 Go map 顺序重新排序），成功响应与流式/文件响应不处理。
- `binary_artifact.py`：`serve_binary_artifact(path, name, request=None)` 及别名
  `serve_binary_artifact_response`；`?metadata=1` 返回
  `{"sha256": "..."}`，否则返回 `application/octet-stream` +
  `Content-Disposition: attachment; filename="..."`；缺失/空文件返回
  404 `{"error":"binary is not available"}`。
- `feature_model.py`：`normalize_feature_model`、`resolve_feature_model`、
  `assistant_model_engine`、`assistant_valid_engine_model`、
  `assistant_engine_options`、`assistant_engine_missing_key`、
  `assistant_engine_builtin_models`、`feature_default_model`、
  `assistant_fixed_catalog`、`assistant_saved_models` 等；错误消息与 Go 逐字一致。
- `inflight.py`：`InflightTracker`、`inflight_tasks`、`new_inflight_tracker()`、
  `Background`（`stop_claiming` / `handed_over_event` /
  `handed_over_to_successor` / `wait_inflight` / `stop`）、`run_after_gate`、
  `AgentToolHandler`（仅放行 `/internal/agent-tools/`，其余 404 text）。
- `platform_public_url.py`：`public_url(request, server, store=None)`，GET 仅平台
  管理员可见；PUT/DELETE 走 `platform_admin_write`；PUT 请求体上限 4 KiB、
  `{"value": string}`，地址校验复用
  `hhcortex.domain.platform_settings.normalize_public_url`；回环地址接受并带
  `warning`，其余非法地址 400 且不改变已存值；响应固定
  `Cache-Control: no-store`，字段顺序为
  `value, source, stored, envValue, updatedBy, updatedAt, warning`。
- `server.py` 的 `/api/platform/release`：保持 Go 的当前版本/环境变量/平台
  管理员门控与 `Cache-Control: no-store`；可通过 `server.release_checker`
  异步钩子注入 GitHub 查询结果。

## 8. 测试约定

- 测试文件：`tests/test_httpapi_core*.py`，pytest asyncio auto 模式；中文/UTF-8
  直接断言。
- 服务端到端测试使用：

```python
store = await hhcortex.repo.open_test()
server = new_server(store=store, docker_ready=False, auth_client=fake_auth)
app = create_app(server)
transport = httpx.ASGITransport(app=app)
async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                             headers={"Accept-Encoding": "identity"}) as client:
    ...
```

- 需要测试 OTel 回环限制/BasicAuth 时使用
  `httpx.ASGITransport(app=app, client=("127.0.0.1", 123))` 或非回环 client。
- Go 行为的字节级断言优先检查原始 `response.content` 与 `response.headers`。
- 运行与检查：

```powershell
$env:PYTHONPATH='src'
$env:PYTHONIOENCODING='utf-8'
python -m pytest -q tests/test_httpapi_core*.py
python -m ruff check src/hhcortex/httpapi tests/test_httpapi_core*.py
```

## 9. 当前已知识别差异与后续补齐项

以下为本次基础层有意保持的最小实现或环境差异，领域泳道在移植对应 Go 文件时
需按 Go 源码补齐：

1. `previewsHandlers.previewHost()` 与 `browserHandlers.devServerHost()` 的 Host
   路由中间件未包含在基础层（属于 preview/browser 领域泳道）；当前 `Server` 只按
   路径分发，领域泳道可在外层挂载或在 `create_app` 装配时扩展。
2. `platform_release.go` 的 GitHub `releases/latest` 后台缓存轮询未在基础层实现；
   基础层保留门控与 `release_checker` 注入点，默认返回 `{}`。
3. `bootstrap` 中 `schedule.visibleScheduleJobs` 通过 `server.schedule` 的
   `visible_schedule_jobs` 方法或 `server.schedule_jobs_visibility` 钩子调用；
   未注入时使用基础层按项目成员的兜底过滤（与 Go 的可见性细节可能有细微差异，
   由 schedule 领域实现完整版本）。
4. `openapi.yaml` 在 Python 中从 `server.openapi_path`、`HHCORTEX_OPENAPI_PATH` 或
   仓库 `docs/api/openapi.yaml` 读取；文件不存在时返回空 200 而非 Go 内嵌资源。
5. `GzipMiddleware` 为整包缓冲压缩（非逐块 flush 流式压缩）；流式路径已按 Go
   规则排除压缩，但超大流式响应在后续流式领域需要改为增量 gzip writer。
6. `/api/otel/*path` 在 `server.engine` 为 `None` 或缺少 `ingest_otlp_traces` 时
   不调用 ingest（容忍无 engine 构造），Go 生产路径假定 engine 非空。
7. `decode` 对 JSON 类型不匹配的 Go 结构体绑定错误尚未逐字段模拟（例如
   `{"value":123}` 绑定到 string 字段的 Go 错误文案）；基础层对 `platform_public_url`
   做了空值/类型容错，其余领域如需要精确 Go bind 错误应传入 `target` 转换器。
8. 基础层未注册任何领域路由（健康检查/能力/OpenAPI/可观测性/OTel/公开地址/
   release/静态资源除外）；`internal/httpapi/server.go` 的约 570 条领域路由由各
   领域泳道在各自 handler 模块中注册。