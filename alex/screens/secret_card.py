"""机密输入卡与出网确认卡。

两张卡都挂在对话流末尾，不是模态层：

``SecretCard``
    用户在自己机器上填 token / 密码 / 账号 / 任何模型声明的字段。值只经
    ``submit`` 回调进会话侧的 RPC，既不出现在卡片状态里，也不进事件和模型
    上下文。回车提交，Esc 取消。

    字段完全由 payload 决定：几个、叫什么、遮不遮罩、要不要落盘、能不能留空，
    都是模型给的；卡片不自己猜种类。

``SecretUseCard``
    句柄要出网前先出示去向，用户选「允许一次 / 该主机总是允许 / 拒绝」。

两张卡答完都原地收起成一行，和 ``AskChoice`` 的 ``mark_answer`` 一致。
"""

from __future__ import annotations

from typing import Any, Callable

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

# 常见种类的漂亮标签；模型自己发明的种类直接把它写上卡片
KIND_LABELS = {
    "token": "Token",
    "password": "Password",
    "username": "Account",
    "account": "Account",
    "email": "Email",
    "private-key": "Private key",
    "api-key": "API key",
}

# 标题默认按"像不像登录"猜一个；模型可以用 title 直接覆盖
_LOGIN_KINDS = {"password", "username", "account", "email", "user", "login"}

# 模型自己写的种类里常见的缩写：标签里保持大写，别变成 "Ca Path"
_ACRONYMS = {
    "ca",
    "db",
    "ip",
    "id",
    "url",
    "uri",
    "ssh",
    "ssl",
    "tls",
    "api",
    "aws",
    "gcp",
    "s3",
    "os",
    "ui",
    "vm",
    "sql",
    "jwt",
    "otp",
    "pin",
    "sms",
    "http",
    "https",
    "ftp",
    "dns",
    "tcp",
    "udp",
    "gpu",
    "cpu",
}


def mask_value(length: int) -> str:
    """卡片上代表"已存了一个值"的点：长度封顶，避免一行被撑爆。"""
    return "•" * max(0, min(int(length or 0), 24))


def _titleize(kind: str) -> str:
    """``ca-path`` -> ``CA path``，``download-code`` -> ``Download code``。"""
    words = [word for word in kind.replace("-", " ").replace("_", " ").split() if word]
    if not words:
        return ""
    out: list[str] = []
    for index, word in enumerate(words):
        lowered = word.lower()
        if lowered in _ACRONYMS:
            out.append(lowered.upper())
        elif index == 0:
            out.append(lowered[:1].upper() + lowered[1:])
        else:
            out.append(lowered)
    return " ".join(out)


def field_label(item: dict[str, Any]) -> str:
    """一行输入框左边的标签。"""
    label = str(item.get("label") or "").strip()
    if not label:
        kind = str(item.get("kind") or "").strip()
        label = KIND_LABELS.get(kind) or _titleize(kind) or "Value"
    if item.get("optional"):
        label += " (optional)"
    return label


