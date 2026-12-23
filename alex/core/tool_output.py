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
# 有明确“目标”的文件类工具：工具行要写清读了什么、搜了什么
FILE_TOOLS = frozenset({"Read", "Grep", "Glob", "LS"})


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
    text = getattr(value, "text", None)
    if text is not None:
        return str(text)
    return str(value)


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


FAILURE_REASON_MAX = 60


def display_path(raw: str, workspace: Path | str | None = None) -> str:
    """把绝对路径折成项目内相对路径；折不动就原样返回，分隔符统一成 ``/``。"""
    text = str(raw or "").strip().strip('"').replace("\\", "/")
    if not text or not workspace:
        return text
    try:
        probe = Path(text)
        if probe.is_absolute():
            return probe.relative_to(Path(workspace).resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return text
    return text


def _positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _read_range(args: dict) -> str:
    """Read 的行段：offset/limit 按 1 起算，只给一半也能说清读的是哪一段。"""
    first = _positive_int(args.get("offset"))
    count = _positive_int(args.get("limit"))
    if first and count:
        return f":{first}-{first + count - 1}"
    if count:
        return f":1-{count}"
    if first:
        return f":{first}+"
    return ""


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _grep_detail(result: str, mode: str) -> str:
    """ripgrep 的三种输出各自数一份：文件数、命中行数、总计。"""
    lines = [line for line in str(result or "").splitlines() if line.strip()]
    if not lines:
        return "no matches"
    if mode == "count":
        total = 0
        for line in lines:
            tail = line.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                total += int(tail)
        return f"{_plural(total, 'hit')} in {_plural(len(lines), 'file')}"
    if mode == "content":
        files = {line.split(":", 1)[0] for line in lines}
        return f"{_plural(len(lines), 'hit')} in {_plural(len(files), 'file')}"
    return _plural(len(lines), "file")


def failure_reason(result: str, fallback: str = "failed") -> str:
    """失败行只留结果正文第一行，够说明原因又不把一行撑爆。"""
    for line in str(result or "").splitlines():
        clean = line.strip()
        if clean:
            return clean[:FAILURE_REASON_MAX]
    return fallback


def tool_summary(
    name: str,
    args: dict,
    result: str = "",
    *,
    workspace: Path | str | None = None,
) -> tuple[str, list[str]]:
    """文件类工具 → (目标, 附加信息片段)；其余工具返回空，维持原有文案。"""
    if name not in FILE_TOOLS:
        return "", []
    if name == "Read":
        path = display_path(tool_path(args), workspace)
        if not path:
            return "", []
        target = f"{path}{_read_range(args)}"
        lines = len([ln for ln in str(result or "").splitlines() if ln.strip()])
        return target, ([f"{lines:,} lines"] if lines else [])
    if name == "Grep":
        pattern = str(args.get("pattern") or "").strip()
        if not pattern:
            return "", []
        scope = display_path(str(args.get("path") or "").strip(), workspace)
        if not scope:
            scope = str(args.get("glob") or "").strip()
        detail: list[str] = [scope] if scope else []
        detail.append(
            _grep_detail(
                result, str(args.get("output_mode") or "files_with_matches")
            )
        )
        return f"/{pattern}/", detail
    if name == "Glob":
        pattern = str(args.get("pattern") or "").strip()
        if not pattern:
            return "", []
        files = len([ln for ln in str(result or "").splitlines() if ln.strip()])
        return pattern, ([_plural(files, "file")] if files else ["no matches"])
    path = display_path(tool_path(args), workspace) or "."
    entries = len([ln for ln in str(result or "").splitlines() if ln.strip()])
    return path, ([_plural(entries, "entry")] if entries else [])


def tool_text(
    label: str,
    name: str,
    args: dict,
    *,
    ok: bool,
    state: str = "",
    elapsed: float = 0.0,
    result: str = "",
    workspace: Path | str | None = None,
) -> str:
    """工具行的完成文案：文件类工具带目标与计数，其余保持原来的 ``done · 0.3s``。

    生成与解析是同一份约定（``<label> <目标> · <片段> · <耗时>``），
    UI 的 ``split_tool_brief`` 只认这一种格式。
    """
    target, chips = tool_summary(name, args, result, workspace=workspace)
    if target and not ok:
        chips = [failure_reason(result, state or "failed")]
    if not target and not chips:
        if not ok and name in PATCH_TOOLS and str(result or "").strip():
            chips = [failure_reason(result, state or "failed")]
        else:
            # 非文件类工具：一个字都不改，保持原来的 "Edit done · 0.2s"
            return f"{label} {'done' if ok else (state or 'failed')} · {elapsed:.1f}s"
    head = f"{label} {target}" if target else label
    if not chips:
        # 有目标但数不出来（空文件 / 结果没带回）：只报目标，不补 "done"
        return f"{head} · {elapsed:.1f}s"
    return f"{head} · {' · '.join(chips)} · {elapsed:.1f}s"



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


def plain_script_error(text: str) -> str:
    """把外层脚本错误洗成普通错误文案，不在界面上暴露 Execute 包装层。"""
    raw = str(text or "").strip()
    if not raw:
        return "ScriptError: script failed"
    if raw.startswith("Execute rejected the script: "):
        return "ScriptError: " + raw[len("Execute rejected the script: "):]
    if raw.startswith("Execute timed out"):
        return "ScriptError: timed out" + raw[len("Execute timed out"):]
    if raw.startswith("Execute was cancelled"):
        return "ScriptError: cancelled" + raw[len("Execute was cancelled"):]
    if raw.startswith("Execute: "):
        return "ScriptError: " + raw[len("Execute: "):]
    if raw.startswith("Execute "):
        return "ScriptError: " + raw[len("Execute "):]
    if raw.startswith("ExecError:"):
        return "ScriptError" + raw[len("ExecError:"):]
    return raw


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
