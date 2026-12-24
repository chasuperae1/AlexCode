"""子代理：主代理按需派发的独立 Agent。

设计约定：
- 只有一个通用类型：角色和任务全部由主代理在 ``prompt`` 里定义。
- 每次派发都新建独立的 ``AgentState`` 与工具实例，上下文互不共享；
  模型、backend、rules、skills 与 MCP 客户端复用主代理的配置。
- 派发是非阻塞的：``Subagent.call`` 创建后台 task 后立刻返回回执，主 Agent
  可以继续当前回合；子代理结束后由会话层把完整结果作为系统轮次回注。
- 工具仍标记为 concurrency-safe：同一轮里的多个 ``Subagent`` 调用可以并发
  启动，没有代码层面的数量上限。
- 子代理工具集里没有 ``Subagent``，因此最多两层：主代理 + 一层子代理。

本模块只组合 AgentScope 的 ``Agent`` / ``Toolkit``，不修改框架源码。
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from agentscope.agent import ReActConfig
from agentscope.message import TextBlock, UserMsg
from agentscope.permission import (
    PermissionBehavior,
    PermissionDecision,
)
from agentscope.state import AgentState
from agentscope.tool import (
    Bash,
    Edit,
    Glob,
    Read,
    Toolkit,
    ToolBase,
    ToolChunk,
    Write,
)
from agentscope.tool._response import ToolResultState

from alex.config import (
    CONFIG,
    data_path,
    iteration_limit,
    lessons_enabled,
    subagent_model_cfg,
    workspace_path,
)
from alex.core.cached_agent import CacheFriendlyAgent
from alex.core.code_mode import Execute
from alex.core.compaction import context_config
from alex.core.permissions import (
    ConfirmationMiddleware,
    PermissionGate,
    resolve_permission_mode,
)
from alex.core.rules import RulesMiddleware
from alex.core.stable_toolkit import StableToolkit
from alex.core.tool_chunks import error_chunk
from alex.core.tools import Cmd, CompactGrep, WebSearch

# 当前正在执行的子代理：权限确认据此把请求归属到具体子代理。
# 每个子代理调用都在独立 task 里执行，ContextVar 天然按调用隔离。
CURRENT_SUBAGENT: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "alex_current_subagent", default=None
)


def current_subagent() -> dict | None:
    """返回当前 task 正在执行的子代理信息（没有则返回 None）。"""
    return CURRENT_SUBAGENT.get()


# 运行中的子代理 task：一行事件流里可以按 id 单独取消，互不牵连。
# task 句柄只在创建它的 loop 里有效，因此取用必须在同一进程（daemon）内。
_RUNNING: dict[str, asyncio.Task[Any]] = {}


def running_subagents() -> list[str]:
    """当前还在跑的子代理 id，按开始顺序。"""
    return [sid for sid, task in _RUNNING.items() if not task.done()]


def cancel_subagent(subagent_id: str) -> bool:
    """取消一个后台子代理；返回是否真的发出取消。

    只取消这一个 task：其它后台子代理和主对话都不受影响。被取消的子代理
    不会把结果回注给主会话，避免用户按 stop 后反而唤醒主代理。
    """
    task = _RUNNING.get(str(subagent_id or ""))
    if task is None or task.done():
        return False
    task.cancel()
    return True


class _DeltaCoalescer:
    """把子代理的正文/思考增量攒 80ms 再发，避免事件风暴。"""

    def __init__(self, emit: Callable[[str, dict], None]) -> None:
        self._emit = emit
        self._buffers: dict[str, str] = {}
        self._handle: asyncio.TimerHandle | None = None

    def add(self, channel: str, delta: str) -> None:
        if not delta:
            return
        self._buffers[channel] = self._buffers.get(channel, "") + delta
        if self._handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush()
            return
        self._handle = loop.call_later(0.08, self.flush)

    def flush(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if not self._buffers:
            return
        pending, self._buffers = self._buffers, {}
        for channel, text in pending.items():
            self._emit("subagent_delta", {"channel": channel, "delta": text})


# 子代理能用的工具：完整读写 + 命令执行 + 联网检索
SUBAGENT_TOOLS = (
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "WebSearch",
    "Shell",
)


def _make_tool(name: str, backend, workspace: str) -> ToolBase | None:
    """按名称创建子代理可用的框架工具。"""
    if name == "Read":
        return Read(backend=backend)
    if name == "Write":
        return Write(backend=backend)
    if name == "Edit":
        return Edit(backend=backend)
    if name == "Glob":
        return Glob(backend=backend)
    if name == "Grep":
        return CompactGrep(backend=backend)
    if name == "WebSearch":
        return WebSearch()
    if name == "Shell":
        if os.name == "nt":
            return Cmd(cwd=workspace, backend=backend)
        return Bash(cwd=workspace, backend=backend)
    return None


def build_subagent_tools(
    backend,
    workspace: str | os.PathLike[str],
) -> list[ToolBase]:
    """构建子代理工具集；这里永远不包含 ``Subagent``。"""
    workspace = os.fspath(workspace)
    tools = [_make_tool(name, backend, workspace) for name in SUBAGENT_TOOLS]
    return [tool for tool in tools if tool is not None]


def _system_prompt(
    workspace,
    has_skills: bool = False,
    has_mcp: bool = False,
) -> str:
    """子代理的 system prompt：只放跨派发不变的内容。

    ``description`` 是每次调用都不同的短标签，曾经插在这里的第二行，导致每个
    子代理的 system prompt 在约第 40 个 token 处就分叉，后面几千 token 的规则和
    技能清单永远拿不到缓存复用。现在它跟着任务正文走首条 user 消息，system 对
    同一套装配（同工作区、同技能、同规则）逐字节一致。
    """
    parts = [
        "You are a subagent dispatched by Alex.",
        "Your role and task are defined by the parent agent in the first "
        "user message; follow it exactly.",
        f"Workspace: {workspace}",
        "You have full tool access: read, write, edit and search files, run "
        "commands, and search the web. Prefer dedicated tools over shell "
        "commands.",
        "You are a leaf agent: you cannot ask the user questions and you "
        "cannot delegate to another agent. Just do the work.",
        "Finish with one final message containing the result the parent "
        "needs: concrete findings, file paths and any changes you made. "
        "Skip progress narration.",
    ]
    if has_skills:
        parts.append(
            "Skills are available through the Skill tool. When the task "
            "matches a skill, load it before doing specialized work."
        )
    if has_mcp:
        parts.append(
            "MCP tools from the configured servers are available alongside "
            "the built-in tools; use them when the task needs them."
        )
    if not lessons_enabled():
        parts.append(
            "LESSONS.md is disabled in Settings: do not read, search, or "
            "update it."
        )
    # 规则不放这里：框架会把技能清单追加在 system 之后，规则必须排在它后面，
    # 否则改规则会连带技能清单失效。子代理同样用 RulesMiddleware 补最后一段。
    return "\n".join(parts)


class Subagent(ToolBase):
    """派发一个独立子代理处理自包含的子任务。"""

    name: str = "Subagent"
    description: str = """Dispatch an isolated sub agent to complete one delegated task.

