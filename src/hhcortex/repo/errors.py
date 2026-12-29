"""Shared repo-level sentinel errors.

Handlers map these exception classes directly with ``except``; exception identity is shared across modules.
"""

from __future__ import annotations


class RunLeaseLostError(Exception):
    """Run lease ownership or generation changed."""

    def __init__(self) -> None:
        super().__init__("run lease ownership or generation changed")


class RunDecisionStaleError(Exception):
    """Stale run decision error."""

    def __init__(self) -> None:
        super().__init__("run changed before the decision was committed")


class RunLeaseHeldError(Exception):
    """Run lease held error."""

    def __init__(self) -> None:
        super().__init__("run lease is held by another instance")


class RunWorkspaceBoundError(Exception):
    """Run workspace bound error."""

    def __init__(self) -> None:
        super().__init__("run workspace is already bound to another host path")


class WorkspaceInUseError(Exception):
    """Workspace in use error; wraps a specific reason when given."""

    DEFAULT_MESSAGE = "工作区正在使用或保存，请稍后重试"

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class BusinessDomainNotFoundError(Exception):
    """A business domain row does not exist."""

    def __init__(self, domain_id: str = "") -> None:
        super().__init__("业务域不存在")
        self.domain_id = domain_id


class BusinessDomainConflictError(Exception):
    def __init__(self) -> None:
        super().__init__("业务域配置已变化，请刷新后重试")


class BusinessAssignmentForbiddenError(Exception):
    def __init__(self) -> None:
        super().__init__("项目 Owner 或归属已变化，当前用户不能设置首次归属")


class BusinessAssignmentConflictError(Exception):
    def __init__(self) -> None:
        super().__init__("项目归属已变化，请刷新后重试")


def _mysql_error_number(err: BaseException) -> int | None:
    """Extract a MySQL error number from a driver error, wrapper or compatibility exception."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        orig = getattr(current, "orig", current)
        args = getattr(orig, "args", ()) or ()
        if args and isinstance(args[0], int):
            return args[0]
        errno = getattr(orig, "errno", None)
        if isinstance(errno, int):
            return errno
        current = current.__cause__ or current.__context__
    return None


class WorkspaceCheckpointBackoffError(Exception):
    """Workspace checkpoint retry window is open."""

    def __init__(self) -> None:
        super().__init__("workspace checkpoint save is backing off")


__all__ = [
    "BusinessAssignmentConflictError",
    "BusinessAssignmentForbiddenError",
    "BusinessDomainConflictError",
    "BusinessDomainNotFoundError",
    "RunDecisionStaleError",
    "RunLeaseHeldError",
    "RunLeaseLostError",
    "RunWorkspaceBoundError",
    "WorkspaceCheckpointBackoffError",
    "WorkspaceInUseError",
    "_mysql_error_number",
]