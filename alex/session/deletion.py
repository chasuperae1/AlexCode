"""会话内核分包：删除规则 / 技能 / 记忆条目。"""

from __future__ import annotations

from typing import Any

from alex.core.deletion import (
    DeleteError,
    delete_memory,
    delete_rule,
    delete_skill,
)
from alex.session.common import SessionError


class DeletionMixin:
    """把删除动作暴露成会话接口，供设置页经 daemon 调用。"""

    def delete_rule(self, scope: str, name: str) -> dict[str, Any]:
        try:
            return delete_rule(scope, name)
        except DeleteError as exc:
            raise SessionError("delete_failed", str(exc)) from exc

    def delete_skill(self, scope: str, name: str) -> dict[str, Any]:
        try:
            return delete_skill(scope, name)
        except DeleteError as exc:
            raise SessionError("delete_failed", str(exc)) from exc

    def delete_memory(self, kind: str, index: int) -> dict[str, Any]:
        try:
            return delete_memory(kind, index)
        except DeleteError as exc:
            raise SessionError("delete_failed", str(exc)) from exc
