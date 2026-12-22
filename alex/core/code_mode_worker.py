"""Execute 的脚本子进程入口。

父进程通过 stdin/stdout 的 JSON 行协议与这里通信：
- 启动后先发 ``{"type": "ready"}``，再运行脚本；
- 脚本里的嵌套工具调用发 ``{"type": "call", ...}``，父进程在主事件循环里
  走权限检查后回 ``{"id": ..., "ok": ..., ...}``；
- 结束发 ``{"type": "result", ...}``。

超时或取消时父进程直接终止这个进程，因此脚本即使写了
``while True: try: ... except: pass`` 也无法继续占用 worker。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from typing import Any

from alex.core.code_sandbox import ToolError, _format_script_error, run_script


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _send_call(req_id: int, name: Any, args: Any) -> None:
    payload = {"type": "call", "id": req_id, "name": name, "args": args}
    try:
        line = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ToolError(
            f"arguments for {name} must be JSON-serializable: {exc}"
        ) from exc
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


async def _serve(source: str, catalog: dict[str, dict], timeout: float) -> None:
    loop = asyncio.get_running_loop()
    pending: dict[int, asyncio.Future[str]] = {}
    next_id = 0

    def resolve(req_id: Any, message: dict[str, Any]) -> None:
        future = pending.pop(req_id, None)
        if future is None or future.done():
            return
        if message.get("ok"):
            future.set_result(str(message.get("value") or ""))
        else:
            future.set_exception(
                ToolError(str(message.get("error") or "tool call failed"))
            )

    def reader() -> None:
        try:
            for line in sys.stdin:
                try:
                    message = json.loads(line)
                except (TypeError, ValueError):
                    continue
                req_id = message.get("id")
                future = pending.get(req_id)
                if future is None or future.done():
                    continue
                try:
                    loop.call_soon_threadsafe(resolve, req_id, message)
                except RuntimeError:
                    return
        except Exception:
            pass
        finally:
            # 父进程关闭管道时让仍在等待的调用失败，避免事件循环挂住
            for req_id in list(pending):
                future = pending.get(req_id)
                if future is not None and not future.done():
                    try:
                        loop.call_soon_threadsafe(
                            resolve,
                            req_id,
                            {"ok": False, "error": "Execute worker connection closed"},
                        )
                    except RuntimeError:
                        return

    threading.Thread(
        target=reader,
        name="alex-execute-ipc",
        daemon=True,
    ).start()

    async def request_call(name: str, args: dict[str, Any]) -> str:
        nonlocal next_id
        next_id += 1
        req_id = next_id
        future: asyncio.Future[str] = loop.create_future()
        pending[req_id] = future
        try:
            _send_call(req_id, name, args)
            return await future
        finally:
            pending.pop(req_id, None)

    _send({"type": "ready"})
    try:
        text = await run_script(source, catalog, request_call)
        _send({"type": "result", "ok": True, "text": text})
    except BaseException as exc:  # noqa: BLE001 - 脚本错误经协议回给父进程
        _send(
            {
                "type": "result",
                "ok": False,
                "error": _format_script_error(exc, timeout),
            }
        )


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    line = sys.stdin.readline()
    if not line:
        return 1
    try:
        config = json.loads(line)
    except (TypeError, ValueError):
        return 1
    source = str(config.get("source") or "")
    catalog = config.get("catalog") or {}
    timeout = float(config.get("timeout") or 0)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_serve(source, catalog, timeout))
    finally:
        try:
            loop.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())