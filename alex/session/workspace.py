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
    apply_workspace_model,
    apply_workspace_settings,
    config_snapshot,
    memory_root,
    model_cfg_from_profile,
    model_snapshot,
    mutate_workspace_settings,
    reload_config,
    restore_config,
    restore_model,
    save_config,
    save_workspace_model,
    set_workspace_override,
    split_key,
    toggle_key,
    update_workspace_settings,
    workspace_path,
)
from alex.core import delegation, reasoning
from alex.core.mcp import last_failures
from alex.core.snapshots import SnapshotStore, now_label

from alex.session.common import AUTO_FOLLOWUP, SessionError

RELOAD_FOLLOWUP_PROMPT = "continue where you left"


class WorkspaceMixin:
    """工作区与模型：重载配置、切换工作区/模型/权限、读取 diff。"""

    def _agent_callbacks(self) -> dict[str, Any]:
        """``build_agent`` 的会话层回调接线。

        首次启动、重建、清空会话和切换模型/工作区都走这一份，新增回调
        只改这里，避免某个装配入口漏传后工具在运行期才报“不可用”。
        """
        return {
            "gate": self._permission_gate,
            "ask": self._ask_user,
            "takeover": self._request_takeover,
            "secret": self._request_secret,
            "secret_use": self._approve_secret_use,
            "on_compacting": self._notify_compacting,
            "on_compacted": self._on_compacted,
            "on_subagent_event": self._on_subagent_event,
            "on_subagent_done": self._on_subagent_done,
            "on_execute_tool_event": self._on_execute_tool_event,
            "on_continue": self._on_continue_requested,
            "request_reload": self._request_reload,
        }

    async def _assemble_agent(self):
        """按当前内存配置装配运行时：主模型 + 子代理模型 + backend + agent。

        ``switch_model`` / ``switch_subagent_model`` / ``reload`` /
        ``change_workspace`` / ``_rebuild_agent`` / ``clear_session``
        共用这一条路径，任何一处失败都还没接上，调用方拿到异常后回滚内存即可。
        """
        from alex.core.agent import build_agent
        from alex.core.tools import TrackedLocalBackend

        model, sub_model = self._build_models()
        backend = TrackedLocalBackend(workdir=str(workspace_path(create=True)))
        agent, toolkit, _ = await build_agent(
            model,
            backend,
            self.mcps,
            subagent_model=sub_model,
            **self._agent_callbacks(),
        )
        return model, backend, agent, toolkit

    def _model_snapshot_guard(self):
        """拍一张主/子代理模型 + 思考档位的快照，并给一个回滚函数。

        切换模型的两个入口共用：装配失败/落盘失败时把内存（连同磁盘基线）
        整体退回，不会出现“配置指向新模型、跑的还是旧 agent”。
        """
        snapshot = model_snapshot()
        had_choices = "reasoning_choices" in CONFIG
        before_choices = json.loads(json.dumps(CONFIG.get("reasoning_choices", {})))

        def rollback() -> None:
            restore_model(snapshot)
            if had_choices:
                CONFIG["reasoning_choices"] = before_choices
            else:
                CONFIG.pop("reasoning_choices", None)

        return rollback

    @staticmethod
    def _validate_reload_config() -> None:
        """轻量预检：配置/技能写坏时当场报错，别等回复结束后才重载失败。"""
        from alex.config import mcp_config_path

        try:
            path = mcp_config_path()
        except Exception:
            return
        if not path.is_file():
            return
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid MCP config {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"MCP config {path} must contain a JSON object")
        servers = data.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"MCP config {path}: 'mcpServers' must be an object")
        for name, server in servers.items():
            if not isinstance(server, dict):
                raise ValueError(
                    f"MCP config {path}: server {name!r} must be an object"
                )

    def _request_reload(self, reason: str = "") -> bool:
        """RequestReload 工具的回调：先预检，再登记重载。"""
        if self._closed:
            return False
        self._validate_reload_config()
        self._reload_requested = True
        clean = " ".join(str(reason or "").split()).strip()[:200]
        if clean:
            self._reload_requested_reason = clean
        return True

    def _maybe_run_requested_reload(self) -> None:
        """会话真正空闲时调度待重载请求；队列/目标/收尾期间先保留标记。"""
        if self._closed:
            return
        if not self._reload_requested:
            # 没有重载请求时，这个调用点就是“会话刚空下来”的统一入口，
            # 把排队的后台子代理结果接上。
            self._schedule_subagent_result_dispatch()
            return
        if self._reload_task is not None and not self._reload_task.done():
            return
        if self._reloading or self._turn_open():
            return
        if self._goal_state is not None or self._goal_confirming:
            return
        self._reload_requested = False
        reason = self._reload_requested_reason
        self._reload_requested_reason = ""
        # 在任务真正跑起来前先占住空闲闸：否则 submit 可能抢在 reload 前
        # 开下一轮，和重建 agent / 关闭 MCP 并发。
        self._reloading = True
        self._set_busy(True)
        self._set_activity("Reloading…")
        self._reload_task = asyncio.create_task(
            self._run_requested_reload(reason)
        )

    async def _run_requested_reload(self, reason: str) -> None:
        self._set_busy(True)
        self._set_activity("Reloading…")
        result: dict[str, Any] | None = None
        error: Exception | None = None
        try:
            result = await self.reload()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = exc
        finally:
            self._set_activity("")
            self._reloading = False
            self._reload_task = None
            self._set_busy(False)
        if error is not None:
            self._notice(
                f"Auto reload failed: {error}",
                title="Reload failed",
                severity="error",
                timeout=8,
            )
        else:
            result = result if isinstance(result, dict) else {}
            failed = result.get("mcp_failed") or []
            suffix = f" · failed: {', '.join(str(x) for x in failed)}" if failed else ""
            text = (
                f"Reloaded: {result.get('mcp_servers', 0)} MCP server(s) · "
                f"model {result.get('model', '?')}{suffix}"
            )
            if reason:
                text += f" · {reason[:80]}"
            self._notice(text, title="Reloaded", timeout=4)
            if not self._closed:
                await self._continue_after_reload(result)
        if self._reload_requested and not self._closed:
            self._maybe_run_requested_reload()
        else:
            self._schedule_subagent_result_dispatch()

    async def _continue_after_reload(self, result: dict[str, Any]) -> None:
        """重载成功后自动续跑一轮；提示词固定且界面上不显示触发轮次。"""
        failed = result.get("mcp_failed") or []
        status = (
            f"{result.get('mcp_servers', 0)} MCP server(s) · "
            f"model {result.get('model', '?')}"
        )
        if failed:
            status += f" · failed: {', '.join(str(x) for x in failed)}"
        payload = {
            "label": "Post-reload continuation",
            "followup": RELOAD_FOLLOWUP_PROMPT,
            "trigger": "RequestReload",
            "status": status,
            "prompt": RELOAD_FOLLOWUP_PROMPT,
            "created_at": now_label(),
            "hidden": True,
        }
        try:
            await self.submit(
                RELOAD_FOLLOWUP_PROMPT,
                display=RELOAD_FOLLOWUP_PROMPT,
                kind=AUTO_FOLLOWUP,
                payload=payload,
            )
        except SessionError as exc:
            self._notice(
                f"Auto follow-up skipped: {exc}",
                title="Reload",
                severity="warning",
                timeout=6,
            )

    async def reload(self) -> dict[str, Any]:
        current = asyncio.current_task()
        if self._busy and current is not self._reload_task:
            raise SessionError("busy", "a reply is still running")
        if self._reloading and current is not self._reload_task:
            raise SessionError("busy", "a reload is already running")
        self._reloading = True
        try:
            return await self._reload_now()
        finally:
            self._reloading = False

    async def _reload_now(self) -> dict[str, Any]:
        from alex.core.agent import build_mcps

        # 重载会换掉 runtime：旧子代理持有的 model/backend/gate 不该继续跑，
        # 也不该在换完后把旧结果回注到新上下文。
        self._cancel_running_subagents()
        await self._stop_meta_refresh()
        self._stats_epoch += 1
        refreshed = False
        try:
            reload_config()
            # 重新读盘会丢掉本工作区自己的模型选择，读回来再套一次
            apply_workspace_model()
            # 同理，权限姿态/子代理强度/快照排除项也是工作区自己的
            apply_workspace_settings()
            await self._close_mcps()
            self.mcps = await build_mcps()
            model, backend, agent, toolkit = await self._assemble_agent()
            self._model = model
            self._backend = backend
            self.agent = agent
            self.toolkit = toolkit
            await self._update_meta()
            refreshed = True
            return {
                "mcp_servers": len(self.mcps),
                "mcp_failed": [item.name for item in last_failures()],
                "model": CONFIG["model"]["name"],
                # 三种状态分开报：这次只读了盘并装配运行时，没写配置，
                # 也没发过联网请求去验证密钥/端点。
                "written": False,
                "loaded": True,
                "verified": None,
            }
        finally:
            self._resume_meta_refresh()
            if not refreshed:
                # 失败/取消后旧任务已停，允许新代际重新采样；成功则由上面的
                # _update_meta 发布一次即可。
                self._refresh_meta_soon()

    # 关闭一个 MCP 客户端最多等这么久。agentscope 的 close() 只是等生命周期
    # 任务结束；stdio 服务端卡住时永远等不到管道 EOF，daemon 的事件循环会被
    # 它拖停，界面上看就是改完 MCP 设置整页卡住。
    _MCP_CLOSE_TIMEOUT = 5.0

    async def _close_mcps(self) -> list[str]:
        """关掉旧的 MCP 连接；关不掉的记日志后放弃，不阻塞重载。"""
        from alex.core.mcp import mcp_logger

        stuck: list[str] = []
        for client in self.mcps:
            if not (client.is_stateful and client.is_connected):
                continue
            try:
                await asyncio.wait_for(
                    client.close(), self._MCP_CLOSE_TIMEOUT
                )
            except asyncio.TimeoutError:
                stuck.append(client.name)
                mcp_logger().warning(
                    "MCP %s: close() timed out after %.0fs; dropping it",
                    client.name,
                    self._MCP_CLOSE_TIMEOUT,
                )
            except Exception as exc:
                stuck.append(client.name)
                mcp_logger().warning(
                    "MCP %s: close failed (%s)", client.name, exc
                )
        return stuck

    async def change_workspace(self, raw: str) -> dict[str, Any]:
        if self._revert is not None:
            raise SessionError(
                "not_ready", "Commit the revert before changing workspace"
            )
        if self._busy:
            raise SessionError("busy", "a reply is still running")
        from alex.core.agent import save_state

        self._cancel_running_subagents()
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
        # 模型选择跟着工作区走：切过去就用那个工作区自己的模型，没选过才回默认
        before_model = model_snapshot()
        apply_workspace_model()
        # 设置同理：权限姿态/子代理强度/排除项换一套，别把上一个项目的带过来
        apply_workspace_settings(target)
        await self._stop_meta_refresh()
        self._stats_epoch += 1
        refreshed = False
        try:
            save_state(self.agent.state)
            model, backend, agent, toolkit = await self._assemble_agent()
            self._model = model
            self._backend = backend
            self.agent = agent
            self.toolkit = toolkit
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
            self._reset_subagent_state()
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
            restore_model(before_model)
            # 设置也按旧工作区重算一遍，别让半个新工作区的权限姿态留在内存里
            apply_workspace_settings(old)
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

    def set_lessons_enabled(self, enabled: bool) -> dict[str, Any]:
        """开启或关闭当前工作区的 LESSONS.md 读取与自动更新。

        关掉时立即停掉正在跑的反思任务；已有文件不删除，后续由中间件和
        文件守卫按实时设置拒绝读取或写入。
        """
        enabled = bool(enabled)

        def mutate(state: dict) -> None:
            state["lessons_enabled"] = enabled

        self._save_workspace_settings(mutate, "lessons memory")
        if not enabled and self.agent is not None:
            from alex.memory import find_memory_middleware

            middleware = find_memory_middleware(self.agent)
            if middleware is not None:
                middleware.cancel_reflection()
        return {"enabled": enabled}

    def permission_mode(self) -> str:
        """本工作区生效的权限模式（``/permission`` 弹窗预选用）。"""
        return str(CONFIG.get("permission_mode", "accept"))

    async def set_permission_mode(self, mode: str) -> str:
        """权限模式跟着工作区走：改的是这个项目的设置，不动共享默认值。

        以前写共享 config.json，A 标签切 bypass 会让所有项目一起敞开；
        现在只落 ``sessions/<键>/settings.json``。
        """
        from alex.core.permissions import resolve_permission_mode

        update_workspace_settings({"permission_mode": mode})
        apply_workspace_settings()
        if self.agent is not None:
            self.agent.state.permission_context.mode = resolve_permission_mode(mode)
        await self._update_meta()
        return mode

    def subagent_catalog(self) -> list[dict[str, Any]]:
        """给 /subagent 弹窗使用的三档派发策略。"""
        return delegation.catalog()

    async def set_subagent_level(self, level: str) -> dict[str, Any]:
        """切档只写本工作区的设置：策略句在本轮用户消息末尾，不用重建 agent。"""
        item = delegation.resolve_level(level)
        if item is None:
            available = ", ".join(row["id"] for row in delegation.LEVELS)
            raise SessionError(
                "not_ready",
                f"Unknown sub-agent level {level}; choose one of: {available}",
            )
        update_workspace_settings({delegation.CONFIG_KEY: item["id"]})
        apply_workspace_settings()
        await self._update_meta()
        return {"id": item["id"], "label": item["label"]}

    def _catalog_model_items(
        self,
        current_cfg: dict[str, Any] | None,
        current_name: str,
        *,
        saved_for_current: bool,
    ) -> list[dict[str, Any]]:
        """按 ``model_profiles`` 生成弹窗条目，主模型与子代理模型共用。"""
        saved = CONFIG.get("reasoning_choices", {}) or {}
        items: list[dict[str, Any]] = []
        for profile in CONFIG.get("model_profiles", []):
            name = str(profile.get("name", ""))
            if not name:
                continue
            is_current = bool(current_name) and name == current_name
            cfg = current_cfg if is_current and current_cfg is not None else profile
            if is_current and not saved_for_current:
                preferred = None
            else:
                preferred = saved.get(name)
            items.append(
                {
                    "name": name,
                    "current": is_current,
                    "levels": list(reasoning.levels_of(cfg)),
                    "level": reasoning.resolve_level(cfg, preferred),
                }
            )
        return items

    def _resolve_switch_profile(
        self, name: str, reasoning_level: str | None
    ) -> tuple[dict[str, Any], str | None]:
        """校验目标模型与思考档位，返回深拷贝的 profile 和解析后的档位。"""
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
        return profile, level

    def _adopt_model_runtime(self, model, backend, agent, toolkit) -> None:
        """装配成功后一次性换上新的运行时组件。"""
        self._model = model
        self._backend = backend
        self.agent = agent
        self.toolkit = toolkit
        self._stats_epoch += 1

    async def model_catalog(self) -> list[dict[str, Any]]:
        """给 /model 弹窗使用的模型与思考档位。"""
        current_name = str(CONFIG["model"]["name"])
        return self._catalog_model_items(
            CONFIG["model"], current_name, saved_for_current=False
        )

    async def subagent_model_catalog(self) -> dict[str, Any]:
        """给 ``/submodel`` 弹窗：可选模型，外加“空调 = 继承主模型”那档。

        子代理模型是独立的一格，当前值从 ``CONFIG["subagent_model"]`` 读；
        它空着就表示跟着主模型走。
        """
        current = CONFIG.get("subagent_model")
        current_cfg = current if isinstance(current, dict) and current else None
        current_name = str(current_cfg.get("name") or "") if current_cfg else ""
        return {
            "inherited": current_cfg is None,
            "main": str(CONFIG["model"].get("name") or ""),
            "items": self._catalog_model_items(
                current_cfg, current_name, saved_for_current=True
            ),
        }

    async def switch_subagent_model(
        self, name: str | None = None, reasoning_level: str | None = None
    ) -> dict[str, Any]:
        """单独给子代理选模型；``name`` 为空 / ``inherit`` 表示回到继承主模型。

        跟 ``switch_model`` 一样：先写内存并装配运行时，成功才落盘；失败整体
        退回，不会出现“配置指向新模型、跑的还是旧子代理”。
        """
        inherit = not name or str(name).strip().lower() in {
            "inherit",
            "main",
            "none",
            "",
        }
        target_name = "" if inherit else str(name).strip()
        level: str | None = None
        if not inherit:
            _, level = self._resolve_switch_profile(target_name, reasoning_level)
        current = CONFIG.get("subagent_model")
        current_cfg = current if isinstance(current, dict) and current else None
        if inherit and current_cfg is None:
            return {
                "model": None,
                "changed": False,
                "reasoning": None,
                "inherited": True,
                "written": False,
                "loaded": True,
                "verified": None,
            }
        if not inherit and current_cfg is not None:
            current_level = reasoning.current_level(current_cfg)
            if current_cfg.get("name") == target_name and reasoning_level in {
                None,
                current_level,
            }:
                return {
                    "model": target_name,
                    "changed": False,
                    "reasoning": current_level,
                    "inherited": False,
                    "written": False,
                    "loaded": True,
                    "verified": None,
                }
        if self._busy:
            raise SessionError("busy", "a reply is still running")

        rollback = self._model_snapshot_guard()
        if inherit:
            CONFIG.pop("subagent_model", None)
        else:
            merged = model_cfg_from_profile(
                target_name, level, CONFIG.get("model")
            )
            if merged is None:  # 校验时刚看过 profile，走到这里只可能是并发改动
                raise SessionError("internal", f"Model {target_name} disappeared")
            CONFIG["subagent_model"] = merged
            if level is not None:
                CONFIG.setdefault("reasoning_choices", {})[target_name] = level
        await self._stop_meta_refresh()
        refreshed = False
        try:
            model, backend, agent, toolkit = await self._assemble_agent()
        except BaseException:
            rollback()
            raise
        try:
            # 只写这个工作区自己的文件；``subagent: None`` 表示清掉那一格
            save_workspace_model(
                {"subagent": None if inherit else {"name": target_name, "reasoning": level}}
            )
        except BaseException:
            rollback()
            raise
        self._adopt_model_runtime(model, backend, agent, toolkit)
        try:
            await self._update_meta()
            refreshed = True
            return {
                "model": None if inherit else target_name,
                "changed": True,
                "reasoning": level,
                "inherited": inherit,
                "written": True,
                "loaded": True,
                "verified": None,
            }
        finally:
            self._resume_meta_refresh()
            if not refreshed:
                self._refresh_meta_soon()

    async def switch_model(
        self, name: str, reasoning_level: str | None = None
    ) -> dict[str, Any]:
        profile, level = self._resolve_switch_profile(name, reasoning_level)
        if name == CONFIG["model"]["name"]:
            current = reasoning.current_level(CONFIG["model"])
            if reasoning_level is None or reasoning_level == current:
                return {
                    "model": name,
                    "changed": False,
                    "reasoning": current,
                    "written": False,
                    "loaded": True,
                    "verified": None,
                }
        if self._busy:
            raise SessionError("busy", "a reply is still running")

        # 先把候选配置写进内存并组装运行时组件，成功后再统一提交（落盘）。
        # 组装失败就回滚内存：不能出现"配置文件已指向新模型、会话还是旧
        # agent"的半切换状态，用户下次启动也不该被这次失败带走
        rollback = self._model_snapshot_guard()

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
            model, backend, agent, toolkit = await self._assemble_agent()
        except BaseException:
            rollback()
            raise
        # 组件都装配好了先落盘，再一次性接上：任何一步失败，运行中的
        # agent 和配置文件都停在旧模型上，不会出现两边指向不同版本
        try:
            # 模型只写这个工作区自己的文件：共享 config.json 里的 model 是
            # 默认值，别的工作区不该因为这里换模型而一起被带走
            save_config()
            save_workspace_model({"name": name, "reasoning": level})
        except BaseException:
            rollback()
            raise
        self._adopt_model_runtime(model, backend, agent, toolkit)
        try:
            await self._update_meta()
            refreshed = True
            return {
                "model": name,
                "changed": True,
                "reasoning": level,
                # 配置已落盘、运行时已装配；联网是否可用没有观测，保持未知。
                "written": True,
                "loaded": True,
                "verified": None,
            }
        finally:
            self._resume_meta_refresh()
            if not refreshed:
                self._refresh_meta_soon()

    def set_visibility(self, kind: str, item: str, visible: bool) -> None:
        """切换条目可见性。``item`` 可以是 ``scope:name`` 复合键，也兼容裸名字。

        全局作用域写共享配置（所有工作区一起生效）；工作区作用域的规则、
        技能、MCP 启用面写各自工作区的 ``settings.json``——同一个名字在别的
        项目里该不该关，只有那个项目自己知道。
        """
        scope, name = split_key(item)
        key = toggle_key(scope, name)
        if kind == "skill":
            # 内置只读技能始终启用，拒绝任何关闭请求
            if scope == "builtin" or (not scope and name in LOCKED_SKILLS):
                return
            self._toggle_excluded("excluded_skills", scope, key, visible)
        elif kind == "rule":
            if scope == "builtin":
                return
            self._toggle_excluded("excluded_rules", scope, key, visible)
        else:
            self._toggle_mcp(kind, item, visible)

    def _toggle_excluded(
        self, field: str, scope: str, key: str, visible: bool
    ) -> None:
        """全局排除项进共享配置；工作区排除项进本工作区的设置文件。"""
        if scope == "workspace":

            def mutate(state: dict) -> None:
                current = set(state.get(field) or [])
                if visible:
                    current.discard(key)
                else:
                    current.add(key)
                state[field] = sorted(current)

            self._save_workspace_settings(mutate, f"{field} {key}")
            return
        # 全局分支会先改内存再落盘：写失败必须整体回滚，否则内存里的开关
        # 和磁盘上的真实状态就分家了，下一次保存还会把旧值当成新改动写回去。
        snapshot = config_snapshot()
        excluded = set(CONFIG.get(field, []))
        if visible:
            excluded.discard(key)
        else:
            excluded.add(key)
        CONFIG[field] = sorted(excluded)
        try:
            save_config()
        except OSError as exc:
            restore_config(snapshot)
            raise SessionError(
                "save_failed", f"Could not save {field} {key}: {exc}"
            ) from exc

    @staticmethod
    def _save_workspace_settings(mutator, label: str) -> None:
        """在工作区设置文件的写锁里读-改-写，失败时把内存状态退回磁盘。

        保存失败不能只往上抛：调用方（设置页）需要知道"这次切换没生效"，
        并且内存里的缓存要跟磁盘上的真实状态一致，界面才能把开关拨回去。
        """
        try:
            mutate_workspace_settings(mutator)
        except OSError as exc:
            try:
                apply_workspace_settings()  # 以磁盘为准刷新缓存与内存覆盖
            except Exception:  # 刷新失败不影响把错误报给界面
                pass
            raise SessionError(
                "save_failed", f"Could not save {label}: {exc}"
            ) from exc

    def _toggle_mcp(self, kind: str, item: str, visible: bool) -> None:
        """MCP 启用面：``mcp_servers.json`` 是全局定义，开关只写本工作区。

        ``enabled: false`` 表示整个 server 在这个项目里不连；工具级开关做
        并集（不清掉全局已经关掉的那些）。
        """
        server, _, tool = item.partition("/")
        if kind == "server":
            server, tool = item, ""

        def mutate(state: dict) -> None:
            raw = state.get("mcp")
            servers = {
                str(name): dict(cfg)
                for name, cfg in (raw or {}).items()
                if isinstance(cfg, dict)
            }
            entry = dict(servers.get(server) or {})
            if tool:
                disabled = set(entry.get("disable_tools") or [])
                if visible:
                    disabled.discard(tool)
                else:
                    disabled.add(tool)
                entry["disable_tools"] = sorted(disabled)
            elif visible:
                # 打开一个 server：撤掉“整个关掉”和“工具全关”这两层
                entry.pop("enabled", None)
                entry.pop("disable_tools", None)
            else:
                entry["enabled"] = False
            if entry:
                servers[server] = entry
            else:
                servers.pop(server, None)
            state["mcp"] = servers

        self._save_workspace_settings(mutate, f"{kind} {item}")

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


