"""Per-user Git SSH key management."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase


def _credential_repo(server: Any) -> Any:
    store = getattr(server, "store", None) or getattr(server, "repo", None)
    if store is None:
        return None
    users = getattr(store, "users", None)
    return users if users is not None else store


class GitSSHKeysHandlers(HandlerBase):
    """Handler group for ``/api/users/:id/git-ssh-keys`` routes."""

    async def keys(self, request: Request) -> Response:
        return await self._respond_keys(request, mutate=None)

    async def save(self, request: Request) -> Response:
        return await self._respond_keys(request, mutate="save")

    async def remove(self, request: Request) -> Response:
        return await self._respond_keys(request, mutate="delete")

    async def _respond_keys(self, request: Request, mutate: str | None) -> Response:
        raw_id = str((request.path_params or {}).get("id", "") or "")
        try:
            user_id = int(raw_id)
        except ValueError:
            return gh.json_response({"error": "valid user id is required"}, 400)
        if user_id <= 0:
            return gh.json_response({"error": "valid user id is required"}, 400)
        current = await ac.request_user(request, False, self.server)
        if current is None or int(getattr(current, "id", 0) or 0) != user_id:
            return gh.json_response(
                {"error": "只能管理当前登录用户的 Git SSH 密钥"}, 403
            )
        repo = _credential_repo(self.server)
        if repo is None:
            return gh.json_response({"error": "存储不可用"}, 500)
        if mutate == "save":
            failed = await self._put(request, repo, user_id)
            if failed is not None:
                return failed
        elif mutate == "delete":
            key_id = str((request.path_params or {}).get("keyID", "") or "")
            try:
                await gh.await_maybe(repo.delete_git_ssh_key(user_id, key_id))
            except Exception as exc:
                return gh.respond(exc)
        try:
            keys = await gh.await_maybe(repo.git_ssh_key_descriptions(user_id))
        except Exception as exc:
            return gh.respond(exc)
        response = gh.json_response(list(keys or []))
        response.headers["cache-control"] = "no-store"
        return response

    async def _put(self, request: Request, repo: Any, user_id: int) -> Response | None:
        from hhcortex.domain import git_ssh
        from hhcortex.repo.git_credentials import (
            GitSSHKeyExistsError,
            RecordNotFoundError,
        )

        try:
            data = await gh.decode_limit(request, None, 32 << 10)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        raw_id = data.get("id", "")
        raw_host = data.get("host", "")
        raw_name = data.get("name", "")
        raw_key = data.get("privateKey", "")
        existing_id = "" if raw_id is None else str(raw_id)
        host_input = "" if raw_host is None else str(raw_host)
        name_input = "" if raw_name is None else str(raw_name)
        private_key_input = "" if raw_key is None else str(raw_key)
        try:
            host = git_ssh.ssh_host_scope(host_input)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        name = name_input.strip()
        if name == "" or len(name) > 80:
            return gh.json_response(
                {"error": "请输入 1 到 80 个字符的密钥名称"}, 400
            )
        private_key = private_key_input.strip()
        if private_key != "":
            try:
                private_key = git_ssh.normalize_ssh_private_key(private_key)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        try:
            await gh.await_maybe(
                repo.save_git_ssh_key(user_id, existing_id, host, name, private_key)
            )
        except Exception as exc:
            message = str(exc)
            if isinstance(exc, git_ssh.DomainError) or type(exc) is git_ssh.DomainError:
                if message.startswith("未配置 Git SSH 密钥"):
                    return gh.json_response({"error": "添加密钥时请粘贴私钥"}, 400)
                return gh.json_response({"error": message}, 400)
            if type(getattr(exc, "cause", None)).__name__ == "DomainError":
                return gh.json_response({"error": message}, 400)
            if isinstance(exc, GitSSHKeyExistsError):
                return gh.json_response({"error": message}, 409)
            if isinstance(exc, RecordNotFoundError):
                return gh.json_response({"error": "此主机的密钥已不存在"}, 404)
            return gh.respond(exc)
        return None


def get_git_ssh_keys_handlers(server: Any) -> GitSSHKeysHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("git_ssh_keys")
    if existing is None:
        existing = GitSSHKeysHandlers(server)
        handlers["git_ssh_keys"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_git_ssh_keys_handlers(server)
    server.get("/api/users/:id/git-ssh-keys", h.keys)
    server.put("/api/users/:id/git-ssh-keys", h.save)
    server.delete("/api/users/:id/git-ssh-keys/:keyID", h.remove)


__all__ = [
    "GitSSHKeysHandlers",
    "get_git_ssh_keys_handlers",
    "register_routes",
]