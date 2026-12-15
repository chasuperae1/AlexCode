"""聊天流的流式/思考/工具行渲染。"""

from __future__ import annotations

import json
import time

from rich.text import Text
from textual.containers import Vertical
from textual.widgets import Collapsible, Static

from alex.core.compaction import visible_summary
from alex.core.tool_output import CARD_FAMILIES, FILE_TOOLS, tool_card_running, tool_family
from alex.ui.chat_blocks import (
    event_line,
    skill_line,
    thinking_box,
    thinking_record,
    thinking_text,
    tool_line,
    tool_row,
    tool_run_line,
)
from alex.ui.markdown import MarkdownStatic
from alex.ui.activity import SHELL_TOOLS
from alex.ui.cards.tool_family import ToolFamilyCard
from alex.ui.constants import ASSISTANT
from alex.ui.panels import ChatLog, CompactionBlock, ConciseSummary
from alex.ui.sources import format_bytes
from alex.ui.stream_blocks import split_region
from alex.ui.widgets import _format_tokens

# 思考正文超过这个长度就只保留尾部，避免超长文本反复重排
_STREAM_TRUNCATE = 5000
_STREAM_TAIL = 3000
# 流式尾巴超过这么多字符就不再每帧重排 Markdown，退回纯文本
# （本机 7 µs/字符：2000 字约 14 ms，是 0.15s 刷新间隔能接受的量级）
_STREAM_TAIL_MAX = 2000
# 围栏还没闭合、且超过这么多行时先不高亮，等闭合后一次上色
_STREAM_FENCE_MD_LINES = 16
# 定稿块数量上限：再多就不再切块，剩下的继续留在尾巴里
_STREAM_MAX_BLOCKS = 200
# 这些块类型的尾巴每帧都会变，但同一行内的增量可以先不刷（终端式逐行出现）
_LINE_GATED = {"fence", "table", "code_block"}
# 这些块类型末尾可以挂光标；表格会被光标多撑出一格，代码块里没必要
_CURSOR_KINDS = {"paragraph", "heading", "bullet_list", "ordered_list", "blockquote"}


