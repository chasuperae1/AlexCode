"""设置界面分包：分类内容：技能/规则/工具开关、徽标刷新、详情与文档弹层。"""

from __future__ import annotations

import uuid

from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Markdown, Select, Static

from alex.config import SCOPE_LABELS, scope_path_label, toggle_key
from alex.screens.delete import DELETE, DeleteScreen
from alex.settings.constants import _mode_value
from alex.settings.widgets import (
    DeleteButton,
    ModeSwitch,
    StatusDot,
    ThemeSwitch,
)


class SectionsMixin:
    """分类内容：技能/规则/工具开关、徽标刷新、详情与文档弹层。"""

    def _ok_color(self) -> str:
        """状态圆点跟随主题的成功色，避免写死 green 与主题配色打架。"""
        theme = getattr(self.app, "current_theme", None)
        return str(getattr(theme, "success", None) or "green")

    def _update_badges(self, section_id: str) -> None:
        primary = self.query_one("#settings-badge-primary", Static)
        secondary = self.query_one("#settings-badge-secondary", Static)
        badges = self.query_one("#settings-badges")
        if section_id == "skills":
            enabled = sum(1 for _name, _desc, on in self._skills if on)
            primary.update(
                Text.assemble(
                    ("● ", self._ok_color()),
                    (f"{len(self._skills)} skills loaded", "dim"),
                )
            )
            secondary.update(f"{enabled} / {len(self._skills)} enabled")
            badges.display = True
        elif section_id == "rules":
            enabled = sum(1 for _name, _desc, on in self._rules if on)
            primary.update(
                Text.assemble(
                    ("● ", self._ok_color()),
                    (
                        f"{len(self._rules)} rule"
                        f"{'s' if len(self._rules) != 1 else ''} loaded",
                        "dim",
                    ),
                )
            )
            secondary.update(f"{enabled} / {len(self._rules)} enabled")
            badges.display = True
        elif section_id == "memory":
            long_term = self._memory.get("long_term") or {}
            lessons = self._memory.get("lessons") or {}
            daily = self._memory.get("daily") or {}
            sources = 1 if long_term.get("exists") else 0
            if lessons.get("exists") and getattr(self, "_lessons_enabled", True):
                sources += 1
            sources += 1 if int(daily.get("days") or 0) else 0
            primary.update(
                Text.assemble(
                    ("● ", self._ok_color()),
                    (f"{sources} sources", "dim"),
                )
            )
            secondary.update(f"{int(long_term.get('count') or 0)} entries")
            badges.display = True
        elif section_id == "mcp":
            connected = sum(
                1 for _name, _kind, on, _enabled in self._mcp_servers if on
            )
            enabled = sum(1 for _s, _n, _d, on in self._mcp_tools if on)
            primary.update(
                Text.assemble(
                    ("● ", self._ok_color()),
                    (
                        f"{connected} server{'s' if connected != 1 else ''} connected",
                        "dim",
                    ),
                )
            )
            secondary.update(f"{enabled} / {len(self._mcp_tools)} enabled")
            badges.display = True
        elif section_id == "tokens":
            primary.update(
                Text.assemble(
                    ("● ", self._ok_color()),
                    (
                        "Snapshot"
                        if self._tokens.get("available")
                        else "Unavailable",
                        "dim",
                    ),
                )
            )
            secondary.update(str(self._tokens.get("model") or "—"))
            badges.display = True
        elif section_id == "preference":
            mode = "Concise" if self._display_mode == "concise" else "Developer"
            primary.update(
                Text.assemble(
                    ("● ", self._ok_color()),
                    (mode, "dim"),
                )
            )
            secondary.update("next turn")
            badges.display = True
        else:
            badges.display = False

    def on_status_dot_changed(self, event: StatusDot.Changed) -> None:
        widget_id = event.dot.id or ""
        if widget_id.startswith("skill-dot-"):
            index = int(widget_id.removeprefix("skill-dot-"))
            self._set_skill(index, event.value)
        elif widget_id.startswith("rule-dot-"):
            index = int(widget_id.removeprefix("rule-dot-"))
            self._set_rule(index, event.value)
        elif widget_id.startswith("server-dot-"):
            self._set_server(int(widget_id.removeprefix("server-dot-")), event.value)
        elif widget_id.startswith("mcp-dot-"):
            self._set_tool(int(widget_id.removeprefix("mcp-dot-")), event.value)

    def on_select_changed(self, event: Select.Changed) -> None:
        selector = event.select.id or ""
        value = str(event.value)
        if event.value == Select.BLANK or self._select_values.get(selector) == value:
            return
        self._select_values[selector] = value
        enabled = value == "enabled"
        if selector.startswith("skill-mode-"):
            self._set_skill(int(selector.removeprefix("skill-mode-")), enabled)
        elif selector.startswith("rule-mode-"):
            self._set_rule(int(selector.removeprefix("rule-mode-")), enabled)
        elif selector.startswith("server-mode-"):
            self._set_server(int(selector.removeprefix("server-mode-")), enabled)
        elif selector.startswith("mcp-mode-"):
            self._set_tool(int(selector.removeprefix("mcp-mode-")), enabled)

    def _skill_key(self, index: int, fallback: str) -> str:
        """技能开关/详情用的稳定键：优先服务端给的目录相对路径。"""
        if 0 <= index < len(self._skill_ids) and self._skill_ids[index]:
            return self._skill_ids[index]
        return fallback

    def _set_skill(self, index: int, enabled: bool) -> None:
        name, description, current = self._skills[index]
        scope = self._scope_at(self._skill_scopes, index)
        if self._is_locked_item("skill", scope, name) or current == enabled:
            return
        self._skills[index] = (name, description, enabled)
        self.query_one(f"#skill-dot-{index}", StatusDot).set_value(enabled)
        self._sync_select(f"#skill-mode-{index}", enabled)
        self._update_badges(self._current_section())
        key = self._skill_key(index, name)
        self._notify_change("skill", toggle_key(scope, key), enabled)

    def _set_rule(self, index: int, enabled: bool) -> None:
        name, description, current = self._rules[index]
        scope = self._scope_at(self._rule_scopes, index)
        if scope == "builtin" or current == enabled:
            return
        self._rules[index] = (name, description, enabled)
        self.query_one(f"#rule-dot-{index}", StatusDot).set_value(enabled)
        self._sync_select(f"#rule-mode-{index}", enabled)
        self._update_badges(self._current_section())
        self._notify_change("rule", toggle_key(scope, name), enabled)

    def _set_tool(self, index: int, enabled: bool) -> None:
        server, name, _description, _current = self._mcp_tools[index]
        if not self._apply_tool(index, enabled):
            return
        self._update_group(index)
        self._update_badges(self._current_section())
        self._notify_change("mcp", f"{server}/{name}", enabled)

    def _apply_tool(self, index: int, enabled: bool) -> bool:
        """只改单个工具的数据与行内控件，不碰服务器汇总卡。

        批量切换整个服务器时逐条调用它，最后再统一刷新一次服务器卡，
        避免每条工具变更都把服务器下拉框拨到中间状态。
        """
        server, name, description, current = self._mcp_tools[index]
        if current == enabled:
            return False
        self._mcp_tools[index] = (server, name, description, enabled)
        self.query_one(f"#mcp-dot-{index}", StatusDot).set_value(enabled)
        self._sync_select(f"#mcp-mode-{index}", enabled)
        return True

    def _set_server(self, group_index: int, enabled: bool) -> None:
        server, tool_indices = self._mcp_groups[group_index]
        if not tool_indices:
            if self._server_enabled(server) != enabled:
                self._set_server_enabled(server, enabled)
                self._notify_change("server", server, enabled)
            self._update_server_card(group_index)
            self._update_badges(self._current_section())
            return
        # 先批量改完所有工具行（不逐条刷新汇总），再统一刷新一次服务器卡
        for index in tool_indices:
            self._apply_tool(index, enabled)
        self._update_server_card(group_index)
        self._update_badges(self._current_section())
        self._notify_change("server", server, enabled)

    def _server_enabled(self, server: str) -> bool:
        for entry in self._mcp_servers:
            if entry and entry[0] == server:
                return bool(entry[3])
        return True

    def _set_server_enabled(self, server: str, enabled: bool) -> None:
        for index, entry in enumerate(self._mcp_servers):
            if entry and entry[0] == server:
                self._mcp_servers[index] = (
                    entry[0],
                    entry[1],
                    entry[2],
                    enabled,
                )
                return

    def _server_card_active(self, server: str, tool_indices: list[int]) -> bool:
        if tool_indices:
            return any(self._mcp_tools[i][3] for i in tool_indices)
        return self._server_enabled(server)

    def _server_count_label(self, server: str, tool_indices: list[int]) -> str:
        if tool_indices:
            enabled = sum(1 for i in tool_indices if self._mcp_tools[i][3])
            return f"{enabled} / {len(tool_indices)} enabled"
        if self._server_enabled(server):
            return "no tools discovered"
        return "excluded · no tools"

    def _sync_select(self, selector: str, enabled: bool) -> None:
        select = self.query_one(selector, Select)
        value = _mode_value(enabled)
        if select.value != value:
            # 程序化同步控件状态时屏蔽 Changed：否则这条消息会被
            # on_select_changed 当成用户操作，来回改写服务器/工具状态。
            with select.prevent(Select.Changed):
                select.value = value
        self._select_values[select.id or ""] = value

    def _update_server_card(self, group_index: int) -> None:
        server, tool_indices = self._mcp_groups[group_index]
        active = self._server_card_active(server, tool_indices)
        self.query_one(f"#mcp-count-{group_index}", Static).update(
            self._server_count_label(server, tool_indices)
        )
        self.query_one(f"#server-dot-{group_index}", StatusDot).set_value(active)
        self._sync_select(f"#server-mode-{group_index}", active)

    def _update_group(self, tool_index: int) -> None:
        group_index = self._tool_to_group[tool_index]
        self._update_server_card(group_index)

    def _notify_change(self, kind: str, item: str, visible: bool) -> None:
        self._dirty = True
        self._changed_kinds.add(kind)
        if self._on_visibility_change is not None:
            self._on_visibility_change(kind, item, visible)

    @property
    def changed_kinds(self) -> set[str]:
        """本次打开的设置里改动过的类别（skill / rule / mcp / server）。"""
        return set(self._changed_kinds)

    def _toggle_server(self, group_index: int) -> None:
        server, tool_indices = self._mcp_groups[group_index]
        active = self._server_card_active(server, tool_indices)
        self._set_server(group_index, not active)

    def _toggle_tool_list(self, group_index: int) -> None:
        tools = self.query_one(f"#mcp-tools-{group_index}")
        opened = not tools.has_class("-open")
        tools.set_class(opened, "-open")
        self.query_one(f"#server-arrow-{group_index}", Static).update(
            "▾" if opened else "▸"
        )

    def _group_of_widget(self, widget) -> int | None:
        node = widget
        while node is not None and node is not self:
            widget_id = getattr(node, "id", None) or ""
            if widget_id.startswith("server-head-"):
                return int(widget_id.removeprefix("server-head-"))
            node = node.parent
        return None

    def _inside_control(self, widget) -> bool:
        """点击落在开关或下拉框上时，交给控件自己处理。"""
        node = widget
        while node is not None and node is not self:
            if isinstance(
                node, (Select, StatusDot, ModeSwitch, ThemeSwitch, DeleteButton)
            ):
                return True
            node = node.parent
        return False

    def _toggle_detail(self, prefix: str, index: int) -> None:
        if self._detail_open == (prefix, index):
            self._close_detail()
        else:
            self._open_detail(prefix, index)

    def _open_detail(self, prefix: str, index: int) -> None:
        """进入全屏文档视图，展示技能/规则的完整 Markdown 内容。"""
        items = self._skills if prefix == "skill" else self._rules
        details = self._skill_details if prefix == "skill" else self._rule_details
        if not 0 <= index < len(items):
            return
        name, _description, enabled = items[index]
        scopes = self._skill_scopes if prefix == "skill" else self._rule_scopes
        scope = self._scope_at(scopes, index)
        section = "Skills" if prefix == "skill" else "Rules"
        pill = "SKILL.md" if prefix == "skill" else "RULE.md"
        key = self._skill_key(index, name) if prefix == "skill" else name
        content = (
            details.get(toggle_key(scope, key)) or details.get(name) or ""
        ).strip() or "_No content._"
        status = Text.assemble(
            ("● ", self._ok_color() if enabled else "dim"),
            ("Enabled" if enabled else "Excluded", "dim"),
        )
        self._detail_open = (prefix, index)
        self._show_doc(section, name, pill, status, content)

    def _show_doc(
        self,
        section: str,
        name: str,
        pill: str,
        status: Text,
        content: str,
    ) -> None:
        """填充并打开全屏文档视图。"""
        self.set_focus(None)
        self.query_one("#settings-doc-crumbs", Static).update(
            Text.assemble(
                (f"{section}  /  ", "dim"),
                (name, "bold"),
            )
        )
        self.query_one("#settings-doc-name", Static).update(name)
        self.query_one("#settings-doc-pill", Static).update(pill)
        self.query_one("#settings-doc-status", Static).update(status)
        self.query_one("#settings-doc-md", Markdown).update(content)
        self.query_one("#settings-content", VerticalScroll).display = False
        self.query_one("#settings-doc").display = True
        self.query_one("#settings-hint", Static).update(
            "↑/↓ scroll · PgUp/PgDn page · Esc back · ←/→ category · Esc×2 close"
        )
        self.query_one("#settings-doc-scroll", VerticalScroll).scroll_home(
            animate=False
        )

    def _close_detail(self) -> None:
        self.query_one("#settings-doc").display = False
        self.query_one("#settings-content", VerticalScroll).display = True
        self._detail_open = None
        self.query_one("#settings-hint", Static).update(
            self._hint(self._current_section())
        )

    def _card_of_widget(self, widget) -> tuple[str, int] | None:
        """点击技能/规则卡片主体时返回 (prefix, index)。"""
        node = widget
        while node is not None and node is not self:
            widget_id = getattr(node, "id", None) or ""
            if widget_id.startswith("settings-doc-"):
                return None
            for prefix in ("skill", "rule"):
                if widget_id.startswith(f"{prefix}-card-"):
                    return prefix, int(widget_id.removeprefix(f"{prefix}-card-"))
            node = node.parent
        return None

    # ------------------------------------------------------------ 删除

    def on_delete_button_pressed(self, event: DeleteButton.Pressed) -> None:
        """行尾 ✕：规则/技能按索引找条目，记忆按条目/课程/日志分派。"""
        widget_id = event.button.id or ""
        for prefix in ("rule", "skill"):
            marker = f"{prefix}-delete-"
            if widget_id.startswith(marker):
                self._confirm_delete_asset(
                    prefix, int(widget_id.removeprefix(marker))
                )
                return
        for kind, marker in (
            ("memory_entry", "memory-entry-delete-"),
            ("memory_lesson", "memory-lesson-delete-"),
            ("memory_log", "memory-log-delete-"),
        ):
            if widget_id.startswith(marker):
                self._confirm_delete_memory(
                    kind.removeprefix("memory_"),
                    int(widget_id.removeprefix(marker)),
                )
                return

    def _confirm_delete_asset(self, prefix: str, index: int) -> None:
        items = self._skills if prefix == "skill" else self._rules
        scopes = (
            self._skill_scopes if prefix == "skill" else self._rule_scopes
        )
        ids = self._skill_ids if prefix == "skill" else []
        targets = self._skill_targets if prefix == "skill" else self._rule_targets
        if not 0 <= index < len(items):
            return
        name, _description, _enabled = items[index]
        scope = self._scope_at(scopes, index)
        if self._is_locked_item(prefix, scope, name):
            return
        # 确认框里的路径用服务端算出的真实 target；列表过期或缺失时退回展示路径
        target = targets[index] if index < len(targets) else ""
        if not target:
            folder = "skills" if prefix == "skill" else "rules"
            target = f"{scope_path_label(scope, folder)}/{name}"
        location = f"{SCOPE_LABELS.get(scope, scope)} · {target}"
        request: dict = {
            "kind": prefix,
            "scope": scope,
            "op_id": uuid.uuid4().hex,
        }
        if prefix == "skill":
            relative = ids[index] if index < len(ids) else ""
            if not relative:
                # 根目录技能 / 服务端没给身份：不能拿展示名去猜路径
                self.app.notify(
                    "This entry has no deletable identity; reopen Settings.",
                    severity="warning",
                    timeout=6,
                )
                return
            request["relative_path"] = relative
            title = "Delete skill?"
            detail = (
                f"The folder {target} and everything in it is removed from "
                "disk. Its tools and triggers disappear from the next turn. "
                "This cannot be undone."
            )
            action = "Delete folder"
        else:
            request["name"] = name
            title = "Delete rule?"
            detail = (
                f"The file {target} is removed from disk; the rule stops being "
                "injected from the next turn. This cannot be undone."
            )
            action = "Delete file"
        self._ask_delete(
            title,
            location,
            detail,
            action,
            request,
        )

    def _ask_delete(
        self,
        title: str,
        subtitle: str,
        detail: str,
        action_label: str,
        request: dict,
    ) -> None:
        if self._on_delete is None or self._delete_pending:
            return
        self._delete_pending = True
        self.run_worker(
            self._ask_and_delete(
                title, subtitle, detail, action_label, request
            ),
            exclusive=False,
            group="settings-delete",
        )

    async def _ask_and_delete(
        self,
        title: str,
        subtitle: str,
        detail: str,
        action_label: str,
        request: dict,
    ) -> None:
        """确认后删掉目标，再就地换掉列表。

        不能靠「关掉设置页再重开」来刷新：那会先弹回聊天区，屏幕上闪一下。
        删除 RPC 成功后由 App 顺手重拉一份 describe，这里换掉数据并重建当前分区。

        "删掉了"和"列表刷新到最新"分开报：刷新失败时旧列表停用删除按钮，
        否则用户会照着已经过期的行再删一次。
        """
        try:
            confirmed = await self.app.push_screen_wait(
                DeleteScreen(title, subtitle, detail, action_label)
            )
            if confirmed != DELETE:
                return
            outcome = await self._on_delete(request)
        except Exception as exc:
            self.app.notify(
                f"Delete failed: {exc}", severity="error", timeout=6
            )
            return
        finally:
            self._delete_pending = False

        if isinstance(outcome, dict):  # 兼容旧回调：直接返回 describe
            self._deleted_kinds.add(str(request.get("kind", "")).split("_")[0])
            await self.apply_payload(outcome)
            return
        if outcome is None:
            self.app.notify(
                "Deleted, but the list could not be refreshed; reopen Settings "
                "to confirm.",
                severity="warning",
                timeout=8,
            )
            self._disable_delete_actions()
            return

        status = getattr(outcome, "status", "ok")
        payload = getattr(outcome, "payload", None)
        if status in ("ok", "refresh_failed"):
            # 只有真的删过才记：stale / unknown 时磁盘没动（或不确定），
            # 不该触发关闭设置页后的 agent 重建
            self._deleted_kinds.add(str(request.get("kind", "")).split("_")[0])
        if payload:
            await self.apply_payload(payload)
        if status in ("ok", "refresh_failed") and payload is None:
            self.app.notify(
                "Deleted, but the list could not be refreshed; reopen Settings "
                "to confirm.",
                severity="warning",
                timeout=8,
            )
            self._disable_delete_actions()
            return
        if status == "stale":
            self.app.notify(
                "That item changed meanwhile; nothing was deleted. The list is "
                "refreshed — confirm the entry again.",
                severity="warning",
                timeout=8,
            )
            return
        if status == "unknown":
            self.app.notify(
                "The delete request was cut off; it may or may not have run. "
                "The list is refreshed — check before retrying.",
                severity="warning",
                timeout=8,
            )
            return
        self.app.notify("Deleted.", timeout=3)

    def _disable_delete_actions(self) -> None:
        """列表可能已过期：停掉当前所有删除按钮，迫使重开设置页再操作。"""
        for button in self.query(DeleteButton):
            button.disabled = True
