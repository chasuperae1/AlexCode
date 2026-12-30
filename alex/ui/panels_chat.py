"""聊天滚动容器。"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Markdown, Static
from termui.widgets import SPINNER_FRAMES

from alex.ui.markdown import MarkdownStatic
from alex.ui.widgets import UserMessage
from alex.ui.activity import SubagentNotice, SubagentRow
from alex.ui.chat_blocks import block_css


class CompactionStatus(Static):
    """上下文压缩中的单行状态：复用 Settings 的盲文 spinner。"""

    def __init__(self) -> None:
        super().__init__(classes="compacting")
        self._frame = 0

    def on_mount(self) -> None:
        self._render_frame()
        self.set_interval(0.12, self._tick)

    def _tick(self) -> None:
        self._frame += 1
        self._render_frame()

    def _render_frame(self) -> None:
        theme = self.app.current_theme
        frame = SPINNER_FRAMES[self._frame % len(SPINNER_FRAMES)]
        line = Text()
        line.append(frame, style=f"bold {theme.accent}")
        line.append(" Compacting context…", style=theme.secondary)
        self.update(line)


class WindowEdge(Static):
    """窗口边界行：只在还有更早 / 更晚的历史没挂载时出现。"""

    def __init__(self, label: str, direction: str) -> None:
        super().__init__(label, classes=f"window-edge window-edge-{direction}")
        self.direction = direction


class CompactionBlock(Vertical):
    """上下文压缩卡：默认收成一行标题，点击 / Enter / Space 展开摘要全文。

    摘要动辄十几行，实时挂载时它会把正在追的对话顶走；历史里也占掉半屏，
    所以默认收起，只留“≡ Context compacted · 12k → 4k”这一行。
    """

    can_focus = True

    BINDINGS = [
        Binding("enter", "toggle_body", "Expand/collapse", show=False),
        Binding("space", "toggle_body", "Expand/collapse", show=False),
    ]

    def __init__(
        self,
        label: str,
        body: str,
        theme,
        *,
        width: int = 0,
        context=None,
    ) -> None:
        super().__init__(classes="compaction-block")
        self._theme = theme
        self._label = label
        self._collapsed = True
        self._title = Static(classes="compaction-title")
        self._body = (
            MarkdownStatic(
                body,
                classes="md compaction-body",
                app=None,
                width=width,
                context=context,
            )
            if body.strip()
            else None
        )
        self._sync()

    def compose(self) -> ComposeResult:
        yield self._title
        if self._body is not None:
            yield self._body

    def on_mount(self) -> None:
        self._sync()

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def action_toggle_body(self) -> None:
        if self._body is None:
            return
        at_bottom = False
        try:
            chat = self.app.query_one("#chat", ChatLog)
            at_bottom = chat.scroll_y >= chat.max_scroll_y - 2
        except Exception:
            chat = None
        self._collapsed = not self._collapsed
        self._sync()
        # 展开时正文长在标题下方：本来贴着底部的读者，要跟着往下挪一格，
        # 否则新长出来的摘要在屏幕外。
        if not self._collapsed and at_bottom and chat is not None:
            def reveal() -> None:
                chat.scroll_end(animate=False)

            self.call_after_refresh(reveal)

    def on_click(self, event) -> None:
        if self._body is None:
            return
        event.stop()
        self.focus()
        self.action_toggle_body()

    def _sync(self) -> None:
        has_body = self._body is not None
        marker = ("▸ " if self._collapsed else "▾ ") if has_body else ""
        text = Text()
        text.append(f"{marker}{self._label}", style=f"bold {self._theme.secondary}")
        self._title.update(text)
        if has_body:
            self._body.display = not self._collapsed
        self.set_class(not self._collapsed, "-expanded")


class ChatLog(VerticalScroll):
    """聊天区：增量挂载消息控件（Markdown 渲染），自动滚到底部。

    只更新正在流式输出的那一个控件，避免整段对话反复重排。
    """

    # 一格滚轮的步长与动画：终端滚轮事件是离散的，一次挪 2 行且不带动画，
    # 连续滚动时看起来就是“一格一格跳”。3 行 + 80ms 缓动，连续触发时
    # 目标位置会累加，视觉上是连续滑动而不是瞬移。
    WHEEL_STEP = 3
    WHEEL_DURATION = 0.08
    WHEEL_EASING = "out_cubic"
    # 历史重建 / 补页期间由应用接管视口，这里不要再触发“回到底部就跟随”。
    _suspend_scroll = False
    # 挂起标志的持有者：只有发起它的那次操作能解除。过期回调（旧的前插、
    # 旧的布局帧）看到标志已经换了主人就必须住手，否则会把新操作的挂起
    # 提前放掉，读者正被钉住的视口就重新交给贴底跟随。
    _suspend_owner: object | None = None
    # 读者眼前这一段（记录下标 + 同下标里第几个控件 + 相对视口顶的行号）：
    # 终端改宽高会让整段正文重排，行号全变，靠它把同一段正文找回来。
    _reading_anchor: tuple[int, int, int] | None = None
    # 正在前插补页时的“长高就补滚动”持有者与上一帧的高度基线。

    DEFAULT_CSS = """
    ChatLog {
        width: 1fr;
        height: 1fr;
        background: $background;
        padding: 1 1 0 1;
        scrollbar-size-vertical: 0;
    }
    ChatLog #chat-body {
        height: auto;
        width: 1fr;
    }

    ChatLog .user-bubble {
        background: $primary 18%;
        border: round $primary 18%;
        padding: 0 1;
        margin: 0;
    }
    ChatLog .user-bubble:hover {
        background: $primary 32%;
        border: round $primary 32%;
    }
    ChatLog .auto-followup {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
        padding: 0 1;
        background: transparent;
        border: round $accent 35%;
    }
    ChatLog .auto-followup.-open {
        padding: 0 1 1 1;
    }
    ChatLog .auto-followup:hover,
    ChatLog .auto-followup:focus {
        border: round $accent 70%;
    }
    ChatLog .auto-head {
        height: 1;
        width: 1fr;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    ChatLog .auto-text {
        height: auto;
        padding: 0 0 0 2;
        color: $foreground;
    }
    ChatLog .auto-foot {
        height: 1;
        width: 1fr;
    }
    ChatLog .auto-hint {
        width: 1fr;
        height: 1;
        color: $text-muted;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    ChatLog .auto-toggle {
        width: auto;
        height: 1;
        padding: 0 0 0 1;
        color: $text-muted;
    }
    ChatLog .auto-payload {
        display: none;
        height: auto;
        margin: 0;
        padding: 1 0 0 2;
        background: transparent;
        color: $text-muted;
    }
    ChatLog .auto-followup.-open .auto-payload {
        display: block;
    }
    ChatLog .compaction-title {
        padding: 0;
        color: $secondary;
        text-style: bold;
    }
    ChatLog .compaction-block {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
        padding: 0 1;
        border: round $secondary 25%;
    }
    ChatLog .compaction-block.-expanded {
        border: round $secondary 45%;
    }
    ChatLog .compaction-block:hover,
    ChatLog .compaction-block:focus {
        border: round $secondary 65%;
    }
    ChatLog .compaction-body {
        padding: 0 0 1 0;
        margin: 0 0 0 0;
    }
    ChatLog .turn-stats {
        background: $background;
        color: $text-muted;
        padding: 0;
        margin: 0 0 1 0;
        text-align: right;
    }
    ChatLog .window-edge {
        height: 1;
        color: $text-muted;
        background: $background;
        text-align: center;
        padding: 0;
        margin: 0 0 1 0;
    }
    ChatLog .window-edge:hover {
        color: $primary;
        text-style: underline;
    }
    ChatLog .ask-history {
        height: auto;
        padding: 0 0 0 2;
        margin: 0 0 1 0;
    }
    ChatLog .compacting {
        height: 1;
        margin: 0 0 1 0;
        padding: 0;
    }

    ChatLog .rule-summary CollapsibleTitle {
        color: $text-muted;
    }
    ChatLog .rule-summary CollapsibleTitle:hover,
    ChatLog .rule-summary CollapsibleTitle:focus {
        color: $foreground;
    }
    ChatLog .turn-summary CollapsibleTitle {
        color: $text-muted;
    }
    ChatLog .turn-summary CollapsibleTitle:hover,
    ChatLog .turn-summary CollapsibleTitle:focus {
        color: $foreground;
    }
    """ + block_css("ChatLog")

    def compose(self) -> ComposeResult:
        yield Vertical(id="chat-body")

    def on_mount(self) -> None:
        # 贴底交给框架的 scroll anchor：布局每长高一次就自动把视口钉到底部，
        # 用户一旦自己滚动（scroll_to 会 release_anchor）就不再跟随。
        # 之前自研的 100ms 跟随定时器会在用户上翻时反复把视口拽回底部。
        self.anchor(True)

    @property
    def is_following(self) -> bool:
        """是否仍在“新内容长出来就跟到底部”的跟随状态。"""
        return self.is_anchored and not self._anchor_released

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        # 用户自己滚回底部（或程序把视口放回底部）时重新挂上跟随，
        # 之后新内容继续自动贴底；停在中途则保持不动。
        super().watch_scroll_y(old_value, new_value)
        if (
            self.is_anchored
            and self._anchor_released
            and not self._suspend_scroll
            and new_value >= self.max_scroll_y - 1
            and self._no_newer_history()
        ):
            # 只有真的读到会话末尾才恢复跟随：翻历史时“这一屏的底”只是
            # 已挂载区间的底，后面还有更晚的记录，不能当成最新。
            self._anchor_released = False
        # 记录阅读锚点要等这一帧布局定下来：watch_scroll_y 触发时子控件的
        # region 还是上一帧的，当场量出来的是“滚之前”那一屏。
        self.call_after_refresh(self._remember_reading_anchor)

    def _remember_reading_anchor(self) -> None:
        """记住读者眼前这一段：改宽高重排后要靠它回到同一段正文。

        补页/重建正在改视口的中间态不记——那时候屏上内容还在动，
        记下来的是半途位置，恢复时反而把人放错地方。
        """
        if self._suspend_scroll:
            return
        probe = getattr(self.app, "_visible_record", None)
        if not callable(probe):
            return
        try:
            self._reading_anchor = probe(self)
        except Exception:  # pragma: no cover - 布局中途取不到就留上一次的
            pass

    def _check_anchor(self) -> None:
        """框架“滚到底就恢复跟随”的判定点：翻历史时这一屏的底不是会话末尾。

        只改这一处，不另屏蔽 watcher：真正的会话末尾、主动 Jump to latest
        仍然照框架原样恢复跟随。
        """
        if not self._no_newer_history():
            return
        super()._check_anchor()

    def _scroll_down_for_pointer(self, **_kwargs) -> bool:
        return self._wheel(1)

    def _scroll_up_for_pointer(self, **_kwargs) -> bool:
        return self._wheel(-1)

    def suspend(self, owner: object) -> None:
        """由 `owner` 接管视口；期间不自动重新挂上贴底跟随。"""
        self._suspend_scroll = True
        self._suspend_owner = owner

    def release(self, owner: object | None = None) -> None:
        """解除挂起。只解除 `owner` 自己那次；别人持有就什么都不做。"""
        if owner is not None and self._suspend_owner is not owner:
            return
        self._suspend_scroll = False
        self._suspend_owner = None

    def _wheel(self, direction: int) -> bool:
        """滚轮：按目标位置累加并做短缓动，连续滚动是连续位移。

        ``immediate=True`` 很关键：容器版的 ``scroll_to`` 默认延后到下一次
        刷新才真正滚动，每个滚轮事件都白白多等一帧，滑起来就是拖沓。

        已经贴在边界上还继续往同方向滚，就不再把目标位推出边界：先把这一
        下截住，再让应用去补相邻的一页。补页只往数据层和屏幕外的区域长，
        补完视口还在原处，读者接着滚就顺势读到新内容——像读一份连续文档，
        而不是每到边界都要先去找按钮。
        """
        if not self.allow_vertical_scroll:
            return False
        top = 0.0
        bottom = self.max_scroll_y
        pos = self.scroll_target_y
        here = float(self.scroll_y)
        at_top = here <= top or pos <= top
        at_bottom = here >= bottom - 0.5 or pos >= bottom - 0.5
        if direction < 0 and at_top:
            self._request_page("earlier")
        elif direction > 0 and at_bottom and not self.is_following and not self._no_newer_history():
            self._request_page("newer")
        target = max(top, min(bottom, pos + direction * self.WHEEL_STEP))
        self.scroll_to(
            y=target,
            animate=True,
            duration=self.WHEEL_DURATION,
            easing=self.WHEEL_EASING,
            immediate=True,
        )
        if direction > 0 and target >= self.max_scroll_y and self._no_newer_history():
            # 滚到底就重新挂上跟随：之后新内容继续自动贴底。已经贴底时
            # scroll_to 不会改 scroll_y，watch_scroll_y 也就不会触发。
            self._anchor_released = False
        return True

    def _no_newer_history(self) -> bool:
        """整段会话后面还有没有没挂上来的记录；不知道时按“没有”处理。"""
        probe = getattr(self.app, "is_at_history_end", None)
        if not callable(probe):
            return True
        try:
            return bool(probe())
        except Exception:  # pragma: no cover - 应用侧查询失败不能卡住滚轮
            return True

    def jump_to(self, y: float) -> None:
        """程序把视口放到某个位置：实际位置和动画目标一起改。

        只写 `scroll_y` 时 `scroll_target_y` 还停在老地方，下一格滚轮就
        从那个旧目标起算（前插补偿后“接着上滚又去取页”就是这么来的）。
        """
        target = max(0.0, float(y))
        self.scroll_to(y=target, animate=False, immediate=True)

    def _request_page(self, direction: str) -> None:
        """到边界后请求相邻页；补页失败或已在补都只当没发生。"""
        handler = getattr(
            self.app,
            "ensure_earlier_page" if direction == "earlier" else "ensure_newer_page",
            None,
        )
        if handler is not None:
            handler()

    def on_resize(self, event) -> None:
        # 聊天区宽度是 Markdown 排版的唯一来源：布局定下来后写进渲染上下文，
        # 块跟着统一重排（同一宽度同一份源文本只会解析一次）。
        self.call_after_refresh(self.sync_render_width)
        # 改宽高之后整段正文重排，行号全变：把读者正在看的那一段放回视口。
        handler = getattr(self.app, "_rehold_reading_anchor", None)
        if callable(handler):
            self.call_after_refresh(handler)

    def sync_render_width(self) -> None:
        try:
            body = self.query_one("#chat-body")
        except Exception:  # compose 还没完成
            return
        context = getattr(self.app, "render_context", None)
        if context is None:
            return
        context.set_width(int(body.content_region.width or body.size.width or 0))

    def clear(self, keep=None) -> None:
        """清空聊天区；``keep`` 指定的控件原地保留（未决权限卡等）。"""
        body = self.query_one("#chat-body")
        doomed = [
            child
            for child in body.children
            if not (keep is not None and child is keep)
        ]
        if doomed:
            # 一块一块 remove 会让容器重排 N 次；成批摘掉，重建时少卡几十毫秒。
            body.remove_children(doomed)

    def on_click(self, event) -> None:
        if isinstance(event.widget, WindowEdge):
            event.stop()
            handler = getattr(
                self.app,
                "load_earlier_history"
                if event.widget.direction == "earlier"
                else "load_newer_history",
                None,
            )
            if handler is not None:
                handler()
            # 点击聊天区会把焦点交给 ChatLog，用户接着打字就落不到输入框；
            # 翻页是浏览动作，交还焦点才符合预期。
            focus = getattr(self.app, "_restore_prompt_focus", None)
            if focus is not None:
                self.call_after_refresh(focus)
        elif isinstance(event.widget, UserMessage):
            event.stop()
            handler = getattr(self.app, "open_message_actions", None)
            if handler is not None:
                handler(event.widget)
        elif isinstance(event.widget, (SubagentRow, SubagentNotice)):
            event.stop()
            handler = getattr(self.app, "open_subagent", None)
            if handler is not None:
                handler(event.widget.subagent_id)

    def add_static(self, renderable, classes: str = "") -> Static:
        widget = Static(renderable, classes=classes)
        self._mount(widget)
        return widget

    def add_markdown(self, content: str) -> Markdown:
        widget = Markdown(content, classes="md")
        self._mount(widget)
        return widget

    def add_widget(self, widget) -> None:
        self._mount(widget)

    def _mount(self, widget) -> None:
        # 贴底不需要在这里手动做：ChatLog 还处于 anchor 状态时，框架在
        # 下一次布局就把视口钉到新的底部；用户已经滚开（anchor 被 release）
        # 时则保持当前位置，不会像以前那样每挂一块控件就把读者拽回底部。
        self.query_one("#chat-body").mount(widget)

    def pin_bottom(self) -> None:
        """外部（历史重建等）请求贴底。"""
        self.anchor(True)

    def follow_bottom(self) -> None:
        """贴底并持续跟随：交给框架 anchor，高度分几帧长出来也会跟上。"""
        self._stop_follow()
        self.anchor(True)

    def _stop_follow(self) -> None:
        """解除贴底跟随，把视口交给调用方。"""
        self.release_anchor()

    def stop_follow(self) -> None:
        """外部要自己摆弄历史窗口时先停掉贴底跟随。

        跟随状态下每帧布局都会把视口钉回底部；翻历史时一边前插补滚动、
        一边被拽回底部，读者就会感觉“划不动、一松手又被拉走”。
        """
        self._stop_follow()

