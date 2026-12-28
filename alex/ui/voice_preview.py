"""语音输入前端组件的独立预览（Ember 主题 + 真实 PromptInput）。

只用于查看和验证 ``VoicePromptBox`` 在 AlexCode 输入框上的五个界面状态，
不接入真实录音 / 转写后端。运行::

    python -m alex.ui.voice_preview

快捷键：F8 开始 / 停止并转写 / 取消转写 / 重试，F9 模拟失败，Esc 取消。
"""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

from alex.ui.themes import THEMES
from alex.ui.voice_prompt import VoiceInputState, VoicePromptBox
from alex.ui.widgets import PromptInput


DRAFT = "帮我看下 "
MOCK_TRANSCRIPT = (
    "reply.py 里为什么重试次数会翻倍，改完跑一下相关测试"
)
MOCK_ERROR = "No speech detected. Check your microphone or try again."


class VoicePromptPreviewApp(App):
    """AlexCode 风格的最小宿主页面：真实 PromptInput + 内嵌语音状态。"""

    TITLE = "AlexCode Voice Prompt · Frontend Preview"
    SUB_TITLE = "UI only · mock backend"

    CSS = """
    Screen {
        background: $background;
        color: $foreground;
    }
    #shell { height: 1fr; }

    #topbar { height: 1; background: $surface; }
    #topbar .tab {
        width: auto;
        height: 1;
        padding: 0 2;
        color: $text-muted;
    }
    #topbar .tab.-active {
        background: $primary;
        color: $background;
        text-style: bold;
    }

    #meta-row {
        height: 3;
        border: round $primary 30%;
        padding: 0 1;
        align-vertical: middle;
        margin: 0 0 1 0;
    }
    #meta-row .meta {
        width: auto;
        height: 1;
        color: $text-muted;
    }

    #chat {
        height: 1fr;
        border: round $primary 30%;
        padding: 1 2;
        scrollbar-size-vertical: 1;
    }
    #chat-inner { height: auto; }
    .role { margin-top: 1; text-style: bold; }
    .role.user { color: $accent; }
    .role.assistant { color: $primary; }
    .msg { height: auto; color: $foreground; }
    .tool {
        height: 1;
        color: $text-muted;
        text-wrap: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    #bottom {
        height: auto;
        margin-top: 1;
        background: $background;
    }
    #bottom-toolbar {
        height: 1;
        align-vertical: middle;
    }
    #toolbar-spacer { width: 1fr; height: 1; }
    #jump {
        width: auto;
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    #prompt { background: $background; }
    #prompt .text-area--placeholder { color: $text-muted; }

    #statusbar {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    #statusbar .left {
        width: 1fr;
        height: 1;
        text-wrap: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    #statusbar .right { width: auto; height: 1; color: $accent; }
    """

    BINDINGS = [
        Binding("f8", "voice_toggle", "Voice", show=False, priority=True),
        Binding(
            "f9", "voice_demo_error", "Demo error", show=False, priority=True
        ),
        Binding(
            "escape", "voice_escape", "Cancel voice", show=False, priority=True
        ),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._mock_timer = None
        self._prompt = PromptInput(id="prompt", placeholder="Ask anything…")
        self._box = VoicePromptBox(self._prompt, id="prompt-box")

    def compose(self) -> ComposeResult:
        with Vertical(id="shell"):
            with Horizontal(id="topbar"):
                yield Static("1 PD_AI_Sales_Co…", classes="tab")
                yield Static("2 AlexCode-main", classes="tab -active")
                yield Static("3 tn5250-mcp", classes="tab")
                yield Static("4 alex-host-stud…", classes="tab")
            with Horizontal(id="meta-row"):
                yield Static("gpt-6.1-sol", classes="meta")
                yield Static(" · high", classes="meta")
                yield Static(" · bypass", classes="meta")
                yield Static(" · sub balanced", classes="meta")
                yield Static(
                    " · Context 48.2k/200k (24%)", classes="meta"
                )

            with VerticalScroll(id="chat"):
                with Vertical(id="chat-inner"):
                    yield Static("You", classes="role user")
                    yield Static(
                        "reply.py 的重试逻辑有点奇怪，帮我看看为什么重试次数会翻倍。",
                        classes="msg",
                    )
                    yield Static("Alex", classes="role assistant")
                    yield Static(
                        "我先看一下 reply.py 里重试和流式响应的处理，再对照 retry.py 的策略。",
                        classes="msg",
                    )
                    yield Static(
                        "✓  Read   alex/session/reply.py  · 198 lines · 0.2s",
                        classes="tool",
                    )
                    yield Static(
                        "✓  Read   alex/core/retry.py  · 164 lines · 0.2s",
                        classes="tool",
                    )
                    yield Static(
                        "✓  Grep   /max_retries|retry/  · alex/ · 3 matches · 0.1s",
                        classes="tool",
                    )
                    yield Static("Alex", classes="role assistant")
                    yield Static(
                        "定位到了：reply.py 在流式请求失败后复用同一个 RetryingModel，"
                        "内层已经退避了一次，外层又按轮次重试，所以次数叠乘。"
                        "建议只保留一层重试，并让重试等待前把半截正文留在上下文里。",
                        classes="msg",
                    )

            with Vertical(id="bottom"):
                with Horizontal(id="bottom-toolbar"):
                    yield Static("", id="toolbar-spacer")
                    yield Static("Jump to latest", id="jump")
                yield self._box

            with Horizontal(id="statusbar"):
                yield Static(
                    "Workspace: C:\\Users\\E150049\\PycharmProjects\\AlexCode-main"
                    " · Ember",
                    classes="left",
                )
                yield Static(
                    "F8 voice · F9 error · Esc cancel · mock",
                    classes="right",
                )

    def on_mount(self) -> None:
        self.register_theme(THEMES["ember"].to_textual_theme())
        self.theme = "ember"
        self._prompt.value = DRAFT
        self._prompt.focus()
        self._prompt.move_cursor((0, len(DRAFT)))

    def on_unmount(self) -> None:
        self._stop_mock_timer()

    # ------------------------------------------------------------ 宿主接线
    def on_voice_prompt_box_pressed(
        self, event: VoicePromptBox.Pressed
    ) -> None:
        if event.state is VoiceInputState.LISTENING:
            self._stop_and_transcribe()
        elif event.state is VoiceInputState.TRANSCRIBING:
            self._cancel_voice()
        else:
            self._start_listening()

    def action_voice_toggle(self) -> None:
        state = self._box.state
        if state is VoiceInputState.LISTENING:
            self._stop_and_transcribe()
        elif state is VoiceInputState.TRANSCRIBING:
            self._cancel_voice()
        else:
            self._start_listening()

    def action_voice_escape(self) -> None:
        if self._box.state in {
            VoiceInputState.LISTENING,
            VoiceInputState.TRANSCRIBING,
            VoiceInputState.ERROR,
        }:
            self._cancel_voice()

    def action_voice_demo_error(self) -> None:
        if self._box.state is VoiceInputState.ERROR:
            self._start_listening()
            return
        self._stop_mock_timer()
        self._box.show_error(MOCK_ERROR)

    # ------------------------------------------------------------ mock 后端
    def _start_listening(self) -> None:
        self._stop_mock_timer()
        self._box.start_listening()

    def _stop_and_transcribe(self) -> None:
        self._stop_mock_timer()
        self._box.start_transcribing()
        self._mock_timer = self.set_timer(1.35, self._finish_mock_transcript)

    def _finish_mock_transcript(self) -> None:
        self._mock_timer = None
        self._box.finish_insert(MOCK_TRANSCRIPT)

    def _cancel_voice(self) -> None:
        self._stop_mock_timer()
        self._box.cancel()

    def _stop_mock_timer(self) -> None:
        if self._mock_timer is not None:
            self._mock_timer.stop()
            self._mock_timer = None


if __name__ == "__main__":
    VoicePromptPreviewApp().run()