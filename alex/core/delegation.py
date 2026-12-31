"""子代理派发策略：三档，只以每轮尾部提示词的形式生效。

为什么不做随机采样或工具闸门：这两条都会动到请求前缀（改 system prompt
或改 tools），一次切档就要重写整段对话缓存；把策略句放在用户消息末尾，
前缀全程可命中，代价只有每轮几十个 token。

策略句是拼进用户消息本体里的，会跟着上下文一起落盘。切档、换工作区或
从磁盘恢复后，旧轮次里留下的还是老档位那句（例如一串"子代理已关闭"），
模型据此继续不派子代理。:func:`normalize_state` 在每轮开跑前把历史里的
旧句原地改写成当前档位：只动那一行，不改消息结构与顺序，代价是切档后
第一次请求的前缀缓存失效一次。
"""

from __future__ import annotations

import re
from typing import Any

from alex.config import CONFIG

DEFAULT_LEVEL = "balanced"
CONFIG_KEY = "subagent_level"
POLICY_MARK = "[subagent policy]"

# 顺序即弹窗里的顺序；hint 会原样追加到本轮用户消息末尾
LEVELS: tuple[dict[str, str], ...] = (
    {
        "id": "off",
        "label": "Off",
        "hint": "Subagents are off: do not call Subagent; complete all work yourself.",
    },
    {
        "id": "balanced",
        "label": "Balanced",
        "hint": "Subagents as needed: delegate to Subagent only for independent, sizeable tasks that can run in parallel; do simple steps yourself.",
    },
    {
        "id": "always",
        "label": "Always",
        "hint": "Prefer subagents: whenever the task can be split into independent subtasks, dispatch Subagent in parallel.",
    },
)

# Chinese policy lines persisted in older sessions; keep matching them so
# normalize_state can rewrite old history to the current English line.
_LEGACY_HINTS = (
    "子代理已关闭：不要调用 Subagent，所有工作由你自己完成。",
    "子代理按需：只在独立、可并行的大块任务上派发 Subagent，单步工作自己做。",
    "子代理优先：只要任务能拆成独立子任务，就尽量并行派发 Subagent。",
)

_BY_ID = {item["id"]: item for item in LEVELS}
_BY_LABEL = {item["label"].lower(): item for item in LEVELS}

# 跟着每轮策略句一起发出去的一句说明：档位是用户在设置里随时拨的开关，不是
# 一直生效的硬规则。少了这句，切到 Off 之后模型会把自己此前（当时允许）的
# 派发当成违规，然后道歉——历史里的策略句已被 normalize_state 抹成当前档位，
# 时间线看不出来，它只剩"规则一直不许、我却用了"这一种解读。
POLICY_SUFFIX = " (User setting, may change mid-session; earlier use was allowed, not a violation.)"

# 只认"标记 + 程序写过的那句档位提示（可带后缀）+ 正好落到行尾"。
# 三道约束缺一不可：早先写成 POLICY_MARK + r"[^\n]*"，标记之后的用户正文会被
# 整段吞掉；后来放宽成只认三句提示，正文里引用完整提示句又会被一起改写。
# 程序追加策略句的方式是 f"{content}\n\n{policy_hint()}"，它永远是行尾那一条，
# 所以"行尾"是区分系统提示与正文引文的唯一可靠依据。
_POLICY_RE = re.compile(
    re.escape(POLICY_MARK)
    + r"[ \t]*(?:"
    + "|".join(
        re.escape(item["hint"]) for item in LEVELS
    )
    + "|"
    + "|".join(re.escape(hint) for hint in _LEGACY_HINTS)
    + r")"
    + r"(?:" + re.escape(POLICY_SUFFIX) + r")?"
    + r"(?=[ \t\r]*(?:\n|$))"
)


def current_level() -> str:
    """配置里的档位；缺失或写错都退回默认档，不让坏值把功能关掉。"""
    raw = str(CONFIG.get(CONFIG_KEY) or "").strip().lower()
    return raw if raw in _BY_ID else DEFAULT_LEVEL


def resolve_level(raw: str) -> dict[str, str] | None:
    """命令行参数 → 档位；接受 id、标签或大小写混写。"""
    key = str(raw or "").strip().lower()
    return _BY_ID.get(key) or _BY_LABEL.get(key)


def catalog() -> list[dict[str, Any]]:
    """给 /subagent 弹窗的行：id、标签、是否当前。"""
    current = current_level()
    return [
        {
            "id": item["id"],
            "label": item["label"],
            "current": item["id"] == current,
        }
        for item in LEVELS
    ]


def policy_hint() -> str:
    """本轮追加到用户消息末尾的策略句，前缀缓存不受影响。"""
    return f"{POLICY_MARK} {_BY_ID[current_level()]['hint']}{POLICY_SUFFIX}"


def rewrite_text(text: str, line: str | None = None) -> tuple[str, int]:
    """把文本里的旧策略句全部换成当前档位那一行；返回 (新文本, 改写条数)。"""
    if not isinstance(text, str) or POLICY_MARK not in text:
        return text, 0
    target = line or policy_hint()
    count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal count
        found = match.group(0)
        if found == target:
            # 已经是当前档位：不动，也不计数，免得白写一遍
            return found
        count += 1
        return target

    return _POLICY_RE.sub(_replace, text), count


def _block_text(block: Any) -> str | None:
    if isinstance(block, dict):
        value = block.get("text")
    else:
        value = getattr(block, "text", None)
    return value if isinstance(value, str) else None


def _set_block_text(block: Any, text: str) -> None:
    if isinstance(block, dict):
        block["text"] = text
        return
    try:
        setattr(block, "text", text)
    except Exception:  # 冻结的块改不了就跳过，不能因此让整轮发不出去
        pass


def _rewrite_content(content: Any, line: str) -> tuple[Any, int]:
    """消息内容可能是字符串，也可能是块列表；只动文本块。"""
    if isinstance(content, str):
        new, count = rewrite_text(content, line)
        return (new if count else content), count
    if not isinstance(content, (list, tuple)):
        return content, 0
    total = 0
    for block in content:
        text = _block_text(block)
        if text is None or POLICY_MARK not in text:
            continue
        new, count = rewrite_text(text, line)
        if not count or new == text:
            continue
        total += count
        _set_block_text(block, new)
    return content, total


def normalize_state(state: Any, line: str | None = None) -> int:
    """把 state 里的历史策略句统一成当前档位；返回改写条数。

    只改写与当前档位不一致的那一行，消息顺序、条数和 id 都不动，所以
    记忆中间件、checkpoint 与撤销逻辑看到的结构完全不变。
    """
    if state is None:
        return 0
    target = line or policy_hint()
    total = 0
    summary = getattr(state, "summary", None)
    if isinstance(summary, str) and POLICY_MARK in summary:
        new, count = rewrite_text(summary, target)
        if count and new != summary:
            try:
                state.summary = new
                total += count
            except Exception:
                pass
    for message in getattr(state, "context", None) or []:
        if isinstance(message, dict):
            content = message.get("content")
        else:
            content = getattr(message, "content", None)
        new_content, count = _rewrite_content(content, target)
        if not count:
            continue
        total += count
        if new_content is not content:
            try:
                if isinstance(message, dict):
                    message["content"] = new_content
                else:
                    message.content = new_content
            except Exception:
                pass
    return total
