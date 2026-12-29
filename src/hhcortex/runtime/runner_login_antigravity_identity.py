"""Antigravity refresh identity verification and canonical login refresh."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import io
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

ANTIGRAVITY_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
ANTIGRAVITY_IDENTITY_TIMEOUT = 8.0
ANTIGRAVITY_IDENTITY_MAX_BODY = 64 << 10
MAX_IDENTITY_BODY_BYTES = ANTIGRAVITY_IDENTITY_MAX_BODY


@dataclass
class antigravity_identity:
    subject: str = ""
    email: str = ""
    verified: bool = False


antigravityIdentity = antigravity_identity


class _IdentityRequest:
    """Minimal GET request compatible with identity fixtures."""

    def __init__(self, access: str) -> None:
        self.method = "GET"
        self.url = ANTIGRAVITY_USERINFO_URL
        self.headers: dict[str, str] = {"Authorization": "Bearer " + access}

    @property
    def Header(self) -> dict[str, str]:
        return self.headers

    @property
    def full_url(self) -> str:
        return self.url

    def header(self, name: str) -> str:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return ""

    def get_header(self, name: str) -> str:
        return self.header(name)

    def getheader(self, name: str) -> str:
        return self.header(name)


class _IdentityResponse:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self.status_code = status
        self._body = io.BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._body.read(size)

    def close(self) -> None:
        self._body.close()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _default_identity_request(access: str) -> _IdentityResponse:
    request = urllib.request.Request(
        ANTIGRAVITY_USERINFO_URL,
        headers={"Authorization": "Bearer " + access},
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        response = opener.open(request, timeout=ANTIGRAVITY_IDENTITY_TIMEOUT)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(MAX_IDENTITY_BODY_BYTES + 1)
        except Exception:
            body = b""
        return _IdentityResponse(int(getattr(exc, "code", 0) or 0), bytes(body or b""))
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", None)
    if status is None and hasattr(response, "getcode"):
        status = response.getcode()
    raw = b""
    try:
        raw = response.read(MAX_IDENTITY_BODY_BYTES + 1)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    return _IdentityResponse(int(status or 0), bytes(raw or b""))


class _DefaultIdentityClient:
    def do(self, request: Any) -> _IdentityResponse:
        access = ""
        headers = getattr(request, "headers", None)
        if isinstance(headers, dict):
            for key, value in headers.items():
                if str(key).lower() == "authorization":
                    text = str(value or "")
                    if text.lower().startswith("bearer "):
                        access = text[7:]
        return _default_identity_request(access)

    Do = do


_DEFAULT_ANTIGRAVITY_IDENTITY_CLIENT = _DefaultIdentityClient()
antigravityIdentityClient: Any = _DEFAULT_ANTIGRAVITY_IDENTITY_CLIENT
antigravity_identity_client: Any = _DEFAULT_ANTIGRAVITY_IDENTITY_CLIENT


def _resolve_identity_client() -> Any:
    if antigravityIdentityClient is not _DEFAULT_ANTIGRAVITY_IDENTITY_CLIENT:
        return antigravityIdentityClient
    if antigravity_identity_client is not _DEFAULT_ANTIGRAVITY_IDENTITY_CLIENT:
        return antigravity_identity_client
    return _DEFAULT_ANTIGRAVITY_IDENTITY_CLIENT


def _set_identity_client(client: Any) -> None:
    """Test helper keeping both exported aliases in sync."""
    global antigravityIdentityClient, antigravity_identity_client
    antigravityIdentityClient = client
    antigravity_identity_client = client


def _json_loads_go(text: str) -> Any:
    def _reject_constant(value: str) -> Any:
        raise ValueError("invalid JSON constant: " + value)

    return json.loads(text, parse_constant=_reject_constant)


def _decode_identity_bytes(data: bytes) -> antigravity_identity:
    try:
        parsed = _json_loads_go(bytes(data).decode("utf-8", errors="replace"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid identity JSON") from exc
    if parsed is None:
        return antigravity_identity()
    if not isinstance(parsed, dict):
        raise ValueError("invalid identity JSON")
    subject = parsed.get("sub")
    email = parsed.get("email")
    verified = parsed.get("email_verified")
    if subject is not None and not isinstance(subject, str):
        raise ValueError("invalid identity JSON")
    if email is not None and not isinstance(email, str):
        raise ValueError("invalid identity JSON")
    if verified is not None and not isinstance(verified, bool):
        raise ValueError("invalid identity JSON")
    return antigravity_identity(
        subject=subject if isinstance(subject, str) else "",
        email=email if isinstance(email, str) else "",
        verified=bool(verified) if isinstance(verified, bool) else False,
    )


def _body_to_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    read = getattr(value, "read", None)
    if callable(read):
        try:
            data = read(MAX_IDENTITY_BODY_BYTES + 1)
        except TypeError:
            data = read()
        if isinstance(data, str):
            return data.encode("utf-8")
        return bytes(data or b"")
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    raise ValueError("unsupported identity response body")


def _response_status(response: Any) -> int:
    for name in ("status_code", "status", "code"):
        value = getattr(response, name, None)
        if value is None:
            continue
        if callable(value):
            value = value()
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        try:
            return int(getcode() or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _consume_identity_response(response: Any) -> tuple[int, bytes]:
    if isinstance(response, (tuple, list)):
        if len(response) < 2:
            raise ValueError("invalid identity response")
        status_raw, body_raw = response[0], response[1]
        if callable(status_raw):
            status_raw = status_raw()
        status = int(status_raw or 0)
        return status, _body_to_bytes(body_raw)
    status = _response_status(response)
    body_value = getattr(response, "body", None)
    if body_value is not None:
        body = _body_to_bytes(body_value)
    else:
        read = getattr(response, "read", None)
        if callable(read):
            try:
                data = read(MAX_IDENTITY_BODY_BYTES + 1)
            except TypeError:
                data = read()
            body = _body_to_bytes(data)
        else:
            body = b""
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
    return status, body


def google_runner_identity(access: str) -> antigravity_identity:
    if access == "":
        raise ValueError("Antigravity access token missing")
    request = _IdentityRequest(access)
    client = _resolve_identity_client()
    try:
        method = getattr(client, "do", None)
        if not callable(method):
            method = getattr(client, "Do", None)
        if callable(method):
            response = method(request)
        elif callable(client):
            response = client(request)
        else:
            raise RuntimeError("identity client unavailable")
    except Exception as exc:
        raise ValueError(
            "Antigravity identity verification unavailable; host login retained"
        ) from exc
    try:
        status, data = _consume_identity_response(response)
        if (
            len(data) > ANTIGRAVITY_IDENTITY_MAX_BODY
            or status != 200
            or not data
        ):
            raise ValueError("cannot verify refreshed Antigravity identity; host login retained")
        identity = _decode_identity_bytes(data)
    except ValueError as exc:
        if "cannot verify refreshed Antigravity identity; host login retained" in str(exc):
            raise
        raise ValueError(
            "cannot verify refreshed Antigravity identity; host login retained"
        ) from exc
    except Exception as exc:
        raise ValueError(
            "cannot verify refreshed Antigravity identity; host login retained"
        ) from exc
    if identity.subject == "":
        raise ValueError("cannot verify refreshed Antigravity identity; host login retained")
    return identity


def _login_field(login: Any, *names: str, default: Any = "") -> Any:
    if isinstance(login, dict):
        for name in names:
            if name in login:
                return login[name]
        return default
    for name in names:
        if hasattr(login, name):
            value = getattr(login, name)
            if value is not None:
                return value
    return default


def _token_field(login: Any, *names: str, default: Any = "") -> Any:
    token = _login_field(login, "token", "Token", default=None)
    if token is None:
        return default
    if isinstance(token, dict):
        for name in names:
            if name in token:
                return token[name]
        return default
    for name in names:
        if hasattr(token, name):
            value = getattr(token, name)
            if value is not None:
                return value
    return default


def _strict_raw_url_decode(segment: str) -> bytes:
    if segment == "":
        return b""
    if "=" in segment:
        raise ValueError("invalid base64")
    if len(segment) % 4 == 1:
        raise ValueError("invalid base64")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    if any(ch not in allowed for ch in segment):
        raise ValueError("invalid base64")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("invalid base64") from exc


def verify_antigravity_refresh_identity(before: Any, access: str) -> None:
    identity = google_runner_identity(access)
    trusted_email = str(_login_field(before, "email", "id_token_email", "Email") or "")
    trusted_subject = ""
    id_token = str(_login_field(before, "id_token", "IDToken", "idToken") or "")
    parts = id_token.split(".")
    if len(parts) == 3:
        try:
            payload = _strict_raw_url_decode(parts[1])
            claims = _decode_identity_bytes(payload)
        except ValueError:
            claims = None
        if claims is not None:
            trusted_subject = claims.subject
            if trusted_email == "":
                trusted_email = claims.email
    if trusted_subject != "":
        if identity.subject != trusted_subject:
            raise ValueError("Antigravity account changed; host login retained")
        return
    if trusted_email != "":
        if (
            not identity.verified
            or identity.email.strip().casefold() != trusted_email.strip().casefold()
        ):
            raise ValueError("Antigravity account changed; host login retained")
        return
    baseline_access = str(_token_field(before, "access", "access_token", "Access") or "")
    baseline = google_runner_identity(baseline_access)
    if baseline.subject != identity.subject:
        raise ValueError("Antigravity account changed; host login retained")


_RFC3339_PATTERN = (
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)


def _parse_rfc3339_expiry(value: Any) -> dt.datetime | None:
    import re

    if not isinstance(value, str):
        return None
    match = re.match(_RFC3339_PATTERN, value)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    fraction = match.group(7) or ""
    zone = match.group(8)
    micro = int((fraction + "000000")[:6]) if fraction else 0
    if zone == "Z":
        tz = dt.UTC
    else:
        sign = 1 if zone[0] == "+" else -1
        offset_hours = int(zone[1:3])
        offset_minutes = int(zone[4:6])
        if offset_hours > 23 or offset_minutes > 59:
            return None
        tz = dt.timezone(sign * dt.timedelta(hours=offset_hours, minutes=offset_minutes))
    try:
        return dt.datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
    except ValueError:
        return None


def _raw_json_value(raw: bytes | None) -> Any:
    if raw is None:
        return _MISSING
    try:
        text = bytes(raw).decode("utf-8", errors="replace")
        return _json_loads_go(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON") from exc


_MISSING = object()


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def canonical_antigravity_refresh(original: bytes, refreshed: bytes) -> bytes | None:
    from .runner_login_antigravity import parse_antigravity_login

    before = parse_antigravity_login(original)
    after = parse_antigravity_login(refreshed)
    before_refresh = str(_token_field(before, "refresh", "refresh_token", "Refresh") or "")
    after_refresh = str(_token_field(after, "refresh", "refresh_token", "Refresh") or "")
    if before_refresh != after_refresh:
        raise ValueError("Antigravity refresh token changed; host login retained")
    before_access = str(_token_field(before, "access", "access_token", "Access") or "")
    after_access = str(_token_field(after, "access", "access_token", "Access") or "")
    if before_access == after_access:
        return None
    expiry_bytes = _token_raw_value(after, "expiry")
    if expiry_bytes is None:
        raise ValueError("invalid Antigravity access token expiry; host login retained")
    try:
        expiry_value = _raw_json_value(expiry_bytes)
    except ValueError:
        raise ValueError("invalid Antigravity access token expiry; host login retained") from None
    if expiry_value is None:
        raise ValueError("invalid Antigravity access token expiry; host login retained")
    parsed_expiry = _parse_rfc3339_expiry(expiry_value)
    if parsed_expiry is None or not parsed_expiry.astimezone(dt.UTC) > dt.datetime.now(dt.UTC):
        raise ValueError("invalid Antigravity access token expiry; host login retained")
    type_present = _token_raw_present(after, "type")
    if type_present:
        type_raw = _token_raw_value(after, "type")
        try:
            type_value = _raw_json_value(type_raw)
        except ValueError:
            raise ValueError("invalid Antigravity token type; host login retained") from None
        if type_value is None or not isinstance(type_value, str) or type_value.casefold() != "bearer":
            raise ValueError("invalid Antigravity token type; host login retained")
    verify_antigravity_refresh_identity(before, after_access)
    try:
        host = _json_loads_go(bytes(original).decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        raise ValueError("invalid Antigravity token") from None
    if not isinstance(host, dict):
        raise ValueError("invalid Antigravity token")
    token = host.get("token")
    if not isinstance(token, dict):
        raise ValueError("invalid Antigravity token")
    token["access_token"] = after_access
    token["expiry"] = expiry_value
    if type_present:
        token["token_type"] = "Bearer"
    host["token"] = token
    return _go_json_marshal(host).encode("utf-8")


def _token_raw_present(login: Any, field: str) -> bool:
    token = _login_field(login, "token", "Token", default=None)
    if token is None:
        return False
    if isinstance(token, dict):
        key = {"type": "token_type", "expiry": "expiry"}.get(field, field)
        return key in token or field in token
    if field == "type":
        names = ("type", "token_type", "Type", "TokenType")
    else:
        names = ("expiry", "Expiry")
    for name in names:
        if hasattr(token, name):
            value = getattr(token, name)
            if value is not None:
                return True
    return False


def _token_raw_value(login: Any, field: str) -> bytes | None:
    token = _login_field(login, "token", "Token", default=None)
    if token is None:
        return None
    if isinstance(token, dict):
        key = {"type": "token_type", "expiry": "expiry"}.get(field, field)
        value = token.get(key, token.get(field))
    else:
        names = (
            ("type", "token_type", "Type", "TokenType")
            if field == "type"
            else ("expiry", "Expiry")
        )
        value = None
        for name in names:
            if hasattr(token, name):
                value = getattr(token, name)
                break
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.encode("utf-8")


__all__ = [
    "ANTIGRAVITY_IDENTITY_MAX_BODY",
    "ANTIGRAVITY_IDENTITY_TIMEOUT",
    "ANTIGRAVITY_USERINFO_URL",
    "MAX_IDENTITY_BODY_BYTES",
    "antigravityIdentity",
    "antigravityIdentityClient",
    "antigravity_identity",
    "antigravity_identity_client",
    "canonical_antigravity_refresh",
    "google_runner_identity",
    "verify_antigravity_refresh_identity",
]