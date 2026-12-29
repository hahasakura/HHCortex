"""Signed session cookies and the auth user identity payload."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any

_ZERO_TIME = "0001-01-01T00:00:00Z"


@dataclass
class AuthUser:
    """Currently signed-in employee identity stored in the session cookie."""

    id: int = 0
    staff_id: int = 0
    login_name: str = ""
    chinese_name: str = ""
    dept_id: int = 0
    dept_name: str = ""
    is_guest: bool = False
    is_platform_admin: bool = False
    auth_time: str = _ZERO_TIME
    avatar_url: str = ""

    def to_wire(self) -> dict[str, Any]:
        """Serialize with wire field names and omit empty values."""
        out: dict[str, Any] = {
            "id": self.id,
            "staffId": self.staff_id,
            "loginName": self.login_name,
            "chineseName": self.chinese_name,
            "deptId": self.dept_id,
            "deptName": self.dept_name,
            "isGuest": self.is_guest,
        }
        if self.is_platform_admin:
            out["isPlatformAdmin"] = True
        out["authTime"] = self.auth_time or _ZERO_TIME
        if self.avatar_url:
            out["avatarUrl"] = self.avatar_url
        return out

    def to_domain(self: AuthUser | None) -> Any:
        """Convert to the persisted domain.User, handling a missing input safely."""
        from hhcortex.domain.models import User

        if self is None:
            return User()
        return User(
            id=self.id,
            staff_id=self.staff_id,
            login_name=self.login_name,
            chinese_name=self.chinese_name,
            dept_id=self.dept_id,
            dept_name=self.dept_name,
        )

    @classmethod
    def from_wire(cls, data: dict[str, Any]) -> AuthUser:
        return cls(
            id=int(data.get("id") or 0),
            staff_id=int(data.get("staffId") or 0),
            login_name=str(data.get("loginName") or ""),
            chinese_name=str(data.get("chineseName") or ""),
            dept_id=int(data.get("deptId") or 0),
            dept_name=str(data.get("deptName") or ""),
            is_guest=bool(data.get("isGuest")),
            is_platform_admin=bool(data.get("isPlatformAdmin")),
            auth_time=str(data.get("authTime") or _ZERO_TIME),
            avatar_url=str(data.get("avatarUrl") or ""),
        )


@dataclass
class IOAAuthData:
    """IOAAuthData 包含企业 SSO 发放的票据与员工核心信息。"""

    key: str = ""
    expiration: str = ""
    is_persistent: bool = False
    issue_date: str = ""
    staff_id: int = 0
    login_name: str = ""
    chinese_name: str = ""
    dept_id: int = 0
    dept_name: str = ""
    version: int = 0
    token: str = ""
    ticket: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {
            "Key": self.key,
            "Expiration": self.expiration,
            "IsPersistent": self.is_persistent,
            "IssueDate": self.issue_date,
            "StaffId": self.staff_id,
            "LoginName": self.login_name,
            "ChineseName": self.chinese_name,
            "DeptId": self.dept_id,
            "DeptName": self.dept_name,
            "Version": self.version,
            "Token": self.token,
            "Ticket": self.ticket,
        }

    @classmethod
    def from_wire(cls, data: dict[str, Any]) -> IOAAuthData:
        return cls(
            key=str(data.get("Key") or ""),
            expiration=str(data.get("Expiration") or ""),
            is_persistent=bool(data.get("IsPersistent")),
            issue_date=str(data.get("IssueDate") or ""),
            staff_id=int(data.get("StaffId") or 0),
            login_name=str(data.get("LoginName") or ""),
            chinese_name=str(data.get("ChineseName") or ""),
            dept_id=int(data.get("DeptId") or 0),
            dept_name=str(data.get("DeptName") or ""),
            version=int(data.get("Version") or 0),
            token=str(data.get("Token") or ""),
            ticket=str(data.get("Ticket") or ""),
        )


@dataclass
class IOAAuthResponse:
    """IOAAuthResponse 是企业 SSO AccessToken 接口的响应结构。"""

    ret: int = 0
    err_code: int = 0
    err_msg: str = ""
    stack_trace: str = ""
    data: IOAAuthData | None = field(default=None)

    def to_wire(self) -> dict[str, Any]:
        return {
            "Ret": self.ret,
            "ErrCode": self.err_code,
            "ErrMsg": self.err_msg,
            "StackTrace": self.stack_trace,
            "Data": self.data.to_wire() if self.data is not None else None,
        }

    @classmethod
    def from_wire(cls, payload: Any) -> IOAAuthResponse:
        if not isinstance(payload, dict):
            raise TypeError("json: cannot unmarshal auth response")
        raw_data = payload.get("Data")
        data: IOAAuthData | None = None
        if isinstance(raw_data, dict):
            data = IOAAuthData.from_wire(raw_data)
        return cls(
            ret=int(payload.get("Ret") or 0),
            err_code=int(payload.get("ErrCode") or 0),
            err_msg=str(payload.get("ErrMsg") or ""),
            stack_trace=str(payload.get("StackTrace") or ""),
            data=data,
        )


def go_json_marshal(value: Any) -> str:
    """Compact JSON escaping that keeps UTF-8 and escapes HTML characters."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _sign(payload_b64: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256)
    return mac.hexdigest()


def sign_user(user: AuthUser | None, secret: str) -> str:
    """Build the signed session cookie value base64url(payload).hex(hmac)."""
    if user is None:
        raise ValueError("user is nil")
    payload = go_json_marshal(user.to_wire()).encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{b64_payload}.{_sign(b64_payload, secret)}"


def parse_signed_user(token: str, secret: str) -> AuthUser:
    """Verify and decode a session value produced by sign_user."""
    parts = token.split(".")
    if len(parts) != 2:
        raise ValueError("invalid token format")
    b64_payload, signature = parts
    expected = _sign(b64_payload, secret)
    if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
        raise ValueError("invalid token signature")
    padded = b64_payload + "=" * (-len(b64_payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as err:
        raise ValueError(str(err)) from None
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TypeError("json: cannot unmarshal into auth.User")
    return AuthUser.from_wire(data)