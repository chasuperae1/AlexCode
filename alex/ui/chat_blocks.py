"""主聊天区与子会话页共用的内容组件。

这里只负责“看起来长什么样”：主题、预排版宽度、渲染缓存上下文由宿主传入，
组件本身不带任何会话状态。主区实时、主区历史、子代理详情三条路径都从这
里取控件，同类记录在同一主题下因此有相同的排版、颜色和折叠行为；宿主各自
管理滚动、导航和输入，不需要也不允许复用同一个控件实例。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from rich.text import Text
from textual.widgets import Collapsible, Static

from alex.core.tool_output import (
    FILE_TOOLS,
    SHELL_TOOLS,
    tool_label as _tool_label,
)
from alex.ui.cards import PermissionDiffCard, ShellPermissionCard
from alex.ui.files import Attachment, FileAttachmentCard, split_file_links
from alex.ui.markdown import MarkdownStatic
from alex.ui.sources import format_bytes


@dataclass(frozen=True)
class BlockContext:
    """宿主差异只有三样：预排版宽度、app 引用、渲染缓存上下文。"""

    width: int = 0
    app: Any = None
    context: Any = None


EMPTY_CONTEXT = BlockContext()


# 这些规则同时作用于主区聊天容器与子会话页：一处定义，两个作用域。
BLOCK_CSS = """
    {scope} .md {{
        background: $background;
        margin: 0 0 1 0;
        padding: 0;
    }}
    {scope} .role {{
        color: $primary;
        text-style: bold;
        margin-top: 1;
    }}
    {scope} .role-user {{
        color: $accent;
        text-style: bold;
        margin-top: 1;
    }}
    {scope} .debug {{
        background: $background;
        border: none;
        padding-left: 0;
        margin: 1 2 0 0;
    }}
    {scope} .debug:focus-within {{
        background-tint: $background 0%;
    }}
    {scope} .debug CollapsibleTitle {{
        background: $background;
        padding: 0;
    }}
    {scope} .debug CollapsibleTitle:hover,
    {scope} .debug CollapsibleTitle:focus {{
        background: $background;
        color: $foreground;
    }}
    {scope} .debug-body {{
        height: auto;
        padding: 0 1 0 0;
    }}
    {scope} .tool-line {{
        height: auto;
        padding: 0 1 0 0;
        margin: 0;
    }}
    {scope} .tool-line-verifier {{
        padding: 0 1 0 0;
    }}
    {scope} .role-verifier {{
        color: $secondary;
        text-style: bold;
        margin-top: 1;
    }}
"""


def block_css(scope: str) -> str:
    """把共用块样式挂到指定容器下（主区 ``ChatLog``，子页 ``#subagent-chat``）。"""
    return BLOCK_CSS.format(scope=scope)


def role_block(name: str, theme, *, classes: str = "role") -> Static:
    """角色行：主区叫 Alex，子页叫 Subagent，样式与类名保持同一份。"""
    return Static(Text(name, style=f"bold {theme.primary}"), classes=classes)


def markdown_block(
    content: str,
    theme,
    *,
    classes: str = "md",
    ctx: BlockContext = EMPTY_CONTEXT,
) -> MarkdownStatic:
    """正文块。宽度已知时先按已知宽度预排，避免挂载后再重排一帧。"""
    return MarkdownStatic(
        content,
        classes=classes,
        app=ctx.app if ctx.width > 0 else None,
        width=ctx.width if ctx.width > 0 else 0,
        context=ctx.context,
    )


def content_widgets(
    content: str,
    theme,
    *,
    classes: str = "md",
    ctx: BlockContext = EMPTY_CONTEXT,
) -> list:
    """回答正文：文件链接换成附件卡，其余文字仍走 Markdown。"""
    parts = split_file_links(content)
    widgets: list = []
    for part in parts:
        if isinstance(part, Attachment):
            widgets.append(FileAttachmentCard(part, theme))
            continue
        if part.strip():
            widgets.append(markdown_block(part, theme, classes=classes, ctx=ctx))
    return widgets


def thinking_text(text: str, theme) -> Text:
    return Text(text, style=theme.secondary)


