"""路径管理 - 统一管理应用所有数据目录

开发时：基于项目根目录
打包后（PyInstaller）：
  - 内置资源（src/plugins）→ sys._MEIPASS 临时解压目录
  - 用户数据（data/plugins/exported）→ 可执行文件同级目录
  - macOS .app → Contents/Resources/ 目录
"""

import os
import re
import sys

# 插件 ID 白名单:小写字母/数字/下划线,1~64 位。
# plugin_id 会被拼进文件系统路径(插件目录、DB 文件名、数据目录),
# 必须先过此校验,杜绝 "../" 类路径穿越与任意目录删除。
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def is_valid_plugin_id(plugin_id) -> bool:
    """校验插件 ID 是否合法(可安全拼入路径)"""
    if not isinstance(plugin_id, str):
        return False
    return bool(_PLUGIN_ID_RE.match(plugin_id))


def _is_frozen() -> bool:
    """是否为 PyInstaller 打包环境"""
    return getattr(sys, 'frozen', False)


def _is_macos_app() -> bool:
    """是否为 macOS .app 包"""
    return (_is_frozen()
            and sys.platform == 'darwin'
            and '.app/Contents/MacOS/' in sys.executable)


def get_app_root() -> str:
    """获取应用数据根目录（用户可读写）

    开发时：项目根目录（src 的父目录）
    macOS .app：~/Library/Application Support/Treas/
    Windows/Linux 打包：可执行文件所在目录
    """
    if _is_macos_app():
        # macOS 标准：用户数据放在 Application Support
        return os.path.join(os.path.expanduser('~'), 'Library',
                           'Application Support', 'Treas')
    elif _is_frozen():
        exe_dir = os.path.dirname(sys.executable)
        if os.access(exe_dir, os.W_OK):
            return exe_dir
        # 不可写(如被旧安装器装进 Program Files):
        # 回退 Windows 用户应用数据目录,保证插件目录与 .site-packages
        # 依赖安装目录始终可写
        appdata = os.environ.get('APPDATA')
        if appdata:
            return os.path.join(appdata, 'Treas')
        return exe_dir
    # 开发时：src/core/paths.py → 向上3层到项目根目录
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def get_resource_root() -> str:
    """获取内置资源根目录（只读，随包分发）

    开发时：项目根目录
    打包后：sys._MEIPASS（PyInstaller 临时解压目录）
    """
    if _is_frozen():
        return sys._MEIPASS
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def get_data_dir() -> str:
    """获取数据目录（数据库等）"""
    path = os.path.join(get_app_root(), "data")
    os.makedirs(path, exist_ok=True)
    return path


def get_export_dir() -> str:
    """获取导出目录"""
    path = os.path.join(get_app_root(), "exported")
    os.makedirs(path, exist_ok=True)
    return path


def get_builtin_plugins_dir() -> str:
    """获取内置插件目录（src/plugins，随程序打包）

    打包后从 _MEIPASS 读取（只读资源）
    """
    return os.path.join(get_resource_root(), "src", "plugins")


def get_plugins_dir() -> str:
    """获取用户自定义插件目录"""
    path = os.path.join(get_app_root(), "plugins")
    os.makedirs(path, exist_ok=True)
    return path


def get_plugins_site_packages_dir() -> str:
    """获取插件共享第三方依赖目录"""
    path = os.path.join(get_app_root(), "plugins", ".site-packages")
    os.makedirs(path, exist_ok=True)
    return path


def get_plugin_data_dir() -> str:
    """获取插件专属数据目录（每个插件一个独立数据库文件）"""
    path = os.path.join(get_data_dir(), "plugin_data")
    os.makedirs(path, exist_ok=True)
    return path


def get_plugin_db_path(plugin_id: str, shared_group: str = None) -> str:
    """获取插件数据库文件路径

    Args:
        plugin_id: 插件 ID(必须是合法 ID,见 is_valid_plugin_id)
        shared_group: 共享组名，为 None 时使用独立数据库
    Returns:
        数据库文件路径
    Raises:
        ValueError: plugin_id 不合法(防御路径穿越)
    """
    if shared_group:
        if not is_valid_plugin_id(shared_group):
            raise ValueError(f"非法的共享组名: {shared_group!r}")
        data_dir = get_plugin_data_dir()
        return os.path.join(data_dir, f"group_{shared_group}.db")
    if not is_valid_plugin_id(plugin_id):
        raise ValueError(f"非法的插件 ID: {plugin_id!r}")
    return os.path.join(get_plugin_data_dir(), f"{plugin_id}.db")


def get_log_dir() -> str:
    """获取日志目录(优先应用数据目录,不可写时回退系统临时目录)"""
    import tempfile
    try:
        path = os.path.join(get_app_root(), "logs")
        os.makedirs(path, exist_ok=True)
        if os.access(path, os.W_OK):
            return path
    except OSError:
        pass
    path = os.path.join(tempfile.gettempdir(), "Treas")
    os.makedirs(path, exist_ok=True)
    return path


def get_db_path() -> str:
    """获取数据库文件路径"""
    return os.path.join(get_data_dir(), "treas.db")


def ensure_app_dirs():
    """首次运行时确保所有必要目录存在"""
    get_data_dir()
    get_export_dir()
    get_plugins_dir()
    get_plugins_site_packages_dir()
    get_plugin_data_dir()
