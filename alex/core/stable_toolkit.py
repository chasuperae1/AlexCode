"""把请求最前面的「前缀区」钉住：工具 schema 与技能清单。

AgentScope 每次准备模型输入都会重算一遍这两样东西：

- ``Toolkit.get_tool_schemas`` → ``_get_available_tools``，顺带向每个 MCP 客户端
  重新列举工具（有状态连接是每次真发 ``tools/list``）；
- ``Agent._get_system_prompt`` → ``Toolkit.get_skill_instructions``，扫盘后把技能
  清单重新渲染进 system prompt。

而这两样都位于请求的开头（工具定义 + system）：任何一处字节变化，provider 的前缀
缓存从那里往后全部作废，包括整段历史。一次迭代里它们还会被调用 2-3 次（压缩预检、
token 预检、正式请求），加上每次工具调用判定可用性各一次。

这里给两者各加一层版本化缓存：读命中直接返回，写操作（增删工具、清空、重新装配）
把版本号加一，下一次读才重算。工具顺序与技能顺序都钉死，不依赖文件系统或服务端
返回顺序。
"""

from __future__ import annotations

import copy
from typing import Any

from agentscope.tool import Toolkit


class StableToolkit(Toolkit):
    """工具 schema 与技能清单的版本化缓存。

    语义与父类完全一致，只是把「每请求重算」换成「每装配一次算一次」：agent 构建
    完成后这两样在前缀区就不再变了，技能/规则/工具集的变化统一走 ``rebuild_agent``。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cache_generation = 0
        self._tool_schema_cache: dict[tuple, tuple[int, tuple, list[dict]]] = {}
        self._skill_text_cache: dict[tuple, tuple[int, tuple, str | None]] = {}

    # ---------------------------------------------------------------- 版本
    def _invalidate(self) -> None:
        self._cache_generation += 1

    def _mcp_signature(self) -> tuple:
        """各 MCP 客户端的工具表代际。

        MCP 增减工具不经过 ``add_tool``，只看版本号会漏掉；父类在收到
        ``tools/list_changed`` 时会把这个代际加一，读缓存时顺手比一次。
        """
        gens = []
        for group in getattr(self, "tool_groups", []):
            for client in getattr(group, "mcps", []):
                gens.append(int(getattr(client, "_tool_list_generation", 0) or 0))
        return tuple(gens)

    async def add_tool(
        self,
        tool: Any,
        group_name: str = "basic",
    ) -> None:
        # 机密中间件在装配处统一挂上：新增工具（含 MCP 动态加入的）都自动具备
        # 「进参数换句柄、出回包脱敏」这两步，不必每个工具各写一遍。
        from alex.core.lessons_guard import attach as attach_lessons
        from alex.core.secrets import attach

        attach(tool)
        attach_lessons(tool)
        await super().add_tool(tool, group_name)
        self._invalidate()

    async def _get_available_tools(self, groups: list[str] | None = None) -> dict:
        """补挂机密中间件：真正会被调用的工具都在这张表里。

        中间件是按工具对象存的（``ToolBase._middlewares``），而构造器里的工具
        和 ``client.list_tools()`` 拿到的 MCP 工具都不经过 ``add_tool``——只在
        ``add_tool`` 里挂，主力工具会全部漏掉：句柄不替换、回包不脱敏、出网
        确认卡不弹。这里在父类收齐工具之后统一补挂，``attach`` 幂等，重复
        进出这张表不会叠层。
        """
        tools = await super()._get_available_tools(groups)
        from alex.core.lessons_guard import attach as attach_lessons
        from alex.core.secrets import attach

        for registered in tools.values():
            tool = getattr(registered, "tool", None)
            attach(tool)
            attach_lessons(tool)
        return tools

    async def remove_tool(self, tool_name: str | list[str]) -> None:
        await super().remove_tool(tool_name)
        self._invalidate()

    async def clear(self) -> None:
        await super().clear()
        self._invalidate()

    # ---------------------------------------------------------------- 读缓存
    @staticmethod
    def _key(groups: list[str] | None) -> tuple:
        return tuple(groups or ())

    async def get_tool_schemas(self, groups: list[str] | None = None) -> list[dict]:
        """工具 schema：同一版本内逐字节相同，返回副本避免调用方就地改。"""
        key = self._key(groups)
        mcp = self._mcp_signature()
        cached = self._tool_schema_cache.get(key)
        if cached is not None and cached[0] == self._cache_generation and cached[1] == mcp:
            return copy.deepcopy(cached[2])
        schemas = await super().get_tool_schemas(groups)
        self._tool_schema_cache[key] = (self._cache_generation, mcp, schemas)
        return copy.deepcopy(schemas)

    async def get_skill_instructions(
        self,
        activated_groups: list[str] | None = None,
    ) -> str | None:
        """技能清单：同理缓存，避免每请求扫盘 + 重渲染。"""
        key = self._key(activated_groups)
        mcp = self._mcp_signature()
        cached = self._skill_text_cache.get(key)
        if cached is not None and cached[0] == self._cache_generation and cached[1] == mcp:
            return cached[2]
        text = await super().get_skill_instructions(activated_groups)
        self._skill_text_cache[key] = (self._cache_generation, mcp, text)
        return text
