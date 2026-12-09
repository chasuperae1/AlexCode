"""上下文压缩提示词，口径对齐 opencode 的 checkpoint prompt。

opencode 的压缩分两步：模型产出一份带固定小标题的 Markdown checkpoint，
会话再把这份 checkpoint 作为 `<conversation-checkpoint><summary>…</summary>
</conversation-checkpoint>` 注入下一次请求。这里把同样的产出格式、同样的
写法规则和同样的注入外壳搬过来，只保留「一个 Markdown 字段」的结构化输出，
避免框架的五段字段和 opencode 的小标题互相打架。
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from agentscope.agent import ContextConfig

SUMMARY_TEMPLATE = """You MUST use this format for your response (you may omit sections that aren't applicable). Do not include the <template> tags in your response.
<template>
## Objective
- [one or two brief sentences describing what the user is trying to accomplish]
## Requirements
- [constraints, preferences, requirements, and scope boundaries stated by the user, or "(none)"]
## Decisions
- [decisions already made and why, or "(none)"]
## Work State
Break the objective into smaller goals and report which are completed, which are being worked on, and which are blocked.
### Completed
- [goals that have been completed; otherwise "(none)"]
### Active
- [goals currently being worked on; otherwise "(none)"]
### Blocked
- [anything blocking progress, and why; otherwise "(none)"]
## Next Move
1. [ordered list of next actions, or "(none)"]
## Relevant Files
List the files and directories, other than the current working directory, that another agent would need to open to continue this work. Include at most 15, most important first. Do not list every file that was read or changed. Include paths outside the current working directory when relevant. If none, write "(none)".
- `[file or directory path]`: [brief reason it matters]
## Important Context
- [facts the next agent cannot continue without and cannot easily find on its own; or "(none)"]
</template>"""

SUMMARY_RULES = """Rules:
- Keep each section concise. Use terse, single-line bullets, not prose paragraphs or nested lists.
- Prefer short references over detailed restatement. It is fine to leave out information the next agent can recover from the code or the files listed above.
- Preserve exact file paths, symbols, commands, error strings, URLs, and identifiers.
- Carry forward only user questions or requests that remain unanswered or require further action. Do not repeat ones that newer history has answered or resolved. Preserve exact wording when carrying one forward.
- Preserve consequential workflow state, including whether changes are uncommitted, committed, pushed, under review, or merged.
- Do not mention the summary process or that context was compacted."""

_SHARED = [
    "Summarize only what the user and the assistant said and did. Leave out "
    "instructions and setup the assistant was given rather than told by the "
    "user: repository conventions, instruction files such as AGENTS.md, and "
    "environment details like the session ID. The next agent receives current "
    "versions of all of these separately.",
    SUMMARY_TEMPLATE,
    SUMMARY_RULES,
    "Do not continue the task or call tools.",
    "Return only the structured summary in the requested format. Do not "
    "include a preamble, explanation, or other commentary.",
    "Respond in the same language as the conversation.",
]

COMPRESSION_PROMPT = "\n\n".join(
    [
        "You MUST summarize the conversation above into a structured summary "
        "that will be given to another agent to resume the work.",
        # 框架会把上一份 summary 作为一条 summary 系统消息放在最前面，
        # 所以「有就更新、没有就新建」必须写在同一份提示词里。
        "If a previous checkpoint is present above, update it into one "
        "consolidated summary instead of writing a fresh one.\n"
        "Newer history always takes precedence over the existing checkpoint. "
        "Preserve previous information unless newer history clearly "
        "contradicts, supersedes, resolves, or makes it stale. If something is "
        "no longer relevant to continuing the work, you may remove it.\n"
        "Incorporate newer requirements, decisions, progress, and context. "
        "Reconcile Work State and Next Move: move completed work out of "
        "Active, remove resolved blockers and answered questions, and "
        "preserve unresolved or pending work.\n"
        "Return only the updated Markdown sections. Do not reproduce the "
        "`<conversation-checkpoint>`, `<summary>`, or `<recent-context>` "
        "wrapper tags from the previous checkpoint.",
        *(_SHARED),
    ]
)

CHECKPOINT_TEMPLATE = (
    "<conversation-checkpoint>\n<summary>\n{summary}\n</summary>\n"
    "</conversation-checkpoint>"
)

_INNER_RE = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.DOTALL)
_TAG_RE = re.compile(
    r"<(/?(?:conversation-checkpoint|summary)|(?:system-info|system-reminder)"
    r"\s*/?)>",
    re.IGNORECASE,
)
_SYSTEM_BLOCK_RE = re.compile(
    r"<(system-info|system-reminder)>.{0,4000}?</\1>",
    re.DOTALL | re.IGNORECASE,
)


def visible_summary(summary: str) -> str:
    """卡片里该显示的摘要正文：剥掉注入模型用的外壳标签。

    ``state.summary`` 是给模型看的那一份，外面包着
    ``<conversation-checkpoint><summary>``。把它直接交给 Markdown 渲染时，
    这些非标准标签会被当成 HTML 块整段丢弃——如果摘要正文里没有空行，
    Rich 会一直吞到结尾，卡片展开后就是一片空白（有时模型多写了空行，
    又能显示出来，于是看起来时好时坏）。所以展示前先取出内层正文。
    """
    text = (summary or "").strip()
    if not text:
        return ""
    text = _SYSTEM_BLOCK_RE.sub("", text)
    match = _INNER_RE.search(text)
    if match:
        text = match.group(1)
    text = _TAG_RE.sub("", text)
    return text.strip()


class CompactionSummary(BaseModel):
    """opencode 式 checkpoint：整份 Markdown 放在一个字段里。"""

    summary: str = Field(
        description=(
            "The complete Markdown checkpoint, using exactly the section "
            "headings from the template. Omit sections that do not apply."
        ),
    )


def context_config(
    trigger_ratio: float = 0.8,
    buffer_ratio: float | None = None,
) -> ContextConfig:
    """构造与 opencode 同口径的压缩配置，供主 agent 与子 agent 共用。

    ``trigger_ratio`` 是**框架硬阈值**：超过它，框架会在下一次推理前自动压缩。
    主 agent 会把它抬到 0.9，把常规压缩挪到轮末（缓存还热的时候），这个值只剩
    兜底作用；``buffer_ratio`` 让框架的"快到阈值了"提示与我们真正的压缩点对齐。
    """
    kwargs: dict = {}
    if buffer_ratio is not None:
        kwargs["context_buffer_ratio"] = buffer_ratio
    return ContextConfig(
        trigger_ratio=trigger_ratio,
        compression_prompt=COMPRESSION_PROMPT,
        summary_schema=CompactionSummary.model_json_schema(),
        summary_template=CHECKPOINT_TEMPLATE,
        **kwargs,
    )
