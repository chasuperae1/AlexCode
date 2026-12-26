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
            "合并后的长期任务记忆是 MEMORY.md，"
            "压缩时沉淀的长期经验是 LESSONS.md。"
        )
        read_line = (
            "记忆文件由中间件自动维护，不要直接改写；"
            "回答相关问题时先读它们。"
        )
        recent_line = "当用户提到最近做过的事时，先读 MEMORY.md，再按需读最近的日期文件。"
    else:
        lessons_line = "合并后的长期任务记忆是 MEMORY.md。"
        read_line = (
            "记忆文件由中间件自动维护，不要直接改写；"
            "回答相关问题时先读 MEMORY.md 和日期日志，不要读取 LESSONS.md。"
        )
        recent_line = (
            "当用户提到最近做过的事时，先读 MEMORY.md，再按需读最近的日期文件。"
            "LESSONS.md 已在设置中关闭：不要读取、搜索或更新它。"
        )
    return "\n".join(
        [
            "<workspace>",
            f"当前工作区：{workspace}（不存在时自动创建）。你也可以访问任意绝对路径。",
            (
                f"记忆按工作区隔离，目录是 {memory}："
                "日常任务流水在 memory/YYYY-MM-DD.md，"
                f"{lessons_line}"
            ),
            read_line,
            recent_line,
            (
                "长期偏好和规则放在 rules 目录（用户级 ~/.alex/rules 或工作区 "
                ".alex/rules），不要写进记忆文件。"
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