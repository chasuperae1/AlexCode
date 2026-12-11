"""项目级机密库：值只留在本机，模型只见 ``{{secret:NAME}}`` 句柄。

设计约束（四条硬前提，缺一条这套机制就是安全剧场）：

1. **单向注入**：值从用户 → 本文件 → 执行边界，永不进模型上下文、历史、
   事件日志或快照。模型拿到的是 ``{{secret:GITHUB_TOKEN}}``，不是值。
2. **输出脱敏**：任何工具回包在交给模型之前，把已登记的值替换成 ``***``；
   否则 ``Read .alex/secrets.json`` 就能把值捞回去。
3. **落盘加密**：Windows 用 DPAPI（当前用户 + 当前机器绑定），其它平台用
   ``cryptography`` 的 Fernet（密钥单独存放，权限 0600）；两者都没有时退回
   明文但只在文件权限上兜底，并在条目里标记 ``cipher: "plain"``。
   一次性值（``store: false``）连文件都不进：只在内存里活几分钟。
4. **出网逐次批准**：带句柄的调用在执行前先过一张确认卡（见
   ``SecretToolMiddleware``），主机名摆在最显眼的位置。

文件位置：``<workdir>/.alex/secrets.json``，一个项目一份，跨会话复用。
``.alex/`` 已经在仓库的 .gitignore 里，不需要额外处理。
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from agentscope.tool import ToolChunk, ToolMiddlewareBase

MASK = "***"
HANDLE_RE = re.compile(r"\{\{secret:([A-Za-z0-9_.\-]{1,64})\}\}")
_MIN_SECRET_LEN = 4
_ENTRY_KEYS = {"kind", "target", "chars", "created", "updated", "cipher", "value", "hosts"}


class SecretError(Exception):
    """机密库读写失败。"""


# --------------------------------------------------------------------- 位置
def secrets_path() -> Path:
    """当前项目的机密文件：``<workdir>/.alex/secrets.json``。"""
    from alex.config import workspace_path

    return workspace_path(create=True) / ".alex" / "secrets.json"


def key_path() -> Path:
    """非 Windows 上的加密密钥（与项目无关，跟数据根走）。"""
    from alex.config import data_path

    return data_path("keys", "secrets.key")


# --------------------------------------------------------------------- 加密
class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi(data: bytes, unprotect: bool) -> bytes | None:
    """Windows DPAPI：绑当前用户 + 当前机器，别的账户拷走也解不开。"""
    if sys.platform != "win32":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
    except AttributeError:  # 非 Windows 或不完整的 ctypes
        return None
    blob_in = _DataBlob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    if unprotect:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        )
    else:
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            "alex-secret",
            None,
            None,
            None,
            0,
            ctypes.byref(blob_out),
        )
    if not ok:
        return None
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _fernet() -> Any | None:
    """POSIX 上的 Fernet；没装 cryptography 就返回 None。"""
    try:
        from cryptography.fernet import Fernet
    except Exception:  # 未安装，退回明文
        return None
    try:
        path = key_path()
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(Fernet.generate_key())
            try:
                os.chmod(path, 0o600)
            except OSError:  # 权限收紧失败不影响可用性
                pass
        return Fernet(path.read_bytes().strip())
    except Exception:  # 密钥文件损坏：不静默覆盖，交给调用方退回明文
        return None


def protect(text: str) -> tuple[str, str]:
    """返回 ``(cipher, payload)``；payload 是 base64 文本。"""
    raw = text.encode("utf-8")
    sealed = _dpapi(raw, unprotect=False)
    if sealed is not None:
        return "dpapi", base64.b64encode(sealed).decode("ascii")
    fernet = _fernet()
    if fernet is not None:
        return "fernet", fernet.encrypt(raw).decode("ascii")
    return "plain", base64.b64encode(raw).decode("ascii")


def unprotect(cipher: str, payload: str) -> str:
    """还原明文；解不开就抛 ``SecretError``（不返回半个值）。"""
    try:
        if cipher == "dpapi":
            sealed = _dpapi(base64.b64decode(payload), unprotect=True)
            if sealed is None:
                raise SecretError("DPAPI could not open this secret on this account")
            return sealed.decode("utf-8")
        if cipher == "fernet":
            fernet = _fernet()
            if fernet is None:
                raise SecretError("cryptography is missing; cannot read this secret")
            return fernet.decrypt(payload.encode("ascii")).decode("utf-8")
        if cipher == "plain":
            return base64.b64decode(payload).decode("utf-8")
    except SecretError:
        raise
    except Exception as exc:  # 损坏 / 换机器 / 换账户
        raise SecretError(f"cannot decrypt secret ({cipher}): {exc}") from exc
    raise SecretError(f"unknown cipher: {cipher}")


# --------------------------------------------------------------------- 存储
def normalize_name(name: str) -> str:
    """句柄名：大写字母、数字、下划线，最长 64。"""
    text = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(name or "").strip()).strip("_")
    return text.upper()[:64]


# --------------------------------------------------------------------- 字段
MAX_FIELDS = 6
_KIND_MAX = 24

# 一次性码：不该落盘，也不该由凭据卡收集。模型要这类值时应该走 RequestTakeover，
# 让用户自己在网站上输；这里按子串认，宁可多拒一次。
_ONE_TIME_HINTS = (
    "otp",
    "totp",
    "hotp",
    "2fa",
    "mfa",
    "captcha",
    "one-time",
    "onetime",
    "verification",
    "verify-code",
    "auth-code",
    "authcode",
    "sms",
    "security-code",
    "验证码",
    "校验码",
    "动态码",
    "短信",
    "安全码",
)

# 这些种类本身不是秘密（账号、主机、区域……），默认明文显示方便核对；
# 其余一律遮罩。模型可以用字段上的 ``mask`` 显式覆盖。
VISIBLE_KINDS = {
    "username",
    "user",
    "account",
    "email",
    "login",
    "url",
    "uri",
    "host",
    "domain",
    "endpoint",
    "port",
    "region",
    "zone",
    "project",
    "workspace",
    "org",
    "tenant",
    "namespace",
    "bucket",
    "database",
    "path",
    "file",
}


def _kind_raw(kind: Any) -> str:
    return str(kind or "").strip().lower()[:_KIND_MAX]


def _kind_key(kind: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(kind or "").strip().lower()).strip("-")


def is_one_time_kind(kind: Any) -> bool:
    """这个字段种类是不是一次性码（OTP / 2FA / 短信 / 验证码 / 图形码）。"""
    key = _kind_key(kind)
    raw = _kind_raw(kind)
    return any(hint in key or hint in raw for hint in _ONE_TIME_HINTS)


def field_is_masked(kind: Any, explicit: Any = None) -> bool:
    """输入框要不要显示圆点。``explicit`` 是模型给的 ``mask``，给了就照它。"""
    if isinstance(explicit, bool):
        return explicit
    return _kind_key(kind) not in VISIBLE_KINDS


def _as_bool(value: Any, default: bool) -> bool:
    """模型偶尔会把布尔写成字符串；别把 ``"false"`` 当成真。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"false", "0", "no", "off", "none", ""}:
        return False
    if text in {"true", "1", "yes", "on"}:
        return True
    return default


