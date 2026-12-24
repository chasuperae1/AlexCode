"""Agent 会话内核分包：工具确认、AskUser 往返、中断，以及变更 diff 采集。"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path
from typing import Any


from alex.config import (
    ROOT,
    session_dir,
    skill_scopes,
    workspace_path,
)
from alex.core.tool_output import SHELL_TOOLS as _SHELL_TOOLS
from alex.core.tool_output import tool_label

from alex.session.common import (
    SessionError,
    record_payload,
)

_TAKEOVER_TIMEOUT = 600.0  # 10 minutes; the card shows a live elapsed timer
_SECRET_TIMEOUT = 600.0  # 填凭据比点一次按钮慢，给同样的 10 分钟
_SECRET_USE_TIMEOUT = 300.0  # 出网确认不填任何东西，5 分钟没反应就按拒绝


def _secret_fields(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """字段表由机密库统一归一化：遮罩、是否落盘、是否可选都在那里定死。"""
    from alex.core import secrets as secret_lib

    return secret_lib.normalize_fields(
        payload.get("fields"),
        fallback_name=payload.get("name") or "",
        fallback_kind=payload.get("kind") or "token",
    )[: secret_lib.MAX_FIELDS]


def _secret_rel_path(store: Any) -> str:
    """卡片上显示的存放位置：相对项目根的短路径。"""
    try:
        return str(Path(store.path).relative_to(workspace_path())).replace("\\", "/")
    except (ValueError, OSError, RuntimeError):
        return str(getattr(store, "path", ".alex/secrets.json")).replace("\\", "/")


def _secret_summary(
    names: list[str], status: str, chars: list[int], oneshot: list[str] | None = None
) -> str:
    """历史里的一行：只留名字、状态和长度，永远不含值。"""
    label = " + ".join(names) if names else "Secret"
    if status == "saved":
        size = sum(chars) if chars else 0
        text = f"{label} saved · {size} chars · .alex/secrets.json"
        if oneshot:
            text += f" · {', '.join(oneshot)} not saved · memory ~5 min"
        return text
    if status == "timeout":
        return f"{label} · no input in time · nothing stored"
    return f"{label} · cancelled · nothing stored"


def skill_name_from_path(path: str) -> str:
    """从 ``<scope>/skills/<name>/SKILL.md`` 还原技能名；不是技能正文返回空串。"""
    raw = (path or "").strip().strip('"')
    if not raw:
        return ""
    try:
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = ROOT / target
        target = target.resolve()
    except (OSError, RuntimeError, ValueError):
        return ""
    if target.name.lower() != "skill.md":
        return ""
    for _scope, directory in skill_scopes():
        try:
            relative = target.relative_to(directory.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if len(relative.parts) >= 2:
            return relative.parent.name
    return ""


def skill_name_from_command(command: str) -> str:
    """命令行里直接访问 skills/<name>/SKILL.md 时还原技能名。"""
    match = re.search(
        r"(?<![A-Za-z0-9_-])skills[\\/]+([^\\/\s\"']+)[\\/]+SKILL\.md",
        command or "",
        re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""


class ToolsMixin:
    """工具确认、AskUser 往返、中断，以及变更 diff 采集。"""

    async def _confirm_tool(self, agent_name, tool, tool_input, decision):
        from alex.core.permissions import ConfirmChoice, permission_detail
        from alex.core.subagents import current_subagent

        # 并行子代理可能同时请求确认：排队逐个处理，避免互相覆盖
        async with self._confirm_lock:
            if self._stopping:
                return ConfirmChoice.DENY
            subagent = current_subagent() or {}
            subagent_id = str(subagent.get("id") or "")
            subagent_label = str(subagent.get("label") or "")
            try:
                from alex.screens.diff import tool_diff

                diff_text = tool_diff(tool.name, tool_input, base=workspace_path())
            except Exception:
                diff_text = ""
            request_id = uuid.uuid4().hex
            allow_always = not decision.bypass_immune
            # shell 权限卡需要原始命令和目录；“Always allow”还要说清记住哪条规则
            rules = [
                {"content": str(getattr(rule, "rule_content", "") or "").strip()}
                for rule in (decision.suggested_rules or [])
                if str(getattr(rule, "rule_content", "") or "").strip()
            ]
            payload = {
                "request_id": request_id,
                "agent": agent_name,
                "subagent_id": subagent_id,
                "subagent_label": subagent_label,
                "tool": tool.name,
                "detail": permission_detail(tool.name, tool_input),
                "reason": decision.decision_reason or "",
                "allow_always": allow_always,
                "diff": diff_text,
                "command": str(tool_input.get("command") or ""),
                "cwd": str(workspace_path()),
                "rules": rules,
            }
            self._pending_confirm = payload
            self._pending_future = asyncio.get_running_loop().create_future()
            self._phase = "waiting_confirm"
            self._set_activity("Waiting for approval…")
            if subagent_id:
                self.mark_subagent_waiting(
                    subagent_id, subagent_label, True, tool.name
                )
            self.emit("confirm_request", payload)
            try:
                choice = await self._pending_future
            except asyncio.CancelledError:
                raise
            finally:
                self._pending_confirm = None
                self._pending_future = None
                self._phase = "running" if self._busy else "idle"
                self._set_activity("")
                if subagent_id:
                    self.mark_subagent_waiting(
                        subagent_id, subagent_label, False
                    )
            return choice

    def _shell_call_id(self, payload: dict[str, Any]) -> str:
        """给一张权限卡找到它对应的 tool_call_id；认不出来就留空。

        确认发生在工具执行前，参数已经拼完：拿同名的、还没结账的调用按
        命令正文比对，只有一个候选才绑定。两个完全一样的命令同时跑时
        无法从内容区分，留空，等结账时按先来先回填的顺序认领。
        """
        tool = str(payload.get("tool") or "")
        command = str(payload.get("command") or "")
        matches = []
        for call_id, name in self._tool_names.items():
            if name != tool or call_id in self._shell_cards:
                continue
            if command and self._tool_arg(call_id, "command") != command:
                continue
            matches.append(call_id)
        return matches[0] if len(matches) == 1 else ""

    def _record_shell_card(self, payload: dict[str, Any], state: str) -> None:
        """把 shell 权限卡写进 history：换主题或重开 TUI 后还能按原样重建。"""
        if not payload or str(payload.get("tool") or "") not in _SHELL_TOOLS:
            return
        entry = {
            key: payload.get(key)
            for key in (
                "request_id",
                "agent",
                "subagent_id",
                "subagent_label",
                "tool",
                "command",
                "cwd",
                "reason",
                "allow_always",
                "rules",
                "detail",
            )
        }
        entry["state"] = state
        entry["call_id"] = self._shell_call_id(payload)
        index = len(self.history)
        self.history.append(("shell_card", json.dumps(entry, ensure_ascii=False)))
        self._shell_cards_open.append(index)
        if entry["call_id"]:
            self._shell_cards[entry["call_id"]] = index
        self._save_history()
        self._emit_shell_card(entry)

    def _emit_shell_card(self, entry: dict[str, Any]) -> None:
        """推送 shell 卡的最新状态；record 让界面按同一份内容写历史。"""
        payload = dict(entry)
        self.emit(
            "shell_card",
            {**payload, **record_payload("shell_card", payload)},
        )

    def _take_open_shell_card(self, tool_name: str, command: str) -> int | None:
        """认领一张还没回填结果的卡：优先命令完全一致的那张，按记录顺序。"""
        for offset, index in enumerate(self._shell_cards_open):
            if index >= len(self.history):
                continue
            kind, raw = self.history[index]
            if kind != "shell_card":
                continue
            try:
                candidate = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("tool") or "") != tool_name:
                continue
            bound = str(candidate.get("call_id") or "")
            if bound and bound in self._shell_cards:
                # 已经属于另一次调用，别抢
                continue
            if command and str(candidate.get("command") or "") != command:
                continue
            self._shell_cards_open.pop(offset)
            return index
        return None

    def _finish_shell_card(
        self,
        tool_name: str,
        ok: bool,
        text: str,
        *,
        call_id: str = "",
        stats: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        """工具跑完后回填卡片状态；返回 True 表示该结果已由 shell 卡承载。

        卡片按 tool_call_id 认领：两个同名命令交错返回时，各自的结果只会
        写进自己那张卡；确认阶段没能绑定 call_id 的卡，再按 工具名 + 命令
        从上到下认领。
        """
        if tool_name not in _SHELL_TOOLS:
            return False
        stats = stats or {}
        command = (
            self._tool_arg(call_id, "command")
            if call_id
            else str((payload or {}).get("command") or "")
        )
        index = self._shell_cards.pop(call_id, None) if call_id else None
        if index is not None:
            if index not in self._shell_cards_open:
                index = None
            else:
                self._shell_cards_open.remove(index)
        if index is None:
            index = self._take_open_shell_card(tool_name, command)
        entry: dict[str, Any] | None = None
        if index is not None and index < len(self.history):
            kind, raw = self.history[index]
            if kind == "shell_card":
                try:
                    candidate = json.loads(raw)
                except (TypeError, ValueError):
                    candidate = None
                if (
                    isinstance(candidate, dict)
                    and str(candidate.get("tool") or "") == tool_name
                ):
                    entry = candidate
        if entry is None:
            # bypass / 自动放行没有权限卡：补一条只含状态的 shell 记录，
            # 保证简洁摘要、开发者卡片在重建后都有数据来源。
            entry = {
                key: (payload or {}).get(key)
                for key in (
                    "request_id",
                    "agent",
                    "subagent_id",
                    "subagent_label",
                    "tool",
                    "command",
                    "cwd",
                    "reason",
                    "allow_always",
                    "rules",
                    "detail",
                )
            }
            entry["tool"] = tool_name
            entry["call_id"] = call_id
            entry["state"] = "done" if ok else "failed"
            entry["result_text"] = text
            entry.update(stats)
            self.history.append(
                ("shell_card", json.dumps(entry, ensure_ascii=False))
            )
            self._save_history()
            self._emit_shell_card(entry)
            return True
        entry["call_id"] = call_id
        if entry.get("state") == "denied":
            # 用户拒绝后命令没有执行，结果事件不能把 denied 覆盖成 failed
            return True
        entry["state"] = "done" if ok else "failed"
        entry["result_text"] = text
        entry.update(stats)
        if not ok:
            entry["fail_text"] = text or f"{tool_name} failed"
        self.history[index] = (
            "shell_card",
            json.dumps(entry, ensure_ascii=False),
        )
        self._save_history()
        self._emit_shell_card(entry)
        return True

    async def confirm(self, request_id: str, choice: str) -> None:
        """回应一个待决的权限请求。"""
        from alex.core.permissions import ConfirmChoice

        if (
            self._pending_confirm is None
            or self._pending_future is None
            or self._pending_confirm["request_id"] != request_id
        ):
            raise SessionError("stale_confirm", "no matching pending confirmation")
        try:
            value = ConfirmChoice(choice)
        except ValueError as exc:
            raise SessionError("internal", f"unknown choice: {choice}") from exc
        self._record_shell_card(
            self._pending_confirm,
            "denied" if value == ConfirmChoice.DENY else "allowed",
        )
        if not self._pending_future.done():
            self._pending_future.set_result(value)
        self.emit("confirm_end", {"request_id": request_id, "choice": value.value})

    async def _request_takeover(self, payload: dict[str, Any]) -> dict[str, Any]:
        """RequestTakeover 工具的会话侧：广播卡片并等待用户完成或取消。"""
        if self._stopping:
            return {"status": "cancelled", "reason": "session stopping"}
        if self._pending_takeover is not None or self._takeover_future is not None:
            # One hand-off at a time: a second request must never rewrite the
            # first one's card or request id.
            return {
                "status": "busy",
                "reason": "another takeover is already pending",
                "target": str(payload.get("target") or ""),
            }
        request_id = uuid.uuid4().hex
        request = {
            **payload,
            "request_id": request_id,
            "agent": "Alex",
            "cwd": str(workspace_path()),
            "state": "waiting",
        }
        self._pending_takeover = request
        self._takeover_future = asyncio.get_running_loop().create_future()
        self._phase = "waiting_takeover"
        self._set_activity("Waiting for takeover…")
        self.emit("takeover_request", request)
        status = "cancelled"
        reason = ""
        try:
            result = await asyncio.wait_for(
                self._takeover_future, timeout=_TAKEOVER_TIMEOUT
            )
            status = str(result.get("status") or "cancelled")
            reason = str(result.get("reason") or "")
        except asyncio.TimeoutError:
            status = "timeout"
            reason = "no user action within 10 minutes"
        except asyncio.CancelledError:
            status = "cancelled"
            reason = "session interrupted"
            raise
        finally:
            self._pending_takeover = None
            self._takeover_future = None
            self._phase = "running" if self._busy else "idle"
            self._set_activity("")
            self.emit(
                "takeover_end",
                {
                    "request_id": request_id,
                    "status": status,
                    "reason": reason,
                    "target": request.get("target", ""),
                },
            )
        return {
            "status": status,
            "reason": reason,
            "target": request.get("target", ""),
        }

    def takeover(self, request_id: str, action: str) -> None:
        """UI 的接管动作：start / complete / cancel。"""
        if (
            self._pending_takeover is None
            or self._takeover_future is None
            or self._pending_takeover.get("request_id") != request_id
        ):
            raise SessionError("stale_takeover", "no matching pending takeover")
        if action == "start":
            state = self._pending_takeover.get("state")
            if state == "active":
                # 重复开始是幂等的；卡片已经在 active，不做第二次广播
                return
            if state != "waiting":
                # 已经开始过、已经完成或已取消：不能再走回 active（复活）
                raise SessionError("stale_takeover", "takeover already moved on")
            self._pending_takeover["state"] = "active"
            self.emit("takeover_card", dict(self._pending_takeover))
            return
        if action == "complete":
            if self._pending_takeover.get("state") != "active":
                raise SessionError("stale_takeover", "takeover was not started")
            self._pending_takeover["state"] = "checking"
            self.emit("takeover_card", dict(self._pending_takeover))
            if not self._takeover_future.done():
                self._takeover_future.set_result(
                    {
                        "status": "completed",
                        "target": self._pending_takeover.get("target", ""),
                    }
                )
            return
        if action == "cancel":
            state = self._pending_takeover.get("state")
            if state == "cancelled":
                # 已经取消过：同一条终态，第二次不再算一次结果
                return
            if state not in {"waiting", "active"}:
                # 已经完成（checking）：取消不能把结果改成“取消”
                raise SessionError("stale_takeover", "takeover already completed")
            self._pending_takeover["state"] = "cancelled"
            if not self._takeover_future.done():
                self._takeover_future.set_result(
                    {
                        "status": "cancelled",
                        "reason": "user cancelled",
                        "target": self._pending_takeover.get("target", ""),
                    }
                )
            return
        raise SessionError("internal", f"unknown takeover action: {action}")

    # ------------------------------------------------------------------ 本机凭据
    async def _request_secret(self, payload: dict[str, Any]) -> dict[str, Any]:
        """RequestSecret 工具的会话侧：广播凭据卡，等用户在本机填写。"""
        from alex.core import secrets as secret_lib

        store = secret_lib.live_store()
        fields = _secret_fields(payload)
        if not fields:
            return {"status": "cancelled"}
        names = [item["name"] for item in fields]
        # 只问缺的：要落盘且已经存过的字段直接给句柄；一次性字段每次都问
        missing = [
            item for item in fields if not (item["store"] and store.has(item["name"]))
        ]
        missing_names = {item["name"] for item in missing}
        ready = [item["name"] for item in fields if item["name"] not in missing_names]
        if not missing:
            # 已经存过：不再打扰用户，直接给句柄
            return {
                "status": "saved",
                "reused": True,
                "path": _secret_rel_path(store),
                "names": names,
                "saved": names,
                "oneshot": [],
            }
        if self._stopping:
            return {"status": "cancelled"}
        if self._pending_secret is not None:
            return {"status": "busy"}
        request_id = uuid.uuid4().hex
        request = {
            **payload,
            "request_id": request_id,
            "fields": missing,
            "stored": ready,
            "path": _secret_rel_path(store),
            "agent": "Alex",
            "cwd": str(workspace_path()),
        }
        self._pending_secret = request
        self._secret_future = asyncio.get_running_loop().create_future()
        self._phase = "waiting_secret"
        self._set_activity("Waiting for your credential…")
        self.emit("secret_request", request)
        values: dict[str, str] = {}
        status = "cancelled"
        try:
            answer = await asyncio.wait_for(
                self._secret_future, timeout=_SECRET_TIMEOUT
            )
            values = {
                str(key): str(value)
                for key, value in (answer or {}).items()
                if str(value).strip()
            }
            status = "saved" if values else "cancelled"
        except asyncio.TimeoutError:
            status = "timeout"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            self._pending_secret = None
            self._secret_future = None
            self._phase = "running" if self._busy else "idle"
            self._set_activity("")

        saved: list[str] = []
        oneshot: list[str] = []
        if status == "saved":
            for item in missing:
                value = values.get(item["name"])
                if not value:
                    continue
                try:
                    if item["store"]:
                        store.save(
                            item["name"],
                            value,
                            kind=item["kind"],
                            target=str(payload.get("target") or ""),
                        )
                        saved.append(item["name"])
                    else:
                        # 一次性值：只进内存，永不落盘
                        secret_lib.put_ephemeral(item["name"], value)
                        oneshot.append(item["name"])
                except secret_lib.SecretError:
                    continue
            if not saved and not oneshot:
                status = "cancelled"
        summary = _secret_summary(
            [item["name"] for item in missing],
            status,
            [store.meta(name).get("chars") or 0 for name in saved],
            oneshot,
        )
        self.history.append(("secret", summary))
        self._save_history()
        self.emit(
            "secret_end",
            {
                "request_id": request_id,
                "status": status,
                "names": saved + oneshot,
                "saved": saved,
                "oneshot": oneshot,
                "label": str(payload.get("name") or ""),
                "path": _secret_rel_path(store),
                "count": len(saved) + len(oneshot),
                "summary": summary,
                **record_payload("secret", summary),
            },
        )
        return {
            "status": status,
            "path": _secret_rel_path(store),
            "names": names,
            "saved": saved,
            "oneshot": oneshot,
        }

    async def secret_submit(
        self, request_id: str, values: dict[str, str] | None = None
    ) -> None:
        """用户提交凭据卡：值只进本机（文件或内存），不进会话状态、不进事件。"""
        pending = self._pending_secret
        if pending is None or pending.get("request_id") != request_id:
            raise SessionError("stale_secret", "no matching pending credential card")
        allowed = {item["name"] for item in pending.get("fields") or []}
        clean: dict[str, str] = {}
        for key, value in (values or {}).items():
            name = str(key)
            text = str(value)
            if name not in allowed:
                raise SessionError("internal", f"unknown secret field: {name}")
            if text:
                clean[name] = text
        if not clean:
            raise SessionError("internal", "an empty secret is not saved")
        if self._secret_future is not None and not self._secret_future.done():
            self._secret_future.set_result(clean)

    async def secret_cancel(self, request_id: str) -> None:
        """用户按 Esc：空结果往回送，未提交的值一个也不留。"""
        pending = self._pending_secret
        if pending is None or pending.get("request_id") != request_id:
            raise SessionError("stale_secret", "no matching pending credential card")
        if self._secret_future is not None and not self._secret_future.done():
            self._secret_future.set_result({})

    async def _approve_secret_use(self, payload: dict[str, Any]) -> bool:
        """句柄要出网：先出示去向，拿到一次性同意才替换真值。"""
        from alex.core import secrets as secret_lib

        if self._stopping:
            return False
        names = [str(item) for item in payload.get("names") or []]
        host = str(payload.get("host") or "")
        if not names:
            return True
        if self._pending_secret_use is not None:
            return False
        request_id = uuid.uuid4().hex
        request = {
            **payload,
            "names": names,
            "host": host,
            "oneshot": [
                name for name in names if secret_lib.ephemeral_active(name)
            ],
            "request_id": request_id,
            "state": "waiting",
            "agent": "Alex",
            "cwd": str(workspace_path()),
        }
        self._pending_secret_use = request
        self._secret_use_future = asyncio.get_running_loop().create_future()
        self.emit("secret_use_request", request)
        choice = "deny"
        try:
            choice = await asyncio.wait_for(
                self._secret_use_future, timeout=_SECRET_USE_TIMEOUT
            )
        except asyncio.TimeoutError:
            choice = "deny"
        except asyncio.CancelledError:
            choice = "deny"
            raise
        finally:
            self._pending_secret_use = None
            self._secret_use_future = None
        allowed = str(choice) in {"allow", "always"}
        if allowed and str(choice) == "always":
            for name in names:
                if secret_lib.ephemeral_active(name):
                    # 一次性值不记主机：它本来就不复用，下次照样问
                    continue
                try:
                    secret_lib.live_store().remember_host(name, host)
                except secret_lib.SecretError:
                    continue
        self.emit(
            "secret_use_end",
            {
                "request_id": request_id,
                "choice": str(choice),
                "host": host,
                "names": names,
                "allowed": allowed,
            },
        )
        return allowed

    async def secret_use(self, request_id: str, choice: str) -> None:
        """出网确认卡的回执：allow / always / deny。"""
        pending = self._pending_secret_use
        if pending is None or pending.get("request_id") != request_id:
            raise SessionError("stale_secret_use", "no matching pending secret use")
        value = str(choice or "").strip().lower()
        if value not in {"allow", "always", "deny"}:
            raise SessionError("internal", f"unknown choice: {choice}")
        if self._secret_use_future is not None and not self._secret_use_future.done():
            self._secret_use_future.set_result(value)

    def _pending_ask_path(self) -> Path:
        return session_dir() / "pending_ask.json"

    def _save_pending_ask(self, payload: dict[str, Any]) -> None:
        """落盘待答问题，进程被关闭后重启还能恢复。"""
        try:
            path = self._pending_ask_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:  # 落盘失败则只在内存里保留待答
            pass

    def _clear_pending_ask(self) -> None:
        try:
            self._pending_ask_path().unlink(missing_ok=True)
        except OSError:  # 待答文件不存在
            pass

    def _restore_pending_ask(self) -> None:
        """恢复上次未回答的问题；此时原工具调用已不存在，回答按新消息继续。"""
        path = self._pending_ask_path()
        if not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._clear_pending_ask()
            return
        if (
            not isinstance(payload, dict)
            or not payload.get("request_id")
            or not payload.get("question")
        ):
            self._clear_pending_ask()
            return
        self._pending_ask = payload
        self._ask_future = None
        self._phase = "waiting_ask"
        self._set_activity("Waiting for your answer…")
        self.emit("ask_request", payload)

    async def _ask_user(self, payload: dict[str, Any]) -> dict[str, Any]:
        """把 AskUser 工具的问题转成 UI 事件，并等待用户作答。"""
        if self._stopping:
            return {"skipped": True, "choices": [], "other": ""}
        request_id = uuid.uuid4().hex
        payload = {**payload, "request_id": request_id}
        self._pending_ask = payload
        self._save_pending_ask(payload)
        self._ask_future = asyncio.get_running_loop().create_future()
        self._phase = "waiting_ask"
        self._set_activity("Waiting for your answer…")
        self.emit("ask_request", payload)
        keep_pending = False
        try:
            answer = await self._ask_future
        except asyncio.CancelledError:
            # 用户主动停止（interrupt）才丢弃问题；daemon 退出/重启导致的中断
            # 要保留落盘文件，新进程启动后才能恢复
            keep_pending = not self._stopping
            summary = "Cancelled"
            record: dict[str, Any] = {}
            if not keep_pending:
                # 界面上这张卡会收起成 “Cancelled”，历史也要留同一行
                self.history.append(("ask", summary))
                self._save_history()
                record = record_payload("ask", summary)
            self.emit(
                "ask_end",
                {
                    "request_id": request_id,
                    "summary": summary,
                    "skipped": True,
                    "choices": [],
                    "other": "",
                    "question": payload.get("question", ""),
                    **record,
                },
            )
            raise
        finally:
            self._pending_ask = None
            self._ask_future = None
            if not keep_pending:
                self._clear_pending_ask()
            self._phase = "running" if self._busy else "idle"
            self._set_activity("")
        summary = self._ask_summary(answer)
        self.history.append(("ask", summary))
        self.emit(
            "ask_end",
            {
                "request_id": request_id,
                "summary": summary,
                "skipped": bool(answer.get("skipped")),
                "choices": answer.get("choices", []),
                "other": answer.get("other", ""),
                "question": payload.get("question", ""),
                **record_payload("ask", summary),
            },
        )
        return answer

    async def answer_ask(
        self,
        request_id: str,
        choices: list[str] | None = None,
        other: str = "",
        skipped: bool = False,
        images: list[str] | None = None,
    ) -> None:
        """回应一个待答的选择题。"""
        if (
            self._pending_ask is None
            or self._pending_ask.get("request_id") != request_id
        ):
            raise SessionError("stale_ask", "no matching pending question")
        image_paths = [str(item) for item in (images or []) if str(item).strip()]
        if skipped:
            answer = {"skipped": True, "choices": [], "other": "", "images": []}
        else:
            answer = {
                "skipped": False,
                "choices": [str(item) for item in (choices or [])],
                "other": str(other or "").strip(),
                "images": image_paths,
            }
            if not answer["choices"] and not answer["other"] and not image_paths:
                raise SessionError("internal", "an answer needs a choice or text")
            allowed = [
                str(item.get("label", ""))
                for item in self._pending_ask.get("options", [])
            ]
            if any(item not in allowed for item in answer["choices"]):
                raise SessionError("internal", "answer contains an unknown option")
            if not self._pending_ask.get("multi"):
                answer["choices"] = answer["choices"][:1]
        if self._ask_future is not None:
            if not self._ask_future.done():
                self._ask_future.set_result(answer)
            return
        # 进程重启后恢复的问题：等待中的工具调用已经结束，
        # 把回答作为一条用户消息交给模型继续完成任务。
        payload = self._pending_ask
        summary = self._ask_summary(answer)
        self._pending_ask = None
        self._clear_pending_ask()
        self._phase = "idle"
        self._set_activity("")
        self.history.append(("ask", summary))
        self.emit(
            "ask_end",
            {
                "request_id": request_id,
                "summary": summary,
                "skipped": bool(answer.get("skipped")),
                "choices": answer.get("choices", []),
                "other": answer.get("other", ""),
                "question": payload.get("question", ""),
                **record_payload("ask", summary),
            },
        )
        if self._stopping or self.agent is None or self._busy:
            return
        from alex.core.tools import AskUser

        text = AskUser._format_answer(answer, bool(payload.get("multi")))
        self._exchange_seq += 1
        # 这一轮也要挂进 _reply_task：否则 Esc 看不见它，goal 重试也会把它
        # 当成“已经结束”而在同一份状态上再起一轮。
        self._reply_task = asyncio.create_task(
            self._reply(
                f'Answer to the question "{payload.get("question", "")}": {text}',
                len(self.history),
                self._exchange_seq,
                [Path(item) for item in image_paths],
            )
        )

    @staticmethod
    def _ask_summary(answer: dict[str, Any]) -> str:
        images = [str(item) for item in answer.get("images", []) if str(item)]
        count = len(images)
        suffix = f" ({count} image{'s' if count != 1 else ''} attached)" if images else ""
        if answer.get("skipped"):
            return "Skipped · Continuing with defaults"
        other = str(answer.get("other", "")).strip()
        if other:
            return f"Entered: {other}{suffix}"
        choices = [str(item) for item in answer.get("choices", []) if str(item)]
        if choices:
            return "Selected: " + ", ".join(choices) + suffix
        if images:
            return f"Attached {count} image{'s' if count != 1 else ''}"
        return "Skipped"

    async def stop_subagent(self, subagent_id: str = "") -> dict[str, Any]:
        """停掉一个正在跑的子代理；同轮其它子代理与主对话不受影响。"""
        from alex.core.subagents import cancel_subagent

        stopped = cancel_subagent(subagent_id)
        return {"stopped": stopped, "id": str(subagent_id or "")}

    async def interrupt(self) -> None:
        """停止当前回复；按 OpenCode 的语义同时停掉本会话的后台子代理。"""
        self._cancel_running_subagents()
        if self._queue_active:
            self._queue_stop = True
            if (
                self._queue_confirming
                and self._queue_decision is not None
                and not self._queue_decision.done()
            ):
                self._queue_decision.set_result("cancel")
        if self._ask_future is not None and not self._ask_future.done():
            self._stopping = True
            self._ask_future.cancel()
        if self._pending_future is not None and not self._pending_future.done():
            self._stopping = True
            self._pending_future.cancel()
        if self._finishing:
            # 收尾窗口：这一轮只剩写历史、落盘和记检查点，取消会正好把它们
            # 截成两半（丢掉 stats / reply_end，界面停在半截）。这里只点亮
            # 停止意图，收尾自己会走到 _release_turn；_stop_pending 还要拦住
            # goal 的自动重试，否则它会紧接着又起一轮。
            self._stop_pending = True
            self._stopping = True
            self._emit_status()
            return
        task = self._reply_task
        if task is None or task.done():
            self._stopping = False
            self._emit_status()
            return
        self._stop_pending = True
        self._stopping = True
        task.cancel()
        # 先终止正在运行的 shell 子进程，再等待 AgentScope 的事件流退出；
        # 否则等待中的工具可能迟迟不响应取消，Esc 会一直停在 stopping。
        if self._backend is not None:
            try:
                await self._backend.kill_all()
            except Exception:  # 杀子进程失败也要继续等任务退出
                pass
        try:
            await task
        except asyncio.CancelledError:  # 任务已取消，属中断收尾
            pass
        except Exception:  # 任务异常退出，属中断收尾
            pass
        if self._reply_task is task:
            # 任务还没跑起来就被取消：没有 _finish_reply，槽位得在这里放行
            self._release_turn()
        self._stopping = False
        self._emit_status()

    def _capture_before_content(self, tool_call_id: str) -> None:
        """参数刚拼完、工具尚未执行时，记下目标文件的原文。"""
        if tool_call_id in self._before_content:
            return
        name = self._tool_names.get(tool_call_id, "")
        if name not in {"Write", "Edit"}:
            return
        raw = self._tool_args.get(tool_call_id) or ""
        # 参数是逐段到达的：只有对象收尾时才值得尝试解析，避免大文件反复 JSON 解析
        if not raw.rstrip().endswith("}"):
            return
        try:
            args = json.loads(raw)
        except Exception:
            return
        if not isinstance(args, dict):
            return
        raw = str(args.get("file_path") or args.get("path") or "").strip()
        if not raw:
            return
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = workspace_path() / target
        try:
            before = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            before = ""
        self._before_content[tool_call_id] = (raw, before)

    def _tool_change_diff(self, tool_call_id: str, name: str) -> str:
        """把这次 Edit / Write 的改动还原成 unified diff。"""
        from alex.screens.diff import text_diff

        stored = self._before_content.pop(tool_call_id, None)
        if name not in {"Write", "Edit"}:
            return ""
        try:
            args = json.loads(self._tool_args.get(tool_call_id) or "")
        except Exception:
            args = {}
        if not isinstance(args, dict):
            args = {}
        path = stored[0] if stored else str(
            args.get("file_path") or args.get("path") or ""
        ).strip()
        if not path:
            return ""
        if name == "Write":
            # 拿不到写入前的原文就不出卡片，避免整篇误标成新增
            if stored is None:
                return ""
            return text_diff(path, stored[1], str(args.get("content") or ""))
        old = str(args.get("old_string") or "")
        new = str(args.get("new_string") or "")
        if not old:
            return ""
        if stored is None or old not in stored[1]:
            # 原文没读到（新建 / 路径漂移）：退回片段对比，至少能看到改了什么
            return text_diff(path, old, new)
        base = stored[1]
        after = (
            base.replace(old, new)
            if args.get("replace_all")
            else base.replace(old, new, 1)
        )
        return text_diff(path, base, after)

    def _skill_arg(self, tool_call_id: str) -> str:
        raw = self._tool_args.pop(tool_call_id, "")
        try:
            return str(json.loads(raw).get("skill", ""))
        except Exception:
            return ""

    def _read_skill_arg(self, tool_call_id: str) -> str:
        """Read 直接打开 skills/<name>/SKILL.md 时，也视为一次技能读取。"""
        raw = self._tool_args.get(tool_call_id, "")
        try:
            args = json.loads(raw)
        except Exception:
            return ""
        for key in ("file_path", "path"):
            name = skill_name_from_path(str(args.get(key) or ""))
            if name:
                return name
        return ""

    def _command_skill_arg(self, tool_call_id: str) -> str:
        raw = self._tool_args.get(tool_call_id, "")
        try:
            args = json.loads(raw)
        except Exception:
            return ""
        return skill_name_from_command(str(args.get("command") or ""))

    def _tool_arg(self, tool_call_id: str, key: str) -> str:
        try:
            return str(json.loads(self._tool_args.get(tool_call_id, "")).get(key, ""))
        except Exception:
            return ""

    @staticmethod
    def _tool_label(name: str) -> tuple[str, str]:
        # 映射表与子代理页共用一份，避免两处各写一遍然后慢慢漂移
        return tool_label(name)


