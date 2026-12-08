"""会话内核分包：删除规则 / 技能 / 记忆条目。

身份由 ``describe`` 给出（作用域+相对路径 / 文件版本+块标识 / 文件名），
界面原样回传；这里只做转发与错误分级，不重新解释展示名。
"""

from __future__ import annotations

from typing import Any

from alex.core.deletion import (
    DeleteError,
    StaleTarget,
    delete_memory,
    delete_rule,
    delete_skill,
)
from alex.session.common import SessionError


def _map_error(exc: DeleteError) -> SessionError:
    """``delete_stale`` 要能被界面识别成"目标变了，重新确认"。"""
    code = "delete_stale" if isinstance(exc, StaleTarget) else "delete_failed"
    return SessionError(code, str(exc))


class DeletionMixin:
    """把删除动作暴露成会话接口，供设置页经 daemon 调用。"""

    def delete_rule(
        self,
        scope: str,
        name: str,
        op_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            return delete_rule(scope, name, op_id=op_id)
        except DeleteError as exc:
            raise _map_error(exc) from exc

    def delete_skill(
        self,
        scope: str,
        relative_path: str,
        op_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            return delete_skill(scope, relative_path, op_id=op_id)
        except DeleteError as exc:
            raise _map_error(exc) from exc

    def delete_memory(
        self,
        kind: str,
        name: str | None = None,
        version: str | None = None,
        block: str | None = None,
        op_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            return delete_memory(
                kind, name=name, version=version, block=block, op_id=op_id
            )
        except DeleteError as exc:
            raise _map_error(exc) from exc