def normalize_field(item: Any) -> dict[str, Any] | None:
    """一个字段的最终形态：工具、会话、卡片都以它为准，不再各算各的。"""
    if not isinstance(item, dict):
        return None
    name = normalize_name(item.get("name") or "")
    if not name:
        return None
    raw = _kind_raw(item.get("kind") or "token")
    # 英文种类归一成 private-key 这种形状；纯中文种类原样留着，别丢成 token
    kind = _kind_key(raw)[:_KIND_MAX] or raw or "token"
    return {
        "name": name,
        "kind": kind,
        "label": str(item.get("label") or "").strip()[:40],
        "mask": field_is_masked(kind, item.get("mask")),
        "store": _as_bool(item.get("store"), True),
        "optional": _as_bool(item.get("optional"), False),
        "placeholder": str(item.get("placeholder") or "").strip()[:60],
    }


def normalize_fields(
    items: Any,
    *,
    fallback_name: str = "",
    fallback_kind: str = "token",
) -> list[dict[str, Any]]:
    """字段表：去重、保序；一个都没有时用 ``name`` / ``kind`` 兜底成单字段卡。"""
    out: list[dict[str, Any]] = []
    for item in items or []:
        field = normalize_field(item)
        if field and all(existing["name"] != field["name"] for existing in out):
            out.append(field)
    if not out:
        field = normalize_field({"name": fallback_name, "kind": fallback_kind})
        if field:
            out.append(field)
    return out


