"""AlexApp 的界面外围：主题、任务与进度、目标卡、模型选择、命令面板。"""

from __future__ import annotations

from rich.style import Style as RichStyle
from rich.text import Text
from textual.screen import ModalScreen
from textual.widgets import Collapsible, Static

from alex.screens.picker import PickerScreen
from alex.sound import chime
from alex.ui.activity import MIN_VISIBLE_SECONDS, format_duration
from alex.ui.constants import PROMPT_PLACEHOLDER
from alex.ui.panels import GoalCard
from alex.ui.sources import load_sources
from alex.ui.themes import theme_label
from alex.ui.widgets import PromptInput

from alex.ui.app_chrome_theme import ChromeThemeMixin
from alex.ui.app_chrome_palette import ChromePaletteMixin

# /submodel 弹窗里“不单独配”的那一档：子代理跟着主模型走
_INHERIT_LABEL = "Same as main model"


class ChromeMixin(ChromeThemeMixin, ChromePaletteMixin):
    """界面外围：主题、任务与进度、目标卡、模型选择、命令面板。"""


    def action_toggle_debug(self) -> None:
        """Ctrl+O 展开/收起最近一段思考。"""
        boxes = list(self.query(Collapsible))
        if boxes:
            boxes[-1].collapsed = not boxes[-1].collapsed


    def _refresh_tasks_ui(self, data: dict) -> None:
        bar = self.query_one("#tasks", Static)
        if not data.get("visible"):
            bar.set_class(False, "-visible")
            return
        bar.update(str(data.get("summary", "")))
        bar.set_class(True, "-visible")

    def _set_progress(self, data: dict) -> None:
        """输入框左上角的一行进度，目标与队列共用。"""
        try:
            tag = self.query_one("#progress-tag", Static)
        except Exception:
            return
        text = str(data.get("text") or "")
        tone = str(data.get("tone") or "primary")
        classes = ("-warn", "-ok", "-bad", "-muted")
        if not text:
            tag.update("")
            tag.set_class(False, "-visible", *classes)
            return
        tag.update(Text(text))
        for name in classes:
            tag.set_class(name == f"-{tone}", name)
        tag.set_class(True, "-visible")

    def _apply_goal_card(self, data: dict) -> None:
        terminal = {"passed", "stopped", "impossible", "failed", "cancelled"}
        phase = str(data.get("phase") or "")
        if phase not in terminal:
            self._goal_phase = phase
        self._goal_confirming = phase == "awaiting_confirmation"
        # 目标卡转到“等你确认/等你选细节”时提醒一次
        needs_you = phase in {"awaiting_confirmation", "clarifying"}
        if needs_you and not self._goal_needs_you:
            chime("ask")
        self._goal_needs_you = needs_you
        card = self._goal_card_widget
        if card is None:
            card = GoalCard(data, self.current_theme)
            self._append_widget(card)
            self._goal_card_widget = card
        else:
            card.update_payload(data, self.current_theme)
        if str(data.get("phase") or "") in terminal:
            self._goal_card_widget = None
        if phase in {"understanding", "clarifying"} or self._goal_confirming:
            placeholder = {
                "understanding": "Understanding your request…",
                "clarifying": "Select additional details below…",
            }.get(phase)
            if placeholder is None:
                placeholder = (
                    "Edit the goal and press Enter to confirm again…"
                    if self._goal_editing
                    else "Waiting for goal confirmation…"
                )
            try:
                prompt = self.query_one("#prompt", PromptInput)
                prompt.disabled = not self._goal_editing
                prompt.placeholder = placeholder
            except Exception:  # 卡片可能已卸载，忽略查询失败
                pass

    def _enter_verifier(self) -> None:
        """验收开始：另起 Verifier 角色行，后续内容缩进显示。"""
        self._goal_phase = "verifying"
        if self._verifier_mode:
            return
        self._close_stream_block()
        self._verifier_mode = True
        self._append_widget(self._verifier_label())

    def _exit_verifier(self) -> None:
        """验收结束、进入下一轮执行：恢复 Alex 角色与正文块。"""
        self._goal_phase = "executing"
        if not self._verifier_mode:
            return
        self._close_stream_block()
        self._verifier_mode = False

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        # 前台标签的徽标也要跟着自己的会话走：以前只在后台事件里写 tab.busy，
        # 当前 Agent 在跑时标签反而不转圈，切走再切回来还是旧值。
        tab = self._active_tab() if getattr(self, "_tabs", None) else None
        if tab is not None and tab.busy != busy:
            tab.busy = busy
            if busy:
                tab.unread = False
            self._refresh_tabs_bar()
        if not busy:
            self._stop_armed = False
            self._stopping = False
        self._refresh_meta_line()

    def _set_queue_confirming(self, active: bool, total: int = 0) -> None:
        """切换确认阶段：锁定输入框，并恢复提示文案。"""
        was = self._queue_confirming
        self._queue_confirming = active
        if active and not was:
            # 队列进入“按 enter 才开始”的等待态，也算需要你操作
            chime("ask")
        if active:
            self._queue_total = total
        else:
            self._queue_armed = False
            if self._queue_card_widget is not None:
                self._queue_card_widget.set_armed(False)
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except Exception:
            return
        prompt.disabled = active
        prompt.placeholder = (
            "Waiting for confirmation…" if active else PROMPT_PLACEHOLDER
        )

    def _workspace_line(self):
        """Idle: workspace path. Busy: only the spinner + Esc hint."""
        if self._queue_confirming:
            theme = self.current_theme
            count = self._queue_total
            suffix = "task" if count == 1 else "tasks"
            if self._queue_armed:
                return Text(
                    "tasks will be cleared · esc again to discard · enter to start",
                    style=f"bold {theme.warning}",
                )
            return Text(
                f"{count} {suffix} ready · enter to start · esc to cancel",
                style=theme.secondary,
            )
        if not self._busy:
            return f"Workspace: {self._workspace} · {theme_label(self.theme)}"
        frame = self._spinner_frames[self._spinner_index % len(self._spinner_frames)]
        if self._stopping:
            label = "stopping…"
        elif self._stop_armed:
            label = "press esc again to confirm"
        else:
            label = "press esc to stop"
        if self._goal_phase:
            label = f"{self._goal_phase} · {label}"
        theme = self.current_theme
        line = Text()
        line.append(frame, style=f"bold {theme.accent}")
        line.append(
            f" {label}",
            style=f"bold {theme.warning}"
            if self._stop_armed or self._stopping
            else theme.secondary,
        )
        return line

    def _set_meta_fields(self, data: dict | None) -> None:
        """保存顶栏可点击项的结构化身份，旧格式缺失时退回纯文本。"""
        source = data if isinstance(data, dict) else {}
        self._meta_fields = {
            key: str(source.get(key) or "")
            for key in ("model", "reasoning", "permission", "subagent")
        }

    def _meta_text(self) -> Text:
        """顶栏 meta：模型/推理强度/权限/子代理强度分段可点，其余保持纯文本。"""
        base = self._meta_base
        fields = getattr(self, "_meta_fields", {}) or {}
        model = fields.get("model") or ""
        reasoning = fields.get("reasoning") or ""
        permission = fields.get("permission") or ""
        subagent = fields.get("subagent") or ""
        if not model:
            return Text(base)
        parts = [model]
        if reasoning:
            parts.append(reasoning)
        if permission:
            parts.append(permission)
        if subagent:
            parts.append(f"sub {subagent}")
        prefix = " · ".join(parts)
        # 只装饰服务端当前生成的文案；测试或旧快照直接塞 _meta_base 时原样显示
        if not base.startswith(prefix):
            return Text(base)
        text = Text()
        text.append(model, style=RichStyle(meta={"action": "model"}))
        if reasoning:
            text.append(" · ")
            text.append(reasoning, style=RichStyle(meta={"action": "reasoning"}))
        if permission:
            text.append(" · ")
            text.append(permission, style=RichStyle(meta={"action": "permission"}))
        if subagent:
            text.append(" · ")
            text.append(
                f"sub {subagent}",
                style=RichStyle(meta={"action": "subagent"}),
            )
        rest = base[len(prefix):]
        if rest:
            text.append(rest)
        return text

    def _refresh_meta_line(self) -> None:
        try:
            self.query_one("#meta", Static).update(self._meta_text())
            self.query_one("#workspace-line", Static).update(self._workspace_line())
        except Exception:  # 控件尚未挂载时跳过刷新
            pass

    def _task_status_text(self) -> Text | None:
        """Input-bar status: subagent chip, or live shell counts."""
        chip = self._subagent_chip()
        if chip is not None:
            return chip
        summary = self._live_runs.summary()
        if summary.total == 0 or summary.elapsed < MIN_VISIBLE_SECONDS:
            return None
        theme = self.current_theme
        tone = theme.warning if summary.long_running else theme.secondary
        count = (
            f"bold {theme.warning}"
            if summary.long_running
            else f"bold {theme.foreground}"
        )
        line = Text()
        line.append("● ", style=tone)
        if summary.subagents:
            line.append("Subagent ", style=theme.secondary)
            line.append(str(summary.subagents), style=count)
        if summary.subagents and summary.shells:
            line.append(" · ", style=theme.secondary)
        if summary.shells:
            line.append("Shell ", style=theme.secondary)
            line.append(str(summary.shells), style=count)
        line.append(" · ", style=theme.secondary)
        line.append(format_duration(summary.elapsed), style=tone)
        return line

    def _refresh_task_status(self) -> None:
        try:
            widget = self.query_one("#task-status", Static)
        except Exception:
            return
        line = self._task_status_text()
        if line is None:
            widget.update("")
            widget.set_class(False, "-visible")
        else:
            widget.update(line)
            widget.set_class(True, "-visible")

    def _tick_task_status(self) -> None:
        if getattr(self, "_subagents", None):
            self._refresh_task_status()
            return
        if self._live_runs.summary().total:
            self._refresh_task_status()

    def _refresh_sources(self) -> None:
        """设置页改动 rule / skill 后重新统计，保留本轮已读技能顺序。"""
        old = getattr(self, "_sources", None)
        state = load_sources()
        if old is not None:
            state.read_skills = {
                name: elapsed
                for name, elapsed in old.read_skills.items()
                if name in state.skills
            }
        self._sources = state
        self._refresh_meta_line()
        if getattr(self, "_display_mode", "developer") != "developer":
            return
        try:
            self.query_one(".rule-summary", Collapsible).remove()
        except Exception:  # 没有旧的摘要控件可移除
            pass
        widget = self._rules_summary_widget()
        if widget is None:
            return
        try:
            chat = self._chat()
            children = list(chat.children)
            if children:
                chat.mount(widget, before=children[0])
            else:
                chat.mount(widget)
        except Exception:  # 聊天区尚未挂载时跳过
            pass

    def _tick_spinner(self) -> None:
        if self._loading_visible:
            self._boot_frame += 1
            self._refresh_loading()
            return
        # 帧跟着“有没有标签在跑”走，而不是只看当前标签：A 在后台跑、B 在前台
        # 空闲时，A 的盲文也得转。标签行的重画由这里一起驱动，避免两个定时器
        # 各推进一半、彼此错位。
        if not self._spinner_running():
            return
        self._spinner_index += 1
        self._refresh_meta_line()
        self._tick_tabs_bar()

    async def _load_model_catalog(self) -> list[dict] | None:
        """拉取模型目录；模型选择与推理强度两个入口共用同一套校验。"""
        if self.link is None:
            return None
        if self._busy:
            self.notify(
                "Busy — wait for the current reply to finish",
                severity="warning",
                timeout=2,
            )
            return None
        try:
            catalog = await self._rpc("model_catalog")
        except Exception as exc:
            self.notify(
                f"Model list failed: {exc}",
                title="Model list failed",
                severity="error",
                timeout=6,
            )
            return None
        if not catalog:
            self.notify("No model profiles configured", timeout=4)
            return None
        self._model_catalog = {str(item["name"]): item for item in catalog}
        return catalog

    async def _open_model_picker(self) -> None:
        catalog = await self._load_model_catalog()
        if not catalog:
            return
        rows = [
            (str(item["name"]), bool(item.get("current"))) for item in catalog
        ]
        self.push_screen(
            PickerScreen(
                "Choose model",
                rows,
                "↑/↓ move · Enter select · Esc cancel",
            ),
            self._on_model_picked,
        )

    async def _open_reasoning_picker(self) -> None:
        """顶栏推理强度入口：只切当前模型的档位，不经过模型选择。"""
        catalog = await self._load_model_catalog()
        if not catalog:
            return
        current = next(
            (item for item in catalog if item.get("current")), None
        )
        if current is None:
            return
        name = str(current["name"])
        levels = [str(level) for level in current.get("levels") or []]
        if not levels:
            self.notify(f"No reasoning levels for {name}", timeout=4)
            return
        current_level = current.get("level")
        rows = [(level, level == current_level) for level in levels]
        self.push_screen(
            PickerScreen(
                "Reasoning effort",
                rows,
                "↑/↓ move · Enter apply · Esc cancel",
            ),
            lambda level: self._on_reasoning_picked(name, level),
        )

    def _on_reasoning_picked(self, name: str, level: str | None) -> None:
        if level is None:
            return
        self.run_worker(self._switch_model(name, level))

    def _on_model_picked(self, name: str | None) -> None:
        if not name:
            return
        item = self._model_catalog.get(name, {})
        levels = [str(level) for level in item.get("levels") or []]
        if not levels:
            self.run_worker(self._switch_model(name))
            return
        current = item.get("level")
        rows = [(level, level == current) for level in levels]
        self.push_screen(
            PickerScreen(
                "Reasoning effort",
                rows,
                "↑/↓ move · Enter apply · Esc back",
            ),
            lambda level: self._on_effort_picked(name, level),
        )

    def _on_effort_picked(self, name: str, level: str | None) -> None:
        if level is None:
            self.run_worker(self._open_model_picker())
            return
        self.run_worker(self._switch_model(name, level))

    async def _open_subagent_picker(self) -> None:
        if self.link is None:
            return
        if self._busy:
            self.notify(
                "Busy — wait for the current reply to finish",
                severity="warning",
                timeout=2,
            )
            return
        try:
            catalog = await self._rpc("subagent_catalog")
        except Exception as exc:
            self.notify(
                f"Sub-agent policy failed: {exc}",
                title="Sub-agent policy failed",
                severity="error",
                timeout=6,
            )
            return
        self._subagent_catalog = {
            str(item["label"]): item for item in catalog
        }
        rows = [
            (str(item["label"]), bool(item.get("current"))) for item in catalog
        ]
        self.push_screen(
            PickerScreen(
                "Sub-agent usage",
                rows,
                "↑/↓ move · Enter apply · Esc cancel",
            ),
            self._on_subagent_picked,
        )

    def _on_subagent_picked(self, label: str | None) -> None:
        if not label:
            return
        item = self._subagent_catalog.get(label, {})
        self.run_worker(self._set_subagent_level(str(item.get("id") or label)))

    async def _set_subagent_level(self, level: str) -> None:
        if self.link is None:
            return
        try:
            result = await self._rpc("set_subagent_level", level=level)
        except Exception as exc:
            self.notify(
                f"Sub-agent policy failed: {exc}",
                title="Sub-agent policy failed",
                severity="error",
                timeout=6,
            )
            return
        self.notify(f"Sub-agent policy: {result['label']}", timeout=3)

    def _model_state_note(self, result: dict) -> str:
        """把「写盘 / 进程已加载 / 联网已验证」分开讲。

        没有真发过请求就只说未测试：配置能读、JSON 合法都不等于连得上。
        """
        written = bool(result.get("written"))
        loaded = bool(result.get("loaded"))
        verified = result.get("verified")
        if verified is True:
            network = "network verified"
        elif verified is False:
            network = "network check failed"
        else:
            network = "network not tested"
        if loaded and written:
            return f"saved & loaded · {network}"
        if loaded:
            return f"loaded · {network}"
        if written:
            return f"saved · not loaded · {network}"
        return f"state unknown · {network}"

    async def _switch_model(
        self, name: str, reasoning_level: str | None = None
    ) -> None:
        if self.link is None:
            return
        try:
            result = await self._rpc(
                "switch_model", name=name, reasoning_level=reasoning_level
            )
        except Exception as exc:
            self.notify(
                f"Switch failed: {exc}", title="Switch failed", severity="error", timeout=6
            )
            return
        effort = result.get("reasoning")
        suffix = f" · {effort}" if effort else ""
        note = self._model_state_note(result)
        if result.get("changed"):
            self.notify(f"Switched to {name}{suffix} · {note}", timeout=4)
        else:
            self.notify(f"Already using {name}{suffix} · {note}", timeout=2)

    async def _open_submodel_picker(self) -> None:
        """子代理单独的模型；第一行是“跟主模型一样”。"""
        if self.link is None:
            return
        if self._busy:
            self.notify(
                "Busy — wait for the current reply to finish",
                severity="warning",
                timeout=2,
            )
            return
        try:
            catalog = await self._rpc("subagent_model_catalog")
        except Exception as exc:
            self.notify(
                f"Sub-agent model list failed: {exc}",
                title="Sub-agent model list failed",
                severity="error",
                timeout=6,
            )
            return
        items = list(catalog.get("items") or [])
        if not items:
            self.notify("No model profiles configured", timeout=4)
            return
        self._submodel_catalog = {
            str(item["name"]): item for item in items
        }
        rows: list[tuple[str, bool]] = [
            (_INHERIT_LABEL, bool(catalog.get("inherited")))
        ]
        rows += [
            (name, bool(item.get("current")))
            for name, item in self._submodel_catalog.items()
        ]
        self.push_screen(
            PickerScreen(
                "Sub-agent model",
                rows,
                "↑/↓ move · Enter select · Esc cancel",
            ),
            self._on_submodel_picked,
        )

    def _on_submodel_picked(self, label: str | None) -> None:
        if not label:
            return
        if label == _INHERIT_LABEL:
            self.run_worker(self._switch_submodel(None))
            return
        item = self._submodel_catalog.get(label, {})
        levels = [str(level) for level in item.get("levels") or []]
        if not levels:
            self.run_worker(self._switch_submodel(label))
            return
        current = item.get("level")
        rows = [(level, level == current) for level in levels]
        self.push_screen(
            PickerScreen(
                "Sub-agent reasoning effort",
                rows,
                "↑/↓ move · Enter apply · Esc back",
            ),
            lambda level: self._on_submodel_effort_picked(label, level),
        )

    def _on_submodel_effort_picked(
        self, name: str, level: str | None
    ) -> None:
        if level is None:
            self.run_worker(self._open_submodel_picker())
            return
        self.run_worker(self._switch_submodel(name, level))

    async def _switch_submodel(
        self, name: str | None, reasoning_level: str | None = None
    ) -> None:
        if self.link is None:
            return
        try:
            result = await self._rpc(
                "switch_subagent_model",
                name=name,
                reasoning_level=reasoning_level,
            )
        except Exception as exc:
            self.notify(
                f"Sub-agent model failed: {exc}",
                title="Sub-agent model failed",
                severity="error",
                timeout=6,
            )
            return
        if result.get("inherited"):
            self.notify(
                f"Sub-agent model: same as main model · "
                f"{self._model_state_note(result)}",
                timeout=4,
            )
            return
        suffix = f" · {result['reasoning']}" if result.get("reasoning") else ""
        note = self._model_state_note(result)
        if result.get("changed"):
            self.notify(
                f"Sub-agent model: {result['model']}{suffix} · {note}", timeout=4
            )
        else:
            self.notify(
                f"Sub-agent already on {result['model']}{suffix} · {note}",
                timeout=2,
            )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """命令面板打开时才接管方向键、回车和 Tab。"""
        if action == "escape":
            # 弹窗自己处理 Esc（取消/关闭），否则会被全局“停止回复”吞掉
            return not isinstance(self.screen, ModalScreen)
        if action.startswith("palette_"):
            return self._palette_visible
        if action.startswith("queue_"):
            return self._queue_confirming
        if action == "goal_confirm":
            return self._goal_confirming and not self._goal_editing
        if action == "goal_edit":
            return self._goal_confirming and not self._goal_editing
        return True

