"""模型调用的重试层：把 opencode 的调度策略搬到 Python。

opencode 的重试不是一个 ``for`` 循环加 ``sleep``，而是四张互相独立的预算表
（``packages/core/src/model-retry.ts``）：

1. **一般失败**：指数退避 2s→4s→8s，单次间隔封顶 10s，最多 10 次，
   全程约 84 秒，最后做 0.8–1.2 的抖动；
2. **provider 主动要求等待**（429 / 5xx 带 ``retry-after``）：取
   ``max(退避, 服务端值)``，服务端值封顶 15 分钟 —— 限流窗口通常就是几十秒，
   按自己的指数退避去猜只会一直撞墙；
3. **到不了 provider**（ENOTFOUND / EAI_AGAIN / ENETUNREACH / EHOSTUNREACH /
   ENETDOWN）：从第一次失败起最长 1 小时、间隙封顶 30 秒。断网/VPN 掉线
   恢复得比 84 秒慢得多，用一般预算会过早放弃；``ECONNREFUSED`` 不算，
   那是本地配置错了，重试没有意义；
4. **超时**：单独限 3 次，不和一般预算混在一起 —— 网关超时往往是请求真的
   卡死了，重 10 次只会把时间翻十倍。

判定本身交给 :mod:`alex.core.ai_errors`；这里只负责“等多久、还能等几次”。
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Any, Callable

from alex.core.ai_errors import AIReason, classify, describe

DEFAULT_ATTEMPTS = 10
"""包含第一次在内的总尝试次数，对齐 opencode 的 10 次。"""

DEFAULT_BASE_SECONDS = 2.0
DEFAULT_MAX_SECONDS = 10.0
"""单次等待上限，对齐 opencode 的 10 秒（不是 v1 的 30 秒）。"""

DEFAULT_MAX_RETRY_AFTER = 900.0
"""provider 要求的等待上限（15 分钟）。"""

DEFAULT_UNREACHABLE_WINDOW = 3600.0
"""网络不可达时，从第一次失败起最多等 1 小时。"""

DEFAULT_UNREACHABLE_CAP = 30.0
"""网络不可达时，单次等待上限 30 秒。"""

DEFAULT_TIMEOUT_ATTEMPTS = 3
"""超时类失败单独限次，对齐 opencode 的 ``MAX_TIMEOUT_RETRIES``。"""

JITTER = 0.2
"""抖动幅度：0.8–1.2 倍，避免一群客户端同时回到 provider。"""


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = DEFAULT_ATTEMPTS
    base: float = DEFAULT_BASE_SECONDS
    #: 单次等待上限（一般失败）。字段名沿用旧配置的 ``cap``。
    cap: float = DEFAULT_MAX_SECONDS
    max_retry_after: float = DEFAULT_MAX_RETRY_AFTER
    unreachable_window: float = DEFAULT_UNREACHABLE_WINDOW
    unreachable_cap: float = DEFAULT_UNREACHABLE_CAP
    timeout_attempts: int = DEFAULT_TIMEOUT_ATTEMPTS

    @property
    def max_wait(self) -> float:
        """一次调用最坏情况下的等待总时长，日志里用得上。"""
        total = 0.0
        for index in range(1, self.attempts):
            total += min(self.cap, self.base * (2 ** (index - 1)))
        return total * (1 + JITTER)


def policy_from_config(cfg: dict | None = None) -> RetryPolicy:
    """从 ``config.json`` 的 ``model`` 段读重试参数，缺省用 opencode 的值。"""
    cfg = cfg or {}

    def number(key: str, default: float) -> float:
        try:
            value = float(cfg.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value >= 0 else default

    attempts = int(number("retry_attempts", DEFAULT_ATTEMPTS))
    return RetryPolicy(
        attempts=max(1, attempts),
        base=number("retry_base_seconds", DEFAULT_BASE_SECONDS),
        cap=number("retry_max_seconds", DEFAULT_MAX_SECONDS),
        max_retry_after=number("retry_max_after_seconds", DEFAULT_MAX_RETRY_AFTER),
        unreachable_window=number(
            "retry_unreachable_seconds", DEFAULT_UNREACHABLE_WINDOW
        ),
        unreachable_cap=number("retry_unreachable_max_seconds", DEFAULT_UNREACHABLE_CAP),
        timeout_attempts=max(
            1, int(number("retry_timeout_attempts", DEFAULT_TIMEOUT_ATTEMPTS))
        ),
    )


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def reason_for(exc: BaseException, model: Any = None) -> AIReason:
    """归因，并尊重 provider 自己声明的可重试异常类型。"""
    reason = classify(exc, from_model=True)
    if reason.retryable or reason.kind != "unknown":
        # 已经能明确归类的失败不改判：上下文溢出、鉴权、内容政策即使
        # provider 把它声明成“可重试异常类型”，也不该重试。
        return reason
    declared = getattr(model, "_get_retryable_exceptions", None)
    if declared is not None:
        try:
            types = declared()
        except Exception:  # provider 覆盖实现抛错时保持原判定
            types = ()
        if types and isinstance(exc, tuple(types)):
            # provider 明确把这类异常标成“可重试”，但文本归因没认出来时，
            # 以 provider 的声明为准（与 opencode 里 retryHint 优先等价）。
            return AIReason(
                kind="provider",
                message=reason.message,
                status=reason.status,
                code=reason.code,
                retry_after_ms=reason.retry_after_ms,
                retry_hint=True,
                transport_code=reason.transport_code,
                from_model=True,
                partial=reason.partial,
                timed_out=reason.timed_out,
            )
    return reason


def is_retryable(exc: BaseException, model: Any = None) -> bool:
    """暂时性故障返回 True；鉴权、额度、超长上下文一律不重试。"""
    return reason_for(exc, model).retryable


def retry_after_seconds(exc: BaseException) -> float | None:
    """读 provider 的 retry-after 头/正文提示，拿不到返回 None。"""
    reason = classify(exc)
    if reason.retry_after_ms is None:
        return None
    return reason.retry_after_ms / 1000.0


def backoff(attempt: int, policy: RetryPolicy) -> float:
    """``attempt`` 从 1 起：2s、4s、8s、10s、10s…"""
    return min(policy.cap, policy.base * (2 ** max(0, attempt - 1)))


def jittered(seconds: float) -> float:
    return seconds * (1 + random.uniform(-JITTER, JITTER))


def delay_for(reason: AIReason, attempt: int, policy: RetryPolicy) -> float:
    """按失败类型选预算表，算出这次该等多久。"""
    wait = backoff(attempt, policy)

    if reason.unreachable:
        # 断网：间隙封顶 30 秒，但整段预算由 ``_Budget`` 按 1 小时窗口截断。
        return jittered(min(policy.unreachable_cap, wait))

    if reason.kind in ("rate_limit", "provider") and reason.retry_after_ms:
        # provider 说了等多久时才抬高间隔；没有提示就走普通指数退避。
        server = min(reason.retry_after_ms / 1000.0, policy.max_retry_after)
        return jittered(max(wait, server))

    return jittered(wait)


def retry_delay(exc: BaseException, attempt: int, policy: RetryPolicy) -> float:
    return delay_for(classify(exc), attempt, policy)




def _chunk_starts_output(chunk: Any) -> bool:
    """这一块是否算“已经给用户看过东西”。

    opencode 用 ``outputStarted`` 决定重试时是原地续跑还是另起一条；它看的
    是真正的正文/工具调用，而不是“收到过任意一个数据包”。很多 provider 会
    在正文之后补一个只有元数据的推理块或 usage 块，把它当成“已输出”会让
    一次本可以原地重试的失败被直接判死。
    """
    if isinstance(chunk, str):
        return bool(chunk.strip())
    if isinstance(chunk, dict):
        kind = str(chunk.get("type") or "")
        if kind in _OUTPUT_BLOCK_TYPES:
            return True
        text = chunk.get("text")
        return isinstance(text, str) and bool(text.strip())
    content = getattr(chunk, "content", None)
    if isinstance(content, (list, tuple)):
        for block in content:
            if isinstance(block, dict):
                kind = str(block.get("type") or "")
            else:
                kind = str(getattr(block, "type", "") or "")
            if kind in _OUTPUT_BLOCK_TYPES:
                return True
    text = getattr(chunk, "text", None)
    return isinstance(text, str) and bool(text.strip())


_OUTPUT_BLOCK_TYPES = frozenset({"text", "tool_use", "tool_call", "tool_result"})


class _Budget:
    """一次模型调用内共享的尝试次数与各类预算。"""

    __slots__ = ("attempts", "used", "timeouts", "unreachable_since")

    def __init__(self, policy: RetryPolicy) -> None:
        self.attempts = policy.attempts
        self.used = 0
        self.timeouts = 0
        self.unreachable_since: float | None = None

    def take(self) -> int:
        self.used += 1
        return self.used

    @property
    def exhausted(self) -> bool:
        return self.used >= self.attempts


class RetryingModel:
    """把任意 ``ChatModelBase`` 包一层重试；其余属性全部透传给内层模型。"""

    def __init__(
        self,
        inner: Any,
        policy: RetryPolicy | None = None,
        on_retry: Callable[[int, int, float, str], None] | None = None,
    ) -> None:
        self._inner = inner
        self._policy = policy or RetryPolicy()
        self._on_retry = on_retry

    def __getattr__(self, item: str) -> Any:
        return getattr(object.__getattribute__(self, "_inner"), item)

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------
    async def __call__(
        self,
        messages: list,
        tools: list | None = None,
        tool_choice: Any | None = None,
        **kwargs: Any,
    ) -> Any:
        constants = (messages, tools, tool_choice, kwargs)
        budget = _Budget(self._policy)
        first = await self._open(*constants, budget=budget)
        if not hasattr(first, "__aiter__"):
            return first
        return self._stream(first, constants, budget)

    async def generate_structured_output(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call_with_retry(
            lambda: self._inner.generate_structured_output(*args, **kwargs)
        )

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    async def _open(
        self,
        messages: list,
        tools: list | None,
        tool_choice: Any,
        kwargs: dict,
        *,
        budget: _Budget,
    ) -> Any:
        while True:
            budget.take()
            try:
                return await self._inner(
                    messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    **kwargs,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._can_retry(exc, budget):
                    raise
                await self._wait(exc, budget)

    async def _call_with_retry(self, call: Callable[[], Any]) -> Any:
        budget = _Budget(self._policy)
        while True:
            budget.take()
            try:
                return await call()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._can_retry(exc, budget):
                    raise
                await self._wait(exc, budget)

    async def _stream(self, first: Any, constants: tuple, budget: _Budget) -> Any:
        messages, tools, tool_choice, kwargs = constants
        stream = first
        while True:
            try:
                output_started = False
                async for chunk in stream:
                    if _chunk_starts_output(chunk):
                        output_started = True
                    yield chunk
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 已经给用户看过正文/工具调用就不再重试：重来会让界面上的
                # 文字重复一遍。这种“半截”失败交给会话层决定要不要另起一条。
                if output_started or not self._can_retry(exc, budget):
                    raise
                await self._close_stream(stream)
                await self._wait(exc, budget)
                stream = await self._open(
                    messages, tools, tool_choice, kwargs, budget=budget
                )

    def _can_retry(self, exc: BaseException, budget: _Budget) -> bool:
        if budget.exhausted:
            return False
        reason = reason_for(exc, self._inner)
        if not reason.retryable:
            return False
        if reason.timed_out or reason.kind == "timeout":
            budget.timeouts += 1
            if budget.timeouts > self._policy.timeout_attempts:
                return False
        if reason.unreachable:
            now = time.monotonic()
            if budget.unreachable_since is None:
                budget.unreachable_since = now
            elif now - budget.unreachable_since > self._policy.unreachable_window:
                return False
        return True

    async def _wait(self, exc: BaseException, budget: _Budget) -> None:
        reason = reason_for(exc, self._inner)
        delay = delay_for(reason, budget.used, self._policy)
        if self._on_retry is not None:
            try:
                self._on_retry(
                    budget.used, budget.attempts, delay, describe(reason)
                )
            except Exception:  # 展示层出错不能影响重试
                pass
        await _sleep(delay)

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        aclose = getattr(stream, "aclose", None)
        if aclose is None:
            return
        try:
            result = aclose()
            if hasattr(result, "__await__"):
                await result
        except Exception:  # 关不掉的残流不影响重试
            pass