class ChatStreamMixin:
    """正文流、思考折叠、工具行与简洁模式收口。"""

    @staticmethod
    def _thinking_text(text: str, theme) -> Text:
        return thinking_text(text, theme)

    # ---------------------------------------------------------- 简洁模式收口
    @property
    def _concise(self) -> bool:
        return getattr(self, "_display_mode", "developer") == "concise"

    def _begin_concise_summary(self) -> None:
        """每轮开头挂一张汇总卡，运行中只有这一行。"""
        card = ConciseSummary(self.current_theme)
        card.exchange_id = int(getattr(self.view, "exchange_seq", 0) or 0) or None
        state = getattr(self, "_sources", None)
        if state is not None:
            card.set_rules(len(state.rules), state.rules_size)
        self._chat().add_widget(card)
        self._concise_card = card

    def _ensure_concise_summary(self) -> ConciseSummary | None:
        """重建/权限/提问补卡时，保证简洁模式始终有本轮 step 卡。"""
        if not self._concise:
            return None
        card = self._concise_card_widget()
        if card is None:
            self._begin_concise_summary()
            card = self._concise_card_widget()
        return card

    def _concise_card_widget(self) -> ConciseSummary | None:
        card = getattr(self, "_concise_card", None)
        return card if isinstance(card, ConciseSummary) else None

    def _place_concise_summary(self, before=None) -> None:
        """把 step 卡放到正文之后、未决权限/选择题之前。"""
        if not self._concise:
            return
        card = self._concise_card_widget()
        if card is None:
            return
        try:
            body = self._chat().query_one("#chat-body")
        except Exception:
            return
        if card.parent is not body:
            return
        target = before
        if target is None or target.parent is not body:
            for pending in (
                getattr(self, "_permission_card", None),
                getattr(self, "_ask_widget", None),
            ):
                if pending is not None and pending.parent is body:
                    target = pending
                    break
        if target is not None and target is not card:
            body.move_child(card, before=target)
            return
        others = [child for child in body.children if child is not card]
        if others:
            body.move_child(card, after=others[-1])

    def _finish_concise_summary(self, duration: float) -> None:
        card = self._concise_card_widget()
        if card is not None:
            card.finish(duration)

    def _begin_thinking(self) -> None:
        """一段思考开始：单独一个折叠行，默认收起。"""
        self._finish_thinking("")  # 兜底上一段未结束的思考
        if self._concise:
            self._thinking_box = None
            self._thinking_static = None
            card = self._ensure_concise_summary()
            if card is not None:
                card.set_activity("thinking")
            return
        box, body = thinking_box("", self.current_theme)
        self._chat().add_widget(box)
        self._thinking_box = box
        self._thinking_static = body

    def _update_thinking(self) -> None:
        if self._concise:
            return
        if self._thinking_static is None or self._thinking_box is None:
            return
        theme = self.current_theme
        text = self.view.thinking
        if len(text) > _STREAM_TRUNCATE:
            text = "… (earlier content hidden)\n" + text[-_STREAM_TAIL:]
        self._thinking_static.update(self._thinking_text(text, theme))
        elapsed = time.monotonic() - self._thinking_started
        self._thinking_box.title = f"Thinking · {elapsed:.1f}s"

    def _finish_thinking(self, text: str) -> None:
        """结束当前思考段：有内容定稿为折叠行，无内容直接移除。"""
        if self._concise:
            if text:
                card = self._concise_card_widget()
                if card is not None:
                    card.add_thinking(len(text), count_step=True)
            self._thinking_box = None
            self._thinking_static = None
            return
        box, body = self._thinking_box, self._thinking_static
        self._thinking_box = None
        self._thinking_static = None
        theme = self.current_theme
        if box is None:
            if not text:
                return
            box = thinking_record(text, theme)
            self._chat().add_widget(box)
            return
        if not text:
            box.remove()
            return
        elapsed = (
            time.monotonic() - self._thinking_started
            if self._thinking_started
            else 0.0
        )
        if body is not None:
            body.update(self._thinking_text(text, theme))
        box.title = f"Thinking · {elapsed:.1f}s · {len(text):,} chars"
        box.collapsed = True

    @staticmethod
    def _tool_line(text: str, ok: bool, theme) -> Text:
        """完成后的工具行：与子会话页共用 ``chat_blocks.tool_line``。"""
        return tool_line(text, ok, theme)

    def _rules_summary_widget(self) -> Collapsible | None:
        """开发者模式顶部的 rules 折叠行，只显示数量与文件大小。"""
        state = getattr(self, "_sources", None)
        if state is None or not state.rules:
            return None
        theme = self.current_theme
        body = Text(
            " · ".join(item.name for item in state.rules),
            style=theme.secondary,
        )
        title = (
            f"Rules · {len(state.rules)} loaded · "
            f"{format_bytes(state.rules_size)}"
        )
        return Collapsible(
            Static(body, classes="debug-body"),
            title=title,
            collapsed=True,
            classes="debug rule-summary",
        )

    @staticmethod
    def _skill_from_result(data: dict) -> str:
        label = str(data.get("label") or "")
        if label.startswith("Skill "):
            skill = label[6:].split(" · ", 1)[0].strip()
            return "" if skill in {"", "done"} else skill
        text = str(data.get("text") or "")
        if text.startswith("Skill "):
            skill = text[6:].split(" done", 1)[0].split(" · ", 1)[0].strip()
            return "" if skill in {"", "done"} else skill
        return ""

    def _skill_line(
        self, name: str, size: int, elapsed: float, theme
    ) -> Text:
        return skill_line(name, size, elapsed, theme)

    def _tool_run_text(self, data: dict) -> Text:
        """运行中的工具行：文件类工具带上目标，其余仍是 ``▸ label …``。"""
        theme = self.current_theme
        name = str(data.get("name") or data.get("label") or "tool")
        if name in FILE_TOOLS:
            return tool_run_line(name, str(data.get("target") or ""), theme)
        line = self._event_line(
            str(data.get("kind", "tool")), str(data.get("label", "")), theme
        )
        line.append(" …", style=theme.secondary)
        return line

    def _start_tool_row(self, tool_id: str, data: dict) -> None:
        """工具开始：立刻追加一行，完成时原地更新为结果。"""
        if self._concise:
            card = self._concise_card_widget()
            if card is not None:
                name = str(data.get("name") or data.get("label") or "tool")
                card.step(f"calling {name}")
                if name in SHELL_TOOLS:
                    card.start_shell(name, tool_id)
            return
        name = str(data.get("name") or data.get("label") or "tool")
        if name in SHELL_TOOLS:
            # 开发者模式由 shell 卡承载命令与输出，不再追加重复的工具行
            return
        family = str(data.get("family") or tool_family(name))
        if family in CARD_FAMILIES:
            # 工具族卡片默认收起成一行；参数到位后原地补标题
            entry = tool_card_running(name, self._card_args(data))
            if data.get("target"):
                entry["target"] = str(data["target"])
            if data.get("status"):
                entry["status"] = str(data["status"])
            card = ToolFamilyCard(entry, self.current_theme)
            self._chat().add_widget(card)
            if tool_id:
                self._tool_cards[tool_id] = card
            return
        row = tool_row(self._tool_run_text(data), classes=self._tool_row_classes())
        self._chat().add_widget(row)
        if tool_id:
            self._tool_rows[tool_id] = row

    @staticmethod
    def _card_args(data: dict) -> dict:
        args = data.get("args")
        return args if isinstance(args, dict) else {}

    def _restore_live_tool_rows(self, before=None) -> None:
        """重建聊天区后把仍在运行的工具行补回去（仅 developer 模式）。"""
        if self._concise:
            return
        live = dict(getattr(self, "_live_tool_data", {}) or {})
        if not live:
            return
        chat = self._chat()
        for tool_id, data in live.items():
            name = str(data.get("name") or data.get("label") or "tool")
            if name in SHELL_TOOLS:
                continue
            family = str(data.get("family") or tool_family(name))
            if family in CARD_FAMILIES:
                entry = tool_card_running(name, self._card_args(data))
                if data.get("target"):
                    entry["target"] = str(data["target"])
                if data.get("status"):
                    entry["status"] = str(data["status"])
                card = ToolFamilyCard(entry, self.current_theme)
                chat.mount(card, before=before)
                self._tool_cards[tool_id] = card
                continue
            row = Static(self._tool_run_text(data), classes=self._tool_row_classes())
            chat.mount(row, before=before)
            self._tool_rows[tool_id] = row

    def _tool_row_classes(self) -> str:
        return "tool-line tool-line-verifier" if self._verifier_mode else "tool-line"

    def _finish_tool_row(self, tool_id: str, data: dict) -> None:
        theme = self.current_theme
        ok = bool(data.get("ok", data.get("kind") == "result"))
        name = str(data.get("name") or "tool").strip() or "tool"
        skill = str(data.get("skill") or "").strip()
        if ok and not skill:
            skill = self._skill_from_result(data)
        elapsed = float(data.get("elapsed", 0.0) or 0.0)
        size = 0
        if skill:
            state = getattr(self, "_sources", None)
            if state is not None:
                item = state.mark_skill(skill, elapsed)
                size = item.size if item is not None else 0
            self._refresh_meta_line()
        if self._concise:
            card = self._concise_card_widget()
            if card is not None:
                if name in SHELL_TOOLS:
                    card.finish_shell(
                        name,
                        ok,
                        elapsed,
                        lines=int(data.get("line_count", 0) or 0),
                        exit_code=data.get("exit_code"),
                        call_id=tool_id,
                        command=str(data.get("command") or ""),
                        stdout=str(data.get("stdout") or ""),
                    )
                    if skill:
                        card.add_skill(skill, size, elapsed)
                elif skill:
                    card.add_skill(skill, size, elapsed)
                else:
                    # Edit / Write 的目标由随后的 diff 卡承载，这里不重复写路径
                    target = (
                        "" if name in {"Edit", "Write"} else str(data.get("path") or "")
                    )
                    card.add_tool(
                        name,
                        ok,
                        str(data.get("text", "")),
                        call_id=tool_id,
                        detail=str(data.get("stdout") or ""),
                        target=target,
                    )
            if tool_id:
                self._tool_rows.pop(tool_id, None)
            return
        entry = data.get("card") if isinstance(data.get("card"), dict) else None
        if entry is not None:
            family = str(entry.get("family") or "")
            card = self._tool_cards.pop(tool_id, None) if tool_id else None
            row = self._tool_rows.pop(tool_id, None) if tool_id else None
            if row is not None:
                row.remove()
            if family == "file_change":
                # 改动的路径与增删由随后挂出的 diff 卡承载，成功的调用不留空行
                permission = getattr(self, "_permission_card", None)
                if (
                    not entry.get("ok")
                    and permission is not None
                    and permission.tool_name.lower() == name.lower()
                ):
                    # 权限卡会就地转成失败态，不再补第二张
                    return
                if not (entry.get("ok") and entry.get("has_diff")):
                    self._chat().add_widget(
                        ToolFamilyCard(entry, self.current_theme)
                    )
                return
            if card is None:
                card = ToolFamilyCard(entry, self.current_theme)
                self._chat().add_widget(card)
            else:
                card.update_payload(entry)
            return
        if name in SHELL_TOOLS:
            if tool_id:
                self._tool_rows.pop(tool_id, None)
            return
        if skill:
            line = self._skill_line(skill, size, elapsed, theme)
        else:
            line = self._tool_line(str(data.get("text", "")), ok, theme)
        row = self._tool_rows.pop(tool_id, None) if tool_id else None
        if row is None:
            self._chat().add_widget(
                Static(line, classes=self._tool_row_classes())
            )
        else:
            row.update(line)

    def _close_stream_block(self) -> None:
        """思考或工具开始前封口当前正文块，之后的文字另起一块。

        否则同一轮里工具之后的回答会继续写入工具行上方的旧 Markdown，
        造成正文与工具行顺序颠倒。封口前先补刷尚未渲染的尾部文字，
        避免节流导致最后一小段被丢掉。
        """
        if self._stream_md is not None:
            raw = self.view.stream_text[self._stream_offset:]
            # 工具/思考之前的中间正文也要进 history，否则主题切换或设置变更
            # 触发重建时，这段只存在于当前界面的文字会消失。验收者说的正文
            # 记成 verifier_text，重建时才不会挂到 Alex 名下。
            persisted = raw.strip()
            if persisted:
                self.view.record(
                    "verifier_text" if self._verifier_mode else ASSISTANT,
                    persisted,
                )
            # 定稿的块保持原样，只把尾巴补成最终排版；整段重排会让屏幕闪一下。
            self._render_stream_segment(raw)
            self._stream_md = None
            # 已落进 history 的中间正文不能继续留在流式缓冲里，否则重建时
            # 会同时挂出 history 版和当前流式版两份。
            self.view.stream_text = ""
            self._stream_offset = 0
            self._stream_frozen_upto = 0
            self._place_concise_summary()

    def _begin_stream(self) -> None:
        """回答容器延迟到首个文本 delta 再挂载，直接接在消息流末尾。"""
        if self._stream_md is not None:
            return
        chat = self._chat()
        theme = self.current_theme
        # 新一轮从当前偏移开始切块，上一轮遗留的定稿块不该再被算进来。
        self._stream_frozen = []
        self._stream_frozen_upto = self._stream_offset
        self._stream_tail_key = None
        if not self._verifier_mode:
            role = Static(
                Text("Alex", style=f"bold {theme.primary}"), classes="role"
            )
            chat.add_widget(role)
        md = MarkdownStatic(
            Text(self.view.stream_text[self._stream_offset:] + " ▍"),
            classes="md",
            context=getattr(self, "render_context", None),
            cache=False,
        )
        chat.add_widget(md)
        self._stream_md = md
        # 正文一旦出现，step 卡就跟着移到正文下方；仍在权限/选择题之前。
        self._place_concise_summary()

    def _flush_stream(self) -> None:
        """节流刷新：已定稿的块各渲染一次，只有尾巴跟着 delta 重排。

        OpenCode 的做法是「完成的 part 渲染一次并缓存，只有正在流式的那个
        part 每帧重渲染」。这里用 markdown-it 的顶层块边界切分：段落、列表、
        表格、围栏一旦确定收尾就挂成独立块（渲染结果进 LRU），只有最后一块
        留在流式控件里，于是每帧成本只跟尾巴长度有关，和整篇回答无关。
        """
        if not self._stream_dirty:
            return
        self._stream_dirty = False
        if self._stream_md is not None:
            self._render_stream_tail()
        if self.view.thinking:
            self._thinking_ticks += 1
            if self._thinking_ticks % 3 == 0:
                self._update_thinking()

    def _stream_region(self) -> str:
        """已经定稿的块之后、还在增长的那一段正文。"""
        start = max(
            0, int(getattr(self, "_stream_frozen_upto", 0)) - self._stream_offset
        )
        return self.view.stream_text[self._stream_offset:][start:]

    def _render_stream_tail(self) -> None:
        """重排尾巴：先把能定稿的块挂出去，再渲染剩下的这一块。"""
        md = self._stream_md
        if md is None:
            return
        region = self._stream_region()
        split = split_region(region)
        if split.committed and self._commit_stream_block(split.committed):
            region = split.tail
            split = split_region(region)
        tail = region
        plain = self._tail_is_plain(tail, split)
        if not self._tail_needs_update(tail, split, plain):
            return
        if plain:
            # 超长尾巴 / 未闭合的大代码块：纯文本每帧便宜得多，而且一个字都
            # 不裁——裁掉的开头不会有人补回来，闭合那一刻整块定稿再把高亮补上。
            md.update(Text(tail + " ▍"))
            return
        text = tail
        if split.kind in _CURSOR_KINDS:
            text += " ▍"
        md.update(text)

    def _commit_stream_block(self, chunk: str) -> bool:
        """把一段已定稿的 Markdown 挂成独立块：渲染一次，之后不再重排。"""
        state = getattr(self, "_stream_frozen", None)
        if state is None:
            state = self._stream_frozen = []
        if len(state) >= _STREAM_MAX_BLOCKS:
            return False
        md = self._stream_md
        context = getattr(self, "render_context", None)
        try:
            body = self._chat().query_one("#chat-body")
            block = MarkdownStatic(
                chunk,
                classes="md stream-frozen",
                context=context,
                width=int(getattr(context, "width", 0) or 0),
            )
            if md is not None and md.parent is body:
                body.mount(block, before=md)
            else:
                body.mount(block)
        except Exception:  # 聊天区还没就绪：这一帧先不切
            return False
        state.append(block)
        self._stream_frozen_upto += len(chunk)
        self._stream_tail_key = None
        return True

    def _tail_is_plain(self, tail: str, split) -> bool:
        """尾巴太长（或未闭合代码块太大）就退回纯文本，保证每帧成本有上限。"""
        if len(tail) > _STREAM_TAIL_MAX:
            return True
        return (
            split.kind == "fence"
            and not split.closed
            and tail.count("\n") > _STREAM_FENCE_MD_LINES
        )

    def _tail_needs_update(self, tail: str, split, plain: bool) -> bool:
        """代码块 / 表格按行刷：行没长完就先不重排，省掉行内每个 token 一帧。"""
        if plain:
            return True
        if split.kind not in _LINE_GATED:
            self._stream_tail_key = None
            return True
        key = (split.kind, tail.count("\n"))
        if key == getattr(self, "_stream_tail_key", None):
            return False
        self._stream_tail_key = key
        return True

    def _drop_stream_frozen(self) -> None:
        """撤掉流式阶段挂出的定稿块：只有整段要换成附件卡时才需要。"""
        for widget in getattr(self, "_stream_frozen", []) or []:
            try:
                widget.remove()
            except Exception:
                pass
        self._stream_frozen = []
        self._stream_frozen_upto = self._stream_offset


    @staticmethod
    def _event_line(kind: str, content: str, theme) -> Text:
        return event_line(kind, content, theme)

    def _verifier_label(self, theme=None):
        """验收者角色行：实时挂载与历史重建共用同一份。"""
        theme = theme or self.current_theme
        return Static(
            Text("Verifier", style=f"bold {theme.secondary}"),
            classes="role-verifier",
        )

    def _compaction_widget(self, summary: str, detail: str = "", theme=None):
        """压缩提示卡：默认收起成一行，点击展开摘要。"""

        theme = theme or self.current_theme
        label = "≡ Context compacted"
        if detail:
            label += f" · {detail}"
        # state.summary 是给模型看的那一份，带着 <conversation-checkpoint>
        # 外壳；直接渲染会被 Markdown 当 HTML 块整段吞掉（正文没有空行时
        # 卡片展开就是空白），这里先取内层正文。
        body = visible_summary(summary)
        if not body:
            body = "_Compaction produced no summary text._"
        # 实时挂载没有历史重建的宽度缓存，就取聊天区当前宽度，
        # 让摘要和重建路径一样先从预排版出来，展开时才不用等一帧。
        width = int(getattr(self, "_md_build_width", 0) or 0)
        if not width:
            try:
                body_widget = self.query_one("#chat-body")
                width = int(
                    body_widget.content_region.width or body_widget.size.width or 0
                )
            except Exception:
                width = 0
        # 标题与摘要作为一个整体一次性挂载，避免分块出现像在流式追加。
        return CompactionBlock(
            label,
            body,
            theme,
            width=width,
            context=getattr(self, "render_context", None),
        )

    def _append_compaction(self, summary: str, detail: str = "") -> None:
        """在聊天区标记本轮发生过上下文压缩，并展示摘要。"""
        # 摘要是一次性结果：先收起加载行，再整块挂载，避免 spinner 与结果
        # 同时出现在屏幕上或看起来像在逐段追加。
        self._show_compacting(False)
        try:
            chat = self.query_one("#chat", ChatLog)
        except Exception:
            return
        chat.add_widget(self._compaction_widget(summary, detail))

    def _make_turn_stats(
        self,
        duration: float,
        input_tokens: int,
        output_tokens: int,
        cache_tokens: int = 0,
        compacted: bool = False,
    ) -> Static | None:
        """构造本轮耗时与 token 用量的展示控件（无用量时返回 None）。"""
        if not (input_tokens or output_tokens):
            return None
        parts = [f"{duration:.1f}s"]
        if input_tokens:
            label = f"↑{_format_tokens(input_tokens)}"
            if cache_tokens:
                label += f" ({_format_tokens(cache_tokens)} cached)"
            parts.append(label)
        if output_tokens:
            parts.append(f"↓{_format_tokens(output_tokens)}")
        if compacted:
            parts.append("context compacted")
        return Static(
            Text(" · ".join(parts), style=self.current_theme.secondary),
            classes="turn-stats",
        )

    def _append_turn_stats(
        self,
        duration: float,
        input_tokens: int,
        output_tokens: int,
        cache_tokens: int = 0,
        compacted: bool = False,
    ) -> None:
        """在回答下方显示本轮耗时与 token 用量。"""
        widget = self._make_turn_stats(
            duration, input_tokens, output_tokens, cache_tokens, compacted
        )
        if widget is None:
            return
        try:
            chat = self.query_one("#chat", ChatLog)
        except Exception:
            return
        chat.add_widget(widget)

    def _turn_stats_widgets(self, content: str) -> list:
        """从 stats 记录还原本轮统计行；简洁模式由汇总卡承载，不再单独挂。"""
        if self._concise:
            return []
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        widget = self._make_turn_stats(
            float(data.get("duration") or 0.0),
            int(data.get("input_tokens") or 0),
            int(data.get("output_tokens") or 0),
            int(data.get("cache_tokens") or 0),
            bool(data.get("compacted")),
        )
        return [widget] if widget is not None else []
