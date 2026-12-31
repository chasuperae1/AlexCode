"""多工作区标签页：一个工作区一个 daemon，标签切换只换连接与界面投影。

浏览器式标签：每个标签对应一个目录，各自连着自己的后台 daemon，所以
切走之后那个工作区仍然在跑；切回来时用一次 ``snapshot`` 把界面重新铺满。

键位（终端能可靠送到的部分）：
``Ctrl+T`` 新建 · ``Ctrl+W`` 关闭 · ``Alt+1…8`` 直选 · ``Alt+9`` 最后一个 ·
``Alt+←/→`` 前后切换。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from alex.config import ROOT, workspace_path
from alex.daemon.client import DaemonClient, LinkError
from alex.sound import chime
from alex.ui.facade import _facade
from alex.ui.state import _load_ui_state, _save_ui_state
from alex.ui.view_state import ChatViewState

# 能铺几个标签按终端实际宽度计算，放不下的收成 “+N”（点击可选择）。
# 上限只为避免一屏开十几个 daemon；到顶时给提示而不是静默拒绝
MAX_TABS = 8
# 标签名超过这个长度就截断；空间不够时会再逐步缩短，优先把标签排下
TAB_NAME_CHARS = 15
# 空间非常紧张时标题至少保留几个字符，再短就失去辨识度，改为折叠进 +N
MIN_TAB_NAME_CHARS = 6
# 标签行贴着窗口顶边，缩进两格后正好和框里的 meta 文本同列
TABBAR_INSET = 2


@dataclass
class WorkspaceTab:
    """一个工作区标签。``link`` 为 None 表示还没连上（恢复的历史标签）。

    一个标签同时只能有一条有效连接：``attach_lock`` 把建连、重连、关闭串行化，
    恢复和切换撞在一起时也不会各连一条、后完成的把先完成的挤掉。
    ``closing`` 在关闭的第一个 await 之前就立起来，建连那边看到它就不再挂回标签。
    """

    workspace: Path
    link: Any = None
    busy: bool = False
    # Subagents still working after the main reply ended. Kept separate from
    # ``busy`` so closing/running semantics of the main reply stay unchanged,
    # while the tab glyph/spinner can treat the workspace as still working.
    subagent_ids: set[str] = field(default_factory=set, repr=False)
    unread: bool = False
    need: bool = False
    failed: bool = False
    attach_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, repr=False, compare=False
    )
    closing: bool = False
    # 未结的接管请求挂在发起它的标签上：切走时收进这里，切回来再摆出来
    takeover: dict | None = None

    def short_name(self, limit: int = TAB_NAME_CHARS) -> str:
        """按给定字符上限截断标签名；布局时会动态收窄以放下更多标签。"""
        label = self.workspace.name or self.workspace.drive or str(self.workspace)
        limit = max(2, int(limit))
        return label if len(label) <= limit else label[: limit - 1] + "…"

    @property
    def name(self) -> str:
        return self.short_name()

    @property
    def working(self) -> bool:
        """Whether the workspace still has visible work (main reply or subagents)."""
        return self.busy or bool(self.subagent_ids)


def _usable(link: Any) -> bool:
    """这条连接还能直接用吗（测试里的假连接也走这一口径）。"""
    return link is not None and bool(getattr(link, "is_open", False))


async def _shutdown_link(link: Any) -> None:
    """关掉一条不再属于任何标签的连接；关不掉只说明它已经没了。"""
    close = getattr(link, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception:
        pass


class TabsMixin:
    """标签模型、标签行渲染、切换/新建/关闭与后台状态收集。"""

    # ------------------------------------------------------------------ 状态
    def _init_tabs_state(self) -> None:
        self._tabs: list[WorkspaceTab] = []
        self._tab_index = 0
        self._loading_tabs = False
        # 标签行的可点击区域（列区间 → 标签下标；-1 是 +，-2 是 +N）
        self._tab_hits: list[tuple[int, int, int]] = []
        self._tab_close_hits: list[tuple[int, int, int]] = []
        self._tab_new_hit: tuple[int, int] | None = None
        self._tab_more_hit: tuple[int, int] | None = None

        saved = _load_ui_state()
        paths: list[Path] = []
        for item in saved.get("ws_tabs") or []:
            try:
                path = Path(str(item)).expanduser()
            except (OSError, ValueError):
                continue
            if path.is_dir() and path not in paths:
                paths.append(path)
        current = workspace_path()
        if not paths:
            paths = [current]
        elif current not in paths:
            # 配置里的工作区永远有一个标签，否则启动后无处落脚
            paths.insert(0, current)
        try:
            active = int(saved.get("ws_tab_active") or 0)
        except (TypeError, ValueError):
            active = 0
        self._tabs = [WorkspaceTab(workspace=path) for path in paths]
        self._tab_index = min(max(active, 0), len(self._tabs) - 1)
        # 启动直接落在上次的活动标签上，不用先闪一下默认工作区
        self._workspace = str(self._tabs[self._tab_index].workspace) if self._tabs else ""

    def _active_tab(self) -> WorkspaceTab | None:
        if not self._tabs:
            return None
        index = min(max(self._tab_index, 0), len(self._tabs) - 1)
        return self._tabs[index]

    def _active_workspace(self) -> Path:
        tab = self._active_tab()
        return tab.workspace if tab is not None else workspace_path()

    def _save_tabs(self) -> None:
        _save_ui_state(
            ws_tabs=[str(tab.workspace) for tab in self._tabs],
            ws_tab_active=self._tab_index,
        )

    # ------------------------------------------------------------------ 渲染
    def _tab_glyph(self, tab: WorkspaceTab, active: bool) -> tuple[str, str]:
        """标签尾部的状态字形：只用文字色，不加背景块。

        在跑 → 盲文转圈；等你在选择/确认 → ``?``；跑完了还没看 → 实心圆点。
        """
        theme = self.current_theme
        if tab.need:
            return "?", f"bold {theme.warning}"
        if tab.working:
            frame = self._spinner_frames[
                self._spinner_index % len(self._spinner_frames)
            ]
            return frame, f"bold {theme.accent}"
        if tab.failed:
            return "✗", f"bold {theme.error}"
        if tab.unread and not active:
            return "●", theme.accent
        return "", ""

    def _tabbar_width(self) -> int:
        """标签行当前可用列数；控件尚未布局时退回 App 宽度，未知则返回 0。"""
        try:
            bar = self.query_one("#tabbar")
            width = int(bar.content_region.width or bar.size.width or 0)
            if width > 0:
                return width
        except Exception:
            pass
        try:
            return int(self.size.width)
        except Exception:
            return 0

    @staticmethod
    def _tab_label(
        index: int,
        tab: WorkspaceTab,
        active: bool,
        limit: int = TAB_NAME_CHARS,
    ) -> str:
        name = tab.short_name(limit)
        if active:
            return f" {index + 1} {name} "
        return f" {index + 1} {name}"

    def _tab_cell_width(
        self,
        index: int,
        tab: WorkspaceTab,
        closable: bool,
        limit: int = TAB_NAME_CHARS,
    ) -> int:
        active = index == self._tab_index
        width = cell_len(self._tab_label(index, tab, active, limit))
        glyph, _ = self._tab_glyph(tab, active)
        if glyph:
            width += 2
        if closable:
            width += 2
        return width

    def _fit_tabs(
        self, width: int, closable: bool
    ) -> tuple[int, int, int, int]:
        """按可用列数决定显示哪段标签，返回 (起始, 数量, 隐藏数, 标题上限)。

        先把最右侧空间用满：全部标签能放下时逐步缩短标题直到正好排下；
        实在放不下才折叠进 ``+N``，并优先保留当前活动标签。
        """
        total = len(self._tabs)
        if total == 0:
            return 0, 0, 0, TAB_NAME_CHARS
        show_plus = not self._no_daemon and total < MAX_TABS
        plus_width = 3 if show_plus else 0  # "  +"

        def used(start: int, count: int, overflow: bool, limit: int) -> int:
            widths = [
                self._tab_cell_width(index, self._tabs[index], closable, limit)
                for index in range(start, start + count)
            ]
            width_used = TABBAR_INSET + sum(widths)
            width_used += 2 * max(0, count - 1)
            if overflow:
                width_used += cell_len(f"  +{total - count}")
            return width_used + plus_width

        if width <= 0:
            return 0, total, 0, TAB_NAME_CHARS
        # 全显示优先：先尝试最长标题，放不下再逐字符收窄标题。
        for limit in range(TAB_NAME_CHARS, MIN_TAB_NAME_CHARS - 1, -1):
            if used(0, total, False, limit) <= width:
                return 0, total, 0, limit
        # 仍有隐藏：最大化可见数量；同数量下优先保留更长的标题。
        for count in range(total - 1, 0, -1):
            start = 0 if self._tab_index < count else self._tab_index - count + 1
            start = max(0, min(start, total - count))
            for limit in range(TAB_NAME_CHARS, MIN_TAB_NAME_CHARS - 1, -1):
                if used(start, count, True, limit) <= width:
                    return start, count, total - count, limit
        # 极窄终端也至少显示当前活动标签
        start = max(0, min(self._tab_index, total - 1))
        return start, 1, total - 1, TAB_NAME_CHARS

    def _tabs_text(self, width: int | None = None) -> Text:
        """画出标签行，同时记下每一段的列区间：鼠标点击靠它命中。

        ``width`` 是标签行可用列数；省略时读取当前控件宽度。标签不再固定
        只画前 5 个，而是按实际宽度尽量铺满，右侧空出来的空间会继续放标签。
        """
        theme = self.current_theme
        line = Text()
        hits: list[tuple[int, int, int]] = []
        close_hits: list[tuple[int, int, int]] = []
        self._tab_new_hit = None
        self._tab_more_hit = None
        self._tab_close_hits = []
        total = len(self._tabs)
        # 标签行在信息框外面，往里缩两格，和框里的 meta 文本对齐
        inset = TABBAR_INSET
        if inset:
            line.append(" " * inset)
        col = inset
        # 只有一个工作区时不给叉号：关掉它就没有界面了
        closable = total > 1
        if width is None:
            width = self._tabbar_width()
        start, count, hidden, limit = self._fit_tabs(width, closable)
        for position, index in enumerate(range(start, start + count)):
            tab = self._tabs[index]
            active = index == self._tab_index
            if position:
                line.append("  ")
                col += 2
            start_col = col
            label = self._tab_label(index, tab, active, limit)
            # 活动标签铺一条底色：别的标签都是灰字，当前这个是一块“亮片”
            if active:
                line.append(label, style=f"bold {theme.background} on {theme.accent}")
            else:
                line.append(label, style=theme.secondary)
            col += cell_len(label)
            glyph, style = self._tab_glyph(tab, active)
            if glyph:
                line.append(f" {glyph}", style=style)
                col += 2
            if closable:
                line.append(" ×", style=theme.secondary)
                close_hits.append((col, col + 2, index))
                col += 2
            hits.append((start_col, col, index))
        if hidden > 0:
            extra = f"  +{hidden}"
            self._tab_more_hit = (col, col + cell_len(extra))
            line.append(extra, style=theme.secondary)
            col += cell_len(extra)
        # 同进程模式没有后台会话，开不了第二个工作区，就不画这个开不出来的 +
        if not self._no_daemon and total < MAX_TABS:
            plus = "  +"
            self._tab_new_hit = (col, col + len(plus))
            line.append(plus, style=theme.secondary)
            col += len(plus)
        self._tab_hits = hits
        self._tab_close_hits = close_hits
        return line

    def _refresh_tabs_bar(self, width: int | None = None) -> None:
        # 首次 Resize 可能早于 on_mount 的主题注册，此时 current_theme 还是
        # textual-dark（background=None），不能提前渲染；on_mount 会补首刷。
        if getattr(self, "_themes_ready", True) is False:
            return
        try:
            bar = self.query_one("#tabbar")
        except Exception:  # 控件还没挂上（启动早期）
            return
        # 常驻：只有一个工作区时也显示，末尾的 + 是鼠标新建的入口
        bar.set_class(True, "-visible")
        bar.update(self._tabs_text(width))

    def _on_tabbar_click(self, event) -> None:
        """点 × 关掉那个标签；点标签切过去；点末尾 + 新建；点 +N 列出全部。"""
        if self._screen_stack_depth() > 1:
            return
        x = int(event.x)
        for start, end, index in self._tab_close_hits:
            if start <= x < end:
                self._close_tab_at(index)
                return
        for start, end, index in self._tab_hits:
            if start <= x < end:
                if index != self._tab_index:
                    self.run_worker(
                        self._activate_tab(index), group="tabs", exclusive=False
                    )
                return
        if self._tab_new_hit is not None:
            start, end = self._tab_new_hit
            if start <= x < end:
                self.action_new_tab()
                return
        if self._tab_more_hit is not None:
            start, end = self._tab_more_hit
            if start <= x < end:
                self._open_tab_picker()

    def _spinner_running(self) -> bool:
        """任一标签在跑就该推进动画帧，不看当前选中的是谁。"""
        if getattr(self, "_busy", False):
            return True
        return any(tab.working for tab in getattr(self, "_tabs", ()))

    def _tick_tabs_bar(self) -> None:
        """有标签在跑时按帧重画一次；由 ``_tick_spinner`` 统一驱动。"""
        if any(tab.working for tab in getattr(self, "_tabs", ())):
            self._refresh_tabs_bar()

    # ------------------------------------------------------------------ 连接
    def _tab_open(self, tab: WorkspaceTab) -> bool:
        """标签还在、没在关、应用也没在退：只有这时才值得把连接挂上去。"""
        return (
            not self._exiting
            and not tab.closing
            and tab in self._tabs
        )

    async def _attach_tab(
        self, tab: WorkspaceTab, resume: dict | None = None
    ) -> Any:
        """连上这个标签的 daemon，并保证同一标签只有一条有效连接。

        恢复、切换、重连以前各自在锁外 ``ensure_daemon()``：两路撞在一起时
        后完成的覆盖 ``tab.link``，先完成的没人关，还在往界面投事件。现在
        建连、注册回调、``startup()`` 全在标签自己的锁里，锁一直持有到握手
        完成；回调一律带着 ``(tab, link)``，旧连接的迟到消息按身份丢掉。
        """
        async with tab.attach_lock:
            if not self._tab_open(tab):
                return None
            if _usable(tab.link):
                return tab.link
            link = await _facade().ensure_daemon(
                ROOT, resume=resume, workspace=tab.workspace
            )
            # 建连期间标签可能已经被关掉、或应用正在退出：这条连接不挂回去
            if not self._tab_open(tab):
                await _shutdown_link(link)
                return None
            old = tab.link
            tab.link = link
            tab.failed = False
            # 活动标签先挂上 self.link：握手快照会立刻触发一次 describe 预取，
            # 没挂好就会走进“link 为 None → 重连”的分支
            if tab is self._active_tab():
                self.link = link
            link.on_event(lambda kind, data: self._on_tab_event(tab, link, kind, data))
            if isinstance(link, DaemonClient):
                link.on_close(lambda: self._on_tab_closed(tab, link))
                link.on_lost(lambda: self._on_tab_lost(tab, link))
            try:
                await link.startup()
            except BaseException:
                # 握手失败：别把半条连接留在标签和界面上
                if tab.link is link:
                    tab.link = None
                if self.link is link:
                    self.link = None
                await _shutdown_link(link)
                raise
            # 握手期间也可能被关掉：这条连接同样不能挂回标签
            if not self._tab_open(tab):
                if tab.link is link:
                    tab.link = None
                if self.link is link:
                    self.link = None
                await _shutdown_link(link)
                return None
            # 新连接就绪之后才拆旧的，续连令牌在调用方那里已经取走
            if old is not None and old is not link:
                await _shutdown_link(old)
            return link

    def _on_tab_event(
        self, tab: WorkspaceTab, link: Any, kind: str, data: dict
    ) -> None:
        """连接的事件入口：把来源连接一起带进调度，执行时再验身份。"""
        # 记一笔“已读但还没派发”：重连时用它判断续连令牌还准不准
        link._pending_ui = int(getattr(link, "_pending_ui", 0)) + 1
        try:
            self.call_later(self._dispatch_tab_event, tab, kind, data, link)
        except Exception:  # 事件循环已关闭
            self._dispatch_tab_event(tab, kind, data, link)

    def _dispatch_tab_event(
        self, tab: WorkspaceTab, kind: str, data: dict, link: Any = None
    ) -> None:
        """事件先落到标签自己的状态，再决定要不要画到界面上。

        前台标签过去只把事件交给聊天界面，而聊天界面更新的是全局
        ``self._busy``，标签徽标读的却是 ``tab.busy``：当前 Agent 明明在跑，
        标签却不转圈；切回来时还会沿用缓存值。状态投影必须跟标签绑定，
        前台后台走同一口径，只有“要不要重绘聊天区”才分前后台。

        ``call_later`` 会把回调推迟到下一帧，期间标签可能已经被切走、关掉，
        连接也可能已经被换掉：所以身份检查必须放在这里，而不是入队时。
        """
        if link is not None:
            link._pending_ui = max(0, int(getattr(link, "_pending_ui", 0)) - 1)
        if tab.closing or tab not in self._tabs or self._exiting:
            return
        if link is not None and tab.link is not link:
            # 旧连接退场后的迟到事件：不改徽标、不清状态、不触发重连
            return
        active = tab is self._active_tab()
        # 接管卡属于标签：后台标签也记下来，前台照旧画界面。
        if kind == "takeover_request":
            request_id = str(data.get("request_id") or "")
            if request_id and request_id in self._takeover_ended:
                # 已经收口的请求重投：不改当前登记，也不能把徽标重新点亮
                pass
            elif request_id:
                tab.takeover = dict(
                    data,
                    state=self._takeover_state_for(
                        request_id, str(data.get("state") or "waiting")
                    ),
                )
            else:
                tab.takeover = dict(data)
        elif kind == "takeover_card" and isinstance(tab.takeover, dict):
            if str(tab.takeover.get("request_id") or "") == str(
                data.get("request_id") or ""
            ):
                # 迟到的事件不能让卡片倒退：只按状态机往前推
                tab.takeover["state"] = self._takeover_advance(
                    str(data.get("request_id") or ""),
                    str(data.get("state") or "waiting"),
                )
        elif kind == "takeover_end" and isinstance(tab.takeover, dict):
            if str(tab.takeover.get("request_id") or "") == str(
                data.get("request_id") or ""
            ):
                tab.takeover = None
                # 后台不画界面，但这条请求的在途只读回查同样过期了：
                # 不然它迟到的结论还会把刚清掉的登记再写回来
                self._drop_takeover_query(str(data.get("request_id") or ""), tab)
        was_need = tab.need
        changed = self._sync_tab_state(tab, kind, data, active=active)
        if active:
            self._handle_event(kind, data)
        elif tab.need and not was_need:
            # 后台标签开始等你：只在真正变成“需要你”的那一下响一次
            chime("ask")
        if changed:
            self._refresh_tabs_bar()

    def _sync_tab_state(
        self, tab: WorkspaceTab, kind: str, data: dict, *, active: bool
    ) -> bool:
        """把一条会话事件投影成标签徽标状态，返回是否有变化。

        只改 ``tab`` 上的字段，不碰界面、不发声：前台由聊天界面处理，
        后台由调用方补一次提示。``busy`` 只认 ``status``：``reply_end`` 只是
        一条回复结束，队列里还有任务时后面马上会补一条 ``status(busy=True)``。
        """
        changed = False

        def set_flag(name: str, value: bool) -> None:
            nonlocal changed
            if getattr(tab, name) != value:
                setattr(tab, name, value)
                changed = True

        def set_subagents(ids: set[str]) -> None:
            nonlocal changed
            if tab.subagent_ids != ids:
                tab.subagent_ids = ids
                changed = True

        if kind == "status":
            busy = bool(data.get("busy"))
            set_flag("busy", busy)
            if busy:
                set_flag("unread", False)
            if str(data.get("phase") or "") == "failed":
                set_flag("failed", True)
        elif kind == "snapshot":
            payload = data.get("payload") if isinstance(data.get("payload"), dict) else data
            set_flag("busy", bool(payload.get("busy")))
            if isinstance(payload.get("subagents"), list):
                set_subagents(
                    {
                        str(item.get("id") or "")
                        for item in payload["subagents"]
                        if isinstance(item, dict)
                        and (
                            item.get("waiting")
                            or str(item.get("status") or "") == "running"
                        )
                        and item.get("id")
                    }
                )
            # 接管只认结构完整的未决请求：读不到不等于没有了，别替用户清掉
            set_flag("need", self._snapshot_need(payload, getattr(tab, "need", False)))
            set_flag("failed", str(payload.get("phase") or "") == "failed")
        elif kind == "subagent_start":
            subagent_id = str(data.get("id") or "")
            if subagent_id:
                set_subagents(set(tab.subagent_ids) | {subagent_id})
        elif kind == "subagent_end":
            subagent_id = str(data.get("id") or "")
            if subagent_id and subagent_id in tab.subagent_ids:
                set_subagents(set(tab.subagent_ids) - {subagent_id})
        elif kind == "history_reset":
            set_subagents(set())
        elif kind == "exchange_start":
            set_flag("busy", True)
            set_flag("unread", False)
            set_flag("failed", False)
        elif kind in {"confirm_request", "ask_request"}:
            set_flag("need", True)
        elif kind == "takeover_request":
            request_id = str(data.get("request_id") or "")
            if not request_id or request_id not in self._takeover_ended:
                set_flag("need", True)
        elif kind in {"confirm_end", "ask_end", "takeover_end"}:
            set_flag("need", False)
        elif kind == "goal_card":
            awaiting = str(data.get("phase") or "") in {
                "awaiting_confirmation",
                "clarifying",
            }
            set_flag("need", awaiting)
        elif kind == "reply_end":
            # 忙碌留给紧随其后的 status 收口；这里只把“等你”收掉并记未读。
            # 前台正在看，不算未读。
            set_flag("need", False)
            if not active:
                set_flag("unread", True)
        elif kind == "notice":
            if str(data.get("severity") or "") == "error":
                set_flag("failed", True)
        return changed

    def _on_tab_closed(self, tab: WorkspaceTab, link: Any) -> None:
        """连接自己关掉了；只有仍然是这条连接时才轮到它说话。"""
        if tab.link is not link:
            return
        tab.link = None
        if tab is self._active_tab():
            self._on_link_closed()

    def _on_tab_lost(self, tab: WorkspaceTab, link: Any) -> None:
        if tab.link is not link:
            return
        if tab is self._active_tab():
            # 保留这条连接，重连时要拿它的续连令牌
            self._on_link_lost(tab)
            return
        # 后台标签的连接断了：不动界面，切回来时再重连
        tab.link = None

    # ------------------------------------------------------------------ 切换
    def _screen_stack_depth(self) -> int:
        try:
            return len(self.screen_stack)
        except Exception:  # 还没挂到 App 上
            return 1

    async def _activate_tab(self, index: int, *, force: bool = False) -> None:
        target = self._tabs[min(max(index, 0), len(self._tabs) - 1)]
        if target is self._active_tab() and not force and self.link is not None:
            return
        if self._screen_stack_depth() > 1:
            # 设置页 / 目录选择器 / 审批弹窗盖在上面：先让用户处理完再切
            return
        if (
            self._permission_pending
            or self._ask_payload
            or self._goal_confirming
            or self._secret_payload
            or self._secret_use_request_id
        ):
            self.notify(
                "Answer the pending prompt first",
                severity="warning",
                timeout=3,
            )
            return
        if self._rewinding:
            self.notify(
                "Busy — wait for the restore to finish",
                severity="warning",
                timeout=2,
            )
            return
        # 先连上（此时它还不是活动标签，握手快照只更新徽标），再切投影：
        # 顺序反了的话旧标签的界面已经被清空，快照却还没到手，会闪一帧空白。
        # 建连统一走 _attach_tab：锁里已有可用连接就复用，不会再开第二条。
        try:
            link = await self._attach_tab(target)
        except (LinkError, OSError, asyncio.TimeoutError) as exc:
            target.failed = True
            self.notify(
                f"Cannot open {target.name}: {exc}",
                severity="error",
                timeout=6,
            )
            self._refresh_tabs_bar()
            return
        # 等握手的这段时间里标签可能被关掉，也可能已经被另一条强制切换抢走
        if link is None or not self._tab_open(target):
            return
        self._tab_index = self._tabs.index(target)
        self._save_tabs()
        self.link = link
        self._workspace = str(target.workspace)
        self._reset_session_view()
        # 上一张标签的接管锁必须跟着它的卡一起收走，否则 B 的输入被 A 锁住
        self._set_takeover_lock(False)
        try:
            data = await link.rpc("snapshot")
        except LinkError:
            await self._reconnect(resume=True, tab=target)
            link = target.link
            if not _usable(link):
                return
            data = await link.rpc("snapshot")
        # 回包晚到：界面已经属于别的标签或换过连接，这份快照只能丢掉
        if self.link is not link or target is not self._active_tab():
            return
        # 快照是权威：会话已经不再等待，就别把旧卡再摆回来。但“读不到”
        # 不是“没有了”——不完整的快照不许清掉登记，也不许无条件清徽标。
        if isinstance(data, dict) and "pending_takeover" in data:
            pending = self._pending_takeover_payload(data)
            target.takeover = dict(pending) if pending is not None else None
        self._apply_snapshot(data)
        target.unread = False
        if isinstance(data, dict):
            target.need = self._snapshot_need(data, target.need)
        self._refresh_tabs_bar()
        self._save_tabs()

    def _reset_session_view(self) -> None:
        """换标签前清掉上一个会话的界面投影，避免两个工作区的内容交织。"""
        self.view = ChatViewState()
        self._window_start = None
        self._window_end = None
        self._stream_offset = 0
        self._stream_frozen = []
        self._stream_frozen_upto = 0
        self._stream_md = None
        self._stream_dirty = False
        self._tool_args = {}
        self._tool_names = {}
        self._tool_rows = {}
        self._thinking_box = None
        self._thinking_static = None
        self._concise_card = None
        self._goal_card_widget = None
        self._queue_card_widget = None
        self._live_tool_data.clear()
        self._live_runs.clear()
        self._turn_text_streamed = False
        self._permission_card = None
        self._settings_cache = None
        # 屏上的接管卡只属于上一张标签：先收掉，别让 A 的卡跟到 B
        self._takeover_card = None
        self._takeover_card_id = ""
        self._takeover_payload = None
        self._takeover_request_id = ""
        self._takeover_pending = False
        self._takeover_owner = None

    def _tab_step(self, delta: int) -> None:
        if len(self._tabs) <= 1 or self._screen_stack_depth() > 1:
            return
        index = (self._tab_index + delta) % len(self._tabs)
        self.run_worker(self._activate_tab(index), group="tabs", exclusive=False)

    def action_tab_next(self) -> None:
        self._tab_step(1)

    def action_tab_prev(self) -> None:
        self._tab_step(-1)

    def action_select_tab(self, index: int) -> None:
        if not self._tabs or self._screen_stack_depth() > 1:
            return
        target = len(self._tabs) - 1 if index == 9 else index - 1
        self.run_worker(self._activate_tab(target), group="tabs", exclusive=False)

    # ------------------------------------------------------------------ 新建
    def action_new_tab(self) -> None:
        if self._screen_stack_depth() > 1:
            return
        if self._no_daemon:
            self.notify(
                "Tabs need the background session — restart without --no-daemon "
                "(just `python -m alex.tui`)",
                severity="warning",
                timeout=6,
            )
            return
        if len(self._tabs) >= MAX_TABS:
            self.notify(
                f"Tab limit reached ({MAX_TABS}) — close one first",
                severity="warning",
                timeout=4,
            )
            return
        from alex.screens.dir_picker import DirectoryPicker

        self.push_screen(
            DirectoryPicker(self._active_workspace()),
            self._on_new_tab_picked,
        )

    def _on_new_tab_picked(self, path: Path | None) -> None:
        if path is not None:
            self.run_worker(self._open_tab(path), group="tabs", exclusive=False)

    async def _open_tab(self, path: Path | str) -> None:
        """切到已有标签，或新开一个标签并切过去。"""
        try:
            target = Path(path).expanduser().resolve()
        except (OSError, ValueError) as exc:
            self.notify(f"Bad path: {exc}", severity="error", timeout=4)
            return
        if not target.is_dir():
            self.notify(f"Not a directory: {target}", severity="error", timeout=4)
            return
        for index, tab in enumerate(self._tabs):
            if tab.workspace == target:
                await self._activate_tab(index, force=True)
                return
        if len(self._tabs) >= MAX_TABS:
            self.notify(
                f"Tab limit reached ({MAX_TABS}) — close one first",
                severity="warning",
                timeout=4,
            )
            return
        self._tabs.append(WorkspaceTab(workspace=target))
        self._save_tabs()
        self._refresh_tabs_bar()
        await self._activate_tab(len(self._tabs) - 1, force=True)

    # ------------------------------------------------------------------ 关闭
    def action_close_tab(self) -> None:
        if self._screen_stack_depth() > 1:
            return
        self._close_tab_at(self._tab_index)

    def _close_tab_at(self, index: int) -> None:
        """关掉第 ``index`` 个标签：叉号点哪关哪，Ctrl+W 关当前。"""
        if self._screen_stack_depth() > 1:
            return
        if len(self._tabs) <= 1:
            self.notify("Last workspace — Ctrl+Q to quit", timeout=3)
            return
        if not 0 <= index < len(self._tabs):
            return
        tab = self._tabs[index]
        if tab.closing:
            return
        if tab.busy:
            # 直接拒绝：关闭一个还在跑的标签，用户多半只是想切走
            self.notify(
                f"{tab.name} is still running — Esc stops it, or switch away",
                severity="warning",
                timeout=4,
            )
            return
        # 先立关闭旗再排 worker：从这一刻起建连就不会再把连接挂回来
        tab.closing = True
        self.run_worker(self._close_tab(tab), group="tabs", exclusive=False)

    async def _close_tab(self, tab: WorkspaceTab) -> None:
        if tab not in self._tabs:
            return
        index = self._tabs.index(tab)
        was_active = tab is self._active_tab()
        # 第一个 await 之前就立旗：正在建连的那一路握手完会看见它，
        # 新拿到的连接会就地关掉，不会挂回一个已经不存在的标签
        tab.closing = True
        async with tab.attach_lock:
            link = tab.link
            tab.link = None
            await _shutdown_link(link)
        self._tabs.remove(tab)
        if index < self._tab_index:
            self._tab_index -= 1
        self._save_tabs()
        self._refresh_tabs_bar()
        if not was_active:
            # 关的是旁边的标签：当前界面不动，只把编号和落盘的状态收一下
            return
        self._tab_index = min(index, len(self._tabs) - 1)
        self._save_tabs()
        self._refresh_tabs_bar()
        await self._activate_tab(self._tab_index, force=True)

    # ------------------------------------------------------------------ 恢复
    async def _attach_restored_tabs(self) -> None:
        """启动后把上次开着的标签接回来看状态；没 daemon 的等切过去再起。"""
        from alex.config import daemon_file
        from alex.daemon.protocol import read_session_file

        for tab in list(self._tabs):
            if tab is self._active_tab() or _usable(tab.link):
                continue
            # 只有上次真的留下过 daemon 才值得连：连不上就不再为它拉起进程
            if read_session_file(daemon_file(tab.workspace)) is None:
                continue
            try:
                await self._attach_tab(tab)
            except Exception:
                tab.failed = True
        self._refresh_tabs_bar()

    def _open_tab_picker(self) -> None:
        """点 +N：弹出完整工作区标签列表，选中即切换（隐藏标签也能选）。"""
        from alex.screens.picker import PickerScreen

        choices: dict[str, int] = {}
        rows: list[tuple[str, bool]] = []
        for index, tab in enumerate(self._tabs):
            label = f"{index + 1}  {tab.name}  ·  {tab.workspace}"
            choices[label] = index
            rows.append((label, index == self._tab_index))

        def picked(label: str | None) -> None:
            if label is None:
                return
            index = choices.get(label)
            if index is not None and index != self._tab_index:
                self.run_worker(self._activate_tab(index), group="tabs", exclusive=False)

        if not hasattr(self, "push_screen"):
            self.notify(self._tabs_summary(), title="Workspaces", timeout=8)
            return
        self.push_screen(
            PickerScreen(
                "Workspaces",
                rows,
                "↑/↓ move · Enter switch · Esc cancel",
            ),
            picked,
        )

    def _tabs_summary(self) -> str:
        rows = []
        for index, tab in enumerate(self._tabs):
            state = "running" if tab.working else "idle"
            if tab.need:
                state = "needs you"
            elif tab.unread and index != self._tab_index:
                state = "unread"
            elif tab.failed:
                state = "failed"
            mark = "▎" if index == self._tab_index else " "
            rows.append(f"{mark}{index + 1} {tab.workspace}  [{state}]")
        return "\n".join(rows)