class SecretCard(Vertical):
    """在聊天里就地收一次凭据。值一经提交就不再留在控件上。"""

    can_focus = True

    DEFAULT_CSS = """
    SecretCard {
        width: 1fr;
        height: auto;
        margin: 1 0 1 0;
        padding: 0 1;
        border: round $warning 35%;
        background: $surface;
    }
    SecretCard:focus-within {
        border: round $warning;
    }
    SecretCard .sc-head {
        width: 1fr;
        height: 1;
    }
    SecretCard .sc-title {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    SecretCard .sc-right {
        width: auto;
        height: 1;
        padding: 0 0 0 2;
        color: $text-muted;
    }
    SecretCard .sc-purpose {
        width: 1fr;
        height: auto;
        margin: 0 0 0 2;
        color: $text-muted;
    }
    SecretCard .sc-row {
        width: 1fr;
        height: 1;
        margin: 1 0 0 2;
    }
    SecretCard .sc-label {
        width: auto;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $secondary;
    }
    SecretCard .sc-warn {
        width: auto;
        height: 1;
        display: none;
        padding: 0 0 0 1;
        color: $error;
    }
    SecretCard .sc-warn.-on {
        display: block;
    }
    /* 窄屏 / 标签太长：标签在上、输入框在下，中文标签也能读全 */
    SecretCard.-stacked .sc-row {
        layout: vertical;
        height: auto;
    }
    SecretCard.-stacked .sc-label {
        width: 1fr;
        height: 1;
    }
    SecretCard.-stacked .sc-field {
        width: 1fr;
    }
    SecretCard.-stacked .sc-warn {
        width: 1fr;
        padding: 0;
    }
    SecretCard .sc-field {
        width: 1fr;
        height: 1;
        padding: 0 1;
        /* 带边框的输入框只有一行高时正文会被裁掉 */
        border: none !important;
        background: $panel;
        color: $foreground;
    }
    SecretCard .sc-field:focus {
        background: $boost;
    }
    SecretCard .sc-handle {
        width: 1fr;
        height: auto;
        margin: 1 0 0 2;
        color: $text-muted;
    }
    SecretCard .sc-stored {
        width: 1fr;
        height: auto;
        margin: 1 0 0 2;
        color: $text-muted;
    }
    SecretCard .sc-note {
        width: 1fr;
        height: auto;
        margin: 0 0 0 2;
        color: $text-muted;
    }
    SecretCard .sc-foot {
        width: 1fr;
        /* 1 行内容 + 1 行上边框：写 1 会把文字整行裁掉 */
        height: 2;
        margin: 1 0 0 0;
        padding: 0;
        border-top: solid $primary 25%;
    }
    SecretCard .sc-foot-left {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $warning;
    }
    SecretCard .sc-foot-right {
        width: auto;
        height: 1;
        padding: 0 0 0 2;
        color: $text-muted;
    }
    SecretCard .sc-answer {
        width: 1fr;
        height: 1;
        display: none;
    }
    SecretCard .sc-dot {
        width: 2;
        height: 1;
        color: $success;
    }
    SecretCard .sc-answer-text {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $text-muted;
    }
    SecretCard .sc-answer-right {
        width: auto;
        height: 1;
        padding: 0 0 0 2;
        color: $text-muted;
    }
    SecretCard.-answered {
        padding: 0;
        border: none;
        background: transparent;
    }
    SecretCard.-answered:focus-within {
        border: none;
    }
    SecretCard.-answered .sc-head,
    SecretCard.-answered .sc-purpose,
    SecretCard.-answered .sc-row,
    SecretCard.-answered .sc-handle,
    SecretCard.-answered .sc-stored,
    SecretCard.-answered .sc-note,
    SecretCard.-answered .sc-foot {
        display: none;
    }
    SecretCard.-answered .sc-answer {
        display: block;
    }
    SecretCard.-answered .sc-dot {
        color: $text-muted;
    }
    SecretCard.-saved .sc-dot {
        color: $success;
    }
    """

    def __init__(
        self,
        payload: dict[str, Any],
        submit: Callable[[str, dict[str, str]], None],
        cancel: Callable[[str], None],
    ) -> None:
        super().__init__()
        from alex.core.secrets import normalize_field

        self._payload = dict(payload)
        self.request_id = str(payload.get("request_id") or "")
        self.secret_name = str(payload.get("name") or "SECRET")
        self.purpose = str(payload.get("purpose") or "").strip()
        self.path = str(payload.get("path") or ".alex/secrets.json")
        self.stored = [
            str(item) for item in payload.get("stored") or [] if str(item).strip()
        ]
        fields: list[dict[str, Any]] = []
        for item in payload.get("fields") or []:
            field = normalize_field(item)
            if not field:
                continue
            if any(existing["name"] == field["name"] for existing in fields):
                continue
            fields.append(field)
        if not fields:
            single = normalize_field(
                {"name": self.secret_name, "kind": payload.get("kind")}
            )
            if single:
                fields = [single]
        if not fields:
            fields = [
                {
                    "name": self.secret_name,
                    "kind": "token",
                    "label": "",
                    "mask": True,
                    "store": True,
                    "optional": False,
                    "placeholder": "",
                }
            ]
        self.fields = fields
        self._submit_cb = submit
        self._cancel_cb = cancel
        self._inputs: list[Input] = []
        self._labels: list[Static] = []
        self._warns: list[Static] = []
        self._foot_right_w: Static | None = None
        self._pending_values: dict[str, str] = {}
        self._answer_text = ""
        self._submitted = False
        self._done = False

    # ------------------------------------------------------------------ 文案
    @property
    def is_login(self) -> bool:
        """默认标题用：多字段且带登录类字段才叫 Login，其余一律 Secret。"""
        if len(self.fields) < 2:
            return False
        return any(item["kind"] in _LOGIN_KINDS for item in self.fields)

    @property
    def stores_all(self) -> bool:
        return all(item["store"] for item in self.fields)

    @property
    def stores_none(self) -> bool:
        return not any(item["store"] for item in self.fields)

    @property
    def title_text(self) -> str:
        explicit = str(self._payload.get("title") or "").strip()
        if explicit:
            return explicit
        return "Login" if self.is_login else "Secret"

    def _title(self) -> Text:
        text = Text()
        text.append("⚠ ", style=f"bold {self.app.current_theme.warning}")
        text.append(self.title_text, style="bold")
        if self.secret_name:
            text.append(" · ")
            text.append(self.secret_name)
        return text

    def _handles(self) -> str:
        return " + ".join("{{secret:" + item["name"] + "}}" for item in self.fields)

    def _stored_line(self) -> str:
        if not self.stored:
            return ""
        handles = " ".join("{{secret:" + item + "}}" for item in self.stored)
        return f"Already stored, not asked again: {handles}"

    def _note(self) -> str:
        if self.stores_none:
            return (
                "Not saved to disk · usable for about 5 minutes (reusable until it "
                "expires) · then forgotten"
            )
        if self.stores_all:
            return f"Saved in {self.path} · this project only · reused without asking"
        count = sum(1 for item in self.fields if not item["store"])
        verb = "stays" if count == 1 else "stay"
        return (
            f"Saved in {self.path} · this project only · "
            f"{count} field{'s' if count > 1 else ''} {verb} in memory only (~5 min)"
        )

    def _foot_left(self) -> str:
        if self.stores_none:
            return "Memory only · forgotten in ~5 min"
        if self.stores_all:
            return "Needs your input · project only"
        return "Needs your input · part of it is never saved"

    def _submit_hint(self) -> str:
        if self.stores_all:
            return "Enter Save for this project · Esc Cancel"
        return "Enter Continue · Esc Cancel"

    def _focused_index(self) -> int:
        focused = self.app.focused
        if focused in self._inputs:
            return self._inputs.index(focused)
        return len(self._inputs) - 1

    def _foot_right(self) -> str:
        # Enter 的语义跟着焦点走：非末项是"下一项"，末项才是提交
        if self._focused_index() < len(self._inputs) - 1:
            return "Enter Next · Esc Cancel"
        return self._submit_hint()

    def _label_cells(self) -> int:
        """按真实显示宽度量标签：中文占两列，不能按字符数算。"""
        labels = [field_label(item) for item in self.fields]
        return max((cell_len(label) for label in labels), default=8)

    def _relayout(self) -> None:
        """宽屏按显示宽度对齐标签；窄屏或标签太长改成上下堆叠。"""
        available = self.size.width - 4  # 去掉边框与左右 padding
        if available <= 0:
            return
        needed = self._label_cells() + 2
        stacked = available < 64 or needed > min(40, available - 24)
        self.set_class(stacked, "-stacked")
        for label in self._labels:
            # 宽屏给标签固定列宽；堆叠时清掉内联宽度，交给 CSS 的 1fr
            label.styles.width = None if stacked else needed

    # ------------------------------------------------------------------ 渲染
    def compose(self) -> ComposeResult:
        with Horizontal(classes="sc-head"):
            yield Static(self._title(), classes="sc-title", markup=False)
            yield Static("never sent to the model", classes="sc-right", markup=False)
        if self.purpose:
            yield Static(self.purpose, classes="sc-purpose", markup=False)
        self._inputs = []
        self._labels = []
        self._warns = []
        for item in self.fields:
            label = Static(field_label(item), classes="sc-label", markup=False)
            field = Input(
                placeholder=str(item.get("placeholder") or ""),
                password=bool(item["mask"]),
                classes="sc-field",
            )
            warn = Static("", classes="sc-warn", markup=False)
            self._inputs.append(field)
            self._labels.append(label)
            self._warns.append(warn)
            with Horizontal(classes="sc-row"):
                yield label
                yield field
                yield warn
        handle = Text()
        handle.append("Model sees ", style="")
        handle.append(self._handles(), style=f"bold {self.app.current_theme.accent}")
        handle.append(" · not the value")
        yield Static(handle, classes="sc-handle", markup=False)
        stored = self._stored_line()
        if stored:
            yield Static(stored, classes="sc-stored", markup=False)
        yield Static(self._note(), classes="sc-note", markup=False)
        self._foot_right_w = Static(self._foot_right(), classes="sc-foot-right", markup=False)
        with Horizontal(classes="sc-foot"):
            yield Static(self._foot_left(), classes="sc-foot-left", markup=False)
            yield self._foot_right_w
        yield Horizontal(
            Static("●", classes="sc-dot"),
            Static("", classes="sc-answer-text"),
            Static(self.path, classes="sc-answer-right"),
            classes="sc-answer",
        )

    def on_mount(self) -> None:
        if self._done:
            # 卡片挂载前请求就已经收口：直接把收起行补上
            self._apply_mark()
            return
        self._relayout()
        self._focus_first_empty()
        self._update_foot()

    def on_resize(self, event: events.Resize) -> None:
        self._relayout()

    def _focus_first_empty(self) -> None:
        for field in self._inputs:
            if not field.value:
                field.focus()
                return
        if self._inputs:
            self._inputs[0].focus()

    def _update_foot(self) -> None:
        if self._foot_right_w is not None:
            self._foot_right_w.update(self._foot_right())

    def _clear_warns(self) -> None:
        for warn in self._warns:
            warn.remove_class("-on")

    def _show_required(self, index: int) -> None:
        self._clear_warns()
        if 0 <= index < len(self._warns):
            self._warns[index].update("⚠ Required")
            self._warns[index].add_class("-on")

    # ------------------------------------------------------------------ 键盘
    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if self._submitted or self._done:
            return
        try:
            index = self._inputs.index(event.input)
        except ValueError:
            index = len(self._inputs) - 1
        if index < len(self._inputs) - 1:
            # 还没到最后一项：Enter 只是去下一项，不提交整张卡
            self._inputs[index + 1].focus()
            self._update_foot()
            return
        self.submit_values()

    def on_input_changed(self, event: Input.Changed) -> None:
        # 一开始打字就撤掉"必填"提示
        self._clear_warns()

    def on_input_blurred(self, event: Input.Blurred) -> None:
        self._update_foot()

    def on_key(self, event: events.Key) -> None:
        if self._done:
            return
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            self.handle_escape()

    # ------------------------------------------------------------------ 提交
    def submit_values(self) -> None:
        if self._submitted or self._done:
            return
        values: dict[str, str] = {}
        for index, (field, item) in enumerate(zip(self._inputs, self.fields)):
            value = field.value
            if not value:
                if item["optional"]:
                    # 可选字段留空就是"没有"，不拦提交
                    continue
                # 缺必填项：在框旁边说明原因，而不是静默移焦点
                self._show_required(index)
                field.focus()
                self._update_foot()
                return
            values[item["name"]] = value
        if not values:
            return
        self._submitted = True
        self._clear_warns()
        self._pending_values = dict(values)
        # 值不再留在控件上：即便重绘、截图或切标签，也读不到已提交的内容
        for field in self._inputs:
            field.value = ""
        self._submit_cb(self.request_id, values)

    def reset_submission(self) -> None:
        """提交失败时允许用户重新填。"""
        if not self._done:
            self._submitted = False
            self._clear_warns()
            for field, item in zip(self._inputs, self.fields):
                field.value = self._pending_values.get(item["name"], "")
            self._focus_first_empty()
            self._update_foot()

    def handle_escape(self) -> None:
        if self._done or self._submitted:
            return
        self._submitted = True
        self._cancel_cb(self.request_id)

    # ------------------------------------------------------------------ 收起
    def mark_state(self, status: str, summary: str = "") -> None:
        """请求结束：收起成一行，只留名字、状态和存放位置。"""
        if self._done:
            return
        self._done = True
        self._submitted = True
        self.can_focus = False
        self.add_class("-answered")
        self.set_class(status == "saved", "-saved")
        label = self.title_text
        self._answer_text = summary or (
            f"{label} · {self.secret_name} · {status or 'cancelled'}"
        )
        # 请求已经收口，值不需要再留在这张卡上
        self._pending_values = {}
        self._apply_mark()

    def _apply_mark(self) -> None:
        """收起后的那一行；卡片还没挂载时由 on_mount 补上。"""
        if not self._done:
            return
        try:
            self.query_one(".sc-answer-text", Static).update(self._answer_text)
            # 摘要里已经带了存放位置就不再右侧重复一遍；全一次性则没有位置可写
            if self.stores_none:
                right = "" if "not saved" in self._answer_text else "not saved"
            else:
                right = "" if self.path in self._answer_text else self.path
            self.query_one(".sc-answer-right", Static).update(right)
        except Exception:  # 尚未 compose：on_mount 会再试一次
            pass


