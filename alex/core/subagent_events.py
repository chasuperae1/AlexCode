"""子代理事件的归一化：会话层与界面层共用同一套字段映射。

子代理通过事件流把生命周期与工具进度发给会话层，会话层维护注册表并转播，
界面层再消费同一份事件。两端各写一遍 ``data.get(...)`` 很容易漂移，这里
集中处理默认值与类型转换。
"""

from __future__ import annotations

from typing import Any


def new_subagent_record(subagent_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """新建一条子代理运行记录（启动事件与兜底初始化共用）。"""
    source = data or {}
    return {
        "id": subagent_id,
        "label": str(source.get("label") or "Subagent"),
        "description": str(source.get("description") or ""),
        "model": str(source.get("model") or ""),
        "prompt": str(source.get("prompt") or ""),
        "started_at": float(source.get("started_at") or 0.0),
        "status": "running",
        "elapsed": 0.0,
        "steps": 0,
        "text": "",
        "thinking": "",
        "transcript": [],
        "waiting": False,
        "waiting_tool": "",
        "result": "",
        "error": "",
    }


def apply_subagent_start(record: dict[str, Any], data: dict[str, Any]) -> None:
    """把启动事件的元信息写入记录，并重置运行态字段。"""
    record.update(
        {
            "label": str(data.get("label") or "Subagent"),
            "description": str(data.get("description") or ""),
            "model": str(data.get("model") or ""),
            "prompt": str(data.get("prompt") or ""),
            "started_at": float(data.get("started_at") or 0.0),
            "status": "running",
            "elapsed": 0.0,
            "steps": 0,
            "waiting": False,
            "waiting_tool": "",
            "result": "",
            "error": "",
            "text": "",
            "thinking": "",
        }
    )
    record.setdefault("transcript", [])


def apply_subagent_delta(record: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """累加正文/思考增量，返回要写入 transcript 的条目。"""
    channel = str(data.get("channel") or "text")
    delta = str(data.get("delta") or "")
    if channel == "thinking":
        record["thinking"] = str(record.get("thinking") or "") + delta
        return {"kind": "think", "delta": delta}
    record["text"] = str(record.get("text") or "") + delta
    return {"kind": "text", "delta": delta}


def apply_subagent_tool(record: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """更新工具步数，返回归一化后的工具 transcript 条目。"""
    if str(data.get("phase") or "") == "start":
        record["steps"] = int(record.get("steps") or 0) + 1
    state = str(data.get("state") or "")
    return {
        "kind": "tool",
        "call_id": str(data.get("call_id") or ""),
        "name": str(data.get("name") or "Tool"),
        "phase": str(data.get("phase") or ""),
        "state": state,
        "elapsed": float(data.get("elapsed") or 0.0),
        # 旧快照没有 ok 字段时按执行状态推断，界面按普通工具行降级
        "ok": bool(data.get("ok", state == "success")),
        "command": str(data.get("command") or ""),
        "cwd": str(data.get("cwd") or ""),
        "stdout": str(data.get("stdout") or ""),
        "exit_code": data.get("exit_code"),
        "line_count": int(data.get("line_count") or 0),
        "diff": str(data.get("diff") or ""),
        "path": str(data.get("path") or ""),
        "error": str(data.get("error") or ""),
        # 文件类工具的目标与整行文案：子页据此画出「读了什么」
        "target": str(data.get("target") or ""),
        "text": str(data.get("text") or ""),
        # Execute 的脚本与结果：子页用同款可展开卡片展示
        "code": str(data.get("code") or ""),
        "result": str(data.get("result") or ""),
        "summary": str(data.get("summary") or ""),
        "timeout": int(data.get("timeout") or 60),
    }


def apply_subagent_end(record: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """写入终态并返回结束 transcript 条目。"""
    state = str(data.get("state") or "completed")
    record.update(
        {
            "status": state,
            "elapsed": float(
                data.get("seconds") or record.get("elapsed") or 0.0
            ),
            "steps": int(data.get("steps") or record.get("steps") or 0),
            "waiting": False,
            "waiting_tool": "",
            "result": str(data.get("result") or ""),
            "error": str(data.get("error") or ""),
        }
    )
    return {
        "kind": "end",
        "status": state,
        "seconds": float(data.get("seconds") or 0.0),
        "steps": int(data.get("steps") or 0),
        "error": str(data.get("error") or ""),
    }
