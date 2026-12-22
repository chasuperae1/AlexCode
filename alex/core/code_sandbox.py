"""Execute 沙箱的轻量实现：AST 校验、受限内建和脚本运行器。

这里刻意不依赖 AgentScope / 工具运行时：子进程 worker 只需要标准库就能
导入并运行脚本，避免每次 Execute 都付出整套框架的启动成本。
"""

from __future__ import annotations

import asyncio
import collections
import datetime
import json
import math
import re
import statistics
import traceback
import types
from typing import Any

MAX_CODE_CHARS = 40000
MAX_TOOL_CALLS = 40
MAX_PRINT_CHARS = 10000
MAX_RESULT_CHARS = 20000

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
    """保留给旧的 trace 中断语义；现在超时由父进程终止 worker 保证。"""


class _ValidationError(Exception):
    """脚本没通过 AST 安全检查或语法有错。"""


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


def _check_source(source: str) -> str:
    """检查并包装脚本：返回可编译的包装源码。"""
    if len(source) > MAX_CODE_CHARS:
        raise _ValidationError(
            f"script is too long ({len(source)} chars, max {MAX_CODE_CHARS})"
        )
    import ast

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


def _format_script_error(exc: BaseException, timeout: float = 0) -> str:
    if isinstance(exc, _ScriptAbort):
        if str(exc) == "cancelled":
            return "Execute was cancelled."
        return f"Execute timed out after {timeout}s."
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


async def run_script(
    source: str,
    catalog: dict[str, dict],
    request_call,
) -> str:
    """在 worker 进程的事件循环里运行包装后的脚本，返回给模型的文本。"""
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
    calls = 0

    def check_budget(name: Any) -> str:
        nonlocal calls
        if not isinstance(name, str) or name not in tool_names:
            available = ", ".join(sorted(tool_names))
            raise ToolError(
                f"unknown tool {name!r}. Available tools: {available}"
            )
        if calls >= MAX_TOOL_CALLS:
            raise ToolError(
                f"nested tool call limit reached ({MAX_TOOL_CALLS})"
            )
        calls += 1
        return name

    async def call_one(name: Any, args: dict[str, Any]) -> str:
        name = check_budget(name)
        return await request_call(name, args)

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
    exec(compile(source, _SCRIPT_FILENAME, "exec"), namespace)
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
    return text