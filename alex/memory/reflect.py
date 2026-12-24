"""记忆中间件分包：反思提炼长期经验：调度与生成。"""

from __future__ import annotations

import asyncio
import re


from agentscope.agent import Agent
from agentscope.message import Msg, SystemMsg, UserMsg

from alex.config import lessons_enabled
from alex.memory.models import Lesson, _LessonList, logger


class ReflectMixin:
    """反思提炼长期经验：调度与生成。"""

    def cancel_reflection(self) -> None:
        """停掉尚未完成的反思任务；关闭 lessons 时调用。"""
        task = getattr(self, "_reflection_task", None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_reflection(
        self, agent: Agent, pre_compression: list | None = None
    ) -> None:
        """压缩后异步提炼经验，失败不影响当前回复。

        ``pre_compression`` 是压缩前的原始上下文：反思读原文比读压缩摘要
        准得多，而压缩一结束原文就从 ``state.context`` 里没了。
        """
        try:
            if not lessons_enabled():
                return
            if self._reflection_task and not self._reflection_task.done():
                return
            self._reflection_task = asyncio.create_task(
                self._reflect(agent, pre_compression)
            )
            self._reflection_task.add_done_callback(self._on_reflection_done)
        except Exception:
            logger.warning("Memory reflection scheduling failed", exc_info=True)

    def _on_reflection_done(self, task: asyncio.Task) -> None:
        if self._reflection_task is task:
            self._reflection_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning("Memory reflection failed: %s", error)

    async def _reflect(
        self, agent: Agent, pre_compression: list | None = None
    ) -> None:
        """从压缩摘要和压缩前的原始对话中提炼长期经验，写入 LESSONS.md。"""
        if not lessons_enabled():
            return
        async with self._reflection_lock:
            if not lessons_enabled():
                return
            summary = (agent.state.summary or "").strip()
            if not summary:
                return

            existing = self._read_lessons()
            recent = (
                self._transcript(pre_compression)
                if pre_compression
                else self._recent_exchanges(agent)
            )
            payload = (
                "Existing lessons:\n"
                f"{existing or '(empty)'}\n\n"
                "Compression summary:\n"
                f"{summary[: self.MAX_INPUT_CHARS]}\n\n"
                "Conversation before compaction (raw):\n"
                f"{recent}"
            )
            response = await agent.model.generate_structured_output(
                [
                    SystemMsg(name="system", content=self.REFLECTION_PROMPT),
                    UserMsg(name="user", content=payload),
                ],
                structured_model=_LessonList,
            )
            content = getattr(response, "content", {}) or {}
            if not lessons_enabled():
                return
            raw = content.get("lessons") or []

            known = {
                self._norm_title(match.group(1))
                for match in re.finditer(r"^##\s+(.+)$", existing, re.M)
            }
            lessons: list[dict] = []
            for item in raw:
                if isinstance(item, Lesson):
                    data = item.model_dump()
                elif isinstance(item, dict):
                    data = item
                else:
                    continue
                title = str(data.get("title", "")).strip()
                body = str(data.get("content", "")).strip()
                try:
                    confidence = float(data.get("confidence", 0.0))
                except (TypeError, ValueError):
                    confidence = 0.0
                if (
                    not title
                    or not body
                    or confidence < self.REFLECTION_MIN_CONFIDENCE
                ):
                    continue
                key = self._norm_title(title)
                if key in known:
                    continue
                known.add(key)
                lessons.append(
                    {
                        "title": title[:120],
                        "content": body[: self.MAX_LESSON_CONTENT_CHARS],
                        "type": str(data.get("type", "project")),
                        "confidence": confidence,
                    }
                )

            if lessons:
                overflow = self._append_lessons(lessons)
                if overflow:
                    await self._merge_lessons(agent)

    def _transcript(self, messages: list) -> str:
        """压缩前的原始对话：只留用户消息和它们之间的助手回复。

        偏好和被纠正过的做法几乎都出现在用户自己的话里；工具调用与工具输出
        对提炼经验没有帮助，却能占掉绝大部分字符，所以整段丢掉。超预算时从
        最旧的开始丢，保留最近的原文。
        """
        lines: list[str] = []
        for message in messages:
            if not isinstance(message, Msg):
                continue
            if message.role not in {"user", "assistant"}:
                continue
            text = (message.get_text_content() or "").strip()
            if not text:
                continue
            label = "User" if message.role == "user" else "Alex"
            lines.append(f"**{label}:** {text[: self.MAX_MESSAGE_CHARS]}")

        kept: list[str] = []
        total = 0
        for line in reversed(lines):
            cost = len(line) + 2
            if total + cost > self.MAX_INPUT_CHARS:
                break
            kept.append(line)
            total += cost
        if not kept and lines:
            # 单条就超预算：保最近一条，至少别把整段原文丢光
            kept = [lines[-1][: self.MAX_INPUT_CHARS]]
        kept.reverse()
        return "\n\n".join(kept) or "(none)"

    def _recent_exchanges(self, agent: Agent) -> str:
        lines: list[str] = []
        for message in list(agent.state.context)[-4:]:
            if not isinstance(message, Msg):
                continue
            if message.role not in {"user", "assistant"}:
                continue
            text = (message.get_text_content() or "").strip()
            if not text:
                continue
            label = "User" if message.role == "user" else "Alex"
            lines.append(f"**{label}:** {text[:500]}")
        return "\n\n".join(lines) or "(none)"
