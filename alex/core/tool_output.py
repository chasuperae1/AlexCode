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
# 需要单独出卡片的工具族：内置工具按族归一，其余落到 generic 兜底
TASK_TOOLS = frozenset({"TaskCreate", "TaskUpdate", "TaskGet", "TaskList"})
SEARCH_TOOLS = frozenset({"WebSearch"})
SECRET_TOOLS = frozenset({"ListSecrets", "RequestSecret"})
CARD_FAMILIES = frozenset({"task", "search", "mcp", "secret", "generic"})
# 卡片图标：与设计稿一致的占位字符
FAMILY_ICONS = {
    "task": "▣",
    "search": "⌕",
    "mcp": "◈",
    "secret": "⚿",
    "generic": "▸",
    "file_change": "▤",
}
# 折叠态一行、展开态限量的统一预算
CARD_TARGET_MAX = 72
CARD_ARG_ROWS = 4
CARD_ARG_LINES = 2
CARD_RESULT_LINES = 8
CARD_RESULT_CHARS = 1200
CARD_HITS = 6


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


def mcp_parts(name: str) -> tuple[str, str]:
    """``mcp__server__tool`` → (server, tool)；不是 MCP 名字就原样放回来。"""
    parts = str(name or "").split("__", 2)
    if len(parts) < 3:
        return "mcp", str(name or "")
    return parts[1] or "mcp", parts[2] or str(name)


def tool_family(name: str) -> str:
    """工具名 → 展示族。卡片只覆盖其中一部分，其余沿用原来的单行。"""
    name = str(name or "")
    if name.startswith("mcp__"):
        return "mcp"
    if name in TASK_TOOLS:
        return "task"
    if name in SEARCH_TOOLS:
        return "search"
    if name in SECRET_TOOLS:
        return "secret"
    if name in PATCH_TOOLS:
        return "file_change"
    if name in FILE_TOOLS:
        return "file"
    if name in SHELL_TOOLS:
        return "shell"
    if name == "Skill":
        return "skill"
    return "generic"


def card_name(name: str) -> str:
    """卡片标题里的工具名：内置任务族归一成 Task，MCP 显示 server · tool。"""
    family = tool_family(name)
    if family == "task":
        return "Task"
    if family == "mcp":
        server, tool = mcp_parts(name)
        return f"{server} · {tool}"
    return str(name or "Tool")


def tool_label(name: str) -> tuple[str, str]:
    """工具名 → (事件类型, 展示文案)。主区、子页、会话层共用一份映射。"""
    local = {"Read", "Write", "Edit", "Glob", "Grep", "PowerShell", "Bash", "Cmd"}
    if name.startswith("mcp__"):
        server, tool = mcp_parts(name)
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


# ---------------------------------------------------------------- 工具族卡片
def _one_line(value: Any, limit: int = CARD_TARGET_MAX) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _block_text(value: Any, limit: int = CARD_TARGET_MAX) -> str:
    """参数值可能带换行：压成最多 ``CARD_ARG_LINES`` 行的短文本。"""
    clean = str(value if value is not None else "").replace("\r\n", "\n")
    lines = [line for line in clean.split("\n") if line.strip()]
    text = "\n".join(lines[:CARD_ARG_LINES])
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _first_arg(args: dict) -> str:
    """MCP 参数只挑第一个说得清的键值对当标题。"""
    for key, value in (args or {}).items():
        if isinstance(value, (dict, list, tuple)):
            continue
        text = _one_line(value, 48)
        if not text:
            continue
        return f'{key} "{text}"' if " " in text else f"{key} {text}"
    return ""


