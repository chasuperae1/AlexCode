"""把用户规则追加到 system prompt 的最后。

opencode 的 instructions 是按「跨会话共享度」排序的：越稳的越靠前，用户会改的
放越靠后（`packages/core/src/session/context.ts` 的 combine 注释就是这么写的）。
规则文件是用户随时会编辑的东西，如果拼在基础提示里，它的位置就在技能清单之前，
改一行就会连带技能清单和整段历史一起失效。

放到最后，改动只影响它自己往后；而且规则在构造时读一次，运行中不变，要换规则走
`rebuild_agent`，与技能、工具集的口径一致。
"""

from __future__ import annotations

from agentscope.middleware import MiddlewareBase

from alex.config import load_rules


class RulesMiddleware(MiddlewareBase):
    """在系统提示末尾补一段 ``<rules>``。"""

    def __init__(self, rules: str | None = None) -> None:
        super().__init__()
        self._rules = (
            rules if rules is not None else load_rules()
        ).strip()

    @property
    def rules(self) -> str:
        return self._rules

    async def on_system_prompt(self, agent, current_prompt: str) -> str:
        if not self._rules:
            return current_prompt
        return f"{current_prompt}\n<rules>\n{self._rules}\n</rules>\n"
