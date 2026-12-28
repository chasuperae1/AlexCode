"""AlexApp 的输入与命令：斜杠命令注册表与各命令实现。"""

from __future__ import annotations

from alex.core.images import split_images
from alex.screens.dir_picker import DirectoryPicker


class InputCommandMixin:
    """斜杠命令处理：命令名 → 处理方法，逐个命令各自独立。"""

    _COMMANDS: dict[str, str] = {
        "/exit": "_cmd_exit",
        "/quit": "_cmd_exit",
        "/model": "_cmd_model",
        "/submodel": "_cmd_submodel",
        "/subagent": "_cmd_subagent",
        "/permission": "_cmd_permission",
        "/settings": "_cmd_settings",
        "/cd": "_cmd_cd",
        "/ws": "_cmd_ws",
        "/tabs": "_cmd_ws",
        "/init": "_cmd_init",
        "/help": "_cmd_help",
        "/reload": "_cmd_reload",
        "/image": "_cmd_image",
        "/compact": "_cmd_compact",
        "/queue": "_cmd_queue",
        "/goal": "_cmd_goal",
        "/clear": "_cmd_clear",
    }

    def _handle_command(self, raw: str) -> None:
        command, _, arg = raw.partition(" ")
        handler = self._COMMANDS.get(command.lower())
        if handler is None:
            self.notify(
                f"Unknown command: {command.lower()}",
                severity="error",
                timeout=3,
            )
            return
        getattr(self, handler)(arg.strip())

    def _reject_when_busy(self, action: str) -> bool:
        """忙 / 回滚中时给统一提示；返回 True 表示本次动作应当中止。"""
        if self._busy or self._rewinding:
            self.notify(
                f"Busy — {action} after this reply",
                severity="warning",
                timeout=2,
            )
            return True
        return False

    def _cmd_exit(self, arg: str) -> None:
        self.exit()

    def _cmd_model(self, arg: str) -> None:
        if arg and self._rewinding:
            self.notify(
                "Busy — wait for the restore to finish",
                severity="warning",
                timeout=2,
            )
        elif arg:
            self.run_worker(self._switch_model(arg))
        else:
            self.run_worker(self._open_model_picker())

    def _cmd_submodel(self, arg: str) -> None:
        """子代理单独的模型：``/submodel`` 选，``/submodel inherit`` 回到主模型。"""
        if not arg:
            self.run_worker(self._open_submodel_picker())
            return
        if self._reject_when_busy("change the sub-agent model"):
            return
        name, _, level = arg.strip().partition(" ")
        self.run_worker(
            self._switch_submodel(name or None, level.strip() or None)
        )

    def _cmd_subagent(self, arg: str) -> None:
        if not arg:
            self.run_worker(self._open_subagent_picker())
            return
        if self._reject_when_busy("change the sub-agent policy"):
            return
        self.run_worker(self._set_subagent_level(arg.strip().lower()))

    def _cmd_permission(self, arg: str) -> None:
        from alex.core.permissions import MODE_NAMES

        if not arg:
            self.run_worker(self._choose_permission())
        elif arg.lower() not in MODE_NAMES:
            self.notify(
                f"Unknown mode {arg}; choose with /permission",
                severity="error",
                timeout=4,
            )
        else:
            self._set_permission_mode(arg.lower())

    def _cmd_settings(self, arg: str) -> None:
        self._open_settings()

    def _cmd_cd(self, arg: str) -> None:
        """打开/切换工作区标签（不再就地改写当前会话的目录）。"""
        if arg:
            self.run_worker(self._open_tab(arg), group="tabs", exclusive=False)
        else:
            self.push_screen(
                DirectoryPicker(self._active_workspace()),
                self._on_new_tab_picked,
            )

    def _cmd_ws(self, arg: str) -> None:
        """``/ws`` 选择标签（含折叠的）；``/ws list`` 列表；``/ws <n>`` 切过去；
        ``/ws new <path>`` 新开；``/ws close`` 关掉当前。
        """
        parts = arg.split(maxsplit=1)
        if not parts:
            self._open_tab_picker()
            return
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if head == "list":
            self.notify(
                self._tabs_summary()
                + "\n/ws <n> switch · /ws new <path> · /ws close · Ctrl+T new · Ctrl+W close",
                title="Workspaces",
                timeout=8,
            )
        elif head == "new":
            if not rest:
                self.notify("Usage: /ws new <path>", severity="warning", timeout=3)
            else:
                self.run_worker(self._open_tab(rest), group="tabs", exclusive=False)
        elif head in {"close", "x"}:
            self.action_close_tab()
        elif head.isdigit():
            index = int(head)
            if 1 <= index <= len(self._tabs):
                self.run_worker(self._activate_tab(index - 1), group="tabs")
            else:
                self.notify(
                    f"No tab {index} (have {len(self._tabs)})",
                    severity="warning",
                    timeout=3,
                )
        else:
            self.run_worker(self._open_tab(rest or head), group="tabs", exclusive=False)

    def _cmd_init(self, arg: str) -> None:
        if arg.lower() != "memory":
            self.notify("Usage: /init memory", severity="warning", timeout=3)
        elif self._reject_when_busy("clear memory"):
            return
        else:
            self.run_worker(self._init_memory(), exclusive=True)

    def _cmd_help(self, arg: str) -> None:
        self.notify(
            "/model choose model & reasoning · /subagent off / balanced / always"
            " · /submodel choose the sub-agent's own model (inherit by default)"
            " · /permission choose permission mode"
            " · /settings skills / rules / memory / tokens / MCP"
            " · Ctrl+T new workspace tab · Ctrl+W close tab · Alt+1…9 / Alt+←→ switch"
            " · /ws list & switch workspaces · F2 theme"
            " · /cd open a workspace tab (no argument: browse)"
            " · /init memory clear memory"
            " · paste an image path or /image <path> [prompt]"
            " · F6 / Alt+V / Ctrl+V paste clipboard screenshot"
            " · F8 voice input (UI preview; transcription backend not wired yet)"
            " · click a user message to restore it"
            " · click a change summary to view its diff"
            " · /reload reload config · /clear clear session"
            " · /compact compress context"
            " · /queue split the request into tasks, run them in order"
            " · /goal work until an independent verifier passes it"
            " · Shift+Enter newline · /exit quit",
            severity="warning",
            timeout=10,
        )

    def _cmd_reload(self, arg: str) -> None:
        if self._reject_when_busy("reload"):
            return
        self.run_worker(self._reload(), exclusive=True)

    def _cmd_image(self, arg: str) -> None:
        if not arg:
            self.notify(
                "Usage: /image <path> [prompt]",
                severity="warning",
                timeout=4,
            )
            return
        text, images = split_images(arg, self._active_workspace())
        if not images:
            self.notify(
                f"Image not found: {arg.split()[0]}",
                severity="error",
                timeout=5,
            )
            return
        self._start_exchange(text, images)

    def _cmd_compact(self, arg: str) -> None:
        if self._reject_when_busy("compact"):
            return
        self.run_worker(self._compact_context(), exclusive=True)

    def _cmd_queue(self, arg: str) -> None:
        if self._reject_when_busy("queue"):
            return
        if not arg:
            self.notify(
                "Usage: /queue task A; task B; task C",
                severity="warning",
                timeout=4,
            )
            return
        self.run_worker(self._send_queue(arg), exclusive=True)

    def _cmd_goal(self, arg: str) -> None:
        if self._reject_when_busy("goal"):
            return
        if not arg:
            self.notify(
                "Usage: /goal <what must be achieved>",
                severity="warning",
                timeout=4,
            )
            return
        self.run_worker(self._send_goal(arg), exclusive=True)

    def _cmd_clear(self, arg: str) -> None:
        if self._reject_when_busy("clear"):
            return
        self.run_worker(self._clear_session(), exclusive=True)
