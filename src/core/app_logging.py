"""应用崩溃日志 - excepthook 兜底 + 文件日志

背景(整改阶段 0.2):此前全项目只有零星 print,打包版 console=False 时
stdout 为 None;PyQt5 中槽函数抛出未捕获异常会走 qFatal 直接退出 ——
用户端表现为"闪退、无任何线索"。

本模块:
- 安装 sys.excepthook:未捕获异常写入日志文件(而非静默崩溃),
  同时安装自定义 excepthook 后 PyQt5 不再对槽异常调用 qFatal
- 日志文件按 5MB 滚动截断,目录不可写时回退系统临时目录
- 纯标准库实现,被 main.py 在 QApplication 创建前调用
"""

import os
import sys
import time
import traceback

from src.core.paths import get_log_dir

LOG_FILE_NAME = "treas.log"
MAX_LOG_SIZE = 5 * 1024 * 1024   # 超过则截断重写

_installed = False


def _log_path() -> str:
    return os.path.join(get_log_dir(), LOG_FILE_NAME)


def _rotate_if_needed(path: str):
    """日志超过上限时截断(保留末尾一半,足够排障且实现极简)"""
    try:
        if os.path.exists(path) and os.path.getsize(path) > MAX_LOG_SIZE:
            with open(path, "rb") as f:
                f.seek(-MAX_LOG_SIZE // 2, os.SEEK_END)
                tail = f.read()
            with open(path, "wb") as f:
                f.write(b"[...log truncated...]\n" + tail)
    except OSError:
        pass


def write_log(text: str):
    """追加一段文本到日志文件(永不抛异常)"""
    try:
        path = _log_path()
        _rotate_if_needed(path)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"\n[{stamp}] {text}\n")
    except Exception:
        pass


def _excepthook(exc_type, exc_value, exc_tb):
    text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    # 控制台可见(开发模式)
    try:
        print(text, file=sys.stderr)
    except Exception:
        pass
    write_log(f"未捕获异常:\n{text}")


def install():
    """安装异常钩子(幂等)。必须在 QApplication 创建之前调用。"""
    global _installed
    if _installed:
        return
    sys.excepthook = _excepthook
    _installed = True
    write_log(f"=== Treas 启动 pid={os.getpid()} python={sys.version.split()[0]} ===")


def is_installed() -> bool:
    return _installed
