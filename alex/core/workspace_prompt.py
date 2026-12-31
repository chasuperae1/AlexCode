"""工作区与记忆说明：作为 system prompt 的后置动态块。

基础 system prompt 只保留跨工作区稳定的身份与通用行为；工作区路径、
记忆目录和 LESSONS 开关状态放在这里，由中间件追加在技能清单之后、规则之前。
这样切换工作区或 Lesson memory 开关时只影响尾部，核心前缀仍可复用。
"""

from __future__ import annotations

from pathlib import Path

from agentscope.middleware import MiddlewareBase

from alex.config import lessons_enabled


def render_workspace_block(
    workspace: Path,
    memory: Path,
    *,
    lessons_on: bool | None = None,
) -> str:
    """渲染工作区、记忆目录与 Lesson memory 状态。"""
    enabled = lessons_enabled() if lessons_on is None else bool(lessons_on)
    if enabled:
        lessons_line = (
            "Consolidated long-term task memory is MEMORY.md; long-term lessons "
            "distilled during compaction are LESSONS.md."
        )
        read_line = (
            "Memory files are maintained automatically by middleware; do not edit "
            "them directly. Read them first when answering related questions."
        )
        recent_line = (
            "When the user mentions recent work, read MEMORY.md first, then read "
            "recent daily logs as needed."
        )
    else:
        lessons_line = "Consolidated long-term task memory is MEMORY.md."
        read_line = (
            "Memory files are maintained automatically by middleware; do not edit "
            "them directly. Read MEMORY.md and daily logs first when answering "
            "related questions, and do not read LESSONS.md."
        )
        recent_line = (
            "When the user mentions recent work, read MEMORY.md first, then read "
            "recent daily logs as needed. LESSONS.md is disabled in Settings: do not "
            "read, search, or update it."
        )
    return "\n".join(
        [
            "<workspace>",
            f"Current workspace: {workspace} (created automatically if missing). "
            "You may also access any absolute path.",
            (
                f"Memory is isolated per workspace at {memory}: "
                "daily task logs live in memory/YYYY-MM-DD.md. "
                f"{lessons_line}"
            ),
            read_line,
            recent_line,
            (
                "Keep long-term preferences and rules in the rules directory "
                "(user-level ~/.alex/rules or workspace .alex/rules); do not write "
                "them into memory files."
            ),
            "</workspace>",
        ]
    )


class WorkspacePromptMiddleware(MiddlewareBase):
    """在 system prompt 尾部追加稳定的工作区/记忆说明快照。"""

    def __init__(
        self,
        workspace: Path,
        memory: Path,
        *,
        lessons_on: bool | None = None,
    ) -> None:
        super().__init__()
        self._block = render_workspace_block(
            workspace, memory, lessons_on=lessons_on
        )

    @property
    def block(self) -> str:
        return self._block

    async def on_system_prompt(self, agent, current_prompt: str) -> str:
        if not self._block:
            return current_prompt
        return f"{current_prompt}\n{self._block}\n"