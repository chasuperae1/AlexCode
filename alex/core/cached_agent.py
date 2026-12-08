"""缓存友好的 Agent 子类：只改那些会破坏前缀缓存的内建行为。

放在独立模块里，主 agent（``alex.core.agent``）与子代理
（``alex.core.subagents``）都能导入；两边互相 import 会成环。
"""

from __future__ import annotations

from typing import Any

from agentscope.agent import Agent

from alex.config import CONFIG


class CacheFriendlyAgent(Agent):
    """把"会改写历史中段"的动作改成滞回式，保住前缀缓存。

    框架在每次推理前会按 ``max_image_num`` 裁掉最旧的图片，而且是"每多一张就
    裁一张"：图片一旦超过上限，每来一张新图都要改写历史中段那条同位置的消息，
    从那里开始的前缀全部失效。这里改成滞回——只有数量越过上限才动手，一次裁
    到目标值，中间那几张图进来时历史保持原样（opencode ``boundMedia`` 同款）。
    """

    @staticmethod
    def _count_images(blocks: Any) -> int:
        """数一组 block 里的图片，口径与框架的收集逻辑一致。"""
        from agentscope.message import DataBlock, HintBlock, ToolResultBlock

        def _is_image(block: Any) -> bool:
            return isinstance(block, DataBlock) and getattr(
                block.source, "media_type", ""
            ).startswith("image/")

        count = 0
        for block in blocks or []:
            if _is_image(block):
                count += 1
                continue
            nested = None
            if isinstance(block, ToolResultBlock):
                nested = block.output
            elif isinstance(block, HintBlock):
                nested = block.hint
            if isinstance(nested, list):
                count += sum(1 for sub in nested if _is_image(sub))
        return count

    def _context_image_count(self) -> int:
        return sum(
            self._count_images(msg.content) for msg in self.state.context
        )

    async def _limit_context_images(self, cfg) -> None:  # type: ignore[override]
        max_images = int(getattr(cfg, "max_image_num", 0) or 0)
        if max_images <= 0:
            return
        if self._context_image_count() <= max_images:
            return
        target = int(CONFIG["model"].get("context_image_target", 0) or 0)
        target = target if target > 0 else max(1, (max_images + 1) // 2)
        await super()._limit_context_images(
            cfg.model_copy(update={"max_image_num": min(target, max_images)})
        )
