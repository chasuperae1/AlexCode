"""流式正文的块级切分：已定稿的块各自渲染一次，只有尾巴每帧重排。

OpenCode 的做法是「每个完成的 part 渲染一次并缓存，只有正在流式的那一个
part 每帧重渲染」（见 internal/components/chat/cache.go 与 messages.go）。
这里把同一套思路搬到 Rich/Markdown：用 markdown-it 的顶层 token 边界把正文
切成块，已经确定收尾的块交给独立控件（渲染一次、结果进 LRU），只有最后
一块留在流式控件里。

切分只认「块已经结束」这个事实，不猜内容：
- 段落后面紧跟 ``---`` 会变成 setext 标题；
- 列表、表格、引用都能被后面的行续上；
- 表格要等分隔行到达才成立。
所以这些类型只有出现空行（或围栏已有闭合行）才算结束；链接引用定义会
影响前面所有块，一旦出现就整段不切。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from markdown_it import MarkdownIt

# 与 Rich 的 Markdown 用同一套解析器配置（rich/markdown.py:558）
_PARSER = MarkdownIt().enable("strikethrough").enable("table")

# 自己就能收尾的类型：ATX 标题、分隔线。后面接任何字符都会另起一块。
_SELF_CLOSED = {"heading", "hr"}

# ``[id]: url`` 出现在尾巴里时，前面的块不能提前定稿
_LINK_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:\s*\S", re.MULTILINE)


@dataclass(frozen=True)
class RegionSplit:
    """一次切分结果：``committed`` 是能定稿的前缀，``tail`` 是余下还在长的部分。"""

    committed: str
    tail: str
    kind: str = ""
    closed: bool = False


def _kind(token) -> str:
    return token.type[:-5] if token.type.endswith("_open") else token.type


def _top_level(source: str) -> list:
    """markdown-it 的顶层块：带行号映射、层级为 0 的起始 token。"""
    return [
        token
        for token in _PARSER.parse(source)
        if token.level == 0 and token.map
    ]


def _fence_closed(lines: list[str], start: int, end: int) -> bool:
    head = lines[start].lstrip()
    if not head.startswith(("```", "~~~")) or end - start < 2:
        return False
    closing = lines[end - 1].strip()
    return len(closing) >= 3 and set(closing) == {head[0]}


def split_region(source: str) -> RegionSplit:
    """把一段还在增长的 Markdown 切成「可定稿前缀 + 尾巴」。"""
    if not source.strip():
        return RegionSplit("", source)
    lines = source.splitlines()
    tokens = _top_level(source)
    if not tokens:
        # 连顶层块都还没解析出来（例如刚写下半个标记）：整段留在尾巴里
        return RegionSplit("", source, "paragraph")

    last = tokens[-1]
    start, end = int(last.map[0]), int(last.map[1])
    kind = _kind(last)
    closed = (
        kind in _SELF_CLOSED
        or (kind == "fence" and _fence_closed(lines, start, end))
        or (end < len(lines) and not lines[end].strip())
    )
    cut = len(lines) if closed else start
    if cut <= 0 or _LINK_DEF.search(source):
        return RegionSplit("", source, kind, closed)

    kept = source.splitlines(keepends=True)
    return RegionSplit("".join(kept[:cut]), "".join(kept[cut:]), kind, closed)