# --------------------------------------------------------------------- 一次性值
# 只在内存里活几分钟：一次性码、临时 token、按次有效的凭据。永不落盘。
EPHEMERAL_TTL = 300.0
_ephemeral: dict[str, tuple[str, float]] = {}


def put_ephemeral(name: str, value: str, ttl: float = EPHEMERAL_TTL) -> None:
    key = normalize_name(name)
    text = str(value)
    if not key or not text:
        raise SecretError("a one-time value needs a name and a value")
    _ephemeral[key] = (text, time.monotonic() + max(0.01, float(ttl)))


def ephemeral_value(name: str) -> str | None:
    """取一次性值；过期即删并返回 None。"""
    key = normalize_name(name)
    item = _ephemeral.get(key)
    if item is None:
        return None
    text, expires = item
    if time.monotonic() >= expires:
        _ephemeral.pop(key, None)
        return None
    return text


def ephemeral_active(name: str) -> bool:
    return ephemeral_value(name) is not None


def ephemeral_names() -> list[str]:
    now = time.monotonic()
    for key in [key for key, (_, exp) in _ephemeral.items() if now >= exp]:
        _ephemeral.pop(key, None)
    return sorted(_ephemeral)


def drop_ephemeral(name: str) -> None:
    _ephemeral.pop(normalize_name(name), None)


def clear_ephemeral() -> None:
    _ephemeral.clear()


