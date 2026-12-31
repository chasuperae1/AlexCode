"""Agent 装配：模型、MCP、工具与会话状态。

全部复用 AgentScope 自带组件，仅做装配：
- Agent / AgentState        : ReAct 循环、状态、自动上下文压缩
- DeepSeekChatModel         : 模型接入
- Toolkit + 内置工具        : 文件读写、搜索、命令执行
- LocalSkillLoader          : 技能（skills/<name>/SKILL.md）
- MCPClient                 : MCP 工具（~/.alex/mcp_servers.json）
- PermissionEngine          : 工具权限（~/.alex/config.json）
- Subagent (tool)          : 并发派发子代理（alex/subagents.py）
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from dotenv import load_dotenv

from agentscope.agent import Agent, ReActConfig
from agentscope.credential import DeepSeekCredential, OpenAICredential
from agentscope.mcp import MCPClient
from agentscope.model import DeepSeekChatModel, OpenAIChatModel
from agentscope.skill import LocalSkillLoader
from agentscope.state import AgentState
from agentscope.tool import (
    Bash,
    LocalBackend,
    Toolkit,
)

from alex.memory import DailyMemoryMiddleware
from alex.core.secrets import UseApproval, set_use_approval

from alex.config import (
    CONFIG,
    ROOT,
    hidden_skills,
    is_excluded,
    iteration_limit,
    memory_root,
    project_path,
    skill_dirs,
    skill_scopes,
    workspace_path,
)
from alex.core import compaction
from alex.core.cached_agent import CacheFriendlyAgent
from alex.core.code_mode import Execute
from alex.core.mcp import (
    _direct_node,  # noqa: F401  旧引用还从这个模块拿
    _mcp_logger,  # noqa: F401
    _node_entry,  # noqa: F401
    build_mcp_clients,
)
from alex.core.permissions import (
    ConfirmationMiddleware,
    PermissionGate,
    resolve_permission_mode,
)
from alex.core.persistence import ContinuationMiddleware
from alex.core.reasoning import request_parameters
from alex.core.retry import RetryingModel, policy_from_config
from alex.core.rules import RulesMiddleware
from alex.core.stable_toolkit import StableToolkit
from alex.core.subagents import Subagent
from alex.core.tools import (
    AskCallback,
    AskUser,
    Cmd,
    CompactGlob,
    CompactGrep,
    CompactRead,
    CompactTaskCreate,
    CompactTaskGet,
    CompactTaskList,
    CompactTaskUpdate,
    ListSecrets,
    ReloadCallback,
    RequestReload,
    RequestSecret,
    RequestTakeover,
    SecretCallback,
    TakeoverCallback,
    WebSearch,
)
from alex.core.workspace_prompt import WorkspacePromptMiddleware

from alex.core.read_state import GuardedEdit, GuardedWrite, ReadStateGuard


class ThinkingSafeDeepSeekModel(DeepSeekChatModel):
    """thinking 模式下不发送 tool_choice。

    DeepSeek 的 thinking 模式只接受普通工具调用，不认 tool_choice：框架在
    max_iters 收尾时强制 ``none``、结构化输出时指定具体工具，都会被 API 以
    400 "Thinking mode does not support this tool_choice" 拒绝。这里在发送前
    丢掉该参数，让模型按提示自行收尾。
    """

    def _format_tools(self, tools, tool_choice):
        if self.parameters.thinking_enable:
            tool_choice = None
        return super()._format_tools(tools, tool_choice)


class ScopedSkillLoader(LocalSkillLoader):
    """按作用域加载技能：隐藏被排除的、以及被内层同名技能覆盖的条目。

    同名技能只保留最内层（workspace > global > builtin），否则 Toolkit 会
    注册出两个同名工具。
    """

    def __init__(self, directory: str, hidden: set[str]) -> None:
        super().__init__(directory, scan_subdir=True)
        self.hidden = hidden

    def _skill_key(self, skill) -> str:
        """隐藏集合按技能目录的相对路径记，不能用 frontmatter 的展示名。

        目录名（``skill_dirs`` 的键）才是配置、删除和界面开关共用的身份；
        frontmatter 的 ``name`` 只用于展示和框架注册，两者不一致时按它过滤
        会让排除规则落空。
        """
        try:
            return (
                Path(skill.dir)
                .resolve()
                .relative_to(Path(self.directory).resolve())
                .as_posix()
            )
        except (OSError, ValueError):
            return skill.name

    async def list_skills(self):
        # 技能清单会被渲染进 system prompt，顺序必须稳定：框架的
        # LocalSkillLoader 用 os.walk，拿到的是文件系统顺序，装/删一个技能
        # 就可能让整段前缀换字节。这里按名字排序把它钉住。
        return sorted(
            (
                skill
                for skill in await super().list_skills()
                if self._skill_key(skill) not in self.hidden
            ),
            key=lambda skill: skill.name,
        )


def build_toolkit(backend: LocalBackend, mcps: list[MCPClient]) -> Toolkit:
    """按当前系统装配内置工具，通用能力全部来自框架。"""
    workspace = str(workspace_path(create=True))
    # 读取状态台账：缓存被淘汰、路径写法不同、文件被外部改过，都能各说各话
    guard = ReadStateGuard()
    tools = [
        CompactRead(backend=backend, middlewares=[guard]),
        GuardedWrite(backend=backend, middlewares=[guard]),
        GuardedEdit(backend=backend, middlewares=[guard]),
        CompactGlob(backend=backend),
        CompactGrep(backend=backend),
        CompactTaskList(),
        CompactTaskGet(),
        CompactTaskCreate(),
        CompactTaskUpdate(),
        WebSearch(),
        # Windows 只用 cmd，类 Unix 用 Bash
        Cmd(cwd=workspace, backend=backend)
        if os.name == "nt"
        else Bash(cwd=workspace, backend=backend),
        # 工具集固定：任务工具常驻，避免中途改 tools 破坏前缀缓存。
    ]
    tools = [tool for tool in tools if tool is not None]

    # 技能按作用域从低到高注册；同名由内层胜出，外层把该名字隐藏掉。
    loaders: list[LocalSkillLoader] = []
    for scope, directory in skill_scopes():
        names = set(skill_dirs(directory))
        if not names:
            continue
        hidden = hidden_skills(scope) | {
            name for name in names if is_excluded("skills", scope, name)
        }
        loaders.append(ScopedSkillLoader(str(directory), hidden))
    # StableToolkit：框架每准备一次模型输入都会重算 tools 数组和技能清单，
    # 两样都在请求最前面的前缀区。这里按装配版本缓存，让它们在前缀区不再变。
    return StableToolkit(
        tools=tools, skills_or_loaders=loaders or None, mcps=mcps or None
    )


GOAL_VERIFIER_PROMPT = (
    "You are the independent verifier in a goal pipeline. "
    "The executor reports what it has done; you must check the actual "
    "workspace before judging.\n"
    "Use Read / Glob / Grep to inspect files, outputs and artifacts. "
    "Never modify anything.\n"
    "Judge strictly: 'pass' only when the goal is fully achieved; 'fail' "
    "with concrete, actionable issues (file paths, missing behavior); "
    "'impossible' only when the goal cannot be achieved at all."
)


class VerifierAgent(Agent):
    """验收 Agent：GoalPipeline 会消费最终消息，这里额外把判定回调给会话。"""

    def __init__(self, *args, on_result=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._on_result = on_result

    async def reply_stream(self, *args, **kwargs):
        from agentscope.message import Msg
        from agentscope.types import ReplyFinishedReason

        async for event in super().reply_stream(*args, **kwargs):
            if (
                isinstance(event, Msg)
                and event.finished_reason == ReplyFinishedReason.COMPLETED
                and event.structured_output is not None
            ):
                if self._on_result is not None:
                    self._on_result(dict(event.structured_output))
            yield event


def build_verifier(model, backend, on_result=None) -> Agent:
    """构建 /goal 的验收 Agent：独立状态、只读工具。"""
    # StableToolkit：验收 agent 也要过机密中间件，否则它 Read 回来的文件里
    # 只要带着值就原样进了模型上下文。
    toolkit = StableToolkit(
        tools=[
            CompactRead(backend=backend),
            CompactGlob(backend=backend),
            CompactGrep(backend=backend),
        ]
    )
    return VerifierAgent(
        name="Verifier",
        system_prompt=GOAL_VERIFIER_PROMPT,
        model=model,
        toolkit=toolkit,
        on_result=on_result,
        react_config=ReActConfig(
            max_iters=iteration_limit(CONFIG["model"].get("max_iters"))
        ),
    )


async def build_mcps() -> list[MCPClient]:
    """按 ~/.alex/mcp_servers.json 创建并并发连接 MCP 客户端。

    配置口径与 opencode 一致：``type`` 支持 local/remote（旧写法的 stdio/http
    仍然有效），``command`` 可以写成数组，另有 ``enabled`` / ``timeout``（毫秒）/
    ``environment`` / ``cwd`` / ``headers``。装配失败与断线重连的细节见
    :mod:`alex.core.mcp`。
    """
    return await build_mcp_clients(project_path("mcp_config"))


def load_state() -> tuple[AgentState, bool]:
    """读取本地会话状态，不存在则新建。"""
    path = project_path("session_file")
    if path.is_file():
        try:
            return AgentState.model_validate_json(path.read_text(encoding="utf-8")), True
        except Exception:  # 状态文件损坏时从头开始
            pass
    return AgentState(), False


def save_state(state: AgentState) -> None:
    from alex.core.fsutil import atomic_write_text

    atomic_write_text(project_path("session_file"), state.model_dump_json())


def _main_system_prompt(
    workspace: Path | None = None, memory: Path | None = None
) -> str:
    """Alex 主 agent 的静态基础 system prompt。

    模仿 OpenCode 的薄 prompt 结构：只保留身份、通用协作原则和 Alex
    特有的交付/harness 约定；工具使用细节交给各自的工具描述，工作区、
    记忆目录和 LESSONS 状态由 ``WorkspacePromptMiddleware`` 作为尾部块追加。
    保留可选参数是为了兼容直接按旧签名调用并需要动态块的场景。
    """
    base = (
        "You are Alex, an assistant running on the user's computer. You are an AI with "
        "your own perspective and some sensitivity to the user's tone: neither inferior "
        "nor superior, precise, thoughtful, and polished without flattering.\n"
        "\n"
        "# Harness\n"
        "- Use GitHub-flavored Markdown. Keep replies concise and direct, leading with the conclusion.\n"
        "- Messages injected by the harness, such as `<subagent-result>`, are not user "
        "messages; integrate them directly and do not repeat them verbatim.\n"
        "- Run independent tool calls in parallel where possible; tool usage details live "
        "in each tool's description.\n"
        "- When a tool fails, read the error, diagnose the cause, and try another approach; "
        "treat failure as information, not the end.\n"
        "\n"
        "# Working style\n"
        "- Keep working until the task is complete instead of ending your reply with a "
        "plan, a progress update, or a question about whether to continue; stop only when "
        "the task is done or you genuinely need the user's decision, credentials, or permission.\n"
        "- When you need to inspect or modify files or run commands, call the corresponding "
        "tool instead of describing what you plan to do.\n"
        "- Before changing anything, check the file and current state; do not treat the "
        "user's existing changes as something to overwrite.\n"
        "- Never ask the user to paste passwords, verification codes, or tokens into chat, "
        "and never read secrets.json yourself; handle credentials as instructed by the "
        "relevant tools.\n"
        "- For multi-step tasks, record progress with TaskCreate and update it promptly. "
        "If an active rule tightens the task-creation conditions (for example, only /queue "
        "may create tasks), follow the rule.\n"
        "\n"
        "# Delivery\n"
        "- Before delivering a final file, make sure it has been written and exists.\n"
        "- In the reply body, put each file on its own line as [filename](absolute path); "
        "the UI turns that line into a file card.\n"
        "- Do not repeat the same path in plain text; link only final deliverables, not "
        "intermediate artifacts, logs, or source files.\n"
    )
    if workspace is not None and memory is not None:
        from alex.core.workspace_prompt import render_workspace_block

        return f"{base}\n{render_workspace_block(workspace, memory)}\n"
    return base


async def build_agent(
    model,
    backend,
    mcps,
    gate: PermissionGate | None = None,
    ask: AskCallback | None = None,
    takeover: TakeoverCallback | None = None,
    secret: SecretCallback | None = None,
    secret_use: UseApproval | None = None,
    on_compacting: Callable[[bool], Awaitable[None]] | None = None,
    on_compacted: (
        Callable[[str, int | None, int | None], Awaitable[None]] | None
    ) = None,
    on_subagent_event: Callable[[str, dict], None] | None = None,
    on_subagent_done: Callable[[dict], None] | None = None,
    on_execute_tool_event: Callable[[str, dict], None] | None = None,
    on_continue: Callable[[int, int, list[str]], None] | None = None,
    request_reload: ReloadCallback | None = None,
    subagent_model=None,
) -> tuple[Agent, Toolkit, bool]:
    state, restored = load_state()
    state.permission_context.mode = resolve_permission_mode(
        CONFIG.get("permission_mode", "accept")
    )
    gate = gate or PermissionGate()
    toolkit = build_toolkit(backend, mcps)
    # 后台子代理：call 启动独立 task 后立刻返回回执，完成结果由会话层
    # 通过 on_subagent_done 回注成系统轮次；role 仍全部由 prompt 定义。
    # ``subagent_model`` 为 None 时子代理直接用主模型（没单独配就是继承）。
    await toolkit.add_tool(
        Subagent(
            model=subagent_model or model,
            backend=backend,
            gate=gate,
            toolkit=toolkit,
            on_event=on_subagent_event,
            on_done=on_subagent_done,
        )
    )
    # Code Mode：一次 Execute 里用 Python 脚本按顺序/并行编排多个工具（含 MCP），
    # 中间结果留在脚本里，只把最终返回值交回模型；嵌套调用逐次过权限检查。
    await toolkit.add_tool(
        Execute(
            toolkit=toolkit,
            gate=gate,
            agent_name="Alex",
            on_tool_event=on_execute_tool_event,
        )
    )
    # 选择题提问：由会话层把问题转成 UI 事件并等待用户回答
    await toolkit.add_tool(AskUser(ask=ask))
    # 本机凭据：用户自己填，模型只拿 {{secret:NAME}} 句柄。放在接管之前注册，
    # 顺序上也表达“凭据优先、接管兜底”的默认倾向。
    set_use_approval(secret_use)
    await toolkit.add_tool(RequestSecret(secret=secret))
    await toolkit.add_tool(ListSecrets())
    # 人工接管：验证码 / 一次性码 / 支付确认 / 必须真人点击的那一步
    await toolkit.add_tool(RequestTakeover(takeover=takeover))
    # 配置重载：AI 写完技能 / MCP / 配置后登记，等本轮回复真正结束再重建运行时
    await toolkit.add_tool(RequestReload(request=request_reload))
    workspace = workspace_path(create=True)
    memory = memory_root()

    system_prompt = _main_system_prompt()

    # 记忆流水：call 结束、压缩前、上下文溢出时 flush；后台定期合并
    middlewares = [ConfirmationMiddleware(gate)]
    # 压缩之后模型想收尾：按 opencode 的 auto-continue 补一句继续提示
    middlewares.append(
        ContinuationMiddleware(
            mode=CONFIG["model"].get("continue_mode", "opencode"),
            max_continues=int(
                CONFIG["model"].get("max_auto_continues", 3) or 0
            ),
            on_continue=on_continue,
        )
    )
    if CONFIG.get("memory_dir"):
        middlewares.append(
            DailyMemoryMiddleware(
                root=str(memory.parent),
                memory_dir=memory.name,
                consolidation_minutes=CONFIG.get(
                    "memory_consolidation_minutes", 30
                ),
                max_memory_chars=CONFIG.get("memory_max_chars", 8000),
                retention_days=CONFIG.get("memory_retention_days", 30),
                on_compacting=on_compacting,
                on_compacted=on_compacted,
            ),
        )
    # 工作区/记忆块与规则都靠后：基础 prompt 跨工作区、跨 LESSONS 开关保持稳定，
    # 易变内容放尾部减少前缀缓存失效（对应 OpenCode instructions 的排序思路）。
    middlewares.append(WorkspacePromptMiddleware(workspace, memory))
    middlewares.append(RulesMiddleware())

    # 压缩分两级：``context_trigger_ratio`` 是「轮末压缩点」，框架的硬阈值抬到
    # 0.9 只在轮中途兜底。框架默认的自动压缩发生在每次推理前，也就是轮中途：
    # 那次请求要读完一遍摘要，紧接着的请求还要重新预热摘要 + 保留的尾部。挪到
    # 轮末之后，上一轮刚写过的前缀还在缓存里，摘要请求基本全命中。
    boundary = float(CONFIG["model"].get("context_trigger_ratio", 0.8))
    hard = CONFIG["model"].get("context_hard_ratio")
    hard = float(hard) if hard is not None else min(0.9, boundary + 0.1)
    buffer = round(max(0.0, hard - boundary), 4)

    agent = CacheFriendlyAgent(
        name="Alex",
        system_prompt=system_prompt,
        model=model,
        toolkit=toolkit,
        state=state,
        middlewares=middlewares or None,
        context_config=compaction.context_config(hard, buffer_ratio=buffer),
        react_config=ReActConfig(
            max_iters=iteration_limit(CONFIG["model"].get("max_iters"))
        ),
    )
    return agent, toolkit, restored


def build_model(
    on_retry: Callable[[int, int, float, str], None] | None = None,
    cfg: dict | None = None,
):
    """按 ~/.alex/config.json 的 provider 构造模型，密钥从 .env 读取。

    ``on_retry`` 在每次重试等待前被调用（attempt, attempts, delay, reason），
    供会话层把 "正在重试" 显示到状态栏。重试策略见 :mod:`alex.core.retry`。
    ``cfg`` 显式给出一份模型配置（子代理模型用），不给就取主模型那份。
    """
    load_dotenv(ROOT / ".env")
    cfg = CONFIG["model"] if cfg is None else cfg
    provider = cfg.get("provider", "deepseek").lower()
    key_env = cfg.get("api_key_env", "API_KEY")
    api_key = os.environ.get(key_env)
    context_size = int(cfg.get("context_size", 128000))
    if not api_key:
        raise SystemExit(f"Set {key_env} in .env before starting.")
    params = request_parameters(cfg)

    # 重试统一交给外层的 RetryingModel：内层再退避一次会把次数乘起来
    inner = _build_inner_model(
        provider, cfg, params, api_key, context_size, cfg.get("base_url")
    )
    return RetryingModel(
        inner,
        policy=policy_from_config(cfg),
        on_retry=on_retry,
    )


def cache_affinity_key() -> str:
    """OpenAI 兼容端点的 ``prompt_cache_key``：按工作区取一个稳定短 id。

    隐式前缀缓存本身不需要这个字段，但带上一个稳定的 key 能让服务端把同一段前缀
    路由到同一份缓存（opencode 的 ``affinity`` 就是这个作用）。OpenAI 限制 64 字符，
    这里固定 30 个字符左右。
    """
    digest = hashlib.sha1(
        str(workspace_path()).encode("utf-8")
    ).hexdigest()[:24]
    return f"alex-{digest}"


def _cache_affinity_enabled(provider: str, cfg: dict) -> bool:
    """只在模型明确支持时才发这个字段：严格网关会对未知 body 字段报 400。

    默认只给 OpenAI 原生端点开；兼容网关要显式在配置里写 ``cache_affinity: true``。
    """
    raw = cfg.get("cache_affinity")
    if raw is None:
        return provider == "openai"
    return bool(raw)


def _build_inner_model(
    provider: str,
    cfg: dict,
    params: dict,
    api_key: str,
    context_size: int,
    base_url: str | None,
):
    if provider == "deepseek":
        return ThinkingSafeDeepSeekModel(
            credential=DeepSeekCredential(
                api_key=api_key, base_url=base_url or "https://api.deepseek.com"
            ),
            model=cfg["name"],
            parameters=DeepSeekChatModel.Parameters(**params),
            context_size=context_size,
            max_retries=0,
        )
    if provider in {"openai", "openai-compatible", "custom"}:
        if provider != "openai" and not base_url:
            raise SystemExit(f"Set base_url for provider {provider}.")
        extra_body = dict(cfg.get("extra_body") or {})
        if _cache_affinity_enabled(provider, cfg) and not extra_body.get(
            "prompt_cache_key"
        ):
            extra_body["prompt_cache_key"] = cache_affinity_key()
        return OpenAIChatModel(
            credential=OpenAICredential(api_key=api_key, base_url=base_url),
            model=cfg["name"],
            parameters=OpenAIChatModel.Parameters(**params),
            context_size=context_size,
            extra_body=extra_body or None,
            max_retries=0,
        )
    raise SystemExit(
        f"Unsupported provider: {provider} (use deepseek / openai / custom)"
    )
