"""Antigravity runner login discovery, refresh persistence, and keyring access."""

from __future__ import annotations

import base64
import binascii
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

ANTIGRAVITY_TOKEN_FILE = "antigravity-oauth-token"
antigravityTokenFile = ANTIGRAVITY_TOKEN_FILE
MAX_ANTIGRAVITY_LOGIN_BYTES = 1 << 20
ANTIGRAVITY_KEYRING_MU = threading.Lock()
antigravityKeyringMu = ANTIGRAVITY_KEYRING_MU


@dataclass
class antigravity_token:
    access: str = ""
    refresh: str = ""
    type: bytes | None = None
    expiry: bytes | None = None

    @property
    def Access(self) -> str:
        return self.access

    @property
    def Refresh(self) -> str:
        return self.refresh

    @property
    def Type(self) -> bytes | None:
        return self.type

    @property
    def Expiry(self) -> bytes | None:
        return self.expiry


antigravityToken = antigravity_token


@dataclass
class antigravity_login:
    auth_method: str = ""
    email: str = ""
    id_token: str = ""
    token: antigravity_token | None = None

    def __post_init__(self) -> None:
        if self.token is None:
            self.token = antigravity_token()

    @property
    def AuthMethod(self) -> str:
        return self.auth_method

    @property
    def Email(self) -> str:
        return self.email

    @property
    def IDToken(self) -> str:
        return self.id_token

    @property
    def Token(self) -> antigravity_token:
        return self.token  # type: ignore[return-value]


antigravityLogin = antigravity_login


def _reject_constant(value: str) -> Any:
    raise ValueError("invalid JSON constant: " + value)


def _json_loads_strict(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_constant)


def _valid_json(data: bytes) -> bool:
    try:
        _json_loads_strict(data.decode("utf-8", errors="replace"))
        return True
    except (ValueError, RecursionError):
        return False


def _string_field(obj: dict[str, Any], key: str) -> str:
    if key not in obj:
        return ""
    value = obj[key]
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid Antigravity login")
    return value


def _raw_field(obj: dict[str, Any], key: str) -> bytes | None:
    if key not in obj:
        return None
    value = obj[key]
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid Antigravity login") from exc
    return text.encode("utf-8")


def parse_antigravity_login(data: bytes) -> antigravity_login:
    if isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = bytes(data or b"")
    if len(raw) > MAX_ANTIGRAVITY_LOGIN_BYTES:
        raise ValueError("invalid Antigravity login")
    try:
        parsed = _json_loads_strict(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError, UnicodeError) as exc:
        raise ValueError("invalid Antigravity login") from exc
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ValueError("invalid Antigravity login")
    auth_method = _string_field(parsed, "auth_method")
    email = _string_field(parsed, "id_token_email")
    id_token = _string_field(parsed, "id_token")
    token_value = parsed.get("token")
    if token_value is not None and not isinstance(token_value, dict):
        raise ValueError("invalid Antigravity login")
    token_obj = token_value if isinstance(token_value, dict) else {}
    access = _string_field(token_obj, "access_token")
    refresh = _string_field(token_obj, "refresh_token")
    if refresh == "":
        raise ValueError("invalid Antigravity login")
    token = antigravity_token(
        access=access,
        refresh=refresh,
        type=_raw_field(token_obj, "token_type"),
        expiry=_raw_field(token_obj, "expiry"),
    )
    return antigravity_login(
        auth_method=auth_method,
        email=email,
        id_token=id_token,
        token=token,
    )


ParseAntigravityLogin = parse_antigravity_login
parseAntigravityLogin = parse_antigravity_login


