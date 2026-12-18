"""Edit 的多处替换解析与实际应用，供工具本体和各处 diff 生成共用。

一次 Edit 可以带 ``edits`` 数组按顺序修改同一文件的多处内容；任意一处
匹配失败都不写盘，整批视为失败。旧版的单组 ``old_string/new_string``
仍然等价于只有一个元素的 ``edits``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


class EditOpError(ValueError):
    """参数不合法，或某一处替换无法匹配。"""


@dataclass(frozen=True)
class EditOp:
    old_string: str
    new_string: str
    replace_all: bool = False


def _prefix(index: int, total: int) -> str:
    return f"Edit {index} of {total}: " if total > 1 else ""


def parse_edit_ops(args: dict[str, Any]) -> list[EditOp]:
    """把工具参数解析成有序的替换操作；参数不合法时抛 ``EditOpError``。"""
    edits = args.get("edits")
    legacy_old = args.get("old_string")
    legacy_new = args.get("new_string")
    legacy_present = bool(legacy_old) or bool(legacy_new)

    if edits is not None:
        if not isinstance(edits, list):
            raise EditOpError("edits must be a list of {old_string, new_string} objects.")
        if not edits:
            if legacy_present:
                edits = None
            else:
                raise EditOpError("edits must contain at least one replacement.")
        else:
            if legacy_present:
                raise EditOpError(
                    "Provide either edits or old_string/new_string, not both."
                )
            total = len(edits)
            ops: list[EditOp] = []
            for index, item in enumerate(edits, 1):
                prefix = _prefix(index, total)
                if not isinstance(item, dict):
                    raise EditOpError(
                        f"{prefix}each edits item must be an object with "
                        "old_string and new_string."
                    )
                old = item.get("old_string")
                new = item.get("new_string")
                replace_all = item.get("replace_all", False)
                if not isinstance(old, str) or not old:
                    raise EditOpError(f"{prefix}old_string must be a nonempty string.")
                if not isinstance(new, str):
                    raise EditOpError(f"{prefix}new_string must be a string.")
                if not isinstance(replace_all, bool):
                    raise EditOpError(f"{prefix}replace_all must be true or false.")
                if old == new:
                    raise EditOpError(
                        f"{prefix}old_string and new_string are identical. "
                        "No changes to make."
                    )
                ops.append(EditOp(old, new, replace_all))
            return ops

    if not isinstance(legacy_old, str) or not legacy_old:
        raise EditOpError(
            "old_string must not be empty. Use the Write tool to populate an "
            "empty file."
        )
    if not isinstance(legacy_new, str):
        raise EditOpError("new_string is required and must be a string.")
    replace_all = args.get("replace_all", False)
    if not isinstance(replace_all, bool):
        raise EditOpError("replace_all must be true or false.")
    if legacy_old == legacy_new:
        raise EditOpError(
            "old_string and new_string are identical. No changes to make."
        )
    return [EditOp(legacy_old, legacy_new, replace_all)]


def apply_edit_ops(
    content: str,
    ops: Sequence[EditOp],
    *,
    file_path: str = "",
) -> tuple[str, list[int]]:
    """在内存中按顺序应用全部替换，返回（新内容，每次替换的次数）。

    只有全部替换都成功才返回；任何一处找不到或不唯一都会抛错，调用方
    因此可以把整批修改当作原子操作，不会出现只改了一半的文件。
    """
    updated = content
    total = len(ops)
    counts: list[int] = []
    for index, op in enumerate(ops, 1):
        prefix = _prefix(index, total)
        occurrences = updated.count(op.old_string)
        if occurrences == 0:
            suffix = f" in {file_path}" if file_path else ""
            raise EditOpError(f"{prefix}old_string not found{suffix}")
        if occurrences > 1 and not op.replace_all:
            suffix = f" in {file_path}" if file_path else ""
            raise EditOpError(
                f"{prefix}old_string appears {occurrences} times{suffix}. "
                "Set replace_all=true to replace all occurrences, or make "
                "old_string more specific."
            )
        if op.replace_all:
            updated = updated.replace(op.old_string, op.new_string)
            counts.append(occurrences)
        else:
            updated = updated.replace(op.old_string, op.new_string, 1)
            counts.append(1)
    return updated, counts


def diff_for_edit_args(
    path: str,
    base: str | None,
    args: dict[str, Any],
) -> str:
    """根据一次 Edit 的参数生成 unified diff。

    有完整原文时按实际前后内容生成，多处修改会自然呈现为多个 hunk；
    拿不到原文或原文对不上时退回替换片段的对比。
    """
    from alex.screens.diff import text_diff

    try:
        ops = parse_edit_ops(args)
    except EditOpError:
        return ""

    if base is not None:
        try:
            updated, _ = apply_edit_ops(base, ops, file_path=path)
        except EditOpError:
            pass
        else:
            return text_diff(path, base, updated)

    old = "\n".join(op.old_string for op in ops)
    new = "\n".join(op.new_string for op in ops)
    return text_diff(path, old, new)