"""聊天流里的基础控件：输入框、消息块、单次 / 整轮 diff 卡片。"""

from __future__ import annotations

import json
import re

from rich.style import Style
from rich.text import Text
from typing import Any
from textual import events, on
from textual.color import Color
from textual._wrap import compute_wrap_offsets
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static
from termui import PromptInput as TermPromptInput

from alex.core.formatting import format_tokens as _format_tokens  # noqa: F401
from alex.ui.constants import _IMAGE_TOKEN


def anchor_terminal_cursor(widget) -> None:
    """把终端光标锚到控件真实位置，避免输入法候选窗跑偏。"""
    try:
        widget.app.cursor_position = widget.cursor_screen_offset
    except Exception:
        return
    widget.refresh()


class PromptInput(TermPromptInput):
    """输入框：图片占位符用独立配色，退格整体删除。"""

    TOKEN_STYLE = Style(color="#c7d0ff", bgcolor="#2b3350", bold=True)
    # 输入框最多显示多少行内容（不含上下边框）
    MAX_VISIBLE_LINES = 6
    _last_height: int | None = None
    _last_highlight_text: str | None = None
    _frameless = False

    BINDINGS = [
        # 有些终端把 Ctrl+V 自己吃掉做文本粘贴，这条按键能绕过去
        Binding("ctrl+alt+v", "paste_image", "Paste image", show=False),
    ]

    def set_frameless(self, enabled: bool = True) -> None:
        """嵌进外层输入框容器时去掉自身边框，由外层统一画框。"""
        self._frameless = bool(enabled)
        if enabled:
            transparent = Color(0, 0, 0, 0)
            self.styles.border = ("none", transparent)
            self.styles.padding = 0
            self.styles.margin = 0
            self.styles.background = transparent
        self._last_height = None
        self._sync_height()

    def _sync_height(self) -> None:
        """按实际显示行数（含自动换行）调整高度，最多 6 行。"""
        try:
            width = self.scrollable_content_region.size.width - self.gutter_width
        except Exception:
            width = 0
        if width <= 0:
            lines = self.text.count("\n") + 1
        else:
            try:
                lines = sum(
                    len(compute_wrap_offsets(line, width, tab_size=4)) + 1
                    for line in self.document.lines
                )
            except Exception:
                lines = self.text.count("\n") + 1
        lines = min(self.MAX_VISIBLE_LINES, max(1, lines))
        height = lines if self._frameless else lines + 2  # 外层框自己负责上下边框
        # 高度未变时跳过赋值，避免触发不必要的布局重排
        if height == self._last_height:
            return
        self._last_height = height
        if self.styles.height != height:
            self.styles.height = height

    def on_resize(self) -> None:
        self._last_height = None  # 窗口大小变化时清缓存
        self._sync_height()

    def on_focus(self, event) -> None:
        # 首次聚焦时主动锚定终端光标，避免输入法候选窗先出现在左上角。
        self.call_after_refresh(lambda: anchor_terminal_cursor(self))

    def action_paste(self) -> None:
        # TextArea.action_paste 是同步方法，异步逻辑放 worker 里跑
        self.run_worker(self._paste(), exclusive=True)

    async def _paste(self) -> None:
        handler = getattr(self.app, "paste_clipboard_image", None)
        if handler is not None and await handler():
            return
        super().action_paste()

    def action_paste_image(self) -> None:
        """Ctrl+Alt+V：终端吃掉 Ctrl+V 时的备份通道，直接读剪贴板图片。"""
        handler = getattr(self.app, "paste_clipboard_image", None)
        if handler is not None:
            self.run_worker(handler())

    @on(events.Paste)
    async def _on_paste_image(self, event: events.Paste) -> None:
        """终端送来的粘贴是空的时候，说明图片被它吞了：顺带查一次剪贴板。

        Kitty/Ghostty/Windows Terminal 对纯图片剪贴板只发一个空的 bracketed
        paste（甚至什么都不发）。opencode 也是这么补的：先看剪贴板，再退回
        文本粘贴。
        """
        if (event.text or "").strip():
            return
        handler = getattr(self.app, "paste_clipboard_image", None)
        if handler is None:
            return
        event.prevent_default()
        self.run_worker(handler())

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._apply_token_style()

    def _apply_token_style(self) -> None:
        theme = getattr(self, "_theme", None)
        if theme is not None:
            theme.syntax_styles["image-token"] = self.TOKEN_STYLE

    def watch_disabled(self, disabled: bool) -> None:
        """把输入框的禁用状态同步给外层输入框容器（语音入口随之变灰）。"""
        parent = self.parent
        while parent is not None:
            sync = getattr(parent, "sync_prompt_disabled", None)
            if callable(sync):
                sync(disabled)
                return
            parent = parent.parent

    def on_text_area_changed(self, event) -> None:
        super().on_text_area_changed(event)
        # 文本一变就按出现位置重排占位符：删图后编号立刻回到 1..N，
        # 下一张新图才会重新用 image-1，而不是接着历史序号往上加。
        compact = getattr(self.app, "_compact_pasted_tokens", None)
        if compact is not None:
            compact(self)

    def _set_theme(self, theme: str) -> None:
        super()._set_theme(theme)
        self._apply_token_style()

    def _build_highlight_map(self) -> None:
        super()._build_highlight_map()
        highlights = getattr(self, "_highlights", None)
        document = getattr(self, "document", None)
        if highlights is None or document is None:
            return
        # 文本未变时跳过高亮重算
        current_text = document.text
        if current_text == self._last_highlight_text:
            return
        self._last_highlight_text = current_text
        # 位置按 UTF-8 字节计算，和 TextArea 渲染高亮的方式一致
        for row, text in enumerate(document.lines):
            text = str(text)
            for match in _IMAGE_TOKEN.finditer(text):
                start = len(text[: match.start()].encode("utf-8"))
                end = len(text[: match.end()].encode("utf-8"))
                highlights[row].append((start, end, "image-token"))

    async def _on_key(self, event) -> None:
        # TextArea 自带 F6 = 选中当前行，这里改成粘贴剪贴板图片
        if event.key == "f6":
            event.stop()
            event.prevent_default()
            self.action_paste()
            return
        if event.key in {"backspace", "ctrl+h"} and self._delete_image_token():
            event.stop()
            event.prevent_default()
            return
        await super()._on_key(event)

    def _delete_image_token(self) -> bool:
        """光标紧跟在 [image-N] 后面时，整个占位符一次删掉。"""
        selection = self.selection
        if selection.start != selection.end:
            return False
        row, col = self.cursor_location
        line = str(self.document.get_line(row))
        match = re.search(r"\[image-\d+\]$", line[:col])
        if match is None:
            return False
        self.delete((row, match.start()), (row, col))
        return True


