"""Approval review HTTP client, egress guard and payload helpers."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import ssl
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote, urlsplit

from . import gin_helpers as gh

APPROVAL_EGRESS_ALLOW_CIDRS_ENV = "AGENTFLOW_APPROVAL_EGRESS_ALLOW_CIDRS"
approvalEgressAllowCIDRsEnv = APPROVAL_EGRESS_ALLOW_CIDRS_ENV

ASSISTANT_APPROVAL_MAX_TIMEOUT = 300.0
assistantApprovalMaxTimeout = ASSISTANT_APPROVAL_MAX_TIMEOUT

AGENT_CLI_PROTOCOL_CHAT = "chat"
AGENT_CLI_PROTOCOL_RESPONSES = "responses"
AGENT_CLI_PROTOCOL_MESSAGES = "messages"
AGENT_CLI_PROTOCOL_GEMINI = "gemini"

_NON_PUBLIC_PREFIXES = tuple(
    ipaddress.ip_network(value)
    for value in (
        "0.0.0.0/8",
        "100.64.0.0/10",
        "192.0.0.0/24",
        "198.18.0.0/15",
        "64:ff9b::/96",
        "2001:db8::/32",
    )
)


class ApprovalPolicyBlockedError(Exception):
    """Control-plane egress or redirect policy rejection."""

    def __init__(self, message: str) -> None:
        self.msg = message
        super().__init__(message)

    def Error(self) -> str:
        return str(self)


errApprovalPolicyBlocked = ApprovalPolicyBlockedError


class ApprovalHTTPFatalError(Exception):
    """Definitive auth/missing-model HTTP failure."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.msg = message
        super().__init__(message)

    def Error(self) -> str:
        return str(self)


errApprovalHTTPFatal = ApprovalHTTPFatalError


@dataclass
class ApprovalHTTPTarget:
    protocol: str = ""
    endpoint: str = ""
    api_key: str = ""
    model: str = ""
    auth_mode: str = ""

    @property
    def Protocol(self) -> str:
        return self.protocol

    @property
    def Endpoint(self) -> str:
        return self.endpoint

    @property
    def APIKey(self) -> str:
        return self.api_key

    @property
    def Model(self) -> str:
        return self.model


