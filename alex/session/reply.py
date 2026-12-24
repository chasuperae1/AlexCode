"""Agent 会话内核分包：一轮对话（_reply）与快照检查点记录。"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from alex.config import CONFIG, ROOT, data_path, workspace_path
from alex.core.ai_errors import classify, describe
from alex.core.delegation import normalize_state, policy_hint
from alex.core.images import build_user_message
from alex.core.retry import delay_for, policy_from_config
from alex.core.snapshots import Checkpoint, checkpoint_index, now_label
from alex.core.tool_output import (
    FILE_TOOLS,
    PATCH_TOOLS,
    SHELL_PREVIEW_LINES,
    parse_args,
    plain_script_error,
    result_text,
    shell_summary,
    tool_summary,
    tool_text,
)

from alex.session.common import (
    ASSISTANT,
    READONLY_TOOLS,
    USER,
    record_payload,
)

# shell 结果进 history 的只有首尾各这么多行（见 tool_output.shell_summary），
# 其余落盘到数据根的 shell/<id>.txt
_SHELL_OFFLOAD_CHARS = 2000
_SHELL_RETENTION_DAYS = 7
# 逐条 Edit/Write diff 跟着 record 进 history（单条 20000 字上限），超长先在
# 行边界截断；实时事件与历史记录用同一份文本，回放出的卡片才和实时一致。
_TOOL_DIFF_RECORD_CHARS = 8000


def _clip_tool_diff(diff_text: str, limit: int = _TOOL_DIFF_RECORD_CHARS) -> str:
    """把逐条 diff 裁到能安全塞进一条 history 记录的长度。"""
    if len(diff_text) <= limit:
        return diff_text
    head = diff_text[:limit]
    cut = head.rfind("\n")
    if cut > 0:
        head = head[:cut]
    hidden = len(diff_text) - len(head)
    return f"{head}\n… {hidden} more char(s) hidden"


@dataclass
class ReplyStats:
    """一轮回复的统计快照，供检查点与设置页复用。"""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_input_tokens: int = 0
    duration: float = 0.0
    compacted: bool = False
    mutated: bool = True


@dataclass
class _ReplyRun:
    """单轮回复的可变状态，替代散落在 _reply 里的临时变量。"""

    history_start: int
    exchange_id: int
    started: float
    summary_before: Any
    context_start: int
    store: Any
    before: str | None
    final_text: str = ""
    interrupted: bool = False
    # 本轮已经落进 history 的最后一段正文：(下标, 文本)。收尾时最终答复
    # 若就是这一段，只改类型、不再追加，否则同一段正文会出现两遍。
    persisted_text: tuple[int, str] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_tokens: int = 0
    compacted: bool = False
    mutated: bool = False
    # 本轮开始前后台统计到的用量：压缩发生后用它当“压缩前”的值
    tokens_before: int = 0
    # AgentScope 为这次 reply 生成的 id：界面拿它做幂等，重放同一事件不会挂两遍
    reply_id: str = ""
    # 本轮附带的图片路径：写进检查点，还原消息时和正文一起放回输入框
    images: list[str] = field(default_factory=list)


class ReplyMixin:
    """一轮对话（_reply）与快照检查点记录。"""

    async def _start_turn(
        self,
        content: str,
        display: str,
        *,
        label: str | None = None,
        bubble: bool = True,
    ) -> str:
        """执行一轮完整回复，返回最终文本（供队列复用）。"""
        if self._revert is not None:
            self.commit_revert()
        history_start = len(self.history)
        self._exchange_seq += 1
        exchange_id = self._exchange_seq
        if bubble:
            self.history.append((USER, display))
            self._save_history()
            self.emit(
                "exchange_start",
                {"exchange_id": exchange_id, "text": display},
            )
        # 挂到 _reply_task 上，Esc 中断才能取消当前这一轮
        task = asyncio.create_task(
            self._reply(content, history_start, exchange_id, [], label=label)
        )
        self._reply_task = task
        await task
        return self._assistant_since(history_start)

    def _assistant_since(self, start: int) -> str:
        for kind, text in reversed(self.history[start:]):
            if kind == ASSISTANT:
                return text
        return ""

    @staticmethod
    def _one_line(text: str, limit: int = 120) -> str:
        line = " ".join(str(text or "").split())
        return line if len(line) <= limit else line[: limit - 1] + "…"

    @staticmethod
    def _queue_summary(results: list[tuple[str, str, str]]) -> str:
        done = sum(1 for _, status, _ in results if status == "done")
        failed = sum(1 for _, status, _ in results if status == "failed")
        skipped = sum(1 for _, status, _ in results if status == "skipped")
        parts = [f"{done} completed"]
        if failed:
            parts.append(f"{failed} failed")
        if skipped:
            parts.append(f"{skipped} skipped")
        lines = ["Queue finished · " + " · ".join(parts)]
        marks = {"done": "✓", "failed": "✗", "skipped": "–"}
        for subject, status, reason in results:
            line = f"{marks.get(status, '–')} {subject}"
            if reason:
                line += f" — {reason}"
            lines.append(line)
        return "\n".join(lines)

    async def _reply(
        self,
        content: str,
        history_start: int,
        exchange_id: int,
        images: list[Path],
        *,
        label: str | None = None,
        events: Any = None,
        force_snapshot: bool = False,
    ) -> None:
        from agentscope.event import (
            ExceedMaxItersEvent,
            ModelCallEndEvent,
            ReplyEndEvent,
            ReplyStartEvent,
            TextBlockDeltaEvent,
            ThinkingBlockDeltaEvent,
            ThinkingBlockEndEvent,
            ThinkingBlockStartEvent,
            ToolCallDeltaEvent,
            ToolCallStartEvent,
            ToolResultEndEvent,
            ToolResultStartEvent,
        )

        self._begin_turn()
        # 每轮开始时先当成普通回答；goal 流水线验收阶段会把它切到 verifier
        self._verifier_reply = False
        run = _ReplyRun(
            history_start=history_start,
            exchange_id=exchange_id,
            started=time.monotonic(),
            # 兜底 id：即使上层没有发 ReplyEndEvent，reply_end 也能被界面幂等去重
            reply_id=f"{exchange_id}:{time.monotonic_ns()}",
            summary_before=getattr(self.agent.state, "summary", None),
            context_start=len(self.agent.state.context),
            store=self._snapshots,
            before=self._last_tree,
            images=[str(path) for path in images],
            mutated=force_snapshot,
        )
        handlers = {
            ThinkingBlockStartEvent: self._on_thinking_start,
            ThinkingBlockDeltaEvent: self._on_thinking_delta,
            ThinkingBlockEndEvent: self._on_thinking_end,
            TextBlockDeltaEvent: self._on_text_delta,
            ToolCallStartEvent: self._on_tool_call_start,
            ToolCallDeltaEvent: self._on_tool_call_delta,
            ToolResultStartEvent: self._on_tool_result_start,
            ToolResultEndEvent: self._on_tool_result_end,
            ModelCallEndEvent: self._on_model_call_end,
            ReplyStartEvent: self._on_reply_start,
            ExceedMaxItersEvent: self._on_exceed_max_iters,
            ReplyEndEvent: self._on_reply_end,
        }
        self._active_run = run
        try:
            await self._ensure_baseline(run)
            attempt_no = 1
            while True:
                source = self._turn_stream(content, images, events, attempt_no)
                try:
                    async for event in source:
                        if not isinstance(
                            event, (ThinkingBlockDeltaEvent, TextBlockDeltaEvent)
                        ):
                            self._flush_deltas()
                        handler = handlers.get(type(event))
                        if handler is not None:
                            # 大多数处理器是同步的；ReplyStart 需要在压缩前量一次
                            # 真实用量，故允许处理器返回可等待对象。
                            result = handler(event, run)
                            if inspect.isawaitable(result):
                                await result
                        elif hasattr(event, "get_text_content"):
                            # 一轮里可能有多次收尾（续跑），保留最后一段非空正文，
                            # 别让收尾的空消息把前面说过的话抹掉
                            text = event.get_text_content()
                            if text and text.strip():
                                run.final_text = text
                        await self._check_compaction(run)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # 模型层只负责“还没输出就断”的重试；已经吐过正文的失败会
                    # 原样冒到这里。照 opencode 的做法，把半截回答留下、另起
                    # 一条 assistant 消息继续，而不是整轮判死。
                    reason = classify(exc, from_model=True)
                    if not self._retry_worthwhile(reason, attempt_no, events):
                        raise
                    attempt_no = await self._retry_turn(run, reason, attempt_no)
        except asyncio.CancelledError:
            run.interrupted = True
            raise
        except Exception as exc:
            self._report_failure(exc, images, run)
        finally:
            await self._finish_reply(run, content)

    def _turn_stream(
        self,
        content: str,
        images: list[Path],
        events: Any,
        attempt_no: int,
    ) -> Any:
        """本轮事件源。第二次起传 ``None``：不追加用户消息，接着上下文跑。"""
        if events is None and attempt_no != 1:
            return self.agent.reply_stream(None, yield_final_msg=True)
        # 历史轮次里的策略句可能还是旧档位（切档、换工作区、从磁盘恢复）：
        # 先原地改写成当前档位，否则模型看到一串"子代理已关闭"就继续不派。
        normalize_state(getattr(self.agent, "state", None))
        if events is not None:
            return events
        # 派发策略只追加在本轮消息末尾：system prompt 和工具集都不动，
        # 前缀缓存全程可命中，代价只有这几十个 token
        prompt = f"{content}\n\n{policy_hint()}" if content else policy_hint()
        return self.agent.reply_stream(
            build_user_message(prompt, images, vision=self._model_supports_vision()),
            yield_final_msg=True,
        )

    def _retry_worthwhile(
        self,
        reason: Any,
        attempt_no: int,
        events: Any,
    ) -> bool:
        """会话层要不要再开一条。

        opencode 的判定是“可重试 且（没输出过 或 流被打断）”。没输出过的
        情况已经由模型层用自己的预算重试过，到这里的都是“半截”：只有确认
        是流断了、且没有工具悬在半路（重放会重复执行），才另起一条。
        """
        if events is not None:  # 注入的事件流是回放，重来没有意义
            return False
        if not reason.retryable or reason.kind in ("context_overflow", "invalid_reasoning"):
            return False
        if attempt_no >= policy_from_config(CONFIG.get("model") or {}).attempts:
            return False
        if not reason.interrupted_stream:
            # 鉴权/配额/内容政策/明确 4xx：再试一次也一样
            return False
        if not self.stream_text.strip():
            # 一个字都没输出：模型层已经按它自己的预算试过，钳到这里结束
            return False
        if self._tool_started:
            # 工具调用还没拿到结果，重放会把工具再执行一遍
            return False
        return True

    async def _retry_turn(self, run: _ReplyRun, reason: Any, attempt_no: int) -> int:
        """封住半截回答 → 通知界面 → 等 → 返回下一次的序号。"""
        policy = policy_from_config(CONFIG.get("model") or {})
        next_no = attempt_no + 1
        self._flush_deltas()
        self._seal_partial(run)
        delay = delay_for(reason, next_no - 1, policy)
        reason_text = describe(reason)
        # 界面按绝对时间算倒计时：sleep 本身会被节流，不适合拿来显示
        at = time.time() + delay
        self.emit(
            "retry_start",
            {
                "attempt": next_no,
                "attempts": policy.attempts,
                "delay": delay,
                "at": at,
                "reason": reason_text,
            },
        )
        self._set_activity(
            f"Retrying {next_no}/{policy.attempts} in {delay:.0f}s · {reason_text}"
        )
        await asyncio.sleep(delay)
        self._reset_attempt(run)
        return next_no

    def _seal_partial(self, run: _ReplyRun) -> None:
        """把已经显示的半截正文留在历史里，作为独立的一条 assistant。"""
        text = self.stream_text.strip()
        if text:
            kind = "verifier_text" if getattr(self, "_verifier_reply", False) else ASSISTANT
            self.history.append((kind, text))
            self._save_history()
        self.stream_text = ""
        self.thinking = ""
        run.persisted_text = None

    def _reset_attempt(self, run: _ReplyRun) -> None:
        """一次新的尝试：只保留本轮累计的用量，正文从头开始。"""
        run.final_text = ""
        self.stream_text = ""
        self.thinking = ""

    def _begin_turn(self) -> None:
        self._stopping = False
        # 新一轮开始：上一轮留下的停止意图就此作废
        self._stop_pending = False
        self._busy = True
        self._phase = "running"
        self._activity = ""
        self.stream_text = ""
        self.thinking = ""
        self._tool_started.clear()
        self._tool_args.clear()
        self._before_content.clear()
        self._tool_labels.clear()
        self._tool_names.clear()
        self._tool_briefed.clear()
        self._execute_children = 0
        self._execute_failed = 0
        self._execute_baselines.clear()
        # 上一轮的卡片账已结清；新的一轮从空账本开始
        self._shell_cards.clear()
        self._shell_cards_open.clear()
        self._emit_status()

    async def _ensure_baseline(self, run: _ReplyRun) -> None:
        # 上一轮没有写入时工作区未变，直接复用上一棵 tree，省掉一次 git add
        if run.store is None or not run.store.available or run.before is not None:
            return
        run.before = await run.store.snapshot()
        if run.before:
            self._last_snapshot_error = None
        else:
            self._warn_snapshot_failure(run.store)
        self._last_tree = run.before or self._last_tree

    async def _check_compaction(self, run: _ReplyRun) -> None:
        # 推理前框架会自动压缩超阈值的上下文，这里在事件间隙检查
        summary_now = getattr(self.agent.state, "summary", None)
        if summary_now == run.summary_before:
            return
        summary_text = str(summary_now or "")
        run.summary_before = summary_now
        run.compacted = True
        # 优先用压缩中间件在真正压缩前后量到的精确数字（它已经落卡）。
        # 只有中间件不可用时才退回“本轮最近一次采样”，并显式标 est.；
        # 绝不能把回复开始时的旧快照当成后面某次压缩的真实触发值。
        if summary_text in self._recorded_compactions:
            return
        before = run.tokens_before or self._usage_tokens or None
        await self._record_compaction_async(summary_text, before, estimated=True)

    def _report_failure(self, exc: Exception, images: list[Path], run: _ReplyRun) -> None:
        self._notice(
            f"Request failed: {exc}",
            title="Request failed",
            severity="error",
            timeout=8,
        )
        if images:
            self._notice(
                f"{CONFIG['model']['name']} may not support image input; "
                "switch with /model",
                severity="warning",
                timeout=8,
            )
        run.final_text = f"(Request failed: {exc})"

    async def _finish_reply(self, run: _ReplyRun, content: str) -> None:
        """一轮的收尾：写历史、落盘、记检查点，最后才放行下一轮。

        收尾本身也算这一轮的一部分。以前在这里先把 ``_busy`` 降下来、
        清掉 ``_reply_task`` 再去 ``await save_state``，那个 await 就是一个
        敞开的口子：submit 看见“空闲”就接了新消息，于是旧轮次的 stats /
        changes 落到新轮次的下面（``assistant, user, stats``）。
        """
        self._finishing = True
        try:
            await self._close_turn(run, content)
        finally:
            self._release_turn()
            self._maybe_run_requested_reload()
            self._schedule_subagent_result_dispatch()

    async def _close_turn(self, run: _ReplyRun, content: str) -> None:
        self._flush_deltas()
        self.stream_text = ""
        if run.interrupted:
            run.final_text = "Stopped."
        # 验收者的正文单独记一种类型，重建时才不会把它算成 Alex 的回答
        kind = (
            "verifier_text" if getattr(self, "_verifier_reply", False) else ASSISTANT
        )
        # 正文可能在思考块开始时就被提前存过（Responses 接口在正文之后常补
        # 一个只有元数据、没有文字的推理块，_persist_intermediate_text 会把它
        # 当成“中间回复说完”）。同一段正文只能有一行：已经存过就只改类型，
        # 不然重建聊天记录时整段回答会连表格一起出现两遍。
        text = run.final_text.strip()
        saved = run.persisted_text
        duplicate = bool(
            text
            and saved is not None
            and saved[1] == text
            and 0 <= saved[0] < len(self.history)
            and self.history[saved[0]][1].strip() == text
        )
        if duplicate:
            index = saved[0]
            if kind != self.history[index][0]:
                self.history[index] = (kind, self.history[index][1])
        elif run.final_text:
            self.history.append((kind, run.final_text))
        run.persisted_text = None
        self._activity = ""
        self._stopping = False
        from alex.core.agent import save_state

        try:
            await asyncio.to_thread(save_state, self.agent.state)
        except Exception:  # 尽力保存会话状态，失败不阻断收尾
            pass

        duration = time.monotonic() - run.started
        if run.input_tokens or run.output_tokens:
            usage = self._session_usage
            usage["replies"] += 1
            usage["input"] += run.input_tokens
            usage["output"] += run.output_tokens
            usage["cached"] += run.cache_tokens
            usage["last"] = run.input_tokens + run.output_tokens
        run.compacted = run.compacted or (
            getattr(self.agent.state, "summary", None) != run.summary_before
        )
        stats = ReplyStats(
            input_tokens=run.input_tokens,
            output_tokens=run.output_tokens,
            cache_input_tokens=run.cache_tokens,
            duration=duration,
            compacted=run.compacted,
            mutated=run.mutated,
        )
        # 本轮用量作为独立历史记录：重建时回答下方还能有同一行统计
        stats_payload = {
            "exchange_id": run.exchange_id,
            "duration": duration,
            "input_tokens": stats.input_tokens,
            "output_tokens": stats.output_tokens,
            "cache_tokens": stats.cache_input_tokens,
            "compacted": stats.compacted,
        }
        has_stats = bool(stats.input_tokens or stats.output_tokens)
        if has_stats:
            self.history.append(
                ("stats", json.dumps(stats_payload, ensure_ascii=False))
            )
        if run.final_text or has_stats:
            self._save_history()
        records: list[list[Any]] = []
        # 正文已经作为中间回复落过时不再回传，界面那边同一条记录也只会有一份
        if run.final_text and not duplicate:
            records.append([kind, run.final_text])
        if has_stats:
            records.append(["stats", stats_payload])
        # 检查点必须赶在 reply_end 之前落地：界面收到 reply_end 就会结算本轮、
        # 必要时重建聊天区，这时 view.checkpoints 里若还没有这一轮，重建出来的
        # 用户气泡拿不到 exchange_id，之后点它就只能看到「没有可用检查点」。
        # diff 卡仍然要排在回答下方，所以这里只补检查点，changes 事件延后发。
        checkpoint = None
        if run.store is not None:
            try:
                checkpoint = await self._record_checkpoint(
                    run, content, stats, emit_changes=False
                )
            except Exception:  # 检查点失败只影响 diff 卡，不阻断收尾
                checkpoint = None
        self.emit(
            "reply_end",
            {
                "text": run.final_text,
                "interrupted": run.interrupted,
                "duration": duration,
                "input_tokens": stats.input_tokens,
                "output_tokens": stats.output_tokens,
                "cache_tokens": stats.cache_input_tokens,
                "compacted": stats.compacted,
                **({"record": records} if records else {}),
                **({"reply_id": run.reply_id} if run.reply_id else {}),
            },
        )
        self._refresh_tasks()
        # 收尾刷新也走统一调度器：关闭时会跟着 _meta_task 一起取消并等待，
        # 不再单独 create_task 留下一个脱离生命周期管理的统计协程。
        self._refresh_meta_soon()
        if checkpoint is not None:
            # 检查点必须在本轮边界内记完再放行。它是唯一在本轮之外追加
            # changes 记录的地方：留在后台跑，下一轮一起步就会把上一轮的
            # changes 划进新一轮（卡片挂到别人的回合下面）。
            self._emit_changes_card(checkpoint)
        if not run.interrupted:
            # 压缩挪到轮末：这时上一轮的前缀刚写进缓存，摘要请求基本全命中；
            # 留在轮首做的话，摘要 + 压缩后的新前缀都要重新预热。
            await self.compact_at_turn_end()

    def _release_turn(self) -> None:
        """放行下一轮：这是清洁点，之后再没有本轮的写操作排着队。"""
        self._finishing = False
        self._reply_task = None
        self._stopping = False
        # 队列执行期间保持忙碌，避免任务之间的空档解锁输入框
        self._busy = self._queue_active
        self._phase = "running" if self._queue_active else "idle"
        self._emit_status()
        self._refresh_tasks()

    # ---- 事件处理 ----

    def _persist_intermediate_text(
        self, run: _ReplyRun, *, before_tool: bool = False
    ) -> None:
        """工具/新一轮思考之前，把已流式显示的 assistant 文本落进 history。

        模型一次工具循环里可能出现“先说话 → 调工具 → 再说话”，这些中间
        文本原先只存在于当前 TUI，重建聊天区后会消失；这里按 assistant
        消息保存，最终回答仍由 _close_turn 追加。

        ``before_tool`` 为真时不记位置：工具之后再说同样的话是另一次发言，
        收尾不该把它并回这一段。只有“正文后跟空推理块”这种假边界才需要
        在收尾时认出来并合并。
        """
        text = self.stream_text.strip()
        if not text:
            return
        self.history.append((ASSISTANT, text))
        run.persisted_text = None if before_tool else (len(self.history) - 1, text)
        self._save_history()
        self.stream_text = ""

    def _on_thinking_start(self, event: Any, run: _ReplyRun) -> None:
        self._persist_intermediate_text(run)
        self.thinking = ""
        self.emit("thinking_start", {})
        self._set_activity("Thinking…")

    def _on_thinking_delta(self, event: Any, run: _ReplyRun) -> None:
        self.thinking += event.delta
        self._queue_delta("thinking_delta", event.delta)

    def _on_thinking_end(self, event: Any, run: _ReplyRun) -> None:
        text = self.thinking.strip()
        if text:
            self.history.append(("think", text))
            self._save_history()
        self.thinking = ""
        self._flush_deltas()
        self.emit("thinking_end", {"text": text})

    def _on_text_delta(self, event: Any, run: _ReplyRun) -> None:
        self.stream_text += event.delta
        self._queue_delta("text_delta", event.delta)

    def _on_tool_call_start(self, event: Any, run: _ReplyRun) -> None:
        # 工具调用消息本身也进上下文，先让顶栏跟上再等结果
        self._refresh_meta_soon()
        self._persist_intermediate_text(run, before_tool=True)
        if event.tool_call_name not in READONLY_TOOLS:
            run.mutated = True
        self._tool_started[event.tool_call_id] = time.monotonic()
        self._tool_args[event.tool_call_id] = ""
        self._tool_names[event.tool_call_id] = event.tool_call_name
        # Execute 只是编排层，自身不占界面；真正执行的动作会在嵌套调用
        # 开始/结束时以普通工具行上报。
        if event.tool_call_name == "Execute":
            self._execute_baselines[event.tool_call_id] = (
                self._execute_children,
                self._execute_failed,
            )
            self._set_activity("Running tools…")
            return
        # 子代理有自己的生命周期事件（subagent_start/delta/tool/end），
        # 父会话不再为它生成一条通用工具行，避免出现重复记录。
        if event.tool_call_name not in ("AskUser", "Subagent"):
            kind, label = self._tool_label(event.tool_call_name)
            if event.tool_call_name in FILE_TOOLS:
                # 文件类工具不再写 "Tool Read"：目标由参数补上，名字就是工具名
                label = event.tool_call_name
            # 历史只记一条完成结果，TUI 按行还原，避免开始/结果重复
            self.emit(
                "tool_start",
                {
                    "id": event.tool_call_id,
                    "name": event.tool_call_name,
                    "kind": kind,
                    "label": label,
                    "target": "",
                },
            )
        self._set_activity(f"Calling {event.tool_call_name}")

    def _on_tool_call_delta(self, event: Any, run: _ReplyRun) -> None:
        self._tool_args[event.tool_call_id] = (
            self._tool_args.get(event.tool_call_id, "") + event.delta
        )
        if self._tool_names.get(event.tool_call_id) == "Execute":
            return
        # 参数一拼完就记住文件原内容（此时工具尚未执行）
        self._capture_before_content(event.tool_call_id)
        # 文件类工具的目标只补一次：补完就能在运行中的那一行看到读了什么
        self._announce_tool_target(event.tool_call_id)
        # 子代理的任务名由 subagent_start 事件携带，通用工具行不再补标签
        if (
            self._tool_names.get(event.tool_call_id) == "Subagent"
            and event.tool_call_id not in self._tool_labels
        ):
            return

    def _announce_tool_target(self, tool_call_id: str) -> None:
        """参数凑齐后把目标补进运行中的工具行，每次调用只补一次。"""
        name = self._tool_names.get(tool_call_id, "")
        if name not in FILE_TOOLS:
            return
        if tool_call_id in self._tool_briefed:
            return
        args = parse_args(self._tool_args.get(tool_call_id, ""))
        if not args:
            return
        target, _detail = tool_summary(name, args, workspace=workspace_path())
        if not target:
            return
        self._tool_briefed.add(tool_call_id)
        self.emit(
            "tool_label",
            {
                "id": tool_call_id,
                "name": name,
                "kind": "tool",
                "label": name,
                "target": target,
            },
        )

    def _tool_text(
        self,
        label: str,
        name: str,
        tool_call_id: str,
        ok: bool,
        state: Any,
        elapsed: float,
        result_text: str,
    ) -> str:
        """工具行文案：文件类工具带目标与计数，其余工具保持原来的 ``done · 0.3s``。"""
        return tool_text(
            label,
            name,
            parse_args(self._tool_args.get(tool_call_id, "")),
            ok=ok,
            state=str(state),
            elapsed=elapsed,
            result=result_text,
            workspace=workspace_path(),
        )

    def _on_tool_result_start(self, event: Any, run: _ReplyRun) -> None:
        name = self._tool_names.get(event.tool_call_id, "Tool")
        if name == "Execute":
            self._set_activity("Running tools…")
            return
        self._set_activity(f"{name} running…")

    def _on_tool_result_end(self, event: Any, run: _ReplyRun) -> None:
        # 每次工具返回都会把结果写进上下文，顶栏跟着更新
        self._refresh_meta_soon()
        state = str(getattr(event.state, "value", event.state))
        elapsed = time.monotonic() - self._tool_started.pop(
            event.tool_call_id, time.monotonic()
        )
        name = self._tool_names.pop(event.tool_call_id, "Tool")
        self._tool_labels.pop(event.tool_call_id, None)
        self._tool_briefed.discard(event.tool_call_id)
        if name == "AskUser":
            return
        # 子代理的完成状态由 subagent_end 记录，父会话不再追加通用结果行
        if name == "Subagent":
            self._refresh_tasks()
            return
        if name == "Execute":
            self._finish_execute_wrapper(event.tool_call_id, state, elapsed, run)
            return
        shell = name in {"PowerShell", "Bash", "Cmd", "Shell"}
        ok = state == "success"
        result_text = (
            self._tool_result_text(event.tool_call_id)
            if shell or name in FILE_TOOLS or (name in PATCH_TOOLS and not ok)
            else ""
        )
        self._finish_tool_call(
            event.tool_call_id, name, state, elapsed, result_text, run
        )

    def _finish_tool_call(
        self,
        tool_call_id: str,
        name: str,
        state: str,
        elapsed: float,
        result_text: str,
        run: _ReplyRun,
    ) -> None:
        """把一次已完成的普通工具调用写进 history 并推给界面。"""
        ok = str(state) == "success"
        label = name
        skill = ""
        if name == "Skill":
            skill = self._skill_arg(tool_call_id)
        elif name == "Read":
            skill = self._read_skill_arg(tool_call_id)
        elif name in {"PowerShell", "Bash", "Cmd"}:
            skill = self._command_skill_arg(tool_call_id)
        if skill:
            label = f"Skill {skill}"
        elif name == "Subagent":
            task = self._tool_arg(tool_call_id, "description")
            if task:
                label = f"Subagent · {task}"
        kind = "result" if ok else "error"
        shell = name in {"PowerShell", "Bash", "Cmd", "Shell"}
        text = self._tool_text(
            label, name, tool_call_id, ok, state, elapsed, result_text
        )
        stats = (
            self._shell_stats(result_text, ok, tool_call_id) if shell else {}
        )
        payload = None
        if shell:
            payload = {
                "tool": name,
                "command": self._tool_arg(tool_call_id, "command"),
                "cwd": str(CONFIG.get("workspace") or workspace_path()),
                "allow_always": False,
                "rules": [],
            }
        # shell 权限卡已经在 history 里占位，完成后按 tool_call_id 原地改状态，
        # 同名命令交错返回也不会写进对方的卡
        card_logged = self._finish_shell_card(
            name,
            ok,
            text,
            call_id=tool_call_id,
            stats=stats,
            payload=payload,
        )
        # Edit / Write 成功后立刻给出这次调用自己的 diff，界面可即时挂卡片
        diff_text = self._tool_change_diff(tool_call_id, name)
        if not ok:
            diff_text = ""
        diff_text = _clip_tool_diff(diff_text)
        # diff 只是渲染素材；路径单独带上，卡片标题不会被解析失败拖成空白
        change_path = self._tool_arg(tool_call_id, "file_path") or self._tool_arg(
            tool_call_id, "path"
        )
        clock = time.strftime("%H:%M:%S")
        # 逐条 diff 随结果一起落 history：重建时按实时同款卡片逐条还原，
        # 不再靠整轮 checkpoint 去猜哪条 Edit 该补卡、一轮最多一张。
        tool_diff = (
            {
                "id": tool_call_id,
                "exchange_id": run.exchange_id,
                "path": change_path,
                "clock": clock,
                "diff": diff_text,
            }
            if diff_text
            else None
        )
        if not card_logged:
            self.history.append((kind, text))
        if tool_diff is not None:
            self.history.append(
                ("tool_diff", json.dumps(tool_diff, ensure_ascii=False))
            )
        self._save_history()
        # shell 卡的结果由 shell_card 事件承载，tool_result 只带普通结果行；
        # 逐条 diff 是同一事件里的第二条记录，界面写历史和实时挂卡共用这一份。
        # 只有一条记录时保持原来的单条形状，普通工具的结果事件不变样。
        records: list[list[Any]] = []
        if not card_logged:
            records.append([kind, text])
        if tool_diff is not None:
            records.append(["tool_diff", tool_diff])
        record_field: dict[str, Any] = (
            {}
            if not records
            else {"record": records[0] if len(records) == 1 else records}
        )
        self.emit(
            "tool_result",
            {
                "id": tool_call_id,
                "name": name,
                "kind": kind,
                "label": label,
                "skill": skill,
                "ok": ok,
                "state": str(state),
                "elapsed": elapsed,
                "text": text,
                "diff": diff_text,
                "path": change_path,
                "clock": clock,
                "card_logged": card_logged,
                "command": payload.get("command", "") if payload else "",
                "stdout": stats.get("stdout", ""),
                "line_count": stats.get("line_count", 0),
                "exit_code": stats.get("exit_code"),
                "output_path": stats.get("output_path", ""),
                **record_field,
            },
        )
        self._set_activity(text)
        self._refresh_tasks()
        self._tool_args.pop(tool_call_id, None)

    # ---- Execute 嵌套调用事件 ----

    def _on_execute_tool_event(self, phase: str, data: dict) -> None:
        """Execute 里的每次嵌套工具调用都走普通工具的生命周期。"""
        run = getattr(self, "_active_run", None)
        if run is None:
            return
        if phase == "start":
            self._on_execute_child_start(data)
        elif phase == "end":
            self._on_execute_child_end(data, run)

    def _on_execute_child_start(self, data: dict) -> None:
        call_id = str(data.get("id") or "")
        if not call_id:
            return
        name = str(data.get("name") or "Tool")
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        self._execute_children += 1
        self._tool_names[call_id] = name
        self._tool_args[call_id] = json.dumps(args, ensure_ascii=False)
        self._tool_started[call_id] = time.monotonic()
        self._capture_before_content(call_id)
        if name in ("AskUser", "Subagent"):
            return
        kind, label = self._tool_label(name)
        if name in FILE_TOOLS:
            label = name
        target = ""
        if name in FILE_TOOLS:
            target, _detail = tool_summary(name, args, workspace=workspace_path())
        self.emit(
            "tool_start",
            {
                "id": call_id,
                "name": name,
                "kind": kind,
                "label": label,
                "target": target,
            },
        )
        self._set_activity(f"Calling {name}")

    def _on_execute_child_end(self, data: dict, run: _ReplyRun) -> None:
        call_id = str(data.get("id") or "")
        if not call_id:
            return
        name = str(data.get("name") or "Tool")
        ok = bool(data.get("ok"))
        state = str(data.get("state") or ("success" if ok else "error"))
        if not ok:
            self._execute_failed += 1
        elapsed = float(data.get("elapsed") or 0.0)
        result_text = str(data.get("result") or "")
        self._tool_started.pop(call_id, None)
        self._tool_names.pop(call_id, None)
        self._tool_labels.pop(call_id, None)
        self._tool_briefed.discard(call_id)
        if name in ("AskUser", "Subagent"):
            if name == "Subagent":
                self._refresh_tasks()
            self._tool_args.pop(call_id, None)
            self._before_content.pop(call_id, None)
            return
        shell = name in {"PowerShell", "Bash", "Cmd", "Shell"}
        if (
            not shell
            and name not in FILE_TOOLS
            and not (name in PATCH_TOOLS and not ok)
        ):
            result_text = ""
        self._finish_tool_call(call_id, name, state, elapsed, result_text, run)

    def _finish_execute_wrapper(
        self,
        tool_call_id: str,
        state: str,
        elapsed: float,
        run: _ReplyRun,
    ) -> None:
        """收尾外层 Execute：不渲染自身；只在没有子调用错误可归属时补通用报错。"""
        _base_total, base_failed = self._execute_baselines.pop(tool_call_id, (0, 0))
        failed_children = self._execute_failed - base_failed
        self._tool_args.pop(tool_call_id, None)
        self._before_content.pop(tool_call_id, None)
        if str(state) == "success":
            return
        raw = self._tool_result_text(tool_call_id)
        # 子调用失败已经落在具体工具行上时，脚本层重复抛出同一条 ToolError
        # 不再补第二遍；超时/校验/脚本自身异常仍保留通用错误行。
        if failed_children > 0 and (
            not raw.strip() or raw.lstrip().startswith("ToolError")
        ):
            return
        message = plain_script_error(raw or "Script failed")
        clock = time.strftime("%H:%M:%S")
        self.history.append(("error", message))
        self._save_history()
        self.emit(
            "tool_result",
            {
                "id": tool_call_id,
                "name": "",
                "kind": "error",
                "label": "",
                "ok": False,
                "state": "error",
                "elapsed": elapsed,
                "text": message,
                "diff": "",
                "path": "",
                "clock": clock,
                "card_logged": False,
                **record_payload("error", message),
            },
        )
        self._set_activity(message)
        self._refresh_tasks()

    def _tool_result_text(self, tool_call_id: str) -> str:
        """从 agent context 的 tool_result block 取 stdout/stderr 正文。"""
        context = getattr(getattr(self.agent, "state", None), "context", None) or []
        return result_text(context, tool_call_id)

    @staticmethod
    def _shell_stats(
        text: str,
        ok: bool,
        tool_call_id: str = "",
    ) -> dict[str, Any]:
        """shell 结果只留首尾各 30 行，全文落到 <数据根>/shell/<id>.txt 按需读。

        整段 stdout 进 history 的代价是翻倍的：留一份在内存、json 再写一遍、
        事件日志再抄一遍，2 万字符一次调用就够把长会话撑住。预览与退出码
        解析和子代理共用 ``tool_output.shell_summary``，这里只补落盘路径。
        """
        stats = shell_summary(text, ok)
        clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        hidden = stats["line_count"] > SHELL_PREVIEW_LINES * 2
        output_path = ""
        if clean and (hidden or len(clean) > _SHELL_OFFLOAD_CHARS):
            output_path = ReplyMixin._write_shell_output(tool_call_id, clean)
        stats["output_path"] = output_path
        return stats

    @staticmethod
    def _write_shell_output(tool_call_id: str, text: str) -> str:
        """全文落盘，返回相对项目根的 posix 路径（写不进去就返回空串）。"""
        stem = re.sub(r"[^0-9A-Za-z._-]", "_", str(tool_call_id or "")).strip("._")
        stem = stem[:80] or f"shell-{int(time.time() * 1000)}"
        directory = data_path("shell")
        path = directory / f"{stem}.txt"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError:
            return ""
        ReplyMixin._prune_shell_outputs(directory)
        try:
            return path.relative_to(ROOT).as_posix()
        except ValueError:  # 项目根之外的路径（改过 data 目录时）
            return path.as_posix()

    _shell_outputs_pruned = False

    @classmethod
    def _prune_shell_outputs(cls, directory: Path) -> None:
        """每个进程只清一次：外置输出和事件日志一样按天老化，不无限堆积。"""
        if cls._shell_outputs_pruned:
            return
        cls._shell_outputs_pruned = True
        cutoff = time.time() - _SHELL_RETENTION_DAYS * 86400
        try:
            entries = list(directory.glob("*.txt"))
        except OSError:
            return
        for path in entries:
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:  # 正被读的跳过，下次再清
                continue



    def _on_model_call_end(self, event: Any, run: _ReplyRun) -> None:
        run.input_tokens += event.input_tokens
        run.output_tokens += event.output_tokens
        run.cache_tokens += event.cache_input_tokens

    async def _on_reply_start(self, event: Any, run: _ReplyRun) -> None:
        self._set_activity("Generating reply…")
        # 用户消息已经进上下文：这里量到的就是压缩前的真实用量，
        # 顺手让顶栏跟上（第一次刷新不再等工具结果）。
        run.tokens_before = await self._context_tokens()
        self._refresh_meta_soon()

    def _on_exceed_max_iters(self, event: Any, run: _ReplyRun) -> None:
        text = "Reached max iterations; reply truncated"
        self.history.append(("error", text))
        self.emit(
            "tool_result",
            {
                "id": "",
                "name": "",
                "kind": "error",
                "label": "",
                "ok": False,
                "state": "error",
                "elapsed": 0.0,
                "text": text,
                **record_payload("error", text),
            },
        )
        self._set_activity("Reached max iterations")

    def _on_reply_end(self, event: Any, run: _ReplyRun) -> None:
        reply_id = str(getattr(event, "reply_id", "") or "")
        if reply_id:
            run.reply_id = reply_id
        reason = getattr(event.finished_reason, "value", event.finished_reason)
        if reason == "interrupted":
            run.interrupted = True
            self._set_activity("Stopped")
        elif event.error is not None:
            self._notice(
                f"Reply error: {event.error}",
                severity="error",
                timeout=6,
            )

    async def _record_checkpoint(
        self,
        run: _ReplyRun,
        prompt: str,
        stats: ReplyStats | None = None,
        *,
        emit_changes: bool = True,
    ) -> Checkpoint | None:
        """按本轮状态记录检查点：工具改过文件时才落一次快照。"""
        stats = stats or ReplyStats()
        store, before = run.store, run.before
        if not before and store is not None and getattr(store, "available", False):
            # 基线还没拍完就被 stop：本轮没机会跑任何工具，现场既是 before
            # 也是 after。补拍一次，这条消息才留得下可回滚的检查点。
            try:
                before = await store.snapshot()
            except Exception as exc:
                before = None
                if getattr(store, "available", False):
                    self._warn_snapshot_failure(store, str(exc))
            else:
                if before:
                    self._last_snapshot_error = None
                elif getattr(store, "available", False):
                    self._warn_snapshot_failure(store)
            run.before = before or run.before
        if not before:
            return None
        context_start, history_start = run.context_start, run.history_start
        exchange_id = run.exchange_id
        if stats.mutated:
            try:
                after = await store.snapshot()
            except Exception as exc:
                if getattr(store, "available", False):
                    self._warn_snapshot_failure(store, str(exc))
                return None
            if not after:
                if getattr(store, "available", False):
                    self._warn_snapshot_failure(store)
                return None
            self._last_snapshot_error = None
            try:
                files = await store.changed_files(before, after)
            except Exception:
                files = []
            additions = deletions = 0
            try:
                additions, deletions, _count = await store.diff_stat(before, after)
            except Exception:  # 统计失败保持 0，只影响展示
                pass
        else:
            # 本轮只调用了只读工具：工作区未变，复用快照，省掉 3 次 git 调用
            after = before
            files = []
            additions = deletions = 0
        self._last_tree = after or self._last_tree
        checkpoint = Checkpoint(
            before=before,
            after=after,
            context_start=context_start,
            # 检查点存全局下标：落盘历史只留最近 400 条，重启后仍能对上
            history_start=self._history_base + history_start,
            prompt=prompt,
            images=list(run.images),
            created_at=now_label(),
            files=files,
            exchange_id=exchange_id,
            additions=additions,
            deletions=deletions,
            input_tokens=stats.input_tokens,
            output_tokens=stats.output_tokens,
            cache_input_tokens=stats.cache_input_tokens,
            duration=stats.duration,
            compacted=stats.compacted,
        )
        try:
            checkpoints = await store.add_checkpoint(checkpoint)
        except Exception:
            return None
        if store is not self._snapshots or self._revert is not None:
            return None
        self._checkpoints = checkpoints
        self.emit(
            "checkpoints",
            {"checkpoints": [asdict(item) for item in self._checkpoints]},
        )
        if emit_changes:
            self._emit_changes_card(checkpoint)
        return checkpoint

    def _emit_changes_card(self, checkpoint: Checkpoint) -> None:
        """本轮动过文件时补一张 diff 卡：事件带完整检查点，历史只留索引。

        单独抽出来是为了让它排在 reply_end 之后：检查点本身要在 reply_end
        之前发（界面结算时要靠它认领用户气泡），但 diff 卡必须挂在回答下方。
        """
        if not checkpoint.files:
            return
        # 事件带完整 checkpoint 供实时挂卡；历史只留索引，
        # diff 正文由 get_diff 按需取，不塞进 history。
        payload = {"checkpoint": asdict(checkpoint)}
        index = {"checkpoint": checkpoint_index(checkpoint)}
        self.history.append(("changes", json.dumps(index, ensure_ascii=False)))
        self._save_history()
        self.emit("changes", {**payload, **record_payload("changes", index)})
