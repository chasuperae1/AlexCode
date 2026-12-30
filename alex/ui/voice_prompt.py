"""输入框内嵌的语音输入前端组件（Textual，仅 UI 层）。

``VoicePromptBox`` 包裹现有的 :class:`alex.ui.widgets.PromptInput`：语音入口和
录音 / 转写 / 错误状态都在输入框内部原地切换，不额外占用行高，也不挤压聊天
显示区域。录音采集、音频上传与大模型转写请求由后续后端接入，本模块只提供
界面状态机和 ``Pressed`` 消息。

后端的接入约定：
- 点击输入框内的 ``Voice`` / ``Stop`` / ``Cancel`` / ``Retry`` 会发出
  ``VoicePromptBox.Pressed(state)``，``state`` 是点击前的状态。
- 宿主按 ``Pressed.state`` 驱动自己的录音 / 转写实现，并调用
  ``start_listening()`` / ``start_transcribing()`` / ``show_error()`` /
  ``finish_insert(text)`` / ``cancel()``。
- ``finish_insert(text)`` 只把最终文本插到光标处、保留草稿，不自动发送。
"""

from __future__ import annotations

import math
from enum import Enum

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.events import DescendantBlur, DescendantFocus
from textual.message import Message
from textual.widgets import Static

from alex.ui.widgets import PromptInput


DEFAULT_ERROR_MESSAGE = (
    "No speech detected. Check your microphone or try again."
)
LISTENING_DETAIL = "Speak now · transcription starts after stop"
TRANSCRIBING_DETAIL = "Waiting for the transcription model…"
_WAVE_BARS = "▁▂▃▄▅▆▇█"
_WAVE_WIDTH = 12


class VoiceInputState(str, Enum):
    """语音输入界面的五个状态。"""

    IDLE = "idle"
    LISTENING = "listening"
    TRANSCRIBING = "transcribing"
    INSERTED = "inserted"
    ERROR = "error"


def _wave_frame(step: int) -> str:
    """生成一帧纯视觉波形，不读取真实音频电平。"""
    chars: list[str] = []
    for index in range(_WAVE_WIDTH):
        value = (
            math.sin(step * 0.55 + index * 0.82)
            + math.sin(step * 0.23 + index * 0.37) * 0.4
            + 1.4
        ) / 2.8
        level = max(0, min(len(_WAVE_BARS) - 1, int(value * len(_WAVE_BARS))))
        chars.append(_WAVE_BARS[level])
    return "".join(chars)


def _format_elapsed(seconds: int) -> str:
    minutes, rest = divmod(max(0, int(seconds)), 60)
    return f"{minutes:02d}:{rest:02d}"


class _VoiceChip(Horizontal):
    """输入框内右侧的紧凑入口 / 操作按钮，不抢输入框焦点。"""

    DEFAULT_CSS = """
    _VoiceChip {
        width: auto;
        height: 1;
        margin: 0 0 0 2;
        color: $text-muted;
    }
    _VoiceChip .voice-chip-label {
        width: auto;
        height: 1;
        color: $text-muted;
    }
    _VoiceChip .voice-chip-key {
        width: auto;
        height: 1;
        margin: 0 0 0 1;
        color: $text-muted;
    }
    _VoiceChip:hover .voice-chip-label {
        color: $primary;
        text-style: underline;
    }
    _VoiceChip.-listening .voice-chip-label,
    _VoiceChip.-listening .voice-chip-key {
        color: $primary;
        text-style: bold;
    }
    _VoiceChip.-transcribing .voice-chip-label,
    _VoiceChip.-transcribing .voice-chip-key { color: $accent; }
    _VoiceChip.-inserted .voice-chip-label {
        color: $success;
        text-style: bold;
    }
    _VoiceChip.-error .voice-chip-label,
    _VoiceChip.-error .voice-chip-key { color: $error; }
    """

    can_focus = False

    class Clicked(Message):
        """内部消息：用户点击了输入框右侧的语音入口 / 操作。"""

    def __init__(self) -> None:
        super().__init__()
        self._state = VoiceInputState.IDLE
        self._label = Static("", classes="voice-chip-label")
        self._key = Static("", classes="voice-chip-key")
        self._render_state()

    @property
    def state(self) -> VoiceInputState:
        return self._state

    def compose(self) -> ComposeResult:
        yield self._label
        yield self._key

    def on_click(self, event) -> None:
        self.post_message(self.Clicked())
        event.stop()

    def set_state(self, state: VoiceInputState | str) -> None:
        self._state = VoiceInputState(state)
        self._render_state()

    def _render_state(self) -> None:
        self.set_class(self._state is VoiceInputState.LISTENING, "-listening")
        self.set_class(
            self._state is VoiceInputState.TRANSCRIBING, "-transcribing"
        )
        self.set_class(self._state is VoiceInputState.INSERTED, "-inserted")
        self.set_class(self._state is VoiceInputState.ERROR, "-error")

        labels = {
            VoiceInputState.IDLE: ("◉ Voice", "F8"),
            VoiceInputState.LISTENING: ("■ Stop", "F8"),
            VoiceInputState.TRANSCRIBING: ("✕ Cancel", "Esc"),
            VoiceInputState.INSERTED: ("✓ Inserted", ""),
            VoiceInputState.ERROR: ("◉ Retry", "F8"),
        }
        label, key = labels[self._state]
        self._label.update(label)
        self._key.update(key)
        self._key.display = bool(key)


