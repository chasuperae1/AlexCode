"""Agent 的长期记忆中间件（对外仍通过 alex.memory 暴露）。"""

from __future__ import annotations

from agentscope.agent import Agent
from agentscope.middleware import MiddlewareBase

# clear_memory 由 alex.memory 对外再导出（alex/cli.py、session/workspace.py 使用）
from alex.memory.models import clear_memory  # noqa: F401
from alex.memory.consolidate import ConsolidateMixin
from alex.memory.core import CoreMixin
from alex.memory.lessons import LessonsMixin
from alex.memory.reflect import ReflectMixin


class DailyMemoryMiddleware(
    CoreMixin,
    ConsolidateMixin,
    ReflectMixin,
    LessonsMixin,
    MiddlewareBase,
):
    """Append conversation turns to daily logs and consolidate them in background."""
    MAX_MESSAGE_CHARS = 2000
    MAX_INPUT_CHARS = 20000
    CONSOLIDATION_PROMPT = """You maintain Alex's long-term task memory in MEMORY.md.

The input contains two parts: the current MEMORY.md and new daily memory logs.
Merge them into one concise, deduplicated Markdown document.

Rules:
- Keep only durable facts, decisions, completed tasks, and unresolved follow-ups.
- Remove small talk, duplicates, temporary state, and tool-call noise.
- Merge by topic; newer information overrides older information.
- Do not record user preferences or behavioral rules; they belong in the rules/ directory.
- Keep the whole document within {max_chars} characters.
- Output only the complete Markdown body, starting with "# Memory", with no code fence."""
    REFLECTION_PROMPT = """You are Alex's memory reflector. The input contains a context-compaction summary, the original conversation before compaction, and existing lessons.

Extract 0-3 lessons that remain valuable across sessions: user preferences, corrected approaches, and project conventions.

Rules:
- Keep only long-term useful content; omit one-off tasks, temporary state, and small talk.
- Never record secrets, passwords, or other sensitive information.
- Do not output anything that duplicates or semantically matches the existing lessons.
- For content, state clearly "how to do it + why", within 300 characters.
- The summary is only an index: user preferences, corrections, and conventions in the original conversation take precedence over the summary; absence from the summary does not mean the user never said it.
- Return an empty array when nothing is worth keeping."""
    REFLECTION_MIN_CONFIDENCE = 0.7
    MAX_LESSONS = 20
    MAX_LESSONS_CHARS = 12000
    MAX_LESSON_CONTENT_CHARS = 2000
    MERGE_PROMPT = """You are consolidating Alex's long-term lessons in LESSONS.md. The input is all existing lesson entries.

Merge semantic duplicates and remove obsolete or low-value entries, then output a concise list of lessons.

Rules:
- At most {max_lessons} entries, each content at most {max_content} characters, total within {max_chars} characters.
- Prefer high-confidence, still-applicable, high-impact lessons.
- For content, state clearly "how to do it + why".
- Do not add facts that are not in the input.
- Return an empty array when nothing should be kept."""


def find_memory_middleware(agent: Agent) -> DailyMemoryMiddleware | None:
    """从 Agent 的中间件链里找到当前的记忆中间件。"""
    for name in ("_reply_middlewares", "_compress_context_middlewares"):
        for middleware in getattr(agent, name, ()):
            if isinstance(middleware, DailyMemoryMiddleware):
                return middleware
    return None

