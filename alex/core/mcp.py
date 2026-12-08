"""MCP 装配：按 opencode 的配置口径连接 MCP 服务器。

配置写在 ``config/mcp_servers.json`` 的 ``mcpServers`` 下，三种写法都认：

- 旧写法（stdio）: ``{"type": "stdio", "command": "npx", "args": [...]}``
- opencode local : ``{"type": "local", "command": ["npx", "-y", "pkg"], "environment": {...}, "cwd": "."}``
- opencode remote: ``{"type": "remote", "url": "...", "headers": {...}}``

公共字段：

- ``enabled``：``false`` 时整个服务器跳过，不报错。
- ``timeout``：毫秒，默认 30000，同时用作连接/工具调用的上限。
- ``disable_tools`` / ``enable_tools``：工具级过滤，沿用旧语义。

这里额外做两件框架没做的事：连接失败按名字记下来给 UI 看；stdio 管道断了之后
自动重连一次再重试工具调用，不必等 ``/reload``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentscope.mcp import HttpMCPConfig, MCPClient, StdioMCPConfig
from pydantic import PrivateAttr

DEFAULT_TIMEOUT_MS = 30_000
"""与 opencode 的 ``mcp.timeout`` 默认值一致（毫秒）。"""


def _mcp_logger() -> logging.Logger:
    """MCP 启停日志：写到数据根的 logs/mcp.log，避免 TUI 下 stderr 不可用时丢失报错。"""
    from alex.config import data_path

    logger = logging.getLogger("alex.mcp")
    if not logger.handlers:
        path = data_path("logs", "mcp.log")
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.WARNING)
        logger.propagate = False
    return logger


def _node_entry(package: str) -> Path | None:
    """已全局安装的 npm 包入口文件；未安装返回 None。"""
    appdata = os.environ.get("APPDATA")
    roots = [Path("/usr/local/lib/node_modules")]
    if appdata:
        roots.insert(0, Path(appdata) / "npm" / "node_modules")
    for root in roots:
        manifest = root / package / "package.json"
        if not manifest.is_file():
            continue
        try:
            bin_field = json.loads(manifest.read_text(encoding="utf-8")).get("bin")
        except (OSError, ValueError):
            continue
        entry = (
            bin_field
            if isinstance(bin_field, str)
            else next(iter((bin_field or {}).values()), None)
        )
        if entry:
            return (root / package / entry).resolve()
    return None


def _direct_node(command: str, args: list[str]) -> tuple[str, list[str]] | None:
    """把 ``npx -y <pkg>`` 换成 ``node <entry>``。

    npx 每次启动都要向 registry 解析版本（约 2s），全局装过包后
    直接拉起入口文件可以把这段时间省掉。
    """
    if Path(command).name.lower() not in {"npx", "npx.cmd"}:
        return None
    for index, arg in enumerate(args):
        if arg.startswith("-"):
            continue
        entry = _node_entry(arg)
        if entry is None:
            return None
        return "node", [str(entry), *args[index + 1:]]
    return None


@dataclass(frozen=True)
class McpFailure:
    """一个没能启动的 MCP 服务器；UI 用它解释"为什么少了工具"。"""

    name: str
    error: str


_FAILURES: list[McpFailure] = []


def last_failures() -> list[McpFailure]:
    """最近一次装配中启动失败的服务器。"""
    return list(_FAILURES)


def _timeout_seconds(raw: Any) -> float:
    """``timeout`` 按毫秒解析（opencode 口径），非法值退回默认。"""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_MS / 1000
    if value <= 0:
        return DEFAULT_TIMEOUT_MS / 1000
    return value / 1000


def _kind(raw: Any) -> str:
    """把 opencode 的 local/remote 与旧写法的 stdio/http 归一到两种类型。"""
    kind = str(raw or "stdio").strip().lower()
    if kind in {"local", "stdio", "stdio_mcp"}:
        return "stdio"
    if kind in {"remote", "http", "http_mcp", "sse", "streamable-http"}:
        return "http"
    raise ValueError(f"unknown MCP type {raw!r}; use local/remote/stdio/http")


def _env(raw: Any) -> dict[str, str] | None:
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("environment must be an object")
    return {str(key): str(value) for key, value in raw.items()}


def build_client(name: str, raw: dict) -> MCPClient | None:
    """按配置造一个客户端（不连接）；``enabled: false`` 返回 None。"""
    if not isinstance(raw, dict):
        raise ValueError("server config must be an object")
    if raw.get("enabled", True) is False:
        return None

    cfg = dict(raw)
    cfg.pop("enabled", None)
    kind = _kind(cfg.pop("type", None))
    timeout = _timeout_seconds(cfg.pop("timeout", None))
    disable_tools = cfg.pop("disable_tools", None)
    enable_tools = cfg.pop("enable_tools", None)
    # opencode 的 OAuth 走浏览器授权 + 本地 token 存储，Alex 还没做这一步；
    # 认这个键但只提示，别让配置直接报错。
    if cfg.pop("oauth", None) is not None:
        _mcp_logger().warning(
            "MCP %s: oauth is not supported yet; use headers", name
        )

    if kind == "stdio":
        command = cfg.pop("command", None)
        args = cfg.pop("args", None)
        if isinstance(command, (list, tuple)):
            parts = [str(part) for part in command]
            if not parts:
                raise ValueError("command is empty")
            command = parts[0]
            if args is None:
                args = parts[1:]
        else:
            command = str(command or "")
            args = [str(arg) for arg in (args or [])]
        if not command:
            raise ValueError("command is required for a local MCP server")
        direct = _direct_node(command, args)
        if direct is not None:
            command, args = direct
        env = _env(cfg.pop("environment", None) or cfg.pop("env", None))
        cwd = cfg.pop("cwd", None)
        config = StdioMCPConfig(
            command=command,
            args=args,
            env=env,
            cwd=str(cwd) if cwd else None,
            encoding_error_handler=str(
                cfg.pop("encoding_error_handler", "replace")
            ),
        )
        stateful = True
    else:
        url = str(cfg.pop("url", "") or "")
        if not url:
            raise ValueError("url is required for a remote MCP server")
        headers = cfg.pop("headers", None)
        if headers is not None and not isinstance(headers, dict):
            raise ValueError("headers must be an object")
        config = HttpMCPConfig(
            url=url,
            headers={str(k): str(v) for k, v in (headers or {}).items()} or None,
            timeout=timeout,
        )
        stateful = False

    unknown = sorted(cfg)
    if unknown:
        _mcp_logger().warning(
            "MCP %s: ignoring unknown keys %s", name, ", ".join(unknown)
        )

    return ResilientMCPClient(
        name=name,
        is_stateful=stateful,
        mcp_config=config,
        disable_tools=disable_tools,
        enable_tools=enable_tools,
        execution_timeout=timeout,
    )


_RECONNECT_LOCKS: dict[str, asyncio.Lock] = {}


class ResilientMCPClient(MCPClient):
    """stdio 管道断掉之后自动重连一次，而不是让后面每个工具调用都失败。"""

    # 工具表快照：框架每次准备模型输入（以及每次工具调用判定可用性）都会调
    # list_raw_tools，而有状态连接的父类实现是每次真发一遍 tools/list。只要服务
    # 端返回的顺序或集合抖一下，请求最前面的 tools 数组就变，前缀缓存当场作废；
    # 掉线那一次还会让该服务的工具整体消失、恢复后再出现，等于失效两次。
    _raw_snapshot: list[Any] | None = PrivateAttr(default=None)
    _raw_snapshot_generation: int = PrivateAttr(default=0)

    async def list_raw_tools(self):
        """给框架一份钉住顺序和集合的工具表。

        只在三种情况下重拉：服务端主动通告 ``tools/list_changed``（父类会把
        ``_tool_list_generation`` 加一）、重连成功、调用方显式 ``reload_tools``。
        重拉失败保留旧快照——工具调用本身已有重连兜底，没必要为了列举失败去
        牺牲整段前缀。
        """
        generation = self._tool_list_generation
        if (
            self._raw_snapshot is not None
            and self._raw_snapshot_generation == generation
        ):
            return self._raw_snapshot
        try:
            raw = await super().list_raw_tools()
        except Exception as exc:
            if self._raw_snapshot is not None:
                _mcp_logger().warning(
                    "MCP %s: relisting tools failed (%s); keeping the %d "
                    "cached declaration",
                    self.name,
                    _describe(exc),
                    len(self._raw_snapshot),
                )
                return self._raw_snapshot
            raise
        snapshot = sorted(raw, key=lambda item: str(getattr(item, "name", "")))
        self._raw_snapshot = snapshot
        self._raw_snapshot_generation = self._tool_list_generation
        return snapshot

    def reload_tools(self) -> None:
        """丢掉快照，下一次列举重新拉一遍（配置重载、手动刷新时用）。"""
        self._tool_list_generation += 1
        self._raw_snapshot = None

    async def reconnect(self) -> None:
        """关掉旧连接再连一次；并发调用共用同一把锁。"""
        lock = _RECONNECT_LOCKS.setdefault(self.name, asyncio.Lock())
        async with lock:
            try:
                await self.close()
            except Exception:  # 旧连接已经半死，关不掉也要继续连新的
                pass
            await self.connect()
            self.reload_tools()
            _mcp_logger().warning("MCP %s: reconnected", self.name)

    async def get_tool(self, name: str):
        inner = await super().get_tool(name)
        return _ResilientTool(self, name, inner)

    async def resolve_tool(self, name: str):
        """重连之后重新拿一遍工具包装；单独抽出来是为了可测试。"""
        return await MCPClient.get_tool(self, name)


class _ResilientTool:
    """给单个 MCP 工具套一层：失败时重连再重试一次，其余行为全部透传。"""

    def __init__(self, client: ResilientMCPClient, raw_name: str, inner: Any):
        self._client = client
        self._raw_name = raw_name
        self.inner = inner

    def __getattr__(self, item: str) -> Any:
        return getattr(object.__getattribute__(self, "inner"), item)

    async def __call__(self, **kwargs: Any) -> Any:
        try:
            return await self.inner(**kwargs)
        except Exception as exc:
            # 工具不存在是配置问题，重连救不回来；无状态连接本来每次新建，
            # 也不需要重连。
            if isinstance(exc, ValueError) or not self._client.is_stateful:
                raise
            _mcp_logger().warning(
                "MCP %s: tool %r failed (%s: %s); reconnecting once",
                self._client.name,
                self._raw_name,
                type(exc).__name__,
                exc,
            )
            await self._client.reconnect()
            fresh = await self._client.resolve_tool(self._raw_name)
            return await fresh(**kwargs)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


async def build_mcp_clients(path: Path) -> list[MCPClient]:
    """并发启动配置里的每个 MCP 服务器；单个失败只记录、不拖垮整轮。"""
    _FAILURES.clear()
    if not path.is_file():
        return []
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get(
            "mcpServers", {}
        )
    except (OSError, ValueError) as exc:
        _FAILURES.append(McpFailure("<config>", f"cannot read {path}: {exc}"))
        return []

    async def start(name: str, raw: Any) -> tuple[str, MCPClient | None, str | None]:
        try:
            client = build_client(name, raw)
        except Exception as exc:
            return name, None, _describe(exc)
        if client is None:
            return name, None, None  # enabled: false
        if client.is_stateful:
            try:
                await client.connect()
            except Exception as exc:
                return name, None, _describe(exc)
        return name, client, None

    results = await asyncio.gather(
        *(start(name, cfg) for name, cfg in servers.items()),
        return_exceptions=True,
    )
    clients: list[MCPClient] = []
    for name, result in zip(servers, results):
        if isinstance(result, BaseException):
            _FAILURES.append(McpFailure(name, _describe(result)))
            continue
        _, client, error = result
        if client is not None:
            clients.append(client)
        elif error is not None:
            _FAILURES.append(McpFailure(name, error))
    for failure in _FAILURES:
        _mcp_logger().error(
            "MCP server %s failed to start: %s", failure.name, failure.error
        )
    return clients