class UserMessage(Static):
    """可点击的用户消息，点击后打开消息操作菜单。"""

    def __init__(
        self,
        renderable,
        *,
        exchange_id: int | None = None,
        message_text: str = "",
        **kwargs,
    ) -> None:
        super().__init__(renderable, **kwargs)
        self.exchange_id = exchange_id
        self.message_text = message_text


def auto_followup_data(content) -> dict[str, Any]:
    """把会话自动发起轮次的 JSON 历史（或字典）整理成界面字段。"""
    data: dict = {}
    if isinstance(content, dict):
        data = content
    elif isinstance(content, str):
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            data = parsed
    followup = str(
        data.get("followup")
        or data.get("text")
        or data.get("display")
        or ""
    ).strip()
    # 兼容旧历史中已经落盘的 RequestReload follow-up 展示。
    for prefix in ("↻ Auto-verified after reload:", "↻ 重载后自动验证："):
        if followup.startswith(prefix):
            followup = followup.split(prefix, 1)[1].strip()
            break
    label = str(data.get("label") or "Session").strip()
    if label == "重载后验证":  # legacy history payloads
        label = "Post-reload verification"
    trigger = str(data.get("trigger") or "session").strip()
    status = str(data.get("status") or "").strip()
    prompt = str(data.get("prompt") or "").strip()
    if not prompt:
        parts = []
        if status:
            parts.append(f"Runtime was reloaded automatically ({status}).")
        if followup:
            parts.append(f"Follow-up: {followup}")
        prompt = "\n\n".join(parts)
    created_at = str(data.get("created_at") or "").strip()
    time_label = created_at.split()[-1] if created_at else ""
    return {
        "label": label,
        "followup": followup,
        "trigger": trigger,
        "status": status,
        "prompt": prompt,
        "time": time_label,
        "hidden": bool(data.get("hidden")),
    }


