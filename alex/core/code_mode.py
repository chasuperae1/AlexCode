"""Code Mode：在一次 Execute 调用里用 Python 脚本编排多个工具调用。

设计参照 OpenCode 的 ``execute``（Code Mode），按 AlexCode 的 Python 栈实现：

- 模型写一段脚本（async 函数体），按顺序 ``await call("工具名", 参数=值)``，
  或用 ``await parallel([...])`` 并发跑互不依赖的调用；中间结果留在脚本
  变量里，只有脚本 ``return`` 的内容进入模型上下文。
- MCP 工具和内置工具都在同一个工具目录里（``catalog()`` / ``tools.<name>``），
  不需要为每个工具单独暴露一条中间结果。
- 每一次嵌套调用都重新走与直接调用相同的权限检查（``PermissionEngine`` +
  ``PermissionGate``）和机密中间件；被拒绝或失败会抛 ``ToolError``，脚本可以
  ``try/except ToolError`` 自己处理。
- 脚本跑在工作线程里的事件循环中，主事件循环保持空闲：嵌套工具调用、权限
  确认卡和界面刷新都在主循环上执行；超时由工作线程里的逐行 trace 钩子兜底，
  即使脚本写的是死循环也能按墙上时间打断。
"""

from __future__ import annotations

import ast
import asyncio
import collections
import copy
import datetime
import json
import math
import re
import statistics
import sys
import threading
import time
import traceback
import types
import uuid
from typing import Any

import jsonschema
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.permission import (
    PermissionBehavior,
    PermissionDecision,
    PermissionEngine,
)
from agentscope.state import AgentState
from agentscope.tool import ToolBase, ToolChunk, ToolResponse, Toolkit
from agentscope.tool._response import ToolResultState

from alex.core.permissions import PermissionGate
from alex.core.tool_chunks import error_chunk

MAX_CODE_CHARS = 40000
MAX_TOOL_CALLS = 40
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300
MAX_RESULT_CHARS = 20000
MAX_PRINT_CHARS = 10000

_SCRIPT_FILENAME = "<execute>"
_WRAPPER_PREFIX = "async def __alex_script__():\n"

# 脚本可用的安全内置函数：没有 open / eval / exec / compile / __import__ /
# getattr / type / globals 这类能逃出沙箱的入口。
_SAFE_BUILTIN_NAMES = (
    "abs",
    "all",
    "any",
    "bin",
    "bool",
    "bytearray",
    "bytes",
    "callable",
    "chr",
    "dict",
    "divmod",
    "enumerate",
    "filter",
    "float",
    "frozenset",
    "hex",
    "int",
    "isinstance",
    "issubclass",
    "iter",
    "len",
    "list",
    "map",
    "max",
    "min",
    "next",
    "oct",
    "ord",
    "pow",
    "range",
    "repr",
    "reversed",
    "round",
    "set",
    "slice",
    "sorted",
    "str",
    "sum",
    "tuple",
    "zip",
    "Exception",
    "ArithmeticError",
    "AssertionError",
    "AttributeError",
    "IndexError",
    "KeyError",
    "LookupError",
    "NotImplementedError",
    "OSError",
    "RuntimeError",
    "StopIteration",
    "TimeoutError",
    "TypeError",
    "ValueError",
    "ZeroDivisionError",
    "UnicodeError",
)

# 这些属性名能顺藤摸到 frame / frame.f_builtins 之类的解释器内部对象，
# 和 dunder 一样禁止访问。``mro`` 能顺类继承链摸到 ``object`` 等内建类；
# ``str.format`` / ``format_map`` 的模板字段可以做属性/下标遍历，绕过 AST
# 检查去读 ``func.__globals__`` 等对象，一并禁掉（f-string 是 AST 节点，仍可用）。
_BLOCKED_ATTR_PREFIXES = (
    "gi_",
    "cr_",
    "ag_",
    "f_",
    "tb_",
    "co_",
    "func_",
    "im_",
)
_BLOCKED_ATTR_NAMES = ("mro", "format", "format_map")


