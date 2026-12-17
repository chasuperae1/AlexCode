"""设置页的数据快照：一次 describe 的结果，直接交给 SettingsScreen 渲染。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class DeleteOutcome:
    """一次删除的结果：删除本身与列表刷新是两件事，必须分开报。

    ``status`` 取值：
    - ``ok``：删除成功且 describe 刷新成功，``payload`` 可用来重建列表
    - ``refresh_failed``：删除已确认成功，但拉不到新列表（旧列表不能再点删除）
    - ``stale``：目标在确认期间被改动，什么都没删，需要刷新后重新确认
    - ``unknown``：请求可能已到达服务端但响应丢失，结果不可判定
    """

    status: str
    payload: dict[str, Any] | None = None
    message: str = ""


@dataclass
class SettingsData:
    """设置页所需的全部只读数据，避免构造器长出十几个参数。"""

    sections: list[tuple[str, str, str]] = field(default_factory=list)
    skills: list[tuple[str, str, bool]] = field(default_factory=list)
    rules: list[tuple[str, str, bool]] = field(default_factory=list)
    # 与 skills / rules 逐项对齐的来源作用域；为空表示不区分作用域
    skill_scopes: list[str] = field(default_factory=list)
    rule_scopes: list[str] = field(default_factory=list)
    # 删除身份与服务端算出的真实目标：界面只展示、只回传，不自己拼路径
    skill_ids: list[str] = field(default_factory=list)
    skill_targets: list[str] = field(default_factory=list)
    rule_targets: list[str] = field(default_factory=list)
    skill_details: dict[str, str] = field(default_factory=dict)
    rule_details: dict[str, str] = field(default_factory=dict)
    mcp_servers: list[tuple[str, str, bool, bool]] = field(default_factory=list)
    mcp_tools: list[tuple[str, str, str, bool]] = field(default_factory=list)
    tokens: dict[str, Any] = field(default_factory=dict)
    memory: dict[str, Any] = field(default_factory=dict)
    display_mode: str = "developer"

    @classmethod
    def from_payload(
        cls, data: dict[str, Any], *, display_mode: str = "developer"
    ) -> "SettingsData":
        """把 ``describe()`` 的原始 dict 转成带类型的快照。"""
        return cls(
            sections=[tuple(item) for item in data.get("sections", [])],
            skills=[tuple(item) for item in data.get("skills", [])],
            rules=[tuple(item) for item in data.get("rules", [])],
            skill_scopes=list(data.get("skill_scopes") or []),
            rule_scopes=list(data.get("rule_scopes") or []),
            skill_ids=list(data.get("skill_ids") or []),
            skill_targets=list(data.get("skill_targets") or []),
            rule_targets=list(data.get("rule_targets") or []),
            skill_details=dict(data.get("skill_details") or {}),
            rule_details=dict(data.get("rule_details") or {}),
            mcp_servers=[tuple(item) for item in data.get("mcp_servers", [])],
            mcp_tools=[tuple(item) for item in data.get("mcp_tools", [])],
            tokens=dict(data.get("tokens") or {}),
            memory=dict(data.get("memory") or {}),
            display_mode=display_mode,
        )
