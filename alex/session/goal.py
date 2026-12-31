"""Agent 会话内核分包：目标（Goal）轮次：确认、进度卡片、报告/判定、收尾。"""

from __future__ import annotations

import asyncio
from typing import Any


from alex.config import (
    CONFIG,
)

from alex.session.clarify_rules import needs_clarification
from alex.session.common import (
    GOAL_INTERVIEW_PROMPT,
    GoalInterview,
    SessionError,
    USER,
)

from alex.session.goal_pipeline import GoalPipelineMixin

class GoalMixin(GoalPipelineMixin):
    """目标（Goal）轮次：确认、进度卡片、报告/判定、收尾。"""

    async def goal(self, text: str) -> dict[str, Any]:
        """先复述并等待确认；确认后才启动执行者与验收者循环。"""
        await self._wait_ready(timeout=30)
        if self.agent is None or self._model is None:
            raise SessionError("not_ready", "session is not ready")
        if self._turn_open() or self._goal_state is not None:
            raise SessionError("busy", "a reply is already running")
        if not text.strip():
            raise SessionError("internal", "empty goal")
        if self._revert is not None:
            self.commit_revert()

        # 默认 3 轮：验收者说 fail 才换一轮，出错另算（见 goal_error_retries）。
        # 以前默认 10 轮，配上请求级重试就是"看起来永远跑不完"。
        max_iters = max(1, int(CONFIG["model"].get("goal_max_iters", 3)))
        self._goal_state = state = {
            "goal": text,
            "max_iters": max_iters,
            "round": 1,
            "phase": "understanding",
            "rows": [],
            "started": 0.0,
            "seconds": 0.0,
            "execute_started": 0.0,
            "verify_started": 0.0,
            "last_result": "",
            "failed_rounds": 0,
            "error_retries": 0,
            "restatement": "",
            "brief": [],
            "questions": 0,
            "answered": 0,
            "understanding_live": True,
        }
        display = f"/goal {text}"
        history_start = len(self.history)
        self._exchange_seq += 1
        exchange_id = self._exchange_seq
        state["history_start"] = history_start
        state["exchange_id"] = exchange_id
        state["display"] = display
        self.history.append((USER, display))
        self.emit(
            "exchange_start",
            {"exchange_id": exchange_id, "text": display},
        )
        # 先挂占位卡：后面理解、出题、复述都在原卡片上原地更新
        self._goal_card_index = len(self.history)
        self.history.append(("goal_card", self._goal_card_json()))
        self.emit("goal_card", self._goal_card_view())
        self._goal_confirming = False
        self._phase = "understanding_goal"
        self._progress("Goal · Understanding request")
        self._emit_status()
        self._goal_task = asyncio.create_task(self._goal_understand(text))
        return {"understanding": True}

    async def _goal_understand(self, text: str) -> None:
        """后台理解：必要时逐题澄清，最后落到确认卡。"""
        state = self._goal_state
        if state is None:
            return
        try:
            questions, restatement = await self._goal_interview(text)
            brief: list[dict[str, str]] = []
            total = len(questions)
            for index, item in enumerate(questions, 1):
                if self._goal_state is None:
                    return
                state["phase"] = "clarifying"
                state["questions"] = total
                state["answered"] = index - 1
                state["understanding_live"] = False
                self._progress(f"Goal · Additional details {index}/{total}", "warn")
                self._update_goal_card()
                answer = await self._ask_user(
                    {
                        "question": f"({index}/{total}) {item['question']}",
                        "options": item["options"],
                        "multi": bool(item.get("multi")),
                        "allow_other": True,
                    }
                )
                brief.append(
                    {
                        "key": str(item.get("key") or "Details"),
                        "value": self._clarify_value(answer),
                    }
                )
                state["brief"] = brief
                state["answered"] = index
                self._update_goal_card()
                self._progress(
                    f"Goal · Additional details {min(index + 1, total)}/{total}"
                    if index < total
                    else "Goal · Awaiting confirmation",
                    "warn",
                )
            if self._goal_state is None:
                return
            state["phase"] = "awaiting_confirmation"
            state["restatement"] = restatement or self._one_line(text, 200)
            state["understanding_live"] = False
            self._goal_confirming = True
            self._phase = "confirming_goal"
            self._update_goal_card()
            self._progress("Goal · awaiting confirmation", "warn")
            self._emit_status()
        except asyncio.CancelledError:
            raise
        except Exception:
            state = self._goal_state
            if state is not None:
                state["phase"] = "awaiting_confirmation"
                state["restatement"] = state.get("restatement") or self._one_line(text, 200)
                state["understanding_live"] = False
                self._goal_confirming = True
                self._phase = "confirming_goal"
                self._update_goal_card()
                self._progress("Goal · awaiting confirmation", "warn")
                self._emit_status()
        finally:
            self._goal_task = None

    async def _goal_interview(self, text: str) -> tuple[list[dict], str]:
        """一次结构化调用：复述 + 0-10 道澄清题；信息够就直接只复述。

        复述只能来自模型——确认卡上那一句是"我理解你要做的事"，直接抄用户输入
        等于没理解。整段解析都包在 try 里：任何一步炸了都退回"单纯复述"再试，
        真拿不到模型输出才退回原文（这时卡片上就是原话，一眼能看出被降级了）。
        """
        fallback = self._one_line(text, 200)
        try:
            if not needs_clarification(text):
                return [], await self._restate_goal(text)
            from agentscope.message import UserMsg

            res = await self._model.generate_structured_output(
                messages=[
                    UserMsg(
                        name="user",
                        content=f"{GOAL_INTERVIEW_PROMPT}\n\nUser request:\n{text}",
                    )
                ],
                structured_model=GoalInterview,
            )
            data = getattr(res, "content", None) or {}
            interview = GoalInterview.model_validate(data)

            questions: list[dict] = []
            for item in interview.questions[:10]:
                prompt = str(item.question or "").strip()
                if not prompt:
                    continue
                options = [
                    {
                        "label": opt.label.strip(),
                        "description": opt.description.strip(),
                    }
                    for opt in item.options[:4]
                    if str(opt.label or "").strip()
                ]
                if len(options) < 2:
                    continue
                questions.append(
                    {
                        "key": str(item.key or "").strip(),
                        "question": prompt,
                        "options": options,
                        "multi": bool(item.multi),
                    }
                )
            return questions, self._join_points(interview.restatement) or fallback
        except Exception:
            # 澄清题解析炸了不该让复述跟着降级成原文：单独再要一次复述
            return [], await self._restate_goal(text)

    def _join_points(self, raw: str) -> str:
        """把多行复述压成一行，保持原有分隔风格。

        注意别加 ``@staticmethod``：这里要用 ``self._one_line``，而且静态装饰后
        调用方 ``self._join_points(text)`` 会把 text 塞进 self 位、raw 缺失，
        直接 TypeError——外面一律被兜底成「原文照抄」，确认卡上就看不到复述了。
        """
        points = [
            line.lstrip("-•* 　").strip()
            for line in (raw or "").splitlines()
            if line.strip()
        ]
        return self._one_line("；".join(points), 200)