approvalHTTPTarget = ApprovalHTTPTarget


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _attr(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel and hasattr(obj, camel):
        return getattr(obj, camel)
    return default


def approval_allowed_egress_prefixes() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    out: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in (os.environ.get(APPROVAL_EGRESS_ALLOW_CIDRS_ENV, "") or "").split(","):
        value = raw.strip()
        if not value:
            continue
        try:
            out.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            continue
    return out


approvalAllowedEgressPrefixes = approval_allowed_egress_prefixes


def _parse_addr_port(address: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]:
    value = (address or "").strip()
    if value.startswith("["):
        end = value.find("]")
        if end < 0 or end + 1 >= len(value) or value[end + 1] != ":":
            raise ValueError(address)
        host = value[1:end]
        port_text = value[end + 2 :]
    else:
        if value.count(":") != 1:
            raise ValueError(address)
        host, port_text = value.rsplit(":", 1)
    port = int(port_text)
    if port < 0 or port > 65535:
        raise ValueError(address)
    ip = ipaddress.ip_address(host)
    return ip, port


def approval_is_public_ip(ip: Any) -> bool:
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return False
    for prefix in _NON_PUBLIC_PREFIXES:
        if ip.version == prefix.version and ip in prefix:
            return False
    return True


def check_approval_egress_address(address: str, allowed: list[Any], plaintext_http: bool) -> None:
    try:
        ip, _port = _parse_addr_port(address)
    except ValueError as exc:
        raise ApprovalPolicyBlockedError(f"审查接口连接地址无效 {gh.go_quote(address)}") from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    for raw_prefix in allowed or []:
        prefix = raw_prefix
        if isinstance(prefix, str):
            try:
                prefix = ipaddress.ip_network(prefix.strip(), strict=False)
            except ValueError:
                continue
        if getattr(prefix, "version", None) == ip.version and ip in prefix:
            return
    if not approval_is_public_ip(ip):
        raise ApprovalPolicyBlockedError(
            f"审查接口不允许访问私有或本地地址 {ip}（如需访问内网网关，请配置 {APPROVAL_EGRESS_ALLOW_CIDRS_ENV}）"
        )
    if plaintext_http:
        raise ApprovalPolicyBlockedError(
            f"审查接口对公网地址 {ip} 仅允许使用 https://（如需通过 http:// 访问内网网关，请配置 {APPROVAL_EGRESS_ALLOW_CIDRS_ENV}）"
        )


def _default_resolver(host: str, port: int) -> list[tuple[int, tuple[Any, ...]]]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[tuple[int, tuple[Any, ...]]] = []
    seen: set[tuple[Any, ...]] = set()
    for family, _type, _proto, _canon, sockaddr in infos:
        key = (family, sockaddr)
        if key in seen:
            continue
        seen.add(key)
        out.append((family, sockaddr))
    return out


class _HTTPResponse:
    def __init__(self, status_code: int, raw: Any, conn: http.client.HTTPConnection) -> None:
        self.status_code = status_code
        self.status = status_code
        self._raw = raw
        self._conn = conn
        self.headers = {k.lower(): v for k, v in (raw.getheaders() if raw is not None else [])}

    def read(self, limit: int = -1) -> bytes:
        if self._raw is None:
            return b""
        if limit is None or limit < 0:
            return self._raw.read()
        return self._raw.read(limit)

    @property
    def content(self) -> bytes:
        data = self.read()
        self.close()
        return data

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name.lower(), default)

    def close(self) -> None:
        try:
            if self._raw is not None:
                self._raw.close()
        except Exception:
            pass
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class ApprovalEgressClient:
    """Minimal HTTP client enforcing approval egress rules on every resolved IP."""

    def __init__(
        self,
        timeout: float,
        allowed: list[Any] | None = None,
        resolver: Any = None,
    ) -> None:
        self.timeout = float(timeout) if timeout and timeout > 0 else ASSISTANT_APPROVAL_MAX_TIMEOUT
        self.allowed = list(allowed or [])
        self.resolver = resolver

    def _resolve(self, host: str, port: int) -> list[tuple[int, tuple[Any, ...]]]:
        if callable(self.resolver):
            try:
                raw = self.resolver(host, port)
            except TypeError:
                raw = self.resolver(host)
            out: list[tuple[int, tuple[Any, ...]]] = []
            for item in raw or []:
                if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], tuple):
                    out.append((int(item[0]), item[1]))
                elif isinstance(item, tuple) and len(item) >= 4:
                    out.append((int(item[0]), item[4]))
                else:
                    ip = ipaddress.ip_address(str(item))
                    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
                    sockaddr: tuple[Any, ...] = (str(ip), port, 0, 0) if ip.version == 6 else (str(ip), port)
                    out.append((family, sockaddr))
            return out
        return _default_resolver(host, port)

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
    ) -> _HTTPResponse:
        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"unsupported URL scheme: {parts.scheme}")
        host = parts.hostname or ""
        if not host:
            raise ValueError("missing host")
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        plaintext_http = scheme == "http"
        addresses = self._resolve(host, port)
        policy_error: Exception | None = None
        last_error: Exception | None = None
        connected: socket.socket | None = None
        for family, sockaddr in addresses:
            ip_text = str(sockaddr[0])
            display = f"[{ip_text}]:{port}" if ":" in ip_text else f"{ip_text}:{port}"
            try:
                check_approval_egress_address(display, self.allowed, plaintext_http)
            except ApprovalPolicyBlockedError as exc:
                if policy_error is None:
                    policy_error = exc
                continue
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect(sockaddr)
            except OSError as exc:
                last_error = exc
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            connected = sock
            break
        if connected is None:
            if policy_error is not None:
                raise policy_error
            if last_error is not None:
                raise last_error
            raise OSError("no address available")
        if scheme == "https":
            context = ssl.create_default_context()
            try:
                connected = context.wrap_socket(connected, server_hostname=host)
            except Exception:
                try:
                    connected.close()
                except OSError:
                    pass
                raise
        conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        conn.sock = connected
        request_headers = dict(headers or {})
        data: bytes | None = None
        if isinstance(body, str):
            data = body.encode("utf-8")
        elif body is not None:
            data = bytes(body)
        try:
            conn.request(method.upper(), path, body=data, headers=request_headers)
            raw = conn.getresponse()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        return _HTTPResponse(raw.status, raw, conn)

    def post(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
    ) -> _HTTPResponse:
        return self.request("POST", url, headers=headers, body=body)


def new_approval_egress_client(timeout: float) -> ApprovalEgressClient:
    return new_approval_egress_client_with_resolver(timeout, approval_allowed_egress_prefixes(), None)