def _is_blocked_attr(name: str) -> bool:
    return (
        not name
        or name.startswith("_")
        or name in _BLOCKED_ATTR_NAMES
        or name.startswith(_BLOCKED_ATTR_PREFIXES)
    )


class _SafeModule:
    """预加载模块的白名单门面。

    不能把真实的 ``json`` / ``statistics`` 等模块对象交给脚本：真实模块的
    公开属性里挂着导入过的子模块和依赖（例如 ``json.codecs``、``re.enum``、
    ``statistics.sys``），顺着就能拿到 ``open`` / ``builtins`` / ``sys.modules``，
    绕过工具权限直接读写文件和起进程。这里只暴露白名单里的纯函数与常量，
    其余属性一律 ``AttributeError``。
    """

    __slots__ = ("_name", "_attrs")

    def __init__(self, name: str, attrs: dict[str, Any]) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_attrs", dict(attrs))

    def __getattr__(self, name: str) -> Any:
        if _is_blocked_attr(name):
            raise AttributeError(name)
        attrs = object.__getattribute__(self, "_attrs")
        if name in attrs:
            return attrs[name]
        module_name = object.__getattribute__(self, "_name")
        raise AttributeError(
            f"module {module_name!r} has no attribute {name!r} in the Execute sandbox"
        )


def _math_facade() -> _SafeModule:
    attrs: dict[str, Any] = {}
    for name in dir(math):
        if _is_blocked_attr(name):
            continue
        value = getattr(math, name)
        # math 是纯 C 扩展：只放行函数和数值常量，任何模块/其他对象都不放。
        if isinstance(value, (int, float)) or isinstance(
            value, (types.BuiltinFunctionType, types.BuiltinMethodType)
        ):
            attrs[name] = value
    return _SafeModule("math", attrs)


def _statistics_facade() -> _SafeModule:
    attrs: dict[str, Any] = {}
    for name in getattr(statistics, "__all__", ()):
        if _is_blocked_attr(name):
            continue
        value = getattr(statistics, name, None)
        if isinstance(value, types.ModuleType):
            continue
        attrs[name] = value
    return _SafeModule("statistics", attrs)


# 预加载的纯函数标准库门面：脚本里不需要（也不允许）写 import。
# 每个门面只含白名单 API，不暴露任何真实模块对象或其子模块。
_PRELOADED_MODULES: dict[str, _SafeModule] = {
    "json": _SafeModule(
        "json",
        {
            "loads": json.loads,
            "dumps": json.dumps,
            "JSONDecodeError": json.JSONDecodeError,
        },
    ),
    "re": _SafeModule(
        "re",
        {
            name: getattr(re, name)
            for name in (
                "compile",
                "match",
                "fullmatch",
                "search",
                "findall",
                "finditer",
                "sub",
                "subn",
                "split",
                "escape",
                "purge",
                "ASCII",
                "IGNORECASE",
                "LOCALE",
                "MULTILINE",
                "DOTALL",
                "UNICODE",
                "VERBOSE",
                "NOFLAG",
                "A",
                "I",
                "L",
                "M",
                "S",
                "U",
                "X",
            )
        },
    ),
    "math": _math_facade(),
    "datetime": _SafeModule(
        "datetime",
        {
            "datetime": datetime.datetime,
            "date": datetime.date,
            "time": datetime.time,
            "timedelta": datetime.timedelta,
            "timezone": datetime.timezone,
            "tzinfo": datetime.tzinfo,
            "MINYEAR": datetime.MINYEAR,
            "MAXYEAR": datetime.MAXYEAR,
            "UTC": datetime.UTC,
        },
    ),
    "statistics": _statistics_facade(),
    "collections": _SafeModule(
        "collections",
        {
            "Counter": collections.Counter,
            "defaultdict": collections.defaultdict,
            "deque": collections.deque,
            "OrderedDict": collections.OrderedDict,
            "ChainMap": collections.ChainMap,
            "UserDict": collections.UserDict,
            "UserList": collections.UserList,
            "UserString": collections.UserString,
        },
    ),
}


