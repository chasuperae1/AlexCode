"""工具族卡片：折叠时一行回答“什么工具、对什么目标、结果如何”。

内置 Task / WebSearch / MCP / Secrets 与未知工具都挂这一张卡；展开才看完整
参数与结果预览。数据来自 ``alex.core.tool_output.tool_card``，实时、历史回放
与子代理页共用同一份字段，不在这里二次拼装。
"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from alex.core.tool_output import FAMILY_ICONS
from alex.ui.cards.base import HeadToggleMixin

# 标题右侧固定占位：pill + 耗时 + 提示
_HEAD_FIXED_CELLS = 30
_TARGET_MAX = 56
_HINT_COLLAPSE = "Space Collapse"
_HINT_EXPAND = "Space Expand"
_FOOT_HINT = "Space Collapse · Esc Back"


class ToolFamilyCard(HeadToggleMixin, Vertical):
    """单次工具调用的只读卡片：默认收起，点击标题或 Space 展开。"""

    can_focus = True

    BINDINGS = [
        Binding("space", "toggle", "Expand", show=False),
        Binding("enter", "toggle", "Expand", show=False),
    ]

    DEFAULT_CSS = """
    ToolFamilyCard {
        height: auto;
        margin: 0 0 1 2;
        padding: 0 1;
        background: transparent;
        border: round $primary 35%;
    }
    ToolFamilyCard.-running { border: round $warning 40%; }
    ToolFamilyCard.-failed { border: round $error 40%; }
    ToolFamilyCard .tfc-head { height: 1; }
    ToolFamilyCard .tfc-head:hover { background: $boost; }
    ToolFamilyCard .tfc-title {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    ToolFamilyCard .tfc-pill {
        width: auto;
        height: 1;
        padding: 0 1 0 2;
        color: $text-muted;
    }
    ToolFamilyCard .tfc-meta {
        width: auto;
        height: 1;
        padding: 0 0 0 1;
        color: $text-muted;
    }
    ToolFamilyCard .tfc-hint {
        width: auto;
        height: 1;
        padding: 0 1 0 2;
        color: $text-muted;
    }
    ToolFamilyCard .tfc-body {
        height: auto;
        display: none;
        padding: 0 1;
    }
    ToolFamilyCard.-open .tfc-body { display: block; }
    ToolFamilyCard .tfc-foot {
        height: 2;
        display: none;
        padding: 0 1;
        border-top: solid $primary 30%;
    }
    ToolFamilyCard.-open .tfc-foot { display: block; }
    ToolFamilyCard .tfc-foot-text {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $text-muted;
    }
    ToolFamilyCard .tfc-foot-hint {
        width: auto;
        height: 1;
        color: $text-muted;
    }
    ToolFamilyCard:focus, ToolFamilyCard:focus-within { border: round $primary; }
    """

    _FIELDS = frozenset(
        {
            "name",
            "family",
            "state",
            "ok",
            "elapsed",
            "target",
            "status",
            "meta",
            "args",
            "result",
            "hits",
            "entries",
            "error",
            "foot",
            "has_diff",
            "path",
        }
    )

    def __init__(self, entry: dict, theme, **kwargs) -> None:
        super().__init__(classes="tool-card", **kwargs)
        self._entry = dict(entry or {})
        self._theme = theme
        self._open = False
        self._title = Static(self._title_text(), classes="tfc-title")
        self._pill = Static(self._pill_text(), classes="tfc-pill")
        self._meta = Static(self._meta_text(), classes="tfc-meta")
        self._hint = Static(self._hint_text(), classes="tfc-hint")
        self._head = Horizontal(
            self._title,
            self._pill,
            self._meta,
            self._hint,
            classes="tfc-head",
        )
        self._body = Static(self._body_text(), classes="tfc-body")
        self._foot_text = Static(self._foot_text_value(), classes="tfc-foot-text")
        self._foot_hint = Static(_FOOT_HINT, classes="tfc-foot-hint")
        self._foot = Horizontal(
            self._foot_text, self._foot_hint, classes="tfc-foot"
        )
        self._pill.display = bool(str(self._entry.get("status") or ""))

    # ------------------------------------------------------------ 文案
    def _tone(self) -> str:
        state = str(self._entry.get("state") or "")
        theme = self._theme
        if state == "failed":
            return theme.error
        if state == "running":
            return theme.warning
        return theme.primary

    def _title_text(self) -> Text:
        theme = self._theme
        family = str(self._entry.get("family") or "generic")
        text = Text()
        text.append(f"{FAMILY_ICONS.get(family, '▸')} ", style=f"bold {self._tone()}")
        text.append(
            str(self._entry.get("name") or "Tool"),
            style=f"bold {theme.foreground}",
        )
        target = _clip(str(self._entry.get("target") or ""), _TARGET_MAX)
        if target:
            text.append(" ")
            text.append(target, style=theme.foreground)
        return text

    def _pill_text(self) -> Text:
        status = str(self._entry.get("status") or "").strip()
        if not status:
            return Text("")
        theme = self._theme
        if status == "failed":
            color = theme.error
        elif status in {"in_progress", "running"}:
            color = theme.warning
        elif status == "completed":
            color = theme.success
        else:
            color = theme.secondary
        return Text(status, style=color)

    def _meta_text(self) -> Text:
        meta = str(self._entry.get("meta") or "").strip()
        return Text(meta, style=self._theme.secondary)

    def _hint_text(self) -> Text:
        return Text(
            _HINT_COLLAPSE if self._open else _HINT_EXPAND,
            style=self._theme.secondary,
        )

    def _foot_text_value(self) -> Text:
        return Text(
            str(self._entry.get("foot") or "").strip(),
            style=self._theme.secondary,
        )

    def _body_text(self) -> Text:
        """展开态：参数表 → 结果列表 / 密钥条目 → 结果预览或失败原因。"""
        theme = self._theme
        lines: list[Text] = []
        args = self._entry.get("args")
        if isinstance(args, dict):
            for key, value in args.items():
                line = Text()
                line.append(f"{key}: ", style=theme.secondary)
                line.append(str(value), style=theme.foreground)
                lines.append(line)
        for index, hit in enumerate(self._entry.get("hits") or [], 1):
            if not isinstance(hit, dict):
                continue
            head = Text()
            head.append(f"{index}. ", style=theme.accent)
            head.append(str(hit.get("title") or ""), style=theme.foreground)
            lines.append(head)
            if hit.get("link"):
                lines.append(Text(f"   {hit['link']}", style=theme.secondary))
            if hit.get("snippet"):
                lines.append(Text(f"   {hit['snippet']}", style=theme.secondary))
        entries = self._entry.get("entries")
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict):
                continue
            line = Text()
            line.append(str(item.get("name") or "?"), style=theme.foreground)
            line.append(
                f" · {item.get('kind') or 'token'} · {item.get('chars') or 0} chars",
                style=theme.secondary,
            )
            lines.append(line)
        result = str(self._entry.get("result") or "")
        error = str(self._entry.get("error") or "")
        if (result or error) and lines:
            lines.append(Text(""))
        if result:
            lines.append(
                Text(result, style=theme.error if error else theme.foreground)
            )
        elif error:
            lines.append(Text(error, style=theme.error))
        if not lines:
            lines.append(Text("No arguments or output.", style=theme.secondary))
        return Text("\n").join(lines)

    # ------------------------------------------------------------ 组装
    def compose(self) -> ComposeResult:
        yield self._head
        yield self._body
        yield self._foot

    def on_mount(self) -> None:
        self._refresh()

    def _refresh(self) -> None:
        self._title.update(self._title_text())
        self._pill.update(self._pill_text())
        self._pill.display = bool(str(self._entry.get("status") or ""))
        self._meta.update(self._meta_text())
        self._hint.update(self._hint_text())
        self._body.update(self._body_text())
        self._foot_text.update(self._foot_text_value())
        state = str(self._entry.get("state") or "")
        self.set_class(state == "running", "-running")
        self.set_class(state == "failed", "-failed")

    def update_payload(self, patch: dict) -> None:
        """同一调用的一次更新：只认已知字段，空值不覆盖已有内容。"""
        if not isinstance(patch, dict):
            return
        changed = False
        for key, value in patch.items():
            if key not in self._FIELDS or key == "call_id":
                continue
            if value is None or value == "" or value == {} or value == []:
                continue
            if self._entry.get(key) == value:
                continue
            self._entry[key] = value
            changed = True
        if changed:
            self._refresh()

    def set_theme(self, theme) -> None:
        self._theme = theme
        self._refresh()

    # ------------------------------------------------------------ 交互
    def action_toggle(self) -> None:
        self._open = not self._open
        self.set_class(self._open, "-open")
        self._hint.update(self._hint_text())
        self.focus()


def _clip(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"