def new_approval_egress_client_with_resolver(
    timeout: float,
    allowed: list[Any],
    resolver: Any,
) -> ApprovalEgressClient:
    if timeout <= 0:
        timeout = ASSISTANT_APPROVAL_MAX_TIMEOUT
    return ApprovalEgressClient(timeout, allowed, resolver)


approval_http_client_factory: Any = new_approval_egress_client
approvalHTTPClientFactory: Any = approval_http_client_factory


def resolve_approval_http_target(user: Any, model: str) -> tuple[ApprovalHTTPTarget, bool]:
    from . import feature_model as fm

    engine, model_id = fm.assistant_model_engine(_trim(model))
    model_id = _trim(model_id)
    if model_id == "" or model_id.lower() == fm.ASSISTANT_DEFAULT_MODEL.lower():
        return ApprovalHTTPTarget(), False
    if engine == fm.ASSISTANT_ENGINE_CLAUDE and model_id.lower() in ("sonnet", "haiku", "opus"):
        return ApprovalHTTPTarget(), False

    api_key = ""
    base_url = ""
    protocol = ""
    auth_mode = ""
    if engine == fm.ASSISTANT_ENGINE_CLAUDE:
        raw_key = _attr(user, "claude_code_api_key", "ClaudeCodeAPIKey", "")
        try:
            from hhcortex.domain.user import split_claude_code_credential

            api_key, auth_mode = split_claude_code_credential(str(raw_key or ""))
        except Exception:
            raw = str(raw_key or "").strip()
            if raw.lower().startswith("bearer "):
                api_key, auth_mode = raw[7:].strip(), "bearer"
            else:
                api_key, auth_mode = raw, "x-api-key"
        base_url = _trim(_attr(user, "claude_code_base_url", "ClaudeCodeBaseURL", ""))
        protocol = AGENT_CLI_PROTOCOL_MESSAGES
    elif engine == fm.ASSISTANT_ENGINE_CODEX:
        api_key = _trim(_attr(user, "codex_api_key", "CodexAPIKey", ""))
        base_url = _trim(_attr(user, "codex_base_url", "CodexBaseURL", ""))
        protocol = AGENT_CLI_PROTOCOL_RESPONSES
    elif engine in (fm.ASSISTANT_ENGINE_CODEBUDDY, "cursor"):
        return ApprovalHTTPTarget(), False
    else:
        try:
            from hhcortex.runtime import agent_cli as acli
        except Exception:
            acli = None
        is_agent_cli = acli.is_agent_cli(engine) if acli is not None and callable(getattr(acli, "is_agent_cli", None)) else (
            engine in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode")
        )
        if not is_agent_cli:
            return ApprovalHTTPTarget(), False
        credentials = _attr(user, "agent_cli_credentials", "AgentCLICredentials", {}) or {}
        cred = credentials.get(engine) if isinstance(credentials, dict) else None
        api_key = _trim(_attr(cred, "api_key", "APIKey", ""))
        base_url = _trim(_attr(cred, "base_url", "BaseURL", ""))
        cred_protocol = _attr(cred, "protocol", "Protocol", "")
        if acli is not None and callable(getattr(acli, "agent_cli_protocol", None)):
            protocol = acli.agent_cli_protocol(engine, str(cred_protocol or ""))
        else:
            protocol = str(cred_protocol or "") or AGENT_CLI_PROTOCOL_CHAT
        if base_url == "":
            if engine == "dsh":
                base_url = "https://api.deepseek.com/v1"
                protocol = AGENT_CLI_PROTOCOL_CHAT
            elif protocol == AGENT_CLI_PROTOCOL_GEMINI:
                base_url = "https://generativelanguage.googleapis.com"
            else:
                return ApprovalHTTPTarget(), False
    target, ok = build_approval_http_target(protocol, base_url, api_key, model_id)
    if ok:
        target.auth_mode = auth_mode
    return target, ok


resolveApprovalHTTPTarget = resolve_approval_http_target


def resolve_approval_custom_api_target(cfg: Any) -> tuple[ApprovalHTTPTarget, bool]:
    protocol = _trim(_attr(cfg, "protocol", "Protocol", ""))
    base_url = _trim(_attr(cfg, "base_url", "BaseURL", ""))
    api_key = _trim(_attr(cfg, "api_key", "APIKey", ""))
    model = _trim(_attr(cfg, "model", "Model", ""))
    return build_approval_http_target(protocol, base_url, api_key, model)


resolveApprovalCustomAPITarget = resolve_approval_custom_api_target


