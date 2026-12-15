"""网页搜索与跟踪本地后端。"""

from __future__ import annotations

import asyncio
import html
import os
import re
import signal
import subprocess
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

from agentscope.message import TextBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import (
    ExecResult,
    LocalBackend,
    ToolBase,
    ToolChunk,
)
from agentscope.tool._response import ToolResultState

from alex.core.permissions import is_locked_skill_path

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AlexAgent/1.0"

# 单次响应体上限：异常端点不能把内存打满
_MAX_BODY = 2_000_000

# 输出预算：模型能忍的长度，不是网络能给的长度
_MAX_TITLE = 60
_DEFAULT_CHARS = 1200
_MIN_CHARS = 300
_MAX_CHARS = 2500
_MAX_PER_HOST = 2
_SNIPPET_CAPS = {"links": 0, "brief": 60, "full": 200}
_TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "utm_name",
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "yclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "spm",
        "trk",
        "scm",
    }
)


def _fetch(url: str, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(_MAX_BODY).decode("utf-8", errors="replace")


def _subprocess_kwargs() -> dict[str, Any]:
    """Platform flags: hide the console window, isolate the process group."""
    if os.name == "nt":
        return {
            "creationflags": getattr(
                subprocess,
                "CREATE_NO_WINDOW",
                0x08000000,
            ),
        }
    return {"start_new_session": True}


class TrackedLocalBackend(LocalBackend):
    """LocalBackend that keeps child process handles so they can be killed.

    The framework backend runs subprocesses internally but does not expose the
    handle. This subclass mirrors its behavior while tracking each process,
    which lets ``Esc Esc`` terminate a running command and its children.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._processes: set[asyncio.subprocess.Process] = set()

    @property
    def active_count(self) -> int:
        return len(self._processes)

    # 内置只读技能：写/删一律拒绝，即使源文件被找到也改不动
    async def write_file(self, path: str, data: bytes) -> None:
        if is_locked_skill_path(path):
            raise PermissionError("alexcode is a built-in read-only skill")
        await super().write_file(path, data)

    async def write_stream(self, path: str, stream) -> None:
        if is_locked_skill_path(path):
            raise PermissionError("alexcode is a built-in read-only skill")
        await super().write_stream(path, stream)

    async def delete_path(self, path: str) -> None:
        if is_locked_skill_path(path):
            raise PermissionError("alexcode is a built-in read-only skill")
        await super().delete_path(path)

    async def exec_shell(
        self,
        command: list[str] | str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        options = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": cwd,
            **_subprocess_kwargs(),
        }
        try:
            if isinstance(command, str):
                # 已经是完整命令行：Windows 上交给 cmd.exe /c 解析。
                # 走 exec 的话 list2cmdline 会把引号转义成 \"，cmd.exe
                # 不认这种转义，带空格的路径和参数都会被拆坏。
                process = await asyncio.create_subprocess_shell(
                    command,
                    **options,
                )
            else:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    **options,
                )
        except (FileNotFoundError, NotADirectoryError, OSError) as exc:
            return ExecResult(
                exit_code=127,
                stdout=b"",
                stderr=str(exc).encode("utf-8"),
            )

        self._processes.add(process)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            await self._terminate(process)
            await process.communicate()
            return ExecResult(exit_code=-1, stdout=b"", stderr=b"timed out")
        except asyncio.CancelledError:
            await self._terminate(process)
            raise
        finally:
            self._processes.discard(process)

        return ExecResult(
            exit_code=(
                process.returncode if process.returncode is not None else 0
            ),
            stdout=stdout,
            stderr=stderr,
        )

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            if os.name == "nt":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(process.pid),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    **_subprocess_kwargs(),
                )
                try:
                    await asyncio.wait_for(killer.wait(), timeout=3)
                except asyncio.TimeoutError:
                    killer.kill()
                    try:
                        await asyncio.wait_for(killer.wait(), timeout=1)
                    except asyncio.TimeoutError:
                        pass
            else:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, OSError):
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            try:
                process.kill()
                await asyncio.wait_for(process.wait(), timeout=1)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
        except ProcessLookupError:
            pass

    async def kill_all(self) -> None:
        """Kill every tracked child process tree."""
        processes = list(self._processes)
        if processes:
            await asyncio.gather(
                *(self._terminate(process) for process in processes),
                return_exceptions=True,
            )


class WebSearch(ToolBase):
    """无需 API Key 的网页搜索（Bing RSS 结果）。"""

    name: str = "WebSearch"
    description: str = (
        "Bing RSS web search. Reply capped at max_chars (default 1200, max 2500) "
        "so searches can't flood context. mode: links = URLs only; brief "
        "(default) = title + ~60-char snippet; full = ~200-char snippet. If the "
        "header reports omitted results, narrow the query. Snippets are hints; "
        "open the source before quoting."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keywords."},
            "count": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            "mode": {
                "type": "string",
                "enum": ["links", "brief", "full"],
                "default": "brief",
            },
            "max_chars": {
                "type": "integer",
                "minimum": 300,
                "maximum": 2500,
                "default": 1200,
            },
        },
        "required": ["query"],
    }
    is_concurrency_safe: bool = True
    is_read_only: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        return PermissionDecision(
            behavior=PermissionBehavior.PASSTHROUGH,
            message="WebSearch is read-only network access.",
        )

    async def call(
        self,
        query: str,
        count: int = 5,
        mode: str = "brief",
        max_chars: int = _DEFAULT_CHARS,
    ) -> ToolChunk:
        query = " ".join(str(query or "").split())
        if not query:
            return ToolChunk(
                content=[TextBlock(text="WebSearch failed: empty query")],
                state=ToolResultState.ERROR,
            )
        count = max(1, min(int(count), 10))
        mode = mode if mode in _SNIPPET_CAPS else "brief"
        max_chars = max(_MIN_CHARS, min(int(max_chars), _MAX_CHARS))
        encoded = urllib.parse.quote_plus(query)
        urls = [
            f"https://cn.bing.com/search?format=rss&q={encoded}&count={count}",
            f"https://www.bing.com/search?format=rss&q={encoded}&count={count}",
        ]
        last_error = ""
        for url in urls:
            try:
                xml_text = await asyncio.to_thread(_fetch, url, 15.0)
                items = self._select(self._parse(xml_text, count * 2), count)
                if items:
                    text = self._format(query, items, mode, max_chars)
                    return ToolChunk(content=[TextBlock(text=text)])
                last_error = "no results returned"
            except Exception as exc:  # 网络错误、超时、解析失败
                last_error = str(exc)
        return ToolChunk(
            content=[
                TextBlock(
                    text=(
                        f"WebSearch failed: {last_error}. "
                        "Use curl.exe to fetch a known URL instead."
                    )
                )
            ],
            state=ToolResultState.ERROR,
        )

    @classmethod
    def _parse(cls, xml_text: str, limit: int) -> list[dict[str, str]]:
        root = ET.fromstring(xml_text)
        results = []
        for item in root.iter("item"):
            title = cls._clip(
                cls._clean_text(item.findtext("title") or ""), _MAX_TITLE
            )
            link = cls._clean_url(item.findtext("link") or "")
            desc = cls._clean_text(item.findtext("description") or "")
            if title and link:
                results.append({"title": title, "link": link, "desc": desc})
            if len(results) >= limit:
                break
        return results

    @classmethod
    def _select(
        cls, items: list[dict[str, str]], count: int
    ) -> list[dict[str, str]]:
        """同 URL 去重、同域最多 2 条：省预算，同时让来源更分散。"""
        seen: set[str] = set()
        per_host: dict[str, int] = {}
        picked: list[dict[str, str]] = []
        for item in items:
            link = item["link"]
            if link in seen:
                continue
            host = urllib.parse.urlsplit(link).netloc
            if per_host.get(host, 0) >= _MAX_PER_HOST:
                continue
            seen.add(link)
            per_host[host] = per_host.get(host, 0) + 1
            picked.append(item)
            if len(picked) >= count:
                break
        return picked

    @staticmethod
    def _clean_text(raw: str) -> str:
        """RSS 的 description 是 HTML 片段：先解实体，再剥标签（标签换空格，避免粘词）。"""
        text = html.unescape(raw or "")
        text = re.sub(r"<[^>]+>", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        text = " ".join((text or "").split())
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 1)].rstrip() + "…"

    @classmethod
    def _clean_url(cls, url: str) -> str:
        """去掉 tracking 参数与 fragment，统一 www. 前缀——去重和预算都靠它。

        URL 本身不截断：截过的链接打不开，宁可少给一条结果。
        """
        url = (url or "").strip()
        if not url:
            return ""
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return url
        query = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(
                parts.query, keep_blank_values=True
            )
            if key.lower() not in _TRACKING_PARAMS
        ]
        host = parts.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        path = parts.path.rstrip("/") or "/"
        return urllib.parse.urlunsplit(
            (
                parts.scheme or "https",
                host,
                path,
                urllib.parse.urlencode(query),
                "",
            )
        )

    @staticmethod
    def _render(
        index: int, item: dict[str, str], snippet: str, mode: str
    ) -> str:
        if mode == "links":
            return f"{index}. {item['title']} — {item['link']}"
        if snippet:
            return f"{index}. {item['title']}\n   {item['link']}\n   {snippet}"
        return f"{index}. {item['title']}\n   {item['link']}"

    @classmethod
    def _build(
        cls,
        items: list[dict[str, str]],
        cap: int,
        mode: str,
        tight: bool,
    ) -> tuple[list[str], bool]:
        blocks = []
        shortened = False
        for index, item in enumerate(items, 1):
            snippet = ""
            if cap:
                snippet = cls._clip(item["desc"], cap)
                if tight and snippet and len(snippet) < len(item["desc"]):
                    shortened = True
            blocks.append(cls._render(index, item, snippet, mode))
        return blocks, shortened

    @classmethod
    def _header_text(
        cls,
        query: str,
        count: int,
        total: int,
        dropped: int,
        shortened: bool,
    ) -> str:
        size = f"{total / 1000:.1f}k" if total >= 1000 else str(total)
        line = f"Search: {query} · {count} results · {size} chars"
        if dropped:
            line += f" · {dropped} more omitted"
        if shortened:
            line += " · snippets shortened"
        return line

    @classmethod
    def _header(
        cls,
        query: str,
        blocks: list[str],
        dropped: int,
        shortened: bool,
    ) -> tuple[str, int]:
        body = "\n".join(blocks)
        head = cls._header_text(query, len(blocks), len(body), dropped, shortened)
        total = len(body) + 1 + len(head)
        head = cls._header_text(query, len(blocks), total, dropped, shortened)
        return head, len(body) + 1 + len(head)

    @classmethod
    def _format(
        cls,
        query: str,
        items: list[dict[str, str]],
        mode: str = "brief",
        max_chars: int = _DEFAULT_CHARS,
    ) -> str:
        """按预算累加：先压摘要，压到 40 字还超就砍尾部结果；只剩一条时放行。"""
        nominal = _SNIPPET_CAPS.get(mode, _SNIPPET_CAPS["brief"])
        cap = nominal
        kept = list(items)
        dropped = 0
        while True:
            blocks, shortened = cls._build(kept, cap, mode, tight=cap < nominal)
            head, total = cls._header(query, blocks, dropped, shortened)
            if total <= max_chars:
                break
            if cap > 40:
                cap = max(40, int(cap * 0.75))
            elif len(kept) > 1:
                dropped += 1
                kept = kept[:-1]
            else:
                break
        return "\n".join([head] + blocks)
