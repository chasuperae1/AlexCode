"""聊天历史重建：把 history/checkpoint 还原成消息、工具行和 diff 卡。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from textual.widgets import Static

from alex.core.snapshots import Checkpoint
from alex.daemon.client import LinkError
from alex.ui.chat_blocks import diff_card, thinking_record
from alex.ui.constants import ASSISTANT, AUTO_FOLLOWUP, DEBUG_KINDS, USER
from alex.ui.activity import SHELL_TOOLS, SubagentRow
from alex.ui.chat_window import (
    PAGE_UNITS,
    TRIM_UNITS,
    earlier_start,
    forward_end,
    tail_start,
    window_units,
)
from alex.ui.panels import ChatLog, ConciseSummary
from alex.ui.panels_chat import WindowEdge
from alex.ui.cards import ShellPermissionCard
from alex.ui.widgets import InlineDiffCard, ToolDiffCard, auto_followup_data


def _json_dict(content: str) -> dict | None:
    """解析历史记录里的 JSON 对象；损坏或不是对象时返回 None。"""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _parse_skill_record(text: str) -> tuple[str, float] | None:
    """把 ``Skill <name> done · 1.2s`` 拆成技能名与耗时。"""
    if not text.startswith("Skill "):
        return None
    skill = text[6:].split(" done", 1)[0].split(" · ", 1)[0].strip()
    if not skill:
        return None
    seconds = 0.0
    tail = text.rsplit(" · ", 1)[-1].strip()
    if tail.endswith("s"):
        try:
            seconds = float(tail[:-1])
        except ValueError:
            seconds = 0.0
    return skill, seconds


def _align_checkpoints(
    history: list[tuple[str, str]],
    checkpoints: list[Checkpoint],
    offset: int = 0,
) -> tuple[dict[int, Checkpoint], list[Checkpoint]]:
    """按回合起点把用户/会话自动发起的轮次和 checkpoint 对上。

    ``history_start`` 是会话历史里的全局下标，``history`` 是已加载窗口的
    本地下标，两者差一个 ``offset``。只有起点真的落在某条回合开始记录上的
    checkpoint 才来认领它：回滚（/undo）之后被丢掉的那几轮仍留在列表里，
    按位置“取尾巴”会让整条链错一位，点第 2 条消息反而回到第 3 条。
    """
    turn_positions = {
        position
        for position, item in enumerate(history)
        if item[0] in (USER, AUTO_FOLLOWUP)
    }
    # 同一个起点出现多条时（旧数据的地板值、回滚后重答），后来的回合为准。
    by_start: dict[int, Checkpoint] = {}
    for checkpoint in sorted(checkpoints, key=lambda item: item.exchange_id):
        by_start[int(checkpoint.history_start) - offset] = checkpoint
    mapping = {
        position: by_start[position]
        for position in turn_positions
        if position in by_start
    }
    return mapping, list(checkpoints)


@dataclass
class _HistoryBuild:
    """一次历史重建的中间状态，避免在循环里传十个闭包变量。"""

    theme: Any
    concise: bool
    remaining: list[Checkpoint]
    hidden_turn: bool = False
    widgets: list = field(default_factory=list)
    inline_diffs: list[tuple[int, InlineDiffCard]] = field(default_factory=list)
    tool_cards: list[tuple[int, ToolDiffCard]] = field(default_factory=list)
    tool_card_done: set[int] = field(default_factory=set)
    pending: list[tuple[str, str]] = field(default_factory=list)
    deferred: list = field(default_factory=list)
    current_exchange: int | None = None
    turn_widget_start: int = 0
    skip_shell_request: str = ""
    shell_cards: dict[str, ShellPermissionCard] = field(default_factory=dict)
    # 已有 changes 记录的回合：变更卡由记录还原，不再用 checkpoint 补第二张
    changes_exchanges: set[int] = field(default_factory=set)
    # 已经画过整轮变更卡的回合：历史里若有重复 changes 记录也只显示一张
    rendered_changes: set[int] = field(default_factory=set)
    # 已有逐条 tool_diff 记录的回合：卡片按记录逐条还原，旧兜底逻辑不再插卡
    tool_diff_exchanges: set[int] = field(default_factory=set)
    # 上一条历史类型：连续 verifier_text 只挂一次角色行
    last_kind: str = ""
    # 这一批攒着要凝成一张摘要卡的工具/变更记录的区间：卡片要带着它报销
    # 自己代表的那几条，否则屏上认不出这段已经挂过了
    pending_start: int | None = None
    pending_end: int = 0


def _changes_exchanges(history: list[tuple[str, str]]) -> set[int]:
    """扫出已写入 changes 记录的回合 id。"""
    exchanges: set[int] = set()
    for kind, content in history:
        if kind != "changes":
            continue
        try:
            data = json.loads(content)
            checkpoint = data.get("checkpoint") or {}
            exchanges.add(int(checkpoint.get("exchange_id") or 0))
        except (TypeError, ValueError, AttributeError):
            continue
    return exchanges


def _tool_diff_exchanges(history: list[tuple[str, str]]) -> set[int]:
    """扫出已有逐条 tool_diff 记录的回合 id（老会话没有这类记录）。"""
    exchanges: set[int] = set()
    for kind, content in history:
        if kind != "tool_diff":
            continue
        try:
            data = json.loads(content)
            exchanges.add(int(data.get("exchange_id") or 0))
        except (TypeError, ValueError, AttributeError):
            continue
    return exchanges


class HistoryMixin:
    """历史回放与代码卡恢复。"""

    # 当前挂载的窗口区间 [start, end)；None 表示“跟随最新”。
    # 只影响控件，不删 history。
    _window_start: int | None = None
    _window_end: int | None = None
    # 正在向会话补更早的一页：避免连续按 Ctrl+↑ 发出多条重复请求
    _earlier_fetching = False
    # 正在分帧前插/后接一页：这期间滚到边界不要再次发起补页。
    _earlier_mounting = False
    _newer_mounting = False
    _page_owner: object | None = None
    _page_direction: str | None = None
    # 换页时每帧挂几个控件：长篇回复一页几十块，一次挂完会把事件循环按住
    # 几百毫秒；分成几帧挂，读者滑动时感觉不到长停顿。
    PAGE_CHUNK = 8
    # 每次整体重建 +1；还没挂完的分帧前插看到它就停手，别往新内容上继续插。
    _prepend_token = 0

    def _render_history(self) -> None:
        """重建整个聊天区：用户消息 → 折叠的调试组 → 回答。"""
        self._prepend_token += 1
        # 挂到一半的那次补页从此不属于屏上内容：标志位交还，排队回来的
        # mount/settle/done/restore 靠自己的凭据和旧 token 认输。
        self._abort_page_ops()
        chat = self.query_one("#chat", ChatLog)
        self._chat_ref = chat
        body = chat.query_one("#chat-body")
        # 未作答的选择题、审批卡不在 history 里，必须挂在可见处。
        # 正在翻旧窗口时直接切回最新，避免 _show_ask/_attach_permission_card
        # 再触发一次递归重建、让外层用旧锚点恢复滚动。
        if self._window_start is not None and (
            getattr(self, "_ask_payload", None)
            or getattr(self, "_permission_pending", False)
            or getattr(self, "_takeover_pending", False)
        ):
            self._window_start = None
            self._window_end = None
        start, end = self._history_bounds()
        # 正在展示的权限卡直接留在原处，避免 clear → 重挂之间出现空窗或叠卡；
        # 已落进 history 的 shell 卡则由下面的 _history_shell_card_entry 重建。
        active = getattr(self, "_permission_card", None)
        if active is None:
            active = getattr(self, "_takeover_card", None)
        keep = active if active is not None and active.parent is body else None
        skip_request = ""
        if keep is not None:
            skip_request = str((keep._payload or {}).get("request_id") or "")
        # 重建会清空再重挂，滚动位置会被重置到顶部；先记住重建前的状态。
        # 正在跟随贴底的中间态也算“在底部”，否则连续两次重建（history_reset
        # 紧跟 checkpoints）会把视口定格在半途。
        # “这一屏的底”不等于“会话末尾”：翻历史时后面还有更晚的记录，
        # 这时重建要按锚点留在原处，不能整份换成最新尾窗再贴底。
        at_bottom = (
            chat.is_vertical_scroll_end or chat.is_following
        ) and self.is_at_history_end()
        anchor = int(chat.scroll_y)
        # 记的是“屏上第一条正文记录 + 它相对视口顶的行号”，不是原始 scroll_y：
        # 重建后行号会随宽度变，但同一条正文仍能找回来。
        record_anchor = self._visible_record(chat)
        # 从正文锚点恢复时，锚点上方必须留够一屏多：补偿滚动一旦被夹在顶部，
        # 读者眼前那行就只能落到别的行号上（−2 变 −4 那种漂移）。
        if (
            record_anchor is not None
            and self._window_start is not None
            and start <= record_anchor[0] < end
        ):
            rows = int(chat.content_region.height or chat.region.height or 24)
            need = record_anchor[0] - (rows + PAGE_UNITS)
            if need < start:
                start = max(0, need)
                self._window_start = start
        # 正在翻旧窗口时，当前回合的实时卡/流式块不属于这个区间。
        # 尾部窗口的判定看“是否跟随最新”，不能只看 end：前插页的 end 也可能
        # 正好等于总数，但视口其实停在旧内容中间。
        at_tail = self._window_start is None
        live_summary = (
            self._concise_card_widget() if self._concise and at_tail else None
        )
        live_summary_state = (
            live_summary.snapshot_state()
            if isinstance(live_summary, ConciseSummary)
            else None
        )
        ask_payload = dict(getattr(self, "_ask_payload", None) or {})
        thinking_started = float(getattr(self, "_thinking_started", 0.0) or 0.0)
        self._reset_history_view()
        op = object()
        chat.suspend(op)
        # 聊天区宽度此时已经确定：让历史里的 Markdown 块在构造阶段就按它排版，
        # 新一页挂上来的第一帧就有正文，不会先出现一排空块再逐块填字。
        self._md_build_width = int(
            body.content_region.width or body.size.width or 0
        )
        # 同一份宽度写进渲染上下文（旧控件马上要被替换，不必广播重排）
        context = getattr(self, "render_context", None)
        if context is not None and self._md_build_width > 0:
            context.set_width(self._md_build_width, broadcast=False)

        checkpoint_by_user, remaining = _align_checkpoints(
            self.view.history, self.view.checkpoints, self.view.history_offset
        )
        build = _HistoryBuild(
            theme=self.current_theme,
            concise=self._concise,
            remaining=remaining,
            skip_shell_request=skip_request,
            changes_exchanges=_changes_exchanges(self.view.history),
            tool_diff_exchanges=_tool_diff_exchanges(self.view.history),
        )
        self._build_history(build, checkpoint_by_user, start=start, end=end)
        self._insert_window_edges(build, start, end, len(self.view.history))
        # 新一页先在旧内容还挂在屏上的时候构造完，再一次性换掉。
        # 反过来（先 clear 再 build）会让聊天区在新控件就绪前空上一帧甚至几帧，
        # 用户看到的就是整块白闪。
        chat.clear(keep=keep)
        if live_summary_state is not None:
            # 当前用户回合里，一个内部 reply 可能产生多个 checkpoint，历史回放
            # 会各生成一张 step 卡；而界面上本来只有一张实时卡。重建时把本回合
            # 所有历史摘要卡统一替换成内存里的实时卡，保证一张回答只有一张卡。
            card_positions = [
                position
                for position, widget in enumerate(build.widgets)
                if position >= build.turn_widget_start
                and isinstance(widget, ConciseSummary)
            ]
            insert_at = (
                card_positions[0] if card_positions else len(build.widgets)
            )
            for position in reversed(card_positions):
                build.widgets.pop(position)
            restored = ConciseSummary(self.current_theme)
            restored.restore_state(live_summary_state)
            build.widgets.insert(insert_at, restored)
            self._concise_card = restored
        self._mount_history(
            body,
            build,
            before=keep,
            thinking_started=thinking_started,
            live=at_tail,
        )
        self._md_build_width = 0
        if build.concise and keep is not None:
            summary = self._concise_card_widget()
            tool = str((keep._payload or {}).get("tool") or "")
            if summary is not None and tool in SHELL_TOOLS:
                summary.start_shell(tool)
                summary.wait_shell(tool)
        if ask_payload:
            # 未作答的选择题不在 history 里，必须按请求重挂，否则换主题后消失。
            self._show_ask(ask_payload)
            # 重建发生在 Settings 返回 / 切主题之后：焦点应回到主输入框，
            # 而不是被新挂载的答题卡抢走。
            self._restore_prompt_focus()
        chat.release(op)
        # 重启后还没有卡、但会话里仍有未决请求：补一张可交互的卡
        if getattr(self, "_permission_pending", False) and keep is None:
            self._attach_permission_card()
        if getattr(self, "_takeover_pending", False) and keep is None:
            self._attach_takeover_card()
        self._restore_chat_scroll(
            chat, at_bottom=at_bottom, anchor=anchor, record=record_anchor
        )
        self._restore_subagent_notice()

    def action_history_earlier(self) -> None:
        self.load_earlier_history()

    def action_history_newer(self) -> None:
        self.load_newer_history()

    def _history_bounds(self) -> tuple[int, int]:
        """当前应该挂载的 [start, end)；None 表示跟随最新。"""
        history = self.view.history
        total = len(history)
        if total == 0:
            self._window_start = None
            self._window_end = None
            return 0, 0
        if self._window_start is None:
            return tail_start(history), total
        start = int(self._window_start)
        end = (
            int(self._window_end)
            if self._window_end is not None
            else forward_end(history, start)
        )
        # 会话被撤销/清空，或窗口起点已经落进尾屏：回到跟随最新。
        # 注意 end 可能正好等于 total（前插页还没裁掉尾部），不能因此判定为尾屏。
        if start >= total or start >= tail_start(history):
            self._window_start = None
            self._window_end = None
            return tail_start(history), total
        if end <= start:
            end = forward_end(history, start)
        if end <= start:
            self._window_start = None
            self._window_end = None
            return tail_start(history), total
        self._window_end = end
        return start, min(end, total)

    def _insert_window_edges(
        self,
        build: _HistoryBuild,
        start: int,
        end: int,
        total: int,
    ) -> None:
        """窗口两端各放一行“加载更早/更晚”，比只靠滚动触发可靠。

        计数一律用全局口径：``start/end`` 是本地下标，加上
        ``history_offset`` 才是这条记录在会话历史里的位置；“更晚”还剩多少
        要用会话总数算，不能用已加载长度——否则翻过几页后数字会一直偏小。
        """
        offset = self.view.history_offset
        # 本地窗口起点之前 + 会话里还没加载的那部分，才是真正的“更早”
        above = start + offset
        if above > 0:
            build.widgets.insert(
                0,
                WindowEdge(f"↑ Load earlier · {above} earlier", "earlier"),
            )
            # 顶部插了一行，摘要卡的位置判断也要跟着偏移。
            build.turn_widget_start += 1
        remaining = self._history_total() - (end + offset)
        if remaining > 0:
            build.widgets.append(
                WindowEdge(f"↓ Load newer · {remaining} later", "newer")
            )

    # ---------------------------------------------------------------- 分页骨架
    # 这里分开记三件事：取回范围（view.history）、挂载范围（_window_start/
    # _window_end）、可见视口（ChatLog 的 scroll_y）。补页只动前两者，视口
    # 由锚点或明确的落点决定——这样内容变了，眼前这句话也可以不动。

    def _record_widgets(self, body) -> list:
        # 已经交给 Textual 排队移除的控件还在 children 里，但它们不再属于
        # “屏上内容”：裁剪/搬位置/补页都不能拿它们当边界参考。
        return [
            widget
            for widget in body.children
            if getattr(widget, "_history_index", None) is not None
            and not getattr(widget, "_pruning", False)
        ]

    def _first_record_widget(self, body):
        widgets = self._record_widgets(body)
        return widgets[0] if widgets else None

    def _last_record_widget(self, body):
        widgets = self._record_widgets(body)
        return widgets[-1] if widgets else None

    def _mounted_range(self, body) -> tuple[int, int] | None:
        """屏上真正挂着的记录区间 `[first, last+1)`；空屏返回 None。

        窗口字段（`_window_start/_window_end`）记的是“打算挂哪一段”的
        预算，裁剪之后实际首条往往比它晚。补页只能从真实首条往两头接，
        否则会留下没人挂的空档——记录还在、却有一段怎么滚都读不到。

        一张控件可以代表连续好几条（简洁模式的步骤摘要卡），这时按它带着
        的区间算，只认单条下标会把卡里的记录当成没挂上。
        """
        indices: list[int] = []
        for widget in self._record_widgets(body):
            span = getattr(widget, "_history_span", None)
            if span is not None:
                indices.extend((int(span[0]), int(span[1]) - 1))
                continue
            indices.append(int(widget._history_index))
        if not indices:
            return None
        return min(indices), max(indices) + 1

    def _visible_anchor(self, chat) -> tuple[Any, int] | None:
        """视口里第一条还没完全滚过去的记录控件，以及它相对视口顶的行偏移。

        认人靠控件本身（同一条记录可能有好几个控件），位置靠相对行号。
        不用“正文容器长高了多少”：diff 回填、折叠卡展开都会改总高度，
        那种变化和这次补页无关，拿总量补偿就会把读者连带推走。
        """
        try:
            body = chat.query_one("#chat-body")
        except Exception:
            return None
        top = chat.region.y
        for widget in body.children:
            if getattr(widget, "_history_index", None) is None:
                continue
            region = widget.region
            if region.y + region.height > top:
                return widget, region.y - top
        return None

    def _visible_record(self, chat) -> tuple[int, int, int] | None:
        """可见锚点的可重建写法：记录下标 + 同下标里第几个控件 + 行偏移。

        同一条提问会长出角色行、气泡、附件好几个控件，只记下标的话重建后
        会挑回第一个，读者眼前那句正文就上下跳一两个文本行。
        """
        anchor = self._visible_anchor(chat)
        if anchor is None:
            return None
        widget, offset = anchor
        index = getattr(widget, "_history_index", None)
        if index is None:
            return None
        try:
            siblings = [
                item
                for item in chat.query_one("#chat-body").children
                if getattr(item, "_history_index", None) is not None
                and int(item._history_index) == int(index)
            ]
            nth = siblings.index(widget)
        except (ValueError, Exception):  # pragma: no cover - 控件已换掉
            nth = 0
        return int(index), int(nth), int(offset)

    def _hold_anchor(self, chat, anchor) -> bool:
        """把锚点控件顶回它原来的屏幕位置。"""
        if anchor is None:
            return False
        widget, offset = anchor
        if widget is None or not getattr(widget, "is_mounted", False):
            return False
        delta = (widget.region.y - chat.region.y) - offset
        if delta:
            chat.jump_to(max(0.0, chat.scroll_y + delta))
        return True

    def _place_record(self, chat, body, index: int, edge: str) -> bool:
        """跳转落点：把记录 ``index`` 放到视口顶（``top``）或视口底（``bottom``）。"""
        widget = next(
            (
                item
                for item in self._record_widgets(body)
                if int(getattr(item, "_history_index", 0)) >= index
            ),
            None,
        )
        if widget is None:
            return False
        view_height = int(chat.content_region.height or chat.region.height or 0)
        # region 是屏幕坐标：要“滚到它”，得加上当前滚动值，不能直接拿它赋值。
        delta = widget.region.y - chat.region.y
        if edge == "top":
            chat.jump_to(max(0.0, chat.scroll_y + delta))
        else:
            # 接缝落在视口最下面：首眼看到的是这一段新历史的尾侧。
            chat.jump_to(max(0.0, chat.scroll_y + delta - max(1, view_height - 2)))
        return True

    def _start_page_backfill(self, build: "_HistoryBuild") -> None:
        """分批挂上的页也要补上 diff / 工具卡的延迟回填。"""
        for exchange_id, inline_card in build.inline_diffs:
            self.run_worker(
                self._load_inline_diff(exchange_id, inline_card),
                exclusive=False,
            )
        for exchange_id, tool_card in build.tool_cards:
            self.run_worker(
                self._load_tool_card(exchange_id, tool_card),
                exclusive=False,
            )

    def _build_range(self, body, start: int, end: int) -> "_HistoryBuild":
        """只为 [start, end) 构造控件，不碰已经挂在屏上的内容。"""
        history = self.view.history
        self._md_build_width = int(
            body.content_region.width or body.size.width or 0
        )
        checkpoint_by_user, remaining = _align_checkpoints(
            history, self.view.checkpoints, self.view.history_offset
        )
        build = _HistoryBuild(
            theme=self.current_theme,
            concise=self._concise,
            remaining=remaining,
            changes_exchanges=_changes_exchanges(history),
            tool_diff_exchanges=_tool_diff_exchanges(history),
        )
        self._build_history(build, checkpoint_by_user, start=start, end=end)
        self._md_build_width = 0
        return build

    def _mount_page(
        self,
        chat: ChatLog,
        body,
        widgets,
        *,
        before=None,
        after=None,
        anchor=None,
        land: tuple[str, int] | None = None,
        grow: bool = False,
        on_done=None,
    ) -> None:
        """把一页接到已有内容上；视口只按锚点或明确的落点摆。

        两个方向两条路：
        * 续读前插（`grow` 且没有落点）：先挂到末尾量出整页高度，再整体
          挪到顶部，同时把滚动值补上——两者发生在同一次布局里，屏幕上一帧
          都不会出现“新页先露头再被推回去”。
        * 其余（后接、主动跳转）：分帧挂。旧内容全程留在屏上，新块是逐帧
          插进视口外的，读者看不到半成品，也不会把几十块 Markdown 的解析
          挤进落在读者滚动那一下的同一帧。
        """
        if grow and land is None:
            self._stage_prepend(
                chat,
                body,
                list(widgets),
                before=before,
                anchor=anchor,
                on_done=on_done,
            )
            return
        pending = list(widgets)
        token = self._prepend_token
        op = object()
        chat.suspend(op)
        previous = anchor if anchor is not None else self._visible_anchor(chat)
        settle_left = 2
        last = after if after is not None and after.is_mounted else None

        def stale() -> bool:
            # 整体重建（换主题 / 重置 / 换标签）之后，这一页已经不属于屏上
            # 的内容；顺手交还挂起权，交给新操作自己管。
            if self._prepend_token != token:
                chat.release(op)
                return True
            return False

        def place() -> None:
            if land is not None:
                self._place_record(chat, body, land[1], land[0])
            else:
                self._hold_anchor(chat, previous)

        def mount_chunk() -> None:
            nonlocal last
            if stale():
                return
            if pending:
                chunk = pending[: self.PAGE_CHUNK]
                del pending[: self.PAGE_CHUNK]
                if last is not None and last.is_mounted:
                    body.mount_all(chunk, after=last)
                else:
                    target = (
                        before
                        if before is not None and before.parent is body
                        else None
                    )
                    body.mount_all(chunk, before=target)
                last = chunk[-1]
                self.call_after_refresh(settle)
                return
            settle()

        def settle() -> None:
            nonlocal settle_left
            if stale():
                return
            if pending:
                self.call_after_refresh(mount_chunk)
                return
            place()
            if settle_left > 0:
                # 高度常要两轮排版才定稿：多校两帧，锚点不会差出一行。
                settle_left -= 1
                self.call_after_refresh(settle)
                return
            chat.release(op)
            if on_done is not None:
                chat.call_after_refresh(on_done)

        mount_chunk()

    def _stage_prepend(
        self, chat: ChatLog, body, widgets, *, before=None, anchor=None, on_done=None
    ) -> None:
        """前插的稳定落位：先在末尾量高度，再整体挪到顶部并补滚动。"""
        token = self._prepend_token
        op = object()
        chat.suspend(op)
        previous = anchor if anchor is not None else self._visible_anchor(chat)
        height_before = int(body.virtual_size.height)
        # 末尾在视口下方：读者正在往上读，看不见这一页先挂在哪。
        body.mount_all(widgets)

        def move() -> None:
            if self._prepend_token != token:
                chat.release(op)
                return
            added = int(body.virtual_size.height) - height_before
            # 搬位置而不是摘下来重挂：摘挂是异步的，重挂回来的那批控件会被
            # 迟到的那次移除再删一遍，页面看起来像没挂上。
            first = before if before is not None and before.parent is body else None
            for widget in widgets:
                if widget.parent is body:
                    body.move_child(widget, before=first)
            if added > 0:
                # 和“挂到前面”同一次布局：正文往下推多少，滚动值就补多少。
                # 目标位一起改，否则下一格滚轮还从旧目标起算。
                chat.jump_to(max(0.0, chat.scroll_y + added))

            def settle(frames: int = 2) -> None:
                if self._prepend_token != token:
                    chat.release(op)
                    return
                self._hold_anchor(chat, previous)
                if frames > 0:
                    chat.call_after_refresh(lambda: settle(frames - 1))
                    return
                chat.release(op)
                if on_done is not None:
                    chat.call_after_refresh(on_done)

            settle()

        chat.call_after_refresh(move)

    def _history_total(self) -> int:
        """会话历史总条数：至少是“起点 + 已加载长度”，不会被陈旧字段算少。"""
        view = self.view
        return max(
            int(view.history_total or 0),
            int(view.history_offset or 0) + len(view.history),
        )

    def _refresh_edges(self, chat: ChatLog, body) -> None:
        """按当前挂载范围重放两端的入口行，计数一律用全局口径。"""
        history = self.view.history
        for edge in list(chat.query(WindowEdge)):
            edge.remove()
        if not history:
            return
        start = (
            self._window_start if self._window_start is not None else tail_start(history)
        )
        end = self._window_end if self._window_end is not None else len(history)
        offset = self.view.history_offset
        above = max(0, start + offset)
        first = self._first_record_widget(body)
        if above > 0:
            body.mount(
                WindowEdge(f"↑ Load earlier · {above} earlier", "earlier"),
                before=first,
            )
        remaining = self._history_total() - (end + offset)
        if remaining > 0:
            body.mount(WindowEdge(f"↓ Load newer · {remaining} later", "newer"))

    def _history_hint(self, direction: str, start: int, end: int) -> None:
        """换页落点的一行说明：说清接在哪儿。浮层提示，不占正文的行。"""
        count = max(1, end - start)
        label = self._record_label(start)
        if direction == "earlier":
            message = f"Earlier records · {count} loaded before {label}"
        else:
            message = f"Later records · {count} loaded after {label}"
        self.notify(message, title="History", timeout=2, severity="information")

    def _record_label(self, index: int) -> str:
        """离接缝最近的那条提问的标题；没有提问就说真实记录位置。"""
        history = self.view.history
        if not history:
            return "history"
        for position in range(min(index, len(history) - 1), -1, -1):
            kind, text = history[position]
            if kind == AUTO_FOLLOWUP:
                data = auto_followup_data(text)
                if data.get("hidden"):
                    continue
                line = (data.get("followup") or data.get("label") or "").strip()
                if line:
                    return f"“↻ {line.splitlines()[0][:46]}”"
                continue
            if kind != USER:
                continue
            line = text.strip().splitlines()[0][:48] if text.strip() else ""
            if line:
                return f"“{line}”"
            break
        return f"record {index + self.view.history_offset + 1}"

    def load_earlier_history(self) -> None:
        """按钮 / Ctrl+↑：往早跳一段，落在这一段历史的尾侧，紧接原接缝。"""
        self._page_earlier("seam")

    def ensure_earlier_page(self) -> None:
        """滚到顶还继续往上：补一页更早的，视口原地不动。"""
        self._page_earlier("keep")

    def _page_earlier(self, landing: str) -> None:
        if self._earlier_mounting or self._earlier_fetching:
            return
        history = self.view.history
        if not history:
            return
        chat = self.query_one("#chat", ChatLog)
        mounted = self._mounted_range(chat.query_one("#chat-body"))
        if mounted is not None:
            current = mounted[0]
        elif self._window_start is not None:
            current = self._window_start
        else:
            current = tail_start(history)
        if current <= 0:
            self._fetch_earlier_page(landing)
            return
        new_start = earlier_start(history, current, PAGE_UNITS)
        if new_start >= current:
            return
        if self._needs_rebuild_for_page():
            # 未决审批卡 / 选择题 / 正在流式输出的块换页会误删：跳转退回整屏重建，
            # 续读则干脆这次不补，绝不把读者从正在看的那一行拽走。
            if landing == "seam":
                self._render_history()
            return
        chat.stop_follow()
        self._extend_earlier(chat, new_start, current, landing)

    def _extend_earlier(
        self, chat: ChatLog, new_start: int, current: int, landing: str
    ) -> None:
        history = self.view.history
        body = chat.query_one("#chat-body")
        # 先领这次的凭据再动窗口/接缝行：领不到就说明有别的一页在挂，
        # 这时候连窗口都不许改，否则记账会和屏上内容对不上。
        owner = self._begin_page_op("earlier")
        if owner is None:
            return
        build = self._build_range(body, new_start, current)
        if self._window_start is None and self._window_end is None:
            self._window_end = len(history)
        self._window_start = new_start
        # 旧的“↑ Load earlier”先摘掉，新的一行等挂完再按新范围重建。
        for edge in list(chat.query(WindowEdge)):
            if edge.direction == "earlier":
                edge.remove()
        anchor = self._visible_anchor(chat)
        land = ("bottom", current) if landing == "seam" else None

        def restore() -> None:
            if landing == "seam":
                # 主动跳一段：落点接在原来那条记录的上面
                self._place_record(chat, body, current, "bottom")
            else:
                # 续读：眼前那句还在原来那一行
                self._hold_anchor(chat, anchor)

        def done() -> None:
            if not self._owns_page_op(owner):
                # 这次挂载已经被重建/换页丢下了：不碰新页、不拉视口。
                return
            self._end_page_op(owner)
            self._trim_around_anchor(chat, body)
            self._refresh_edges(chat, body)
            # 入口行和裁剪都会再改一次布局：连校三帧，最后那帧才算数。
            restore()

            def again(left: int = 2) -> None:
                restore()
                if left:
                    chat.call_after_refresh(lambda: again(left - 1))

            chat.call_after_refresh(again)
            if landing == "seam":
                self._history_hint("earlier", new_start, current)

        self._mount_page(
            chat,
            body,
            build.widgets,
            before=self._first_record_widget(body),
            anchor=anchor,
            land=land,
            grow=True,
            on_done=done,
        )
        self._start_page_backfill(build)

    def _fetch_earlier_page(self, landing: str = "seam") -> None:
        """本地窗口已到已加载起点：向会话补一页更早的历史。"""
        if not self.view.has_earlier or self._earlier_fetching:
            return
        self.run_worker(
            self._load_earlier_page(landing), group="history", exclusive=True
        )

    async def _load_earlier_page(self, landing: str = "seam") -> None:
        """拉一页更早的历史，接到现有窗口上方；不清屏、不换屏。"""
        view = self.view
        cursor = int(view.history_offset)
        rev = int(getattr(view, "history_rev", 0))
        chat = self.query_one("#chat", ChatLog)
        chat.stop_follow()
        self._earlier_fetching = True
        try:
            page = await self._rpc("history_page", before=cursor)
        except LinkError as exc:
            self.notify(
                f"Cannot load earlier history: {exc}",
                title="History",
                severity="warning",
                timeout=6,
            )
            return
        finally:
            self._earlier_fetching = False
        # 回包要认出发时的那个视图和游标：等 RPC 的这段时间里可能切了标签、
        # 重置了会话，或者又翻过一页。旧回包只能丢掉，绝不能转给新投影的前插入口。
        if (
            self.view is not view
            or int(view.history_offset) != cursor
            or int(getattr(view, "history_rev", rev)) != rev
        ):
            # 同一视图、同一游标也可能已经不是同一份历史：快照重放会整份换掉
            # 内容却把 offset 留在原处，这时候旧回包接上去就是往新记录里掺旧页。
            return
        items = page.get("items") or []
        start = int(page.get("start", 0) or 0)
        end = int(page.get("end", cursor) or cursor)
        # 一页必须正好贴在游标上：`end` 不在游标处就是缺口，`start + 条数`
        # 不等于游标就是重叠/重复。两种回包都不能动数据——接上去要么在中间
        # 留一段谁也读不到的空档，要么把同一条记录挂成两份。结构不合法的
        # 回包（元素不是 kind/text 对）同样原样丢弃，别让它半路炸在挂载里。
        if not items or start >= cursor or end != cursor or start + len(items) != cursor:
            return
        try:
            pairs = [tuple(item) for item in items]
        except (TypeError, ValueError):
            return
        if any(len(pair) != 2 for pair in pairs):
            return
        mounted = self._mounted_range(chat.query_one("#chat-body"))
        if mounted is not None:
            old_start = mounted[0]
        elif self._window_start is not None:
            old_start = self._window_start
        else:
            old_start = tail_start(view.history)
        old_end = (
            self._window_end if self._window_end is not None else len(view.history)
        )
        added = view.prepend_history(pairs, start)
        if not added:
            return
        # 前插让所有本地下标整体后移：已经挂着的控件带着旧下标，
        # 不跟着挪的话，接缝定位和“裁到哪”都会算错一整页。
        self._shift_mounted_indices(chat.query_one("#chat-body"), added)
        current = old_start + added
        new_start = earlier_start(view.history, current, PAGE_UNITS)
        if self._needs_rebuild_for_page():
            self._window_start = new_start
            self._window_end = old_end + added
            self._render_history()
            return
        self._window_start = new_start
        self._window_end = old_end + added
        self._extend_earlier(chat, new_start, current, landing)

    def _shift_mounted_indices(self, body, shift: int) -> None:
        """整段前插历史后，把已挂控件的本地下标一起往后挪。"""
        if not shift:
            return
        for widget in body.children:
            index = getattr(widget, "_history_index", None)
            if index is None:
                continue
            widget._history_index = int(index) + shift
            span = getattr(widget, "_history_span", None)
            if span is not None:
                widget._history_span = (int(span[0]) + shift, int(span[1]) + shift)

    def _needs_rebuild_for_page(self) -> bool:
        """聊天区里有换页会误删的临时控件吗：未决审批/选择题、流式块。"""
        if getattr(self, "_permission_pending", False):
            return True
        if getattr(self, "_ask_payload", None):
            return True
        card = getattr(self, "_permission_card", None)
        if card is not None and getattr(card, "is_mounted", False):
            return True
        stream = getattr(self, "_stream_md", None)
        return stream is not None and getattr(stream, "is_mounted", False)

    def _begin_page_op(self, direction: str) -> object | None:
        """开一次挂载操作；已有人在挂就拒绝，返回属于这次操作的凭据。"""
        if self._page_owner is not None:
            return None
        owner = object()
        self._page_owner = owner
        self._page_direction = direction
        if direction == "earlier":
            self._earlier_mounting = True
        else:
            self._newer_mounting = True
        return owner

    def _end_page_op(self, owner: object) -> None:
        """收尾：只有当初开这次操作的凭据才放得开标志位。"""
        if self._page_owner is not owner:
            return
        self._page_owner = None
        self._page_direction = None
        self._earlier_mounting = False
        self._newer_mounting = False

    def _owns_page_op(self, owner: object) -> bool:
        return self._page_owner is owner

    def _abort_page_ops(self) -> None:
        """整屏重建/换页：挂了一半的那次操作已经不属于屏上内容，交还标志位。

        不是“重建入口清布尔值”就算好：被丢下的那次操作带着自己的凭据，
        之后排队回来的 mount/settle/done/restore 一律认不出自己是主人，
        不会去动新页、不会拉视口，也不会替新操作解锁。
        """
        self._page_owner = None
        self._page_direction = None
        self._earlier_mounting = False
        self._newer_mounting = False

    def is_at_history_end(self) -> bool:
        """整段会话后面还有没有没挂上来的记录（滚轮据此判断“到达最新”）。"""
        history = self.view.history
        if not history or self._window_start is None:
            return True
        end = (
            self._window_end
            if self._window_end is not None
            else forward_end(history, self._window_start)
        )
        return end >= len(history)

    def _trim_around_anchor(self, chat: ChatLog, body) -> None:
        """把屏上的内容收到读者身边：上面一页多，下面一屏加一页。

        续读是“眼前这行不动、上面继续接”，所以只裁屏下方会越读越长；上方
        也要留预算，超出的先收起来，真要回头再按记录补一页。
        """
        history = self.view.history
        anchor = self._visible_record(chat)
        if anchor is None:
            return
        index = anchor[0]
        view_rows = int(chat.content_region.height or chat.region.height or 24)
        low = max(0, index - (PAGE_UNITS + 10))
        high = min(len(history), index + view_rows + PAGE_UNITS)
        for widget in list(body.children):
            position = getattr(widget, "_history_index", None)
            if position is None:
                continue
            span = getattr(widget, "_history_span", None)
            first, last = (
                (int(span[0]), int(span[1]))
                if span is not None
                else (int(position), int(position) + 1)
            )
            # 代表一整段的那张卡只要还挨着预算范围就留着，不能从中截断
            if last > low and first < high:
                continue
            widget.remove()
        if self._window_start is not None:
            # 窗口按“实际还挂着的连续区间”记账：预算位裁完后未必真挂着，
            # 记成预算位会让下一次补页从空档上方接，中间那段永远读不到。
            mounted = self._mounted_range(body)
            if mounted is not None:
                self._window_start = mounted[0]
                self._window_end = mounted[1]

    def load_newer_history(self) -> None:
        """按钮 / Ctrl+↓：往后跳一段，落在这一段历史的页首，紧接原接缝。"""
        self._page_later("seam")

    def ensure_newer_page(self) -> None:
        """滚到底还继续往下：补一页更晚的，视口原地不动。"""
        self._page_later("keep")

    def _page_later(self, landing: str) -> None:
        if self._newer_mounting:
            return
        history = self.view.history
        if not history or self._window_start is None:
            # 已经在“跟随最新”的尾窗里：往下没有更晚的历史了。
            return
        chat = self.query_one("#chat", ChatLog)
        body = chat.query_one("#chat-body")
        mounted = self._mounted_range(body)
        if mounted is not None:
            start = mounted[1]
        elif self._window_end is not None:
            start = self._window_end
        else:
            start = forward_end(history, self._window_start)
        if start >= len(history):
            # 已加载的历史已经全部挂上：窗口不再需要下界，回到“跟随最新”。
            # 视口原地不动——进入含最新消息的窗口不等于用户要滚到底。
            if landing == "seam":
                self._window_start = None
                self._window_end = None
            return
        if self._needs_rebuild_for_page():
            if landing == "seam":
                self._render_history()
            return
        chat.stop_follow()
        owner = self._begin_page_op("newer")
        if owner is None:
            return
        if start >= tail_start(history):
            # 这一屏已经含最新消息：窗口回到“跟随最新”，但视口仍停在页首。
            # 只有用户明确点 Jump to latest 才直接贴底并恢复跟随。
            end = len(history)
            self._window_start = None
            self._window_end = None
        else:
            # 增量后接：窗口的起点不动，只把下界往后推。先把它改成 start
            # 会谎报“上面那几屏没挂”，下一次裁剪就会按错的起点算。
            end = forward_end(history, start, PAGE_UNITS)
            self._window_end = end
        build = self._build_range(body, start, end)
        anchor = self._visible_anchor(chat)
        land = ("top", start) if landing == "seam" else None
        for edge in list(chat.query(WindowEdge)):
            if edge.direction == "newer":
                edge.remove()

        def restore() -> None:
            if landing == "seam":
                # 主动跳一段：这一段的第一条落在视口第一行
                self._place_record(chat, body, start, "top")
            else:
                self._hold_anchor(chat, anchor)

        def done() -> None:
            if not self._owns_page_op(owner):
                return
            self._end_page_op(owner)
            if self._window_start is not None:
                # 只在还有上界的窗口里收拢；刚并进“跟随最新”的那一屏不做
                # 位移，否则内容变矮会把视口夹到底部，顺带重新挂上跟随。
                self._trim_around_anchor(chat, body)
            self._refresh_edges(chat, body)
            restore()
            chat.call_after_refresh(restore)
            if landing == "seam":
                self._history_hint("newer", start, end)

        self._mount_page(
            chat,
            body,
            build.widgets,
            after=self._last_record_widget(body),
            anchor=anchor,
            land=land,
            on_done=done,
        )
        self._start_page_backfill(build)

    def _ensure_latest_window(self) -> None:
        """权限卡/选择题必须看得见：正在翻历史时先回到最新。"""
        if self._window_start is None:
            return
        self._window_start = None
        self._window_end = None
        self._render_history()

    def _maybe_trim_window(self) -> None:
        """一轮结束后，活跃控件超过预算就重建回最近一屏。"""
        if self._window_start is not None:
            return
        if not self.view.history:
            return
        if window_units(self.view.history) <= TRIM_UNITS:
            return
        self._render_history()

    def _restore_chat_scroll(
        self,
        chat: ChatLog,
        at_bottom: bool,
        anchor: int,
        record: tuple[int, int] | None = None,
    ) -> None:
        """重建历史后回到原来的阅读位置。

        原来停在底部（包括聊天区还空着的情况）就重新贴底：历史一次性挂上，
        Textual 不会因为内容变高而自动滚动，不主动贴底时视口会停在最旧的
        第一条，用户每次打开 CLI 都要自己滚到最新。

        否则先按“同一段正文”恢复：用记录下标找回那一条，再把它的首行放回
        重建前相对视口顶的行号。找不到那条记录（被撤销/清空）才退回原始
        ``scroll_y``；宽度变了行号会重排，但同一段正文还在原处。
        """
        if at_bottom:
            chat.follow_bottom()
            return

        chat._stop_follow()

        def _restore_anchor(frames: int = 3, applied: float | None = None) -> None:
            if applied is not None and abs(float(chat.scroll_y) - applied) > 1:
                # 用户已经自己滚了（滚轮/快捷键），别用重建前的锚点把他拽回来。
                return
            if record is not None:
                body = chat.query_one("#chat-body")
                index, nth, offset = record
                same = [
                    item
                    for item in body.children
                    if getattr(item, "_history_index", None) is not None
                    and int(item._history_index) == index
                ]
                if not same:
                    # 那一条被裁掉/撤销了：退到下标不小于它的第一条。
                    same = [
                        item
                        for item in body.children
                        if getattr(item, "_history_index", None) is not None
                        and int(item._history_index) >= index
                    ][:1]
                if same:
                    widget = same[min(nth, len(same) - 1)]
                    target = max(
                        0.0,
                        chat.scroll_y + (widget.region.y - chat.region.y) - offset,
                    )
                    chat.jump_to(target)
                    if frames > 1:
                        # 控件的 region 常要两三轮排版才定稿：连校几帧，
                        # 不然第一帧的偏差就成了“那行往上跳了两行”。
                        self.call_after_refresh(
                            lambda: _restore_anchor(frames - 1, float(target))
                        )
                    return
            chat.jump_to(anchor)

        self.call_after_refresh(_restore_anchor)

    def _rehold_reading_anchor(self) -> None:
        """终端改宽高后行号全部重排：把读者正在看的那一段放回视口。

        只收拾“没在跟随最新”的读者：贴底的人本来就该继续贴在最新那一屏。
        补页正在挂的时候也不动，那次的收尾回调自己会把锚点钉回去。
        """
        try:
            chat = self.query_one("#chat", ChatLog)
        except Exception:  # pragma: no cover - 聊天区还没组装好
            return
        if chat.is_following or self._page_owner is not None:
            return
        record = getattr(chat, "_reading_anchor", None)
        if record is None:
            return
        index, nth, offset = record
        chat._stop_follow()

        def settle(ticks: int = 12, calm: int = 0) -> None:
            # 重排要好几轮才定稿：每轮按当时的真实位置纠一次，连续两轮不动才算稳。
            widget = self._same_record_widget(chat, index, nth)
            if widget is None:
                return
            delta = (widget.region.y - chat.region.y) - int(offset)
            if delta:
                chat.jump_to(max(0.0, chat.scroll_y + delta))
                calm = 0
            else:
                calm += 1
            if ticks > 1 and calm < 2:
                self.set_timer(0.05, lambda: settle(ticks - 1, calm))

        self.call_after_refresh(settle)

    def _same_record_widget(self, chat: ChatLog, index: int, nth: int):
        """按“记录下标 + 同下标里第几个控件”找回那一个控件。"""
        try:
            body = chat.query_one("#chat-body")
        except Exception:  # pragma: no cover - 聊天区还没组装好
            return None
        same = [
            item
            for item in body.children
            if getattr(item, "_history_index", None) is not None
            and int(item._history_index) == int(index)
        ]
        if same:
            return same[min(int(nth), len(same) - 1)]
        # 那一条被裁掉/撤销了：退到下标不小于它的第一条
        later = [
            item
            for item in body.children
            if getattr(item, "_history_index", None) is not None
            and int(item._history_index) >= int(index)
        ]
        return later[0] if later else None

    def _reset_history_view(self) -> None:
        self._ask_widget = None
        self._ask_request_id = ""
        self._compacting_line = None
        self._queue_card_widget = None
        self._goal_card_widget = None
        self._stream_md = None
        self._stream_offset = 0
        self._stream_frozen = []
        self._stream_frozen_upto = 0
        self._turn_text_streamed = False
        self._concise_card = None
        self._thinking_box = None
        self._thinking_static = None
        self._thinking_started = 0.0
        self._tool_rows = {}
        self._reset_subagent_view()

    def _build_history(
        self,
        build: _HistoryBuild,
        checkpoint_by_user: dict[int, Checkpoint],
        start: int = 0,
        end: int | None = None,
    ) -> None:
        items = self.view.history
        end = len(items) if end is None else min(end, len(items))
        start = max(0, min(start, end))
        if not build.concise and start == 0:
            rules_widget = self._rules_summary_widget()
            if rules_widget is not None:
                build.widgets.append(rules_widget)
        index = start
        while index < end:
            kind, content = items[index]
            mark = len(build.widgets)
            pending_mark = len(build.pending)
            if kind in ("rule", "skill"):
                # 来源已由顶部 Rules 行 / 摘要卡统一呈现，旧历史里的公告行不再重复
                build.last_kind = kind
                index += 1
                continue
            if kind == "shell_card":
                self._history_shell_card_entry(build, content)
            elif kind == "tool_diff":
                self._history_tool_diff_entry(build, content)
            elif kind == "execute_card":
                # 旧版 Execute 专属记录：新界面不再渲染包装层
                index += 1
                continue
            elif kind == "compaction":
                self._history_compaction_entry(build, content)
            elif kind == "changes":
                self._history_changes_entry(build, content)
            elif kind == "verifier_text":
                self._history_verifier_text_entry(build, content)
            elif kind == "subagent":
                self._history_subagent_entry(build, content)
            elif kind in DEBUG_KINDS:
                self._history_debug_entry(build, kind, content)
            elif kind == AUTO_FOLLOWUP:
                self._history_auto_followup_entry(
                    build, index, content, checkpoint_by_user
                )
            elif kind == USER:
                self._history_user_entry(build, index, content, checkpoint_by_user)
            else:
                self._history_reply_entry(build, kind, content)
            if len(build.pending) > pending_mark:
                # 这条记录进了积压：摘要卡将来代表 [pending_start, index] 这一段
                if build.pending_start is None:
                    build.pending_start = index
                build.pending_end = index + 1
            # 记下来源记录下标：向上翻页时按它精确裁掉视口外的尾部控件。
            for widget in build.widgets[mark:]:
                if getattr(widget, "_history_index", None) is None:
                    widget._history_index = index
            build.last_kind = kind
            index += 1
        if build.concise:
            checkpoint = (
                self._checkpoint_for(build.current_exchange)
                if build.current_exchange is not None
                else None
            )
            self._flush_pending(build, checkpoint)

    def _history_subagent_entry(
        self, build: _HistoryBuild, content: str
    ) -> None:
        """子代理内联行：重建（换主题/重连）后仍能点击进入子会话。"""
        data = _json_dict(content)
        if data is None:
            return
        subagent_id = str(data.get("id") or "")
        record = self._subagents.get(subagent_id) if subagent_id else None
        if subagent_id and record is None:
            record = dict(data)
            record.setdefault("transcript", [])
            self._subagents[subagent_id] = record
        row = SubagentRow(record or data, build.theme)
        build.widgets.append(row)
        if subagent_id:
            self._subagent_rows[subagent_id] = row

    @staticmethod
    def _apply_history_shell_state(card, data: dict) -> None:
        """把历史 shell 记录的状态与输出同步到卡片（新建与复用共用）。"""
        state = str(data.get("state") or "done")
        if state not in {"allowed", "denied", "done", "failed"}:
            state = "done"
        card.set_state(state)
        card.set_output(
            str(data.get("stdout") or ""),
            exit_code=int(data.get("exit_code", 0) or 0),
            failed=state == "failed",
            path=str(data.get("output_path") or ""),
            line_count=int(data.get("line_count", 0) or 0),
        )

    def _history_shell_card_entry(
        self, build: _HistoryBuild, content: str
    ) -> None:
        """shell 记录：简洁模式并入步骤摘要；开发者模式还原完整卡片。"""
        data = _json_dict(content)
        if data is None:
            return
        request_id = str(data.get("request_id") or "")
        if request_id and request_id == build.skip_shell_request:
            return
        if build.concise:
            build.pending.append(("shell_card", content))
            return
        existing = build.shell_cards.get(request_id) if request_id else None
        if existing is not None:
            # 同一次确认可能既有会话侧记录、又有本地即时记录：只保留后到的状态
            existing._payload.update(data)
            self._apply_history_shell_state(existing, data)
            return
        payload = dict(data)
        payload["readonly"] = True
        card = ShellPermissionCard(payload, build.theme, lambda _choice: None)
        card.can_focus = False
        self._apply_history_shell_state(card, data)
        build.widgets.append(card)
        if request_id:
            build.shell_cards[request_id] = card

    def _history_tool_diff_entry(
        self, build: _HistoryBuild, content: str
    ) -> None:
        """逐条 Edit / Write diff：用和实时同一个构造函数还原卡片。

        记录里带着当时那份 diff 正文、路径和时间，不再去取整轮 checkpoint
        的 diff——那样一轮只能挤出一张，还会把最后一次改动画到第一次头上。
        """
        if build.concise:
            # 简洁模式只有一张步骤汇总卡，不按逐条记录挂 diff 卡
            return
        data = _json_dict(content)
        if data is None:
            return
        diff_text = str(data.get("diff") or "")
        if not diff_text:
            return
        card = diff_card(
            diff_text,
            build.theme,
            clock=str(data.get("clock") or ""),
            path_hint=str(data.get("path") or ""),
        )
        if card is None:
            return
        build.widgets.append(card)

    def _history_compaction_entry(
        self, build: _HistoryBuild, content: str
    ) -> None:
        """压缩提示卡：和实时挂载的排版保持同一份。"""
        data = _json_dict(content)
        if data is None:
            return
        build.widgets.append(
            self._compaction_widget(
                str(data.get("summary") or ""),
                str(data.get("detail") or ""),
                build.theme,
            )
        )

    @staticmethod
    def _changes_checkpoint(raw: dict) -> Checkpoint:
        """changes 记录只存索引；老会话里是完整 checkpoint，这里两种都兼容。"""
        return Checkpoint(
            before=str(raw.get("before") or ""),
            after=str(raw.get("after") or ""),
            context_start=int(raw.get("context_start") or 0),
            history_start=int(raw.get("history_start") or 0),
            prompt=str(raw.get("prompt") or ""),
            created_at=str(raw.get("created_at") or ""),
            files=[str(item) for item in raw.get("files") or []],
            exchange_id=int(raw.get("exchange_id") or 0),
            additions=int(raw.get("additions") or 0),
            deletions=int(raw.get("deletions") or 0),
        )

    def _history_changes_entry(
        self, build: _HistoryBuild, content: str
    ) -> None:
        """整轮变更卡：与实时路径同一张可展开卡，不再按逐条卡降级成摘要行。"""
        if build.concise:
            # 简洁模式的 Changes 行由 checkpoint 汇总卡承载
            return
        data = _json_dict(content)
        if data is None:
            return
        raw = data.get("checkpoint")
        if not isinstance(raw, dict):
            return
        try:
            checkpoint = self._changes_checkpoint(raw)
        except (TypeError, ValueError):
            return
        if checkpoint.exchange_id:
            if checkpoint.exchange_id in build.rendered_changes:
                return
            build.rendered_changes.add(checkpoint.exchange_id)
        card = InlineDiffCard(checkpoint, build.theme)
        build.widgets.append(card)
        build.inline_diffs.append((checkpoint.exchange_id, card))

    def _history_verifier_text_entry(
        self, build: _HistoryBuild, content: str
    ) -> None:
        """验收者正文：归在 Verifier 角色下；缺少角色行时补一个。"""
        if build.last_kind != "verifier":
            build.widgets.append(self._verifier_label(build.theme))
        build.widgets.extend(self._make_block_widgets("verifier_text", content))

    def _history_debug_entry(
        self, build: _HistoryBuild, kind: str, content: str
    ) -> None:
        if build.concise:
            build.pending.append((kind, content))
            return
        # 思考单独折叠；工具 / 子代理每行一条，保持原始顺序
        if kind == "think":
            # 与实时路径同一个折叠组件：历史、实时、子页的折叠交互一致
            build.widgets.append(thinking_record(content, build.theme))
            return
        if kind in ("result", "error"):
            parsed = _parse_skill_record(content) if kind == "result" else None
            if parsed is not None:
                skill, seconds = parsed
                state = getattr(self, "_sources", None)
                size = state.skill_size(skill) if state is not None else 0
                build.widgets.append(
                    Static(
                        self._skill_line(skill, size, seconds, build.theme),
                        classes="tool-line",
                    )
                )
            else:
                build.widgets.append(
                    Static(
                        self._tool_line(content, kind == "result", build.theme),
                        classes="tool-line",
                    )
                )
            self._history_tool_card_entry(build, kind, content)
            return
        build.widgets.append(
            Static(
                self._event_line(kind, content, build.theme),
                classes="tool-line",
            )
        )

    def _history_tool_card_entry(
        self, build: _HistoryBuild, kind: str, content: str
    ) -> None:
        # 新会话每条 Edit/Write 都有自己的 tool_diff 记录，不再拿整轮 checkpoint
        # 在第一行 Edit done 上硬补一张（只有老会话才走这段兜底）。
        if (
            kind != "result"
            or build.current_exchange is None
            or build.current_exchange in build.tool_diff_exchanges
            or build.current_exchange in build.tool_card_done
            or not content.startswith(("Write done", "Edit done"))
        ):
            return
        checkpoint = self._checkpoint_for(build.current_exchange)
        card = (
            self._history_tool_card(checkpoint)
            if checkpoint is not None
            else None
        )
        if card is None:
            return
        build.widgets.append(card)
        build.tool_cards.append((build.current_exchange, card))
        build.tool_card_done.add(build.current_exchange)

    def _claim_turn_checkpoint(
        self,
        build: _HistoryBuild,
        index: int,
        prompt: str,
        checkpoint_by_user: dict[int, Checkpoint],
    ) -> int | None:
        """为一条回合开始记录认领对应的 checkpoint。"""
        exchange_id = None
        mapped = checkpoint_by_user.get(index)
        if mapped is not None and mapped in build.remaining:
            exchange_id = mapped.exchange_id
            build.remaining.remove(mapped)
        else:
            # 没按起点认领到：退一步按全局起点 / 原文匹配。滚掉的那几轮起点
            # 已经落到当前历史之外，不能被同名 prompt 借走，否则又是错位回滚。
            start = self.view.history_offset + index
            limit = self.view.history_offset + len(self.view.history)
            for position, checkpoint in enumerate(build.remaining):
                if checkpoint.history_start > limit:
                    continue
                if checkpoint.history_start == start or self._same_prompt(
                    prompt, checkpoint.prompt
                ):
                    exchange_id = checkpoint.exchange_id
                    build.remaining.pop(position)
                    break
        return exchange_id

    def _history_user_entry(
        self,
        build: _HistoryBuild,
        index: int,
        content: str,
        checkpoint_by_user: dict[int, Checkpoint],
    ) -> None:
        if build.concise and (build.pending or build.deferred):
            self._flush_pending(build)
        build.hidden_turn = False
        exchange_id = self._claim_turn_checkpoint(
            build, index, content, checkpoint_by_user
        )
        build.widgets.extend(self._make_block_widgets(USER, content, exchange_id))
        build.current_exchange = exchange_id
        # 记住当前用户回合在 widgets 里的起点；重建时整回合只能有一张摘要卡。
        build.turn_widget_start = len(build.widgets)

    def _history_auto_followup_entry(
        self,
        build: _HistoryBuild,
        index: int,
        content: str,
        checkpoint_by_user: dict[int, Checkpoint],
    ) -> None:
        """会话自动发起的轮次：画成独立块，不与用户消息共用视觉。"""
        if build.concise and (build.pending or build.deferred):
            self._flush_pending(build)
        data = auto_followup_data(content)
        build.hidden_turn = bool(data.get("hidden"))
        prompt = data.get("prompt") or data.get("followup") or ""
        exchange_id = self._claim_turn_checkpoint(
            build, index, prompt, checkpoint_by_user
        )
        if not build.hidden_turn:
            build.widgets.extend(
                self._make_block_widgets(AUTO_FOLLOWUP, content, exchange_id)
            )
        build.current_exchange = exchange_id
        build.turn_widget_start = len(build.widgets)

    def _history_reply_entry(
        self, build: _HistoryBuild, kind: str, content: str
    ) -> None:
        if build.concise and kind != ASSISTANT:
            # ask / queue / goal 等插在回合中间的块，先不结算摘要；统一延后，
            # 保证一次回答只生成一张 step 卡，而不是每个 ask 前都截断一张。
            build.deferred.extend(self._make_block_widgets(kind, content))
            return
        checkpoint = None
        if kind == ASSISTANT and build.current_exchange is not None:
            checkpoint = self._checkpoint_for(build.current_exchange)
        if (
            not build.concise
            and kind == ASSISTANT
            and checkpoint is not None
            and len(checkpoint.files) == 1
            and checkpoint.exchange_id not in build.tool_card_done
            and checkpoint.exchange_id not in build.changes_exchanges
            and checkpoint.exchange_id not in build.tool_diff_exchanges
        ):
            card = self._history_tool_card(checkpoint)
            if card is not None:
                build.widgets.append(card)
                build.tool_cards.append((checkpoint.exchange_id, card))
                build.tool_card_done.add(checkpoint.exchange_id)
        build.widgets.extend(self._make_block_widgets(kind, content))
        if kind == ASSISTANT and checkpoint is not None:
            if (
                checkpoint.files
                and not build.concise
                and len(checkpoint.files) > 1
                and checkpoint.exchange_id not in build.changes_exchanges
            ):
                diff_card = InlineDiffCard(checkpoint, build.theme)
                build.widgets.append(diff_card)
                build.inline_diffs.append((checkpoint.exchange_id, diff_card))

    def _build_concise_card(
        self,
        records: list[tuple[str, str]],
        checkpoint: Checkpoint | None = None,
        exchange_id: int | None = None,
    ) -> ConciseSummary:
        """把一轮历史过程还原成静态汇总卡（不展开、不放 shell 正文）。"""
        card = ConciseSummary(self.current_theme)
        card.exchange_id = exchange_id
        self._concise_card = card
        state = getattr(self, "_sources", None)
        if state is not None:
            card.set_rules(len(state.rules), state.rules_size)
        has_shell = any(kind == "shell_card" for kind, _ in records)
        latest_shell: dict[str, dict] = {}
        for record_kind, record_content in records:
            if record_kind != "shell_card":
                continue
            try:
                data = json.loads(record_content)
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            request_id = str(data.get("request_id") or "")
            if request_id:
                latest_shell[request_id] = data
        seen_shell: set[str] = set()
        for record_kind, record_content in records:
            if record_kind == "execute_card":
                # 旧版汇总记录不再单列 Execute，子调用已各自记录
                continue
            if record_kind == "shell_card":
                try:
                    data = json.loads(record_content)
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                request_id = str(data.get("request_id") or "")
                if request_id:
                    if request_id in seen_shell:
                        continue
                    seen_shell.add(request_id)
                    data = latest_shell.get(request_id, data)
                card.step()
                card.add_shell_record(data)
                continue
            if record_kind == "think":
                card.add_thinking(
                    len(record_content), count_step=True, text=record_content
                )
                continue
            ok = record_kind == "result"
            parsed = _parse_skill_record(record_content) if ok else None
            if parsed is not None:
                skill, seconds = parsed
                card.step()
                if state is not None:
                    state.mark_skill(skill, seconds)
                    size = state.skill_size(skill)
                else:
                    size = 0
                card.add_skill(skill, size, seconds)
                continue
            name = (
                record_content.split(" done")[0][:24]
                if ok
                else record_kind.title()
            )
            if has_shell and name in SHELL_TOOLS:
                # shell_card 已经承载了状态，旧的结果行不再重复计数
                continue
            card.step()
            card.add_tool(name, ok, record_content)
        duration = checkpoint.duration if checkpoint is not None else 0.0
        card.finish(duration)
        if checkpoint is not None and checkpoint.files:
            if len(checkpoint.files) == 1:
                # 单文件能还原具体路径，避免重启后只剩 “1 file +18 -2”
                card.add_diff(
                    checkpoint.files[0],
                    checkpoint.additions,
                    checkpoint.deletions,
                )
            else:
                card.set_changes(
                    len(checkpoint.files),
                    checkpoint.additions,
                    checkpoint.deletions,
                    checkpoint.files,
                )
        return card

    def _flush_pending(
        self, build: _HistoryBuild, checkpoint: Checkpoint | None = None
    ) -> None:
        if build.hidden_turn:
            # 隐形的自动续跑轮不出步骤卡，工具/思考记录也不单独堆到屏上。
            build.pending = []
            build.pending_start = None
            build.pending_end = 0
        if build.pending:
            exchange_id = (
                checkpoint.exchange_id
                if checkpoint is not None
                else build.current_exchange
            )
            card = self._build_concise_card(
                build.pending,
                checkpoint,
                exchange_id,
            )
            # 一张卡代表攒起来的那几条记录：只写“我代表哪一段”，页边界才对得上。
            # 不写的话卡片在屏上不存在（挂载区间看不见它），补页会一遍遍把它重挂。
            if build.pending_start is not None:
                card._history_index = int(build.pending_start)
                card._history_span = (
                    int(build.pending_start),
                    max(int(build.pending_start) + 1, int(build.pending_end)),
                )
            build.widgets.append(card)
            build.pending = []
            build.pending_start = None
            build.pending_end = 0
        if build.deferred:
            build.widgets.extend(build.deferred)
            build.deferred = []

    def _mount_history(
        self,
        body,
        build: _HistoryBuild,
        before=None,
        *,
        thinking_started: float = 0.0,
        live: bool = True,
    ) -> None:
        # 一次性挂载所有控件，避免逐个 mount 触发 N 次布局重排
        if build.widgets:
            body.mount_all(build.widgets, before=before)
        for exchange_id, inline_card in build.inline_diffs:
            self.run_worker(
                self._load_inline_diff(exchange_id, inline_card),
                exclusive=False,
            )
        for exchange_id, tool_card in build.tool_cards:
            self.run_worker(
                self._load_tool_card(exchange_id, tool_card),
                exclusive=False,
            )
        self._thinking_box = None
        self._thinking_static = None
        self._thinking_started = 0.0
        self._tool_rows = {}
        if not live:
            # 旧窗口里没有当前回合：思考、运行中的工具行、流式正文都不挂。
            return
        # 思考先于工具行开始：重建时也要先挂思考、再挂运行中的工具行，
        # 否则主题切换会把两行的先后顺序倒过来。
        if self.view.thinking:
            self._begin_thinking()
            if thinking_started:
                self._thinking_started = thinking_started
            self._update_thinking()
        self._restore_live_tool_rows(before=before)
        if self.view.stream_text:
            self._begin_stream()
