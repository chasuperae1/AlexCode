"""小文件原子写入：同目录临时文件 + ``os.replace``。

直接 ``write_text`` 覆盖时，另一个进程正好读到一半就会拿到截断的 JSON/文本；
统一走这里，读者只会看到旧文件或完整的新文件。替换失败时对 Windows 上
短暂的占用错误做有限重试。
"""

from __future__ import annotations

import errno
import itertools
import os
import time
from pathlib import Path

# 临时文件名要唯一：同进程内两个线程写同一个文件时，共用一个临时名会
# 互相覆盖内容，最后 replace 上去的可能是别人的那份。
_TMP_SEQ = itertools.count()


def _is_transient_write_error(exc: OSError) -> bool:
    """这次写失败是不是“等一下再试就好”的那类。

    Windows 上别的进程（杀毒、编辑器、备份、同步盘）短暂占着目标文件时，
    ``os.replace`` 会抛 ``PermissionError``（WinError 5 / 32）；这类冲突
    通常几十毫秒后就消失，值得重试。权限真的不够、路径不存在这类错误
    重试也没用，直接失败。
    """
    winerror = getattr(exc, "winerror", None)
    if winerror in (5, 32):  # ERROR_ACCESS_DENIED / ERROR_SHARING_VIOLATION
        return True
    return isinstance(exc, PermissionError) or exc.errno in {
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
    }


def atomic_write_text(
    path: Path,
    text: str,
    *,
    retries: int = 3,
    delay: float = 0.05,
    mode: int | None = None,
    newline: str | None = None,
) -> None:
    """原子写入文本；``mode`` 非空时在替换前调整临时文件权限。"""
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{next(_TMP_SEQ)}.tmp"
    )
    failure: OSError | None = None
    for attempt in range(max(1, retries)):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8", newline=newline) as stream:
                stream.write(text)
            if mode is not None:
                try:
                    os.chmod(tmp, mode)
                except OSError:  # Windows 上没有 POSIX 权限位
                    pass
            os.replace(tmp, path)
            return
        except OSError as exc:
            failure = exc
            try:
                tmp.unlink()
            except OSError:
                pass
            if attempt + 1 >= max(1, retries) or not _is_transient_write_error(
                exc
            ):
                break
            time.sleep(delay * (attempt + 1))
    if failure is None:  # 理论上到不了：循环只有抛错才会走到这里
        raise OSError(f"could not write {path}")
    raise failure
