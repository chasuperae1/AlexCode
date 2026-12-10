"""Session 事件分发主体：快照、确认、流式收尾；路由与历史已拆出。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from rich.text import Text

from alex.config import reload_config
from alex.daemon.client import DaemonClient, LinkError
from alex.screens.ask_choice import AskChoice
from alex.screens.confirm import DENY
from alex.sound import chime
from alex.ui.constants import PROMPT_PLACEHOLDER
from alex.ui.activity import SHELL_TOOLS
from alex.ui.chat_blocks import permission_class as _permission_card_class
from alex.ui.panels import ChatLog, CompactionStatus
from alex.ui.widgets import (
    PermissionDiffCard,
    PromptInput,
    ShellPermissionCard,
    TakeoverCard,
)

from alex.ui.app_event_router import EventRouterMixin
from alex.ui.app_history import HistoryMixin


def permission_card_class(tool_name: str):
    """shell 类工具用独立的命令卡；文件类工具仍走 diff 卡。"""
    return _permission_card_class(tool_name)


class EventsMixin(EventRouterMixin, HistoryMixin):
    """事件分发入口：路由、快照、确认与历史回放通过组合提供。"""


    def _apply_snapshot(self, data: dict) -> None:
        # 快照整体替换 history：窗口下标失效，回到最新。
        # 续连快照例外：历史由 resync 补发，本地窗口（含翻页位置）保持不动。
        if not data.get("resume"):
            self._window_start = None
            self._window_end = None
        for item in data.get("boot", []) or []:
            stage = str(item.get("stage", ""))
            entry = self._boot.get(stage)
            if entry is None:
                entry = {
                    "label": str(item.get("label", stage)),
                    "status": "idle",
                    "detail": "",
                }
                self._boot[stage] = entry
            entry["status"] = str(item.get("status", "idle"))
            entry["detail"] = str(item.get("detail", ""))
        phase = str(data.get("phase", ""))
        # 遮罩只服务于初始化；其余状态（运行中重连等）直接进入界面
        if phase == "initializing":
            self._refresh_loading()
        else:
            self._hide_loading()
        self.view.apply_snapshot(data)
        self._load_subagents(data.get("subagents"))
        pending_ask = data.get("pending_ask")
        if not pending_ask:
            # 另一窗口已作答或请求已取消：快照重建前先丢掉本地旧问题
            self._ask_payload = None
        self._meta_base = str(data.get("meta", "") or "")
        ws = data.get("workspace")
        if ws:
            self._workspace = str(ws)
            reload_config()
        queue = data.get("queue") or {}
        self._set_queue_confirming(
            bool(queue.get("confirming")),
            int(queue.get("total", 0) or 0),
        )
        self._verifier_mode = False
        self._live_tool_data.clear()
        self._goal_phase = str(data.get("goal_phase", "") or "")
        goal_confirmation = data.get("goal_confirmation") or {}
        self._goal_confirming = bool(goal_confirmation.get("active"))
        self._goal_editing = False
        progress = data.get("progress")
        if isinstance(progress, dict):
            self._set_progress(progress)
        self._render_history()
        self._refresh_meta_line()
        self._refresh_tasks_ui(data.get("tasks") or {})
        self._set_busy(bool(data.get("busy")))
        if not bool(data.get("busy")):
            self._live_runs.clear()
            self._refresh_task_status()
        self._set_activity(str(data.get("activity", "") or ""))
        self._refresh_task_status()
        self.query_one("#prompt", PromptInput).disabled = phase not in {
            "idle",
            "failed",
        } and not self._goal_confirming
        if self._goal_confirming:
            self.query_one("#prompt", PromptInput).disabled = True
            self.query_one("#prompt", PromptInput).placeholder = (
                "Waiting for goal confirmation…"
            )
        if phase == "idle" and self._settings_cache is None:
            self.run_worker(self._prefetch_settings(), exclusive=False)
        if phase != "initializing" and self.view.stream_text:
            self._begin_stream()
            self._stream_dirty = True
        pending = data.get("pending_confirm")
        if pending:
            self.run_worker(
                self._ask_confirm(pending), exclusive=True, group="permission"
            )
        pending_ask = data.get("pending_ask")
        if pending_ask:
            self._show_ask(pending_ask)
        elif self._ask_payload:
            # 另一窗口已作答或请求已取消：不要在本窗口重建时复活旧问题
            self._ask_payload = None
        pending_takeover = data.get("pending_takeover")
        if pending_takeover:
            self._show_takeover(pending_takeover, self._active_tab())
        elif "pending_takeover" in data and getattr(self, "_takeover_pending", False):
            # Another window finished it, or the request disappeared while
            # this tab was disconnected: do not leave a stale takeover card.
            # 只有快照明确带着这个字段（且为空）才算权威口径；字段缺失说明
            # 这份回包根本没读到接管状态，不能拿它收口。
            self._settle_takeover(
                self._takeover_owner, self._takeover_request_id, "cancelled"
            )

    def _set_permission_lock(self, active: bool) -> None:
        """权限未决时锁住输入；选择后恢复，但仍受 busy / goal / queue 约束。"""
        self._permission_pending = active
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except Exception:
            return
        if active:
            prompt.disabled = True
            prompt.placeholder = "Waiting for permission…"
            return
        if self._goal_confirming or self._queue_confirming:
            return
        prompt.disabled = False
        prompt.placeholder = PROMPT_PLACEHOLDER
        prompt.focus()

    def _set_takeover_lock(self, active: bool) -> None:
        """接管未决时锁住输入，避免用户在等待期间再发一轮。"""
        self._takeover_pending = active
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except Exception:
            return
        if active:
            prompt.disabled = True
            prompt.placeholder = "Waiting for takeover…"
            return
        if self._permission_pending or self._goal_confirming or self._queue_confirming:
            return
        prompt.disabled = False
        prompt.placeholder = PROMPT_PLACEHOLDER
        prompt.focus()

    # ------------------------------------------------------------ 接管：状态机
    _TAKEOVER_RANK = {"waiting": 0, "active": 1, "checking": 2}
    _TAKEOVER_SETTLED = {"completed": "done", "cancelled": "stop", "timeout": "stop"}

    def _takeover_state_for(self, request_id: str, fallback: str = "waiting") -> str:
        state = self._takeover_states.get(request_id, fallback)
        # 终态也要如实返回：不然已经收口的卡会被当成 waiting 再放行动作
        if state in self._TAKEOVER_RANK or state in {"done", "stop"}:
            return state
        return "waiting"

    def _takeover_advance(self, request_id: str, state: str) -> str:
        """Only move forward: a late ``waiting`` event must not undo ``active``."""
        # 任何后续状态事件（哪怕状态没变）都比在途回查新：让旧观测作废，
        # 否则那一次回查的迟到结论会把刚到的状态盖回去。
        self._drop_takeover_query(request_id)
        if state not in self._TAKEOVER_RANK:
            return self._takeover_state_for(request_id)
        current = self._takeover_states.get(request_id)
        if current is None or self._TAKEOVER_RANK[state] >= self._TAKEOVER_RANK[current]:
            self._takeover_states[request_id] = state
            return state
        return current

    # -------------------------------------------------------- 接管：在途回查
    def _takeover_query_key(self, tab, request_id: str) -> tuple[int, str]:
        return (id(tab), str(request_id))

    def _drop_takeover_query(self, request_id: str, tab=None) -> None:
        """作废在途回查：新状态、新动作、新投影、真终态都算“已经有更新的说法”。"""
        request_id = str(request_id or "")
        if not request_id:
            return
        if tab is not None:
            self._takeover_queries.pop(self._takeover_query_key(tab, request_id), None)
            return
        for key in [item for item in self._takeover_queries if item[1] == request_id]:
            self._takeover_queries.pop(key, None)

    def _takeover_query_still_live(self, tab, request_id: str, token: object) -> bool:
        return self._takeover_queries.get(
            self._takeover_query_key(tab, request_id)
        ) is token

    def _takeover_source_still_valid(self, tab, request_id: str, link) -> bool:
        """回包落地前复查：标签还在、请求还是它的当前请求、连接没被换掉。"""
        if self._exiting or tab is None:
            return False
        if getattr(tab, "closing", False) or tab not in self._tabs:
            return False
        if link is not None and getattr(tab, "link", None) is not link:
            return False
        current = getattr(tab, "takeover", None)
        if isinstance(current, dict):
            owner = str(current.get("request_id") or "")
            if owner and owner != str(request_id):
                # 这个标签已经换成别的接管请求：旧请求的回查没有发言权了
                return False
        return True

    def _takeover_unknown(self, tab, request_id: str, notice: str = "") -> None:
        """不可观测：登记与输入锁都保留，只说清“命令没有重试，等同步”。

        不能把这种情况收口成 cancelled：动作可能已经在会话里生效，写死一个
        终态既会让卡再也点不动，也会把输入锁一起放开。
        """
        if request_id != self._takeover_request_id or not self._takeover_owner_is_active():
            # 后台标签：只保留登记，不动当前标签的卡、锁、提示和焦点
            return
        self._set_takeover_lock(True)
        self._set_activity("Waiting for takeover…")
        self.notify(
            notice
            or "Takeover result unknown: waiting for the session to sync. "
            "The command was not retried.",
            title="Takeover",
            severity="warning",
            timeout=6,
        )

    def _takeover_snapshot_verdict(self, data, request_id: str) -> tuple[str, str]:
        """把一次快照读成三种结论：同请求 / 权威地说没有 / 不可观测。"""
        if not isinstance(data, dict) or "pending_takeover" not in data:
            return "unobservable", ""
        pending = data.get("pending_takeover")
        if pending is None:
            return "gone", ""
        if not isinstance(pending, dict):
            return "unobservable", ""
        owner = pending.get("request_id")
        state = str(pending.get("state") or "")
        if not isinstance(owner, str) or not owner:
            return "unobservable", ""
        if state not in self._TAKEOVER_RANK:
            return "unobservable", ""
        if owner != str(request_id):
            # 结构合法的另一条待处理请求：这一条确实不在待处理里了
            return "gone", ""
        return "same", state

    def _apply_takeover_state(self, tab, request_id: str, state: str) -> None:
        """快照说了算：连乐观的 stop/completing 也能被回退成会话里的真状态。"""
        self._takeover_states[request_id] = state
        if isinstance(getattr(tab, "takeover", None), dict) and str(
            tab.takeover.get("request_id") or ""
        ) == str(request_id):
            tab.takeover["state"] = state
        if request_id != self._takeover_request_id or not self._takeover_owner_is_active():
            return
        if self._takeover_payload is not None:
            self._takeover_payload["state"] = state
        card = getattr(self, "_takeover_card", None)
        if card is not None:
            card.set_state(state)
            if state in {"waiting", "active"}:
                card.focus()
        self._set_takeover_lock(True)

    def _takeover_owner_is_active(self) -> bool:
        owner = self._takeover_owner
        return owner is not None and owner is self._active_tab()

    def _attach_takeover_card(self) -> None:
        """Mount a takeover card from the current payload (snapshot / rebuild)."""
        payload = dict(getattr(self, "_takeover_payload", None) or {})
        if not payload or not payload.get("request_id"):
            return
        if not self._takeover_owner_is_active():
            # The card belongs to another session: never paint it here.
            return
        request_id = str(payload["request_id"])
        try:
            chat = self._chat_ref or self.query_one("#chat", ChatLog)
        except Exception:
            return
        self._chat_ref = chat
        old = getattr(self, "_takeover_card", None)
        if old is not None and old.parent is not None:
            old.remove()
        card = TakeoverCard(
            payload,
            self.current_theme,
            lambda action: self._handle_takeover_action(request_id, action),
        )
        self._takeover_card = card
        self._takeover_card_id = request_id
        self._takeover_request_id = request_id
        chat.add_widget(card)
        state = self._takeover_state_for(request_id)
        card.set_state(state)
        if state != "stop":
            card.focus()

    def _show_takeover(self, payload: dict, tab=None) -> None:
        """Render the takeover request once; reconnect snapshots reuse the card."""
        request_id = str(payload.get("request_id") or "")
        if not request_id:
            return
        # 新投影取代旧观测：还在途的回查不许把这张卡改回旧状态
        self._drop_takeover_query(request_id)
        tab = tab if tab is not None else self._active_tab()
        if tab is None:
            return
        if request_id in self._takeover_ended:
            # Already settled elsewhere: only a terminal card may appear, never
            # a live one (that would be a revive).
            self._show_settled_takeover(payload, tab)
            return
        if tab is not self._active_tab():
            # Background session: remember it so the badge and the card come
            # back on switch, but do not touch the visible chat.
            if getattr(tab, "takeover", None) is None:
                tab.takeover = dict(
                    payload,
                    state=self._takeover_state_for(
                        request_id, str(payload.get("state") or "waiting")
                    ),
                )
            return
        self._takeover_owner = tab
        self._takeover_request_id = request_id
        self._takeover_payload = dict(payload)
        self._takeover_payload["state"] = self._takeover_state_for(
            request_id, str(payload.get("state") or "waiting")
        )
        tab.takeover = dict(self._takeover_payload)
        self._set_takeover_lock(True)
        self._set_activity("Waiting for takeover…")
        card = getattr(self, "_takeover_card", None)
        if (
            request_id == getattr(self, "_takeover_card_id", "")
            and card is not None
            and card.parent is not None
        ):
            card.set_state(self._takeover_payload["state"])
            return
        self._ensure_latest_window()
        self._attach_takeover_card()

    def _show_settled_takeover(self, payload: dict, tab) -> None:
        """A request that ended before its card mounted: show the outcome once."""
        request_id = str(payload.get("request_id") or "")
        if tab is not self._active_tab() or request_id in self._takeover_shown:
            return
        self._takeover_shown.add(request_id)
        try:
            chat = self._chat_ref or self.query_one("#chat", ChatLog)
        except Exception:
            return
        card = TakeoverCard(
            dict(payload, state="waiting"), self.current_theme, lambda action: None
        )
        chat.add_widget(card)
        card.set_state(self._TAKEOVER_SETTLED.get(self._takeover_final.get(request_id, ""), "stop"))
        self._restore_prompt_focus()

    def _handle_takeover_action(self, request_id: str, action: str) -> None:
        if request_id != self._takeover_request_id:
            return
        owner = self._takeover_owner
        if owner is None or owner is not self._active_tab():
            # Stale card in a session that no longer owns the request.
            return
        # 读者又点了一下：这次动作比任何在途回查都新，旧回查不许再改状态
        self._drop_takeover_query(request_id)
        card = getattr(self, "_takeover_card", None)
        state = self._takeover_state_for(request_id)
        if action == "start":
            if state != "waiting":
                return
            state = "active"
        elif action == "complete":
            if state != "active":
                # Finishing without starting is not allowed; the button is
                # only drawn in the active state anyway.
                return
            state = "checking"
        elif action == "cancel":
            if state not in {"waiting", "active"}:
                return
            state = "stop"
        else:
            return
        self._takeover_states[request_id] = state
        if self._takeover_payload is not None:
            self._takeover_payload["state"] = state
        owner.takeover = dict(self._takeover_payload or {})
        if card is not None:
            card.set_state(state)
        self._queue_takeover(owner, request_id, action)

    # ------------------------------------------------------------ 接管：RPC
    def _queue_takeover(self, tab, request_id: str, action: str) -> None:
        """Serialize one tab's actions so request → start → complete keep order.

        队列按标签分开：A 里卡住的在途请求只能拖住 A 自己的动作，不能把 B 的
        接管按钮一起堵死。
        """
        key = id(tab)
        self._takeover_outbox.setdefault(key, []).append((tab, request_id, action))
        if key in self._takeover_flushing:
            return
        self._takeover_flushing.add(key)
        self.run_worker(
            self._flush_takeover(key), exclusive=False, group="takeover-rpc"
        )

    async def _flush_takeover(self, key: int) -> None:
        try:
            queue = self._takeover_outbox.get(key) or []
            while queue:
                tab, request_id, action = queue.pop(0)
                await self._send_takeover(tab, request_id, action)
        finally:
            self._takeover_flushing.discard(key)
            if not self._takeover_outbox.get(key):
                self._takeover_outbox.pop(key, None)

    async def _send_takeover(self, tab, request_id: str, action: str) -> None:
        """Send to the session that asked, never to whichever tab is on screen.

        连接在出发的这一刻定下来：失败后只许拿这条连接去回查，标签后来换了
        连接也不跟过去——新连接上没有这条动作的任何线索，问它只会得到
        “没有待处理请求”，把还在等结果的请求误收成终态。
        """
        link = getattr(tab, "link", None)
        if link is None:
            await self._refresh_takeover(tab, request_id, link=None)
            return
        try:
            await link.rpc("takeover", request_id=request_id, action=action)
        except LinkError as exc:
            if exc.code == "stale_takeover":
                # Already settled: read the truth back, never resend the action.
                await self._refresh_takeover(tab, request_id, link=link)
                return
            if exc.unknown or exc.code in {"link_error", "result_unknown"}:
                await self._refresh_takeover(tab, request_id, link=link)
                return
            self.notify(
                f"Takeover command failed: {exc}",
                severity="error",
                timeout=5,
            )
            await self._refresh_takeover(tab, request_id, link=link)
        except Exception as exc:
            self.notify(
                f"Takeover command failed: {exc}",
                severity="error",
                timeout=5,
            )
            await self._refresh_takeover(tab, request_id, link=link)

    async def _refresh_takeover(
        self, tab, request_id: str, link=None, notice: str = ""
    ) -> None:
        """Result unknown: ask the original session once, do not replay the action.

        三种结局必须分开：同一条请求还在（照它改状态）、权威地说这条请求已经
        不在待处理里（收口）、以及根本读不到（保留登记和锁继续等）。只有
        中间那种能收口——另外两种收口都会把可能已经生效的动作用错终态盖掉。
        """
        request_id = str(request_id or "")
        if not request_id:
            return
        source = link if link is not None else getattr(tab, "link", None)
        token = object()
        self._takeover_queries[self._takeover_query_key(tab, request_id)] = token
        data = None
        failed = source is None
        if not failed:
            try:
                data = await source.rpc("snapshot")
            except LinkError:
                failed = True
            except Exception:
                failed = True
        try:
            if not self._takeover_query_still_live(tab, request_id, token):
                # 期间到了更新的状态事件/新动作/新投影/真终态：迟到回包不得复活
                return
            if not self._takeover_source_still_valid(tab, request_id, source):
                return
            if not failed and int(getattr(source, "_pending_ui", 0) or 0) > 0:
                # 原连接还有已收下、等着下一帧派发的事件：先让它们落地再说
                self._takeover_unknown(tab, request_id, notice)
                return
            if failed:
                self._takeover_unknown(tab, request_id, notice)
                return
            verdict, state = self._takeover_snapshot_verdict(data, request_id)
            if verdict == "unobservable":
                self._takeover_unknown(tab, request_id, notice)
                return
            if verdict == "gone":
                self._settle_takeover(tab, request_id, "cancelled")
                return
            self._apply_takeover_state(tab, request_id, state)
        finally:
            if self._takeover_queries.get(
                self._takeover_query_key(tab, request_id)
            ) is token:
                self._takeover_queries.pop(
                    self._takeover_query_key(tab, request_id), None
                )

    def _settle_takeover(
        self, tab, request_id: str, status: str, reason: str = ""
    ) -> None:
        """One request gets exactly one terminal state; later ones are no-ops."""
        if not request_id or request_id in self._takeover_ended:
            return
        # 真终态是最终说法：在途回查一律作废，迟到结论不能再改状态
        self._drop_takeover_query(request_id)
        self._takeover_ended.append(request_id)
        del self._takeover_ended[:-20]
        self._takeover_final[request_id] = status
        while len(self._takeover_final) > 20:
            self._takeover_final.pop(next(iter(self._takeover_final)))
        self._takeover_states.pop(request_id, None)
        if tab is not None and isinstance(getattr(tab, "takeover", None), dict):
            if str(tab.takeover.get("request_id") or "") == request_id:
                tab.takeover = None
        if request_id != self._takeover_request_id:
            return
        card = getattr(self, "_takeover_card", None)
        if card is not None:
            card.set_state(self._TAKEOVER_SETTLED.get(status, "stop"))
            # 这张卡已经在这个窗口亮过终态：重连快照不要再补一张
            self._takeover_shown.add(request_id)
        self._takeover_card = None
        self._takeover_card_id = ""
        self._takeover_payload = None
        self._takeover_request_id = ""
        self._takeover_owner = None
        self._set_takeover_lock(False)
        self._set_activity("")

    def _attach_permission_card(self) -> None:
        """按当前主题重建卡片（主题切换后文字颜色也要跟着变）。"""
        payload = getattr(self, "_permission_payload", None)
        future = getattr(self, "_confirm_future", None)
        if not payload or future is None or future.done():
            return
        card_class = permission_card_class(str(payload.get("tool") or ""))
        card = card_class(
            payload,
            self.current_theme,
            lambda value: (
                future.set_result(value) if not future.done() else None
            ),
        )
        self._permission_card = card
        try:
            chat = self._chat_ref or self.query_one("#chat", ChatLog)
        except Exception:
            return
        chat.add_widget(card)
        self._place_concise_summary(before=card)
        card.focus()

    async def _ask_confirm(self, payload: dict) -> None:
        """把权限请求变成聊天流里的内联卡：shell 用命令卡，文件用 diff 卡。"""
        request_id = str(payload.get("request_id", ""))
        if (
            request_id
            and request_id == self._confirm_request_id
            and self._permission_card is not None
        ):
            # 历史重建会重挂卡片；同一次请求不重复建卡
            return
        self._ensure_latest_window()
        self._permission_payload = dict(payload)
        # 需要点 accept 时提醒一次；同一请求重建卡片不重复响（上面已挡掉）
        chime("permission")
        choice = None
        future = asyncio.get_running_loop().create_future()
        card_class = permission_card_class(str(payload.get("tool") or ""))
        card = card_class(
            payload,
            self.current_theme,
            lambda value: (
                future.set_result(value) if not future.done() else None
            ),
        )
        self._permission_card = card
        self._confirm_screen = None
        self._confirm_request_id = request_id
        self._confirm_future = future
        self._confirm_resolved = False
        self._set_permission_lock(True)
        self._set_activity("Waiting for approval…")
        if self._concise and self._concise_card_widget() is None:
            # 重启后直接恢复未决权限时 history 里还没有本轮摘要，先补一张，
            # 保证“摘要在上、权限卡在下”，而不是只剩一张孤零零的权限卡。
            summary = self._ensure_concise_summary()
            if summary is not None:
                summary.step(f"calling {str(payload.get('tool') or 'tool')}")
        try:
            chat = self._chat_ref or self.query_one("#chat", ChatLog)
            self._chat_ref = chat
            chat.add_widget(card)
            card.focus()
            if self._concise:
                summary = self._concise_card_widget()
                if summary is not None and str(payload.get("tool") or "") in SHELL_TOOLS:
                    tool = str(payload.get("tool") or "")
                    summary.ensure_shell(tool)
                    summary.wait_shell(tool)
            choice = await future
        except asyncio.CancelledError:
            raise
        except Exception:
            choice = DENY
            card.set_state("denied")
        finally:
            if self._confirm_request_id == request_id:
                self._confirm_request_id = ""
                self._confirm_future = None
            self._confirm_screen = None
            self._set_activity("")
            self._set_permission_lock(False)
            tool = str(payload.get("tool") or "")
            if self._concise:
                summary = self._concise_card_widget()
                if summary is not None and tool in SHELL_TOOLS:
                    if choice == DENY:
                        summary.deny_shell(tool)
                    elif choice is not None:
                        summary.allow_shell(tool)
                if choice == DENY:
                    card.set_state("denied")
                card.remove()
                self._permission_card = None
                self._permission_payload = None
            elif choice == DENY:
                card.set_state("denied")
                self._permission_card = None
                self._permission_payload = None
        if self._confirm_resolved or self.link is None:
            # 另一个窗口已经回应了这个请求
            return
        try:
            await self._rpc(
                "confirm", request_id=request_id, choice=choice or DENY
            )
        except (LinkError, Exception) as exc:
            card.set_state("failed")
            card._payload["fail_text"] = f"Permission reply failed: {exc}"
            self._permission_card = None
            self.notify(
                f"Permission reply failed: {exc}",
                severity="error",
                timeout=5,
            )

    def _show_ask(self, payload: dict) -> None:
        """把会话里的待答问题挂到对话流末尾。"""
        request_id = str(payload.get("request_id", ""))
        if not request_id:
            return
        if self._ask_request_id == request_id and self._ask_widget is not None:
            return
        self._ensure_latest_window()
        if self._ask_widget is not None:
            self._ask_widget.mark_answer("Cancelled", skipped=True)
        self._ask_payload = dict(payload)
        # 需要你答题时也提醒一次（上面已挡掉同一次请求的重挂）
        chime("ask")
        self._ensure_concise_summary()
        widget = AskChoice(payload, self._answer_ask)
        self._ask_widget = widget
        self._ask_request_id = request_id
        chat = self._chat_ref or self.query_one("#chat", ChatLog)
        self._chat_ref = chat
        chat.add_widget(widget)
        self._place_concise_summary(before=widget)
        self._set_activity("Waiting for your answer…")
        # 未答问题不能抢占主输入框：用户可能正想继续输入新问题。
        # 答题选项仍可点击；键盘焦点默认留在底部 Message 框。
        self._restore_prompt_focus()

    def _answer_ask(
        self,
        request_id: str,
        choices: list[str],
        other: str,
        skipped: bool,
    ) -> None:
        images: list[Path] = []
        for token, path in self._ask_pasted_images.items():
            if token in other:
                images.append(path)
                other = other.replace(token, "")
        # 答题卡只有一个自定义输入框：答完就把它的图片映射清掉
        self._ask_pasted_images.clear()
        other = " ".join(other.split())
        self.run_worker(
            self._answer_ask_rpc(request_id, choices, other, skipped, images),
            exclusive=False,
        )

    async def _answer_ask_rpc(
        self,
        request_id: str,
        choices: list[str],
        other: str,
        skipped: bool,
        images: list[Path] | None = None,
    ) -> None:
        try:
            await self._rpc(
                "answer_ask",
                request_id=request_id,
                choices=choices,
                other=other,
                skipped=skipped,
                images=[str(item) for item in (images or [])],
            )
        except Exception as exc:
            self.notify(f"Answer failed: {exc}", severity="warning", timeout=4)
            if (
                self._ask_widget is not None
                and self._ask_request_id == request_id
            ):
                self._ask_widget.reset_submission()

    def _resolve_ask(self, data: dict) -> None:
        """问题已作答（本窗口或另一窗口），收起为一行。"""
        request_id = str(data.get("request_id", ""))
        if (
            self._ask_request_id
            and request_id
            and request_id != self._ask_request_id
        ):
            return
        summary = str(data.get("summary", "") or "Skipped")
        skipped = bool(data.get("skipped"))
        widget = self._ask_widget
        if widget is not None:
            widget.mark_answer(summary, skipped)
        else:
            self._append_block("ask", summary)
        self._ask_widget = None
        self._ask_request_id = ""
        self._ask_payload = None
        self._seal_stream()
        self._restore_prompt_focus()

    def _seal_stream(self) -> None:
        """作答后封口正文块与思考组，后续内容另起新块排在答案之后。"""
        # 正文统一走 _close_stream_block：这段文字会同时落进 history，
        # 否则重建后只剩答案、答案之前的正文凭空消失。
        self._close_stream_block()
        thinking = self.view.end_thinking()
        self._finish_thinking(thinking)
        self._thinking_box = None
        self._thinking_static = None
        self._thinking_started = 0.0

    def _restore_prompt_focus(self) -> None:
        try:
            self.query_one("#prompt", PromptInput).focus()
        except Exception:  # 输入框未挂载时无需聚焦
            pass

    def _show_compacting(self, active: bool) -> None:
        """上下文压缩进行中：聊天区末尾挂一行临时提示。"""
        if active:
            if self._compacting_line is not None:
                return
            try:
                chat = self._chat_ref or self.query_one("#chat", ChatLog)
            except Exception:
                return
            self._chat_ref = chat
            self._compacting_line = CompactionStatus()
            chat.add_widget(self._compacting_line)
        else:
            line, self._compacting_line = self._compacting_line, None
            if line is not None:
                line.remove()

    def _finish_reply(self, data: dict) -> None:
        self._verifier_mode = False
        self._goal_phase = ""
        if self._ask_widget is not None:
            self._ask_widget.mark_answer("Cancelled", skipped=True)
            self._ask_widget = None
            self._ask_request_id = ""
            self._ask_payload = None
        self._show_compacting(False)
        segment = self.view.stream_text[self._stream_offset:]
        streamed = self._turn_text_streamed
        self.view.stream_text = ""
        self._turn_text_streamed = False
        text = str(data.get("text", "") or "")
        if text:
            display = segment if segment else (text if not streamed else "")
            if display:
                if self._stream_md is None:
                    self._begin_stream()
                if self._stream_md is not None:
                    self._render_stream_segment(display)
        self._stream_md = None
        self._stream_offset = 0
        self._stream_frozen = []
        self._stream_frozen_upto = 0
        if self._thinking_box is not None:
            self._finish_thinking(self.view.thinking.strip())
        self.view.thinking = ""
        self._thinking_box = None
        self._thinking_static = None
        self._thinking_started = 0.0
        self._tool_rows.clear()
        self._live_runs.clear()
        self._refresh_task_status()
        self._set_activity("")
        duration = float(data.get("duration", 0.0))
        if self._concise:
            self._finish_concise_summary(duration)
        else:
            # 回答下方补一行耗时/用量；历史里同一条记录会在重建时还原它
            self._append_turn_stats(
                duration,
                int(data.get("input_tokens", 0) or 0),
                int(data.get("output_tokens", 0) or 0),
                int(data.get("cache_tokens", 0) or 0),
                bool(data.get("compacted")),
            )
        # 本轮真正停下来才响：用户自己按停止的不提醒，队列里还有任务也不提醒
        if not data.get("interrupted") and not self._queue_pending:
            chime("reply_end")
        self._maybe_trim_window()

    async def on_unmount(self) -> None:
        # 先立退出旗：还在建连的那一路握手回来会把新连接就地关掉，
        # 不会在退出过程中又挂回一个标签
        self._exiting = True
        # 在途回查一并作废：应用都要退了，迟到的回包不许再改卡和锁
        self._takeover_queries.clear()
        tabs = list(getattr(self, "_tabs", []))
        for tab in tabs:
            tab.closing = True
        # 每个标签各连着一个 daemon：退出时全部关掉，没在干活的 daemon
        # 会在宽限期后自己退出，正在跑的会继续跑完
        for tab in tabs:
            link = getattr(tab, "link", None)
            tab.link = None
            if isinstance(link, DaemonClient):
                try:
                    await link.close()
                except Exception:
                    pass
        if isinstance(self.link, DaemonClient):
            try:
                await self.link.close()
            except Exception:
                pass
        self.link = None

    def on_resize(self, event) -> None:
        """窄屏时压缩聊天区左右留白。"""
        pad = 1 if event.size.width < 80 else 2
        for selector in ("#chat", "#subagents"):
            try:
                self.query_one(selector).styles.padding = (1, pad, 0, pad)
            except Exception:
                pass


    def _jump_to_latest(self) -> None:
        chat = self.query_one("#chat", ChatLog)
        if getattr(self, "_window_start", None) is not None:
            self._window_start = None
            self._window_end = None
            self._render_history()
            chat.follow_bottom()
            return
        chat.scroll_end(animate=False)

    def on_click(self, event) -> None:
        widget_id = getattr(event.widget, "id", None)
        if widget_id == "jump":
            self._jump_to_latest()
        elif widget_id == "settings-link":
            self._open_settings()
        elif widget_id == "tabbar":
            event.stop()
            self._on_tabbar_click(event)
        elif widget_id == "task-status":
            event.stop()
            self.toggle_subagents()
