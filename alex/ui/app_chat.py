"""聊天流主体：消息块、附件、消息操作；细节按职责拆到 app_chat_*。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from rich.text import Text
from textual.widgets import Static

from alex.screens.message_actions import COPY, REVERT, MessageActionsScreen
from alex.ui.chat_blocks import BlockContext, content_widgets, markdown_block, role_block
from alex.ui.constants import ASSISTANT, AUTO_FOLLOWUP, USER
from alex.ui.files import (
    Attachment,
    copy_file_to_clipboard,
    open_file,
    split_file_links,
)
from alex.ui.panels import ChatLog, GoalCard, QueueCard
from alex.ui.widgets import (
    AutoFollowupBlock,
    PromptInput,
    UserMessage,
    auto_followup_data,
)

from alex.ui.app_chat_stream import ChatStreamMixin
from alex.ui.app_chat_diff import ChatDiffMixin


class ChatMixin(ChatStreamMixin, ChatDiffMixin):
    """聊天流入口：流式、diff、附件与消息操作通过组合提供。"""

    def _append_block(
        self,
        kind: str,
        content: str,
        exchange_id: int | None = None,
    ) -> None:
        chat = self._chat_ref or self.query_one("#chat", ChatLog)
        for widget in self._make_block_widgets(kind, content, exchange_id):
            chat.add_widget(widget)

    def _append_widget(self, widget) -> None:
        chat = self._chat_ref or self.query_one("#chat", ChatLog)
        chat.add_widget(widget)

    def _make_block_widgets(
        self,
        kind: str,
        content: str,
        exchange_id: int | None = None,
    ) -> list:
        """生成消息控件列表（不挂载），供批量和逐条两种模式复用。"""
        theme = self.current_theme
        widgets = []
        if kind == USER:
            widgets.append(
                Static(
                    Text("You", style=f"bold {theme.accent}"), classes="role-user"
                )
            )
            widgets.append(
                UserMessage(
                    Text(content, style=theme.foreground),
                    classes="user-bubble",
                    exchange_id=exchange_id,
                    message_text=content,
                )
            )
        elif kind == AUTO_FOLLOWUP:
            if not auto_followup_data(content).get("hidden"):
                widgets.append(
                    AutoFollowupBlock(content, theme, exchange_id=exchange_id)
                )
        elif kind == ASSISTANT:
            widgets.append(role_block("Alex", theme))
            widgets.extend(self._assistant_content_widgets(content))
        elif kind == "queue":
            line = Text(content, style=f"bold {theme.secondary}")
            widgets.append(Static(line, classes="queue-line"))
        elif kind == "queue_summary":
            widgets.append(self._queue_summary_widget(content))
        elif kind == "queue_card":
            card = self._build_queue_card(content)
            if card is not None:
                widgets.append(card)
        elif kind == "queue_result":
            card = self._build_queue_result(content)
            if card is not None:
                widgets.append(card)
        elif kind == "goal_card":
            card = self._build_goal_card(content)
            if card is not None:
                widgets.append(card)
        elif kind == "verifier":
            widgets.append(self._verifier_label(theme))
        elif kind == "verifier_text":
            # 角色行由前一条 "verifier" 记录提供；这里只还原正文
            widgets.extend(self._assistant_content_widgets(content))
        elif kind == "stats":
            widgets.extend(self._turn_stats_widgets(content))
        elif kind == "ask":
            skipped = content.startswith(("Skipped", "Cancelled", "已跳过", "已取消"))
            line = Text()
            line.append(
                "⤼ " if skipped else "✓ ",
                style=f"bold {theme.secondary if skipped else theme.success}",
            )
            line.append(content, style=theme.secondary if skipped else theme.foreground)
            widgets.append(Static(line, classes="ask-history"))
        elif kind == "secret":
            # 机密卡的历史行：只留名字、状态和字符数，永远不含值
            skipped = "nothing stored" in content or "cancelled" in content
            line = Text()
            line.append(
                "○ " if skipped else "● ",
                style=f"bold {theme.secondary if skipped else theme.success}",
            )
            line.append(content, style=theme.secondary)
            widgets.append(Static(line, classes="ask-history"))
        return widgets

    def _block_context(self) -> BlockContext:
        """宿主差异：历史重建时带已知宽度，实时流式先挂载再排。"""
        width = int(getattr(self, "_md_build_width", 0) or 0)
        return BlockContext(
            width=width,
            app=self if width > 0 else None,
            context=getattr(self, "render_context", None),
        )

    def _markdown_widget(self, content: str, classes: str = "md"):
        """历史重建时按已知宽度先把这块 Markdown 排好，其余场景保持挂载后再排。"""
        return markdown_block(
            content,
            self.current_theme,
            classes=classes,
            ctx=self._block_context(),
        )

    def _assistant_content_widgets(self, content: str) -> list:
        """把回答里的文件链接换成附件卡，其余文字仍走 Markdown。"""
        return content_widgets(
            content,
            self.current_theme,
            ctx=self._block_context(),
        )

    def _render_stream_segment(self, content: str) -> None:
        """流式正文收尾：只定稿尾巴，已定稿的块保持原样。

        以前这里会把冻结前缀全部撤掉、把整段交给一个 Markdown 控件重排，
        于是屏幕上「原文」在收尾那一帧突然变成排版，长回答还会卡一下。
        现在前缀块各自就是最终排版，只把尾巴补成 Markdown 即可。
        """
        md = self._stream_md
        if md is None:
            return
        parts = split_file_links(content)
        if any(isinstance(part, Attachment) for part in parts):
            # 附件卡要按正文顺序重排整段，定稿块只能撤掉重来。
            self._drop_stream_frozen()
            widgets = content_widgets(content, self.current_theme, ctx=self._block_context())
            parent = md.parent
            if parent is not None and widgets:
                parent.mount_all(widgets, before=md)
                md.remove()
            else:
                md.update(content)
            self._stream_md = None
            return
        start = max(
            0, int(getattr(self, "_stream_frozen_upto", 0)) - self._stream_offset
        )
        md.update(content[start:])

    def _build_queue_card(self, content: str) -> QueueCard | None:
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None
        tasks = [str(item) for item in payload.get("tasks") or []]
        state = str(payload.get("state") or "confirming")
        card = QueueCard(tasks, state=state, theme=self.current_theme)
        # 进行中的计划卡保留引用，结束后原地改成 DONE / NOT STARTED
        if state in {"confirming", "started"}:
            self._queue_card_widget = card
        return card

    def _build_goal_card(self, content: str) -> GoalCard | None:
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None
        card = GoalCard(payload, self.current_theme)
        # 进行中的卡片保留引用，后续事件原地更新
        if str(payload.get("phase") or "") not in {
            "passed",
            "stopped",
            "impossible",
            "failed",
        }:
            self._goal_card_widget = card
        return card

    def _build_queue_result(self, content: str) -> QueueCard | None:
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None
        results = payload.get("results") or []
        seconds = int(payload.get("seconds", 0) or 0)
        return QueueCard(
            [],
            state="result",
            results=results,
            seconds=seconds,
            theme=self.current_theme,
        )

    def _queue_summary_widget(self, content: str) -> Static:
        theme = self.current_theme
        lines = content.splitlines()
        out = Text()
        if lines:
            out.append(lines[0], style=f"bold {theme.primary}")
        for line in lines[1:]:
            out.append("\n")
            if line.startswith("✓"):
                out.append("✓", style=f"bold {theme.success}")
                out.append(line[1:], style=theme.secondary)
            elif line.startswith("✗"):
                out.append("✗", style=f"bold {theme.error}")
                out.append(line[1:], style=theme.error)
            else:
                out.append(line, style=theme.secondary)
        return Static(out, classes="queue-summary")

    def _set_activity(self, text: str) -> None:
        """记录当前动作；具体进度由工具行和底部状态栏展示。"""
        self._activity = text

    def _chat(self) -> ChatLog:
        chat = self._chat_ref or self.query_one("#chat", ChatLog)
        self._chat_ref = chat
        return chat


    def file_attachment_action(self, action: str, attachment: Attachment) -> None:
        """附件卡三操作：Open / Copy / Copy path。"""
        path = attachment.path
        if action == "open":
            self.run_worker(self._open_attachment(path), exclusive=False)
            return
        if action == "copy-path":
            try:
                self.copy_to_clipboard(str(path))
                self.notify("Path copied", timeout=2)
            except Exception as exc:
                self.notify(f"Copy path failed: {exc}", severity="error", timeout=4)
            return
        if action == "copy":
            self.run_worker(self._copy_attachment(path), exclusive=False)

    async def _open_attachment(self, path: Path) -> None:
        try:
            await asyncio.to_thread(open_file, path)
            self.notify(f"Opened {path.name}", timeout=2)
            # 外部程序刚启动时可能短暂改写终端；强制整屏重绘一次，
            # 避免它留下的半帧残影继续叠在聊天区上。
            await asyncio.sleep(0.15)
            self.refresh(repaint=True, layout=True)
        except Exception as exc:
            self.notify(f"Open failed: {exc}", severity="error", timeout=4)

    async def _copy_attachment(self, path: Path) -> None:
        try:
            await asyncio.to_thread(copy_file_to_clipboard, path)
            self.notify(f"Copied {path.name}", timeout=2)
        except Exception as exc:
            self.notify(f"Copy failed: {exc}", severity="error", timeout=4)

    def open_message_actions(self, widget) -> None:
        """点击用户消息时打开操作菜单。"""
        if self._busy or self._rewinding:
            self.notify(
                "Busy — wait for the current operation",
                severity="warning",
                timeout=2,
            )
            return
        exchange_id = getattr(widget, "exchange_id", None)
        prompt = getattr(widget, "message_text", "")
        self.run_worker(
            self._open_message_actions(exchange_id, prompt), exclusive=True
        )

    async def _open_message_actions(
        self, exchange_id: int | None, prompt: str
    ) -> None:
        """先向会话要一份恢复计划，菜单里的条数和真正执行用的是同一份。"""
        index = None
        if exchange_id is not None:
            for position, checkpoint in enumerate(self.view.checkpoints):
                if checkpoint.exchange_id == exchange_id:
                    index = position
                    break
        plan = None
        if exchange_id is None:
            # 没有消息编号就认不出点的是哪条：按位置预览会把别的消息送回来
            plan = {
                "ok": False,
                "reason": "This message has no checkpoint to restore",
            }
        elif self.link is not None:
            try:
                # 按消息编号要预览：同一位置可能已经换成了另一条消息
                plan = await self._rpc("plan_restore", exchange_id=exchange_id)
            except Exception as exc:
                plan = {"ok": False, "reason": str(exc)}
        if index is None and plan is not None and plan.get("index") is not None:
            index = plan.get("index")
        can_revert = index is not None and (
            plan is None or bool(plan.get("ok"))
        )
        # 执行用服务端给的下标：本地列表可能已经过期
        target = index
        if plan and plan.get("index") is not None:
            target = plan.get("index")
        self.push_screen(
            MessageActionsScreen(can_revert=can_revert, plan=plan),
            lambda action: self._on_message_action(
                action, target, prompt, plan
            ),
        )

    def _on_message_action(
        self,
        action: str | None,
        index: int | None,
        prompt: str,
        plan: dict | None = None,
    ) -> None:
        if action == REVERT and index is not None:
            self.run_worker(self._undo(index, plan), exclusive=True)
        elif action == COPY:
            try:
                self.copy_to_clipboard(prompt)
                self.notify("Message copied", timeout=2)
            except Exception as exc:
                self.notify(
                    f"Copy failed: {exc}", severity="error", timeout=3
                )

    async def _undo(
        self,
        index: int | None = None,
        plan: dict | None = None,
    ) -> None:
        self._rewinding = True
        try:
            await self._undo_inner(index, plan)
        finally:
            self._rewinding = False

    async def _undo_inner(
        self,
        index: int | None = None,
        plan: dict | None = None,
    ) -> None:
        if self.link is None:
            return
        try:
            result = await self._rpc("undo", index=index, expect=plan)
        except Exception as exc:
            self.notify(str(exc), severity="warning", timeout=5)
            return
        prompt = self.query_one("#prompt", PromptInput)
        prompt.value = str(result.get("prompt", ""))
        # 还原的不只是文字：图片重新挂回占位符，重发时才会带 DataBlock
        self._restore_pasted_images(prompt, result.get("images") or [])
        prompt.focus()
        self.notify(
            f"Restored to this message · {result.get('files', 0)} file(s) reverted",
            timeout=5,
        )

    def _commit_revert(self) -> None:
        if self.link is not None:
            self.run_worker(self._rpc("commit_revert"))
