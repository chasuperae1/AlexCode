"""会话内核的公共常量与异常（原 alex/session.py 模块级定义）。"""

from __future__ import annotations

from typing import Any, Callable

from pydantic import BaseModel, Field

from alex.core.formatting import format_tokens as _format_tokens  # noqa: F401

Emit = Callable[[str, dict[str, Any]], None]

USER = "user"

ASSISTANT = "assistant"

# 会话自动发起的一轮（例如后台子代理结果回注），不是用户输入。
AUTO_FOLLOWUP = "auto_followup"


def record_payload(kind: str, payload: Any) -> dict[str, Any]:
    """事件附带的历史记录：界面只按 ``record`` 写入，不再自行猜测内容。"""
    return {"record": [kind, payload]}


DEFAULT_WELCOME = (
    "Hi. I can read and write files, run commands, and manage tasks. "
    "Give me a task to start."
)

BOOT_STAGES = (
    ("skills", "Skills & rules"),
    ("session", "Session history"),
    ("model", "Model & tools"),
    ("mcp", "MCP servers"),
)

READONLY_TOOLS = {
    "Read",
    "Glob",
    "Grep",
    "WebSearch",
    "Skill",
    "AskUser",
    "TaskCreate",
    "TaskList",
    "TaskGet",
    "TaskUpdate",
    "RequestReload",
}

GOAL_RESTATEMENT_PROMPT = (
    "Restate the user's goal only. Do not execute the task, call tools, or "
    "implement anything.\n"
    "Reply in the user's language with 1 to 3 concise points covering: the "
    "target outcome, key scope, and necessary constraints.\n"
    "Do not write in the first person and do not say \"the task I understand "
    "is\".\n"
    "If the original request is incomplete, preserve the uncertainty and do "
    "not invent assumptions."
)


class SessionError(Exception):
    """可映射为 RPC 错误码的会话异常。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class GoalRestatement(BaseModel):
    restatement: str = Field(
        description="A concise clarification of what the user wants achieved. Do not execute it."
    )



class GoalOption(BaseModel):
    """澄清问题里的一个选项。"""

    label: str = Field(description="One short option label, at most 12 characters.")
    description: str = Field(default="", description="Why this option matters, at most 40 chars.")


class GoalQuestion(BaseModel):
    """一道澄清选择题：只问会改变结果的一个维度。"""

    key: str = Field(description="Dimension name for the brief, e.g. role / city / deliverable.")
    question: str = Field(description="Question text in the user's language, without numbering.")
    options: list[GoalOption] = Field(
        default_factory=list,
        description="2-4 concrete options. Add a catch-all such as \"either works\" only when useful.",
    )
    multi: bool = False


class GoalInterview(BaseModel):
    """一次调用同时拿到复述与澄清问题；questions 可以为空。"""

    restatement: str = Field(
        description="A concise clarification of what the user wants achieved. Do not execute it."
    )
    questions: list[GoalQuestion] = Field(
        default_factory=list,
        description="0-10 clarification questions, only for missing dimensions that change the result.",
    )


GOAL_INTERVIEW_PROMPT = (
    "You are helping Alex understand a goal that will be executed. Only "
    "understand and ask questions: do not execute the task or call tools.\n"
    "Output two parts:\n"
    "1. restatement: restate the target outcome, key scope, and necessary "
    "constraints in 1-3 sentences in the user's language; do not use the first "
    "person and do not write \"the task I understand is\"; keep gaps "
    "uncertain and do not invent facts.\n"
    "2. questions: ask only about missing dimensions that would change the "
    "final result, 0 to 10 questions, fewer is better.\n"
    "   - Do not ask about dimensions that are already clear or where a wrong "
    "guess would not change the result;\n"
    "   - Give each question 2-4 concrete options (no empty yes/no options), "
    "with a one-line description when useful;\n"
    "   - Merge related questions into one and do not ask about the same "
    "dimension twice;\n"
    "   - Return an empty questions array when the request is fully clear.\n"
    "Example: the user says \"find me 5 suitable jobs on Boss\"; information "
    "is clearly missing, so ask about role direction, city, experience/salary, "
    "and desired output instead of asking \"what job do you want?\"."
)
