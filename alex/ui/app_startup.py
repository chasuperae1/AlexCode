"""AlexApp 的启动流程：连接 daemon、初始化、加载遮罩、断线重连。"""

from __future__ import annotations

import asyncio

from alex.config import ROOT
from alex.daemon.client import DaemonClient, LinkError, LocalLink
from alex.ui.boot import LoadingOverlay
from alex.ui.constants import _BOOT_LABELS, _BOOT_ORDER
from alex.ui.facade import _facade
from alex.ui.widgets import PromptInput


class StartupMixin:
    """启动流程：连接 daemon、初始化、加载遮罩、断线重连。"""

    def _boot_set(self, stage: str, status: str, detail: str = "") -> None:
        entry = self._boot.get(stage)
        if entry is None:
            entry = {"label": stage, "status": "idle", "detail": ""}
            self._boot[stage] = entry
        entry["status"] = status
        entry["detail"] = detail
        self._refresh_loading()

    def _refresh_loading(self) -> None:
        if not self._loading_visible:
            return
        try:
            # 阶段未上报的先用占位项补齐，加载页从第一帧到结束都是同一套布局
            stages = []
            for key in _BOOT_ORDER:
                entry = self._boot.get(key) or {
                    "label": _BOOT_LABELS[key],
                    "status": "idle",
                    "detail": "",
                }
                stages.append({"stage": key, **entry})
            self.query_one("#loading", LoadingOverlay).update_stages(
                stages, self._boot_frame
            )
        except Exception:
            pass

    def _hide_loading(self) -> None:
        if not self._loading_visible:
            return
        self._loading_visible = False
        try:
            self.query_one("#loading", LoadingOverlay).remove()
        except Exception:
            pass

    async def _initialize(self) -> None:
        """连接会话（后台 daemon 或同进程），之后全部由事件驱动渲染。"""
        self._boot_set("daemon", "active", "connecting…")
        tab = self._active_tab()
        try:
            if self._no_daemon:
                self.link = LocalLink.create()
                if tab is not None:
                    tab.link = self.link
            else:
                if tab is None:
                    raise LinkError("no workspace tab")
                self.link = await self._attach_tab(tab)
                if self.link is None:
                    raise LinkError("workspace tab closed")
        except (LinkError, OSError, asyncio.TimeoutError) as exc:
            self._init_failed(str(exc))
            return
        self._boot_set(
            "daemon",
            "done",
            "in-process" if isinstance(self.link, LocalLink) else "connected",
        )
        try:
            if isinstance(self.link, LocalLink):
                self.link.on_event(self._on_session_event)
                # 同进程模式没有握手：startup 会自己发一次 snapshot
                await self.link.startup()
            # 后台 daemon：_attach_tab 已经订阅事件并等过握手快照，不再重放一次
        except Exception as exc:
            self._init_failed(str(exc))
            return
        # 上次开着的其它标签：先接回来只更新状态徽标，等切过去再铺界面
        if not self._no_daemon:
            self.run_worker(self._attach_restored_tabs(), group="tabs")
        else:
            self.notify(
                "In-process mode (--no-daemon): one workspace only — "
                "restart without the flag to get workspace tabs",
                severity="warning",
                timeout=6,
            )
        self._refresh_tabs_bar()

    def _init_failed(self, message: str) -> None:
        """初始化失败：必须解除遮罩，否则界面永远停在连接中。"""
        self._boot_set("daemon", "failed", message)
        self._hide_loading()
        try:
            self.query_one("#prompt", PromptInput).disabled = False
        except Exception:
            pass
        self.notify(
            f"Init failed: {message}", title="Init failed", severity="error", timeout=10
        )

    def _on_link_closed(self) -> None:
        if self._healing:
            # 断链后正在后台重连：先不提示断开，接回去会发 “Reconnected”
            return
        self.notify(
            "Disconnected from the background session",
            title="Disconnected",
            severity="warning",
            timeout=8,
        )

    def _on_link_lost(self, tab=None) -> None:
        """传输层断开（超限行、心跳超时）：后台重连，用 resync 补事件。

        带上触发它的标签：等重连 worker 跑起来时活动标签可能已经换了。
        """
        if self._healing:
            return
        self._healing = True
        self._healing_tab = tab or self._active_tab()
        self.run_worker(self._heal_link(), group="link", exclusive=True)

    async def _heal_link(self) -> None:
        tab = self._healing_tab
        try:
            await self._reconnect(resume=True, tab=tab)
        except (LinkError, OSError, asyncio.TimeoutError) as exc:
            self.notify(
                f"Reconnect failed: {exc}",
                title="Disconnected",
                severity="error",
                timeout=10,
            )
        finally:
            self._healing = False
            self._healing_tab = None

    # 删除类方法不可原样重放：断链时服务端可能已经执行过。带 op_id 时由
    # 服务端幂等表去重，才允许在重连后重试一次。
    _IDEMPOTENT_RETRY_METHODS = frozenset(
        {"delete_rule", "delete_skill", "delete_memory"}
    )

    # 只有"请求没送到 / 响应丢了"才值得重连重试。服务端已经答复了错误的
    # （save_failed、busy、stale_*…）重试只会变成重复请求：保存失败时目标
    # 文件多半还被占着，再发一次照样失败，最后把异常抛进 worker。
    _TRANSPORT_ERROR_CODES = frozenset({"link_error", "connection_closed"})

    async def _rpc(self, method: str, **params):
        """调用会话；连接失效时自动重连并重试一次。

        删除必须带 ``op_id`` 才重试：没有幂等键的一删就可能删两次，那就宁可
        把"结果未知"抛给调用方，让它提示用户去核对。
        """
        if method != "describe":
            self._settings_cache = None
        if self.link is None:
            await self._reconnect(resume=True)
        try:
            return await self.link.rpc(method, **params)
        except LinkError as exc:
            if method in self._IDEMPOTENT_RETRY_METHODS and not params.get("op_id"):
                raise LinkError(
                    f"{exc} (not retried: no idempotency key)",
                    code="result_unknown",
                    unknown=True,
                ) from exc
            answered = (
                exc.code not in self._TRANSPORT_ERROR_CODES
                and not getattr(exc, "unknown", False)
            )
            if answered:
                raise
            await self._reconnect(resume=True)
            return await self.link.rpc(method, **params)

    async def _reconnect(self, resume: bool = False, tab=None) -> None:
        """重建某条标签连接；resume 让同一个 daemon 用 resync 补发断开期间的事件。

        断链与 RPC 失败可能同时触发重连，用锁串行化。旧连接的拆卸、续连令牌
        和新连接都交给 ``_attach_tab`` 在标签锁里完成：以前这里在锁外先拆、
        再 ``startup=False`` 自己握手，两条重连撞上就会各自留一条连接。
        """
        async with self._link_lock:
            target = tab or self._active_tab()
            if target is None:
                raise LinkError("no workspace tab")
            current = target.link
            token = (
                current.resume_token()
                if resume and isinstance(current, DaemonClient)
                else None
            )
            if token is not None and getattr(current, "_pending_ui", 0):
                # 旧连接还有已读但没派发的事件：续连位置算不准，
                # 退回完整快照，别用超前的接收序号把这几条跳过去
                token = None
            try:
                link = await self._attach_tab(target, resume=token)
            except (LinkError, OSError, asyncio.TimeoutError) as exc:
                self.link = None
                raise LinkError(f"reconnect failed: {exc}") from exc
            if link is None:
                raise LinkError("workspace tab closed")
            active = target is self._active_tab()
            if active:
                self.link = link
        if not active:
            # 后台标签自己接回来就好，不要打断当前工作区的界面
            return
        self.notify("Reconnected to the background session", timeout=2)

    def _on_session_event(self, kind: str, data: dict) -> None:
        try:
            self.call_later(self._handle_event, kind, data)
        except Exception:
            self._handle_event(kind, data)