def _raw_url_decode(segment: str) -> bytes:
    if segment == "":
        return b""
    if "=" in segment or len(segment) % 4 == 1:
        raise ValueError("invalid base64")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    if any(ch not in allowed for ch in segment):
        raise ValueError("invalid base64")
    try:
        return base64.urlsafe_b64decode((segment + "=" * (-len(segment) % 4)).encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("invalid base64") from exc


def _login_email(login: antigravity_login) -> str:
    if login.email != "":
        return login.email.strip().lower()
    parts = login.id_token.split(".")
    if len(parts) != 3:
        return ""
    try:
        payload = _raw_url_decode(parts[1])
        claims = _json_loads_strict(payload.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError, UnicodeError):
        return ""
    if not isinstance(claims, dict):
        return ""
    email = claims.get("email")
    if email is None:
        return ""
    if not isinstance(email, str):
        return ""
    return email.strip().lower()


def same_antigravity_login(before: bytes, after: bytes) -> bool:
    try:
        a = parse_antigravity_login(before)
    except ValueError:
        return False
    try:
        b = parse_antigravity_login(after)
    except ValueError:
        return False
    token_a = a.token or antigravity_token()
    token_b = b.token or antigravity_token()
    if a.auth_method != b.auth_method or token_a.refresh != token_b.refresh:
        return False
    a_email = _login_email(a)
    b_email = _login_email(b)
    if a_email != "" and b_email != "":
        return a_email == b_email
    return token_a.refresh == token_b.refresh


SameAntigravityLogin = same_antigravity_login
sameAntigravityLogin = same_antigravity_login


def antigravity_uses_file_storage() -> bool:
    for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "WSL_DISTRO_NAME", "WSL_INTEROP"):
        if (os.environ.get(key) or "") != "":
            return True
    if sys.platform.startswith("linux"):
        if (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or "") == "":
            return True
        for path in ("/.dockerenv", "/run/.containerenv"):
            try:
                os.stat(path)
                return True
            except OSError:
                continue
    return False


AntigravityUsesFileStorage = antigravity_uses_file_storage
antigravityUsesFileStorage = antigravity_uses_file_storage


def _user_home_dir() -> str:
    home = (os.environ.get("HOME") or "").strip()
    if home != "":
        return home
    home = os.path.expanduser("~")
    if home == "" or home == "~":
        raise OSError("cannot determine home directory")
    return home


def _read_runner_login_file(directory: str, name: str) -> bytes:
    if directory == "":
        raise FileNotFoundError(directory)
    path = os.path.join(directory, name)
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ANTIGRAVITY_LOGIN_BYTES:
        raise ValueError("invalid login file")
    with open(path, "rb") as handle:
        data = handle.read(MAX_ANTIGRAVITY_LOGIN_BYTES + 1)
    if len(data) > MAX_ANTIGRAVITY_LOGIN_BYTES or not _valid_json(data):
        raise ValueError("invalid login file")
    return data


ReadAntigravityRunnerLoginFile = _read_runner_login_file


def _replace_runner_login_file(directory: str, name: str, original: bytes, refreshed: bytes) -> None:
    if directory == "":
        return
    path = os.path.join(directory, name)
    try:
        current = _read_runner_login_file(directory, name)
    except Exception:
        return
    if current != original:
        return
    fd, tmp_path = tempfile.mkstemp(prefix="." + name + ".refresh-", dir=directory)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            os.close(fd)
            raise
        with os.fdopen(fd, "wb") as handle:
            handle.write(refreshed)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            current = _read_runner_login_file(directory, name)
        except Exception:
            return
        if current != original:
            return
        os.replace(tmp_path, path)
        if os.name == "posix":
            try:
                dir_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        return
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


ReplaceAntigravityRunnerLoginFile = _replace_runner_login_file


def read_antigravity_runner_login() -> tuple[bytes, Any]:
    if antigravity_uses_file_storage():
        home = _user_home_dir()
        directory = os.path.join(home, ".gemini", "antigravity-cli")
        original = _read_runner_login_file(directory, ANTIGRAVITY_TOKEN_FILE)
        parse_antigravity_login(original)

        def keep(refreshed: bytes) -> None:
            if isinstance(refreshed, str):
                refreshed = refreshed.encode("utf-8")
            raw = bytes(refreshed)
            if raw == original:
                return
            if not same_antigravity_login(original, raw):
                raise ValueError("refreshed Antigravity login belongs to a different account")
            try:
                current = _read_runner_login_file(directory, ANTIGRAVITY_TOKEN_FILE)
            except Exception:
                return
            if current != original:
                return
            from .runner_login_antigravity_identity import canonical_antigravity_refresh

            canonical = canonical_antigravity_refresh(original, raw)
            if canonical is None:
                return
            _replace_runner_login_file(directory, ANTIGRAVITY_TOKEN_FILE, original, canonical)
            return

        return original, keep
    return antigravity_keyring_login(read_antigravity_keyring, write_antigravity_keyring)


ReadAntigravityRunnerLogin = read_antigravity_runner_login
readAntigravityRunnerLogin = read_antigravity_runner_login