class SecretUseCard(Vertical):
    """句柄出网前的确认卡：允许一次 / 该主机记住 / 拒绝。"""

    can_focus = True

    DEFAULT_CSS = """
    SecretUseCard {
        width: 1fr;
        height: auto;
        margin: 1 0 1 0;
        padding: 0 1;
        border: round $warning 35%;
        background: $surface;
    }
    SecretUseCard:focus {
        border: round $warning;
    }
    SecretUseCard .su-head {
        width: 1fr;
        height: 1;
    }
    SecretUseCard .su-title {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    SecretUseCard .su-right {
        width: auto;
        height: 1;
        padding: 0 0 0 2;
        color: $text-muted;
    }
    SecretUseCard .su-detail {
        width: 1fr;
        height: auto;
        margin: 0 0 0 2;
        color: $text-muted;
    }
    SecretUseCard .su-row {
        width: 1fr;
        height: 1;
        margin: 0 0 0 2;
    }
    SecretUseCard .su-name {
        width: auto;
        height: 1;
        color: $foreground;
    }
    SecretUseCard .su-where {
        width: 1fr;
        height: 1;
        padding: 0 0 0 2;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $text-muted;
    }
    SecretUseCard .su-foot {
        width: 1fr;
        /* 1 行内容 + 1 行上边框 */
        height: 2;
        margin: 1 0 0 0;
        padding: 0;
        border-top: solid $primary 25%;
    }
    SecretUseCard .su-hint {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $text-muted;
    }
    SecretUseCard .su-answer {
        width: 1fr;
        height: 1;
        display: none;
    }
    SecretUseCard .su-dot {
        width: 2;
        height: 1;
        color: $text-muted;
    }
    SecretUseCard .su-answer-text {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $text-muted;
    }
    SecretUseCard.-answered {
        padding: 0;
        border: none;
        background: transparent;
    }
    SecretUseCard.-answered .su-head,
    SecretUseCard.-answered .su-detail,
    SecretUseCard.-answered .su-row,
    SecretUseCard.-answered .su-foot {
        display: none;
    }
    SecretUseCard.-answered .su-answer {
        display: block;
    }
    SecretUseCard.-allowed .su-dot {
        color: $success;
    }
    SecretUseCard.-denied .su-dot {
        color: $error;
    }
    """

    def __init__(
        self,
        payload: dict[str, Any],
        choose: Callable[[str, str], None],
    ) -> None:
        super().__init__()
        self._payload = dict(payload)
        self.request_id = str(payload.get("request_id") or "")
        self.host = str(payload.get("host") or "unknown")
        self.tool = str(payload.get("tool") or "")
        self.names = [str(item) for item in payload.get("names") or []]
        self.oneshot = {
            str(item) for item in payload.get("oneshot") or [] if str(item).strip()
        }
        self.detail = str(payload.get("detail") or "").strip()
        self._choose_cb = choose
        self._answer_text = ""
        self._answered = False

    def compose(self) -> ComposeResult:
        title = Text()
        title.append("⚠ ", style=f"bold {self.app.current_theme.warning}")
        title.append("Confirm use", style="bold")
        title.append(" · ")
        title.append(self.host)
        with Horizontal(classes="su-head"):
            yield Static(title, classes="su-title", markup=False)
            yield Static("value stays local", classes="su-right", markup=False)
        if self.detail:
            yield Static(self.detail, classes="su-detail", markup=False)
        elif self.tool:
            yield Static(f"via {self.tool}", classes="su-detail", markup=False)
        for name in self.names:
            with Horizontal(classes="su-row"):
                yield Static(f"→ {{secret:{name}}}", classes="su-name", markup=False)
                where = self.host
                if name in self.oneshot:
                    where += " · memory only, ~5 min"
                yield Static(where, classes="su-where", markup=False)
        with Horizontal(classes="su-foot"):
            yield Static(self._hint(), classes="su-hint", markup=False)
        yield Horizontal(
            Static("●", classes="su-dot"),
            Static("", classes="su-answer-text"),
            classes="su-answer",
        )

    def _hint(self) -> str:
        """一次性值没有"记住"这回事：别给一个不会生效的选项。"""
        if self.names and all(name in self.oneshot for name in self.names):
            return "Enter Allow once · Esc Deny"
        if self.oneshot:
            return "Enter Allow once · A Always for stored ones · Esc Deny"
        return f"Enter Allow once · A Always for {self.host} · Esc Deny"

    def on_mount(self) -> None:
        if self.has_class("-answered"):
            self._apply_mark()
            return
        self.focus()

    def on_key(self, event: events.Key) -> None:
        if self._answered:
            return
        key = event.key
        if key == "enter":
            event.stop()
            event.prevent_default()
            self.action_allow()
        elif key == "a":
            event.stop()
            event.prevent_default()
            self.action_always()
        elif key == "escape":
            event.stop()
            event.prevent_default()
            self.action_deny()

    def on_click(self, event: events.Click) -> None:
        # 鼠标点卡片任意处等于允许一次，避免必须找键盘
        if self._answered:
            return
        event.stop()
        self.action_allow()

    def _choose(self, choice: str) -> None:
        if self._answered:
            return
        self._answered = True
        self._choose_cb(self.request_id, choice)

    def action_allow(self) -> None:
        self._choose("allow")

    def action_always(self) -> None:
        self._choose("always")

    def action_deny(self) -> None:
        self._choose("deny")

    def reset_submission(self) -> None:
        if not self._answered:
            return
        self._answered = False

    def mark_state(self, choice: str) -> None:
        if self.has_class("-answered"):
            return
        self._answered = True
        self.can_focus = False
        self.add_class("-answered")
        self.set_class(choice in {"allow", "always"}, "-allowed")
        self.set_class(choice == "deny", "-denied")
        names = " + ".join(self.names) or "Secret"
        if choice == "allow":
            self._answer_text = f"{names} sent to {self.host} once"
        elif choice == "always":
            self._answer_text = f"{names} · always for {self.host}"
        else:
            self._answer_text = f"{names} not sent to {self.host}"
        self._apply_mark()

    def _apply_mark(self) -> None:
        """收起后的那一行；卡片还没挂载时由 on_mount 补上。"""
        if not self._answer_text:
            return
        try:
            self.query_one(".su-answer-text", Static).update(self._answer_text)
        except Exception:  # 尚未 compose：on_mount 会再试一次
            pass
