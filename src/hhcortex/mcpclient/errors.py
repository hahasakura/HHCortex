"""Error types for the Streamable HTTP MCP client.

Callers catch the corresponding exception classes; aliases keep the familiar names. Wrapped errors keep the cause type in their own MRO where possible so ``isinstance`` and ``pytest.raises`` see both types.
"""

from __future__ import annotations

import re
from typing import Any

HTTP_ERROR_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE | re.ASCII)
HTTP_ERROR_PARAM_RE = re.compile(
    r'("?(?:access_token|refresh_token|id_token|client_secret)"?\s*[:=]\s*"?)([^"&\s,}]+)',
    re.IGNORECASE | re.ASCII,
)

INIT_MESSAGE = "mcp init"
CROSS_ORIGIN_REDIRECT_MESSAGE = "mcp refuses cross-origin redirect"
ADDRESS_NOT_ALLOWED_MESSAGE = "mcp address is not allowed"
NOT_TOOL_LIST_MESSAGE = "mcp tools/list reply is not a JSON-RPC tool list"
REDIRECT_LIMIT_MESSAGE = "mcp redirect limit (%d) exceeded"
ADDRESS_INVALID_MESSAGE = "mcp address is invalid"

_WRAPPED_TYPES: dict[tuple[type[Exception], type[BaseException]], type[Exception]] = {}


class MCPError(Exception):
    """Base class for mcpclient errors."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        cause = self.__cause__
        if cause is not None:
            return getattr(cause, name)
        raise AttributeError(name)


def _wrapped_str(self: BaseException) -> str:
    if self.args:
        return str(self.args[0])
    return ""


def wrap_error(base: type[Exception], cause: BaseException, message: str | None = None) -> Exception:
    """Wrap ``cause`` in ``base`` while keeping the cause's runtime type visible.

    Python callers using ``except``/``isinstance`` can match both the outer
    sentinel and the wrapped error type because a small cached subclass
    preserves both in the MRO.
    """
    text = str(cause) if message is None else message
    cause_cls = type(cause)
    key = (base, cause_cls)
    cls = _WRAPPED_TYPES.get(key)
    if cls is None:
        bases: tuple[type[Exception], ...] = (cause_cls,) if issubclass(cause_cls, base) else (base, cause_cls)
        try:
            cls = type(
                f"{base.__name__}Wrap{cause_cls.__name__}",
                bases,
                {"__str__": _wrapped_str},
            )
        except TypeError:
            cls = base
        _WRAPPED_TYPES[key] = cls
    if cls is base:
        exc = base(text)
    else:
        exc = cls.__new__(cls)
        Exception.__init__(exc, text)
        exc.__dict__.update(getattr(cause, "__dict__", {}))
    exc.__cause__ = cause
    return exc


class InitError(MCPError):
    """Wraps every failure that happens before the session is ready."""

    def __init__(self, message: str = INIT_MESSAGE) -> None:
        super().__init__(message)


class CrossOriginRedirectError(MCPError):
    """Rejects a redirect that leaves the endpoint's origin."""

    def __init__(self, message: str = CROSS_ORIGIN_REDIRECT_MESSAGE) -> None:
        super().__init__(message)


class AddressNotAllowedError(MCPError):
    """Rejects link-local, metadata and other special-use addresses."""

    def __init__(self, message: str = ADDRESS_NOT_ALLOWED_MESSAGE) -> None:
        super().__init__(message)


class AddressInvalidError(MCPError):
    """The dial address could not be split into host and port."""

    def __init__(self, message: str = ADDRESS_INVALID_MESSAGE) -> None:
        super().__init__(message)


class AddressResolveError(MCPError):
    """The dial hostname could not be resolved."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class RedirectLimitError(MCPError):
    """Too many redirects were followed."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class NotToolListError(MCPError):
    """A tools/list reply is not a JSON-RPC 2.0 result carrying a tools array."""

    def __init__(self, message: str = NOT_TOOL_LIST_MESSAGE) -> None:
        super().__init__(message)


class RequestError(MCPError):
    """An HTTP request could not be built, sent or completed."""


class ResponseError(MCPError):
    """An HTTP response could not be read."""


class DecodeError(MCPError):
    """A JSON-RPC envelope or result could not be decoded."""


class ToolError(MCPError):
    """A remote MCP tool returned isError or could not be called."""


class HTTPError(MCPError):
    """Returned when the MCP gateway answers with a non-2xx status.

    Keeps the WWW-Authenticate challenge so callers can start an OAuth
    discovery flow, and redacts credential-looking body fragments in __str__.
    """

    def __init__(
        self,
        status_code: int = 0,
        www_authenticate: str = "",
        retry_after: str = "",
        body: str = "",
    ) -> None:
        self.status_code = status_code
        self.www_authenticate = www_authenticate
        self.retry_after = retry_after
        self.body = body
        super().__init__(str(self))

    def __str__(self) -> str:
        body = (self.body or "").strip()
        if body == "":
            return f"gateway HTTP {self.status_code}"
        return f"gateway HTTP {self.status_code}: {redact_http_error_body(body)}"


class RPCError(MCPError):
    """Returned when the remote MCP server returns a JSON-RPC error object."""

    def __init__(self, code: int = 0, message: str = "", label: str = "") -> None:
        self.code = code
        self.message = message
        self.label = label
        super().__init__(f"mcp {label} error [{code}]: {message}")

    def __str__(self) -> str:
        return f"mcp {self.label} error [{self.code}]: {self.message}"


def redact_http_error_body(body: Any) -> str:
    """Redact bearer tokens and credential query/JSON parameters in a body."""
    text = body if isinstance(body, str) else str(body)
    text = HTTP_ERROR_BEARER_RE.sub("Bearer ***", text)
    text = HTTP_ERROR_PARAM_RE.sub(lambda match: match.group(1) + "***", text)
    if len(text) > 512:
        text = text[:512] + "…"
    return text


# Compatibility aliases for sentinel errors.
ErrInit = InitError
ErrCrossOriginRedirect = CrossOriginRedirectError
ErrAddressNotAllowed = AddressNotAllowedError
ErrNotToolList = NotToolListError

__all__ = [
    "ADDRESS_INVALID_MESSAGE",
    "ADDRESS_NOT_ALLOWED_MESSAGE",
    "CROSS_ORIGIN_REDIRECT_MESSAGE",
    "INIT_MESSAGE",
    "NOT_TOOL_LIST_MESSAGE",
    "REDIRECT_LIMIT_MESSAGE",
    "AddressInvalidError",
    "AddressNotAllowedError",
    "AddressResolveError",
    "CrossOriginRedirectError",
    "DecodeError",
    "ErrAddressNotAllowed",
    "ErrCrossOriginRedirect",
    "ErrInit",
    "ErrNotToolList",
    "HTTPError",
    "InitError",
    "MCPError",
    "NotToolListError",
    "RPCError",
    "RedirectLimitError",
    "RequestError",
    "ResponseError",
    "ToolError",
    "redact_http_error_body",
    "wrap_error",
]
