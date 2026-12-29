"""Clone command construction and watched clone with shallow fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import procwatch
from .git import Watch, _flatten_args
from .util import GitCommandError


@dataclass
class CloneOptions:
    single_branch: bool = False
    shallow: bool = False

    @property
    def SingleBranch(self) -> bool:
        return self.single_branch

    @property
    def Shallow(self) -> bool:
        return self.shallow

    def command(self, no_local: bool = False, *args: Any) -> list[str]:
        extra = _flatten_args(args)
        command = ["clone", "--progress"]
        if no_local or self.shallow:
            command.append("--no-local")
        if self.single_branch:
            command.append("--single-branch")
        if self.shallow:
            command.append("--depth=1")
        command.extend(extra)
        return command


def shallow_unsupported(message: str) -> bool:
    return "does not support shallow" in (message or "").lower()


ShallowUnsupported = shallow_unsupported


async def watch_clone(
    ctx: Any,
    workspace: str,
    watch_opts: procwatch.Options,
    options: CloneOptions,
    *args: Any,
) -> str:
    extra = _flatten_args(args)
    tail = ""

    async def work(deadline: float | None) -> str:
        nonlocal tail
        try:
            tail = await Watch(
                ctx,
                workspace,
                watch_opts,
                *options.command(False, *extra),
                _deadline=deadline,
            )
            return tail
        except Exception as exc:
            first_error = exc
            if (
                options.shallow
                and not procwatch.stopped(exc)
                and shallow_unsupported(tail + "\n" + str(exc))
            ):
                retry_options = CloneOptions(single_branch=options.single_branch, shallow=False)
                try:
                    tail = await Watch(
                        ctx,
                        workspace,
                        watch_opts,
                        *retry_options.command(False, *extra),
                        _deadline=deadline,
                    )
                except Exception as retry_exc:
                    raise _attach_tail(retry_exc, tail) from None
                return tail
            raise _attach_tail(first_error, tail) from None

    try:
        from .. import procwatch as _procwatch

        return await _procwatch.within_timeout(work, watch_opts)
    except Exception as exc:
        if isinstance(exc, GitCommandError):
            raise
        raise


def _attach_tail(exc: BaseException, tail: str) -> BaseException:
    if not getattr(exc, "folded_tail", None):
        try:
            exc.folded_tail = tail  # type: ignore[attr-defined]
        except Exception:
            pass
    return exc


WatchClone = watch_clone
