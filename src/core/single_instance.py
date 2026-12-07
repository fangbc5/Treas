"""单实例锁 - 防止多开共享 SQLite 导致写冲突

实现:数据目录下的锁文件(O_CREAT|O_EXCL 原子创建)+ PID 记录。
第二实例启动时检测到活动锁 → 提示并退出;持有者已死(崩溃残留)→
自动清锁接管。

纯标准库实现(不依赖 QtNetwork,PyInstaller 无需额外 hiddenimports)。
"""

import atexit
import os
import sys

from src.core.paths import get_data_dir

LOCK_NAME = "treas.lock"

_lock_fd = None
_lock_path = None


def _pid_alive(pid: int) -> bool:
    """进程是否存活(跨平台;无法判定时保守视为存活)"""
    try:
        if pid <= 0:
            return False
        if sys.platform == "win32":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        os.kill(pid, 0)          # 信号 0 = 仅探测
        return True
    except PermissionError:
        return True              # 进程存在但属他人
    except OSError:
        return False


def _read_lock_pid(path: str):
    try:
        with open(path, "r", encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _attempt_file_lock(path: str) -> tuple:
    """单次文件级锁尝试(不含进程内幂等判断,供测试直接验证互斥)。

    Returns:
        (fd, None): 获取成功,fd 为锁文件句柄
        (None, pid): 已被占用,pid 为持有者(未知为 None)
    """
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            return fd, None
        except FileExistsError:
            pid = _read_lock_pid(path)
            if pid is None or not _pid_alive(pid):
                # 持有者已死或锁文件损坏:清锁重试
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            return None, pid


def try_acquire_lock() -> tuple:
    """尝试获取单实例锁。

    Returns:
        (True, None): 获取成功(或本进程已持有,幂等)
        (False, pid): 已有实例在运行,pid 为其进程号(未知则为 None)
    """
    global _lock_fd, _lock_path
    if _lock_fd is not None:
        return True, None

    os.makedirs(get_data_dir(), exist_ok=True)
    path = os.path.join(get_data_dir(), LOCK_NAME)
    fd, pid = _attempt_file_lock(path)
    if fd is None:
        return False, pid
    _lock_fd, _lock_path = fd, path
    atexit.register(release_lock)
    return True, None


def is_locked_by_us() -> bool:
    """当前进程是否持有锁"""
    return _lock_fd is not None


def release_lock():
    """释放锁(进程退出时由 atexit 调用,幂等)"""
    global _lock_fd, _lock_path
    if _lock_fd is None:
        return
    try:
        os.close(_lock_fd)
    except OSError:
        pass
    if _lock_path:
        try:
            # 只删除自己持有的锁(期间被清后他人重建的情况)
            if _read_lock_pid(_lock_path) == os.getpid():
                os.remove(_lock_path)
        except OSError:
            pass
    _lock_fd = None
    _lock_path = None