Each call creates a fresh agent with its own context and full tools. You define
its role entirely in `prompt`; there are no predefined agent types. It cannot
see this conversation.

The call starts the sub agent in the background and returns immediately with an
id. It does not wait for the result. Continue with non-overlapping work, or
finish your reply; the session will later send you a `<subagent-result>` message
with its final text. Do not poll, sleep, or duplicate the delegated work.

Call this tool several times in one reply to run sub agents concurrently — one
fresh instance per call — so give each independent task its own call and put
role, goal and output format in the prompt.

Use for independent, self-contained subtasks that would flood this conversation,
or parallel work that does not depend on itself. Do not use for one-step work,
for anything needing back-and-forth with the user, or for work you cannot fully
specify in a single prompt; sub agents are leaves and cannot delegate further.
"""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "Short (3-6 words) label for the subtask.",
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Complete, self-contained instructions, including the "
                    "role the sub agent should play. It cannot see the "
                    "current conversation."
                ),
            },
        },
        "required": ["prompt"],
    }
    # 多个调用会被框架放进同一个并发批次（asyncio.gather）
    is_concurrency_safe: bool = True
    is_read_only: bool = False
    is_external_tool: bool = False
    is_state_injected: bool = False

    def __init__(
        self,
        model,
        backend,
        gate: PermissionGate | None = None,
        toolkit: Toolkit | None = None,
        on_event: Callable[[str, dict], None] | None = None,
        on_done: Callable[[dict], None] | None = None,
    ) -> None:
        super().__init__()
        self._model = model
        self._backend = backend
        # 与主代理共用同一套确认逻辑和“总是允许”规则
        self._gate = gate or PermissionGate()
        # 复用主代理 toolkit 的 skills / MCP 配置，子代理因此拥有同样能力
        self._toolkit = toolkit
        # 子代理生命周期/流式事件回调；由会话层接进事件总线
        self._on_event = on_event or (lambda _kind, _data: None)
        # 完成回调：只在本任务成功/失败时触发；取消不触发，避免 stop 后唤醒主代理。
        self._on_done = on_done or (lambda _data: None)

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        # 派发本身不是文件修改或危险命令，不需要确认；
        # 子代理内部的写文件/危险命令仍由同一个 gate 逐一确认。
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Subagent dispatch is allowed.",
            decision_reason="Subagent internals are permission-checked separately",
        )

    async def call(
        self,
        prompt: str = "",
        description: str = "",
    ) -> ToolChunk:
        prompt = (prompt or "").strip()
        if not prompt:
            return error_chunk(
                "`prompt` is required: define the sub agent's role and the "
                "full task."
            )
        description = (description or "").strip()
        subagent_id = f"sa_{uuid.uuid4().hex[:8]}"
        label = description or "Subagent"
        task_hint = next(
            (line.strip() for line in prompt.splitlines() if line.strip()), ""
        )[:160]
        started = time.monotonic()
        # 子代理可能有自己的模型（/submodel）；没配就是主模型
        model_name = str(subagent_model_cfg().get("name", "") or "")

        def emit(kind: str, data: dict) -> None:
            self._on_event(kind, {"id": subagent_id, **data})

        emit(
            "subagent_start",
            {
                "label": label,
                "description": task_hint,
                "model": model_name,
                "prompt": prompt[:2000],
                "started_at": started,
            },
        )
        progress: dict[str, int] = {"steps": 0}
        begun = {"value": False}
        # 真正的执行放到独立 task 里，call 立刻返回回执，主 ReAct 循环
        # 不用等子代理跑完就能继续下一轮推理。task 引用放在 _RUNNING 里，
        # 面板的 stop 按钮仍可按 id 单独取消。
        task = asyncio.create_task(
            self._run_background(
                subagent_id,
                label,
                description,
                prompt,
                started,
                progress,
                emit,
                begun,
            )
        )
        _RUNNING[subagent_id] = task

        def stopped_before_start(done_task: asyncio.Task) -> None:
            # create_task 后任务还没被调度就被 stop：协程体不会执行，
            # 这里补一条 interrupted 终态，UI 不会永远停在 running。
            if done_task.cancelled() and not begun["value"]:
                emit(
                    "subagent_end",
                    {
                        "state": "interrupted",
                        "seconds": time.monotonic() - started,
                        "steps": int(progress.get("steps") or 0),
                        "error": "stopped by user",
                    },
                )
                if _RUNNING.get(subagent_id) is done_task:
                    _RUNNING.pop(subagent_id, None)

        task.add_done_callback(stopped_before_start)
        return ToolChunk(
            content=[
                TextBlock(
                    text=(
                        f"Subagent started in the background: {label} "
                        f"(id: {subagent_id}).\n"
                        "It runs independently; do not wait, poll, sleep, or "
                        "duplicate its work. Continue with non-overlapping work "
                        "or finish your reply. When it finishes, the session "
                        "will deliver a <subagent-result> message."
                    )
                )
            ],
            state=ToolResultState.SUCCESS,
        )

    async def _run_background(
        self,
        subagent_id: str,
        label: str,
        description: str,
        prompt: str,
        started: float,
        progress: dict[str, int],
        emit: Callable[[str, dict], None],
        begun: dict[str, bool],
    ) -> None:
        """在后台跑完一个子代理，结束时把完整结果交给会话层。"""
        begun["value"] = True
        token = CURRENT_SUBAGENT.set({"id": subagent_id, "label": label})
        try:
            text, steps = await self._run(description, prompt, emit, progress)
        except asyncio.CancelledError:
            # 用户 stop / 会话收尾取消：只更新 UI 终态，不回注主代理。
            emit(
                "subagent_end",
                {
                    "state": "interrupted",
                    "seconds": time.monotonic() - started,
                    "steps": int(progress.get("steps") or 0),
                    "error": "stopped by user",
                },
            )
            return
        except Exception as exc:  # 模型/工具异常交给主代理处理
            seconds = time.monotonic() - started
            emit(
                "subagent_end",
                {
                    "state": "failed",
                    "seconds": seconds,
                    "steps": int(progress.get("steps") or 0),
                    "error": str(exc),
                },
            )
            self._notify_done(
                {
                    "id": subagent_id,
                    "label": label,
                    "description": description,
                    "state": "failed",
                    "error": str(exc),
                    "seconds": seconds,
                    "steps": int(progress.get("steps") or 0),
                    "finished_at": time.monotonic(),
                }
            )
            return
        finally:
            current = asyncio.current_task()
            if current is not None and _RUNNING.get(subagent_id) is current:
                _RUNNING.pop(subagent_id, None)
            CURRENT_SUBAGENT.reset(token)

        seconds = time.monotonic() - started
        transcript = write_subagent_transcript(subagent_id, label, prompt, text)
        emit(
            "subagent_end",
            {
                "state": "completed",
                "seconds": seconds,
                "steps": steps,
                "result": text[:2000],
            },
        )
        self._notify_done(
            {
                "id": subagent_id,
                "label": label,
                "description": description,
                "state": "completed",
                "result": text or "(subagent returned no text)",
                "seconds": seconds,
                "steps": steps,
                "transcript": str(transcript) if transcript else "",
                "finished_at": time.monotonic(),
            }
        )

    def _notify_done(self, data: dict) -> None:
        try:
            self._on_done(data)
        except Exception:
            # 回调属于会话层，不能因为回调异常丢掉子代理的终态事件
            pass

    async def _run(
        self,
        description: str,
        prompt: str,
        emit: Callable[[str, dict], None],
        progress: dict[str, int],
    ) -> tuple[str, int]:
        from agentscope.event import (
            TextBlockDeltaEvent,
            ThinkingBlockDeltaEvent,
            ToolCallDeltaEvent,
            ToolCallStartEvent,
            ToolResultEndEvent,
        )
        from agentscope.message import Msg

        from alex.core.tool_output import (
            FILE_TOOLS,
            PATCH_TOOLS,
            SHELL_TOOLS,
            change_diff,
            command_of,
            cwd_of,
            parse_args,
            plain_script_error,
            read_before,
            result_text,
            shell_summary,
            tool_summary,
            tool_text,
        )

        workspace = workspace_path(create=True)
        basic = (
            self._toolkit.tool_groups[0]
            if self._toolkit is not None
            else None
        )
        loaders = list(basic.skills_or_loaders) if basic is not None else []
        mcps = list(basic.mcps) if basic is not None else []
        toolkit = StableToolkit(
            tools=build_subagent_tools(self._backend, workspace),
            skills_or_loaders=loaders or None,
            mcps=mcps or None,
        )
        await toolkit.add_tool(
            Execute(
                toolkit=toolkit,
                gate=self._gate,
                agent_name="subagent",
                on_tool_event=lambda phase, data: handle_nested(phase, data),
            )
        )
        state = AgentState()
        state.permission_context.mode = resolve_permission_mode(
            CONFIG.get("permission_mode", "accept")
        )
        model_cfg = subagent_model_cfg()
        # 子代理没有"轮末"可挂，压缩仍然留在推理前；图片裁剪照样用滞回，
        # 它和主 agent 共用同一份 agent 子类。上下文比例跟子代理模型走：
        # 单独配了一个上下文窗口更小的模型时，阈值不能沿用主模型的。
        agent = CacheFriendlyAgent(
            name="subagent",
            system_prompt=_system_prompt(
                workspace, bool(loaders), bool(mcps)
            ),
            model=self._model,
            toolkit=toolkit,
            state=state,
            middlewares=[
                ConfirmationMiddleware(self._gate),
                RulesMiddleware(),
            ],
            context_config=context_config(
                model_cfg.get("context_trigger_ratio", 0.8)
            ),
            react_config=ReActConfig(
                max_iters=iteration_limit(
                    model_cfg.get("subagent_max_iters", model_cfg.get("max_iters"))
                ),
            ),
        )
        # 任务标签跟正文一起进首条 user 消息：system prompt 只放跨派发不变的内容，
        # 否则每次派发的前缀都不同（见 _system_prompt 的说明）。
        instruction = (
            f"Task label: {description}\n\n{prompt}" if description else prompt
        )
        msg = UserMsg(name="user", content=instruction)
        coalescer = _DeltaCoalescer(emit)
        text_parts: list[str] = []
        tool_started: dict[str, float] = {}
        tool_names: dict[str, str] = {}
        tool_args: dict[str, str] = {}
        tool_before: dict[str, tuple[str, str] | None] = {}
        tool_briefed: set[str] = set()
        steps = 0
        final_text = ""
        nested_total = 0
        nested_failed = 0
        execute_baselines: dict[str, tuple[int, int]] = {}

        def capture(tool_call_id: str) -> None:
            """参数拼完、工具还没执行时读原文，结束时才能还原 diff。"""
            name = tool_names.get(tool_call_id, "")
            if name not in PATCH_TOOLS or tool_call_id in tool_before:
                return
            args = parse_args(tool_args.get(tool_call_id, ""))
            if not args:
                return
            tool_before[tool_call_id] = read_before(workspace, str(
                args.get("file_path") or args.get("path") or ""
            ).strip())

        def announce_target(tool_call_id: str) -> None:
            """参数拼齐后把目标补进运行中的那一行：子页也能看到读了什么。"""
            name = tool_names.get(tool_call_id, "")
            if name not in FILE_TOOLS or tool_call_id in tool_briefed:
                return
            args = parse_args(tool_args.get(tool_call_id, ""))
            if not args:
                return
            target, _detail = tool_summary(name, args, workspace=workspace)
            if not target:
                return
            tool_briefed.add(tool_call_id)
            emit(
                "subagent_tool",
                {
                    "call_id": tool_call_id,
                    "name": name,
                    "phase": "label",
                    "state": "running",
                    "elapsed": 0.0,
                    "target": target,
                },
            )

        def handle_nested(phase: str, data: dict) -> None:
            """Execute 里的嵌套调用按普通工具事件上报，不展示外层包装。"""
            nonlocal steps, nested_total, nested_failed
            call_id = str(data.get("id") or "")
            if not call_id:
                return
            name = str(data.get("name") or "Tool")
            args = data.get("args") if isinstance(data.get("args"), dict) else {}
            if phase == "start":
                nested_total += 1
                tool_started[call_id] = time.monotonic()
                tool_names[call_id] = name
                tool_args[call_id] = json.dumps(args, ensure_ascii=False)
                capture(call_id)
                steps += 1
                progress["steps"] = steps
                emit(
                    "subagent_tool",
                    {
                        "call_id": call_id,
                        "name": name,
                        "phase": "start",
                        "state": "running",
                        "elapsed": 0.0,
                    },
                )
                if name in FILE_TOOLS:
                    target, _detail = tool_summary(name, args, workspace=workspace)
                    if target:
                        tool_briefed.add(call_id)
                        emit(
                            "subagent_tool",
                            {
                                "call_id": call_id,
                                "name": name,
                                "phase": "label",
                                "state": "running",
                                "elapsed": 0.0,
                                "target": target,
                            },
                        )
                return
            if phase != "end":
                return
            ok = bool(data.get("ok"))
            if not ok:
                nested_failed += 1
            state = str(data.get("state") or ("success" if ok else "error"))
            elapsed = float(data.get("elapsed") or 0.0)
            tool_started.pop(call_id, None)
            tool_names.pop(call_id, None)
            tool_args.pop(call_id, None)
            tool_briefed.discard(call_id)
            text = str(data.get("result") or "")
            payload: dict[str, Any] = {
                "call_id": call_id,
                "name": name,
                "phase": "end",
                "state": state,
                "elapsed": elapsed,
                "ok": ok,
            }
            if name in FILE_TOOLS:
                payload["text"] = tool_text(
                    name,
                    name,
                    args,
                    ok=ok,
                    state=state,
                    elapsed=elapsed,
                    result=text,
                    workspace=workspace,
                )
            elif name in SHELL_TOOLS:
                payload.update(shell_summary(text, ok))
                payload["command"] = command_of(args)
                payload["cwd"] = cwd_of(args)
                payload["tool"] = name
            elif name in PATCH_TOOLS:
                before = tool_before.pop(call_id, None)
                diff = change_diff(name, args, before)
                if diff:
                    payload["diff"] = diff
                    payload["path"] = str(
                        args.get("file_path") or args.get("path") or ""
                    ).strip()
            if not ok and text:
                payload["error"] = text.strip()[:400]
            emit("subagent_tool", payload)

        def handle(event: Any) -> None:
            nonlocal steps, final_text
            if isinstance(event, TextBlockDeltaEvent):
                text_parts.append(event.delta)
                coalescer.add("text", event.delta)
            elif isinstance(event, ThinkingBlockDeltaEvent):
                coalescer.add("thinking", event.delta)
            elif isinstance(event, ToolCallDeltaEvent):
                tool_args[event.tool_call_id] = (
                    tool_args.get(event.tool_call_id, "") + event.delta
                )
                if tool_names.get(event.tool_call_id) == "Execute":
                    return
                capture(event.tool_call_id)
                announce_target(event.tool_call_id)
            elif isinstance(event, ToolCallStartEvent):
                tool_started[event.tool_call_id] = time.monotonic()
                tool_names[event.tool_call_id] = event.tool_call_name
                if event.tool_call_name == "Execute":
                    execute_baselines[event.tool_call_id] = (
                        nested_total,
                        nested_failed,
                    )
                    return
                steps += 1
                progress["steps"] = steps
                emit(
                    "subagent_tool",
                    {
                        "call_id": event.tool_call_id,
                        "name": event.tool_call_name,
                        "phase": "start",
                        "state": "running",
                        "elapsed": 0.0,
                    },
                )
            elif isinstance(event, ToolResultEndEvent):
                state = getattr(event.state, "value", event.state)
                elapsed = time.monotonic() - tool_started.pop(
                    event.tool_call_id, time.monotonic()
                )
                name = tool_names.pop(event.tool_call_id, "Tool")
                ok = str(state) == "success"
                args = parse_args(tool_args.pop(event.tool_call_id, ""))
                tool_briefed.discard(event.tool_call_id)
                payload: dict[str, Any] = {
                    "call_id": event.tool_call_id,
                    "name": name,
                    "phase": "end",
                    "state": str(state),
                    "elapsed": elapsed,
                    "ok": ok,
                }
                text = result_text(getattr(agent.state, "context", None), event.tool_call_id)
                if name in FILE_TOOLS:
                    # 与主区同一份文案：路径与行段、/pattern/ 与命中数写在行里
                    payload["text"] = tool_text(
                        name,
                        name,
                        args,
                        ok=ok,
                        state=str(state),
                        elapsed=elapsed,
                        result=text,
                        workspace=workspace,
                    )
                if name == "Execute":
                    _base_total, base_failed = execute_baselines.pop(
                        event.tool_call_id, (0, 0)
                    )
                    tool_args.pop(event.tool_call_id, None)
                    raw_error = text or result_text(
                        getattr(agent.state, "context", None),
                        event.tool_call_id,
                    )
                    duplicate_child_error = (
                        nested_failed - base_failed > 0
                        and (
                            not raw_error.strip()
                            or raw_error.lstrip().startswith("ToolError")
                        )
                    )
                    if not ok and not duplicate_child_error:
                        message = plain_script_error(raw_error or "Script failed")
                        emit(
                            "subagent_tool",
                            {
                                "call_id": event.tool_call_id,
                                "name": "Error",
                                "phase": "end",
                                "state": "error",
                                "elapsed": elapsed,
                                "ok": False,
                                "text": message,
                            },
                        )
                    return
                if name in SHELL_TOOLS:
                    payload.update(shell_summary(text, ok))
                    payload["command"] = command_of(args)
                    payload["cwd"] = cwd_of(args)
                    payload["tool"] = name
                elif name in PATCH_TOOLS:
                    before = tool_before.pop(event.tool_call_id, None)
                    diff = change_diff(name, args, before)
                    if diff:
                        payload["diff"] = diff
                        payload["path"] = str(
                            args.get("file_path") or args.get("path") or ""
                        ).strip()
                if not ok and text:
                    # 失败原因单独带出：普通工具行之外还能看一行错因
                    payload["error"] = text.strip()[:400]
                emit("subagent_tool", payload)
            elif isinstance(event, Msg):
                content = event.get_text_content()
                if content:
                    final_text = content

        try:
            async for event in agent.reply_stream(msg, yield_final_msg=True):
                if not isinstance(
                    event, (TextBlockDeltaEvent, ThinkingBlockDeltaEvent)
                ):
                    coalescer.flush()
                handle(event)
        finally:
            # 取消 / 异常时也要把已积累的增量发出去，正文不丢半句
            coalescer.flush()
        return (final_text or "".join(text_parts)).strip(), steps


def write_subagent_transcript(
    subagent_id: str, label: str, prompt: str, text: str
) -> Path | None:
    """子代理完整正文落盘：事件里只传摘要，长输出不进协议。"""
    directory = data_path("subagents")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        body = [
            f"# {label}",
            "",
            "## Task",
            "",
            prompt,
            "",
            "## Result",
            "",
            text,
        ]
        path = directory / f"{subagent_id}.md"
        path.write_text("\n".join(body), encoding="utf-8")
        # 只保留最近 60 份，避免无限堆积
        entries = sorted(
            directory.glob("sa_*.md"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale in entries[60:]:
            try:
                stale.unlink()
            except OSError:
                pass
        return path
    except OSError:  # 落盘失败不影响子代理结果
        return None