def thinking_box(
    text: str,
    theme,
    *,
    elapsed: float | None = None,
    collapsed: bool = True,
) -> tuple[Collapsible, Static]:
    """一段思考：默认收起的折叠行；返回 (折叠控件, 正文控件)。"""
    body = Static(thinking_text(text, theme), classes="debug-body")
    title = "Thinking…" if elapsed is None else f"Thinking · {elapsed:.1f}s"
    box = Collapsible(body, title=title, collapsed=collapsed, classes="debug")
    return box, body


def thinking_record(text: str, theme) -> Collapsible:
    """历史 / 子页里已结束的思考：标题用字符数，默认收起。"""
    box, _body = thinking_box(text, theme)
    box.title = f"Thinking · {len(text):,} chars"
    return box


def event_line(kind: str, content: str, theme) -> Text:
    """事件流的一行：工具 / MCP / 技能 / 规则 / 结果。"""
    styles = {
        "tool": ("▸ ", theme.secondary),
        "mcp": ("▸ ", theme.accent),
        "skill": ("◆ ", theme.warning),
        "rule": ("· ", theme.secondary),
        "result": ("✓ ", theme.success),
        "error": ("✗ ", theme.error),
    }
    prefix, color = styles.get(kind, ("· ", theme.secondary))
    return Text(f"{prefix}{content}", style=color)


# 文件类工具行的文案格式：``<工具> <目标> · <片段> · <耗时>``。
# 生成端只有 tool_summary 一处，这里的解析因此是确定的；解析不出来一律回落。
_ELAPSED = re.compile(r"^\d+(?:\.\d+)?s$")
_TARGET_MAX = 72
# 没有目标可写、但同样只报名字的写类工具：名字压暗，和文件类工具保持同一层级
_PLAIN_TOOLS = frozenset({"Edit", "Write", "LS"})


def split_tool_brief(text: str) -> tuple[str, str, list[str]] | None:
    """``Read a/b.py:12-40 · 29 lines · 0.3s`` → (Read, 目标, 片段列表)。"""
    head, sep, rest = str(text or "").partition(" ")
    if not sep or (head not in FILE_TOOLS and head != "Execute"):
        return None
    if rest.startswith("·"):  # "Read · 0.3s"：旧文案没有目标
        return None
    parts = [part.strip() for part in rest.split(" · ")]
    if not parts or not parts[0]:
        return None
    target = parts[0]
    if target in {"done", "failed"} or _ELAPSED.match(target):
        return None
    return head, target, [part for part in parts[1:] if part]


def shorten_target(target: str, limit: int = _TARGET_MAX) -> str:
    """长路径中间省略：保留末两级目录与文件名，正则模式原样保留。"""
    if len(target) <= limit or target.startswith("/"):
        return target
    tail = target[-(limit - 1):]
    slash = tail.find("/")
    if slash > 0:
        tail = tail[slash:]
    return f"…{tail}"


def _append_target(line: Text, target: str, theme) -> None:
    """目标占主位：目录压暗、文件名提亮；Grep 的模式用强调色。"""
    target = shorten_target(target)
    if len(target) > 2 and target.startswith("/") and target.endswith("/"):
        line.append(target, style=theme.accent)
        return
    head, sep, base = target.rpartition("/")
    if sep and base:
        line.append(head + "/", style=theme.secondary)
        line.append(base, style=theme.foreground)
    else:
        line.append(target, style=theme.foreground)


def tool_run_line(name: str, target: str, theme) -> Text:
    """运行中的文件类工具行：``▸ Read a/b.py``，参数没到位就只有工具名。"""
    line = Text()
    line.append("▸ ", style=theme.secondary)
    line.append(name, style=theme.secondary)
    if target:
        line.append(" ")
        _append_target(line, target, theme)
    line.append(" …", style=theme.secondary)
    return line


