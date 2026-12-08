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
import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "config.json"
# 仓库只跟踪模板：真正的 config.json 含本机 workdir、权限模式，不入库。
# 首次运行从这里复制一份，缺文件也不会起不来。
CONFIG_EXAMPLE_PATH = ROOT / "config" / "config.example.json"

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
DEFAULT_GLOBAL_DIR = "~/.alex"
WORKSPACE_CONFIG_DIR = ".alex"

# 用户级数据根：聊天记录、日志、粘贴图、快照等运行时数据都放这里，
# 代码目录只保留代码和随包分发的只读资源。可用 ``ALEX_HOME`` 覆盖。
ALEX_HOME_ENV = "ALEX_HOME"
MIGRATION_MARKER = ".migrated"


def home_dir() -> Path:
    """数据根：``ALEX_HOME`` > 配置 ``global_dir`` > ``~/.alex``。"""
    raw = (
        os.environ.get(ALEX_HOME_ENV)
        or CONFIG.get("global_dir")
        or DEFAULT_GLOBAL_DIR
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


def _copy_value(value):
    """配置值的深拷贝：json 能表达的配置项都走一遍序列化。"""
    return json.loads(json.dumps(value))


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + ``os.replace``：读者只会看到旧文件或完整的新文件。

    直接 ``write_text`` 覆盖时，另一个进程正好读到一半就会拿到截断的 JSON，
    后面所有解析都跟着失败。
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _config_lock(timeout: float = 2.0):
    """config.json 的跨进程互斥。

    每个工作区各有自己的 daemon，却共用同一份 config.json；读-改-写
    交错时后写的一方会覆盖先写的改动。拿不到锁也照常继续（原子替换仍能
    保证文件完整），只是退化成"最后写入者胜"。
    """
    lock_path = CONFIG_PATH.with_name(CONFIG_PATH.name + ".lock")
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


def _read_config() -> dict:
    if not CONFIG_PATH.exists() and CONFIG_EXAMPLE_PATH.exists():
        _atomic_write_text(
            CONFIG_PATH,
            CONFIG_EXAMPLE_PATH.read_text(encoding="utf-8"),
        )
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{CONFIG_PATH} must contain a JSON object")
    return data


# 原地更新，保证其他模块 import 到的引用在 /reload 后仍然有效
CONFIG = _read_config()

# 磁盘上最后一次读到/写下的内容。save_config 用它算出本进程改过哪些键，
# 只把这些键合进磁盘的最新内容，别的标签的改动不会被陈旧副本抹掉。
_LOADED: dict = _copy_value(CONFIG)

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
    """
    with _config_lock():
        try:
            disk = _read_config()
        except Exception:
            # 磁盘文件坏了也要能把当前内存配置写回去，不能因此拒绝保存
            disk = {}
        merged = _copy_value(disk)
        for key in set(_LOADED) | set(CONFIG):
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
        _LOADED.clear()
        _LOADED.update(_copy_value(merged))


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


def project_path(key: str) -> Path:
    """配置项的绝对路径。

    运行时数据跟用户走（数据根），只有随代码分发的文件留在 ``ROOT``。
    """
    if key == "session_file":
        return session_file()
    if key == "snapshot_dir":
        return data_path("snapshots")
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


def is_excluded(kind: str, scope: str, name: str) -> bool:
    """条目是否被手动排除。内置作用域永远不排除。"""
    if scope == "builtin":
        return False
    keys = set(CONFIG.get(f"excluded_{kind}", []) or [])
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
    """工作区根目录下的附加规则（默认 ``AGENTS.md``）。"""
    workspace = workspace_path()
    entries: list[tuple[str, Path]] = []
    for name in CONFIG.get("extra_rules", []) or []:
        path = workspace / name
        if path.is_file():
            entries.append(("workspace", path))
    return entries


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


def lock_skill_files() -> None:
    """把内置技能的源文件标记为只读。

    Windows 上是只读属性，类 Unix 上是去掉写权限位；已锁定时不重复设置。
    """
    for folder in locked_skill_dirs():
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            try:
                os.chmod(path, stat.S_IREAD)
            except OSError:  # 只读标记失败不阻止启动（部分文件系统不支持）
                pass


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


def migrate_legacy_data() -> None:
    """把旧版留在代码目录 ``data/`` 里的运行时数据搬进数据根，只搬一次。

    旧版所有工作区共用一份 ``data/sessions/default.json``，只能归给迁移时
    正在用的工作区；其余目录（快照、粘贴图、shell 全文、子代理正文）整目录
    搬走。日志和 ``data/Memory`` 是可丢弃的历史残留，不迁移。
    """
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