def _compact_args(args: dict) -> str:
    try:
        text = json.dumps(args or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""
    return _one_line(text, 80)


def args_brief(name: str, args: dict) -> str:
    """折叠态标题里的“对什么目标”：各族挑最能说明问题的那一段。"""
    args = args if isinstance(args, dict) else {}
    family = tool_family(name)
    if family == "task":
        task_id = str(args.get("task_id") or "").strip()
        subject = _one_line(args.get("subject"), 56)
        if task_id:
            return f"#{task_id} {subject}".strip()
        return subject
    if family == "search":
        query = _one_line(args.get("query"), 56)
        return f'"{query}"' if query else ""
    if family == "secret":
        return _one_line(args.get("name"), 48)
    if family == "mcp":
        return _first_arg(args)
    return _compact_args(args)


def args_table(args: dict, limit: int = CARD_ARG_ROWS) -> dict[str, str]:
    """展开态的参数表：键保序，值压成短文本；超出预算只留一行计数。"""
    table: dict[str, str] = {}
    if not isinstance(args, dict):
        return table
    for key, value in args.items():
        if len(table) >= limit:
            table["…"] = f"{len(args) - limit} more"
            break
        if isinstance(value, (list, tuple)):
            text = ", ".join(_one_line(item, 40) for item in list(value)[:4])
        elif isinstance(value, dict):
            try:
                text = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                text = str(value)
        else:
            text = str(value)
        table[str(key)] = _block_text(text)
    return table


def result_preview(text: str) -> str:
    """结果预览：≤8 行 / 1200 字符，超出补一行计数。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean:
        return ""
    lines = clean.split("\n")
    hidden = max(0, len(lines) - CARD_RESULT_LINES)
    body = "\n".join(lines[:CARD_RESULT_LINES])
    if len(body) > CARD_RESULT_CHARS:
        body = body[: CARD_RESULT_CHARS].rstrip() + "…"
    if hidden:
        body += f"\n… {hidden} more line{'s' if hidden != 1 else ''}"
    return body


def search_summary(result: str) -> tuple[int, list[dict[str, str]]]:
    """WebSearch 输出 → (命中数, 前几条结果)。"""
    lines = [line.rstrip() for line in str(result or "").splitlines()]
    if not lines:
        return 0, []
    match = re.search(r"(\d+)\s+results?", lines[0])
    count = int(match.group(1)) if match else 0
    hits: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in lines[1:]:
        text = line.strip()
        numbered = re.match(r"^(\d+)\.\s+(.*)$", text)
        if numbered:
            current = {"title": numbered.group(2).strip(), "link": "", "snippet": ""}
            hits.append(current)
            continue
        if current is None:
            continue
        if not current["link"]:
            current["link"] = text
        elif not current["snippet"]:
            current["snippet"] = text
    return (count or len(hits)), hits[:CARD_HITS]


_SECRET_LINE = re.compile(r"^-\s+([^\s(]+)\s+\(([^,]+),\s*(\d+)\s*chars\)")


def secret_entries(result: str) -> list[dict[str, Any]]:
    """ListSecrets 输出 → 名称 / 类型 / 字符数；值本来就取不到。"""
    entries: list[dict[str, Any]] = []
    for line in str(result or "").splitlines():
        match = _SECRET_LINE.match(line.strip())
        if not match:
            continue
        entries.append(
            {
                "name": match.group(1),
                "kind": match.group(2).strip(),
                "chars": int(match.group(3)),
            }
        )
    return entries


def task_fields(result: str) -> dict[str, str]:
    """TaskGet 的正文 → 结构化字段，供卡片展开态复用。"""
    fields: dict[str, str] = {}
    for line in str(result or "").splitlines():
        head, sep, tail = line.partition(":")
        if not sep:
            continue
        key = head.strip().lower()
        value = tail.strip()
        if not value:
            continue
        if key.startswith("task (id="):
            match = re.match(r"Task \(id=([^)]+)\)", head.strip())
            if match:
                fields["id"] = match.group(1)
                fields["subject"] = value
            continue
        if key in {"status", "owner", "description", "blocked by", "blocks"}:
            fields[key.replace(" ", "_")] = value
    return fields


def tool_card(
    name: str,
    args: dict,
    *,
    ok: bool,
    state: str = "",
    elapsed: float = 0.0,
    result: str = "",
) -> dict[str, Any]:
    """一次工具调用的卡片数据。界面、历史、子代理页共用这一份字段约定。"""
    family = tool_family(name)
    args = args if isinstance(args, dict) else {}
    target = args_brief(name, args)
    status = ""
    hits: list[dict[str, str]] = []
    entries: list[dict[str, Any]] = []
    foot = ""
    meta = f"{'done' if ok else _one_line(state or 'failed', 24)} · {elapsed:.1f}s"
    if family == "task":
        status = str(
            args.get("status") or ("pending" if name == "TaskCreate" else "")
        ).strip()
        fields = task_fields(result)
        if not status:
            status = fields.get("status", "")
        task_id = str(args.get("task_id") or fields.get("id") or "").strip()
        if not target:
            target = _one_line(fields.get("subject"), 56)
        if task_id and not target.startswith("#"):
            target = f"#{task_id} {target}".strip()
        foot = "Task · built-in task list"
    elif family == "search":
        count, hits = search_summary(result)
        if ok:
            meta = f"{count} result{'s' if count != 1 else ''} · {elapsed:.1f}s"
        extras = [
            f"{key} {args[key]}"
            for key in ("mode", "count", "max_chars")
            if args.get(key) not in (None, "")
        ]
        foot = " · ".join(extras) or "WebSearch"
    elif family == "secret":
        entries = secret_entries(result)
        if entries:
            meta = f"{len(entries)} stored · {elapsed:.1f}s"
        foot = "values are never shown"
    elif family == "mcp":
        server, tool = mcp_parts(name)
        foot = f"MCP · {server} · {tool}"
    elif family == "file_change":
        foot = "file change"
    else:
        foot = "generic tool"
    return {
        "call_id": "",
        "name": card_name(name),
        "family": family,
        "state": "done" if ok else "failed",
        "ok": bool(ok),
        "elapsed": round(float(elapsed or 0.0), 2),
        "target": target,
        "status": status,
        "meta": meta,
        "args": args_table(args),
        "result": result_preview(result),
        "hits": hits,
        "entries": entries,
        "error": "" if ok else failure_reason(result, state or "failed"),
        "foot": foot,
    }


def tool_card_running(name: str, args: dict | None = None) -> dict[str, Any]:
    """运行中的卡片：只回答“什么工具、对什么目标、还在跑”。"""
    entry = tool_card(name, args or {}, ok=True, state="running")
    entry["state"] = "running"
    entry["meta"] = "running"
    entry["result"] = ""
    entry["error"] = ""
    return entry


def tool_card_brief(name: str, args: dict) -> dict[str, Any]:
    """参数到位后的增量：只带标题与参数表，状态仍留在 running。"""
    entry = tool_card(name, args, ok=True, state="running")
    return {
        "family": entry["family"],
        "target": entry["target"],
        "status": entry["status"],
        "args": entry["args"],
    }
