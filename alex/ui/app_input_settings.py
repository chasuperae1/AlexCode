"""AlexApp 的输入与命令：快捷键动作、队列、粘贴、发送、权限、设置、斜杠命令。"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from rich.text import Text
from textual.widgets import Static

from alex.daemon.client import LinkError
from alex.settings import DeleteOutcome, SettingsData, SettingsScreen
from alex.ui.state import _save_ui_state


class InputSettingsMixin:
    """设置页打开、加载与显示模式切换。"""

    def _open_settings(self) -> None:
        self._start_settings_spinner()
        # 设置页单独占一个 worker group：默认组里可能正挂着权限确认
        # （_ask_confirm 在等用户点 Allow/Deny）。用 exclusive=True 放在默认组
        # 会把它一起取消，简洁模式的 finally 会直接摘掉权限卡；拆组后互不干扰。
        self.run_worker(
            self._open_settings_async(), exclusive=True, group="settings"
        )

    def _start_settings_spinner(self) -> None:
        """Settings 文字左侧显示加载指示，和对话中的 spinner 同款。"""
        spinner = self.query_one("#settings-spinner", Static)
        self._settings_spinner_widget = spinner
        self._settings_spinner_frame = 0
        spinner.update(self._settings_spinner_text())
        spinner.display = True
        if self._settings_spinner_timer is None:
            self._settings_spinner_timer = self.set_interval(
                0.12, self._tick_settings_spinner
            )

    def _settings_spinner_text(self) -> Text:
        frame = self._spinner_frames[
            self._settings_spinner_frame % len(self._spinner_frames)
        ]
        return Text(frame, style=f"bold {self.current_theme.accent}")

    def _tick_settings_spinner(self) -> None:
        # 设置弹层挂载期间 active screen 已切走；用启动时拿到的控件引用，
        # 不能每次都 query_one 当前 screen。
        spinner = getattr(self, "_settings_spinner_widget", None)
        if spinner is None or not spinner.is_mounted:
            return
        self._settings_spinner_frame += 1
        spinner.update(self._settings_spinner_text())

    def _stop_settings_spinner(self) -> None:
        if self._settings_spinner_timer is not None:
            self._settings_spinner_timer.stop()
            self._settings_spinner_timer = None
        spinner = getattr(self, "_settings_spinner_widget", None)
        if spinner is not None:
            spinner.display = False

    async def _open_settings_async(self) -> None:
        started = time.monotonic()
        if self.link is None:
            self._stop_settings_spinner()
            return
        # 预取的 describe 直接复用，点击后只差一次弹窗挂载
        data = self._settings_cache
        if data is None:
            try:
                data = await self._rpc("describe")
            except Exception as exc:
                self._stop_settings_spinner()
                self.notify(
                    f"Cannot open settings: {exc}",
                    severity="error",
                    timeout=5,
                )
                return
            self._settings_cache = data
        screen = SettingsScreen(
            SettingsData.from_payload(
                data, display_mode=getattr(self, "_display_mode", "developer")
            ),
            on_visibility_change=self._set_agent_visibility,
            on_display_mode_change=self._set_display_mode,
            on_lessons_change=self._set_lessons_enabled,
            on_delete=self._delete_settings_item,
            theme=str(getattr(self, "theme", "")),
        )
        # 数据往往瞬间到手，保底展示一小段时间，让加载指示肉眼可见
        remain = 0.35 - (time.monotonic() - started)
        if remain > 0:
            await asyncio.sleep(remain)
        self._settings_open = True
        self._settings_screen = screen
        closed = asyncio.get_running_loop().create_future()

        def _on_closed(result: Any) -> None:
            if not closed.done():
                closed.set_result(result)

        try:
            await self.push_screen(screen, callback=_on_closed)
            # 等设置页真正挂载完成再停 spinner；挂载期间定时器继续推进，
            # 不再提前停在某一帧。
            self._stop_settings_spinner()
            changed = await closed
        finally:
            self._stop_settings_spinner()
            self._settings_open = False
            self._settings_screen = None
        # 关页后若立刻 rebuild_agent，必须等仍在写的开关请求落盘，
        # 否则新装配的 prompt / guard 可能读到切换前的旧值。
        save_tasks = list(getattr(self, "_settings_save_tasks", ()))
        if save_tasks:
            await asyncio.gather(*save_tasks, return_exceptions=True)
        # 删除是就地刷新，不再关页重开；离开时只把类别汇总起来重建 agent
        pending = set(screen.deleted_kinds)
        if changed:
            pending |= screen.changed_kinds
        # 设置页开着时切过主题：聊天区被盖住，重建推迟到这里做一次
        themed = bool(getattr(self, "_theme_rebuild_pending", False))
        self._theme_rebuild_pending = False
        # 改动类设置（主题变量 / 字号 / 技能可见性）会让缓存里的渲染结果失效
        context = getattr(self, "render_context", None)
        if pending and context is not None:
            context.invalidate()
        # 没有改动时不重建聊天区。只开关设置页就全量重建，会把仅存在于
        # 当前界面的中间 assistant 文本、已作答 ask 行冲掉（history 里未必
        # 都有对应记录）。
        if pending or themed:
            self._render_history()
            if themed and getattr(self, "_subagent_view_open", False):
                self._retheme_subagent_board()
        elif self.view.thinking:
            # 不重建聊天区时，Textual 的 Collapsible 正文可能停留在弹层
            # 关闭前的一帧；主动把当前思考正文重绘一次。
            self._update_thinking()
        self._refresh_meta_line()
        # 设置弹层关闭后把键盘焦点交还主输入框，避免继续输入时落进
        # Settings 按钮或答题卡的自定义输入。
        self._restore_prompt_focus()
        # 关闭后数据可能已变：清缓存并后台刷新，下次打开依旧秒开
        self._settings_cache = None
        self.run_worker(self._prefetch_settings(), exclusive=False)
        if not pending:
            return
        kinds = pending
        if kinds == {"preference"}:
            # 只改了显示模式：已即时写入 UI 偏好，无需触碰 daemon
            self.notify("Display mode saved", timeout=3)
        elif kinds <= {"skill", "rule", "memory"}:
            # 技能 / 规则 / 记忆都进提示词：重建 agent 即可，不必重启 MCP
            try:
                await self._rpc("rebuild_agent")
                self._refresh_sources()
                self.notify("Applied settings changes", timeout=3)
            except Exception as exc:
                self.notify(
                    f"Apply failed: {exc}", severity="error", timeout=6
                )
        else:
            await self._reload()

    async def _delete_settings_item(self, request: dict) -> DeleteOutcome:
        """删除一条规则 / 技能 / 记忆，并回一份新的 describe 供设置页就地刷新。

        删除请求带 ``op_id``：断链重试由服务端幂等表去重，不会删第二次。
        删除成功但刷新失败时单独返回 ``refresh_failed``，界面据此禁用旧列表，
        不能把"删掉了"和"列表没更新"混成一句失败提示。
        """
        kind = str(request.get("kind") or "")
        op_id = str(request.get("op_id") or uuid.uuid4().hex)
        if kind == "rule":
            method = "delete_rule"
            params: dict[str, Any] = {
                "scope": str(request.get("scope") or ""),
                "name": str(request.get("name") or ""),
                "op_id": op_id,
            }
        elif kind == "skill":
            method = "delete_skill"
            params = {
                "scope": str(request.get("scope") or ""),
                "relative_path": str(request.get("relative_path") or ""),
                "op_id": op_id,
            }
        elif kind.startswith("memory_"):
            method = "delete_memory"
            params = {
                "kind": kind.removeprefix("memory_"),
                "name": request.get("name"),
                "version": request.get("version"),
                "block": request.get("block"),
                "op_id": op_id,
            }
        else:
            raise ValueError(f"Unknown delete kind: {kind}")

        try:
            await self._rpc(method, **params)
        except LinkError as exc:
            # 被拒绝（stale）或结果未知时顺手刷新：界面能立刻看到真实状态
            payload = await self._describe_quietly()
            if exc.code == "delete_stale":
                return DeleteOutcome("stale", payload, str(exc))
            if getattr(exc, "unknown", False):
                return DeleteOutcome("unknown", payload, str(exc))
            raise
        payload = await self._describe_quietly()
        if payload is None:
            # 文件已经删掉了，只能说删除成功、列表没刷新到
            return DeleteOutcome("refresh_failed")
        return DeleteOutcome("ok", payload)

    async def _describe_quietly(self) -> dict | None:
        """拉一份新的 describe；失败就返回 None，让调用方自己决定怎么报。"""
        try:
            data = await self._rpc("describe")
        except Exception:
            return None
        self._settings_cache = data
        return data

    async def _prefetch_settings(self) -> None:
        """空闲时预先拉取设置页数据，点击 Settings 时无需等待。"""
        if self.link is None:
            return
        try:
            self._settings_cache = await self._rpc("describe")
        except Exception:
            self._settings_cache = None

    def _set_agent_visibility(self, kind: str, item: str, visible: bool) -> None:
        """设置页开关：写入交给后台 worker，失败只提示、不让应用退出。

        以前这里直接 ``run_worker(self._rpc(...))``：保存失败抛出的异常没人
        接，Textual 的 Worker 默认 ``exit_on_error=True``，整个程序就闪退了。
        """
        if self.link is None:
            return
        self.run_worker(
            self._apply_visibility(kind, item, visible),
            group="settings-visibility",
            exit_on_error=False,
        )

    def _visibility_lock(self) -> asyncio.Lock:
        """开关请求的串行锁（按需创建，绑定在当前事件循环上）。"""
        lock = getattr(self, "_settings_visibility_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._settings_visibility_lock = lock
        return lock

    async def _apply_visibility(
        self, kind: str, item: str, visible: bool
    ) -> None:
        """写一次开关；失败时提示用户并把设置页拨回磁盘上的真实状态。"""
        async with self._visibility_lock():
            try:
                await self._rpc(
                    "set_visibility", kind=kind, item=item, visible=visible
                )
            except Exception as exc:
                # 本地链路会原样抛 SessionError，远程链路抛 LinkError：
                # 一律接住，不能让异常冒到 worker 里把应用带退出。
                self.notify(
                    f"Could not save {kind} setting: {exc}",
                    severity="error",
                    timeout=6,
                )
                await self._resync_settings_screen()

    def _set_lessons_enabled(self, enabled: bool) -> None:
        """设置页 Lesson memory 开关：写入放到后台任务，关页时等它完成。"""
        if self.link is None:
            return
        task = asyncio.create_task(self._apply_lessons_enabled(enabled))
        tasks = getattr(self, "_settings_save_tasks", None)
        if tasks is None:
            tasks = self._settings_save_tasks = set()
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _apply_lessons_enabled(self, enabled: bool) -> None:
        async with self._visibility_lock():
            try:
                await self._rpc("set_lessons_enabled", enabled=enabled)
            except Exception as exc:
                self.notify(
                    f"Could not save lessons setting: {exc}",
                    severity="error",
                    timeout=6,
                )
                await self._resync_settings_screen()

    async def _resync_settings_screen(self) -> None:
        """按磁盘真实状态刷新仍开着的设置页（开关拨回去）。"""
        screen = getattr(self, "_settings_screen", None)
        if screen is None:
            return
        payload = await self._describe_quietly()
        if payload is None:
            return
        try:
            await screen.apply_payload(payload)
        except Exception:
            # 界面已经关了或正在卸载：真实状态下次打开设置页自然会对上
            pass

    def _set_display_mode(self, mode: str) -> None:
        """切换交互区显示模式：只存 TUI 偏好，下一轮渲染时生效。"""
        mode = "concise" if str(mode) == "concise" else "developer"
        if mode == getattr(self, "_display_mode", "developer"):
            return
        self._display_mode = mode
        _save_ui_state(display_mode=mode)
