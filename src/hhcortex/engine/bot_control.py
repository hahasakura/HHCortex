from __future__ import annotations

from dataclasses import dataclass

from hhcortex.domain.models import Run


@dataclass
class NodeExpectation:
    node_id: str = ""
    status: str = ""
    attempt: int = 0
    rework_count: int = 0

    @property
    def NodeID(self) -> str:
        return self.node_id

    @NodeID.setter
    def NodeID(self, value: str) -> None:
        self.node_id = value

    @property
    def Status(self) -> str:
        return self.status

    @Status.setter
    def Status(self, value: str) -> None:
        self.status = value

    @property
    def Attempt(self) -> int:
        return self.attempt

    @Attempt.setter
    def Attempt(self, value: int) -> None:
        self.attempt = value

    @property
    def ReworkCount(self) -> int:
        return self.rework_count

    @ReworkCount.setter
    def ReworkCount(self, value: int) -> None:
        self.rework_count = value


class BotControlMixin:
    """Engine methods for bot control."""


def check_node_expectation(run: Run, expected: list[NodeExpectation] | None) -> None:
    """Bind chat-card actions to the exact attempt displayed."""
    if not expected:
        return
    want = expected[0]
    node = run.nodes.get(want.node_id)
    if (
        node is None
        or node.status != want.status
        or node.attempt != want.attempt
        or node.rework_count != want.rework_count
    ):
        raise ValueError("通知对应的节点状态已变化，请查看最新消息")
    return