def build_approval_http_target(
    protocol: str, base_url: str, api_key: str, model_id: str
) -> tuple[ApprovalHTTPTarget, bool]:
    protocol = _trim(protocol)
    base_url = _trim(base_url).rstrip("/")
    api_key = _trim(api_key)
    model_id = _trim(model_id)
    if api_key == "" or model_id == "":
        return ApprovalHTTPTarget(), False
    if base_url == "":
        if protocol == AGENT_CLI_PROTOCOL_MESSAGES:
            base_url = "https://api.anthropic.com"
        elif protocol in (AGENT_CLI_PROTOCOL_RESPONSES, AGENT_CLI_PROTOCOL_CHAT):
            base_url = "https://api.openai.com/v1"
        elif protocol == AGENT_CLI_PROTOCOL_GEMINI:
            base_url = "https://generativelanguage.googleapis.com"
        else:
            return ApprovalHTTPTarget(), False
    if not base_url.startswith("https://") and not base_url.startswith("http://"):
        return ApprovalHTTPTarget(), False
    if protocol == AGENT_CLI_PROTOCOL_MESSAGES:
        if base_url.endswith("/messages"):
            endpoint = base_url
        elif base_url.endswith("/v1"):
            endpoint = base_url + "/messages"
        else:
            endpoint = base_url + "/v1/messages"
    elif protocol == AGENT_CLI_PROTOCOL_RESPONSES:
        endpoint = base_url if base_url.endswith("/responses") else base_url + "/responses"
    elif protocol == AGENT_CLI_PROTOCOL_CHAT:
        endpoint = (
            base_url if base_url.endswith("/chat/completions") else base_url + "/chat/completions"
        )
    elif protocol == AGENT_CLI_PROTOCOL_GEMINI:
        model_path = model_id.removeprefix("models/")
        escaped = quote(model_path, safe="")
        if base_url.endswith(":generateContent"):
            endpoint = base_url
        elif base_url.endswith("/v1beta"):
            endpoint = base_url + "/models/" + escaped + ":generateContent"
        else:
            endpoint = base_url + "/v1beta/models/" + escaped + ":generateContent"
    else:
        return ApprovalHTTPTarget(), False
    return (
        ApprovalHTTPTarget(
            protocol=protocol,
            endpoint=endpoint,
            api_key=api_key,
            model=model_id,
        ),
        True,
    )


buildApprovalHTTPTarget = build_approval_http_target


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from hhcortex.domain._util import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


def approval_http_payloads(
    protocol: str, model: str, system_prompt: str, prompt: str
) -> list[dict[str, Any]]:
    if protocol == AGENT_CLI_PROTOCOL_MESSAGES:
        return [
            {
                "model": model,
                "max_tokens": 256,
                "thinking": {"type": "disabled"},
                "system": system_prompt,
                "messages": [{"role": "user", "content": prompt}],
            },
            {
                "model": model,
                "max_tokens": 1024,
                "system": system_prompt,
                "messages": [{"role": "user", "content": prompt}],
            },
        ]
    if protocol == AGENT_CLI_PROTOCOL_RESPONSES:
        return [
            {
                "model": model,
                "max_output_tokens": 256,
                "reasoning": {"effort": "none"},
                "instructions": system_prompt,
                "input": prompt,
            },
            {
                "model": model,
                "max_output_tokens": 1024,
                "reasoning": {"effort": "low"},
                "instructions": system_prompt,
                "input": prompt,
            },
            {
                "model": model,
                "max_output_tokens": 1024,
                "instructions": system_prompt,
                "input": prompt,
            },
        ]
    if protocol == AGENT_CLI_PROTOCOL_GEMINI:
        sys_obj = {"parts": [{"text": system_prompt}]}
        contents = [{"role": "user", "parts": [{"text": prompt}]}]
        return [
            {
                "systemInstruction": sys_obj,
                "contents": contents,
                "generationConfig": {
                    "maxOutputTokens": 256,
                    "temperature": 0,
                    "responseMimeType": "application/json",
                    "thinkingConfig": {"thinkingBudget": 0},
                },
            },
            {
                "systemInstruction": sys_obj,
                "contents": contents,
                "generationConfig": {
                    "maxOutputTokens": 1024,
                    "temperature": 0,
                },
            },
        ]
    msgs = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]
    return [
        {
            "model": model,
            "max_tokens": 256,
            "temperature": 0,
            "reasoning_effort": "none",
            "messages": msgs,
        },
        {
            "model": model,
            "max_tokens": 1024,
            "messages": msgs,
        },
    ]


