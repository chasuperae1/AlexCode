"""子代理子会话整页。

页面本身只负责：拿到记录、按 key 维护一张块表、把权限卡交回宿主。
块怎么长——角色行、Markdown、折叠思考、工具行、结果卡——全部复用主聊天区
的 ``alex.ui.chat_blocks``，所以同类记录在两处的排版、颜色和折叠行为一致。

列表在 ``alex/ui/app_subagents.py`` 里，这里只保留点进单个子代理后的页面。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from alex.core.formatting import format_duration
from alex.core.tool_output import SHELL_TOOLS, merge_tool_item
from alex.ui.chat_blocks import (
    block_css,
    diff_card,
    event_line,
    markdown_block,
    permission_card,
    role_block,
    shell_result_card,
    thinking_box,
    thinking_record,
    thinking_text,
    tool_label,
    tool_line,
    tool_row,
    tool_run_line,
)
from alex.ui.cards import ExecuteCard
from alex.ui.markdown import MarkdownStatic


class SubagentScreen(ModalScreen[None]):
    """子会话整页：与主界面同构，但没有输入框。"""

    BINDINGS = [
        Binding("escape", "back", "Back", priority=True),
    ]

    DEFAULT_CSS = (
        """
    SubagentScreen { background: $background; }
    SubagentScreen #subagent-page {
        width: 100%;
        height: 100%;
        padding: 0 0;
    }
    SubagentScreen #subagent-meta {
        height: 1;
        padding: 0 1;
        margin-top: 1;
        color: $text-muted;
    }
    SubagentScreen #subagent-rules {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    SubagentScreen #subagent-scroll {
        height: 1fr;
        border: round $primary 30%;
        margin-top: 1;
        padding: 0 1;
        scrollbar-size-vertical: 0;
    }
    SubagentScreen #subagent-chat {
        height: auto;
        width: 1fr;
    }
    SubagentScreen #subagent-perm {
        height: auto;
        width: 1fr;
    }
    SubagentScreen .subagent-steps {
        height: auto;
        margin: 1 0 1 0;
        padding: 0 1;
        border: round $primary 22%;
        color: $secondary;
    }
    SubagentScreen #subagent-hint {
        height: 1;
        padding: 0 1;
        color: $text-muted;
        text-align: right;
    }
    SubagentScreen #subagent-status {
        height: 1;
        padding: 0 1;
        margin: 1 0;
        color: $text-muted;
    }
    """
        + block_css("#subagent-chat")
    )

    def __init__(
        self,
        record: dict[str, Any],
        theme,
        on_permission: Callable[[str, str, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.subagent_id = str(record.get("id") or "")
        self._record = dict(record)
        self._theme = theme
        self._on_permission = on_permission
        self._dirty = False
        self._perm_request_id = ""
        # 已提交过的权限请求：同一张卡只提交一次，双击也不会发两次 RPC
        self._perm_submitted: set[str] = set()
        # 块表：key → 控件；顺序独立保存，局部更新不动别的块
        self._blocks: list[dict[str, Any]] = []
        self._static_cache: dict[str, str] = {}

    # ------------------------------------------------------------ 布局
    def compose(self) -> ComposeResult:
        with Vertical(id="subagent-page"):
            yield Static(self._meta_text(), id="subagent-meta")
            yield Static(self._rules_text(), id="subagent-rules")
            with VerticalScroll(id="subagent-scroll"):
                yield Vertical(id="subagent-chat")
                yield Vertical(id="subagent-perm")
            yield Static(self._hint_text(), id="subagent-hint")
            yield Static(self._status_text(), id="subagent-status")

    def on_mount(self) -> None:
        self._render_now()
        self.set_interval(0.15, self._flush)

    def on_unmount(self) -> None:
        clear = getattr(self.app, "_clear_subagent_screen", None)
        if clear is not None:
            clear()

    def set_record(self, record: dict[str, Any]) -> None:
        self._record = dict(record)
        self._dirty = True

    def _flush(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        self._render_now()

    # ------------------------------------------------------------ 文案
    def _meta_text(self) -> Text:
        theme = self._theme
        text = Text()
        text.append("◂ main", style=f"bold {theme.primary}")
        text.append(" / ", style=theme.secondary)
        text.append(
            str(self._record.get("label") or "Subagent"),
            style=f"bold {theme.foreground}",
        )
        model = str(self._record.get("model") or "")
        if model:
            text.append(f" · {model}", style=theme.secondary)
        text.append(" · subagent", style=theme.secondary)
        return text

    def _rules_text(self) -> Text:
        theme = self._theme
        state = getattr(self.app, "_sources", None)
        count = len(getattr(state, "rules", []) or [])
        size = int(getattr(state, "rules_size", 0) or 0)
        label = f"▶ Rules · {count} loaded"
        if size:
            from alex.ui.sources import format_bytes

            label += f" · {format_bytes(size)}"
        return Text(label, style=theme.secondary)

    def _hint_text(self) -> Text:
        return Text(
            "read-only · no input · esc back to main", style=self._theme.secondary
        )

    def _status_text(self) -> Text:
        theme = self._theme
        record = self._record
        status = str(record.get("status") or "running")
        waiting = bool(record.get("waiting"))
        text = Text()
        if waiting:
            text.append("⏹ waiting for permission", style=f"bold {theme.warning}")
        elif status == "running":
            text.append("◐ running", style=f"bold {theme.primary}")
        elif status == "completed":
            text.append("✓ done", style=f"bold {theme.success}")
        elif status == "interrupted":
            text.append("✗ interrupted", style=f"bold {theme.error}")
        else:
            text.append("✗ failed", style=f"bold {theme.error}")
        seconds = float(record.get("elapsed") or 0.0)
        if seconds:
            text.append(f" · {format_duration(seconds)}", style=theme.secondary)
        steps = int(record.get("steps") or 0)
        if steps:
            text.append(f" · {steps} tools", style=theme.secondary)
        if status in {"failed", "interrupted"} and record.get("error"):
            text.append(f" · {str(record.get('error'))[:120]}", style=theme.error)
        return text

    # ------------------------------------------------------------ 渲染
    def _render_now(self) -> None:
        self._set_static("#subagent-meta", self._meta_text())
        self._set_static("#subagent-rules", self._rules_text())
        self._set_static("#subagent-status", self._status_text())
        self._render_chat()
        self._render_permission()

    def _set_static(self, selector: str, text: Text) -> None:
        """文案没变就不 update，省掉每 0.15s 一次的无意义重绘。"""
        try:
            widget = self.query_one(selector, Static)
        except Exception:
            return
        key = text.plain
        if self._static_cache.get(selector) == key:
            return
        self._static_cache[selector] = key
        widget.update(text)

    # ------------------------------------------------------ 块表（核心）
    def _specs(self) -> list[dict[str, Any]]:
        """按顺序列出这一页应有的块。

        工具块按 ``call_id`` 定位：同名工具交错调用时各占一块，start 与
        end 落在同一个 key 上，所以只会在原位更新，不会串卡。
        """
        theme = self._theme
        specs: list[dict[str, Any]] = [{"key": "role", "kind": "role"}]
        prompt = str(self._record.get("prompt") or "").strip()
        if prompt:
            specs.append(
                {"key": "prompt", "kind": "md", "text": prompt}
            )
        transcript = list(self._record.get("transcript") or [])
        text_seen = False
        for index, item in enumerate(transcript):
            kind = str(item.get("kind") or "")
            if kind == "think":
                delta = str(item.get("delta") or "").strip()
                if delta:
                    specs.append(
                        {"key": f"m{index}", "kind": "think", "text": delta}
                    )
            elif kind == "text":
                delta = str(item.get("delta") or "")
                if delta.strip():
                    text_seen = True
                    specs.append({"key": f"m{index}", "kind": "md", "text": delta})
            elif kind == "tool":
                call_id = str(item.get("call_id") or "")
                key = f"tool:{call_id}" if call_id else f"tool#{index}"
                # start 只有名字/状态；end 才会带输出、退出码和 diff
                state = str(item.get("state") or "")
                ok = bool(item.get("ok", state == "success"))
                finished = str(item.get("phase") or "") == "end"
                specs.append(
                    {
                        "key": key,
                        "kind": "tool",
                        "item": item,
                        "done": finished,
                        "ok": ok,
                        "theme": theme,
                    }
                )
        if not text_seen and str(self._record.get("text") or "").strip():
            specs.append(
                {"key": "final", "kind": "md", "text": str(self._record.get("text"))}
            )
        elif not text_seen and str(self._record.get("result") or "").strip():
            specs.append(
                {
                    "key": "final",
                    "kind": "md",
                    "text": str(self._record.get("result")),
                }
            )
        status = str(self._record.get("status") or "running")
        if status in {"completed", "failed", "interrupted"}:
            steps = int(self._record.get("steps") or 0)
            seconds = float(self._record.get("elapsed") or 0.0)
            summary = Text()
            summary.append(f"{steps} steps", style=f"bold {theme.primary}")
            summary.append(
                f" · {self._record.get('label') or 'Subagent'}"
                f" · {format_duration(seconds)}",
                style=theme.secondary,
            )
            specs.append({"key": "steps", "kind": "steps", "text": summary})
        return specs

    @staticmethod
    def _signature(spec: dict[str, Any]) -> str:
        if spec["kind"] == "tool":
            item = spec["item"]
            keys = (
                "phase",
                "state",
                "ok",
                "stdout",
                "exit_code",
                "line_count",
                "diff",
                "error",
                "target",
                "text",
                "code",
                "result",
                "summary",
            )
            return json.dumps(
                [str(item.get(key) or "") for key in keys], ensure_ascii=False
            )
        if spec["kind"] == "steps":
            return spec["text"].plain
        return str(spec.get("text") or "")

    def _tool_view(self, spec: dict[str, Any]):
        """工具块：能在一行里表达就返回 ``Text``，需要卡片才返回控件。"""
        item = spec["item"]
        name = str(item.get("name") or "Tool")
        theme = self._theme
        if spec["done"] and name == "Execute" and "code" in item:
            # Execute 与主区同形：脚本 + 结果都在可折叠卡片里。
            return ExecuteCard(
                {
                    "code": str(item.get("code") or ""),
                    "result": str(item.get("result") or ""),
                    "summary": str(item.get("summary") or ""),
                    "timeout": int(item.get("timeout") or 60),
                    "ok": bool(spec["ok"]),
                    "elapsed": float(item.get("elapsed") or 0.0),
                    "text": str(item.get("text") or ""),
                },
                theme,
            )
        if spec["done"] and name in SHELL_TOOLS and "stdout" in item:
            # shell 与主区同形：命令 + 输出 + 退出码都在一张完成卡里。
            # 旧快照没有 stdout 字段（键都不在），那时降级成普通工具行。
            return shell_result_card(
                {
                    "tool": name,
                    "command": str(item.get("command") or ""),
                    "cwd": str(item.get("cwd") or ""),
                    "allow_always": False,
                    "readonly": True,
                    "stdout": str(item.get("stdout") or ""),
                    "exit_code": item.get("exit_code"),
                    "line_count": int(item.get("line_count") or 0),
                    "state": "failed" if not spec["ok"] else "done",
                },
                theme,
            )
        if spec["done"] and str(item.get("diff") or ""):
            card = diff_card(str(item.get("diff") or ""), theme)
            if card is not None:
                return card
        if spec["done"]:
            label = tool_label(name)[1]
            elapsed = float(item.get("elapsed") or 0.0)
            # 完成行优先用会话层写好的文案：Read/Grep 的目标、行段、命中数都在里面
            brief = str(item.get("text") or "")
            if brief:
                return tool_line(brief, spec["ok"], theme)
            text = f"{label} · {elapsed:.1f}s" if elapsed else label
            return tool_line(text, spec["ok"], theme)
        # 运行中：与主区同一行的构造方式，参数一到就显示读的是哪一段
        target = str(item.get("target") or "")
        if target:
            return tool_run_line(name, target, theme)
        kind_name, label = tool_label(name)
        line = event_line(kind_name, label, theme)
        line.append(" …", style=theme.secondary)
        return line

    def _widget_for(self, spec: dict[str, Any]):
        """把一个块描述变成控件；所有控件都来自共用组件层。"""
        kind = spec["kind"]
        theme = self._theme
        if kind == "role":
            return role_block("Subagent", theme)
        if kind == "md":
            return markdown_block(str(spec.get("text") or ""), theme)
        if kind == "think":
            return thinking_record(str(spec.get("text") or ""), theme)
        if kind == "steps":
            return Static(spec["text"], classes="subagent-steps")
        view = self._tool_view(spec)
        if isinstance(view, Text):
            return tool_row(view)
        return view

    def _build(self, spec: dict[str, Any]) -> tuple[Any, Any]:
        """块 → (控件, 内嵌正文控件)。思考块要留住正文句柄，增量只改正文。"""
        if spec["kind"] == "think":
            text = str(spec.get("text") or "")
            box, body = thinking_box(text, self._theme)
            box.title = f"Thinking · {len(text):,} chars"
            return box, body
        return self._widget_for(spec), None

    def _chat_host(self) -> Vertical | None:
        try:
            return self.query_one("#subagent-chat", Vertical)
        except Exception:
            return None

    def _render_chat(self) -> None:
        chat = self._chat_host()
        if chat is None:
            return
        specs = self._specs()
        keys = [spec["key"] for spec in specs]
        rendered = [block["key"] for block in self._blocks]
        if rendered != keys[: len(rendered)]:
            self._rebuild_chat(chat, specs)
            return
        follow = self._at_bottom()
        for index, spec in enumerate(specs):
            signature = self._signature(spec)
            if index < len(self._blocks):
                block = self._blocks[index]
                if block["signature"] == signature:
                    continue
                self._update_block(index, spec)
                continue
            widget, body = self._build(spec)
            try:
                chat.mount(widget)
            except Exception:
                return
            self._blocks.append(
                {
                    "key": spec["key"],
                    "signature": signature,
                    "kind": spec["kind"],
                    "widget": widget,
                    "body": body,
                }
            )
        if follow and len(specs) > len(rendered):
            self.call_after_refresh(self._scroll_end)

    def _update_block(self, index: int, spec: dict[str, Any]) -> None:
        """签名变了：能就地改的就改，形状变了（行 → 卡）只换这一块。"""
        block = self._blocks[index]
        widget = block["widget"]
        signature = self._signature(spec)
        new_widget = None
        if spec["kind"] == "md" and isinstance(widget, MarkdownStatic):
            widget.update(str(spec.get("text") or ""))
        elif spec["kind"] == "think" and block.get("body") is not None:
            body = block["body"]
            text = str(spec.get("text") or "")
            body.update(thinking_text(text, self._theme))
            widget.title = f"Thinking · {len(text):,} chars"
        elif spec["kind"] == "steps":
            widget.update(spec["text"])
        elif spec["kind"] == "tool":
            view = self._tool_view(spec)
            if isinstance(view, Text) and isinstance(widget, Static):
                widget.update(view)
            else:
                new_widget = tool_row(view) if isinstance(view, Text) else view
        block["signature"] = signature
        if new_widget is not None:
            self._replace_block(index, new_widget)

    def _replace_block(self, index: int, widget) -> None:
        chat = self._chat_host()
        if chat is None:
            return
        block = self._blocks[index]
        old = block["widget"]
        nxt = (
            self._blocks[index + 1]["widget"]
            if index + 1 < len(self._blocks)
            else None
        )
        try:
            old.remove()
        except Exception:
            pass
        try:
            chat.mount(widget, before=nxt)
        except Exception:
            return
        block["widget"] = widget

    def _at_bottom(self) -> bool:
        try:
            scroll = self.query_one("#subagent-scroll", VerticalScroll)
        except Exception:
            return True
        return scroll.scroll_y >= scroll.max_scroll_y - 2

    def _scroll_end(self) -> None:
        try:
            scroll = self.query_one("#subagent-scroll", VerticalScroll)
        except Exception:
            return
        scroll.scroll_end(animate=False)

    def _rebuild_chat(
        self, chat: Vertical, specs: list[dict[str, Any]]
    ) -> None:
        """key 前缀对不上（换记录 / 历史被裁剪）才整块重建，保留滚动位置。"""
        scroll_y = 0.0
        try:
            scroll_y = self.query_one("#subagent-scroll", VerticalScroll).scroll_y
        except Exception:
            pass
        follow = self._at_bottom()
        chat.remove_children()
        self._blocks = []
        for spec in specs:
            widget, body = self._build(spec)
            try:
                chat.mount(widget)
            except Exception:
                return
            self._blocks.append(
                {
                    "key": spec["key"],
                    "signature": self._signature(spec),
                    "kind": spec["kind"],
                    "widget": widget,
                    "body": body,
                }
            )
        if scroll_y and not follow:
            try:
                scroll = self.query_one("#subagent-scroll", VerticalScroll)
                self.call_after_refresh(
                    lambda: scroll.scroll_to(y=scroll_y, animate=False)
                )
            except Exception:
                pass
        elif follow:
            self.call_after_refresh(self._scroll_end)

    # ------------------------------------------------------------ 权限
    def _render_permission(self) -> None:
        try:
            host = self.query_one("#subagent-perm", Vertical)
        except Exception:
            return
        payload = self._record.get("permission")
        waiting = bool(self._record.get("waiting")) and isinstance(payload, dict)
        existing = getattr(self, "_perm_card", None)
        request_id = str((payload or {}).get("request_id") or "") if waiting else ""
        if existing is not None and request_id == self._perm_request_id:
            return
        if existing is not None:
            try:
                existing.remove()
            except Exception:
                pass
            self._perm_card = None
            self._perm_request_id = ""
        if not waiting:
            return
        card = permission_card(
            payload,
            self._theme,
            self._choice_for(request_id),
            readonly=True,
        )
        self._perm_card = card
        self._perm_request_id = request_id
        try:
            host.mount(card)
            self.call_after_refresh(card.scroll_visible)
        except Exception:
            self._perm_card = None

    def _choice_for(self, request_id: str):
        """把 (choice, request_id, subagent_id) 一起交回宿主校验。"""

        def pick(choice: str) -> None:
            if not request_id or request_id in self._perm_submitted:
                # 已提交或旧卡：不重复发请求
                return
            self._perm_submitted.add(request_id)
            if self._on_permission is not None:
                self._on_permission(choice, request_id, self.subagent_id)

        return pick

    # ------------------------------------------------------------ 交互
    def action_back(self) -> None:
        self.dismiss(None)

    def on_click(self, event) -> None:
        if getattr(event.widget, "id", None) == "subagent-meta":
            # 点 meta 行左侧的 ◂ main 返回
            self.action_back()
