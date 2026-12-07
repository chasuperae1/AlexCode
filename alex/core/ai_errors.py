"""模型失败的归因层，口径对齐 opencode 的 ``AIError``。

opencode 不会直接对异常做字符串匹配后 `sleep + retry`：它先把失败归成带
``reason`` 的结构（RateLimit / ProviderInternal / Transport /
InvalidProviderOutput / UnknownProvider…），再用 ``isRetryable`` 决定这次
要不要重来。这里搬同样的结构，只是 Python 没有 Effect 的 tagged union，
用 dataclass 的 ``kind`` 字段表达。

判定顺序照抄 ``packages/ai/src/provider-error.ts``：上下文溢出 → 413 →
thinking 签名 → 内容政策 → 配额 → 鉴权 → 429 限流 → 408/409/5xx →
其余 4xx → 未知。顺序很重要：429 的 body 里也常出现 “too many tokens”，
先判溢出就会把限流当成长上下文，永远重试不成功。

字符串只作兜底：真实 provider 的「暂时性故障」经常以分类器想象不到的
形状出现，所以 ``unknown`` 是否可重试由调用方决定（模型调用抛出的失败
按 opencode 口径可重试，harness 自身的 bug 不可重试）。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Final

# ---------------------------------------------------------------------------
# reason
# ---------------------------------------------------------------------------

#: 一次失败的原因。``retry_after_ms`` 只对限流与服务端故障有意义；
#: ``transport_code`` 是系统错误码（ECONNRESET / ENOTFOUND…）。
KINDS: Final = (
    "rate_limit",
    "quota",
    "auth",
    "content_policy",
    "invalid_request",
    "context_overflow",
    "payload_too_large",
    "invalid_reasoning",
    "provider",
    "transport",
    "incomplete_stream",
    "timeout",
    "unsupported",
    "unknown",
)

#: 系统层「这台机器到不了 provider」的错误码。opencode 把它们单独预算：
#: 断网、VPN 掉了、路由器重启，通常比一次请求的容错时间长得多。
UNREACHABLE_CODES: Final = frozenset(
    {"ENOTFOUND", "EAI_AGAIN", "ENETUNREACH", "EHOSTUNREACH", "ENETDOWN"}
)

_AUTH_CODES: Final = frozenset(
    {
        "authentication_error",
        "permission_error",
        "permission_denied",
        "api_key_invalid",
        "invalid_api_key",
    }
)
_QUOTA_CODES: Final = frozenset(
    {
        "insufficient_quota",
        "usage_not_included",
        "billing_error",
        "gousagelimiterror",
        "budgetlimiterror",
        "freeusagelimiterror",
        "creditlimitexceeded",
    }
)
_SERVER_CODES: Final = frozenset(
    {
        "api_error",
        "internal_error",
        "internalserverexception",
        "modelstreamerrorexception",
        "overloaded_error",
        "server_error",
        "server_is_overloaded",
        "slow_down",
        "serviceunavailableexception",
    }
)
_INVALID_REQUEST_CODES: Final = frozenset(
    {
        "model_not_found",
        "invalid_prompt",
        "invalid_request",
        "invalid_request_error",
        "validationexception",
    }
)
_CONTENT_POLICY_CODES: Final = frozenset(
    {
        "content_filter",
        "content_moderation",
        "responsibleaipolicyviolation",
        "content_policy_violation",
        "image_content_policy_violation",
        "cyber_policy",
        "refusal",
        "datainspectionfailed",
        "moderation_blocked",
        "safety",
        "prohibited_content",
        "blocklist",
        "image_safety",
        "content_blocked",
        "sensitive_words_detected",
    }
)

# 上下文溢出的说法。排除项见 ``_is_context_overflow``：限流与「输出上限」
# 的文案里也会出现 too many tokens，不能被当成溢出。
_OVERFLOW_TEXT: Final = re.compile(
    "|".join(
        [
            r"prompt is too long",
            r"input is too long for",
            r"exceeds? (?:the )?(?:model'?s )?maximum context length",
            r"context[_ ]length[_ ]exceeded",
            r"context window",
            r"maximum context length is",
            r"reduce the length of the messages",
            r"too many tokens",
            r"input tokens exceeds?",
            r"request_too_large",
            r"maximum prompt length",
        ]
    ),
    re.I,
)
_OVERFLOW_EXCLUSIONS: Final = re.compile(
    "|".join(
        [
            r"rate limit",
            r"too many requests",
            r"max[_ ]tokens must be less than",
            r"too many tokens(?: per day)?, please wait",
        ]
    ),
    re.I,
)
_PAYLOAD_TEXT: Final = re.compile(
    r"request entity too large|payload too large|request too large", re.I
)
_SIGNATURE_TEXT: Final = re.compile(
    r"invalid \W?signature\W? in \W?thinking\W? block", re.I
)
_CONTENT_POLICY_TEXT: Final = re.compile(
    "|".join(
        [
            r"violating our usage policy",
            r"content[-_ ]?policy",
            r"rejected (?:as a result of our|by the) safety system",
            r"blocked by content filtering policy",
            r"detected potentially unsafe",
        ]
    ),
    re.I,
)
_QUOTA_TEXT: Final = re.compile(
    "|".join(
        [
            r"insufficient[-_ ]?(?:quota|balance)",
            r"exceeded your current quota",
            r"quota[-_ ]?exceeded",
            r"budget exceeded",
            r"usage limit",
            r"plan does not yet include",
            r"check your plan and billing",
        ]
    ),
    re.I,
)
_AUTH_TEXT: Final = re.compile(r"incorrect api key provided", re.I)
_RATE_LIMIT_TEXT: Final = re.compile(
    r"rate increased too quickly|rate[-_ ]?limit|too[_ ]?many[_ ]?requests", re.I
)
_SERVER_TEXT: Final = re.compile(
    "|".join(
        [
            r"\b(?:try again|retry (?:the |this |your )?request|try (?:the |this |your )?request again)\b",
            r"at capacity",
            r"overloaded",
            r"temporarily unavailable",
            r"service[-_ ]?unavailable",
            r"(?:server|internal)[-_ ]?error",
            r"server (?:is )?busy",
            r"provider returned (?:an )?error",
            r"upstream (?:connect|connection|request)",
            r"connection reset",
            r"connection aborted",
            r"connection closed",
            r"server disconnected",
            r"stream ended",
            r"stream failed",
            r"incomplete stream",
            r"bad gateway",
            r"gateway timeout",
        ]
    ),
    re.I,
)
_RETRY_AFTER_TEXT: Final = re.compile(r"try again in ([0-9.]+)\s*(ms|s)", re.I)
_CODE_FIELD: Final = re.compile(r'"code"\s*:\s*"([^"]+)"', re.I)
_CODE_NAMES: Final = re.compile(
    r"\b(" + "|".join(sorted(_SERVER_CODES | _AUTH_CODES | _QUOTA_CODES)) + r")\b",
    re.I,
)
_TRANSPORT_NAMES: Final = frozenset(
    {
        "APIConnectionError",
        "APITimeoutError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "BrokenResourceError",
        "ClosedResourceError",
        "EndOfStream",
        "IncompleteReadError",
        "StreamConsumedError",
        "StreamError",
        "ClientConnectorError",
        "ServerDisconnectedError",
    }
)
_TRANSPORT_TEXT: Final = re.compile(
    r"ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|"
    r"ENETDOWN|connection reset|connection aborted|connection refused|"
    r"server disconnected|incomplete read|stream ended|stream failed|"
    r"stream disconnected|network is down|network is unreachable|"
    r"no route to host|name or service not known|name resolution|timed out|timeout",
    re.I,
)

#: 文本里的系统故障说法 → 归一到 errno 名字，供 ``unreachable`` 判定复用。
_TRANSPORT_TEXT_CODES: Final = (
    (re.compile(r"temporary failure in name resolution", re.I), "EAI_AGAIN"),
    (re.compile(r"name or service not known|name resolution|host not found", re.I), "ENOTFOUND"),
    (re.compile(r"network is (?:down|unreachable)", re.I), "ENETUNREACH"),
    (re.compile(r"no route to host", re.I), "EHOSTUNREACH"),
    (re.compile(r"connection refused", re.I), "ECONNREFUSED"),
    (re.compile(r"connection reset", re.I), "ECONNRESET"),
    (re.compile(r"stream disconnected|incomplete read|stream ended|stream failed", re.I), "EINCOMPLETE"),
    (re.compile(r"timed out|timeout", re.I), "ETIMEDOUT"),
)


@dataclass(frozen=True)
class AIReason:
    """一次失败的归因结果；字段与 opencode 的 ``AIErrorDetails`` 对齐。"""

    kind: str
    message: str
    status: int | None = None
    code: str | None = None
    retry_after_ms: float | None = None
    #: provider 用 ``x-should-retry`` 明确表态时以它为准
    retry_hint: bool | None = None
    transport_code: str | None = None
    #: 失败是否来自模型调用本身（而不是 harness 自己的 bug）
    from_model: bool = False
    #: 这次失败发生时，已经向界面吐过正文/工具调用
    partial: bool = False
    #: 是否是超时类失败（单独限次，见 ``MAX_TIMEOUT_RETRIES``）
    timed_out: bool = False

    @property
    def retryable(self) -> bool:
        """照抄 ``AIError.isRetryable`` 的判定。"""
        if self.retry_hint is not None:
            return self.retry_hint
        if self.kind in ("rate_limit", "provider"):
            return True
        if self.kind == "transport":
            # Python 侧拿不到 opencode 的 delivery 状态：连接层抛出来的
            # 失败都没有明确“已被拒绝”的证据，按可重试处理。
            return True
        if self.kind == "incomplete_stream":
            return True
        if self.kind == "unknown":
            # 只有模型调用抛出的“归不了类”才重试：UnknownProvider 在
            # opencode 里是默认可重试的，但 harness 自己的异常不是。
            return self.from_model
        if self.kind == "timeout":
            return self.from_model
        return False

    @property
    def unreachable(self) -> bool:
        return (
            self.kind == "transport"
            and self.transport_code is not None
            and self.transport_code in UNREACHABLE_CODES
        )

    @property
    def interrupted_stream(self) -> bool:
        """流建立之后读失败/断流：已输出过也值得重来（另起一条）。"""
        if self.kind == "incomplete_stream":
            return True
        return self.kind == "transport" and not self.unreachable


def _status(exc: BaseException) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def _headers(exc: BaseException) -> dict[str, str]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(exc, "headers", None)
    if headers is None:
        return {}
    try:
        return {str(key).lower(): str(value) for key, value in headers.items()}
    except (AttributeError, TypeError):
        return {}


def _codes(exc: BaseException, text: str) -> list[str]:
    """从异常本体、body 与消息里收 provider 错误码，统一小写。"""
    found: list[str] = []
    body = str(getattr(exc, "body", "") or "") or text
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        for shape in (payload.get("error"), payload):
            if isinstance(shape, dict):
                for key in ("code", "type"):
                    value = shape.get(key)
                    if isinstance(value, str):
                        found.append(value.lower())
    found.extend(match.lower() for match in _CODE_FIELD.findall(text))
    found.extend(match.lower() for match in _CODE_NAMES.findall(text))
    return found


def retry_after_ms(headers: dict[str, str], text: str) -> float | None:
    """provider 要求的等待：``retry-after-ms`` / ``retry-after`` / 正文提示。"""
    raw = headers.get("retry-after-ms")
    if raw:
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            pass
    raw = headers.get("retry-after")
    if raw:
        try:
            return max(0.0, float(raw) * 1000.0)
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
                    (stamp - datetime.now(timezone.utc)).total_seconds() * 1000.0,
                )
    match = _RETRY_AFTER_TEXT.search(text)
    if match:
        value = float(match.group(1))
        return value if match.group(2).lower() == "ms" else value * 1000.0
    return None


def _is_context_overflow(text: str, status: int | None) -> bool:
    if status == 429 or _OVERFLOW_EXCLUSIONS.search(text):
        return False
    return bool(_OVERFLOW_TEXT.search(text))


def _transport_code(exc: BaseException, text: str) -> str | None:
    value = getattr(exc, "errno", None)
    if isinstance(value, str):
        return value
    for pattern, code in _TRANSPORT_TEXT_CODES:
        if pattern.search(text):
            return code
    match = re.search(
        r"\b(ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ENETUNREACH|"
        r"EHOSTUNREACH|ENETDOWN|EPIPE|ETIMEDOUT)\b",
        text,
    )
    return match.group(1) if match else None


def _looks_transport(exc: BaseException, text: str) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError)):
        return True
    if type(exc).__name__ in _TRANSPORT_NAMES:
        return True
    return bool(_TRANSPORT_TEXT.search(text))


def classify(
    exc: BaseException,
    *,
    from_model: bool = True,
    partial: bool = False,
) -> AIReason:
    """把异常归成 ``AIReason``；``from_model`` 区分模型调用与 harness 自身。"""
    status = _status(exc)
    headers = _headers(exc)
    text = str(exc)
    codes = _codes(exc, text)
    hint_raw = headers.get("x-should-retry", "").strip().lower()
    hint = True if hint_raw == "true" else False if hint_raw == "false" else None
    wait = retry_after_ms(headers, text)

    def reason(kind: str, **extra: Any) -> AIReason:
        return AIReason(
            kind=kind,
            message=text or type(exc).__name__,
            status=status,
            code=extra.pop("code", codes[0] if codes else None),
            retry_after_ms=wait,
            retry_hint=hint,
            from_model=from_model,
            partial=partial,
            **extra,
        )

    client_side = status is None or 400 <= status < 500
    if client_side and _is_context_overflow(text, status):
        return reason("context_overflow")
    if status == 413 or _PAYLOAD_TEXT.search(text):
        return reason("payload_too_large")
    if client_side and status != 429 and _SIGNATURE_TEXT.search(text):
        return reason("invalid_reasoning")
    if any(code in _CONTENT_POLICY_CODES for code in codes) or (
        client_side and _CONTENT_POLICY_TEXT.search(text)
    ):
        return reason("content_policy")
    if status == 402 or any(code in _QUOTA_CODES for code in codes) or (
        status == 429 and _QUOTA_TEXT.search(text)
    ):
        return reason("quota")
    if status in (401, 403) or any(code in _AUTH_CODES for code in codes) or (
        status == 400 and _AUTH_TEXT.search(text)
    ):
        return reason("auth")
    if status == 429 or any(
        "rate_limit" in code or code == "too_many_requests" for code in codes
    ):
        return reason("rate_limit")
    if _RATE_LIMIT_TEXT.search(text) and status in (None, 429):
        return reason("rate_limit")
    if status in (408, 409) or (status is not None and status >= 500):
        return reason("provider")
    if status is None and _SERVER_TEXT.search(text) and not text.lower().startswith(
        "upstream stream"
    ):
        return reason("provider")
    if any(code in _INVALID_REQUEST_CODES for code in codes):
        return reason("invalid_request")
    if status is not None and 400 <= status < 500:
        return reason("invalid_request")
    if _looks_transport(exc, text):
        code = _transport_code(exc, text)
        timed_out = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or bool(
            re.search(r"timed out|timeout", text, re.I)
        )
        return reason(
            "transport",
            transport_code=code,
            code=code,
            timed_out=timed_out,
        )
    return reason("unknown")


def describe(reason: AIReason, limit: int = 96) -> str:
    """给状态栏用的一行说明。"""
    text = " ".join(reason.message.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    label = reason.kind.replace("_", " ")
    return f"{label}: {text}" if text else label