approvalHTTPPayloads = approval_http_payloads


def _go_json(value: Any) -> str:
    return gh.go_json_marshal(value)


APPROVAL_HTTP_MAX_BODY_BYTES = 512 << 10


def _read_response_text(resp: Any) -> bytes:
    if hasattr(resp, "read"):
        try:
            data = resp.read(APPROVAL_HTTP_MAX_BODY_BYTES)
        except TypeError:
            data = resp.read()
    elif hasattr(resp, "content"):
        data = resp.content
    elif hasattr(resp, "body"):
        data = resp.body
    else:
        data = b""
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data or b"")[:APPROVAL_HTTP_MAX_BODY_BYTES]


def _response_status(resp: Any) -> int:
    for name in ("status_code", "status", "statusCode", "code"):
        value = getattr(resp, name, None)
        if isinstance(value, int):
            return value
    return 0


def _close_response(resp: Any) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def post_approval_http(
    ctx: Any, target: ApprovalHTTPTarget, payload: dict[str, Any]
) -> tuple[bytes, int, Exception | None]:
    del ctx
    body_bytes = _go_json(payload).encode("utf-8")
    auth_mode = _attr(target, "auth_mode", "authMode", "") or ""
    protocols_messages = _attr(target, "protocol", "Protocol", "")
    endpoint = _attr(target, "endpoint", "Endpoint", "")
    api_key = _attr(target, "api_key", "APIKey", "")
    if auth_mode in ("api-key", "x-api-key"):
        schemes = ["x-api-key"]
    elif auth_mode == "":
        if protocols_messages == AGENT_CLI_PROTOCOL_MESSAGES:
            schemes = ["x-api-key", "bearer"]
        elif protocols_messages == AGENT_CLI_PROTOCOL_GEMINI:
            schemes = ["x-goog-api-key", "bearer"]
        else:
            schemes = ["bearer"]
    else:
        schemes = ["bearer"]
    last_status = 0
    last_err: Exception | None = None
    for scheme in schemes:
        headers = {"Content-Type": "application/json"}
        if protocols_messages == AGENT_CLI_PROTOCOL_MESSAGES:
            headers["anthropic-version"] = "2023-06-01"
        if scheme == "x-api-key":
            headers["x-api-key"] = str(api_key)
        elif scheme == "x-goog-api-key":
            headers["x-goog-api-key"] = str(api_key)
        else:
            headers["Authorization"] = "Bearer " + str(api_key)
        factory = approval_http_client_factory
        client = factory(ASSISTANT_APPROVAL_MAX_TIMEOUT)
        try:
            if hasattr(client, "request") and not isinstance(client, ApprovalEgressClient):
                resp = client.request("POST", endpoint, headers=headers, body=body_bytes)
            elif hasattr(client, "post"):
                try:
                    resp = client.post(endpoint, headers=headers, body=body_bytes)
                except TypeError:
                    resp = client.post(endpoint, body_bytes, headers)
            elif hasattr(client, "request"):
                resp = client.request("POST", endpoint, headers=headers, body=body_bytes)
            else:
                raise TypeError("approval HTTP client has no post/request method")
        except ApprovalPolicyBlockedError as exc:
            return None, 0, exc  # type: ignore[return-value]
        except Exception as exc:
            if _is_policy_error(exc):
                return None, 0, exc  # type: ignore[return-value]
            return None, 0, exc  # type: ignore[return-value]
        status = _response_status(resp)
        if 300 <= status < 400:
            _close_response(resp)
            return None, status, ApprovalPolicyBlockedError(  # type: ignore[return-value]
                f"审查接口返回重定向 HTTP {status}，已拒绝跟随跳转"
            )
        try:
            raw = _read_response_text(resp)
        except Exception as exc:
            _close_response(resp)
            return None, status, exc  # type: ignore[return-value]
        _close_response(resp)
        if 200 <= status < 300:
            return raw, status, None
        last_status = status
        text = _truncate_runes(raw.decode("utf-8", errors="replace").strip(), 200)
        last_err = RuntimeError(f"HTTP {status}: {text}")
        if status in (401, 403):
            continue
        return raw, status, last_err
    return None, last_status, last_err  # type: ignore[return-value]


postApprovalHTTP = post_approval_http


def _is_policy_error(err: Exception) -> bool:
    if isinstance(err, ApprovalPolicyBlockedError):
        return True
    current: Any = err
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ApprovalPolicyBlockedError):
            return True
        current = getattr(current, "__cause__", None)
    return False


