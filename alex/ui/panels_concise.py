"""简洁模式的单轮 step 卡：一行收起，展开后按顺序列出每一步的子卡。

结构三层：

1. ``ConciseSummary`` 自己收起成一行（步数 · 耗时 · 当前动作 · running）；
2. 展开后是 ``ConciseStep`` 子卡列表，按发生顺序排列，每张默认收起；
3. 点某一张子卡才展开它自己的内容（命令与输出、diff 行、工具结果）。

子卡不显示 error 汇总：失败只体现在它自己那一行上——一个 ✗ 加一句原因。
连续同类工具调用合并成一张批量卡（``Read ×36``），失败的调用永远单独成行。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static
from termui.widgets import SPINNER_FRAMES

from alex.core.formatting import format_duration
from alex.ui.activity import SHELL_TOOLS
from alex.ui.chat_blocks import shorten_target, split_tool_brief
from alex.ui.sources import format_bytes
from alex.ui.timing import ensure_interval, stop_timer

_ELAPSED = re.compile(r"^\d+(?:\.\d+)?s$")
_EXIT_LINE = re.compile(r"^exit\s+-?\d+$")
_FAILED_WORDS = frozenset({"done", "failed", "error", "success"})

# 单张子卡展开后的正文行数上限
_MAX_BODY_LINES = 14
# thinking 子卡最多留这么多行原文，够回看即可，不必塞满整段思考
_MAX_THINK_LINES = 40
# Changes 子卡最多记这么多条文件路径
_MAX_CHANGES_FILES = 60
# 只保留最近的这么多条，避免超长会话把控件数堆爆
_MAX_STEPS = 400

_KIND_THINK = "think"
_KIND_TOOL = "tool"
_KIND_CMD = "cmd"
_KIND_DIFF = "diff"
_KIND_SUMMARY = "summary"


def _parse_tool_text(name: str, text: str) -> tuple[str, list[str], float]:
    """``Read a/b.py:1-20 · 12 lines · 0.3s`` → (目标, 片段, 耗时)。"""
    raw = str(text or "").strip()
    parts = [part.strip() for part in raw.split(" · ") if part.strip()]
    seconds = 0.0
    if parts and _ELAPSED.match(parts[-1]):
        try:
            seconds = float(parts[-1][:-1])
        except ValueError:
            seconds = 0.0
        parts = parts[:-1]
    brief = split_tool_brief(raw)
    if brief is not None:
        _head, target, chips = brief
        return target, [chip for chip in chips if not _ELAPSED.match(chip)], seconds
    joined = " · ".join(parts)
    head, sep, rest = joined.partition(" ")
    target = rest if sep and head == name else joined
    target = target.strip()
    if target.lower() in _FAILED_WORDS:
        target = ""
    return target, [], seconds


def _tail_lines(text: str, limit: int = _MAX_BODY_LINES) -> list[str]:
    """取正文最后几行：报错和执行输出都是尾部信息量最大。"""
    lines = [line.rstrip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return []
    return lines[-limit:]


def _first_line(text: str) -> str:
    for line in str(text or "").splitlines():
        clean = line.strip()
        if clean:
            return clean[:96]
    return ""


@dataclass
class _Step:
    """一条 step 记录：一张子卡的全部状态。"""

    kind: str = _KIND_TOOL
    tool: str = "Tool"
    target: str = ""
    ok: bool = True
    seconds: float = 0.0
    state: str = "done"  # running / pending / allowed / denied / done / failed
    detail: list[str] = field(default_factory=list)
    count: int = 1
    children: list[str] = field(default_factory=list)
    call_id: str = ""
    segments: int = 0
    chars: int = 0
    widget: Any = None

    @property
    def expandable(self) -> bool:
        return bool(self.detail or self.children)

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "tool": self.tool,
            "target": self.target,
            "ok": self.ok,
            "seconds": self.seconds,
            "state": self.state,
            "detail": list(self.detail),
            "count": self.count,
            "children": list(self.children),
            "call_id": self.call_id,
            "segments": self.segments,
            "chars": self.chars,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> "_Step":
        return cls(
            kind=str(data.get("kind") or _KIND_TOOL),
            tool=str(data.get("tool") or "Tool"),
            target=str(data.get("target") or ""),
            ok=bool(data.get("ok", True)),
            seconds=float(data.get("seconds", 0.0) or 0.0),
            state=str(data.get("state") or "done"),
            detail=[str(item) for item in data.get("detail") or []],
            count=int(data.get("count", 1) or 1),
            children=[str(item) for item in data.get("children") or []],
            call_id=str(data.get("call_id") or ""),
            segments=int(data.get("segments", 0) or 0),
            chars=int(data.get("chars", 0) or 0),
        )


class ConciseStep(Vertical):
    """step 卡里的一张子卡：收成一行，点开看自己的内容。"""

    can_focus = True

    BINDINGS = [
        Binding("enter", "toggle", "Expand/collapse", show=False),
        Binding("space", "toggle", "Expand/collapse", show=False),
        Binding("escape", "collapse", "Collapse", show=False),
        Binding("up", "focus_prev", "Previous", show=False),
        Binding("down", "focus_next", "Next", show=False),
    ]

    DEFAULT_CSS = """
    ConciseStep {
        height: auto;
        margin: 0;
        padding: 0 1 0 0;
        background: transparent;
        border-left: solid $secondary;
    }
    ConciseStep.kind-think { border-left: solid $secondary 45%; }
    ConciseStep.kind-tool { border-left: solid $secondary; }
    ConciseStep.kind-cmd { border-left: solid $accent; }
    ConciseStep.kind-diff { border-left: solid $success; }
    ConciseStep.kind-summary { border-left: solid $success 55%; }
    ConciseStep:hover { border-left: solid $primary; }
    ConciseStep:focus { border-left: solid $primary; }
    ConciseStep .cs-head {
        height: 1;
        width: 1fr;
    }
    ConciseStep .cs-seq {
        width: 3;
        height: 1;
        color: $text-muted;
        text-align: right;
    }
    ConciseStep .cs-kind {
        width: auto;
        height: 1;
        padding: 0 1;
    }
    ConciseStep .cs-target {
        width: 1fr;
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    ConciseStep .cs-meta {
        width: auto;
        height: 1;
        padding: 0 0 0 1;
        color: $text-muted;
    }
    ConciseStep .cs-body {
        height: auto;
        display: none;
        padding: 0 0 1 4;
        color: $foreground;
    }
    ConciseStep.-open .cs-body { display: block; }
    ConciseStep.-failed { border-left: solid $error; }
    """

    def __init__(self, step: _Step, seq: int, theme, owner, **kwargs) -> None:
        super().__init__(classes=f"concise-step kind-{step.kind}", **kwargs)
        self._step = step
        self._seq = seq
        self._theme = theme
        self._owner = owner
        self._open = False
        self._seq_view = Static("", classes="cs-seq")
        self._kind_view = Static("", classes="cs-kind")
        self._target_view = Static("", classes="cs-target")
        self._meta_view = Static("", classes="cs-meta")
        self._head = Horizontal(
            self._seq_view,
            self._kind_view,
            self._target_view,
            self._meta_view,
            classes="cs-head",
        )
        self._body = Static("", classes="cs-body")

    def compose(self) -> ComposeResult:
        yield self._head
        yield self._body

    def on_mount(self) -> None:
        self.sync()

    # ------------------------------------------------------------ 渲染
    def sync(self) -> None:
        theme = self._theme
        step = self._step
        self._seq_view.update(str(self._seq) if self._seq else "")
        kind = Text()
        kind.append("▾ " if self._open else "▸ ", style=theme.secondary)
        kind.append(self._kind_label(), style=f"bold {self._kind_color()}")
        if step.state == "running":
            frame = self._owner.spinner_frame()
            kind.append(f" {frame}", style=f"bold {theme.secondary}")
        self._kind_view.update(kind)
        self._target_view.update(self._target_text())
        self._meta_view.update(self._meta_text())
        body = self._body_text()
        self._body.display = bool(body.plain) and self._open
        if body.plain:
            self._body.update(body)
        self.set_class(self._open, "-open")
        self.set_class(not step.ok, "-failed")

    def _kind_color(self) -> str:
        theme = self._theme
        if self._step.kind == _KIND_CMD:
            return theme.accent
        if self._step.kind in {_KIND_DIFF, _KIND_SUMMARY}:
            return theme.success
        if self._step.state == "running" or self._step.state == "pending":
            return theme.primary
        return theme.foreground

    def _kind_label(self) -> str:
        step = self._step
        if step.kind == _KIND_THINK:
            return "Thinking"
        if step.kind == _KIND_SUMMARY:
            return "Changes"
        label = step.tool or "Tool"
        if step.count > 1:
            return f"{label} ×{step.count}"
        return label

    def _target_text(self) -> Text:
        theme = self._theme
        step = self._step
        text = Text()
        if not step.ok:
            text.append("✗ ", style=f"bold {theme.error}")
        if step.kind == _KIND_THINK:
            segments = f"{step.segments} segment{'s' if step.segments != 1 else ''}"
            text.append(
                f"{segments} · {step.chars:,} chars", style=theme.secondary
            )
            return text
        target = step.target or (
            "waiting for approval" if step.state == "pending" else ""
        )
        if not target and step.detail:
            # 失败时没有解析出目标，就借正文第一句当原因，别只剩一个孤零零的 ✗；
            # 只有 exit N 的输出说明没有更多信息，交给右侧元信息去说
            for line in step.detail:
                if _EXIT_LINE.match(line) or line.endswith("lines of output"):
                    continue
                target = line
                break
        if target:
            text.append(shorten_target(target), style=theme.foreground)
        return text

    def _meta_text(self) -> Text:
        theme = self._theme
        step = self._step
        bits: list[str] = []
        if step.kind == _KIND_CMD:
            if step.state == "running":
                bits.append("running")
            elif step.state == "pending":
                bits.append("awaiting approval")
            elif step.state == "denied":
                bits.append("denied")
        if step.seconds:
            bits.append(f"{step.seconds:.1f}s")
        if step.kind == _KIND_CMD and step.state in {"done", "failed"}:
            bits.append(f"exit {self._exit_code()}")
        text = Text()
        for index, bit in enumerate(bits):
            if index:
                text.append(" · ", style=theme.secondary)
            error = step.kind == _KIND_CMD and bit.startswith("exit ") and not step.ok
            text.append(bit, style=theme.error if error else theme.secondary)
        return text

    def _exit_code(self) -> int:
        for line in reversed(self._step.detail):
            if line.startswith("exit "):
                try:
                    return int(line[5:].strip())
                except ValueError:
                    break
        return 0 if self._step.ok else 1

    def _body_text(self) -> Text:
        step = self._step
        theme = self._theme
        text = Text()
        lines = step.detail[:_MAX_BODY_LINES]
        if step.count > 1 and step.children:
            lines = list(step.children) + lines
        for index, line in enumerate(lines):
            if index:
                text.append("\n")
            if step.kind == _KIND_THINK:
                # 思考原文按正文色弱化显示，不套用 diff / exit 的高亮规则
                text.append(line, style=theme.secondary)
            elif line.startswith("+") or line.startswith("+++"):
                text.append(line, style=theme.success)
            elif line.startswith("-") and not line.startswith("---"):
                text.append(line, style=theme.error)
            elif line.startswith("@@"):
                text.append(line, style=theme.secondary)
            elif line.startswith("$ "):
                text.append(line, style=f"bold {theme.foreground}")
            elif line.startswith("exit "):
                text.append(line, style=theme.error if not step.ok else theme.secondary)
            else:
                text.append(line, style=theme.foreground)
        hidden = len(step.detail) - _MAX_BODY_LINES
        if hidden > 0:
            if text.plain:
                text.append("\n")
            text.append(f"… {hidden} more lines", style=theme.secondary)
        return text

    # ------------------------------------------------------------ 交互
    def action_toggle(self) -> None:
        if not self._step.expandable:
            return
        if self._open:
            self.collapse()
            return
        self._owner.expand_only(self)
        self.focus()

    def action_collapse(self) -> None:
        self.collapse()

    def action_focus_prev(self) -> None:
        self.screen.focus_previous()

    def action_focus_next(self) -> None:
        self.screen.focus_next()

    def expand(self) -> None:
        self._open = True
        self.sync()

    def collapse(self) -> None:
        if not self._open:
            return
        self._open = False
        self.sync()

    @property
    def opened(self) -> bool:
        return self._open

    def on_click(self, event) -> None:
        event.stop()
        self.focus()
        self.action_toggle()


class ConciseSummary(Vertical):
    """简洁模式的一轮 step 卡：收起一行，展开是子卡列表。"""

    can_focus = True

    BINDINGS = [
        Binding("enter", "toggle_body", "Expand/collapse", show=False),
        Binding("space", "toggle_body", "Expand/collapse", show=False),
    ]

    DEFAULT_CSS = """
    ConciseSummary {
        height: auto;
        margin: 1 0 0 0;
        padding: 0 1;
        background: transparent;
        border: round $primary 22%;
    }
    ConciseSummary:focus { border: round $primary 45%; }
    ConciseSummary .concise-head {
        height: 1;
        width: 1fr;
    }
    ConciseSummary .concise-title {
        width: auto;
        height: 1;
        text-style: bold;
        padding: 0;
    }
    ConciseSummary .concise-meta {
        width: 1fr;
        height: 1;
        padding: 0 1;
        color: $text-muted;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    ConciseSummary .concise-state {
        width: auto;
        height: 1;
        text-style: bold;
    }
    ConciseSummary .concise-steps {
        height: auto;
        max-height: 12;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        padding: 0 0 1 0;
    }
    """

    _BRAILLE = SPINNER_FRAMES

    @property
    def state(self) -> str:
        return self._state

    def __init__(self, theme, **kwargs) -> None:
        super().__init__(**kwargs)
        self._theme = theme
        self._state = "running"
        self._steps_count = 0
        self._seconds = 0.0
        self._activity = ""
        self._records: list[_Step] = []
        self._summary: _Step | None = None
        self._started = time.monotonic()
        self._collapsed = True
        self._timer = None
        self.exchange_id: int | None = None
        self._title = Static("", classes="concise-title")
        self._meta = Static("", classes="concise-meta")
        self._state_label = Static("running", classes="concise-state")
        self._head = Horizontal(
            self._title,
            self._meta,
            self._state_label,
            classes="concise-head",
        )
        self._steps_box = Vertical(classes="concise-steps")
        self._refresh()

    def compose(self) -> ComposeResult:
        yield self._head
        yield self._steps_box

    def on_mount(self) -> None:
        self._mount_missing()
        self._sync_timer()
        self._refresh()

    def on_unmount(self) -> None:
        self._stop_timer()

    # ------------------------------------------------------------ 快照
    def snapshot_state(self) -> dict[str, Any]:
        """保存尚未落进 history 的进行中摘要，供主题切换/设置返回后重建。"""
        return {
            "exchange_id": self.exchange_id,
            "state": self._state,
            "steps": self._steps_count,
            "seconds": self._seconds,
            "activity": self._activity,
            "started": self._started,
            "collapsed": self._collapsed,
            "records": [item.payload() for item in self._records],
            "summary": self._summary.payload() if self._summary else None,
        }

    def restore_state(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        self.exchange_id = data.get("exchange_id")
        self._state = str(data.get("state") or "running")
        self._steps_count = int(data.get("steps", 0) or 0)
        self._seconds = float(data.get("seconds", 0.0) or 0.0)
        self._activity = str(data.get("activity") or "")
        self._started = float(data.get("started", time.monotonic()) or time.monotonic())
        self._collapsed = bool(data.get("collapsed", True))
        self._records = [
            _Step.from_payload(item)
            for item in data.get("records") or []
            if isinstance(item, dict)
        ]
        summary = data.get("summary")
        self._summary = _Step.from_payload(summary) if isinstance(summary, dict) else None
        if self.is_mounted:
            self._mount_missing()
        self._refresh()

    # ------------------------------------------------------------ 数据更新
    def step(self, activity: str = "") -> None:
        """记一步。``calling X`` 会先立一张运行中的工具行，等结果回填。"""
        self._steps_count += 1
        if activity:
            self._activity = activity
            tool = activity[len("calling ") :].strip() if activity.startswith("calling ") else ""
            if tool:
                self._append(
                    _Step(
                        kind=_KIND_TOOL,
                        tool=tool,
                        state="running",
                    )
                )
        self._refresh()

    def set_activity(self, activity: str) -> None:
        self._activity = activity
        self._refresh()

    def add_thinking(
        self, chars: int, *, count_step: bool = False, text: str = ""
    ) -> None:
        chars = max(0, int(chars))
        if count_step:
            self._steps_count += 1
        body = _tail_lines(text, limit=_MAX_THINK_LINES)
        last = self._records[-1] if self._records else None
        if last is not None and last.kind == _KIND_THINK:
            last.segments += 1
            last.chars += chars
            if body:
                last.detail = (last.detail + body)[-_MAX_THINK_LINES:]
            self._touch(last)
        else:
            self._append(
                _Step(
                    kind=_KIND_THINK,
                    tool="Thinking",
                    segments=1,
                    chars=chars,
                    detail=body,
                )
            )
        self._refresh()

    def add_tool(
        self,
        name: str,
        ok: bool,
        text: str,
        *,
        call_id: str = "",
        detail: str = "",
        target: str = "",
    ) -> None:
        """工具完成：回填运行中的同一张卡，连续同类合并成批量卡。"""
        name = (name or "Tool").strip() or "Tool"
        parsed_target, chips, seconds = _parse_tool_text(name, text)
        if name in SHELL_TOOLS:
            self.start_shell(name, call_id)
            self.finish_shell(
                name,
                ok,
                seconds,
                call_id=call_id,
                command=target,
                stdout=detail,
            )
            return
        record = self._match_running(name, call_id)
        created = record is None
        if record is None:
            record = _Step(kind=_KIND_TOOL, tool=name)
        record.ok = bool(ok)
        record.state = "done" if ok else "failed"
        record.seconds = seconds or record.seconds
        record.target = target or parsed_target or record.target
        if chips and record.target:
            record.target = f"{record.target} · {' · '.join(chips[:2])}"
        if detail:
            record.detail = _tail_lines(detail)
        elif text and not record.detail:
            record.detail = [text]
        record.call_id = call_id or record.call_id
        if created and self._merge_into_previous(record):
            self._refresh()
            return
        if created:
            self._append(record)
        self._touch(record)
        self._refresh()

    def add_diff(
        self, path: str, additions: int, deletions: int, files: int = 1
    ) -> None:
        name = Path(path).name or path or "(unknown)"
        target = f"{name}  +{int(additions)} −{int(deletions)}"
        extra = f"  +{int(files) - 1} more" if files > 1 else ""
        self._append(
            _Step(
                kind=_KIND_DIFF,
                tool="Diff",
                target=target + extra,
                ok=True,
                state="done",
            )
        )
        self._activity = f"editing {name}"
        self._refresh()

    def finish(self, duration: float) -> None:
        for record in self._records:
            if record.state in {"running", "pending"}:
                record.state = "done" if record.ok else "failed"
                self._touch(record)
        self._state = "done"
        self._seconds = max(0.0, float(duration))
        self._stop_timer()
        self._refresh()

    def set_changes(
        self,
        files: int,
        additions: int,
        deletions: int,
        paths: list[str] | None = None,
    ) -> None:
        """整轮改动汇总：固定排在子卡列表最后一张，展开能看到改了哪些文件。"""
        summary = _Step(
            kind=_KIND_SUMMARY,
            tool="Changes",
            target=(
                f"{int(files)} file{'s' if int(files) != 1 else ''} · "
                f"+{int(additions)} −{int(deletions)}"
            ),
            ok=True,
            state="done",
            detail=[
                shorten_target(str(path), 72)
                for path in list(paths or [])[:_MAX_CHANGES_FILES]
            ],
        )
        self._summary = summary
        if self.is_mounted:
            self._mount_summary()
        self._refresh()

    def set_rules(self, count: int, size: int) -> None:
        """规则数不进卡片（会话级信息），保留接口给调用方。"""

    def add_skill(self, name: str, size: int, seconds: float = 0.0) -> None:
        """Skill 读取并进工具卡：名字 + 大小，不再单独一行。"""
        name = (name or "").strip()
        if not name:
            return
        record = self._match_running("Skill", "")
        if record is None:
            record = _Step(kind=_KIND_TOOL, tool="Skill")
            self._append(record)
        record.ok = True
        record.state = "done"
        record.seconds = max(0.0, float(seconds))
        record.target = f"{name} · {format_bytes(size)}" if size else name
        self._touch(record)
        self._refresh()

    def fail(self, error: str = "") -> None:
        self._state = "failed"
        if error:
            record = self._match_running("", "")
            if record is None:
                record = _Step(kind=_KIND_TOOL, tool="Run")
                self._append(record)
            record.ok = False
            record.state = "failed"
            record.target = record.target or _first_line(error)
            record.detail = _tail_lines(error)
            self._touch(record)
        self._stop_timer()
        self._refresh()

    # ------------------------------------------------------------ shell 状态
    def start_shell(self, name: str, call_id: str = "") -> None:
        """shell 调用开始：把运行中的工具行换成 Cmd 卡。"""
        name = (name or "Cmd").strip() or "Cmd"
        if call_id and any(item.call_id == call_id for item in self._records):
            return
        record = self._match_running(name, "")
        if record is None:
            record = _Step(kind=_KIND_CMD, tool=name)
            self._append(record)
        record.kind = _KIND_CMD
        record.state = "running"
        record.call_id = call_id
        self._touch(record)
        self._refresh()

    def ensure_shell(self, name: str, command: str = "") -> None:
        name = (name or "Cmd").strip() or "Cmd"
        record = self._find_shell(name, states=("running", "pending"))
        if record is None:
            self.start_shell(name)
            record = self._find_shell(name, states=("running", "pending"))
        if record is not None and command:
            self._set_command(record, command)
            self._touch(record)

    def set_shell_command(self, name: str, command: str, call_id: str = "") -> None:
        record = self._find_shell(name, call_id=call_id)
        if record is None:
            return
        self._set_command(record, command)
        self._touch(record)

    def wait_shell(self, name: str = "") -> None:
        record = self._find_shell(name, states=("running",))
        if record is not None:
            record.state = "pending"
            self._touch(record)
            self._refresh()

    def allow_shell(self, name: str = "") -> None:
        record = self._find_shell(name, states=("pending", "running"))
        if record is not None:
            record.state = "running"
            self._touch(record)
            self._refresh()

    def deny_shell(self, name: str = "") -> None:
        record = self._find_shell(name, states=("running", "pending"))
        if record is not None:
            record.state = "denied"
            record.ok = False
            self._touch(record)
            self._refresh()

    def finish_shell(
        self,
        name: str,
        ok: bool,
        elapsed: float,
        *,
        lines: int = 0,
        exit_code: int | None = None,
        call_id: str = "",
        command: str = "",
        stdout: str = "",
    ) -> None:
        record = self._find_shell(
            name, call_id=call_id, states=("running", "pending", "allowed")
        )
        if record is None:
            self.start_shell(name, call_id)
            record = self._records[-1] if self._records else None
        if record is None or record.state == "denied":
            return
        if command:
            self._set_command(record, command)
        record.state = "done" if ok else "failed"
        record.ok = bool(ok)
        record.seconds = max(0.0, float(elapsed or 0.0))
        if exit_code is None:
            exit_code = 0 if ok else 1
        body: list[str] = []
        if record.target and record.target.startswith("$ "):
            body.append(record.target)
        if stdout:
            body.extend(_tail_lines(stdout, limit=_MAX_BODY_LINES - 1))
        body.append(f"exit {int(exit_code)}")
        if lines and not stdout:
            body.insert(0, f"{int(lines)} lines of output")
        record.detail = body
        self._touch(record)
        self._refresh()

    def add_shell_record(self, data: dict) -> None:
        """从 history 的 shell_card 记录恢复 Cmd 卡。"""
        if not isinstance(data, dict):
            return
        tool = str(data.get("tool") or "Cmd")
        state = str(data.get("state") or "done")
        command = str(data.get("command") or "")
        record = self._match_running(tool, "")
        if record is None:
            record = _Step(kind=_KIND_CMD, tool=tool)
            self._append(record)
        record.kind = _KIND_CMD
        record.state = state if state in {"pending", "allowed", "denied", "failed"} else "done"
        record.ok = state not in {"denied", "failed"}
        record.seconds = float(data.get("elapsed", 0.0) or 0.0)
        if command:
            self._set_command(record, command)
        lines = int(data.get("line_count", 0) or 0)
        exit_code = data.get("exit_code")
        detail: list[str] = []
        if record.target.startswith("$ "):
            detail.append(record.target)
        if lines:
            detail.append(f"{lines} lines of output")
        if exit_code is not None:
            detail.append(f"exit {int(exit_code)}")
        if detail:
            record.detail = detail
        self._touch(record)

    # ------------------------------------------------------------ 内部
    @staticmethod
    def _set_command(record: _Step, command: str) -> None:
        command = " ".join(str(command or "").split())
        if not command:
            return
        record.target = f"$ {shorten_target(command, 96)}"

    def _find_shell(
        self,
        name: str = "",
        *,
        call_id: str = "",
        states: tuple[str, ...] | None = None,
    ) -> _Step | None:
        for record in reversed(self._records):
            if record.kind != _KIND_CMD:
                continue
            if call_id and record.call_id != call_id:
                continue
            if name and record.tool != name:
                continue
            if states is not None and record.state not in states:
                continue
            return record
        return None

    def _match_running(self, name: str, call_id: str) -> _Step | None:
        """找可以回填的那张卡：优先同 call_id，其次同名的运行中卡。"""
        for record in reversed(self._records):
            if call_id and record.call_id == call_id:
                return record
        for record in reversed(self._records):
            if record.state not in {"running", "pending"}:
                continue
            if name and record.tool != name:
                continue
            if record.kind in {_KIND_DIFF, _KIND_SUMMARY, _KIND_THINK}:
                continue
            return record
        return None

    def _merge_into_previous(self, record: _Step) -> bool:
        """连续同类且都成功的工具调用合并成一张批量卡。"""
        if record.kind != _KIND_TOOL or not record.ok:
            return False
        if not self._records:
            return False
        previous = self._records[-1]
        if previous.kind != _KIND_TOOL or previous.tool != record.tool:
            return False
        if not previous.ok:
            return False
        previous.count += 1
        previous.seconds += record.seconds
        # 合并后行首是 Read ×36，目标只留路径，去掉行数之类的片段
        previous.target = previous.target.split(" · ")[0]
        if record.target:
            previous.children.append(record.target)
        previous.detail = []
        self._touch(previous)
        self._resync_seqs()
        return True

    def _append(self, record: _Step) -> None:
        self._records.append(record)
        if len(self._records) > _MAX_STEPS:
            dropped = self._records.pop(0)
            self._drop_widget(dropped)
        if self.is_mounted:
            self._mount_record(record)

    def _touch(self, record: _Step) -> None:
        widget = record.widget
        if widget is not None:
            widget.sync()
        elif self.is_mounted:
            self._mount_record(record)

    def _mount_record(self, record: _Step) -> None:
        if record.widget is not None:
            return
        seq = self._records.index(record) + 1 if record in self._records else 0
        widget = ConciseStep(record, seq, self._theme, self)
        record.widget = widget
        before = self._summary.widget if self._summary is not None else None
        try:
            if before is not None and before.parent is self._steps_box:
                self._steps_box.mount(widget, before=before)
            else:
                self._steps_box.mount(widget)
        except Exception:
            record.widget = None

    def _mount_summary(self) -> None:
        summary = self._summary
        if summary is None:
            return
        if summary.widget is not None and summary.widget.parent is not None:
            summary.widget.sync()
            return
        widget = ConciseStep(summary, 0, self._theme, self)
        summary.widget = widget
        try:
            self._steps_box.mount(widget)
        except Exception:
            summary.widget = None

    def _mount_missing(self) -> None:
        for record in self._records:
            if record.widget is None:
                self._mount_record(record)
        if self._summary is not None:
            self._mount_summary()
        self._resync_seqs()

    def _drop_widget(self, record: _Step) -> None:
        widget, record.widget = record.widget, None
        if widget is not None:
            try:
                widget.remove()
            except Exception:
                pass

    def _resync_seqs(self) -> None:
        for index, record in enumerate(self._records, start=1):
            widget = record.widget
            if widget is not None:
                widget._seq = index
                widget._seq_view.update(str(index))

    def expand_only(self, keep: ConciseStep) -> None:
        """一次只展开一张：展开新的，收起其它。"""
        for record in self._records:
            widget = record.widget
            if widget is None or widget is keep:
                continue
            widget.collapse()
        if self._summary is not None and self._summary.widget is not None:
            if self._summary.widget is not keep:
                self._summary.widget.collapse()
        keep.expand()

    def spinner_frame(self) -> str:
        return self._BRAILLE[int(self._elapsed() * 10) % len(self._BRAILLE)]

    # ------------------------------------------------------------ 渲染
    def _sync_timer(self) -> None:
        if self._state == "running":
            self._timer = ensure_interval(self, self._timer, self._tick)

    def _stop_timer(self) -> None:
        self._timer = stop_timer(self._timer)

    def _elapsed(self) -> float:
        if self._state != "running":
            return self._seconds
        return max(0.0, time.monotonic() - self._started)

    def _tick(self) -> None:
        if self._state != "running":
            self._stop_timer()
            return
        self._refresh()

    def action_toggle_body(self) -> None:
        if not self._records and self._summary is None:
            return
        self._collapsed = not self._collapsed
        self._refresh()

    def on_click(self, event) -> None:
        event.stop()
        self.focus()
        self.action_toggle_body()

    def _refresh(self) -> None:
        theme = self._theme
        elapsed = self._elapsed()
        running = self._state == "running"

        title = Text()
        if running:
            frame = self._BRAILLE[int(elapsed * 10) % len(self._BRAILLE)]
            title.append(f"{frame} ", style=f"bold {theme.primary}")
        title.append(
            f"{self._steps_count} step{'s' if self._steps_count != 1 else ''} ",
            style=f"bold {theme.primary}",
        )
        has_steps = bool(self._records) or self._summary is not None
        marker = ("▾ " if not self._collapsed else "▸ ") if has_steps else ""
        self._title.update(Text.assemble(marker, title))

        bits: list[str] = [format_duration(elapsed)]
        if running and self._activity:
            bits.append(self._activity)
        self._meta.update(Text(" · ".join(bits), style=theme.secondary))

        self._state_label.display = running
        if running:
            self._state_label.update(Text("running", style=f"bold {theme.accent}"))

        self._steps_box.display = has_steps and not self._collapsed
        self.set_class(running, "-running")