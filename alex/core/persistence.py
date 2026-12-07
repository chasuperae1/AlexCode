"""压缩之后别停：对齐 opencode 的 auto-continue。

opencode 不会因为"模型这一轮没调工具"就把长任务判死，也不会拿 todo 清单去
逼模型继续；它只在一个地方插手——**上下文压缩发生过之后**，如果模型接着就
想收尾，就补一句

    Continue if you have next steps, or stop and ask for clarification if you
    are unsure how to proceed.

作为对话里的一条提示，让循环自然继续。这句话本身允许模型"停下来问"，所以
不需要 harness 再判断该不该停。

这里默认就是这套口径：每次压缩最多补一次，模型可以继续，也可以停下来澄清。
``continue_mode="tasks"`` 保留更严格的另一套（清单里还有 ``pending`` /
``in_progress`` 就推着继续），默认不开。
"""

from __future__ import annotations

from contextlib import aclosing
from typing import Any, Callable

from agentscope.event import ReplyEndEvent, TextBlockDeltaEvent, ToolCallStartEvent
from agentscope.middleware import MiddlewareBase
from agentscope.message import AssistantMsg, HintBlock, Msg, TextBlock

UNFINISHED_STATES = {"pending", "in_progress"}

# opencode 原文；它同时给出了"继续"和"停下澄清"两个出口
CONTINUE_PROMPT = (
    "Continue if you have next steps, or stop and ask for clarification if "
    "you are unsure how to proceed."
)

TASK_PROMPT = (
    "<system-reminder>You stopped before the task was finished. "
    "Unfinished tasks: {pending}. "
    "Continue from where you left off: pick the next unfinished task and work "
    "on it with tools until it is done or you are genuinely blocked. Do not "
    "repeat what you already did, do not restate the plan, and do not ask for "
    "permission to continue.</system-reminder>"
)


def pending_tasks(agent: Any) -> list[Any]:
    """返回仍未完成的任务（``deleted`` 与 ``completed`` 都不算）。"""
    tasks = getattr(getattr(agent.state, "tasks_context", None), "tasks", None)
    if not tasks:
        return []
    return [
        task
        for task in tasks
        if str(getattr(task, "state", "")).lower() in UNFINISHED_STATES
    ]


def _describe(tasks: list[Any], limit: int = 5) -> str:
    names = [str(getattr(task, "subject", "") or "task") for task in tasks]
    shown = "; ".join(names[:limit])
    if len(names) > limit:
        shown += f"; and {len(names) - limit} more"
    return shown


def _asks_user(message: Any) -> bool:
    """结尾是问句就当它在等用户决定（``tasks`` 模式用）。"""
    try:
        text = message.get_text_content().strip()
    except Exception:
        return False
    return bool(text) and text[-1] in "?？"


def _summary_of(agent: Any) -> Any:
    return getattr(agent.state, "summary", "")


class ContinuationMiddleware(MiddlewareBase):
    """压缩之后模型想收尾，就按 opencode 补一句"继续"。"""

    def __init__(
        self,
        mode: str = "opencode",
        max_continues: int = 3,
        on_continue: Callable[[str, int, int, list[str]], None] | None = None,
    ) -> None:
        self._mode = "tasks" if str(mode).lower() == "tasks" else "opencode"
        self._max = max(0, int(max_continues))
        self._on_continue = on_continue
        self._used = 0
        self._acted = False
        self._summary_at_start: Any = None
        self._nudged_for: Any = None

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Callable[..., Any],
    ) -> Any:
        """在 ``ReplyEndEvent`` 上决定：结束，还是补一条提示再跑一轮。"""
        self._used = 0
        self._acted = False
        self._summary_at_start = _summary_of(agent)
        self._nudged_for = None
        async with aclosing(next_handler(**input_kwargs)) as stream:
            async for event in stream:
                if isinstance(event, (ToolCallStartEvent, TextBlockDeltaEvent)):
                    self._acted = True
                if isinstance(event, ReplyEndEvent) and self._should_continue(
                    agent, event
                ):
                    self._nudge(agent)
                    self._used += 1
                    self._acted = False
                    continue  # 吞掉结束事件，框架会再跑一轮推理
                yield event

    # ------------------------------------------------------------------
    # 判定与注入
    # ------------------------------------------------------------------
    def _should_continue(self, agent: Any, event: ReplyEndEvent) -> bool:
        # 只有正常收尾才续跑；中断、超步数、报错都保持原样
        # 事件里的 finished_reason 已被 pydantic 归一成普通字符串
        if str(getattr(event, "finished_reason", "")).lower() != "completed":
            return False
        # 上一轮什么都没做（既没调工具也没出文本），再推一次也是空转
        if not self._acted:
            return False
        if getattr(agent.state, "cur_iter", 0) >= getattr(
            getattr(agent, "react_config", None), "max_iters", 1
        ):
            return False
        if self._mode == "tasks":
            return self._should_continue_on_tasks(agent)
        return self._should_continue_after_compaction(agent)

    def _should_continue_after_compaction(self, agent: Any) -> bool:
        summary = _summary_of(agent)
        if summary == self._summary_at_start:
            return False  # 这一轮没压缩过
        if summary == self._nudged_for:
            return False  # 这次压缩已经提醒过
        # 结构化收尾是被要求的载荷（验收结论、摘要），不能续跑
        last = (getattr(agent.state, "context", None) or [None])[-1]
        if last is not None and getattr(last, "structured_output", None):
            return False
        return True

    def _should_continue_on_tasks(self, agent: Any) -> bool:
        if self._used >= self._max:
            return False
        last = (getattr(agent.state, "context", None) or [None])[-1]
        if last is not None and getattr(last, "structured_output", None):
            return False
        if last is not None and _asks_user(last):
            return False
        return bool(pending_tasks(agent))

    def _nudge(self, agent: Any) -> None:
        if self._mode == "tasks":
            tasks = pending_tasks(agent)
            text = TASK_PROMPT.format(pending=_describe(tasks))
            self._summary_at_start = _summary_of(agent)
        else:
            text = CONTINUE_PROMPT
            self._nudged_for = _summary_of(agent)
            tasks = []
        self._append_hint(agent, text)
        self._notify(agent, tasks)

    @staticmethod
    def _append_hint(agent: Any, text: str) -> None:
        hint = HintBlock(hint=[TextBlock(text=text)], source="continuation")
        context = agent.state.context
        last = context[-1] if context else None
        if (
            isinstance(last, Msg)
            and last.role == "assistant"
            and last.name == agent.name
            and last.id == agent.state.reply_id
        ):
            last.content.append(hint)
            return
        context.append(
            AssistantMsg(
                id=agent.state.reply_id,
                name=agent.name,
                content=[hint],
            )
        )

    def _notify(self, agent: Any, tasks: list[Any]) -> None:
        if self._on_continue is None:
            return
        try:
            self._on_continue(
                self._mode,
                self._used + 1,
                self._max,
                [str(getattr(task, "subject", "")) for task in tasks],
            )
        except Exception:  # 展示层出错不能影响续跑
            pass
