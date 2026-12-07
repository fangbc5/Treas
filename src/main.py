"""Treas 淼淼百宝箱 - 应用入口"""

import sys
import os

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

# PyInstaller 打包后 darkdetect 版本检测修复
# 必须在 qfluentwidgets 导入之前设置
if getattr(sys, 'frozen', False) and sys.platform == 'darwin':
    os.environ['SYSTEM_VERSION_COMPAT'] = '0'

from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QFont, QIcon
from PyQt5.QtCore import Qt

from qfluentwidgets import setTheme, Theme, setThemeColor

from src.core.plugin_manager import PluginManager
from src.core.category_manager import CategoryManager
from src.views.main_window import MainWindow


def main():
    # 崩溃日志:必须在 QApplication 之前安装
    # (槽函数未捕获异常此前会走 qFatal 静默退出,打包版无任何线索)
    from src.core.app_logging import install as install_crash_logging
    install_crash_logging()

    # 单实例锁:防多开共享 SQLite 写冲突
    from src.core.single_instance import try_acquire_lock
    got_lock, other_pid = try_acquire_lock()
    if not got_lock:
        from PyQt5.QtWidgets import QApplication as _QApp, QMessageBox as _MB
        _app = _QApp(sys.argv)
        _MB.information(
            None, "Treas 已在运行",
            f"淼淼百宝箱已在运行中(进程 {other_pid or '未知'})。\n"
            "请勿同时开启多个实例,否则本地数据库可能损坏。")
        sys.exit(0)

    # Windows 任务栏图标：必须在 QApplication 创建之前设置 AppUserModelID
    if sys.platform == 'win32':
        import ctypes
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('com.treas.app')
        except Exception:
            pass

    # 高 DPI 支持
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)

    app = QApplication(sys.argv)

    # 设置默认字体
    font = QFont("Microsoft YaHei", 13)
    font.setStyleHint(QFont.SansSerif)
    app.setFont(font)

    # 设置 Fluent 主题
    setTheme(Theme.LIGHT)
    setThemeColor("#4a90d9")

    # 确保应用数据目录存在（首次运行时创建）
    from src.core.paths import ensure_app_dirs
    ensure_app_dirs()

    # 依赖缓存对齐(阶段 0.3):把 .site-packages 纳入搜索路径并重建缓存。
    # 否则手动拷入的依赖包在卡片上永远显示"缺失"且禁用打开
    # (.site-packages 此前只在 load_plugin 时才进 sys.path)。
    try:
        from src.core.dependency_manager import DependencyManager
        dm = DependencyManager()
        dm.ensure_site_packages_in_path()
        dm.refresh_installed_packages()
    except Exception as e:
        from src.core.app_logging import write_log
        write_log(f"启动刷新依赖缓存失败(忽略,继续启动): {e}")

    # 初始化默认分类
    cm = CategoryManager()
    cm.ensure_default_categories()

    # 发现并加载插件
    pm = PluginManager()
    pm.discover_plugins()

    # 设置应用图标（Windows 使用 ICO 含多尺寸，其他平台使用 PNG）
    if sys.platform == 'win32':
        icon_name = 'icon.ico'
    else:
        icon_name = 'icon_1024.png'
    if getattr(sys, 'frozen', False):
        icon_path = os.path.join(sys._MEIPASS, 'resources', icon_name)
    else:
        icon_path = os.path.join(project_root, 'resources', icon_name)
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    # 创建主窗口
    window = MainWindow()
    window.show()

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()