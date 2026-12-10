"""Agent 会话内核分包：工作区与模型：重载配置、切换工作区/模型/权限、读取 diff。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any


from alex.config import (
    CONFIG,
    LOCKED_SKILLS,
    memory_root,
    project_path,
    reload_config,
    save_config,
    set_workspace_override,
    split_key,
    toggle_key,
    workspace_path,
)
from alex.core import delegation, reasoning
from alex.core.mcp import last_failures
from alex.core.snapshots import SnapshotStore

from alex.session.common import (
    SessionError,
)


class WorkspaceMixin:
    """工作区与模型：重载配置、切换工作区/模型/权限、读取 diff。"""

    async def reload(self) -> dict[str, Any]:
        if self._busy:
            raise SessionError("busy", "a reply is still running")
        from alex.core.agent import build_agent, build_mcps, build_model
        from alex.core.tools import TrackedLocalBackend

        await self._stop_meta_refresh()
        self._stats_epoch += 1
        refreshed = False
        try:
            reload_config()
            for client in self.mcps:
                if client.is_stateful and client.is_connected:
                    await client.close()
            model = build_model(on_retry=self._on_model_retry)
            self._model = model
            backend = TrackedLocalBackend(workdir=str(workspace_path(create=True)))
            self._backend = backend
            self.mcps = await build_mcps()
            self.agent, self.toolkit, _ = await build_agent(
                model, backend, self.mcps, gate=self._permission_gate, ask=self._ask_user,
                takeover=self._request_takeover,
                on_compacting=self._notify_compacting,
                on_compacted=self._on_compacted,
                on_subagent_event=self._on_subagent_event,
                on_continue=self._on_continue_requested,
            )
            await self._update_meta()
            refreshed = True
            return {
                "mcp_servers": len(self.mcps),
                "mcp_failed": [item.name for item in last_failures()],
                "model": CONFIG["model"]["name"],
            }
        finally:
            self._resume_meta_refresh()
            if not refreshed:
                # 失败/取消后旧任务已停，允许新代际重新采样；成功则由上面的
                # _update_meta 发布一次即可。
                self._refresh_meta_soon()

    async def change_workspace(self, raw: str) -> dict[str, Any]:
        if self._revert is not None:
            raise SessionError(
                "not_ready", "Commit the revert before changing workspace"
            )
        if self._busy:
            raise SessionError("busy", "a reply is still running")
        from alex.core.agent import build_agent, build_model, save_state
        from alex.core.tools import TrackedLocalBackend

        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = workspace_path() / target
        old = CONFIG.get("workdir")
        try:
            target = target.resolve()
            target.mkdir(parents=True, exist_ok=True)
            if not target.is_dir():
                raise NotADirectoryError(target)
        except OSError as exc:
            raise SessionError("internal", f"Cannot use workspace: {exc}") from exc
        CONFIG["workdir"] = str(target)
        save_config()
        # 进程被钉在某个工作区时，切换要同步覆盖值，否则 workspace_path()
        # 仍然返回旧目录，快照与会话目录会算错。
        set_workspace_override(target)
        await self._stop_meta_refresh()
        self._stats_epoch += 1
        refreshed = False
        try:
            save_state(self.agent.state)
            model = build_model(on_retry=self._on_model_retry)
            self._model = model
            backend = TrackedLocalBackend(workdir=str(target))
            self._backend = backend
            self.agent, self.toolkit, _ = await build_agent(
                model, backend, self.mcps, gate=self._permission_gate, ask=self._ask_user,
                takeover=self._request_takeover,
                on_compacting=self._notify_compacting,
                on_compacted=self._on_compacted,
                on_subagent_event=self._on_subagent_event,
                on_continue=self._on_continue_requested,
            )
            store = SnapshotStore(target)
            self._snapshots = store
            self._last_tree = None
            self._checkpoints = list(store.checkpoints)
            self.emit("checkpoints", {"checkpoints": [asdict(i) for i in self._checkpoints]})
            # 会话按工作区隔离：历史跟着换成新工作区那一份，别把上一个
            # 工作区的对话带进来
            self.history = self._restore_history(
                self._history_from_state(self.agent.state)
            )
            self._subagents = {}
            self.stream_text = ""
            self.thinking = ""
            self._pending_ask = None
            self._ask_future = None
            self.emit(
                "history_reset",
                {
                    **self._history_view(),
                    "checkpoints": [asdict(i) for i in self._checkpoints],
                },
            )
            self._refresh_tasks()
            await self._update_meta()
            refreshed = True
            return {"workspace": str(target)}
        except Exception as exc:
            CONFIG["workdir"] = old
            # 覆盖值也要跟着退回：它决定 workspace_path()/session_dir() 算哪个
            # 目录，只回滚配置会让内存与磁盘指向两个不同工作区
            set_workspace_override(old)
            save_config()
            raise SessionError("internal", f"Workspace switch failed: {exc}") from exc
        finally:
            self._resume_meta_refresh()
            if not refreshed:
                self._refresh_meta_soon()

    async def clear_memory(self) -> None:
        from alex.memory import clear_memory, find_memory_middleware

        try:
            middleware = find_memory_middleware(self.agent)
            if middleware is not None:
                await middleware.clear()
            else:
                await asyncio.to_thread(clear_memory, memory_root())
        except Exception as exc:
            raise SessionError("internal", f"Clear memory failed: {exc}") from exc

    async def set_permission_mode(self, mode: str) -> None:
        from alex.core.permissions import resolve_permission_mode

        CONFIG["permission_mode"] = mode
        save_config()
        if self.agent is not None:
            self.agent.state.permission_context.mode = resolve_permission_mode(mode)
        await self._update_meta()

    def subagent_catalog(self) -> list[dict[str, Any]]:
        """给 /subagent 弹窗使用的三档派发策略。"""
        return delegation.catalog()

    async def set_subagent_level(self, level: str) -> dict[str, Any]:
        """切档只写配置：策略句在本轮用户消息末尾，不需要重建 agent。"""
        item = delegation.resolve_level(level)
        if item is None:
            available = ", ".join(row["id"] for row in delegation.LEVELS)
            raise SessionError(
                "not_ready",
                f"Unknown sub-agent level {level}; choose one of: {available}",
            )
        CONFIG[delegation.CONFIG_KEY] = item["id"]
        save_config()
        await self._update_meta()
        return {"id": item["id"], "label": item["label"]}

    async def model_catalog(self) -> list[dict[str, Any]]:
        """给 /model 弹窗使用的模型与思考档位。"""
        current_name = CONFIG["model"]["name"]
        saved = CONFIG.get("reasoning_choices", {}) or {}
        items: list[dict[str, Any]] = []
        for profile in CONFIG.get("model_profiles", []):
            name = str(profile.get("name", ""))
            if not name:
                continue
            is_current = name == current_name
            cfg = CONFIG["model"] if is_current else profile
            preferred = None if is_current else saved.get(name)
            items.append(
                {
                    "name": name,
                    "current": is_current,
                    "levels": list(reasoning.levels_of(cfg)),
                    "level": reasoning.resolve_level(cfg, preferred),
                }
            )
        return items

    async def switch_model(
        self, name: str, reasoning_level: str | None = None
    ) -> dict[str, Any]:
        profiles = {p["name"]: p for p in CONFIG.get("model_profiles", [])}
        if name not in profiles:
            raise SessionError(
                "not_ready",
                f"Unknown model {name}; available: {', '.join(profiles) or 'none'}",
            )
        # 深拷贝，避免把 current 写回 model_profiles
        profile = json.loads(json.dumps(profiles[name]))
        profile.setdefault("vision", False)
        levels = reasoning.levels_of(profile)
        if reasoning_level is not None and reasoning_level not in levels:
            raise SessionError(
                "not_ready",
                f"Unknown reasoning level {reasoning_level} for {name}; "
                f"available: {', '.join(levels) or 'none'}",
            )
        saved = CONFIG.get("reasoning_choices", {}) or {}
        level = reasoning.resolve_level(
            profile, reasoning_level or saved.get(name)
        )
        if name == CONFIG["model"]["name"]:
            current = reasoning.current_level(CONFIG["model"])
            if reasoning_level is None or reasoning_level == current:
                return {"model": name, "changed": False, "reasoning": current}
        if self._busy:
            raise SessionError("busy", "a reply is still running")
        from alex.core.agent import build_agent, build_model
        from alex.core.tools import TrackedLocalBackend

        # 先把候选配置写进内存并组装运行时组件，成功后再统一提交（落盘）。
        # 组装失败就回滚内存：不能出现"配置文件已指向新模型、会话还是旧
        # agent"的半切换状态，用户下次启动也不该被这次失败带走
        before_model = json.loads(json.dumps(CONFIG["model"]))
        had_choices = "reasoning_choices" in CONFIG
        before_choices = json.loads(json.dumps(CONFIG.get("reasoning_choices", {})))

        def rollback() -> None:
            CONFIG["model"] = before_model
            if had_choices:
                CONFIG["reasoning_choices"] = before_choices
            else:
                CONFIG.pop("reasoning_choices", None)

        CONFIG["model"].pop("reasoning", None)
        CONFIG["model"].update(profile)
        if level is not None:
            setting = profile.get("reasoning")
            setting = dict(setting) if isinstance(setting, dict) else {}
            setting["current"] = level
            CONFIG["model"]["reasoning"] = setting
            CONFIG.setdefault("reasoning_choices", {})[name] = level
        await self._stop_meta_refresh()
        refreshed = False
        try:
            model = build_model(on_retry=self._on_model_retry)
            backend = TrackedLocalBackend(workdir=str(workspace_path(create=True)))
            agent, toolkit, _ = await build_agent(
                model, backend, self.mcps, gate=self._permission_gate, ask=self._ask_user,
                takeover=self._request_takeover,
                on_compacting=self._notify_compacting,
                on_compacted=self._on_compacted,
                on_subagent_event=self._on_subagent_event,
                on_continue=self._on_continue_requested,
            )
        except BaseException:
            rollback()
            raise
        # 组件都装配好了先落盘，再一次性接上：任何一步失败，运行中的
        # agent 和配置文件都停在旧模型上，不会出现两边指向不同版本
        try:
            save_config()
        except BaseException:
            rollback()
            raise
        self._backend = backend
        self.agent = agent
        self.toolkit = toolkit
        self._stats_epoch += 1
        try:
            await self._update_meta()
            refreshed = True
            return {"model": name, "changed": True, "reasoning": level}
        finally:
            self._resume_meta_refresh()
            if not refreshed:
                self._refresh_meta_soon()

    def set_visibility(self, kind: str, item: str, visible: bool) -> None:
        """切换条目可见性。``item`` 可以是 ``scope:name`` 复合键，也兼容裸名字。"""
        scope, name = split_key(item)
        key = toggle_key(scope, name)
        if kind == "skill":
            # 内置只读技能始终启用，拒绝任何关闭请求
            if scope == "builtin" or (not scope and name in LOCKED_SKILLS):
                return
            excluded = set(CONFIG.get("excluded_skills", []))
            if visible:
                excluded.discard(key)
            else:
                excluded.add(key)
            CONFIG["excluded_skills"] = sorted(excluded)
            save_config()
        elif kind == "rule":
            if scope == "builtin":
                return
            excluded = set(CONFIG.get("excluded_rules", []))
            if visible:
                excluded.discard(key)
            else:
                excluded.add(key)
            CONFIG["excluded_rules"] = sorted(excluded)
            save_config()
        else:
            path = project_path("mcp_config")
            data = json.loads(path.read_text(encoding="utf-8"))
            if kind == "server":
                server_cfg = data.get("mcpServers", {}).get(item, {})
                tools = self._mcp_tools_by_server.get(item, [])
                server_cfg["disable_tools"] = [] if visible else sorted(tools)
            else:
                server, tool = item.split("/", 1)
                server_cfg = data.get("mcpServers", {}).get(server, {})
                disabled = set(server_cfg.get("disable_tools", []))
                if visible:
                    disabled.discard(tool)
                else:
                    disabled.add(tool)
                server_cfg["disable_tools"] = sorted(disabled)
            path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    async def get_diff(self, exchange_id: int) -> dict[str, Any]:
        if self._snapshots is None:
            raise SessionError("not_ready", "snapshots are not available")
        checkpoint = next(
            (item for item in self._checkpoints if item.exchange_id == exchange_id),
            None,
        )
        if checkpoint is None:
            raise SessionError("not_ready", "no checkpoint for this exchange")
        try:
            text = await self._snapshots.diff_text(
                checkpoint.before, checkpoint.after
            )
        except Exception as exc:
            raise SessionError("internal", f"Cannot load diff: {exc}") from exc
        index = self._checkpoints.index(checkpoint)
        return {
            "text": text,
            "index": index,
            "prompt": checkpoint.prompt,
            "files": len(checkpoint.files),
            "additions": checkpoint.additions,
            "deletions": checkpoint.deletions,
        }


