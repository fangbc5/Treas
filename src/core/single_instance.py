"""单实例锁 - 防止多开共享 SQLite 导致写冲突

实现:数据目录下持久锁文件 + OS 文件锁(flock / msvcrt) + PID 记录。
第二实例启动时检测到活动锁 → 提示并退出;持有者已死(崩溃残留)→
由操作系统自动释放锁，下一实例可接管。

纯标准库实现(不依赖 QtNetwork,PyInstaller 无需额外 hiddenimports)。
"""

import atexit
import os
import sys

from src.core.paths import get_data_dir

LOCK_NAME = "treas.lock"

_lock_fd = None
_lock_path = None


def _read_lock_pid(path: str):
    try:
        with open(path, "r", encoding="ascii") as f:
            if sys.platform == "win32":
                f.seek(1)  # msvcrt 锁住首字节，PID 放在未锁定区域以便其他进程读取。
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _attempt_file_lock(path: str) -> tuple:
    """单次文件级锁尝试(不含进程内幂等判断,供测试直接验证互斥)。

    Returns:
        (fd, None): 获取成功,fd 为锁文件句柄
        (None, pid): 已被占用,pid 为持有者(未知为 None)
    """
    import errno

    # 不删除锁文件：删除会允许其他进程锁住另一个 inode，破坏互斥。
    # 锁的所有权由 OS 管理，崩溃或关闭句柄时自动释放，PID 只用于提示。
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None, _read_lock_pid(path)
        raise
    try:
        os.ftruncate(fd, 0)
        prefix = b" " if sys.platform == "win32" else b""
        os.write(fd, prefix + str(os.getpid()).encode("ascii"))
        return fd, None
    except BaseException:
        os.close(fd)
        raise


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
    _lock_fd = None
    _lock_path = None
