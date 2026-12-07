"""从 Agent 上下文里取工具结果，并还原成和主区同形的展示数据。

主区在 ``alex/session/reply.py`` / ``alex/session/tools.py`` 里已经有这套逻辑；
子代理跑在独立的 ``AgentState`` 上，需要一个不依赖会话对象的版本，于是把
纯计算部分抽到这里。两边共用 ``text_diff``，所以同一份改动在主区和子页生成
的 diff 完全一致。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SHELL_PREVIEW_LINES = 30
MAX_RESULT_CHARS = 30000
PATCH_TOOLS = {"Write", "Edit"}
SHELL_TOOLS = frozenset({"Bash", "Cmd", "PowerShell", "Shell"})


def block_text(value: Any) -> str:
    """把 tool_result 的 output 展平成文本（字符串 / 列表 / 字典都认）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(
            part for item in value if (part := block_text(item)).strip()
        )
    if isinstance(value, dict):
        for key in ("text", "content", "output"):
            if key in value:
                return block_text(value[key])
    return ""


def result_text(context: Any, tool_call_id: str) -> str:
    """在 agent context 末尾几轮里找这次调用的 tool_result 正文。"""
    messages = list(context or [])[-8:]
    for message in reversed(messages):
        content = (
            message.get("content")
            if isinstance(message, dict)
            else getattr(message, "content", None)
        )
        if not isinstance(content, list):
            continue
        for block in content:
            block_id = (
                block.get("id")
                if isinstance(block, dict)
                else getattr(block, "id", None)
            )
            block_type = (
                block.get("type")
                if isinstance(block, dict)
                else getattr(block, "type", "")
            )
            if str(block_id or "") != str(tool_call_id) or block_type != "tool_result":
                continue
            output = (
                block.get("output")
                if isinstance(block, dict)
                else getattr(block, "output", "")
            )
            return block_text(output)[:MAX_RESULT_CHARS]
    return ""


def parse_args(raw: str) -> dict:
    """参数是逐段拼出来的，只有完整 JSON 才值得解析。"""
    if not raw or not raw.rstrip().endswith("}"):
        return {}
    try:
        args = json.loads(raw)
    except Exception:
        return {}
    return args if isinstance(args, dict) else {}


def tool_path(args: dict) -> str:
    return str(args.get("file_path") or args.get("path") or "").strip()


def read_before(workspace: Path | str | None, raw_path: str) -> tuple[str, str] | None:
    """工具执行前读目标文件原文；读不到返回 None（那就不出 diff）。"""
    if not raw_path:
        return None
    target = Path(raw_path).expanduser()
    if not target.is_absolute():
        if workspace is None:
            return None
        target = Path(workspace) / target
    try:
        return raw_path, target.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        # 新建文件：原文为空，Write 才能出“整篇新增”的 diff
        return raw_path, ""
    except OSError:
        return None


def change_diff(name: str, args: dict, before: tuple[str, str] | None) -> str:
    """把一次 Edit / Write 还原成 unified diff；拿不到原文就不出卡。"""
    from alex.screens.diff import text_diff

    if name not in PATCH_TOOLS:
        return ""
    path = before[0] if before else tool_path(args)
    if not path:
        return ""
    if name == "Write":
        if before is None:
            return ""
        return text_diff(path, before[1], str(args.get("content") or ""))
    old = str(args.get("old_string") or "")
    new = str(args.get("new_string") or "")
    if not old:
        return ""
    if before is None or old not in before[1]:
        return text_diff(path, old, new)
    base = before[1]
    after = (
        base.replace(old, new)
        if args.get("replace_all")
        else base.replace(old, new, 1)
    )
    return text_diff(path, base, after)


def tool_label(name: str) -> tuple[str, str]:
    """工具名 → (事件类型, 展示文案)。主区、子页、会话层共用一份映射。"""
    local = {"Read", "Write", "Edit", "Glob", "Grep", "PowerShell", "Bash", "Cmd"}
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        server = parts[1] if len(parts) > 1 else "mcp"
        tool = parts[2] if len(parts) > 2 else name
        return "mcp", f"MCP {server} · {tool}"
    if name == "Skill":
        return "skill", "Load skill"
    if name == "Subagent":
        return "tool", "Subagent"
    if name in local or name.startswith("Task"):
        return "tool", f"Tool {name}"
    return "tool", f"Tool {name}"


def merge_tool_item(transcript: list[dict], item: dict) -> bool:
    """同一次调用（call_id）的 start/end 合成一条；返回是否合并成功。

    参照点只在 ``call_id`` 上，因此两个同名工具交错执行也各占一条，
    不会出现“后一个的开头把前一个的结果顶掉”。
    """
    if item.get("kind") != "tool" or not str(item.get("call_id") or ""):
        return False
    for prev in reversed(transcript):
        if prev.get("kind") != "tool":
            continue
        if str(prev.get("call_id") or "") != str(item.get("call_id")):
            continue
        prev.update(item)
        return True
    return False


def shell_summary(text: str, ok: bool) -> dict:
    """shell 输出只留首尾各 30 行 + 退出码，长文本不整段进协议。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line for line in clean.splitlines() if line.strip()]
    exit_code: int | None = None
    for line in lines[-4:]:
        match = re.search(
            r"(?:exit code|exit)\s*\]?\s*[:=]?\s*(-?\d+)", line, re.I
        )
        if match:
            exit_code = int(match.group(1))
            break
    if exit_code is None:
        exit_code = 0 if ok else 1
    hidden = len(lines) > SHELL_PREVIEW_LINES * 2
    preview = clean
    if hidden:
        skipped = len(lines) - SHELL_PREVIEW_LINES * 2
        preview = "\n".join(
            lines[:SHELL_PREVIEW_LINES]
            + [f"… ({skipped} lines hidden) …"]
            + lines[-SHELL_PREVIEW_LINES:]
        )
    return {
        "stdout": preview,
        "line_count": len(lines),
        "exit_code": exit_code,
    }


def command_of(args: dict) -> str:
    return str(args.get("command") or "").strip()


def cwd_of(args: dict) -> str:
    return str(args.get("cwd") or "").strip()
