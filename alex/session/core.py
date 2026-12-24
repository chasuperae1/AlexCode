"""Agent 会话内核分包：会话生命周期：初始化、快照/历史负载、关闭、状态与提示。"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict
from html import escape
from pathlib import Path
from typing import Any, Callable


from alex.config import (
    CONFIG,
    apply_workspace_model,
    apply_workspace_settings,
    config_snapshot,
    project_path,
    reload_config,
    restore_config,
    workspace_path,
)
from alex.core.images import display_text
from alex.core.snapshots import Checkpoint, SnapshotStore, now_label
from alex.core.tool_output import merge_tool_item

from alex.session.common import (
    ASSISTANT,
    AUTO_FOLLOWUP,
    BOOT_STAGES,
    Emit,
    SessionError,
    USER,
    record_payload,
)


from alex.session.boot import BootMixin

# 一条 JSON Lines 消息的预算。完整 history 一旦随快照发出，单行就会顶到
# 协议上限（8MB），超限的 ValueError 会直接打断客户端的读循环；因此历史只
# 按页发送，快照里只保留尾部一页和往前翻页用的 before 游标。
HISTORY_PAGE_RECORDS = 120
HISTORY_PAGE_BYTES = 1_500_000
# 单条正文的截断长度：一条 30k 的回复不该独占一整页。
HISTORY_ITEM_CHARS = 20000


class CoreMixin(BootMixin):
    """会话生命周期：初始化、快照/历史负载、关闭、状态与提示。"""

    def __init__(self, emit: Emit, *, builder: Callable[[], Any] | None = None):
        self.emit = emit
        self._builder = builder
        self.history: list[tuple[str, str]] = []
        # self.history[0] 在会话全局历史里的下标。落盘只留最近 400 条，
        # 重启后靠它把检查点里的全局下标换算回内存下标。
        self._history_base = 0
        self.stream_text = ""
        self.thinking = ""
        self.agent = None
        self._model = None
        self.toolkit = None
        self.mcps: list = []
        self._mcp_tools_by_server: dict[str, list[str]] = {}
        self._backend = None
        self._permission_gate = None
        self._snapshots: SnapshotStore | None = None
        self._checkpoints: list[Checkpoint] = []
        self._revert: dict | None = None
        self._exchange_seq = 0
        # 压缩记录的唯一序号：重连回放同一段压缩时按 segment_id 覆盖
        self._compact_seq = 0
        # 当前这轮回答是否来自 goal 流水线的验收者
        self._verifier_reply = False
        self._busy = False
        self._activity = ""
        self._stopping = False
        self._phase = "initializing"
        self._meta_base = ""
        # 顶栏可点击项的结构化字段：展示文案和点击动作共用同一份身份。
        self._meta_model = ""
        self._meta_reasoning = ""
        self._meta_permission = ""
        self._meta_subagent = ""
        # 顶栏上下文统计：最近一次口径一致的用量 / 合并刷新的任务与脏标记
        self._usage_tokens = 0
        self._meta_task: asyncio.Task | None = None
        self._meta_dirty = False
        # 统计代际与暂停闸：重载/切模型/关闭时递增，旧采样回来直接丢弃；
        # _meta_halt 保证取消中的刷新循环不会因 finally 再次启动。
        self._stats_epoch = 0
        self._meta_halt = False
        # 已经由压缩中间件落过卡的摘要，避免 reply 侧再补一张重复卡。
        self._recorded_compactions: list[str] = []
        # 上一次广播出去的顶栏内容指纹，用于吞掉重复的 meta 事件
        self._meta_last: tuple[str, ...] | None = None
        self._reply_task: asyncio.Task | None = None
        # RequestReload：AI 在工具调用里只登记标记，等本轮回复收尾且会话
        # 真正空闲后，由 _maybe_run_requested_reload 统一调度一次 reload。
        self._reload_requested = False
        self._reload_requested_reason = ""
        self._reload_requested_followup = ""
        self._reload_task: asyncio.Task | None = None
        self._reloading = False
        # 本轮已进入收尾（写历史 / 落盘 / 记检查点），还没放行下一轮。
        # 这一个窗口里 _reply_task 和 _busy 都还占着位置：submit、Esc 与
        # goal 重试都要看得见“还有一轮没收完”，否则会并发写坏会话状态。
        self._finishing = False
        # 用户已经请求停止本轮：跨过收尾边界仍然有效，直到下一轮真正开始
        self._stop_pending = False
        # /queue：串行任务队列的运行时状态
        self._queue_task: asyncio.Task | None = None
        self._queue_active = False
        self._queue_stop = False
        self._queue_index = 0
        self._queue_total = 0
        # 规划完成后的确认阶段：等用户 Enter 开始 / Esc 丢弃
        self._queue_confirming = False
        self._queue_decision: asyncio.Future | None = None
        self._queue_task_ids: list[str] = []
        self._queue_subjects: list[str] = []
        self._queue_card_index: int | None = None
        # 队列开始前已存在的任务 id，用于兜底清理规划途中新建的任务
        self._queue_before_ids: set[str] = set()
        # /goal：进行中的目标卡片（历史内原地更新）与进度标签
        self._goal_state: dict[str, Any] | None = None
        self._goal_card_index: int | None = None
        self._goal_confirming = False
        self._goal_task: asyncio.Task | None = None
        self._goal_retry_task: asyncio.Task | None = None
        self._progress_state: dict[str, str] = {"text": "", "tone": "primary"}
        self._pending_confirm: dict[str, Any] | None = None
        self._pending_future: asyncio.Future | None = None
        # shell 权限卡按 tool_call_id 记账：同一轮里两次同名命令交错时，
        # 结果写回的是各自那张卡，而不是"最后记录的那张"
        self._shell_cards: dict[str, int] = {}
        # 还没回填结果的卡片下标；确认时拿不到 call_id 的卡先留在这里，
        # 结账时再按 工具名 + 命令 认领
        self._shell_cards_open: list[int] = []
        # 并行子代理可能同时请求确认：串行化为一次一个
        self._confirm_lock = asyncio.Lock()
        self._pending_ask: dict[str, Any] | None = None
        self._ask_future: asyncio.Future | None = None
        # 人工接管：工具循环停在 RequestTakeover，等用户完成登录/验证码后恢复
        self._pending_takeover: dict[str, Any] | None = None
        self._takeover_future: asyncio.Future | None = None
        # 本机凭据：卡片等用户填写；出网确认卡每次只放行一次
        self._pending_secret: dict[str, Any] | None = None
        self._secret_future: asyncio.Future | None = None
        self._pending_secret_use: dict[str, Any] | None = None
        self._secret_use_future: asyncio.Future | None = None
        self._tool_started: dict[str, float] = {}
        self._tool_args: dict[str, str] = {}
        # 参数拼完、工具还没执行时记下目标文件原内容，供 Edit / Write 出 diff
        self._before_content: dict[str, tuple[str, str]] = {}
        self._tool_labels: dict[str, str] = {}
        self._tool_names: dict[str, str] = {}
        # 已经补过目标的调用：参数是逐段到的，目标只补一遍，别每段都发事件
        self._tool_briefed: set[str] = set()
        # 当前回复与 Execute 嵌套调用计数：外层 Execute 不占界面，只用于兜底报错
        self._active_run: Any = None
        self._execute_children: int = 0
        self._execute_failed: int = 0
        self._execute_baselines: dict[str, tuple[int, int]] = {}
        # 子代理运行态：id -> 记录；事件/快照据此还原可见性面板
        self._subagents: dict[str, dict[str, Any]] = {}
        # 后台子代理完成后待回注主会话的结果队列；一次可合并多条结果成
        # 一个系统轮次，避免一次完成多个子代理时连续唤醒多次模型。
        self._subagent_results: list[dict[str, Any]] = []
        self._subagent_results_task: asyncio.Task | None = None
        self._subagent_wake_again = False
        # 从结果队列到 submit 的过渡闸：它和 _finishing 一样占住轮次，
        # 防止用户消息在“准备开结果轮”和“_reply_task 创建”之间抢跑。
        self._subagent_dispatch_active = False
        # 取消/清空瞬间的截止时间；早于它的完成回调不再入队，避免旧
        # 运行时或用户 stop 的子代理在重载后又把主代理唤醒。
        self._subagent_result_cutoff = 0.0
        self._snapshot_warned = False
        self._last_snapshot_error: str | None = None
        self._last_tree: str | None = None
        self._delta_buffer: dict[str, str] = {}
        self._delta_handle: asyncio.TimerHandle | None = None
        self._last_status: dict | None = None
        self._closed = False
        self._ready = asyncio.Event()
        self._boot: dict[str, dict[str, str]] = {
            key: {"label": label, "status": "idle", "detail": ""}
            for key, label in BOOT_STAGES
        }
        # 本次会话累计用量（daemon 重启后重新计数），用于设置页 Tokens 分类
        self._session_usage = {
            "replies": 0,
            "input": 0,
            "output": 0,
            "cached": 0,
            "last": 0,
        }


    @staticmethod
    def _history_from_state(state) -> list[tuple[str, str]]:
        roles = {"user": USER, "assistant": ASSISTANT}
        history: list[tuple[str, str]] = []
        for message in state.context:
            role = roles.get(message.role)
            if role is None:
                continue
            try:
                text = message.get_text_content().strip()
            except Exception:
                continue
            if text:
                history.append((role, text))
        return history[-40:]

    def _history_file(self) -> Path:
        """显示用历史（含卡片的顺序）落盘位置，和 agent 状态文件放在一起。"""
        path = project_path("session_file")
        return path.with_suffix(".history.json")

    def _save_history(self) -> None:
        """保存完整显示历史：重启后 shell 卡、步骤摘要不会只剩问答。"""
        from alex.core.fsutil import atomic_write_text

        try:
            path = self._history_file()
            items = []
            for kind, text in self.history[-400:]:
                if len(text) > 20000:
                    text = text[:20000] + "…"
                items.append([kind, text])
            # base 记下这一段在全局历史里的起点：检查点用的是全局下标，
            # 重启后要能继续对上，不能因为只留 400 条就整体错位。
            base = self._history_base + max(0, len(self.history) - len(items))
            atomic_write_text(
                path,
                json.dumps(
                    {"version": 2, "history": items, "base": base},
                    ensure_ascii=False,
                ),
            )
        except OSError:  # 历史落盘失败不阻断对话
            pass

    def _record_compaction(self, summary: str, detail: str = "") -> None:
        """记一条压缩卡：先进显示历史再广播，重建后卡片位置与文案不变。"""
        payload = {
            "summary": summary,
            "detail": detail,
            "segment_id": f"c{self._compact_seq}",
        }
        self._compact_seq += 1
        self.history.append(
            ("compaction", json.dumps(payload, ensure_ascii=False))
        )
        self._save_history()
        self.emit(
            "compaction",
            {**payload, **record_payload("compaction", payload)},
        )

    def _load_history(self) -> tuple[list[tuple[str, str]], int] | None:
        """读落盘历史：返回（记录, 这段记录在全局历史里的起点）。"""
        try:
            path = self._history_file()
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        items = data.get("history") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        history: list[tuple[str, str]] = []
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            history.append((str(item[0]), str(item[1])))
        try:
            base = max(0, int(data.get("base") or 0)) if isinstance(data, dict) else 0
        except (TypeError, ValueError):
            base = 0
        return history, base

    def _restore_history(
        self, fallback: list[tuple[str, str]]
    ) -> list[tuple[str, str]]:
        """用用户原话对齐保存的显示历史，避免撤销/压缩后错位。

        显示历史里会有多段中间 assistant 文本、ask、shell 卡等，agent state
        的 context 通常只有最终消息；不能再按 assistant 数量逐条比对，否则
        一有中间文本就会误判为“对不上”，把卡片历史整份丢掉。
        """
        loaded = self._load_history()
        if not loaded:
            return fallback
        saved, base = loaded

        def _saved_turn_text(kind: str, text: str) -> str:
            if kind == USER:
                return text.strip()
            if kind != AUTO_FOLLOWUP:
                return ""
            try:
                data = json.loads(text)
            except (TypeError, ValueError):
                return ""
            if not isinstance(data, dict):
                return ""
            return str(
                data.get("prompt")
                or data.get("followup")
                or data.get("display")
                or ""
            ).strip()

        state_users = [
            text.strip() for kind, text in fallback if kind == USER
        ]
        saved_users = [
            prompt
            for kind, text in saved
            if (prompt := _saved_turn_text(kind, text))
        ]
        if not state_users:
            # state 没有可对齐的对话，但显示历史存在（例如杀进程时刚收尾），
            # 保留已落盘的卡片与文本。
            self._history_base = base
            return saved
        # 落盘的显示历史里有卡片/步骤行时它是权威版本：对不上只可能是交接
        # 侧的偏差，退回 state 派生的纯文本会把 step 行整批丢掉且不可恢复。
        rich = any(kind not in (USER, ASSISTANT) for kind, _ in saved)
        if len(saved_users) < len(state_users) or saved_users[-len(state_users):] != state_users:
            if rich:
                self._history_base = base
                return saved
            # state 派生的历史从 0 开始编号，和落盘检查点的全局下标对不上
            self._history_base = 0
            return fallback
        self._history_base = base
        return saved

    def _clear_history_file(self) -> None:
        try:
            self._history_file().unlink(missing_ok=True)
        except OSError:  # 历史文件不存在或已删除
            pass

    async def _stop_queue_task(self) -> None:
        """停止队列任务：先放行等待确认的 future，再取消并等待退出。"""
        task = self._queue_task
        if task is None or task.done():
            return
        self._queue_stop = True
        decision = self._queue_decision
        if decision is not None and not decision.done():
            decision.set_result("cancel")
        await self._cancel_task(task)

    @staticmethod
    async def _cancel_task(task) -> None:
        """取消后台任务并等待其退出；取消与异常都属收尾预期。"""
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:  # 取消任务属收尾预期
            pass
        except Exception:  # 任务退出异常不影响关闭
            pass

    async def close(self) -> None:
        """保存会话并释放子进程；忙碌时不落盘。"""
        if self._closed:
            return
        self._closed = True
        self._cancel_running_subagents()
        if self._subagent_results_task is not None:
            if not self._subagent_results_task.done():
                await self._cancel_task(self._subagent_results_task)
            self._subagent_results_task = None
        # 先停统计：取消后仍要 await 它退出，清 dirty 并关暂停闸，
        # 防止 finally 在关闭后又拉起一个刷新协程。
        await self._stop_meta_refresh()
        await self._stop_queue_task()
        if self._reload_task is not None:
            if not self._reload_task.done():
                await self._cancel_task(self._reload_task)
            self._reload_task = None
            self._reloading = False
        if self._reply_task is not None and not self._reply_task.done():
            await self._cancel_task(self._reply_task)
        if self._backend is not None:
            try:
                await self._backend.kill_all()
            except Exception:  # 清理子进程失败不影响退出
                pass
        if self.agent is not None and not self._busy:
            from alex.core.agent import save_state

            try:
                save_state(self.agent.state)
                self._save_history()
            except Exception:  # 尽力保存；失败不阻断关闭
                pass
        for client in self.mcps:
            try:
                if client.is_stateful and client.is_connected:
                    await client.close()
            except Exception:  # MCP 连接关闭失败可忽略
                pass

    @property
    def phase(self) -> str:
        return self._phase

    def snapshot(self) -> dict[str, Any]:
        return {
            "phase": self._phase,
            **self._history_view(),
            "stream_text": self.stream_text,
            "thinking": self.thinking,
            "busy": self._busy,
            "activity": self._activity,
            "meta": self._meta_base,
            "meta_fields": self._meta_fields(),
            "workspace": str(workspace_path()),
            "exchange_seq": self._exchange_seq,
            "checkpoints": [asdict(item) for item in self._checkpoints],
            "pending_confirm": self._pending_confirm,
            "pending_ask": self._pending_ask,
            # 凭据卡只带名字、用途和存放位置：值从未进过会话状态
            "pending_secret": self._pending_secret,
            "pending_secret_use": self._pending_secret_use,
            "pending_takeover": self._pending_takeover,
            "tasks": self._tasks_payload(),
            "subagents": self._subagents_payload(),
            "progress": dict(self._progress_state),
            "goal_phase": (self._goal_state or {}).get("phase", ""),
            "goal_confirmation": {
                "active": self._goal_confirming,
                "goal": (self._goal_state or {}).get("goal", ""),
            },
            "queue": {
                "active": self._queue_active,
                "confirming": self._queue_confirming,
                "index": self._queue_index,
                "total": self._queue_total,
            },
            "boot": [
                {"stage": key, **entry} for key, entry in self._boot.items()
            ],
        }

    @staticmethod
    def _history_item(kind: str, text: str) -> list[str]:
        """单条记录在协议里的样子：超长正文截断，避免一页里塞进巨型回复。"""
        if len(text) > HISTORY_ITEM_CHARS:
            text = text[:HISTORY_ITEM_CHARS] + "…"
        return [kind, text]

    def _history_page(
        self,
        before: int | None = None,
        limit: int = HISTORY_PAGE_RECORDS,
    ) -> dict[str, Any]:
        """取 ``before`` 之前的一页历史（不含 ``before``），从新往旧装到预算为止。

        ``start`` 就是再往前翻时的 before 游标，``total`` 是会话历史总条数，
        客户端用它换算窗口下标——两者合起来让客户端不必拿到整份历史。
        """
        total = len(self.history)
        # before / start / total 对外一律用全局下标（检查点也是全局下标），
        # 内部按 _history_base 换算回内存下标。
        end = (
            total
            if before is None
            else max(0, min(int(before) - self._history_base, total))
        )
        limit = max(1, min(int(limit), HISTORY_PAGE_RECORDS))
        start = end
        budget = HISTORY_PAGE_BYTES
        while start > 0 and end - start < limit:
            kind, text = self.history[start - 1]
            size = len(text.encode("utf-8")) + len(kind) + 8
            # 至少返回一条：单条自己就超预算时也要让客户端拿到内容
            if budget - size < 0 and start < end:
                break
            budget -= size
            start -= 1
        return {
            "items": [
                self._history_item(*self.history[index])
                for index in range(start, end)
            ],
            "start": start + self._history_base,
            "end": end + self._history_base,
            "total": total + self._history_base,
        }

    def _history_view(self) -> dict[str, Any]:
        """快照与 history_reset 共用的历史字段：尾部一页 + 往回翻的游标。"""
        page = self._history_page()
        return {
            "history": page["items"],
            "history_start": page["start"],
            "history_total": page["total"],
        }

    def history_page(
        self, before: int | None = None, limit: int = HISTORY_PAGE_RECORDS
    ) -> dict[str, Any]:
        """RPC：翻到 ``before`` 之前的一页历史；TUI 向上翻过已加载窗口时调用。"""
        return self._history_page(before, limit)

    def _subagent_entry(self, record: dict[str, Any]) -> dict[str, Any]:
        """历史/快照里的子代理摘要；正文与逐条记录留在内存里。"""
        return {
            "id": str(record.get("id") or ""),
            "label": str(record.get("label") or "Subagent"),
            "description": str(record.get("description") or ""),
            "model": str(record.get("model") or ""),
            "status": str(record.get("status") or "running"),
            "elapsed": float(record.get("elapsed") or 0.0),
            "steps": int(record.get("steps") or 0),
            "started_at": float(record.get("started_at") or 0.0),
            "waiting": bool(record.get("waiting")),
            "waiting_tool": str(record.get("waiting_tool") or ""),
            "result": str(record.get("result") or "")[:2000],
            "error": str(record.get("error") or "")[:1000],
        }

    def _subagents_payload(self) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = []
        for record in self._subagents.values():
            item = self._subagent_entry(record)
            transcript = record.get("transcript") or []
            item["transcript"] = [dict(entry) for entry in transcript[-200:]]
            item["prompt"] = str(record.get("prompt") or "")[:2000]
            item["text"] = str(record.get("text") or "")[:8000]
            payload.append(item)
        return payload

    def _save_subagent_entry(self, subagent_id: str, entry: dict[str, Any]) -> None:
        """把子代理的最新状态写回它那条历史记录（按 id 原地更新）。"""
        for index in range(len(self.history) - 1, -1, -1):
            kind, raw = self.history[index]
            if kind != "subagent":
                continue
            try:
                candidate = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if str(candidate.get("id") or "") != subagent_id:
                continue
            self.history[index] = (
                "subagent",
                json.dumps(entry, ensure_ascii=False),
            )
            return
        self.history.append(
            ("subagent", json.dumps(entry, ensure_ascii=False))
        )

    def _append_subagent_transcript(
        self, record: dict[str, Any], item: dict[str, Any]
    ) -> None:
        transcript = record.setdefault("transcript", [])
        # 连续正文/思考合并成一段，快照里不会留下成百上千条小碎片
        if (
            item.get("kind") in {"text", "think"}
            and transcript
            and transcript[-1].get("kind") == item.get("kind")
        ):
            transcript[-1]["delta"] = (
                str(transcript[-1].get("delta") or "")
                + str(item.get("delta") or "")
            )
        elif merge_tool_item(transcript, item):
            pass
        else:
            transcript.append(dict(item))
        if len(transcript) > 400:
            del transcript[:100]

    def _on_subagent_event(self, kind: str, data: dict[str, Any]) -> None:
        """接收子代理生命周期/流式事件：维护注册表、历史并广播给界面。"""
        from alex.core.subagent_events import (
            apply_subagent_delta,
            apply_subagent_end,
            apply_subagent_tool,
            new_subagent_record,
        )

        subagent_id = str(data.get("id") or "")
        if not subagent_id:
            return
        record = self._subagents.get(subagent_id)
        if kind == "subagent_start":
            record = new_subagent_record(subagent_id, data)
            self._subagents[subagent_id] = record
            entry = self._subagent_entry(record)
            self.history.append(
                ("subagent", json.dumps(entry, ensure_ascii=False))
            )
            self._save_history()
            self.emit(kind, {**data, **record_payload("subagent", entry)})
            return
        if record is None:
            # 清空/撤销/切工作区会重置注册表；旧任务的迟到事件直接丢弃，
            # 不能在已经换掉的会话里重新长出一条子代理记录。
            return
        if kind == "subagent_delta":
            self._append_subagent_transcript(
                record, apply_subagent_delta(record, data)
            )
            self.emit(kind, data)
            return
        if kind == "subagent_tool":
            self._append_subagent_transcript(
                record, apply_subagent_tool(record, data)
            )
            self.emit(kind, data)
            return
        if kind == "subagent_end":
            self._append_subagent_transcript(
                record, apply_subagent_end(record, data)
            )
            entry = self._subagent_entry(record)
            self._save_subagent_entry(subagent_id, entry)
            self._save_history()
            self.emit(kind, {**data, **record_payload("subagent", entry)})

    def mark_subagent_waiting(
        self,
        subagent_id: str,
        label: str,
        waiting: bool,
        tool: str = "",
    ) -> None:
        """子代理请求权限 / 权限已处理：把等待状态写进注册表与历史。"""
        if not subagent_id:
            return
        record = self._subagents.get(subagent_id)
        if record is None:
            from alex.core.subagent_events import new_subagent_record

            record = self._subagents[subagent_id] = new_subagent_record(
                subagent_id, {"label": label or "Subagent"}
            )
        record["waiting"] = bool(waiting)
        record["waiting_tool"] = str(tool or "") if waiting else ""
        self._save_subagent_entry(subagent_id, self._subagent_entry(record))
        self._save_history()

    def _on_subagent_done(self, data: dict[str, Any]) -> None:
        """后台子代理完成回调：入队并在会话空闲时自动开一轮处理结果。

        这和三步式会话事件分开：``subagent_end`` 负责 UI / 历史终态，这里
        额外拿到完整正文（事件里只有 2000 字摘要），用于回注主代理。
        """
        if self._closed or not isinstance(data, dict):
            return
        if float(data.get("finished_at") or 0.0) <= self._subagent_result_cutoff:
            return
        subagent_id = str(data.get("id") or "")
        if subagent_id not in self._subagents:
            return
        self._subagent_results.append(dict(data))
        self._schedule_subagent_result_dispatch()

    def _schedule_subagent_result_dispatch(self) -> None:
        """安排一次空闲检查；已有检查任务时只打一个“结束后再看”标记。"""
        if self._closed or not self._subagent_results:
            return
        task = self._subagent_results_task
        if task is not None and not task.done():
            self._subagent_wake_again = True
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._subagent_wake_again = False
        self._subagent_results_task = loop.create_task(
            self._maybe_run_subagent_results()
        )

    async def _maybe_run_subagent_results(self) -> None:
        """会话真正空闲时，把已完成的后台子代理结果合并成系统轮次。"""
        try:
            if self._closed or not self._subagent_results:
                return
            if self._turn_open() or self._reload_requested or self._reloading:
                return
            if self._goal_state is not None or self._goal_confirming:
                return
            batch = list(self._subagent_results)
            self._subagent_results.clear()
            prompt, shown, payload = self._build_subagent_result_turn(batch)
            self._subagent_dispatch_active = True
            try:
                await self.submit(
                    prompt,
                    display=shown,
                    kind=AUTO_FOLLOWUP,
                    payload=payload,
                    _internal=True,
                    force_snapshot=True,
                )
            except SessionError:
                # 会话刚好被关闭 / 进入别的轮次：放回队首，等下一个空闲点。
                self._subagent_results[:0] = batch
                return
            finally:
                self._subagent_dispatch_active = False
        finally:
            current = asyncio.current_task()
            if self._subagent_results_task is current:
                self._subagent_results_task = None
            if self._subagent_wake_again:
                self._subagent_wake_again = False
                self._schedule_subagent_result_dispatch()

    _SUBAGENT_RESULT_CHARS = 16000

    def _build_subagent_result_turn(
        self, batch: list[dict[str, Any]]
    ) -> tuple[str, str, dict[str, Any]]:
        """把一批子代理结果组织成主代理可读的 prompt 和现有自动轮次载荷。"""
        blocks: list[str] = []
        labels: list[str] = []
        ids: list[str] = []
        for item in batch:
            subagent_id = str(item.get("id") or "")
            label = str(item.get("label") or "Subagent")
            state = str(item.get("state") or "completed")
            ids.append(subagent_id)
            labels.append(label)
            if state == "completed":
                body = str(item.get("result") or "(subagent returned no text)")
            else:
                body = "Error: " + str(item.get("error") or "Subagent failed")
            if len(body) > self._SUBAGENT_RESULT_CHARS:
                transcript = str(item.get("transcript") or "")
                suffix = (
                    f"; full transcript: {transcript}"
                    if transcript
                    else ""
                )
                body = (
                    body[: self._SUBAGENT_RESULT_CHARS]
                    + f"\n…(truncated{suffix})"
                )
            blocks.append(
                f'<subagent-result id="{escape(subagent_id)}" '
                f'label="{escape(label)}" state="{escape(state)}">\n'
                f"{body}\n</subagent-result>"
            )
        if len(batch) == 1:
            summary = f"Background subagent finished: {labels[0]}"
        else:
            shown = ", ".join(labels[:3])
            if len(labels) > 3:
                shown += f", +{len(labels) - 3} more"
            summary = f"{len(batch)} background subagents finished: {shown}"
        prompt = (
            "Background subagent results arrived from the session. "
            "This is system-delivered input, not a user message.\n\n"
            + "\n\n".join(blocks)
            + "\n\nIntegrate these results into the work. Do not poll, sleep, "
            "or dispatch the same subagents again. If other subagents are still "
            "running, continue with non-overlapping work or finish your reply; "
            "their results will arrive the same way."
        )
        payload = {
            "label": "Subagent result" if len(batch) == 1 else "Subagent results",
            "followup": summary,
            "trigger": "Subagent.background",
            "status": f"{len(batch)} completed",
            "prompt": prompt,
            "created_at": now_label(),
            "subagent_ids": ids,
        }
        return prompt, summary, payload

    def _cancel_running_subagents(self) -> None:
        """取消本会话仍在跑的后台子代理，并丢弃尚未回注的完成结果。"""
        from alex.core.subagents import cancel_subagent

        self._subagent_result_cutoff = time.monotonic()
        self._subagent_results.clear()
        for subagent_id, record in list(self._subagents.items()):
            if str(record.get("status") or "") == "running":
                cancel_subagent(subagent_id)

    def _reset_subagent_state(self) -> None:
        """清空会话/撤销/换工作区时，连同后台结果队列一起丢弃。"""
        self._subagents = {}
        self._subagent_results.clear()
        self._subagent_result_cutoff = time.monotonic()

    def _tasks_payload(self) -> dict[str, Any]:
        if self.agent is None:
            return {"visible": False, "summary": ""}
        if self._queue_active:
            # 队列进度改到输入框左上角，顶部不再占用一行
            return {"visible": False, "summary": ""}
        tasks = self.agent.state.tasks_context.tasks
        if not tasks:
            return {"visible": False, "summary": ""}
        done = sum(1 for task in tasks if task.state == "completed")
        # 全部完成且不在队列中时收起置顶栏，避免历史任务长期占位
        if done == len(tasks):
            return {"visible": False, "summary": ""}
        running = next(
            (task.subject for task in tasks if task.state == "in_progress"), ""
        )
        if not self._busy:
            running = ""
        summary = f"Tasks {done}/{len(tasks)}"
        if running:
            summary += f" · running: {running}"
        return {"visible": True, "summary": summary}

    def _queue_delta(self, kind: str, delta: str) -> None:
        """把流式增量攒到 80ms 再发，减少进程间事件数量。"""
        if not delta:
            return
        self._delta_buffer[kind] = self._delta_buffer.get(kind, "") + delta
        if self._delta_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_deltas()
            return
        self._delta_handle = loop.call_later(0.08, self._flush_deltas)

    def _flush_deltas(self) -> None:
        if self._delta_handle is not None:
            self._delta_handle.cancel()
            self._delta_handle = None
        if not self._delta_buffer:
            return
        pending, self._delta_buffer = self._delta_buffer, {}
        for kind, text in pending.items():
            self.emit(kind, {"delta": text})

    def _turn_open(self) -> bool:
        """会话是否已被某一轮占住：回复中、收尾中，或队列 / 目标还在等确认。

        单看 ``_busy`` 不够：``submit`` 在检查通过之后才创建 ``_reply_task``，
        这中间若再进来一条请求，attr 还在但 ``_busy`` 仍是 False。
        """
        if (
            self._finishing
            or self._busy
            or self._queue_active
            or self._reloading
            or self._subagent_dispatch_active
        ):
            return True
        if self._goal_confirming:
            return True
        task = self._reply_task
        return task is not None and not task.done()

    async def submit(
        self,
        text: str,
        images: list[str] | None = None,
        *,
        display: str | None = None,
        kind: str = USER,
        payload: dict[str, Any] | None = None,
        _internal: bool = False,
        force_snapshot: bool = False,
    ) -> int:
        """发起一轮回复，返回 exchange_id。

        ``kind=AUTO_FOLLOWUP`` 用于会话自己发起的验证轮：它同样占据一轮
        对话，但历史里单独记录结构化来源，界面不会把它伪装成用户气泡。
        """
        if kind not in (USER, AUTO_FOLLOWUP):
            raise ValueError(f"unsupported exchange kind: {kind}")
        await self._wait_ready(timeout=30)
        if self.agent is None:
            raise SessionError("not_ready", "session is not ready")
        if self._turn_open() and not (
            _internal and self._subagent_dispatch_active
        ):
            raise SessionError("busy", "a reply is already running")
        if self._revert is not None:
            self.commit_revert()

        self._progress("")
        paths = [Path(item) for item in (images or [])]
        shown = display or display_text(text, paths)
        history_start = len(self.history)
        self._exchange_seq += 1
        exchange_id = self._exchange_seq
        if kind == AUTO_FOLLOWUP:
            data = dict(payload or {})
            data.setdefault("display", shown)
            self.history.append(
                (AUTO_FOLLOWUP, json.dumps(data, ensure_ascii=False))
            )
            event = {
                "exchange_id": exchange_id,
                "text": shown,
                "kind": AUTO_FOLLOWUP,
                "payload": data,
            }
        else:
            self.history.append((USER, shown))
            event = {"exchange_id": exchange_id, "text": shown}
        self._save_history()
        self.emit("exchange_start", event)
        self._reply_task = asyncio.create_task(
            self._reply(
                text,
                history_start,
                exchange_id,
                paths,
                force_snapshot=force_snapshot,
            )
        )
        # 让这一轮先跑起来：否则紧接着的 stop 会取消一个还没执行的任务，
        # 收尾（写历史、记检查点）根本没机会跑，这条消息就没有可回滚的检查点。
        await asyncio.sleep(0)
        return exchange_id

    async def _wait_ready(self, timeout: float = 180.0) -> None:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except asyncio.TimeoutError:  # 等就绪超时后照常继续，后续步骤各自报错
            pass

    def _build_models(self):
        """主模型 + 子代理模型。

        子代理模型没单独配（或配置跟主模型一样）时返回 ``None``，由
        ``build_agent`` 让子代理直接复用主模型实例。
        """
        from alex.core.agent import build_model

        model = build_model(on_retry=self._on_model_retry)
        cfg = CONFIG.get("subagent_model")
        if not isinstance(cfg, dict) or not cfg or cfg == CONFIG["model"]:
            return model, None
        return model, build_model(on_retry=self._on_model_retry, cfg=cfg)

    async def _rebuild_agent(self) -> None:
        # 重建会换掉 model/backend/gate，旧后台子代理不该拿旧 runtime 继续跑，
        # 也不该把结果回注到新装配的上下文里。
        self._cancel_running_subagents()
        # 先把旧统计任务停干净再换 agent：旧采样既不能继续跑，也不能在
        # finally 里复活。成功、失败、取消都由 finally 恢复暂停闸。
        await self._stop_meta_refresh()
        try:
            # 组件全部组装成功后再一次性接上：失败/取消时 _model、_backend
            # 与 agent 必须一起保持不变，不能出现模块已换、agent 还是旧的
            model, backend, agent, toolkit = await self._assemble_agent()
            # 都装配成功才接上：上面任何一步失败/取消，_model、_backend 与
            # agent 都保持原样，不会出现模块已换、agent 还是旧的
            self._model = model
            self._backend = backend
            self.agent = agent
            self.toolkit = toolkit
            self._stats_epoch += 1
        finally:
            self._resume_meta_refresh()

    async def rebuild_agent(self) -> dict[str, Any]:
        """按最新配置重建 agent（技能/规则开关），不重启 MCP。"""
        if self._turn_open():
            raise SessionError("busy", "a reply is still running")
        # 与 switch_model 同一条规则：配置先读成候选、运行时组件装配成功
        # 才算数；失败就把内存配置（连同磁盘基线）一起退回，运行中的 agent
        # 和界面看到的模型名不会和配置文件指向两个版本
        snapshot = config_snapshot()
        reload_config()
        # 读盘会把本工作区的模型选择冲掉，重建前再套一次
        apply_workspace_model()
        # 工作区设置同样会被读盘冲掉：漏了这一句，``/reload`` 之后权限姿态
        # 会悄悄退回全局默认，比“改不生效”更难查
        apply_workspace_settings()
        try:
            await self._rebuild_agent()
            await self._update_meta()
        except BaseException:
            # 重建失败/取消时旧任务已在 _rebuild_agent 里停掉，重新开放
            # 统计闸并让当前仍存活的 agent 重新采样一次。
            restore_config(snapshot)
            self._refresh_meta_soon()
            raise
        return {"model": CONFIG["model"]["name"]}

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy:
            self._phase = "running"
        elif self._phase == "running":
            self._phase = "idle"
        self._emit_status()

    def _set_activity(self, text: str) -> None:
        if text == self._activity:
            return
        self._activity = text
        self._emit_status()

    def _on_model_retry(
        self, attempt: int, attempts: int, delay: float, reason: str
    ) -> None:
        """模型调用重试时把等待时间显示到状态栏，别让用户以为卡死了。"""
        self._set_activity(
            f"Retrying {attempt}/{attempts} in {delay:.0f}s · {reason}"
        )

    def _on_continue_requested(
        self, mode: str, used: int, limit: int, pending: list[str]
    ) -> None:
        """压缩后模型想收尾：补一句继续提示，状态栏说明原因。"""
        if mode == "tasks":
            names = ", ".join(pending[:3])
            if len(pending) > 3:
                names += f" (+{len(pending) - 3} more)"
            self._set_activity(f"Continuing {used}/{limit} · {names}")
        else:
            self._set_activity("Continuing after compaction")

    def _emit_status(self) -> None:
        payload = {
            "busy": self._busy,
            "activity": self._activity,
            "phase": self._phase,
            "stopping": self._stopping,
        }
        if payload == self._last_status:
            return
        self._last_status = payload
        self.emit("status", payload)

    def _refresh_tasks(self) -> None:
        self.emit("tasks", self._tasks_payload())

    def _warn_snapshot_failure(
        self, store: object, reason: str | None = None
    ) -> None:
        """快照失败时把具体原因提示给用户，同一原因不重复刷屏。"""
        raw = reason or getattr(store, "last_error", None)
        reason = str(raw).strip() if raw else "could not snapshot the workspace"
        if reason == self._last_snapshot_error:
            return
        self._last_snapshot_error = reason
        self._notice(
            f"Checkpoint failed: {reason}",
            title="Checkpoint failed",
            severity="warning",
            timeout=8,
        )

    def _notice(
        self,
        message: str,
        *,
        title: str | None = None,
        severity: str = "information",
        timeout: float = 4,
    ) -> None:
        self.emit(
            "notice",
            {
                "message": message,
                "title": title or "",
                "severity": severity,
                "timeout": timeout,
            },
        )