class AutoFollowupBlock(Vertical):
    """会话自动发起的轮次：独立于用户气泡，并可展开实际 prompt。"""

    can_focus = True

    BINDINGS = [
        Binding("enter", "toggle_payload", "Expand/collapse", show=False),
        Binding("space", "toggle_payload", "Expand/collapse", show=False),
    ]

    def __init__(
        self,
        content,
        theme,
        *,
        exchange_id: int | None = None,
    ) -> None:
        super().__init__(classes="auto-followup")
        self.exchange_id = exchange_id
        self.payload = auto_followup_data(content)
        self._theme = theme
        self._expanded = False
        self._head = Static(classes="auto-head")
        self._text = Static(classes="auto-text")
        self._hint = Static(classes="auto-hint")
        self._toggle = Static(classes="auto-toggle")
        self._foot = Horizontal(self._hint, self._toggle, classes="auto-foot")
        self._payload = Static(classes="auto-payload")

    def compose(self) -> ComposeResult:
        yield self._head
        yield self._text
        yield self._foot
        yield self._payload

    def on_mount(self) -> None:
        self._sync()

    @property
    def expanded(self) -> bool:
        return self._expanded

    def action_toggle_payload(self) -> None:
        self._expanded = not self._expanded
        self._sync()
        if self._expanded:
            self.call_after_refresh(self._reveal)

    def _reveal(self) -> None:
        try:
            self.scroll_visible(animate=False)
        except Exception:
            pass

    def on_click(self, event) -> None:
        event.stop()
        self.focus()
        self.action_toggle_payload()

    def _sync(self) -> None:
        theme = self._theme
        data = self.payload
        head = Text()
        head.append("↻ ", style=f"bold {theme.accent}")
        head.append("AUTO FOLLOW-UP", style=f"bold {theme.accent}")
        head.append(f" · {data['label']}", style=f"bold {theme.secondary}")
        meta = " · ".join(
            item for item in (data["trigger"], data["time"]) if item
        )
        if meta:
            head.append(f"  {meta}", style=theme.secondary)
        self._head.update(head)
        self._text.update(
            Text(data["followup"] or data["label"], style=theme.foreground)
        )
        self._hint.update(
            Text(
                "Auto-initiated by the session · not a user message",
                style=theme.secondary,
            )
        )
        self._toggle.update(
            Text(
                "Hide sent prompt ▴" if self._expanded else "Show sent prompt ▾",
                style=theme.secondary,
            )
        )
        payload = Text()
        payload.append("Actual prompt sent to Alex\n", style=f"bold {theme.secondary}")
        payload.append(data["prompt"], style=theme.foreground)
        self._payload.update(payload)
        self._payload.display = self._expanded
        self.set_class(self._expanded, "-open")


from alex.ui.cards import (  # noqa: E402,F401
    InlineDiffCard,
    PermissionDiffCard,
    ShellPermissionCard,
    TakeoverCard,
    ToolDiffCard,
)
