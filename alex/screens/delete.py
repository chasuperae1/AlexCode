"""设置页的删除确认弹窗：默认停在 Cancel，危险项需要再按一次方向键。"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from alex.screens.modal_base import OptionListModal

DELETE = "delete"
CANCEL = "cancel"


class DeleteScreen(OptionListModal):
    """二次确认一次删除；返回选项 id（DELETE 表示选择危险项）。"""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", priority=True),
        Binding("ctrl+c", "cancel", "Cancel", show=False),
    ]

    DEFAULT_CSS = """
    DeleteScreen {
        align: center middle;
        background: black 60%;
    }
    DeleteScreen #delete-panel {
        width: 72;
        max-width: 92%;
        height: auto;
        border: round $warning;
        background: $background;
        padding: 1 1;
    }
    DeleteScreen #delete-title {
        color: $warning;
        text-style: bold;
        height: 1;
    }
    DeleteScreen #delete-subtitle {
        color: $primary;
        text-style: bold;
        height: auto;
    }
    DeleteScreen #delete-detail {
        height: auto;
        margin: 1 0;
        color: $foreground;
    }
    DeleteScreen #delete-options {
        height: auto;
        background: $background;
    }
    DeleteScreen #delete-hint {
        height: 1;
        margin-top: 1;
        color: $text-muted;
    }
    """

    def __init__(
        self,
        title: str,
        subtitle: str,
        detail: str,
        action_label: str,
    ) -> None:
        super().__init__()
        self._title = title
        self._subtitle = subtitle
        self._detail = detail
        self._action_label = action_label

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-panel"):
            yield Static(self._title, id="delete-title")
            yield Static(self._subtitle, id="delete-subtitle")
            yield Static(self._detail, id="delete-detail")
            yield OptionList(id="delete-options")
            yield Static(
                "↑/↓ move · Enter select · Esc cancel", id="delete-hint"
            )

    def on_mount(self) -> None:
        options = self.query_one("#delete-options", OptionList)
        options.add_option(Option("Cancel", id=CANCEL))
        options.add_option(Option(self._action_label, id=DELETE))
        self._focus_list(options)

    def action_cancel(self) -> None:
        self.dismiss(CANCEL)