def antigravity_keyring_login(read: Any, write: Any) -> tuple[bytes, Any]:
    try:
        stored = read()
    except Exception:
        raise ValueError("cannot read Antigravity system credentials") from None
    if isinstance(stored, (bytes, bytearray)):
        original = bytes(stored)
    else:
        original = str(stored).encode("utf-8")
    parse_antigravity_login(original)

    def keep(refreshed: bytes) -> None:
        if isinstance(refreshed, str):
            refreshed = refreshed.encode("utf-8")
        raw = bytes(refreshed)
        if raw == original:
            return
        if not same_antigravity_login(original, raw):
            raise ValueError("refreshed Antigravity login belongs to a different account")
        with ANTIGRAVITY_KEYRING_MU:
            try:
                current = read()
            except Exception:
                return
            if current != stored:
                return
            from .runner_login_antigravity_identity import canonical_antigravity_refresh

            canonical = canonical_antigravity_refresh(original, raw)
            if canonical is None:
                return
            try:
                current = read()
            except Exception:
                return
            if current != stored:
                return
            try:
                write(canonical.decode("utf-8"))
            except Exception as exc:
                raise ValueError(
                    "cannot save refreshed Antigravity system credentials"
                ) from exc
            return

    return original, keep


AntigravityKeyringLogin = antigravity_keyring_login
antigravityKeyringLogin = antigravity_keyring_login


def read_antigravity_keyring() -> str:
    if sys.platform != "darwin":
        import keyring  # type: ignore[import-not-found]

        getter = getattr(keyring, "get_password", None)
        if callable(getter):
            value = getter("gemini", "antigravity")
        else:
            legacy = getattr(keyring, "get", None)
            if not callable(legacy):
                raise RuntimeError("keyring unavailable")
            value = legacy("gemini", "antigravity")
        if value is None:
            raise RuntimeError("secret not found")
        return str(value)
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", "gemini", "-a", "antigravity", "-w"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot read Antigravity keychain item") from exc
    if result.returncode != 0:
        raise ValueError("cannot read Antigravity keychain item")
    data = result.stdout or b""
    value = data.decode("utf-8", errors="replace").strip()
    if value.startswith("go-keyring-base64:"):
        encoded = value[len("go-keyring-base64:") :]
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True).decode("utf-8", errors="replace")
        except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
            raise ValueError(str(exc)) from exc
    if value.startswith("go-keyring-encoded:"):
        encoded = value[len("go-keyring-encoded:") :]
        if len(encoded) % 2 != 0 or any(ch not in "0123456789abcdefABCDEF" for ch in encoded):
            raise ValueError("invalid byte")
        try:
            return bytes.fromhex(encoded).decode("utf-8", errors="replace")
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
    return value


ReadAntigravityKeyring = read_antigravity_keyring
readAntigravityKeyring = read_antigravity_keyring


def write_antigravity_keyring(value: str) -> None:
    if sys.platform != "darwin":
        import keyring  # type: ignore[import-not-found]

        setter = getattr(keyring, "set_password", None)
        if callable(setter):
            setter("gemini", "antigravity", value)
        else:
            legacy = getattr(keyring, "set", None)
            if not callable(legacy):
                raise RuntimeError("keyring unavailable")
            legacy("gemini", "antigravity", value)
        return
    encoded = "go-keyring-base64:" + base64.b64encode(str(value).encode("utf-8")).decode("ascii")
    command = "add-generic-password -U -s gemini -a antigravity -w " + encoded + "\n"
    if len(command.encode("utf-8")) > 4000:
        raise ValueError("Antigravity keychain item is too large")
    try:
        result = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=command.encode("utf-8"),
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot update Antigravity keychain item") from exc
    if result.returncode != 0:
        raise ValueError("cannot update Antigravity keychain item")
    return


WriteAntigravityKeyring = write_antigravity_keyring
writeAntigravityKeyring = write_antigravity_keyring


__all__ = [
    "ANTIGRAVITY_KEYRING_MU",
    "ANTIGRAVITY_TOKEN_FILE",
    "AntigravityKeyringLogin",
    "AntigravityUsesFileStorage",
    "ReadAntigravityKeyring",
    "ReadAntigravityRunnerLogin",
    "SameAntigravityLogin",
    "WriteAntigravityKeyring",
    "antigravityKeyringLogin",
    "antigravityKeyringMu",
    "antigravityLogin",
    "antigravityToken",
    "antigravityTokenFile",
    "antigravityUsesFileStorage",
    "antigravity_keyring_login",
    "antigravity_login",
    "antigravity_token",
    "parseAntigravityLogin",
    "parse_antigravity_login",
    "readAntigravityKeyring",
    "readAntigravityRunnerLogin",
    "read_antigravity_keyring",
    "read_antigravity_runner_login",
    "sameAntigravityLogin",
    "same_antigravity_login",
    "writeAntigravityKeyring",
    "write_antigravity_keyring",
]