class SecretStore:
    """一个项目的机密文件。每次都按 mtime 重新读盘，多标签共用一个文件。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else secrets_path()
        self._cache: dict[str, Any] = {}
        self._stamp: tuple[int, int] | None = None
        self._plain: dict[str, str] = {}

    # ------------------------------------------------------------ 文件
    @property
    def path(self) -> Path:
        return self._path

    def _stamp_of(self) -> tuple[int, int] | None:
        try:
            stat = self._path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load(self) -> dict[str, Any]:
        stamp = self._stamp_of()
        if stamp is not None and stamp == self._stamp:
            return self._cache
        data: dict[str, Any] = {"version": 1, "secrets": {}}
        if stamp is not None:
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("secrets"), dict):
                data = raw
            elif raw is not None:
                raise SecretError(f"malformed secrets file: {self._path}")
        self._cache = data
        self._stamp = stamp
        self._plain.clear()
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # Windows 上没有 POSIX 权限位
            pass
        tmp.replace(self._path)
        self._cache = data
        self._stamp = self._stamp_of()
        self._plain.clear()

    # ------------------------------------------------------------ 读
    def entries(self) -> dict[str, dict[str, Any]]:
        """只含元信息，绝不含值。"""
        raw = self._load().get("secrets") or {}
        out: dict[str, dict[str, Any]] = {}
        for name, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            out[str(name)] = {
                key: entry.get(key)
                for key in ("kind", "target", "chars", "created", "updated", "cipher", "hosts")
                if key in entry
            }
        return out

    def names(self) -> list[str]:
        return sorted(self.entries())

    def has(self, name: str) -> bool:
        return normalize_name(name) in self.entries()

    def meta(self, name: str) -> dict[str, Any]:
        return self.entries().get(normalize_name(name), {})

    def value(self, name: str) -> str | None:
        """取明文；不存在返回 None。值不会出现在任何日志里。"""
        key = normalize_name(name)
        if key in self._plain:
            return self._plain[key]
        entry = (self._load().get("secrets") or {}).get(key)
        if not isinstance(entry, dict) or not entry.get("value"):
            return None
        text = unprotect(str(entry.get("cipher") or "plain"), str(entry["value"]))
        self._plain[key] = text
        return text

    def known_values(self) -> list[str]:
        """所有能解开的值，按长度倒序（长值先替换，避免前缀互相截断）。"""
        values: list[str] = []
        for name in self.names():
            try:
                text = self.value(name)
            except SecretError:
                continue
            if text and len(text) >= _MIN_SECRET_LEN:
                values.append(text)
        # 一次性值同样要脱敏：它们比落盘的值更不该出现在回包里
        for name in ephemeral_names():
            text = ephemeral_value(name)
            if text and len(text) >= _MIN_SECRET_LEN:
                values.append(text)
        return sorted(set(values), key=len, reverse=True)

    # ------------------------------------------------------------ 写
    def save(
        self,
        name: str,
        value: str,
        *,
        kind: str = "token",
        target: str = "",
    ) -> dict[str, Any]:
        key = normalize_name(name)
        if not key:
            raise SecretError("a secret needs a name")
        text = str(value)
        if not text:
            raise SecretError("refusing to store an empty secret")
        data = self._load()
        secrets = data.setdefault("secrets", {})
        previous = secrets.get(key) if isinstance(secrets.get(key), dict) else {}
        cipher, payload = protect(text)
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        entry = {
            "kind": str(kind or "token"),
            "target": str(target or ""),
            "chars": len(text),
            "created": str(previous.get("created") or now),
            "updated": now,
            "cipher": cipher,
            "value": payload,
        }
        if previous.get("hosts"):
            entry["hosts"] = list(previous["hosts"])
        secrets[key] = entry
        self._write(data)
        self._plain[key] = text
        return {k: v for k, v in entry.items() if k != "value"}

    def delete(self, name: str) -> bool:
        key = normalize_name(name)
        data = self._load()
        secrets = data.get("secrets") or {}
        if key not in secrets:
            return False
        secrets.pop(key)
        self._write(data)
        self._plain.pop(key, None)
        return True

    # ------------------------------------------------------------ 出网白名单
    def host_allowed(self, name: str, host: str) -> bool:
        entry = self.meta(name)
        return bool(host) and host in [str(item) for item in entry.get("hosts") or []]

    def remember_host(self, name: str, host: str) -> None:
        key = normalize_name(name)
        if not key or not host:
            return
        data = self._load()
        secrets = data.get("secrets") or {}
        entry = secrets.get(key)
        if not isinstance(entry, dict):
            return
        hosts = [str(item) for item in entry.get("hosts") or []]
        if host not in hosts:
            hosts.append(host)
        entry["hosts"] = hosts
        secrets[key] = entry
        self._write(data)

    # ------------------------------------------------------------ 句柄
    def resolve(self, text: str) -> tuple[str, list[str]]:
        """把文本里的句柄换成真值，返回 (替换后文本, 用到的名字)。

        未知名字抛 ``SecretError``：让工具失败，而不是把半截命令发出去。
        一次性值优先于同名落盘值：这一轮要的是刚填的那个。
        """
        used: list[str] = []

        def _sub(match: re.Match[str]) -> str:
            name = normalize_name(match.group(1))
            value = ephemeral_value(name)
            if value is None:
                value = self.value(name)
            if value is None:
                raise SecretError(f"no secret named {name}; ask the user for it first")
            if name not in used:
                used.append(name)
            return value

        return HANDLE_RE.sub(_sub, text or ""), used

    def redact(self, text: str) -> str:
        """把已知的值替换成 ``***``。空文本原样返回。"""
        if not text:
            return text
        out = text
        for value in self.known_values():
            if value and value in out:
                out = out.replace(value, MASK)
        return out


# --------------------------------------------------------------------- 单例
_live: SecretStore | None = None
_live_path: Path | None = None


def live_store() -> SecretStore:
    """当前项目的机密库；工作区切换后自动重建。"""
    global _live, _live_path
    path = secrets_path()
    if _live is None or _live_path != path:
        _live = SecretStore(path)
        _live_path = path
    return _live


def reset_live_store() -> None:
    """测试与切工作区用：丢掉缓存，连同本项目的一次性值。"""
    global _live, _live_path
    _live = None
    _live_path = None
    clear_ephemeral()


def redact(text: str) -> str:
    return live_store().redact(text)


def has_handle(text: str) -> bool:
    return bool(HANDLE_RE.search(text or ""))


# --------------------------------------------------------------------- 出网确认
UseApproval = Callable[[dict[str, Any]], Awaitable[bool]]

_use_approval: UseApproval | None = None


def set_use_approval(handler: UseApproval | None) -> None:
    """会话层把「这张卡要不要放行」的交互挂进来。"""
    global _use_approval
    _use_approval = handler


def _host_of(tool_name: str, kwargs: dict[str, Any]) -> str:
    """猜这次调用会出网到哪：有 url 就用主机，shell 就是本机。"""
    from urllib.parse import urlparse

    for key in ("url", "uri", "endpoint", "host"):
        raw = kwargs.get(key)
        if isinstance(raw, str) and raw.strip():
            parsed = urlparse(raw.strip())
            if parsed.hostname:
                return parsed.hostname
            if key == "host":
                return raw.strip()
    if tool_name in {"Cmd", "Bash", "Shell"}:
        return "local shell"
    return tool_name


def _walk(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk(item)


class SecretToolMiddleware(ToolMiddlewareBase):
    """所有工具共用的一层：进来替换句柄，出去脱敏。

    句柄出现在参数里意味着两件事：这次调用会把值送到某个地方，并且回包里
    可能带着值。所以先问一句（除非这个主机已经记住），再执行，最后把回包里
    的值全部换成 ``***``。
    """

    async def on_tool_call(self, tool, input_kwargs, next_handler):
        store = live_store()
        names: list[str] = []
        resolved: dict[str, Any] = input_kwargs
        try:
            resolved, names = _substitute_kwargs(store, input_kwargs)
        except SecretError as exc:
            yield _text_chunk(f"Secret error: {exc}", ok=False)
            return
        if names:
            host = _host_of(tool.name, input_kwargs)
            # 一次性值不认"记住的主机"：它本来就不该被复用，每次都问
            remembered = all(
                store.host_allowed(name, host) and not ephemeral_active(name)
                for name in names
            )
            allowed = remembered
            if not allowed and _use_approval is not None:
                allowed = await _use_approval(
                    {
                        "tool": tool.name,
                        "names": names,
                        "host": host,
                        "detail": _detail(input_kwargs),
                    }
                )
            if not allowed:
                yield _text_chunk(
                    f"Blocked: the user denied sending {', '.join(names)} to {host}. "
                    "Do not retry the same call; ask what to do instead.",
                    ok=False,
                )
                return
        async for chunk in next_handler(**resolved):
            yield _redact_chunk(chunk, store)


def _substitute_kwargs(
    store: SecretStore, kwargs: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    used: list[str] = []

    def _one(value: Any) -> Any:
        if isinstance(value, str):
            text, names = store.resolve(value)
            for name in names:
                if name not in used:
                    used.append(name)
            return text
        if isinstance(value, dict):
            return {key: _one(item) for key, item in value.items()}
        if isinstance(value, list):
            return [_one(item) for item in value]
        return value

    return {key: _one(value) for key, value in kwargs.items()}, used


def _detail(kwargs: dict[str, Any]) -> str:
    for key in ("command", "url", "file_path", "path"):
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            return f"{key}: {value.strip()[:200]}"
    return ""


def _redact_chunk(chunk: ToolChunk, store: SecretStore) -> ToolChunk:
    values = store.known_values()
    if not values:
        return chunk
    changed = False
    blocks = []
    for block in chunk.content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            masked = text
            for value in values:
                if value in masked:
                    masked = masked.replace(value, MASK)
            if masked != text:
                changed = True
                block = block.model_copy(update={"text": masked})
        blocks.append(block)
    if not changed:
        return chunk
    return chunk.model_copy(update={"content": blocks})


def _text_chunk(text: str, *, ok: bool) -> ToolChunk:
    from agentscope.message import TextBlock
    from agentscope.tool._response import ToolResultState

    state = ToolResultState.SUCCESS if ok else ToolResultState.DENIED
    return ToolChunk(content=[TextBlock(text=text)], state=state)


def attach(tool: Any) -> None:
    """给工具挂上机密中间件；重复调用幂等。"""
    middlewares = getattr(tool, "_middlewares", None)
    if middlewares is None:
        return
    if any(isinstance(item, SecretToolMiddleware) for item in middlewares):
        return
    middlewares.append(SecretToolMiddleware())
