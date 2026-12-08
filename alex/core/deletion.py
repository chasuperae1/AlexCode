"""删除设置页里的资源：规则文件、技能目录、记忆条目。

路径一律按作用域根重建，只接受展示用的名字；内置资源直接拒绝。
所有函数同步执行，返回一份可供界面提示的摘要。
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from alex.config import (
    BUILTIN_DIR,
    CONFIG,
    LOCKED_SKILLS,
    memory_root,
    save_config,
    scope_root,
    skill_dirs,
    toggle_key,
)


class DeleteError(RuntimeError):
    """删除被拒绝或失败；消息直接展示给用户。"""


def _inside(path: Path, directory: Path) -> bool:
    """路径是否真的在预期目录内，防止 ``..`` 或绝对名越界。"""
    try:
        path.resolve().relative_to(directory.resolve())
    except (OSError, ValueError):
        return False
    return True


def _forget_exclusion(kind: str, scope: str, name: str) -> None:
    """删掉条目后清掉它的排除记录，免得同名文件重建时仍被隐藏。"""
    key = f"excluded_{kind}"
    keys = set(CONFIG.get(key, []) or [])
    if not keys:
        return
    keys.discard(toggle_key(scope, name))
    keys.discard(name)
    CONFIG[key] = sorted(keys)
    save_config()


# ---------------------------------------------------------------- 规则


def delete_rule(scope: str, name: str) -> dict:
    """删除某个作用域下的规则文件。"""
    if scope not in ("global", "workspace"):
        raise DeleteError("Built-in rules are read-only.")
    directory = scope_root(scope) / "rules"
    plain = str(name or "")
    if not plain or Path(plain).name != plain:
        raise DeleteError(f"Invalid rule name: {name}")
    path = directory / plain
    if path.suffix.lower() != ".md":
        raise DeleteError(f"Not a rule file: {name}")
    if not _inside(path, directory):
        raise DeleteError(f"Rule is outside {directory}: {name}")
    if not path.is_file():
        raise DeleteError(f"Rule no longer exists: {name}")
    try:
        path.unlink()
    except OSError as exc:
        raise DeleteError(f"Cannot delete {path.name}: {exc}") from exc
    _forget_exclusion("rules", scope, path.name)
    return {"kind": "rule", "scope": scope, "name": path.name, "path": str(path)}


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


def find_skill_dir(scope: str, name: str) -> Path:
    """按展示名找技能目录：文件夹名优先，其次 frontmatter 里的 name。"""
    directory = scope_root(scope) / "skills"
    for folder, path in skill_dirs(directory).items():
        if folder == name:
            return path
    for _folder, path in skill_dirs(directory).items():
        if _declared_name(path) == name:
            return path
    raise DeleteError(f"Skill not found: {name}")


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


def delete_skill(scope: str, name: str) -> dict:
    """删除整个技能目录。"""
    if scope == "builtin" or name in LOCKED_SKILLS:
        raise DeleteError("Built-in skills are read-only.")
    path = find_skill_dir(scope, name)
    if _inside(path, BUILTIN_DIR):
        raise DeleteError("Built-in skills are read-only.")
    try:
        _remove_tree(path)
    except OSError as exc:
        raise DeleteError(f"Cannot delete {path.name}: {exc}") from exc
    _forget_exclusion("skills", scope, path.name)
    return {"kind": "skill", "scope": scope, "name": path.name, "path": str(path)}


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


def _drop_block(text: str, index: int) -> tuple[str, str]:
    """删掉第 ``index`` 个 ``## `` 小节，返回 (标题, 新全文)。"""
    lines = text.splitlines()
    starts = [number for number, line in enumerate(lines) if line.startswith("## ")]
    if not starts:
        raise DeleteError("Nothing to delete in this file.")
    if not 0 <= index < len(starts):
        raise DeleteError("That entry no longer exists.")
    heading = lines[starts[index]][3:].strip()
    prefix = "\n".join(lines[: starts[0]]).strip("\n")
    chunks: list[list[str]] = []
    for number, start in enumerate(starts):
        stop = starts[number + 1] if number + 1 < len(starts) else len(lines)
        chunks.append(lines[start:stop])
    del chunks[index]
    parts = [prefix] + ["\n".join(chunk).strip("\n") for chunk in chunks]
    body = "\n\n".join(part for part in parts if part.strip())
    return heading, body + ("\n" if body else "")


def _delete_block(path: Path, index: int) -> str:
    if not path.is_file():
        raise DeleteError(f"{path.name} does not exist.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DeleteError(f"Cannot read {path.name}: {exc}") from exc
    heading, updated = _drop_block(text, index)
    try:
        _atomic_write(path, updated)
    except OSError as exc:
        raise DeleteError(f"Cannot write {path.name}: {exc}") from exc
    return heading


def delete_memory(kind: str, index: int) -> dict:
    """删除一条记忆：``entry`` / ``lesson`` 改 MD 块，``log`` 删整份文件。"""
    if kind in ("entry", "memory_entry"):
        path = memory_root() / "MEMORY.md"
        heading = _delete_block(path, index)
        return {"kind": "entry", "name": heading, "path": str(path)}
    if kind in ("lesson", "memory_lesson"):
        path = memory_root() / "LESSONS.md"
        heading = _delete_block(path, index)
        return {"kind": "lesson", "name": heading, "path": str(path)}
    if kind in ("log", "memory_log"):
        directory = memory_root() / "memory"
        files = sorted(directory.glob("*.md"), reverse=True) if directory.is_dir() else []
        if not 0 <= index < len(files):
            raise DeleteError("That daily log no longer exists.")
        path = files[index]
        if not _inside(path, directory):
            raise DeleteError(f"Log is outside {directory}: {path.name}")
        try:
            path.unlink()
        except OSError as exc:
            raise DeleteError(f"Cannot delete {path.name}: {exc}") from exc
        return {"kind": "log", "name": path.name, "path": str(path)}
    raise DeleteError(f"Unknown memory kind: {kind}")