class ToolError(RuntimeError):
    """脚本内嵌套工具调用被拒绝、参数不合法或执行失败时抛出。"""


class _ScriptAbort(BaseException):
    """trace 钩子打断脚本用；继承 BaseException，不会被脚本的 except Exception 吞掉。"""


class _ValidationError(Exception):
    """脚本没通过 AST 安全检查或语法有错。"""


def _check_source(source: str) -> str:
    """检查并包装脚本：返回可编译的包装源码。"""
    if len(source) > MAX_CODE_CHARS:
        raise _ValidationError(
            f"script is too long ({len(source)} chars, max {MAX_CODE_CHARS})"
        )
    lines = source.splitlines()
    body = "\n".join(
        ("    " + line if line.strip() else "") for line in lines
    )
    wrapped = _WRAPPER_PREFIX + (body or "    pass") + "\n"
    try:
        tree = ast.parse(wrapped, filename=_SCRIPT_FILENAME, mode="exec")
    except SyntaxError as exc:
        line = max(1, (exc.lineno or 2) - 1)
        raise _ValidationError(
            f"SyntaxError at line {line}: {exc.msg}"
        ) from exc

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise _ValidationError(
                "import is not available in Execute; json, re, math, datetime, "
                "statistics and collections are preloaded, and tools are called "
                "with await call(...)"
            )
        if isinstance(node, ast.ClassDef):
            raise _ValidationError("class definitions are not allowed in Execute")
        if isinstance(node, ast.Attribute):
            attr = node.attr
            if _is_blocked_attr(attr):
                raise _ValidationError(
                    f"attribute access {attr!r} is not allowed in Execute"
                )
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                # 不能给白名单类/门面/对象的属性赋值，避免改写进程内共享类
                raise _ValidationError(
                    f"attribute assignment {attr!r} is not allowed in Execute"
                )
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise _ValidationError(
                f"name {node.id!r} is not allowed in Execute"
            )
    return wrapped


def _safe_builtins(print_fn) -> dict[str, Any]:
    import builtins

    data: dict[str, Any] = {
        name: getattr(builtins, name) for name in _SAFE_BUILTIN_NAMES
    }
    data["print"] = print_fn
    return data


def _response_text(response: ToolResponse) -> str:
    parts: list[str] = []
    for block in response.content:
        if isinstance(block, TextBlock):
            if block.text:
                parts.append(block.text)
        else:
            kind = getattr(block, "type", "content")
            parts.append(f"[{kind} block omitted]")
    return "\n".join(parts)


def _one_line(text: Any, limit: int = 300) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _format_script_error(exc: BaseException, ctx: "_RunContext") -> str:
    if isinstance(exc, _ScriptAbort):
        reason = str(exc)
        if reason == "cancelled":
            return "Execute was cancelled."
        return (
            f"Execute timed out after {ctx.timeout}s. Split the work into "
            "smaller scripts, lower the per-call work, or raise the timeout "
            f"(max {MAX_TIMEOUT}s)."
        )
    frames = [
        frame
        for frame in traceback.extract_tb(exc.__traceback__)
        if frame.filename == _SCRIPT_FILENAME
    ]
    line = max(1, frames[-1].lineno - 1) if frames and frames[-1].lineno else None
    where = f" (line {line})" if line else ""
    name = "ToolError" if isinstance(exc, ToolError) else type(exc).__name__
    detail = str(exc) or name
    return f"{name}{where}: {detail}"


