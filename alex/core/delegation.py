"""子代理派发策略：三档，只以每轮尾部提示词的形式生效。

为什么不做随机采样或工具闸门：这两条都会动到请求前缀（改 system prompt
或改 tools），一次切档就要重写整段对话缓存；把策略句放在用户消息末尾，
前缀全程可命中，代价只有每轮几十个 token。
"""

from __future__ import annotations

from typing import Any

from alex.config import CONFIG

DEFAULT_LEVEL = "balanced"
CONFIG_KEY = "subagent_level"

# 顺序即弹窗里的顺序；hint 会原样追加到本轮用户消息末尾
LEVELS: tuple[dict[str, str], ...] = (
    {
        "id": "off",
        "label": "Off",
        "hint": "子代理已关闭：不要调用 Subagent，所有工作由你自己完成。",
    },
    {
        "id": "balanced",
        "label": "Balanced",
        "hint": "子代理按需：只在独立、可并行的大块任务上派发 Subagent，单步工作自己做。",
    },
    {
        "id": "always",
        "label": "Always",
        "hint": "子代理优先：只要任务能拆成独立子任务，就尽量并行派发 Subagent。",
    },
)

_BY_ID = {item["id"]: item for item in LEVELS}
_BY_LABEL = {item["label"].lower(): item for item in LEVELS}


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
    return f"[subagent policy] {_BY_ID[current_level()]['hint']}"
