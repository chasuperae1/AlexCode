"""Execute（Code Mode）卡片：默认展开脚本与结果，可折叠成一行摘要。"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import RichLog, Static

from alex.core.tool_output import execute_summary
from alex.ui.cards.base import HeadToggleMixin


_MAX_CODE_ROWS = 12
_MAX_OUT_ROWS = 10


class ExecuteCard(HeadToggleMixin, Vertical):
    """一次 Execute 调用：头部说明脚本在做什么，正文展示代码与结果。"""

    can_focus = True

    BINDINGS = [
        Binding("space", "toggle", "Expand", show=False),
        Binding("enter", "toggle", "Expand", show=False),
    ]

    DEFAULT_CSS = """
    ExecuteCard {
        height: auto;
        margin: 0 0 1 0;
        padding: 0 1;
        background: transparent;
        border: round $primary 35%;
    }
    ExecuteCard.-failed { border: round $error 40%; }
    ExecuteCard:focus, ExecuteCard:focus-within { border: round $primary; }
    ExecuteCard .exc-head { height: 1; }
    ExecuteCard .exc-head:hover { background: $boost; }
    ExecuteCard .exc-title {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    ExecuteCard .exc-hint {
        width: auto;
        padding: 0 1 0 2;
        color: $text-muted;
    }
    ExecuteCard .exc-body { height: auto; display: none; }
    ExecuteCard.-open .exc-body { display: block; }
    ExecuteCard .exc-meta { height: 1; color: $text-muted; }
    ExecuteCard .exc-code {
        height: 1;
        background: transparent;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 0;
    }
    ExecuteCard .exc-out-label { height: 1; color: $text-muted; }
    ExecuteCard .exc-out {
        height: 1;
        background: transparent;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 0;
    }
    """

    def __init__(self, payload: dict, theme, **kwargs) -> None:
        super().__init__(classes="execute-card", **kwargs)
        self._payload = dict(payload or {})
        self._theme = theme
        self._code = str(self._payload.get("code") or "").replace("\r\n", "\n")
        self._result = str(
            self._payload.get("result")
            or self._payload.get("text")
            or ""
        ).replace("\r\n", "\n")
        self._ok = bool(self._payload.get("ok", True))
        self._elapsed = float(self._payload.get("elapsed", 0.0) or 0.0)
        self._timeout = int(self._payload.get("timeout", 60) or 60)
        self._summary = str(self._payload.get("summary") or "")
        if not self._summary:
            self._summary, _chips = execute_summary(self._code)
        self._code_lines = self._code.splitlines() or [""]
        self._open = True
        self._ready = False

        self._title = Static(self._title_text(), classes="exc-title")
        self._hint = Static(self._hint_text(), classes="exc-hint")
        self._head = Horizontal(self._title, self._hint, classes="exc-head")
        self._meta = Static(self._meta_text(), classes="exc-meta")
        self._code_log = RichLog(
            wrap=True,
            min_width=1,
            markup=False,
            highlight=False,
            auto_scroll=False,
            classes="exc-code",
        )
        self._out_label = Static("", classes="exc-out-label")
        self._out = RichLog(
            wrap=True,
            min_width=1,
            markup=False,
            highlight=False,
            auto_scroll=False,
            classes="exc-out",
        )

    # ------------------------------------------------------------ 文案
    def _title_text(self) -> Text:
        theme = self._theme
        text = Text()
        icon = "✓ " if self._ok else "✗ "
        text.append(icon, style=f"bold {theme.success if self._ok else theme.error}")
        text.append("Execute", style=f"bold {theme.foreground}")
        if self._summary:
            text.append(" · ", style=theme.secondary)
            text.append(self._summary, style=theme.primary)
        text.append(" · ", style=theme.secondary)
        text.append(f"{len(self._code_lines)} line{'s' if len(self._code_lines) != 1 else ''}", style=theme.secondary)
        if self._elapsed:
            text.append(f" · {self._elapsed:.1f}s", style=theme.secondary)
        return text

    def _hint_text(self) -> Text:
        label = "Space Collapse" if self._open else "Space Expand"
        return Text(label, style=self._theme.secondary)

    def _meta_text(self) -> Text:
        theme = self._theme
        text = Text()
        text.append(
            "Python script",
            style=theme.secondary,
        )
        text.append(
            f" · timeout {self._timeout}s",
            style=theme.secondary,
        )
        if not self._ok:
            text.append(" · failed", style=f"bold {theme.error}")
        return text

    def _code_text_lines(self) -> list[Text]:
        theme = self._theme
        lines: list[Text] = []
        for index, line in enumerate(self._code.splitlines() or [""], 1):
            item = Text()
            item.append(f"{index:>3} ", style=theme.secondary)
            item.append(line, style=theme.foreground)
            lines.append(item)
        return lines

    def _output_label(self) -> Text:
        theme = self._theme
        lines = self._result.splitlines()
        text = Text()
        label = "Result" if self._ok else "Error"
        text.append(f"{label} · {len(lines)} line{'s' if len(lines) != 1 else ''}",
                    style=f"bold {theme.secondary}")
        return text

    def _write_result(self) -> None:
        text = self._result.strip()
        self._out_label.display = bool(text)
        self._out.display = bool(text)
        if not text:
            self._out.styles.height = 1
            return
        self._out_label.update(self._output_label())
        self._out.clear()
        style = self._theme.foreground if self._ok else self._theme.error
        for line in self._result.splitlines():
            self._out.write(Text(line, style=style))
        self._out.styles.height = min(
            _MAX_OUT_ROWS, max(1, len(self._result.splitlines()))
        )

    # ------------------------------------------------------------ 组装
    def compose(self) -> ComposeResult:
        yield self._head
        with Vertical(classes="exc-body"):
            yield self._meta
            yield self._code_log
            yield self._out_label
            yield self._out

    def on_mount(self) -> None:
        self.add_class("-open")
        self.set_class(not self._ok, "-failed")
        self._ready = True
        for line in self._code_text_lines():
            self._code_log.write(line)
        if self._result.strip():
            self._write_result()
        self._code_log.styles.height = min(
            _MAX_CODE_ROWS, max(1, len(self._code_lines))
        )
        self.call_after_refresh(self._sync_height)

    def on_resize(self, event) -> None:
        self._sync_height()

    def _sync_height(self) -> None:
        if not self._open:
            return
        rows = 0
        try:
            rows = self._code_log.virtual_size.height
        except Exception:
            rows = 0
        if rows <= 0:
            rows = len(self._code_lines)
        self._code_log.styles.height = min(_MAX_CODE_ROWS, max(1, rows))

    def action_toggle(self) -> None:
        self._open = not self._open
        self.set_class(self._open, "-open")
        self._hint.update(self._hint_text())
        if self._open:
            self.call_after_refresh(self._sync_height)
            self.call_after_refresh(self.scroll_visible)