class _RunContext:
    """一次 Execute 调用内共享的预算 / 截止时间 / 取消信号。"""

    def __init__(self, timeout: int) -> None:
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.cancelled = threading.Event()
        self.pending: set[Any] = set()
        self.calls = 0

    def cancel(self) -> None:
        self.cancelled.set()
        for future in list(self.pending):
            try:
                future.cancel()
            except Exception:
                pass


class _ToolsProxy:
    """``tools.<tool_name>(**kwargs)`` 形式的异步调用入口。"""

    def __init__(self, call_one) -> None:
        object.__setattr__(self, "_call_one", call_one)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        call_one = object.__getattribute__(self, "_call_one")

        def _invoke(*args: Any, **kwargs: Any):
            return call_one(name, _merge_args(name, args, kwargs))

        return _invoke


def _merge_args(name: str, args: tuple, kwargs: dict) -> dict:
    if not args:
        return dict(kwargs)
    if len(args) == 1 and isinstance(args[0], dict):
        return {**args[0], **kwargs}
    raise ToolError(
        f"{name}: pass arguments as keyword arguments or one dict, "
        f"got {len(args)} positional arguments"
    )


def _snapshot_catalog(registered: dict[str, Any], own_name: str) -> dict[str, dict]:
    catalog: dict[str, dict] = {}
    for name in sorted(registered):
        if name == own_name:
            continue
        tool = getattr(registered[name], "tool", None)
        if tool is None or getattr(tool, "is_external_tool", False):
            continue
        catalog[name] = {
            "description": _one_line(getattr(tool, "description", ""), 300),
            # 深拷贝：脚本改 catalog() 里的字典不能改到真实工具的 schema
            "parameters": copy.deepcopy(
                getattr(tool, "input_schema", None) or {"type": "object"}
            ),
        }
    return catalog