def _decode_json(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    return json.loads(raw)


def extract_approval_http_text(protocol: str, raw: Any) -> str:
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    else:
        raw_bytes = bytes(raw or b"")
    data = _decode_json(raw_bytes)
    if not isinstance(data, dict):
        return ""
    if protocol == AGENT_CLI_PROTOCOL_MESSAGES:
        content = data.get("content")
        if not isinstance(content, list):
            return ""
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if protocol == AGENT_CLI_PROTOCOL_RESPONSES:
        output_text = data.get("output_text")
        if isinstance(output_text, str) and output_text.strip() != "":
            return output_text
        output = data.get("output")
        parts = []
        if isinstance(output, list):
            for item in output:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                blocks = item.get("content")
                if not isinstance(blocks, list):
                    continue
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type", "")
                    if block_type in ("output_text", "text", ""):
                        text = block.get("text")
                        if isinstance(text, str):
                            parts.append(text)
        return "".join(parts)
    if protocol == AGENT_CLI_PROTOCOL_GEMINI:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return ""
        first = candidates[0]
        if not isinstance(first, dict):
            return ""
        content_obj = first.get("content")
        parts_list = content_obj.get("parts") if isinstance(content_obj, dict) else None
        if not isinstance(parts_list, list):
            return ""
        parts = []
        for part in parts_list:
            if isinstance(part, dict) and not part.get("thought"):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        return ""
    message = first_choice.get("message")
    if not isinstance(message, dict):
        return ""
    content_obj = message.get("content")
    if isinstance(content_obj, str):
        return content_obj
    if isinstance(content_obj, list):
        parts = []
        for part in content_obj:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return ""


extractApprovalHTTPText = extract_approval_http_text


def run_assistant_approval_http(
    ctx: Any, target: ApprovalHTTPTarget, system_prompt: str, prompt: str
) -> tuple[Any, Exception | None]:
    from .assistant_approval_review import AssistantApprovalReview, decode_assistant_approval_review

    payloads = approval_http_payloads(
        _attr(target, "protocol", "Protocol", ""),
        _attr(target, "model", "Model", ""),
        system_prompt,
        prompt,
    )
    last_err: Exception | None = None
    for payload in payloads:
        raw, status, err = post_approval_http(ctx, target, payload)
        if err is not None:
            last_err = err
            if _is_policy_error(err):
                return AssistantApprovalReview(), err
            if status in (401, 403):
                return AssistantApprovalReview(), ApprovalHTTPFatalError(status, str(err))
            if status == 404 and _attr(target, "protocol", "Protocol", "") != AGENT_CLI_PROTOCOL_GEMINI:
                return AssistantApprovalReview(), ApprovalHTTPFatalError(status, str(err))
            if status in (400, 422):
                continue
            return AssistantApprovalReview(), err
        try:
            text = extract_approval_http_text(_attr(target, "protocol", "Protocol", ""), raw)
        except Exception:
            last_err = RuntimeError("empty review content")
            continue
        if (text or "").strip() == "":
            last_err = RuntimeError("empty review content")
            continue
        review, decode_err = decode_assistant_approval_review(text)
        if decode_err is not None:
            last_err = decode_err
            continue
        return review, None
    if last_err is None:
        last_err = RuntimeError("approval HTTP review produced no valid assessment")
    return AssistantApprovalReview(), last_err


runAssistantApprovalHTTP = run_assistant_approval_http


async def discover_approval_review_api_models(
    protocol: str, api_key: str, base_url: str, timeout: float = 10.0
) -> list[Any]:
    from .assistant_engines import discover_approval_review_api_models as discover

    return await discover(protocol, api_key, base_url, timeout=timeout)


class AssistantApprovalHttpMixin:
    """Approval HTTP helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "APPROVAL_EGRESS_ALLOW_CIDRS_ENV",
    "ApprovalEgressClient",
    "ApprovalHTTPFatalError",
    "ApprovalHTTPTarget",
    "ApprovalPolicyBlockedError",
    "approval_allowed_egress_prefixes",
    "approval_http_client_factory",
    "approval_http_payloads",
    "build_approval_http_target",
    "check_approval_egress_address",
    "discover_approval_review_api_models",
    "extract_approval_http_text",
    "new_approval_egress_client",
    "new_approval_egress_client_with_resolver",
    "post_approval_http",
    "register_routes",
    "resolve_approval_custom_api_target",
    "resolve_approval_http_target",
    "run_assistant_approval_http",
]