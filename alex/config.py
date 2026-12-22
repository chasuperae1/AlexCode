"""项目路径、作用域解析与配置读写。

规则与技能分三层作用域，从低到高：

- ``builtin``   随包发布、只读、设置页不可关闭
- ``global``    用户级，默认 ``~/.alex``，跨工作区复用
- ``workspace`` 当前工作区，默认 ``<workdir>/.alex``，优先级最高

合并语义：规则**叠加**（同名也全部注入，后者优先级更高），技能**同名覆盖**
（只保留最内层，避免向 Toolkit 注册两个同名工具）。

记忆不参与作用域合并：只按当前工作区存放一份，换工作区就换一套记忆。

运行时数据（会话、日志、粘贴图、快照）不属于代码，统一放在数据根
（默认 ``~/.alex``，可用 ``ALEX_HOME`` 覆盖）；会话再按工作区分子目录，
``~/.alex/sessions/<8 位工作区键>/``，换工作区就是换一份对话。
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import itertools
import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 用户级数据根：聊天记录、日志、粘贴图、快照以及模型/MCP 配置都放这里，
# 代码目录只保留代码和随包分发的只读资源。可用 ``ALEX_HOME`` 覆盖。
ALEX_HOME_ENV = "ALEX_HOME"
DEFAULT_HOME_DIR = "~/.alex"
MIGRATION_MARKER = ".migrated"

MCP_CONFIG_NAME = "mcp_servers.json"


def config_home() -> Path:
    """配置目录：``ALEX_HOME`` > ``~/.alex``。

    这里不读 ``CONFIG``：config.json 自己就在这个目录里，读它会造成循环。
    配置里的 ``global_dir`` 只改技能/规则的位置，不搬这份配置。
    """
    raw = os.environ.get(ALEX_HOME_ENV) or DEFAULT_HOME_DIR
    return Path(raw).expanduser()


CONFIG_PATH = config_home() / "config.json"
# 仓库只跟踪模板：真正的 config.json 含本机 workdir、权限模式，不入库。
# 首次运行从这里复制一份，缺文件也不会起不来。
CONFIG_EXAMPLE_PATH = ROOT / "config" / "config.example.json"
# 旧版把配置放在代码目录里；启动时搬迁一次，读取时也兼容旧位置。
LEGACY_CONFIG_PATH = ROOT / "config" / "config.json"

# 作用域从低到高；同名技能由靠后的作用域胜出
SCOPE_ORDER = ("builtin", "global", "workspace")

SCOPE_LABELS = {
    "builtin": "Built-in",
    "global": "Global",
    "workspace": "Workspace",
}

# 内置只读技能：始终启用、设置页不可关闭，源文件标记为只读并拦截写入
LOCKED_SKILLS = frozenset({"alexcode"})

BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"
WORKSPACE_CONFIG_DIR = ".alex"


def home_dir() -> Path:
    """数据根：``ALEX_HOME`` > 配置 ``global_dir`` > ``~/.alex``。"""
    raw = (
        os.environ.get(ALEX_HOME_ENV)
        or CONFIG.get("global_dir")
        or DEFAULT_HOME_DIR
    )
    return Path(str(raw)).expanduser()


def data_path(*parts: str) -> Path:
    """数据根下的路径；是否建目录由调用方决定。"""
    return home_dir().joinpath(*parts)


def install_key() -> str:
    """安装目录短哈希：同一数据根下可能有多个代码副本，运行期文件按此隔离。"""
    return hashlib.sha1(
        os.path.normcase(str(ROOT)).encode("utf-8")
    ).hexdigest()[:8]


def run_dir() -> Path:
    """单实例锁与 daemon 会话文件：按安装目录隔离，避免两份代码互相踢。"""
    return data_path("run", install_key())


def workspace_key(path: str | Path | None = None) -> str:
    """工作区的稳定短键；同一个工作区任何时候都算出同一个值。

    不给 ``path`` 时按当前工作区算，所以多标签下每个工作区各有一份
    会话目录、事件日志与 daemon 注册文件，互不覆盖。
    """
    target = Path(path).expanduser() if path is not None else workspace_path()
    raw = os.path.normcase(str(target)).replace("\\", "/")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def daemon_file(workspace: str | Path | None = None) -> Path:
    """某个工作区的 daemon 注册文件。

    一个工作区一个 daemon 进程，注册文件也按工作区命名；同一个安装目录
    下可以并存多个工作区的 daemon，互不踢下线。
    """
    return run_dir() / f"daemon-{workspace_key(workspace)}.json"


def daemon_log(workspace: str | Path | None = None) -> Path:
    """某个工作区的 daemon 日志，出问题时能按标签分辨。"""
    return run_dir() / f"daemon-{workspace_key(workspace)}.log"


def session_dir() -> Path:
    """当前工作区的会话目录：换工作区就是换目录，历史互不串。"""
    return data_path("sessions", workspace_key())


def session_file() -> Path:
    """当前工作区的会话状态文件。"""
    return session_dir() / "default.json"


# ---------------------------------------------------------------- 工作区模型


def model_state_file(path: str | Path | None = None) -> Path:
    """某个工作区上次选的模型：``sessions/<8 位键>/model.json``。

    模型选择跟着工作区走。多个工作区的 daemon 共用一份 config.json，如果
    模型存在那份共享配置里，B 换模型会把 A 一起带过去；存在各自工作区的
    文件里，重启后各读各的。
    """
    return data_path("sessions", workspace_key(path), "model.json")


def load_workspace_model(path: str | Path | None = None) -> dict:
    """读该工作区的模型选择；文件不存在或读坏了都按“没选过”处理。"""
    try:
        data = json.loads(
            model_state_file(path).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_workspace_model(
    state: dict, path: str | Path | None = None
) -> None:
    """把模型选择合并进该工作区自己的文件（原子写，跨进程互不干扰）。

    ``state`` 是顶层键的补丁：``{"name", "reasoning"}`` 管主模型，
    ``{"subagent": {...}}`` 管子代理模型。值为 ``None`` 表示删掉这一项——
    子代理传 ``{"subagent": None}`` 就是回到“继承主模型”。
    """
    target = model_state_file(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = load_workspace_model(path)
    for key, value in state.items():
        if value is None:
            payload.pop(key, None)
        elif isinstance(value, dict):
            payload[key] = {
                item: val for item, val in value.items() if val is not None
            }
        else:
            payload[key] = value
    _atomic_write_text(
        target,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


def model_profile(name: str) -> dict | None:
    """按名字取 ``model_profiles`` 里的一份 profile（深拷贝）。"""
    for item in CONFIG.get("model_profiles") or []:
        if isinstance(item, dict) and str(item.get("name") or "") == name:
            return _copy_value(item)
    return None


def model_cfg_from_profile(
    name: str, level: str | None = None, base: dict | None = None
) -> dict | None:
    """把 profile（+ 思考等级）叠成一份可直接交给 ``build_model`` 的配置。

    ``base`` 用来继承主模型那份配置里跟 provider 无关的通用项（重试、
    上下文比例等），profile 里写了的键覆盖它。
    """
    profile = model_profile(name)
    if profile is None:
        return None
    cfg = _copy_value(base) if isinstance(base, dict) else {}
    cfg.pop("reasoning", None)
    cfg.update(profile)
    cfg.setdefault("vision", False)
    if level:
        setting = cfg.get("reasoning")
        setting = dict(setting) if isinstance(setting, dict) else {}
        setting["current"] = level
        cfg["reasoning"] = setting
    return cfg


def subagent_model_cfg() -> dict:
    """当前生效的子代理模型配置：没单独配就是主模型那一份。"""
    cfg = CONFIG.get("subagent_model")
    if isinstance(cfg, dict) and cfg:
        return cfg
    return CONFIG["model"]


def model_snapshot() -> dict:
    """主模型与子代理模型（内存 + 磁盘基线）的快照：失败时整体退回。"""
    return {
        "model": _copy_value(CONFIG.get("model", {})),
        "subagent_model": _copy_value(CONFIG.get("subagent_model")),
        "loaded_model": _copy_value(_LOADED.get("model")),
        "loaded_subagent_model": _copy_value(_LOADED.get("subagent_model")),
    }


def restore_model(snapshot: dict) -> None:
    """把两个模型的内存值与基线一起退回快照，避免下次保存写脏。"""
    _set_or_drop(CONFIG, "model", snapshot.get("model"))
    _set_or_drop(CONFIG, "subagent_model", snapshot.get("subagent_model"))
    _set_or_drop(_LOADED, "model", snapshot.get("loaded_model"))
    _set_or_drop(
        _LOADED, "subagent_model", snapshot.get("loaded_subagent_model")
    )


def _set_or_drop(mapping: dict, key: str, value) -> None:
    """快照里的 ``None`` 表示“当时没有这个键”，恢复时也把它去掉。"""
    if value is None:
        mapping.pop(key, None)
    else:
        mapping[key] = value


def apply_workspace_model(path: str | Path | None = None) -> bool:
    """把该工作区上次选的主模型与子代理模型套进内存。

    只改内存，不写 config.json（``save_config`` 会跳过 ``model`` 与
    ``subagent_model`` 这两个工作区键）：共享配置里那份仍是默认值，没选过
    的工作区、或者存了一个已经删掉的 profile，都继续用它。

    子代理模型是独立的一格：没配过（或 profile 已被删掉）就不设
    ``CONFIG["subagent_model"]``，子代理直接用主模型。返回主模型是否命中。
    """
    state = load_workspace_model(path)
    hit = False
    name = str(state.get("name") or "")
    if name:
        profile = model_profile(name)
        if profile is not None:
            if name != str(CONFIG.get("model", {}).get("name") or ""):
                # 与 switch_model 同样口径：先摘掉旧的 reasoning 再叠 profile
                CONFIG["model"].pop("reasoning", None)
                CONFIG["model"].update(profile)
                CONFIG["model"].setdefault("vision", False)
            level = str(state.get("reasoning") or "")
            if level:
                setting = CONFIG["model"].get("reasoning")
                setting = dict(setting) if isinstance(setting, dict) else {}
                setting["current"] = level
                CONFIG["model"]["reasoning"] = setting
                CONFIG.setdefault("reasoning_choices", {})[name] = level
            hit = True

    sub = state.get("subagent")
    sub = sub if isinstance(sub, dict) else {}
    sub_name = str(sub.get("name") or "")
    resolved = (
        model_cfg_from_profile(
            sub_name, str(sub.get("reasoning") or ""), CONFIG.get("model")
        )
        if sub_name
        else None
    )
    if resolved is None:
        # 没配过（或 profile 已被删掉）：子代理跟着主模型走
        CONFIG.pop("subagent_model", None)
    else:
        CONFIG["subagent_model"] = resolved
    return hit


# ---------------------------------------------------------------- 工作区设置


def workspace_settings_file(path: str | Path | None = None) -> Path:
    """某个工作区的设置：``sessions/<8 位键>/settings.json``。

    这些东西换个仓库就该换一套：权限姿态、子代理派发强度、快照排除项、
    以及“这个项目里哪条规则/技能/MCP 关掉”。存在共享 config.json 里的话，
    A 标签里 ``/permission bypass`` 一次，B 标签跟着一起敞开。

    位置与模型一致（数据根下按工作区分子目录），而**不是**仓库里的
    ``.alex/``：那是随代码共享的东西（规则、技能、记忆），权限模式却是
    “这台机器 + 这个人”的姿态，不该被提交，也不该被同事 clone 继承。
    """
    return data_path("sessions", workspace_key(path), "settings.json")


def load_workspace_settings(path: str | Path | None = None) -> dict:
    """读某个工作区的设置；文件不存在或读坏了都按“没有覆盖”处理。"""
    try:
        data = json.loads(
            workspace_settings_file(path).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# 缓存按工作区键分桶：``is_excluded`` 在规则/技能列表里逐个调用，不能每次读盘
_SETTINGS_CACHE: dict[str, dict] = {}


def workspace_settings(path: str | Path | None = None) -> dict:
    """带缓存的工作区设置。写设置请走 ``update_workspace_settings``。"""
    key = workspace_key(path)
    cached = _SETTINGS_CACHE.get(key)
    if cached is None:
        cached = _SETTINGS_CACHE[key] = load_workspace_settings(path)
    return cached


def save_workspace_settings(
    state: dict, path: str | Path | None = None
) -> None:
    """整份写入该工作区的设置（原子写，跨进程互不干扰）。"""
    with _workspace_settings_lock(path):
        _write_workspace_settings(state, path)


def _write_workspace_settings(
    state: dict, path: str | Path | None = None
) -> None:
    """真正落盘的那一步；调用方必须已经持有 ``_workspace_settings_lock``。"""
    target = workspace_settings_file(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        target,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )
    # 只有写成功才刷新缓存：写失败时内存里的旧值才是磁盘上的真实状态
    _SETTINGS_CACHE[workspace_key(path)] = _copy_value(state)


def update_workspace_settings(
    updates: dict, path: str | Path | None = None
) -> dict:
    """读-改-写一份工作区设置；值为 ``None`` 表示删掉该键（回落到全局）。

    整个读-改-写在一把锁里完成：设置页连点会并发发出多条写入请求，
    交错时后写的一方会拿陈旧副本把先写的改动抹掉。
    """
    with _workspace_settings_lock(path):
        state = load_workspace_settings(path)
        for key, value in updates.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = _copy_value(value)
        _write_workspace_settings(state, path)
    return state


def mutate_workspace_settings(mutator, path: str | Path | None = None) -> dict:
    """在写锁里对一份工作区设置做读-改-写，返回写完的状态。

    ``mutator`` 拿到的是刚从磁盘读出来的当前状态，就地修改。开关类操作
    （排除项、MCP 启用面）必须走这里：先在锁外读一份快照、再整份写回的话，
    两条并发请求会各自基于同一份旧状态计算，后写的那条把先写的改动抹掉。
    """
    with _workspace_settings_lock(path):
        state = load_workspace_settings(path)
        mutator(state)
        _write_workspace_settings(state, path)
    return state


def apply_workspace_settings(path: str | Path | None = None) -> dict:
    """把该工作区的设置套进内存 ``CONFIG``，返回读到的那份设置。

    只处理整值替换的三个键；工作区没写的键回落到 ``_LOADED``（磁盘上那份
    全局默认）。``_LOADED`` 故意不动：``save_config`` 会跳过这些键，两者
    不一致正好说明“这是本地覆盖，别写回共享配置”。反过来，如果把
    ``_LOADED`` 也同步成覆盖值，下一次无关的保存就会把某个工作区的权限
    模式当成自己的改动写进 config.json，等于把项目级设置又泄漏成全局。

    这里绕开缓存重读一次文件：``/reload`` 的语义就是“以磁盘为准”，
    设置文件被别的进程改过时也该跟着变。
    """
    state = load_workspace_settings(path)
    _SETTINGS_CACHE[workspace_key(path)] = _copy_value(state)
    for key in WORKSPACE_OVERRIDE_KEYS:
        value = state.get(key)
        if value is not None:
            CONFIG[key] = _copy_value(value)
        elif key in _LOADED:
            CONFIG[key] = _copy_value(_LOADED[key])
        else:
            CONFIG.pop(key, None)
    return _copy_value(state)


def _copy_value(value):
    """配置值的深拷贝：json 能表达的配置项都走一遍序列化。"""
    return json.loads(json.dumps(value))


# 临时文件名要唯一：同进程内两个线程写同一个文件时，共用一个临时名会
# 互相覆盖内容，最后 replace 上去的可能是别人的那份。
_TMP_SEQ = itertools.count()


def _is_transient_write_error(exc: OSError) -> bool:
    """这次写失败是不是“等一下再试就好”的那类。

    Windows 上别的进程（杀毒、编辑器、备份、同步盘）短暂占着目标文件时，
    ``os.replace`` 会抛 ``PermissionError``（WinError 5 / 32）；这类冲突
    通常几十毫秒后就消失，值得重试。权限真的不够、路径不存在这类错误
    重试也没用，直接失败。
    """
    winerror = getattr(exc, "winerror", None)
    if winerror in (5, 32):  # ERROR_ACCESS_DENIED / ERROR_SHARING_VIOLATION
        return True
    return isinstance(exc, PermissionError) or exc.errno in {
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
    }


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    retries: int = 3,
    delay: float = 0.05,
) -> None:
    """同目录临时文件 + ``os.replace``：读者只会看到旧文件或完整的新文件。

    直接 ``write_text`` 覆盖时，另一个进程正好读到一半就会拿到截断的 JSON，
    后面所有解析都跟着失败。

    替换失败时有限重试：Windows 上目标文件被别的进程短暂占用就会抛
    ``[WinError 5] Access is denied``，不重试的话一次手滑的占用就能把
    “保存设置”变成一条未捕获异常。重试用完仍然失败就照旧抛出，由调用方
    决定怎么提示用户。
    """
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{next(_TMP_SEQ)}.tmp"
    )
    failure: OSError | None = None
    for attempt in range(max(1, retries)):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError as exc:
            failure = exc
            try:
                tmp.unlink()
            except OSError:
                pass
            if attempt + 1 >= max(1, retries) or not _is_transient_write_error(
                exc
            ):
                break
            time.sleep(delay * (attempt + 1))
    if failure is None:  # 理论上到不了：循环只有抛错才会走到这里
        raise OSError(f"could not write {path}")
    raise failure


@contextlib.contextmanager
def _file_lock(lock_path: Path, timeout: float = 2.0):
    """按锁文件做的跨进程互斥；拿不到锁也照常继续（退化成最后写入者胜）。"""
    handle = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        handle.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield
    finally:
        if handle is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            handle.close()


def _config_lock(timeout: float = 2.0):
    """config.json 的跨进程互斥。

    每个工作区各有自己的 daemon，却共用同一份 config.json；读-改-写
    交错时后写的一方会覆盖先写的改动。拿不到锁也照常继续（原子替换仍能
    保证文件完整），只是退化成"最后写入者胜"。
    """
    return _file_lock(
        CONFIG_PATH.with_name(CONFIG_PATH.name + ".lock"), timeout
    )


# 进程内串行：设置页一次点按可能连发多条写入，线程/协程交错时读-改-写
# 会互相抹掉改动。跨进程那把锁管的是别的 daemon/编辑器，这里管自己。
_SETTINGS_WRITE_LOCK = threading.RLock()


@contextlib.contextmanager
def _workspace_settings_lock(
    path: str | Path | None = None, timeout: float = 2.0
):
    """某个工作区设置文件的读-改-写互斥（进程内 + 跨进程）。"""
    target = workspace_settings_file(path)
    lock_path = target.with_name(target.name + ".lock")
    with _SETTINGS_WRITE_LOCK:
        with _file_lock(lock_path, timeout):
            yield


def _config_source() -> Path:
    """要读的配置文件：新位置优先，没有才用旧版代码目录里的那份。

    读的时候不搬文件：测试和只读工具导入本模块时不该改磁盘。真正的搬迁
    由 ``migrate_legacy_config`` 在应用启动时做一次。
    """
    if CONFIG_PATH.exists():
        return CONFIG_PATH
    if LEGACY_CONFIG_PATH.is_file():
        return LEGACY_CONFIG_PATH
    return CONFIG_PATH


def _read_config() -> dict:
    path = _config_source()
    if not path.exists() and CONFIG_EXAMPLE_PATH.exists():
        _atomic_write_text(
            CONFIG_PATH,
            CONFIG_EXAMPLE_PATH.read_text(encoding="utf-8"),
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


# 原地更新，保证其他模块 import 到的引用在 /reload 后仍然有效
CONFIG = _read_config()

# 磁盘上最后一次读到/写下的内容。save_config 用它算出本进程改过哪些键，
# 只把这些键合进磁盘的最新内容，别的标签的改动不会被陈旧副本抹掉。
_LOADED: dict = _copy_value(CONFIG)

# 归属于工作区、不进共享 config.json 的键。模型走 sessions/<键>/model.json，
# 每个工作区各存一份；留在共享配置里的那份只当“没选过”时的默认值。
# ``subagent_model`` 是子代理模型在内存里的生效值（由 profile 叠出来的完整
# 配置），同样按工作区恢复，永远不写共享配置。
WORKSPACE_KEYS = frozenset({"model", "subagent_model"})

# 允许被工作区设置整值覆盖、但共享配置里仍留一份默认值的键：权限姿态、
# 子代理派发强度、快照排除项。覆盖值在 sessions/<键>/settings.json，
# config.json 里那份是没覆盖过的工作区的默认值——所以这两个方向必须分开：
# 覆盖值只进内存，默认值才写盘。
WORKSPACE_OVERRIDE_KEYS = frozenset(
    {"permission_mode", "subagent_level", "snapshot_exclude"}
)

# 框架要求 max_iters 是一个正整数；0 / 负数在配置里表示“不限制”，
# 实际传给框架时换成这个哨兵值。用整数而不是 inf：框架会拿它做
# 比较和日志，inf 会让序列化和格式串出问题。
UNLIMITED_ITERS = 1_000_000_000


def iteration_limit(value: object) -> int:
    """把配置里的迭代上限转成框架可用的正整数；0 表示不限制。"""
    try:
        limit = int(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        limit = 0
    return limit if limit > 0 else UNLIMITED_ITERS


def reload_config() -> None:
    """重新读取 config.json。

    先读成候选再替换：解析失败时抛出异常，内存里的旧配置原样保留。
    以前是 ``CONFIG.clear()`` 之后才读，一次手滑的 JSON 就会让整个进程
    带着空字典继续跑。
    """
    candidate = _read_config()
    CONFIG.clear()
    CONFIG.update(candidate)
    _LOADED.clear()
    _LOADED.update(_copy_value(candidate))


def save_config() -> None:
    """把内存里本进程改过的键合并回磁盘，并原子替换整个文件。

    多个工作区的 daemon 共用一份 config.json：先读磁盘最新内容、只覆盖
    本进程改动过的键，再写临时文件替换，既不会拿陈旧副本抹掉别的标签的
    修改，也不会让读者读到写了一半的 JSON。

    ``WORKSPACE_KEYS`` 里的键（目前是模型）属于各工作区自己，替身文件在
    ``sessions/<键>/model.json``：这里跳过不写，也不从磁盘回灌——否则 B
    切个模型，A 下次重启就跟着变了。``WORKSPACE_OVERRIDE_KEYS`` 同理跳过：
    那些键在内存里可能是本工作区的覆盖值，写回共享配置就成了全局改动。
    """
    with _config_lock():
        try:
            disk = _read_config()
        except Exception:
            # 磁盘文件坏了也要能把当前内存配置写回去，不能因此拒绝保存
            disk = {}
        skip = WORKSPACE_KEYS | WORKSPACE_OVERRIDE_KEYS
        local = {
            key: _copy_value(CONFIG[key]) for key in skip if key in CONFIG
        }
        merged = _copy_value(disk)
        for key in set(_LOADED) | set(CONFIG):
            if key in skip:
                continue
            if key not in CONFIG:
                merged.pop(key, None)
            elif key not in _LOADED or CONFIG[key] != _LOADED[key]:
                merged[key] = _copy_value(CONFIG[key])
        _atomic_write_text(
            CONFIG_PATH,
            json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
        )
        CONFIG.clear()
        CONFIG.update(merged)
        # 工作区级的键留在内存里：本次写入没碰它，运行中的会话也不该被换掉
        CONFIG.update(local)
        _LOADED.clear()
        _LOADED.update(_copy_value(merged))
        # 模型那份基线跟内存同步（它就是本进程的当前值）；覆盖键的基线保持
        # 磁盘上的全局默认，apply_workspace_settings 才能重新算出覆盖后的值
        _LOADED.update(
            {key: local[key] for key in WORKSPACE_KEYS if key in local}
        )


def config_snapshot() -> tuple[dict, dict]:
    """内存配置与磁盘基线的快照，供调用方在失败时整体回滚。"""
    return _copy_value(CONFIG), _copy_value(_LOADED)


def restore_config(snapshot: tuple[dict, dict]) -> None:
    """把内存配置与磁盘基线一起退回快照。

    只退内存不够：save_config 会拿内存和基线算差集，基线没退回去的话，
    下一次保存会把旧值当成"本进程的改动"写回磁盘，反而抹掉用户刚改的配置。
    """
    memory, loaded = snapshot
    CONFIG.clear()
    CONFIG.update(memory)
    _LOADED.clear()
    _LOADED.update(loaded)


def mcp_config_path() -> Path:
    """MCP server 定义的路径。

    默认跟 ``config.json`` 一起放在配置目录（``~/.alex/mcp_servers.json``）；
    配置里显式写了 ``mcp_config`` 才按它来（相对路径按代码目录解析）。
    """
    raw = CONFIG.get("mcp_config")
    if not raw:
        return CONFIG_PATH.with_name(MCP_CONFIG_NAME)
    path = Path(str(raw)).expanduser()
    return path if path.is_absolute() else ROOT / path


def project_path(key: str) -> Path:
    """配置项的绝对路径。

    运行时数据跟用户走（数据根），只有随代码分发的文件留在 ``ROOT``。
    """
    if key == "session_file":
        return session_file()
    if key == "snapshot_dir":
        return data_path("snapshots")
    if key == "mcp_config":
        return mcp_config_path()
    return ROOT / CONFIG[key]


_WORKSPACE_OVERRIDE: Path | None = None


def set_workspace_override(path: str | Path | None) -> None:
    """把当前进程钉在某个工作区（多标签时一个 daemon 进程只管一个工作区）。

    为 ``None`` 时回到配置里的默认工作区。daemon 启动时按 ``--workspace``
    设一次，之后 ``workspace_path()`` / ``workspace_key()`` / ``session_dir()``
    全部跟着这个值走，不用把工作区一路参数化到 40 多个调用点。
    """
    global _WORKSPACE_OVERRIDE
    _WORKSPACE_OVERRIDE = (
        Path(path).expanduser().resolve() if path is not None else None
    )


def workspace_override() -> Path | None:
    return _WORKSPACE_OVERRIDE


def workspace_path(*, create: bool = False) -> Path:
    """当前工作区；未设置时默认使用项目根目录下的 agent_workspace。"""
    if _WORKSPACE_OVERRIDE is not None:
        path = _WORKSPACE_OVERRIDE
    else:
        raw = CONFIG.get("workdir") or "agent_workspace"
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = ROOT / path
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------- 作用域


def global_dir() -> Path:
    """用户级作用域根目录。

    默认与数据根同一处（``~/.alex``）；配置里显式写了 ``global_dir`` 时以
    配置为准，方便把规则/技能放到别处而不动聊天记录。
    """
    raw = CONFIG.get("global_dir")
    return Path(str(raw)).expanduser() if raw else home_dir()


def scope_root(scope: str) -> Path:
    """作用域根目录；其下再分 ``rules/`` 与 ``skills/``。"""
    if scope == "builtin":
        return BUILTIN_DIR
    if scope == "global":
        return global_dir()
    if scope == "workspace":
        return workspace_path() / WORKSPACE_CONFIG_DIR
    raise ValueError(f"unknown scope: {scope}")


MEMORY_DIRNAME = "Memory"


def memory_root() -> Path:
    """当前工作区的记忆目录：``<workdir>/.alex/Memory``。

    ``memory_dir`` 只作为目录名覆盖；旧值（如 ``data/Memory``）里的路径部分
    会被忽略，避免把安装目录写进工作区。
    """
    raw = str(CONFIG.get("memory_dir") or MEMORY_DIRNAME)
    name = Path(raw).name
    return scope_root("workspace") / (name or MEMORY_DIRNAME)


def rule_scopes() -> list[tuple[str, Path]]:
    """各作用域的规则目录，从低到高。"""
    return [(scope, scope_root(scope) / "rules") for scope in SCOPE_ORDER]


def skill_scopes() -> list[tuple[str, Path]]:
    """各作用域的技能目录，从低到高。"""
    return [(scope, scope_root(scope) / "skills") for scope in SCOPE_ORDER]


def scope_path_label(scope: str, kind: str = "rules") -> str:
    """展示用的短路径：项目内显示相对路径，家目录缩成 ``~``。"""
    directory = scope_root(scope) / kind
    try:
        return directory.relative_to(ROOT).as_posix()
    except ValueError:
        pass
    try:
        return "~/" + directory.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(directory)


def skill_dirs(directory: Path) -> dict[str, Path]:
    """目录下每个技能：相对路径 -> 技能目录（``SKILL.md`` 的父目录）。

    键用相对技能根的路径而不是目录名：嵌套目录里同名的技能不会再互相覆盖，
    删除时也能一眼分清是哪一份。技能根目录自己的 ``SKILL.md`` 不算技能——
    否则列表里会多出一项，删它等于删掉整个 skills 目录。
    """
    found: dict[str, Path] = {}
    if not directory.is_dir():
        return found
    root = directory.resolve()
    for path in sorted(directory.rglob("SKILL.md")):
        folder = path.parent
        try:
            if folder.resolve() == root:
                continue
            key = folder.relative_to(directory).as_posix()
        except (OSError, ValueError):
            continue
        found[key] = folder
    return found


def skill_entries() -> list[tuple[str, str, Path]]:
    """全部技能（含被覆盖的），按作用域从低到高。"""
    return [
        (scope, name, path)
        for scope, directory in skill_scopes()
        for name, path in skill_dirs(directory).items()
    ]


def effective_skills() -> list[tuple[str, str, Path]]:
    """生效技能：同名只保留最内层，结果按作用域从低到高。"""
    chosen: dict[str, tuple[str, str, Path]] = {}
    for scope, name, path in reversed(skill_entries()):
        chosen.setdefault(name, (scope, name, path))
    return list(reversed(list(chosen.values())))


def shadowed_skills() -> dict[str, list[str]]:
    """被内层同名技能覆盖的条目：名称 -> 被覆盖掉的作用域列表。"""
    grouped: dict[str, list[str]] = {}
    for scope, name, _path in skill_entries():
        grouped.setdefault(name, []).append(scope)
    return {
        name: scopes[:-1] for name, scopes in grouped.items() if len(scopes) > 1
    }


def hidden_skills(scope: str) -> set[str]:
    """该作用域里应隐藏的技能名：内层已经有同名的。"""
    inner = SCOPE_ORDER[SCOPE_ORDER.index(scope) + 1:]
    names: set[str] = set()
    for inner_scope, directory in skill_scopes():
        if inner_scope in inner:
            names |= set(skill_dirs(directory))
    return names


# ---------------------------------------------------------------- 可见性


def split_key(key: str) -> tuple[str, str]:
    """把 ``scope:name`` 拆成两段；没有作用域前缀时 scope 为空串。"""
    scope, sep, name = str(key).partition(":")
    return (scope, name) if sep else ("", str(key))


def excluded_keys(kind: str) -> set[str]:
    """当前生效的排除键：共享配置里的全局项 + 本工作区自己那份。

    ``workspace:`` 前缀的项只可能属于某一个工作区，旧版本却把它们写进共享
    配置——那个键里没有工作区标识，任何进程都不该认它。这类残留一律忽略；
    现在工作区作用域的排除项存在 ``sessions/<键>/settings.json``。
    """
    keys = {
        str(item)
        for item in (CONFIG.get(f"excluded_{kind}", []) or [])
        if not str(item).startswith("workspace:")
    }
    own = workspace_settings().get(f"excluded_{kind}")
    if isinstance(own, list):
        keys.update(str(item) for item in own)
    return keys


def is_excluded(kind: str, scope: str, name: str) -> bool:
    """条目是否被手动排除。内置作用域永远不排除。"""
    if scope == "builtin":
        return False
    keys = excluded_keys(kind)
    # 兼容旧配置：裸文件名对所有作用域生效
    return f"{scope}:{name}" in keys or name in keys


def toggle_key(scope: str, name: str) -> str:
    """可见性开关使用的键；没有作用域时退回裸名字。"""
    return f"{scope}:{name}" if scope else name


# ---------------------------------------------------------------- 规则


def rule_entries() -> list[tuple[str, Path]]:
    """启用中的规则文件，按注入顺序（builtin → global → workspace）。"""
    entries: list[tuple[str, Path]] = []
    for scope, directory in rule_scopes():
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            if is_excluded("rules", scope, path.name):
                continue
            entries.append((scope, path))
    return entries


def extra_rule_files() -> list[tuple[str, Path]]:
    """工作区根目录下的附加规则（默认 ``AGENTS.md``）。

    全局配置给基线，工作区设置只能往上加：额外规则文件是仓库自己的东西
    （比如它单独维护一份 ``CLAUDE.md``），不该让别的项目也去读。
    """
    workspace = workspace_path()
    names: list[str] = []
    for source in (
        CONFIG.get("extra_rules"),
        workspace_settings().get("extra_rules"),
    ):
        if not isinstance(source, list):
            continue
        for item in source:
            text = str(item)
            if text and text not in names:
                names.append(text)
    entries: list[tuple[str, Path]] = []
    for name in names:
        path = workspace / name
        if path.is_file():
            entries.append(("workspace", path))
    return entries


# ---------------------------------------------------------------- MCP 启用面


def workspace_mcp_overrides() -> dict[str, dict]:
    """工作区对 MCP 启用面的覆盖：``{server: {enabled?, disable_tools?}}``。"""
    raw = workspace_settings().get("mcp")
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): dict(value)
        for name, value in raw.items()
        if isinstance(value, dict)
    }


def apply_mcp_overrides(
    servers: dict, overrides: dict | None = None
) -> dict:
    """把工作区的启用面叠到共享的 server 定义上（不改入参）。

    ``mcp_servers.json`` 是全局的：有哪些 server、怎么连、要什么凭据，属于
    这台机器的装配。哪个项目用得上它、哪些工具要关，则随项目变。
    ``disable_tools`` 只做并集（全局关掉的多半是有风险的工具），
    ``enabled: false`` 用来整个关掉一个 server。
    """
    result = {
        str(name): _copy_value(value)
        for name, value in (servers or {}).items()
        if isinstance(value, dict)
    }
    scoped = workspace_mcp_overrides() if overrides is None else overrides
    for name, override in (scoped or {}).items():
        cfg = result.get(str(name))
        if not isinstance(cfg, dict):
            # 全局已经没有这个 server 了：残留的覆盖直接忽略
            continue
        if "enabled" in override:
            cfg["enabled"] = bool(override["enabled"])
        tools = override.get("disable_tools")
        if isinstance(tools, list):
            base = cfg.get("disable_tools")
            merged = {str(item) for item in (base or [])}
            merged.update(str(item) for item in tools)
            cfg["disable_tools"] = sorted(merged)
    return result


def load_rules() -> str:
    """把所有作用域的规则拼成带来源标记的文本。"""
    parts: list[str] = []
    for scope, path in rule_entries() + extra_rule_files():
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            parts.append(
                f'<rule scope="{scope}" file="{path.name}">\n{text}\n</rule>'
            )
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 只读保护


def locked_skill_dirs() -> list[Path]:
    """内置只读技能的目录（读/写守卫用）。"""
    root = BUILTIN_DIR / "skills"
    return [root / name for name in LOCKED_SKILLS if (root / name).is_dir()]


def unlock_skill_files() -> None:
    """清除内置技能文件上的系统只读标记。

    只读保护由进程内的写/删守卫承担（``is_locked_skill_path`` 与各工具拦截），
    不再修改文件系统属性：Windows 上只读文件会让 ``git pull`` / checkout 无法
    覆盖技能文件，导致内置技能更新不了。这里同时修复旧版本启动时已经打上的
    只读位。
    """
    for folder in locked_skill_dirs():
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            try:
                os.chmod(path, path.stat().st_mode | stat.S_IWUSR)
            except OSError:  # 权限调整失败不阻止启动（部分文件系统不支持）
                pass


def lock_skill_files() -> None:
    """兼容旧调用：不再把文件改成只读，确保内置技能能被 git 正常更新。"""
    unlock_skill_files()


# ---------------------------------------------------------------- 旧数据迁移


def _remove_tree(path: Path) -> None:
    """删目录前先去掉只读位：Windows 上 git 对象文件是只读的，否则删不掉。"""
    for item in path.rglob("*"):
        try:
            if item.is_file():
                os.chmod(item, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            continue
    shutil.rmtree(path, ignore_errors=True)


def migrate_legacy_config() -> None:
    """把旧版留在代码目录的 ``config.json`` / ``mcp_servers.json`` 搬进配置目录。

    只做一次：目标已存在就跳过。旧文件改名成 ``*.migrated`` 留作备份，避免
    有人继续改代码目录里那份却毫无效果。迁移失败不阻止启动——读取时仍会
    兼容旧位置，下次启动再试。
    """
    legacy_dir = LEGACY_CONFIG_PATH.parent
    try:
        moved_config = False
        if not CONFIG_PATH.exists() and LEGACY_CONFIG_PATH.is_file():
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(LEGACY_CONFIG_PATH, CONFIG_PATH)
            moved_config = True
        target_mcp = CONFIG_PATH.with_name(MCP_CONFIG_NAME)
        legacy_mcp = legacy_dir / MCP_CONFIG_NAME
        moved_mcp = False
        if not target_mcp.exists() and legacy_mcp.is_file():
            target_mcp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy_mcp, target_mcp)
            moved_mcp = True
        if moved_config:
            _drop_legacy_mcp_key(CONFIG_PATH)
            LEGACY_CONFIG_PATH.replace(
                legacy_dir / f"{LEGACY_CONFIG_PATH.name}.migrated"
            )
        if moved_mcp:
            legacy_mcp.replace(legacy_dir / f"{MCP_CONFIG_NAME}.migrated")
    except OSError:  # 搬迁失败不阻止启动：读取路径仍兼容旧位置
        pass


def _drop_legacy_mcp_key(path: Path) -> None:
    """搬过来的 config.json 里如果还指着代码目录那份 MCP 定义，把键去掉。

    去掉后走 ``mcp_config_path`` 的默认值，也就是新的配置目录。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    raw = data.get("mcp_config")
    if not isinstance(raw, str):
        return
    try:
        pointed = Path(raw).expanduser()
        if not pointed.is_absolute():
            pointed = ROOT / pointed
        legacy = (LEGACY_CONFIG_PATH.parent / MCP_CONFIG_NAME).resolve()
        if pointed.resolve() != legacy:
            return
    except (OSError, RuntimeError):
        return
    data.pop("mcp_config", None)
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def migrate_legacy_data() -> None:
    """把旧版留在代码目录 ``data/`` 里的运行时数据搬进数据根，只搬一次。

    旧版所有工作区共用一份 ``data/sessions/default.json``，只能归给迁移时
    正在用的工作区；其余目录（快照、粘贴图、shell 全文、子代理正文）整目录
    搬走。日志和 ``data/Memory`` 是可丢弃的历史残留，不迁移。
    """
    migrate_legacy_config()
    legacy = ROOT / "data"
    marker = data_path(MIGRATION_MARKER)
    if marker.exists() or not legacy.is_dir():
        return
    try:
        target = session_dir()
        target.mkdir(parents=True, exist_ok=True)
        for name in ("default.json", "default.history.json"):
            source = legacy / "sessions" / name
            if not source.is_file():
                continue
            if not (target / name).exists():
                shutil.copy2(source, target / name)
            source.unlink(missing_ok=True)
        events = legacy / "sessions" / "events"
        if events.is_dir():
            shutil.copytree(events, target / "events", dirs_exist_ok=True)
            _remove_tree(events)
        for name in ("snapshots", "pasted", "shell", "subagents"):
            source = legacy / name
            if source.is_dir():
                shutil.copytree(source, data_path(name), dirs_exist_ok=True)
                _remove_tree(source)
        for name, destination in (
            ("tui.json", data_path("tui.json")),
            ("pending_ask.json", session_dir() / "pending_ask.json"),
        ):
            source = legacy / name
            if not source.is_file():
                continue
            if not destination.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            source.unlink(missing_ok=True)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("moved runtime data out of the code tree\n", encoding="utf-8")
    except OSError:  # 迁移失败不阻止启动：下次启动重试即可
        pass
