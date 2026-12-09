"""Edit / Write 的读取状态校验：把「必须先读取」拆成能看懂的原因。

agentscope 内置的 Edit / Write 只看 ``tool_context.get_cache(path, mtime)``
是不是 ``None``，于是三种完全不同的情况被压成同一句话
``To edit a file, you must first read it using the Read tool.``：

1. 这个会话里从没读过；
2. 读过，但文件在那之后被改过（缓存按 mtime 失效）；
3. 读过，但这次路径写法不同（大小写、正反斜杠、相对路径），缓存按原始
   字符串比对，于是对不上。

这里在工具外面套一层中间件，保留「读后再改」的保护，同时把判定讲清楚：

- 路径先规范化（expanduser + abspath + normcase），写法不同不再误判；
- 用 mtime 判断文件是否在读过之后被改过，改过就明说「已变化」并给时间；
- 另存一份不受 LRU 淘汰影响的台账，缓存被挤掉但文件没变时自动补回；
- 其余才是真的没读过，报错带上实际核对的路径。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncGenerator

from agentscope.tool import ToolChunk
from agentscope.tool._base import ToolMiddlewareBase
from agentscope.tool._builtin._backend import BackendBase
from agentscope.tool._builtin._edit import Edit
from agentscope.tool._builtin._write import Write

from alex.core.tool_chunks import error_chunk

READ_TOOLS = {"Read"}
GATED_TOOLS = {"Edit", "Write"}


def canonical_path(path: str) -> str:
    """把同名文件的不同写法收敛成同一个键（Windows 大小写不敏感）。"""
    expanded = os.path.expanduser(str(path))
    return os.path.normcase(os.path.abspath(expanded))


def _clock(mtime: float | None) -> str:
    """把 mtime 换成便于对照的本地时间。"""
    if mtime is None:
        return "unknown"
    try:
        return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return f"{mtime:.3f}"


@dataclass(frozen=True)
class Fingerprint:
    """一次读取留下的指纹：哪个写法、什么时间。"""

    file_path: str
    mtime: float
    recorded_at: float


class ReadStateLedger:
    """不受缓存淘汰影响的读取台账（只存指纹，不存文件内容）。"""

    def __init__(self) -> None:
        self._entries: dict[str, Fingerprint] = {}

    def record(self, file_path: str, mtime: float) -> None:
        key = canonical_path(file_path)
        self._entries[key] = Fingerprint(
            file_path=file_path,
            mtime=mtime,
            recorded_at=datetime.now().timestamp(),
        )

    def lookup(self, file_path: str) -> Fingerprint | None:
        return self._entries.get(canonical_path(file_path))

    def forget(self, file_path: str) -> None:
        self._entries.pop(canonical_path(file_path), None)

    def clear(self) -> None:
        self._entries.clear()


@dataclass
class _Verdict:
    """中间件的裁决：拦下，还是放行（放行时带一句说明）。"""

    blocked: bool = False
    message: str = ""
    note: str = ""


class ReadStateGuard(ToolMiddlewareBase):
    """给 Read / Write / Edit 记账，并给出可执行的失败原因。"""

    def __init__(self, ledger: ReadStateLedger | None = None) -> None:
        self.ledger = ledger or ReadStateLedger()

    async def on_tool_call(
        self,
        tool: Any,
        input_kwargs: dict[str, Any],
        next_handler,
    ) -> AsyncGenerator[ToolChunk, None]:
        name = getattr(tool, "name", "")
        state = input_kwargs.get("_agent_state")
        file_path = input_kwargs.get("file_path")
        note = ""

        if state is not None and file_path and name in GATED_TOOLS:
            verdict = await self._inspect(tool, state, str(file_path))
            if verdict.blocked:
                yield error_chunk(verdict.message)
                return
            note = verdict.note

        chunks: list[ToolChunk] = []
        async for chunk in next_handler(**input_kwargs):
            chunks.append(chunk)

        if state is not None and name in (READ_TOOLS | GATED_TOOLS):
            self._harvest(state)

        if chunks:
            if note:
                chunks[-1] = _prepend_note(chunks[-1], note)
            for chunk in chunks:
                yield chunk

    def _harvest(self, state: Any) -> None:
        """把工具自己写进缓存的条目抄进台账，作为缓存被淘汰后的凭据。"""
        for entry in getattr(state.tool_context, "read_file_cache", []):
            self.ledger.record(entry.file_path, entry.updated_at)

    async def _inspect(
        self,
        tool: Any,
        state: Any,
        file_path: str,
    ) -> _Verdict:
        backend: BackendBase = tool._backend  # noqa: SLF001 - 同一实例
        if not await backend.file_exists(file_path):
            # 文件不存在：Write 建新文件是合法的，Edit 会由内置工具报
            # File not found，都不该被读取校验拦下。
            return _Verdict()

        mtime = await backend.stat_mtime(file_path)
        if mtime is None:
            return _Verdict()

        entry = self._find_cache_entry(state, file_path)
        if entry is not None:
            if mtime == entry.updated_at:
                if entry.file_path != file_path:
                    await state.tool_context.cache_file(
                        file_path=file_path,
                        lines=entry.lines,
                        mtime=mtime,
                    )
                    return _Verdict(
                        note=(
                            f"[read-state] {file_path} 与已读的 "
                            f"{entry.file_path} 是同一文件，已按规范路径对齐记录。"
                        ),
                    )
                return _Verdict()
            return _Verdict(
                blocked=True,
                message=self._changed_message(
                    file_path,
                    read_at=entry.updated_at,
                    now=mtime,
                    source="Read",
                ),
            )

        fingerprint = self.ledger.lookup(file_path)
        if fingerprint is None:
            return _Verdict(
                blocked=True,
                message=(
                    f"Error: {file_path} has not been read in this session "
                    f"(looked up as {os.path.abspath(file_path)}). Read it "
                    f"first, then edit. If you did read it, the path spelling "
                    f"differed from the one used here."
                ),
            )

        if fingerprint.mtime == mtime:
            # 缓存被淘汰但文件自读取后没变：内容仍是你看到的那份，补回缓存。
            try:
                raw = await backend.read_file(file_path)
            except Exception as exc:  # noqa: BLE001 - 读不到就交给内置工具判断
                return _Verdict(
                    note=f"[read-state] 无法补回读取缓存：{exc}",
                )
            text = raw.decode("utf-8", errors="replace")
            await state.tool_context.cache_file(
                file_path=file_path,
                lines=text.splitlines(keepends=True),
                mtime=mtime,
            )
            return _Verdict(
                note=(
                    f"[read-state] 读取缓存已被淘汰，但 {file_path} 自 "
                    f"{_clock(fingerprint.mtime)} 读取后未变化，已从磁盘恢复。"
                ),
            )

        return _Verdict(
            blocked=True,
            message=self._changed_message(
                file_path,
                read_at=fingerprint.mtime,
                now=mtime,
                source="your earlier read",
            ),
        )

    @staticmethod
    def _find_cache_entry(state: Any, file_path: str) -> Any:
        """按规范路径找缓存条目，不改动缓存顺序。"""
        key = canonical_path(file_path)
        for entry in getattr(state.tool_context, "read_file_cache", []):
            if canonical_path(entry.file_path) == key:
                return entry
        return None

    @staticmethod
    def _changed_message(
        file_path: str,
        *,
        read_at: float,
        now: float,
        source: str,
    ) -> str:
        return (
            f"Error: {file_path} changed on disk after {source} "
            f"(read at {_clock(read_at)}, now {_clock(now)}). The cached "
            f"content is stale, so the edit was not applied. Read the file "
            f"again and redo the edit against its current content."
        )


def _prepend_note(chunk: ToolChunk, note: str) -> ToolChunk:
    """在结果开头加一行说明，其余内容与状态保持不变。"""
    content = list(chunk.content)
    if content and isinstance(getattr(content[0], "text", None), str):
        content[0] = type(content[0])(text=note + "\n" + content[0].text)
        return chunk.model_copy(update={"content": content})
    return chunk


class GuardedEdit(Edit):
    """Edit 的装配用子类：只补一句失败原因说明，行为仍归 agentscope。"""

    description: str = Edit.description + """

If this tool refuses, the message tells you which case you are in: the file
was never read, it changed on disk after you read it (with both timestamps),
or you used a different path spelling. Re-read the file and retry."""


class GuardedWrite(Write):
    """Write 的装配用子类：说明覆写已有文件前的读取要求。"""

    description: str = Write.description + """

Overwriting an existing file requires a prior read in this session; the
error message states whether it was never read, changed on disk since the
read, or reached through a different path spelling."""
