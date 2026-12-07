"""模型调用的重试层：按 opencode 的口径把暂时性故障吃掉。

框架自带的 ``ChatModelBase.__call__`` 有一层重试，但它只覆盖"请求还没返回、
异常在 ``__call__`` 里抛出"的情况；流一旦建立，之后的读取错误会被直接抛给会话
（``upstream stream failed`` 就属于这一类）。这里补两层：

1. 建流之前的失败（429 / 5xx / 连接错误）按退避重试，读 ``retry-after``；
2. 建流成功但**还没吐出任何内容**就断了，整次请求重来。

只要已经吐过内容就不再重试，否则界面上的文字会重复一遍。
"""

from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any, Callable

DEFAULT_ATTEMPTS = 10
"""包含第一次在内的总尝试次数，对齐 opencode 的 10 次。"""

DEFAULT_BASE_SECONDS = 2.0
DEFAULT_MAX_SECONDS = 30.0
DEFAULT_MAX_RETRY_AFTER = 900.0
"""provider 要求的等待上限（15 分钟）。"""

_NOT_RETRYABLE_HINTS = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "insufficient_quota",
    "invalid_api_key",
    "invalid_request_error",
    "content_policy",
    "content_filter",
)

_STATUS_NOT_RETRYABLE = {400, 401, 403, 404, 405, 422}

_TRANSPORT_NAMES = {
    "APIConnectionError",
    "APITimeoutError",
    "RateLimitError",
    "InternalServerError",
    "ConnectError",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "RemoteProtocolError",
    "BrokenResourceError",
    "ClosedResourceError",
    "EndOfStream",
    "IncompleteRead",
    "StreamConsumedError",
    "StreamError",
}

_TRANSPORT_HINTS = (
    "stream ended",
    "stream failed",
    "incomplete stream",
    "connection reset",
    "connection aborted",
    "connection closed",
    "temporarily unavailable",
    "server disconnected",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "overloaded",
    "timed out",
)


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = DEFAULT_ATTEMPTS
    base: float = DEFAULT_BASE_SECONDS
    cap: float = DEFAULT_MAX_SECONDS
    max_retry_after: float = DEFAULT_MAX_RETRY_AFTER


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
    )


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def is_retryable(exc: BaseException, model: Any = None) -> bool:
    """暂时性故障返回 True；鉴权、额度、超长上下文一律不重试。"""
    text = str(exc).lower()
    if any(hint in text for hint in _NOT_RETRYABLE_HINTS):
        return False

    status = _status_code(exc)
    if status in _STATUS_NOT_RETRYABLE:
        return False

    classified = getattr(model, "_get_retryable_exceptions", None)
    if classified is not None:
        try:
            types = classified()
        except Exception:  # provider 覆盖实现抛错时退回名字判断
            types = ()
        if types and isinstance(exc, tuple(types)):
            return True

    if status is not None:
        return status >= 500 or status in {408, 409, 425, 429}

    if type(exc).__name__ in _TRANSPORT_NAMES:
        return True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    return any(hint in text for hint in _TRANSPORT_HINTS)


def retry_after_seconds(exc: BaseException) -> float | None:
    """读 provider 的 retry-after 头/正文提示，拿不到返回 None。"""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        for key in ("retry-after-ms",):
            raw = headers.get(key)
            if raw:
                try:
                    return max(0.0, float(raw) / 1000.0)
                except (TypeError, ValueError):
                    pass
        raw = headers.get("retry-after")
        if raw:
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                try:
                    stamp = parsedate_to_datetime(str(raw))
                except (TypeError, ValueError):
                    stamp = None
                if stamp is not None:
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    return max(
                        0.0,
                        (stamp - datetime.now(timezone.utc)).total_seconds(),
                    )

    match = re.search(r"try again in ([0-9.]+)\s*(ms|s)", str(exc), re.I)
    if match:
        value = float(match.group(1))
        return value / 1000.0 if match.group(2).lower() == "ms" else value
    return None


def retry_delay(exc: BaseException, attempt: int, policy: RetryPolicy) -> float:
    """退避：优先 provider 的 retry-after，否则指数退避加一点抖动。"""
    server = retry_after_seconds(exc)
    if server is not None:
        return min(server, policy.max_retry_after)
    base = min(policy.cap, policy.base * (2 ** max(0, attempt - 1)))
    return base + random.uniform(0, base * 0.2)


def _reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    if len(text) > 120:
        text = text[:117] + "…"
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class _Budget:
    """一次模型调用内共享的尝试次数：建流与流重开都从这里取号。"""

    __slots__ = ("attempts", "used")

    def __init__(self, attempts: int) -> None:
        self.attempts = attempts
        self.used = 0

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
        budget = _Budget(self._policy.attempts)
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
        budget = _Budget(self._policy.attempts)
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
                has_chunk = False
                async for chunk in stream:
                    has_chunk = True
                    yield chunk
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 已经吐过内容就不再重试：重来会让界面上的文字重复一遍
                if has_chunk or not self._can_retry(exc, budget):
                    raise
                await self._close_stream(stream)
                await self._wait(exc, budget)
                stream = await self._open(
                    messages, tools, tool_choice, kwargs, budget=budget
                )

    def _can_retry(self, exc: BaseException, budget: _Budget) -> bool:
        if budget.exhausted:
            return False
        return is_retryable(exc, self._inner)

    async def _wait(self, exc: BaseException, budget: _Budget) -> None:
        delay = retry_delay(exc, budget.used, self._policy)
        if self._on_retry is not None:
            try:
                self._on_retry(budget.used, budget.attempts, delay, _reason(exc))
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