class Execute(ToolBase):
    """在一个工具调用里用 Python 脚本编排任意多个工具调用。"""

    name: str = "Execute"
    description: str = """Run a Python script that orchestrates tool calls (Code Mode).

Use it when a task needs several MCP or built-in tool calls in a fixed order,
when a later call depends on earlier results (loops, filtering, branching), or
when independent calls should run in parallel. Intermediate tool outputs stay
in script variables; only what the script returns reaches the conversation, so
large MCP results do not flood the context. A single trivial tool call can
still be made directly.

The code is the body of an async function:
- Use `return value` for the result (a dict/list is returned as JSON); top-level
  `await` works; `print(...)` output is captured when nothing is returned.
- `await call("ToolName", arg=value)` or `await tools.ToolName(arg=value)` calls
  any available tool (MCP tools included). Keyword arguments must match that
  tool's input schema.
- `await parallel([("ToolA", {...}), ("ToolB", {...})])` runs independent calls
  concurrently and returns results in the same order. Items may also be
  `{"name": "ToolA", "args": {...}}`.
- `catalog()` returns {name: {"description", "parameters"}} for every callable
  tool, for discovering MCP tools and their arguments inside the script.
- Every nested call goes through the same permission checks as a direct tool
  call; denial or tool failure raises `ToolError`, which the script may catch
  with `try/except ToolError` and handle.
- `json`, `re`, `math`, `datetime`, `statistics`, `collections` are preloaded;
  imports, filesystem and network access are not available in the script
  itself — use the tools for that.
- Limits: 40 nested tool calls, 60s default timeout, 20000 chars of output.
"""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "Python script body (async function body): top-level await, "
                    "`return` for the final result, call tools with "
                    "`await call(name, arg=value)` or `await tools.<name>(...)`."
                ),
            },
            "timeout": {
                "type": "integer",
                "description": (
                    f"Optional timeout in seconds (default {DEFAULT_TIMEOUT}, "
                    f"max {MAX_TIMEOUT})."
                ),
                "minimum": 1,
                "maximum": MAX_TIMEOUT,
                "default": DEFAULT_TIMEOUT,
            },
        },
        "required": ["code"],
    }
    is_concurrency_safe: bool = False
    is_read_only: bool = False
    is_external_tool: bool = False
    is_state_injected: bool = True
    # 脚本里的句柄替换与脱敏交给每一次嵌套工具调用各自处理：
    # 在 Execute 的 code 上先替换会把真实密钥提前带进脚本字符串。
    skips_secret_middleware: bool = True

    def __init__(
        self,
        toolkit: Toolkit,
        gate: PermissionGate | None = None,
        agent_name: str = "Alex",
    ) -> None:
        super().__init__()
        self._toolkit = toolkit
        self._gate = gate or PermissionGate()
        self._agent_name = agent_name

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        # Execute 本身不产生副作用；脚本里的每次嵌套调用各自过权限检查。
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Execute is allowed; nested calls are permission-checked one by one.",
            decision_reason="Execute internals are permission-checked separately",
        )

    async def check_read_only(self, tool_input: dict[str, Any]) -> bool:
        # 只读模式（explore）下也允许进入脚本：脚本里真正会改东西的调用
        # 会被 PermissionEngine 在嵌套调用那一层拒绝。
        return True

    async def call(
        self,
        code: str = "",
        timeout: int = DEFAULT_TIMEOUT,
        _agent_state: AgentState | None = None,
    ) -> ToolChunk:
        code = str(code or "")
        if not code.strip():
            return error_chunk("Execute: `code` is required.")
        try:
            wrapped = _check_source(code)
            compiled = compile(wrapped, _SCRIPT_FILENAME, "exec")
        except _ValidationError as exc:
            return error_chunk(f"Execute rejected the script: {exc}")
        except SyntaxError as exc:
            line = max(1, (exc.lineno or 2) - 1)
            return error_chunk(f"Execute rejected the script: SyntaxError at line {line}: {exc.msg}")

        if _agent_state is None:
            return error_chunk(
                "Execute requires the agent state; call it through the toolkit."
            )
        timeout_s = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
        try:
            groups = list(_agent_state.tool_context.activated_groups or [])
            registered = await self._toolkit._get_available_tools(groups)
        except Exception as exc:
            return error_chunk(f"Execute cannot list available tools: {exc}")
        catalog = _snapshot_catalog(registered, self.name)
        if not catalog:
            return error_chunk("Execute: no tools are available to call.")

        loop = asyncio.get_running_loop()
        ctx = _RunContext(timeout_s)
        future = loop.run_in_executor(
            None,
            self._worker_entry,
            compiled,
            _agent_state,
            catalog,
            ctx,
            loop,
        )
        try:
            outcome = await asyncio.wait_for(future, timeout=timeout_s + 3.0)
        except asyncio.TimeoutError:
            ctx.cancel()
            return error_chunk(
                f"Execute timed out after {timeout_s}s. Split the work into "
                "smaller scripts or raise the timeout."
            )
        except asyncio.CancelledError:
            ctx.cancel()
            raise
        if not outcome.get("ok"):
            return error_chunk(str(outcome.get("error") or "Execute failed."))
        text = str(outcome.get("text") or "(no output)")
        return ToolChunk(
            content=[TextBlock(text=text)],
            state=ToolResultState.SUCCESS,
        )

    # ------------------------------------------------------------------ 工作线程
    def _worker_entry(
        self,
        compiled,
        state: AgentState,
        catalog: dict[str, dict],
        ctx: _RunContext,
        main_loop: asyncio.AbstractEventLoop,
    ) -> dict[str, Any]:
        """工作线程入口：跑一个独立事件循环，结束后把结果字典带回去。"""
        worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(worker_loop)
        sys.settrace(self._guard(ctx))
        try:
            result = worker_loop.run_until_complete(
                self._run_compiled(compiled, state, catalog, ctx, main_loop)
            )
            return result
        except _ScriptAbort as exc:
            return {"ok": False, "error": _format_script_error(exc, ctx)}
        except BaseException as exc:  # noqa: BLE001 - 脚本异常转成工具错误回给模型
            return {"ok": False, "error": _format_script_error(exc, ctx)}
        finally:
            sys.settrace(None)
            for future in list(ctx.pending):
                try:
                    future.cancel()
                except Exception:
                    pass
            try:
                tasks = [task for task in asyncio.all_tasks(worker_loop) if not task.done()]
                for task in tasks:
                    task.cancel()
                if tasks:
                    worker_loop.run_until_complete(
                        asyncio.gather(*tasks, return_exceptions=True)
                    )
            except Exception:
                pass
            try:
                worker_loop.close()
            except Exception:
                pass

    def _guard(self, ctx: _RunContext):
        """逐行 trace 钩子：死循环 / 取消也能在墙上时间到点时打断脚本。"""
        script_file = _SCRIPT_FILENAME

        def trace(frame, event, arg):
            if event == "line" and frame.f_code.co_filename == script_file:
                if ctx.cancelled.is_set():
                    raise _ScriptAbort("cancelled")
                if time.monotonic() > ctx.deadline:
                    raise _ScriptAbort("timeout")
            return trace

        return trace

    async def _run_compiled(
        self,
        compiled,
        state: AgentState,
        catalog: dict[str, dict],
        ctx: _RunContext,
        main_loop: asyncio.AbstractEventLoop,
    ) -> dict[str, Any]:
        printed: list[str] = []
        printed_chars = 0

        def emit_print(*args: Any, sep: str = " ", end: str = "\n", **_: Any) -> None:
            nonlocal printed_chars
            text = sep.join(str(arg) for arg in args) + end
            if printed_chars >= MAX_PRINT_CHARS:
                return
            take = text[: MAX_PRINT_CHARS - printed_chars]
            printed.append(take)
            printed_chars += len(take)

        tool_names = set(catalog)

        def check_budget(name: Any) -> str:
            if not isinstance(name, str) or name not in tool_names:
                available = ", ".join(sorted(tool_names))
                raise ToolError(
                    f"unknown tool {name!r}. Available tools: {available}"
                )
            if ctx.calls >= MAX_TOOL_CALLS:
                raise ToolError(
                    f"nested tool call limit reached ({MAX_TOOL_CALLS})"
                )
            ctx.calls += 1
            return name

        async def call_one(name: Any, args: dict[str, Any]) -> str:
            if ctx.cancelled.is_set():
                raise ToolError("Execute was cancelled")
            remaining = ctx.deadline - time.monotonic()
            if remaining <= 0:
                raise _ScriptAbort("timeout")
            name = check_budget(name)
            future = asyncio.run_coroutine_threadsafe(
                self._invoke_tool(state, name, args),
                main_loop,
            )
            ctx.pending.add(future)
            wrapped = asyncio.wrap_future(
                future, loop=asyncio.get_running_loop()
            )
            try:
                return await asyncio.wait_for(wrapped, timeout=remaining)
            except asyncio.TimeoutError as exc:
                future.cancel()
                raise ToolError(
                    f"tool call {name!r} timed out after {ctx.timeout}s"
                ) from exc
            finally:
                ctx.pending.discard(future)

        async def call(name: Any, args: Any = None, **kwargs: Any) -> str:
            if args is None:
                merged = dict(kwargs)
            elif isinstance(args, dict):
                merged = {**args, **kwargs}
            else:
                raise ToolError(
                    "call(name, args=None, **kwargs): args must be a dict"
                )
            return await call_one(name, merged)

        async def parallel(items: Any) -> list[str]:
            jobs = []
            for item in items:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("tool")
                    args = item.get("args") or item.get("arguments") or {}
                elif isinstance(item, (tuple, list)) and len(item) == 2:
                    name, args = item
                else:
                    raise ToolError(
                        "parallel expects a list of (tool_name, args_dict) "
                        "tuples or {'name': ..., 'args': {...}} dicts"
                    )
                if not isinstance(args, dict):
                    raise ToolError(
                        f"parallel arguments for {name!r} must be a dict"
                    )
                jobs.append(call_one(name, dict(args)))
            return list(await asyncio.gather(*jobs))

        def catalog_fn() -> dict[str, dict]:
            return catalog

        def tools_proxy_call(name: str, args: dict[str, Any]) -> str:
            # 异步入口在脚本里被 await：返回 coroutine。
            return call_one(name, args)

        namespace: dict[str, Any] = {
            "__builtins__": _safe_builtins(emit_print),
            "__name__": "__alex__",
            "call": call,
            "parallel": parallel,
            "catalog": catalog_fn,
            "tools": _ToolsProxy(tools_proxy_call),
            "ToolError": ToolError,
        }
        namespace.update(_PRELOADED_MODULES)
        exec(compiled, namespace)
        script = namespace["__alex_script__"]
        result = await script()

        printed_text = "".join(printed).strip()
        if result is None:
            text = printed_text or "(no output)"
        elif isinstance(result, str):
            text = result
        else:
            try:
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
            except (TypeError, ValueError):
                text = repr(result)
            if printed_text:
                text = f"{text}\n[stdout]\n{printed_text}"
        if len(text) > MAX_RESULT_CHARS:
            total = len(text)
            text = (
                text[:MAX_RESULT_CHARS]
                + f"\n...[truncated; total {total} chars]"
            )
        return {"ok": True, "text": text}

    # ------------------------------------------------------------------ 主循环
    async def _invoke_tool(
        self,
        state: AgentState,
        name: str,
        args: dict[str, Any],
    ) -> str:
        """在主事件循环上执行一次嵌套工具调用（校验、权限、机密中间件、执行）。"""
        try:
            if name == self.name:
                raise ToolError("Execute cannot call itself")
            try:
                tool = await self._toolkit.check_tool_available(
                    name, state.tool_context.activated_groups
                )
            except Exception as exc:
                raise ToolError(f"tool {name!r} is not available: {exc}") from exc
            try:
                jsonschema.validate(args, tool.input_schema or {"type": "object"})
            except jsonschema.ValidationError as exc:
                path = ".".join(str(part) for part in exc.absolute_path)
                where = f" at {path}" if path else ""
                raise ToolError(
                    f"invalid arguments for {name}{where}: {exc.message}"
                ) from exc
            try:
                decision = await self._check_permission(state, tool, args)
            except Exception as exc:
                raise ToolError(
                    f"permission check failed for {name}: {exc}"
                ) from exc
            if decision.behavior != PermissionBehavior.ALLOW:
                raise ToolError(
                    str(decision.message or f"permission denied for {name}")
                )
            try:
                raw = json.dumps(args, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise ToolError(
                    f"arguments for {name} must be JSON-serializable: {exc}"
                ) from exc
            block = ToolCallBlock(
                id=f"exec_{uuid.uuid4().hex[:12]}",
                name=name,
                input=raw,
            )
            response: ToolResponse | None = None
            async for item in self._toolkit.call_tool(block, state):
                if isinstance(item, ToolResponse):
                    response = item
            if response is None:
                raise ToolError(f"{name} returned no result")
            text = _response_text(response)
            if response.state != ToolResultState.SUCCESS:
                state_name = getattr(response.state, "value", str(response.state))
                raise ToolError(
                    text or f"{name} failed ({state_name})"
                )
            return text
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转成脚本可见的 ToolError
            raise ToolError(f"{name} failed: {exc}") from exc

    async def _check_permission(
        self,
        state: AgentState,
        tool: ToolBase,
        args: dict[str, Any],
    ) -> PermissionDecision:
        engine = PermissionEngine(state.permission_context)
        decision = await engine.check_permission(tool, args)
        if decision.behavior in (
            PermissionBehavior.ASK,
            PermissionBehavior.PASSTHROUGH,
        ):
            decision = await self._gate.decide(
                self._agent_name, tool, args, decision
            )
        return decision