def tool_line(text: str, ok: bool, theme) -> Text:
    """完成后的工具行：✓/✗ + 工具名 + 目标 + 片段，Subagent 名称用主色。"""
    line = Text()
    line.append("✓ " if ok else "✗ ", style=theme.success if ok else theme.error)
    brief = split_tool_brief(text)
    if brief is not None:
        name, target, chips = brief
        line.append(name, style=theme.secondary)
        line.append(" ")
        _append_target(line, target, theme)
        for index, chip in enumerate(chips):
            line.append(" · ", style=theme.secondary)
            # Grep 的搜索范围排在第一位，用正文色提到目标同一层
            scope = index == 0 and ("/" in chip or "*" in chip)
            line.append(chip, style=theme.foreground if scope else theme.secondary)
        return line
    if text.startswith("Subagent"):
        head, sep, tail = text.partition(" · ")
        line.append(head, style=theme.primary)
        if sep:
            line.append(sep + tail, style=theme.foreground)
        return line
    head, sep, rest = text.partition(" ")
    if sep and head in _PLAIN_TOOLS:
        line.append(head, style=theme.secondary)
        line.append(" " + rest, style=theme.foreground)
    else:
        line.append(text, style=theme.foreground)
    return line


def skill_line(name: str, size: int, elapsed: float, theme) -> Text:
    line = Text()
    line.append("◆ ", style=theme.warning)
    line.append(
        f"Skill {name} · read {format_bytes(size)} · {elapsed:.1f}s",
        style=theme.warning,
    )
    return line


def tool_row(renderable, *, classes: str = "tool-line") -> Static:
    return Static(renderable, classes=classes)


def tool_label(name: str) -> tuple[str, str]:
    """工具名 → (事件类型, 展示文案)。实现放在 core，UI 只做再导出。"""
    return _tool_label(name)


def diff_card(
    diff_text: str,
    theme,
    *,
    clock: str = "",
    path_hint: str = "",
) -> Any | None:
    """unified diff → 可折叠 diff 卡；解析不出来返回 None（调用方降级成一行）。"""
    import time

    from alex.screens.diff import diff_lines, first_changed_line, parse_diff
    from alex.ui.cards import ToolDiffCard

    try:
        files = parse_diff(diff_text)
        if not files:
            return None
        lines = diff_lines(diff_text, dark=theme.dark)
        if len(files) == 1 and lines:
            # 路径与 +/− 数已经在标题上，正文不再重复这一行
            lines = lines[1:]
    except Exception:
        return None
    additions = sum(item.additions for item in files)
    deletions = sum(item.deletions for item in files)
    # diff 里偶尔没有文件头（只给了 hunk），这时用工具参数里的真实路径兜底，
    # 标题行绝不能只剩一个图标
    parsed_path = files[0].path.strip()
    if parsed_path in ("", "(unknown)"):
        parsed_path = path_hint.strip() or "(unknown)"
    path = parsed_path
    if len(files) > 1:
        extra = len(files) - 1
        path = f"{path}  +{extra} more file{'s' if extra != 1 else ''}"
    return ToolDiffCard(
        path,
        (additions, deletions),
        lines,
        clock or time.strftime("%H:%M:%S"),
        theme,
        line=first_changed_line(files[0]),
    )


def permission_class(tool_name: str):
    """shell 类工具用独立的命令卡；文件类工具仍走 diff 卡。"""
    return ShellPermissionCard if tool_name in SHELL_TOOLS else PermissionDiffCard


def permission_card(
    payload: dict,
    theme,
    on_choice: Callable[[str], None] | None = None,
    *,
    readonly: bool = False,
) -> Any:
    """权限卡：子页打开的是与主区同一个待决请求，只是不抢焦点。"""
    card = permission_class(str(payload.get("tool") or ""))(
        payload,
        theme,
        on_choice or (lambda _choice: None),
    )
    if readonly:
        card.can_focus = False
    return card


def shell_result_card(payload: dict, theme) -> ShellPermissionCard:
    """一次 shell 调用的完成卡：命令、输出、退出码，只读不可确认。"""
    card = ShellPermissionCard(payload, theme, lambda _choice: None)
    card.can_focus = False
    state = str(payload.get("state") or "done")
    card.set_state(state if state in {"done", "failed", "denied"} else "done")
    card.set_output(
        str(payload.get("stdout") or ""),
        exit_code=int(payload.get("exit_code", 0) or 0),
        failed=state == "failed",
        path=str(payload.get("output_path") or ""),
        line_count=int(payload.get("line_count", 0) or 0),
    )
    return card
