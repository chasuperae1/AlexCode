"""删除设置页里的资源：规则文件、技能目录、记忆条目。

三条约束（来自这轮验收）：

1. **身份不是展示名**。规则/技能按「作用域 + 相对路径」，每日日志按「文件身份」
   （文件名），MEMORY.md / LESSONS.md 的条目按「文件版本 + 块标识」（内容哈希）。
   界面上看到的名字只用来渲染，绝不参与定位。
2. **确认的就是删除的**。服务端在 describe 时给出 ``target``（真实绝对路径），
   界面照抄展示；删除时按身份重新校验，目标变了就判 ``stale`` 让界面重新确认，
   不会把旧索引顺延成下一条。
3. **重试安全**。删除成功后把结果记进本次进程内的幂等表，RPC 断线重试带同一个
   ``op_id`` 回来时直接回放，不会第二次动磁盘。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any

from alex.config import (
    BUILTIN_DIR,
    CONFIG,
    LOCKED_SKILLS,
    memory_root,
    save_config,
    scope_root,
    toggle_key,
    update_workspace_settings,
    workspace_settings,
)


class DeleteError(RuntimeError):
    """删除被拒绝或失败；消息直接展示给用户。"""

    code = "delete_failed"


class StaleTarget(DeleteError):
    """确认之后目标被改动：必须让界面刷新并重新确认，不能照着旧身份硬删。"""

    code = "delete_stale"


# ---------------------------------------------------------------- 幂等表

_LEDGER: OrderedDict[str, dict] = OrderedDict()
_LEDGER_MAX = 64


def _replay(op_id: str | None) -> dict | None:
    if not op_id:
        return None
    result = _LEDGER.get(op_id)
    if result is None:
        return None
    _LEDGER.move_to_end(op_id)
    return dict(result, replayed=True)


def _remember(op_id: str | None, result: dict) -> dict:
    if op_id:
        _LEDGER[op_id] = dict(result)
        while len(_LEDGER) > _LEDGER_MAX:
            _LEDGER.popitem(last=False)
    return result


# ---------------------------------------------------------------- 路径


def _inside(path: Path, directory: Path) -> bool:
    """路径是否真的在预期目录内，防止 ``..`` 或绝对名越界。"""
    try:
        path.resolve().relative_to(directory.resolve())
    except (OSError, ValueError):
        return False
    return True


def _is_link(path: Path) -> bool:
    """符号链接 / Windows junction：不跟着它去删外面的东西。"""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None and is_junction():
            return True
    except OSError:
        return True
    return False


def _forget_exclusion(kind: str, scope: str, name: str) -> None:
    """删掉条目后清掉它的排除记录，免得同名文件重建时仍被隐藏。

    工作区作用域的排除项存在该工作区自己的设置文件里，删掉文件时也要
    一起清：否则将来同名文件重建，会莫名其妙地处于“被排除”状态。
    """
    key = f"excluded_{kind}"
    if scope == "workspace":
        own = list(workspace_settings().get(key) or [])
        remaining = [
            item
            for item in own
            if str(item) not in (toggle_key(scope, name), name)
        ]
        if remaining != own:
            update_workspace_settings({key: remaining})
        return
    keys = set(CONFIG.get(key, []) or [])
    if not keys:
        return
    keys.discard(toggle_key(scope, name))
    keys.discard(name)
    CONFIG[key] = sorted(keys)
    save_config()


# ---------------------------------------------------------------- 规则


def delete_rule(scope: str, name: str, op_id: str | None = None) -> dict:
    """删除某个作用域下的规则文件（身份：作用域 + 文件名）。"""
    if scope not in ("global", "workspace"):
        raise DeleteError("Built-in rules are read-only.")
    replayed = _replay(op_id)
    if replayed is not None:
        return replayed
    directory = scope_root(scope) / "rules"
    plain = str(name or "")
    if not plain or Path(plain).name != plain:
        raise DeleteError(f"Invalid rule name: {name}")
    path = directory / plain
    if path.suffix.lower() != ".md":
        raise DeleteError(f"Not a rule file: {name}")
    if not _inside(path, directory) or _is_link(path):
        raise DeleteError(f"Rule is outside {directory}: {name}")
    if not path.is_file():
        raise DeleteError(f"Rule no longer exists: {name}")
    try:
        path.unlink()
    except OSError as exc:
        raise DeleteError(f"Cannot delete {path.name}: {exc}") from exc
    _forget_exclusion("rules", scope, path.name)
    return _remember(
        op_id,
        {
            "kind": "rule",
            "scope": scope,
            "name": path.name,
            "target": str(path),
        },
    )


# ---------------------------------------------------------------- 技能


def _declared_name(folder: Path) -> str:
    """从 ``SKILL.md`` 的 frontmatter 读 name；读不到就返回空串。"""
    try:
        text = (folder / "SKILL.md").read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    if not text.startswith("---"):
        return ""
    for line in text.splitlines()[1:]:
        if line.strip() in ("---", "..."):
            break
        if line.lower().startswith("name:"):
            return line.split(":", 1)[1].strip().strip("\"'")
    return ""


def _force_remove_windows(func, target: Path, error) -> None:
    """只读文件先去掉属性再删；其余错误原样抛出。"""
    try:
        os.chmod(target, stat.S_IWRITE)
    except OSError:
        raise error
    try:
        func(target)
    except OSError:
        raise error


def _remove_tree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force_remove_windows)
    else:  # pragma: no cover - 仅旧解释器走这里

        def legacy(func, target, exc_info):
            _force_remove_windows(func, target, exc_info[1])

        shutil.rmtree(path, onerror=legacy)


def _skill_directory(scope: str) -> Path:
    return scope_root(scope) / "skills"


def _check_skill_target(scope: str, relative_path: str) -> Path:
    """把相对路径解析成一个「确认可以整个删掉」的技能目录。

    拒绝的东西：builtin 作用域、作用域根目录本身、``..``/绝对路径越界、
    符号链接或 junction、没有 ``SKILL.md`` 的目录。根目录下出现 ``SKILL.md``
    时 ``skill_dirs`` 会把根目录也当成一个技能，这里必须拦住。
    """
    if scope == "builtin":
        raise DeleteError("Built-in skills are read-only.")
    raw = str(relative_path or "").replace("\\", "/").strip("/")
    if not raw or raw in (".", ".."):
        raise DeleteError("Refusing to delete the skills root.")
    rel = Path(raw)
    if rel.is_absolute() or any(part in ("..", ".") for part in rel.parts):
        raise DeleteError(f"Invalid skill path: {relative_path}")
    directory = _skill_directory(scope)
    path = directory / rel
    if path.resolve() == directory.resolve():
        raise DeleteError("Refusing to delete the skills root.")
    if not _inside(path, directory):
        raise DeleteError(f"Skill is outside {directory}: {relative_path}")
    if _inside(path, BUILTIN_DIR):
        raise DeleteError("Built-in skills are read-only.")
    if path.name in LOCKED_SKILLS:
        raise DeleteError("Built-in skills are read-only.")
    if _is_link(path):
        raise DeleteError(f"Skill is a link, not a directory: {relative_path}")
    if not path.is_dir() or not (path / "SKILL.md").is_file():
        raise StaleTarget(f"Skill no longer exists: {relative_path}")
    return path


def delete_skill(
    scope: str,
    relative_path: str,
    op_id: str | None = None,
) -> dict:
    """删除整个技能目录（身份：作用域 + 相对技能根的路径）。"""
    replayed = _replay(op_id)
    if replayed is not None:
        return replayed
    path = _check_skill_target(scope, relative_path)
    try:
        _remove_tree(path)
    except OSError as exc:
        raise DeleteError(f"Cannot delete {path.name}: {exc}") from exc
    _forget_exclusion("skills", scope, path.name)
    return _remember(
        op_id,
        {
            "kind": "skill",
            "scope": scope,
            "name": path.name,
            "relative_path": relative_path,
            "target": str(path),
        },
    )


# ---------------------------------------------------------------- 记忆


def _atomic_write(path: Path, text: str) -> None:
    """临时文件 + 替换，避免写一半把整份记忆弄坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def digest(text: str) -> str:
    """内容指纹：describe 与删除算的是同一份字节，用来发现目标已被改动。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def split_blocks(text: str) -> tuple[str, list[tuple[str, str]]]:
    """按 ``## 标题`` 切块，返回 (首个标题之前的前缀, [(标题, 整块原文)])。

    整块原文包含标题行和正文，删除后按原顺序拼回去，不用重新排版。
    """
    prefix: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    heading: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if heading is not None:
                blocks.append((heading, body))
            heading = line[3:].strip()
            body = [line]
        elif heading is None:
            prefix.append(line)
        else:
            body.append(line)
    if heading is not None:
        blocks.append((heading, body))
    return "\n".join(prefix).strip("\n"), [
        (name, "\n".join(lines).strip("\n")) for name, lines in blocks
    ]


def block_id(block_text: str) -> str:
    """块标识：整块内容的指纹，和位置无关，重排/插入别的块都不会指错。"""
    return digest(block_text)


def _drop_block(text: str, wanted: str) -> tuple[str, str]:
    """删掉指纹为 ``wanted`` 的那一块，返回 (标题, 新全文)。"""
    prefix, blocks = split_blocks(text)
    matches = [index for index, (_name, body) in enumerate(blocks) if block_id(body) == wanted]
    if not matches:
        raise StaleTarget("That entry changed or no longer exists; refresh the list.")
    if len(matches) > 1:  # 内容完全相同的两块：按第一个匹配删，仍是确定目标
        matches = matches[:1]
    index = matches[0]
    heading = blocks[index][0]
    kept = [body for number, (_name, body) in enumerate(blocks) if number != index]
    parts = [prefix] + kept
    body_text = "\n\n".join(part for part in parts if part.strip())
    return heading, body_text + ("\n" if body_text else "")


def _memory_path(kind: str) -> Path:
    name = "MEMORY.md" if kind == "entry" else "LESSONS.md"
    return memory_root() / name


def _delete_block(kind: str, version: str | None, block: str | None) -> tuple[Path, str]:
    path = _memory_path(kind)
    if not path.is_file():
        raise StaleTarget(f"{path.name} no longer exists.")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DeleteError(f"Cannot read {path.name}: {exc}") from exc
    if version and digest(text) != version:
        raise StaleTarget(f"{path.name} changed since the list was loaded.")
    heading, updated = _drop_block(text, str(block or ""))
    try:
        _atomic_write(path, updated)
    except OSError as exc:
        raise DeleteError(f"Cannot write {path.name}: {exc}") from exc
    return path, heading


def delete_memory(
    kind: str,
    *,
    name: str | None = None,
    version: str | None = None,
    block: str | None = None,
    op_id: str | None = None,
) -> dict:
    """删除一条记忆：``entry`` / ``lesson`` 按「文件版本 + 块标识」，``log`` 按文件名。"""
    replayed = _replay(op_id)
    if replayed is not None:
        return replayed
    clean = str(kind or "").removeprefix("memory_")
    if clean in ("entry", "lesson"):
        path, heading = _delete_block(clean, version, block)
        return _remember(
            op_id,
            {
                "kind": clean,
                "name": heading,
                "target": str(path),
                "version": digest(path.read_text(encoding="utf-8")),
            },
        )
    if clean == "log":
        directory = memory_root() / "memory"
        plain = str(name or "")
        if not plain or Path(plain).name != plain or not plain.endswith(".md"):
            raise DeleteError(f"Invalid log name: {name}")
        path = directory / plain
        if not _inside(path, directory) or _is_link(path):
            raise DeleteError(f"Log is outside {directory}: {name}")
        if not path.is_file():
            raise StaleTarget(f"Daily log no longer exists: {name}")
        try:
            path.unlink()
        except OSError as exc:
            raise DeleteError(f"Cannot delete {path.name}: {exc}") from exc
        return _remember(
            op_id,
            {
                "kind": "log",
                "name": path.name,
                "target": str(path),
            },
        )
    raise DeleteError(f"Unknown memory kind: {kind}")


__all__: list[Any] = [
    "DeleteError",
    "StaleTarget",
    "block_id",
    "delete_memory",
    "delete_rule",
    "delete_skill",
    "digest",
    "split_blocks",
]
