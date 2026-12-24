"""关闭 Lesson memory 时的文件守卫：拦截针对 LESSONS.md 的读写与搜索。

设置页的开关可以只停掉反思写入，但 AI 仍可能按旧习惯调用 Read / Grep /
Cmd / Execute 去读 LESSONS.md。这里在工具层统一挡住，覆盖主代理、子代理和
Execute 里嵌套的工具调用；设置开启时完全不介入，不改变任何现有行为。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, AsyncGenerator

from agentscope.tool._base import ToolMiddlewareBase

from alex.config import lessons_enabled, memory_root, workspace_path
from alex.core.tool_chunks import error_chunk

_FILE_TOOLS = {"Read", "Write", "Edit"}
_PATH_TOOLS = {"Grep", "Glob"}
_SHELL_TOOLS = {"Cmd", "Bash", "Shell", "PowerShell"}
_SCRIPT_TOOLS = {"Execute"}
_LESSONS_REF = re.compile(r"lessons\.md|lessons\*", re.IGNORECASE)
_BLOCKED = (
    "LESSONS.md is disabled in Settings (Lesson memory is Off). "
    "Do not read, search, or update it; existing entries are kept for the "
    "user. Continue without LESSONS.md, or ask the user to turn Lesson "
    "memory back on."
)


def _lessons_path() -> Path:
    try:
        return (memory_root() / "LESSONS.md").resolve()
    except (OSError, RuntimeError, ValueError):
        return Path("LESSONS.md")


def _same_file(raw: Any) -> bool:
    """判断工具参数里的路径是否指向当前工作区的 LESSONS.md。"""
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip().strip("\"'")
    try:
        target = Path(os.path.expanduser(text))
        if not target.is_absolute():
            target = workspace_path() / target
        return os.path.normcase(str(target.resolve())) == os.path.normcase(
            str(_lessons_path())
        )
    except (OSError, RuntimeError, ValueError):
        return bool(_LESSONS_REF.search(text))


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _targets_lessons(tool: Any, input_kwargs: dict[str, Any]) -> bool:
    name = str(getattr(tool, "name", "") or "")
    if name in _FILE_TOOLS:
        return _same_file(input_kwargs.get("file_path"))
    if name in _PATH_TOOLS:
        return _same_file(input_kwargs.get("path"))
    if name in _SHELL_TOOLS:
        text = input_kwargs.get("command")
        if text is None:
            text = input_kwargs.get("argv")
        if not isinstance(text, str):
            text = " ".join(str(part) for part in _strings(text))
        return bool(_LESSONS_REF.search(text))
    if name in _SCRIPT_TOOLS:
        return any(_LESSONS_REF.search(part) for part in _strings(input_kwargs))
    return False


class LessonsGuard(ToolMiddlewareBase):
    """Lesson memory 关闭时拒绝读取、搜索或改写 LESSONS.md。"""

    async def on_tool_call(
        self,
        tool: Any,
        input_kwargs: dict[str, Any],
        next_handler,
    ) -> AsyncGenerator[Any, None]:
        if not lessons_enabled() and _targets_lessons(tool, input_kwargs):
            yield error_chunk(_BLOCKED)
            return
        async for chunk in next_handler(**input_kwargs):
            yield chunk


def attach(tool: Any) -> None:
    """给工具挂上 LESSONS 守卫；重复调用幂等。"""
    middlewares = getattr(tool, "_middlewares", None)
    if middlewares is None:
        return
    if any(isinstance(item, LessonsGuard) for item in middlewares):
        return
    middlewares.append(LessonsGuard())