class VoicePromptBox(Vertical):
    """把语音入口和状态融合进现有 ``PromptInput`` 的前端容器。

    外观、边框和焦点样式与原来的输入框保持一致；输入框内部的 ``TextArea``
    去掉自身边框，右侧放 ``◉ Voice F8``。录音 / 转写 / 错误时，内容区在
    同一位置原地切换为状态行，外框高度锁定为切换前高度，聊天区不缩放。
    """

    DEFAULT_CSS = """
    VoicePromptBox {
        height: auto;
        border: round $primary 40%;
        background: transparent;
        padding: 0 1;
    }
    VoicePromptBox.-focused {
        border: round $primary;
    }
    VoicePromptBox.-disabled {
        border: round $primary 25%;
    }
    VoicePromptBox.-listening {
        border: round $primary;
        background: transparent;
    }
    VoicePromptBox.-transcribing {
        border: round $accent 60%;
        background: transparent;
    }
    VoicePromptBox.-inserted {
        border: round $success 65%;
        background: transparent;
    }
    VoicePromptBox.-error {
        border: round $error 65%;
        background: transparent;
    }

    VoicePromptBox .voice-main-row {
        height: auto;
    }
    VoicePromptBox .voice-content {
        width: 1fr;
        height: auto;
    }
    VoicePromptBox .voice-prompt-input {
        width: 1fr;
    }
    VoicePromptBox .voice-inline {
        display: none;
        height: 1;
    }
    VoicePromptBox.-active .voice-prompt-input { display: none; }
    VoicePromptBox.-active .voice-inline { display: block; }

    VoicePromptBox .voice-inline-icon {
        width: 2;
        height: 1;
        color: $primary;
    }
    VoicePromptBox.-transcribing .voice-inline-icon { color: $accent; }
    VoicePromptBox.-error .voice-inline-icon {
        color: $error;
        text-style: bold;
    }
    VoicePromptBox .voice-inline-label {
        width: auto;
        height: 1;
        color: $primary;
        text-style: bold;
    }
    VoicePromptBox.-transcribing .voice-inline-label { color: $accent; }
    VoicePromptBox.-error .voice-inline-label { color: $error; }

    VoicePromptBox .voice-time {
        width: auto;
        height: 1;
        margin: 0 2 0 1;
        color: $text-muted;
    }
    VoicePromptBox .voice-wave {
        width: 12;
        height: 1;
        color: $primary;
        text-wrap: nowrap;
        overflow: hidden;
    }
    VoicePromptBox .voice-detail {
        width: 1fr;
        height: 1;
        margin: 0 0 0 2;
        color: $text-muted;
        text-wrap: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    VoicePromptBox.-error .voice-detail { color: $foreground; }
    VoicePromptBox .voice-hint {
        width: auto;
        height: 1;
        margin: 0 0 0 2;
        color: $text-muted;
    }
    """

    can_focus = False

    class Pressed(Message):
        """用户点击了输入框内的语音入口 / 操作；``state`` 是点击前的状态。"""

        def __init__(self, state: VoiceInputState) -> None:
            super().__init__()
            self.state = state

    def __init__(
        self,
        prompt: PromptInput | None = None,
        *,
        placeholder: str = "Ask anything…",
        error_message: str = DEFAULT_ERROR_MESSAGE,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._state = VoiceInputState.IDLE
        self._elapsed = 0
        self._wave_step = 0
        self._error_message = error_message.strip() or DEFAULT_ERROR_MESSAGE
        self._stable_height: int | None = None
        self._clock_timer = None
        self._wave_timer = None
        self._inserted_timer = None

        self._prompt = prompt or PromptInput(placeholder=placeholder)
        self._prompt.add_class("voice-prompt-input")
        self._prompt.set_frameless(True)

        self._chip = _VoiceChip()
        self._icon = Static("●", classes="voice-inline-icon")
        self._label = Static("", classes="voice-inline-label")
        self._time = Static("", classes="voice-time")
        self._wave = Static("", classes="voice-wave")
        self._detail = Static("", classes="voice-detail")
        self._hint = Static("", classes="voice-hint")

    # ------------------------------------------------------------ 对外属性
    @property
    def state(self) -> VoiceInputState:
        return self._state

    @property
    def elapsed_seconds(self) -> int:
        return self._elapsed

    @property
    def is_active(self) -> bool:
        """录音、转写或错误提示期间为 True。"""
        return self._state in {
            VoiceInputState.LISTENING,
            VoiceInputState.TRANSCRIBING,
            VoiceInputState.ERROR,
        }

    @property
    def prompt(self) -> PromptInput:
        """内部现有 PromptInput；文本、光标、图片占位符仍由它管理。"""
        return self._prompt

    @property
    def text(self) -> str:
        return self._prompt.text

    @text.setter
    def text(self, value: str) -> None:
        self._prompt.value = value

    # ------------------------------------------------------------ 对外动作
    def focus_prompt(self) -> None:
        """把焦点放回输入框（禁用或语音激活时不抢焦点）。"""
        if self._state in {VoiceInputState.IDLE, VoiceInputState.INSERTED}:
            if not self._prompt.disabled:
                self._prompt.focus()

    def insert_text(self, text: str) -> None:
        """在光标处插入文本，保留已有草稿；不触碰发送动作。"""
        if text:
            self._prompt.insert(text)

    def start_listening(self) -> None:
        """开始录音：输入框原地切到波形 + 计时，不显示实时字幕。"""
        self._stop_timers()
        self._capture_height()
        self._state = VoiceInputState.LISTENING
        self._elapsed = 0
        self._wave_step = 0
        self._apply_state()

    def start_transcribing(self) -> None:
        """停止录音后原地等待大模型返回最终文本。"""
        self._stop_timers()
        self._capture_height()
        self._state = VoiceInputState.TRANSCRIBING
        self._apply_state()

    def show_error(self, message: str | None = None) -> None:
        """在原地提示无语音 / 转写失败；草稿保留，取消后原样恢复。"""
        self._stop_timers()
        self._capture_height()
        text = (message or "").strip()
        if text:
            self._error_message = text
        self._state = VoiceInputState.ERROR
        self._apply_state()

    def cancel(self) -> None:
        """取消录音 / 转写 / 错误提示，恢复原草稿与输入框。"""
        self._stop_timers()
        self._state = VoiceInputState.IDLE
        self._elapsed = 0
        self._wave_step = 0
        self._restore_height()
        self._apply_state()
        self.focus_prompt()

    def reset(self) -> None:
        """``cancel()`` 的别名。"""
        self.cancel()

    def finish_insert(self, text: str, *, flash_seconds: float = 2.4) -> None:
        """把最终转写插到光标处，短暂显示 ``✓ Inserted`` 后回到空闲。

        只插入、不自动发送；已有草稿与光标位置保持不变。
        """
        self._stop_timers()
        self._restore_height()
        if text:
            self._prompt.insert(text)
        self._state = VoiceInputState.INSERTED
        self._apply_state()
        self.focus_prompt()
        if self.is_mounted:
            self._inserted_timer = self.set_timer(
                flash_seconds, self._end_inserted_flash
            )

    # ------------------------------------------------------------ 事件
    def compose(self) -> ComposeResult:
        with Horizontal(classes="voice-main-row"):
            with Vertical(classes="voice-content"):
                yield self._prompt
                with Horizontal(classes="voice-inline"):
                    yield self._icon
                    yield self._label
                    yield self._time
                    yield self._wave
                    yield self._detail
                    yield self._hint
            yield self._chip

    def on_mount(self) -> None:
        self._sync_focus_class()
        self.sync_prompt_disabled(self._prompt.disabled)
        self._apply_state()

    def on_unmount(self) -> None:
        self._stop_timers()
        if self._inserted_timer is not None:
            self._inserted_timer.stop()
            self._inserted_timer = None

    def on_descendant_focus(self, event: DescendantFocus) -> None:
        self.add_class("-focused")

    def on_descendant_blur(self, event: DescendantBlur) -> None:
        self.call_after_refresh(self._sync_focus_class)

    def _sync_focus_class(self) -> None:
        self.set_class(self.has_focus_within, "-focused")

    def sync_prompt_disabled(self, disabled: bool) -> None:
        """输入框禁用时同步外框状态，语音入口随之不可点。"""
        self.set_class(disabled, "-disabled")

    def on__voice_chip_clicked(self, event: _VoiceChip.Clicked) -> None:
        event.stop()
        if self._prompt.disabled or self._state is VoiceInputState.INSERTED:
            return
        self.post_message(self.Pressed(self._state))

    def on_click(self, event) -> None:
        # 点击边框 / 左侧留白时，把焦点还给输入框。
        if self._state in {VoiceInputState.IDLE, VoiceInputState.INSERTED}:
            self.focus_prompt()

    # ------------------------------------------------------------ 内部实现
    def _capture_height(self) -> None:
        height = self.region.height
        if self._stable_height is None and height > 0:
            self._stable_height = height

    def _restore_height(self) -> None:
        self._stable_height = None
        self.styles.height = "auto"

    def _end_inserted_flash(self) -> None:
        self._inserted_timer = None
        if self._state is VoiceInputState.INSERTED:
            self._state = VoiceInputState.IDLE
            self._apply_state()

    def _apply_state(self) -> None:
        active = self._state in {
            VoiceInputState.LISTENING,
            VoiceInputState.TRANSCRIBING,
            VoiceInputState.ERROR,
        }
        self.set_class(active, "-active")
        self.set_class(self._state is VoiceInputState.LISTENING, "-listening")
        self.set_class(
            self._state is VoiceInputState.TRANSCRIBING, "-transcribing"
        )
        self.set_class(self._state is VoiceInputState.ERROR, "-error")
        self.set_class(self._state is VoiceInputState.INSERTED, "-inserted")

        if active and self._stable_height is not None:
            # 保持在切换前的高度：多行草稿时聊天区也不会跳动。
            self.styles.height = max(3, self._stable_height)
        elif not active and self._state is VoiceInputState.IDLE:
            self.styles.height = "auto"

        self._chip.set_state(self._state)
        self._prompt.read_only = active
        self._render_inline()
        self._sync_timers()

    def _render_inline(self) -> None:
        if self._state is VoiceInputState.LISTENING:
            self._icon.update("●")
            self._label.update("Listening")
            self._time.update(_format_elapsed(self._elapsed))
            self._time.display = True
            self._wave.update(_wave_frame(self._wave_step))
            self._wave.display = True
            self._detail.update(LISTENING_DETAIL)
            self._hint.update("Esc cancel")
            self._hint.display = True
        elif self._state is VoiceInputState.TRANSCRIBING:
            self._icon.update("◌")
            self._label.update("Transcribing…")
            self._time.update("")
            self._time.display = False
            self._wave.update("")
            self._wave.display = False
            self._detail.update(TRANSCRIBING_DETAIL)
            self._hint.update("")
            self._hint.display = False
        elif self._state is VoiceInputState.ERROR:
            self._icon.update("!")
            self._label.update("Voice unavailable")
            self._time.update("")
            self._time.display = False
            self._wave.update("")
            self._wave.display = False
            self._detail.update(self._error_message)
            self._hint.update("Esc dismiss")
            self._hint.display = True

    def _sync_timers(self) -> None:
        self._stop_timers()
        if not self.is_mounted:
            return
        if self._state is VoiceInputState.LISTENING:
            self._clock_timer = self.set_interval(1.0, self._tick_clock)
            self._wave_timer = self.set_interval(0.12, self._tick_wave)

    def _stop_timers(self) -> None:
        for attr in (
            "_clock_timer",
            "_wave_timer",
        ):
            timer = getattr(self, attr)
            if timer is not None:
                timer.stop()
                setattr(self, attr, None)

    def _tick_clock(self) -> None:
        if self._state is not VoiceInputState.LISTENING:
            return
        self._elapsed += 1
        self._time.update(_format_elapsed(self._elapsed))

    def _tick_wave(self) -> None:
        if self._state is not VoiceInputState.LISTENING:
            return
        self._wave_step += 1
        self._wave.update(_wave_frame(self._wave_step))


__all__ = [
    "DEFAULT_ERROR_MESSAGE",
    "VoiceInputState",
    "VoicePromptBox",
]