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
- 脚本跑在独立子进程里，父进程事件循环保持空闲：嵌套工具调用、权限确认卡
  和界面刷新都在主循环上执行。超时或取消时直接终止子进程，即使脚本用
  ``except:`` 吞掉了脚本异常也无法继续运行或残留工作线程。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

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

from alex.core.code_sandbox import (  # noqa: F401 - 保留原公开/测试导入名
    MAX_TOOL_CALLS,
    ToolError,
    _PRELOADED_MODULES,
    _SCRIPT_FILENAME,
    _SafeModule,
    _ValidationError,
    _check_source,
    _is_blocked_attr,
    _safe_builtins,
)
from alex.core.permissions import PermissionGate
from alex.core.tool_chunks import error_chunk

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300


def _one_line(text: Any, limit: int = 300) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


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


def _timeout_message(timeout: int) -> str:
    return (
        f"Execute timed out after {timeout}s. Split the work into smaller "
        "scripts, lower the per-call work, or raise the timeout "
        f"(max {MAX_TIMEOUT}s)."
    )


class _RunContext:
    """一次 Execute 调用共享的预算 / 已派发调用计数。"""

    def __init__(self, timeout: int) -> None:
        self.timeout = timeout
        self.calls = 0


def _snapshot_catalog(registered: dict[str, Any], own_name: str) -> dict[str, dict]:
    catalog: dict[str, dict] = {}
    for name in sorted(registered):
        # Subagent 的后台回执没有“最终结果”语义，不能当普通工具在脚本里 await；
        # 需要派发子代理时直接调用 Subagent，让会话层把结果回注成下一轮。
        if name in (own_name, "Subagent"):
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
        on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self._toolkit = toolkit
        self._gate = gate or PermissionGate()
        self._agent_name = agent_name
        self._on_tool_event = on_tool_event

    def _emit_tool_event(self, phase: str, payload: dict[str, Any]) -> None:
        """把脚本里的嵌套工具调用上报给会话层；失败不能影响脚本执行。"""
        callback = self._on_tool_event
        if callback is None:
            return
        try:
            callback(phase, payload)
        except Exception:
            pass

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
            compile(wrapped, _SCRIPT_FILENAME, "exec")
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

        outcome = await self._run_script_process(
            wrapped,
            _agent_state,
            catalog,
            timeout_s,
        )
        if not outcome.get("ok"):
            return error_chunk(str(outcome.get("error") or "Execute failed."))
        text = str(outcome.get("text") or "(no output)")
        return ToolChunk(
            content=[TextBlock(text=text)],
            state=ToolResultState.SUCCESS,
        )

    # ------------------------------------------------------------------ 子进程
    async def _run_script_process(
        self,
        source: str,
        state: AgentState,
        catalog: dict[str, dict],
        timeout_s: int,
    ) -> dict[str, Any]:
        """启动独立 worker 进程跑脚本；超时 / 取消时强杀并回收进程。"""
        ctx = _RunContext(timeout_s)
        env = os.environ.copy()
        root = str(Path(__file__).resolve().parent.parent.parent)
        existing_path = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            root if not existing_path else root + os.pathsep + existing_path
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                "-m",
                "alex.core.code_mode_worker",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                env=env,
            )
        except Exception as exc:
            return {"ok": False, "error": f"Execute cannot start worker: {exc}"}

        write_lock = asyncio.Lock()
        tasks: set[asyncio.Task] = set()
        process_dead: bool = False

        async def send(message: dict[str, Any]) -> None:
            nonlocal process_dead
            if process_dead or proc.stdin is None or proc.stdin.is_closing():
                return
            data = (
                json.dumps(message, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            async with write_lock:
                if process_dead or proc.stdin is None or proc.stdin.is_closing():
                    return
                try:
                    proc.stdin.write(data)
                    await proc.stdin.drain()
                except Exception:
                    process_dead = True

        async def handle_call(message: dict[str, Any]) -> None:
            req_id = message.get("id")
            try:
                if ctx.calls >= MAX_TOOL_CALLS:
                    raise ToolError(
                        f"nested tool call limit reached ({MAX_TOOL_CALLS})"
                    )
                ctx.calls += 1
                args = message.get("args")
                if not isinstance(args, dict):
                    raise ToolError("call arguments must be a dict")
                value = await self._invoke_tool(
                    state,
                    message.get("name"),
                    args,
                )
                await send({"id": req_id, "ok": True, "value": value})
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 错误通过协议回给脚本
                await send(
                    {"id": req_id, "ok": False, "error": str(exc)}
                )

        startup_deadline = time.monotonic() + max(10.0, float(timeout_s))
        script_deadline: float | None = None
        try:
            await send(
                {
                    "source": source,
                    "catalog": catalog,
                    "timeout": timeout_s,
                }
            )
            while True:
                now = time.monotonic()
                if script_deadline is None:
                    wait = startup_deadline - now
                    if wait <= 0:
                        return {
                            "ok": False,
                            "error": "Execute worker failed to start in time.",
                        }
                else:
                    wait = script_deadline - now
                    if wait <= 0:
                        return {
                            "ok": False,
                            "error": _timeout_message(timeout_s),
                        }
                try:
                    line = await asyncio.wait_for(
                        proc.stdout.readline(),
                        timeout=wait,
                    )
                except asyncio.TimeoutError:
                    if script_deadline is None:
                        return {
                            "ok": False,
                            "error": "Execute worker failed to start in time.",
                        }
                    return {
                        "ok": False,
                        "error": _timeout_message(timeout_s),
                    }
                if not line:
                    stderr_text = ""
                    try:
                        if proc.stderr is not None:
                            raw = await asyncio.wait_for(
                                proc.stderr.read(), timeout=1.0
                            )
                            stderr_text = raw.decode("utf-8", "replace").strip()
                    except Exception:
                        pass
                    detail = f": {stderr_text[:500]}" if stderr_text else ""
                    return {
                        "ok": False,
                        "error": (
                            "Execute worker exited unexpectedly "
                            f"(code {proc.returncode}){detail}"
                        ),
                    }
                try:
                    message = json.loads(line.decode("utf-8"))
                except (TypeError, ValueError) as exc:
                    return {
                        "ok": False,
                        "error": f"Execute worker sent invalid message: {exc}",
                    }
                if not isinstance(message, dict):
                    return {
                        "ok": False,
                        "error": "Execute worker sent invalid message.",
                    }
                kind = message.get("type")
                if kind == "ready":
                    script_deadline = time.monotonic() + timeout_s
                    continue
                if kind == "call":
                    task = asyncio.create_task(handle_call(message))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                    continue
                if kind == "result":
                    return {
                        "ok": bool(message.get("ok")),
                        "text": message.get("text"),
                        "error": message.get("error"),
                    }
                return {
                    "ok": False,
                    "error": f"Execute worker sent unknown message type {kind!r}.",
                }
        finally:
            for task in list(tasks):
                task.cancel()
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True),
                        timeout=2.0,
                    )
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass

    # ------------------------------------------------------------------ 主循环
    async def _invoke_tool(
        self,
        state: AgentState,
        name: Any,
        args: dict[str, Any],
    ) -> str:
        """在主事件循环上执行一次嵌套工具调用（校验、权限、机密中间件、执行）。

        调用前后向会话层上报 start / end 事件，让界面按普通工具调用展示，
        而不是额外渲染一个 Execute 包装层。
        """
        call_id = f"exec_{uuid.uuid4().hex[:12]}"
        display_name = str(name or "Tool")
        started = time.monotonic()
        self._emit_tool_event(
            "start",
            {
                "id": call_id,
                "name": display_name,
                "args": dict(args) if isinstance(args, dict) else {},
            },
        )
        final_text = ""
        ok = False
        result_state = "error"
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
                id=call_id,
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
                state_name = str(getattr(response.state, "value", response.state))
                result_state = state_name
                raise ToolError(
                    text or f"{name} failed ({state_name})"
                )
            ok = True
            result_state = "success"
            final_text = text
            return text
        except asyncio.CancelledError:
            final_text = "cancelled"
            result_state = "cancelled"
            raise
        except ToolError as exc:
            final_text = str(exc)
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转成脚本可见的 ToolError
            final_text = f"{name} failed: {exc}"
            raise ToolError(final_text) from exc
        finally:
            self._emit_tool_event(
                "end",
                {
                    "id": call_id,
                    "name": display_name,
                    "args": dict(args) if isinstance(args, dict) else {},
                    "ok": ok,
                    "state": result_state,
                    "result": final_text,
                    "elapsed": max(0.0, time.monotonic() - started),
                },
            )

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