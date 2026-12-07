"""壳层测试隔离：真实数据、插件目录及进程级单例均不在用例间共享。"""
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def isolated_shell(tmp_path, monkeypatch):
    from src.core import paths, app_logging, single_instance
    from src.core.database import Database
    from src.core.dependency_manager import DependencyManager
    from src.core.plugin_manager import PluginManager

    monkeypatch.setattr(paths, 'get_app_root', lambda: str(tmp_path))
    for cls in (Database, DependencyManager, PluginManager):
        monkeypatch.setattr(cls, '_instance', None)
    monkeypatch.setattr(app_logging, '_installed', False)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    single_instance.release_lock()
    yield
    single_instance.release_lock()
    pm = PluginManager._instance
    if pm is not None:
        for pid in list(pm._instances):
            pm.unload_plugin(pid)
        for name, module in list(sys.modules.items()):
            filename = getattr(module, '__file__', None)
            if filename and str(tmp_path) in filename:
                sys.modules.pop(name, None)


@pytest.fixture(scope='session')
def qapp():
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app
