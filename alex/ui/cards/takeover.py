"""Human takeover card for login, SSO and other manual-only steps.

The card deliberately reuses ``PermissionDiffCard``: same 4px border, one-line
header, fixed bottom action row and key + label actions. Only the middle body
and state machine are different.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from rich.text import Text
from textual.binding import Binding

from alex.ui.cards.permission_diff import PermissionDiffCard


_CN = re.compile(r"[\u3400-\u9fff]")
_TARGET_FALLBACK = "Manual step"


def _plain_target(value: Any) -> str:
    """UI labels are English; drop CJK characters from model-supplied labels."""
    text = _CN.sub("", str(value or "")).strip(" ·-—")
    text = " ".join(text.split())
    return text[:40] or _TARGET_FALLBACK


def _mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


class TakeoverCard(PermissionDiffCard):
    """A permission-card-shaped card that hands control to the user.

    States:
      waiting  -> Enter Start takeover / Esc Cancel
      active   -> Enter Finish takeover / Esc Cancel
      checking -> no action while the session verifies the page
      done     -> collapsed to one successful line
      stop     -> collapsed to one cancelled line
    """

    can_focus = True

    BINDINGS = [
        Binding("enter", "primary", "Start / finish takeover", show=False, priority=True),
        Binding("escape", "cancel", "Cancel takeover", show=False, priority=True),
    ]

    DEFAULT_CSS = PermissionDiffCard.DEFAULT_CSS.replace(
        "PermissionDiffCard", "TakeoverCard"
    ) + """
    TakeoverCard.-active {
        border: round $primary 55%;
    }
    TakeoverCard.-done {
        border: round $success 35%;
    }
    TakeoverCard.-done:focus,
    TakeoverCard.-done:focus-within {
        border: round $success;
    }
    TakeoverCard.-stop {
        border: round $error 35%;
    }
    TakeoverCard.-stop:focus,
    TakeoverCard.-stop:focus-within {
        border: round $error;
    }
    TakeoverCard.-done .tdc-body,
    TakeoverCard.-stop .tdc-body,
    TakeoverCard.-done .pdc-foot,
    TakeoverCard.-stop .pdc-foot {
        display: none;
    }
    TakeoverCard .pdc-label {
        width: 1fr;
    }
    TakeoverCard .pdc-actions {
        width: auto;
    }
    TakeoverCard .pdc-act {
        height: 1;
    }
    """

    def __init__(
        self,
        payload: dict,
        theme,
        on_choice: Callable[[str], None],
        **kwargs,
    ) -> None:
        data = dict(payload or {})
        data.setdefault("tool", "Manual step")
        # A takeover card has no diff; PermissionDiffCard still gives us its
        # header, body shell and fixed action row for free.
        data["diff"] = ""
        data["allow_always"] = False
        self._takeover_target = _plain_target(
            data.get("target") or data.get("tool") or ""
        )
        self._takeover_session = str(data.get("session") or data.get("request_id") or "")[:6]
        self._started_at = time.monotonic()
        self._timer = None
        super().__init__(data, theme, on_choice, **kwargs)
        self.add_class("takeover-card")
        self._max_lines = 6
        self._lines = self._body_lines("waiting")
        self._foot_hint.display = False
        self._allow._action = "start"
        self._allow.update(self._act_label("Enter", "Start takeover"))
        self._deny._action = "cancel"
        self._deny.update(self._act_label("Esc", "Cancel"))
        self._state = "waiting"

    # ------------------------------------------------------------ 文案
    def _body_lines(self, state: str) -> list[Text]:
        theme = self._theme
        target = self._takeover_target
        lines: list[Text] = []
        if state == "waiting":
            lines.append(
                Text(f"Complete the {target} sign-in.", style=f"bold {theme.foreground}")
            )
            lines.append(
                Text(
                    "Alex is paused. Press Enter when you are done.",
                    style=theme.foreground,
                )
            )
            lines.append(
                Text(
                    f"Browser · session {self._takeover_session or 'current'}",
                    style=theme.secondary,
                )
            )
            lines.append(
                Text(
                    "Passwords and codes stay in the browser.",
                    style=theme.secondary,
                )
            )
        elif state == "active":
            lines.append(
                Text(f"Finish the {target} sign-in.", style=f"bold {theme.foreground}")
            )
            lines.append(
                Text(
                    "Press Enter when done. Alex resumes the blocked step.",
                    style=theme.foreground,
                )
            )
            lines.append(
                Text(
                    "Agent paused · no pointer movement.",
                    style=theme.warning,
                )
            )
        elif state == "checking":
            lines.append(
                Text("Handing control back to Alex.", style=f"bold {theme.foreground}")
            )
            lines.append(
                Text("Takeover reported complete.", style=theme.secondary)
            )
        return lines

    def _header_path(self) -> Text:
        theme = self._theme
        state = getattr(self, "_state", "waiting")
        icon, label, style = {
            "waiting": ("⚠", "Takeover required", theme.warning),
            "active": ("●", "Takeover active", theme.primary),
            "checking": ("…", "Resuming work", theme.accent),
            "done": ("✓", "Takeover complete", theme.success),
            "stop": ("⊘", "Takeover cancelled", theme.error),
        }.get(state, ("⚠", "Takeover required", theme.warning))
        text = Text()
        text.append(f"{icon}  ", style=f"bold {style}")
        text.append(label, style=theme.foreground)
        return text

    def _header_counts(self) -> Text:
        return Text(self._takeover_target, style=self._theme.secondary)

    def _hint_text(self) -> Text:
        state = getattr(self, "_state", "waiting")
        if state == "done":
            label = "Agent resumed"
        elif state == "stop":
            label = "Agent stopped"
        elif state == "checking":
            label = "handoff"
        else:
            label = _mmss(time.monotonic() - self._started_at)
        return Text(label, style=self._theme.secondary)

    def _state_text(self) -> Text:
        theme = self._theme
        state = self._state
        text = Text()
        if state == "waiting":
            text.append("Takeover required", style=f"bold {theme.warning}")
            text.append(
                f" · Alex · {self._takeover_target}",
                style=theme.secondary,
            )
        elif state == "active":
            text.append("Taking over", style=f"bold {theme.primary}")
            text.append(
                f" · Alex paused · {self._takeover_target}",
                style=theme.secondary,
            )
        elif state == "checking":
            text.append("Handing back", style=f"bold {theme.accent}")
            text.append(
                f" · Alex paused · {self._takeover_target}",
                style=theme.secondary,
            )
        return text

    # ------------------------------------------------------------ 状态
    def _refresh_state(self) -> None:
        if not hasattr(self, "_foot"):
            return
        state = getattr(self, "_state", "waiting")
        self.set_class(state == "active", "-active")
        self.set_class(state == "done", "-done")
        self.set_class(state == "stop", "-stop")
        self._path_static.update(self._header_path())
        self._counts_static.update(self._header_counts())
        self._hint_static.update(self._hint_text())
        self._foot_label.update(self._state_text())
        self._foot.display = state not in {"done", "stop"}
        self._actions.display = state in {"waiting", "active"}
        self._foot_hint.display = False
        if state == "waiting":
            self._allow._action = "start"
            self._allow.update(self._act_label("Enter", "Start takeover"))
        elif state == "active":
            self._allow._action = "complete"
            self._allow.update(self._act_label("Enter", "Finish takeover"))
        if getattr(self, "_ready", False):
            self._lines = self._body_lines(state)
            self._write_lines()
            self._sync_body_height()

    def _sync_body_height(self) -> None:
        if not getattr(self, "_ready", False) or self._state in {"done", "stop"}:
            return
        width = max(20, int(self._code.size.width or self.size.width or 80) - 2)
        rows = 0
        for line in self._lines:
            plain = line.plain
            rows += max(1, (len(plain) + width - 1) // width)
        self._code.styles.height = min(max(1, rows), self._max_lines)

    def on_resize(self, event) -> None:
        self._sync_body_height()

    def set_state(self, state: str) -> None:
        if state not in {"waiting", "active", "checking", "done", "stop"}:
            return
        self._state = state
        settled = state in {"done", "stop"}
        # 终态卡不参与焦点：Tab 不再停在它上面，也不把光标从输入框拉走
        self.can_focus = not settled
        if state in {"done", "stop"} and self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None
        self._refresh_state()
        if settled and self.has_focus:
            try:
                self.app.set_focus(self.app.query_one("#prompt"))
            except Exception:
                pass

    # ------------------------------------------------------------ 交互
    def choose(self, action: str) -> None:
        """Bypass PermissionChoiceMixin: takeover actions are not ALLOW/DENY."""
        if self._state not in {"waiting", "active"}:
            return
        if action == "start" and self._state != "waiting":
            return
        if action == "complete" and self._state != "active":
            return
        try:
            self._on_choice(action)
        except Exception:
            self.set_state("waiting")

    def action_primary(self) -> None:
        self.choose("start" if self._state == "waiting" else "complete")

    def action_cancel(self) -> None:
        self.choose("cancel")

    def action_toggle(self) -> None:
        # Header clicks must not collapse a pending takeover card.
        return

    def on_mount(self) -> None:
        super().on_mount()
        self._started_at = time.monotonic()
        self._timer = self.set_interval(1.0, self._tick)
        self._refresh_state()

    def _tick(self) -> None:
        if self._state in {"waiting", "active"}:
            self._hint_static.update(self._hint_text())

    def on_unmount(self) -> None:
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None
