"""插件生命周期、共享数据、版本约束、进程锁和安装任务的回归测试。"""
import json
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.specifiers import SpecifierSet

from src.core import paths
from src.core.dependency_manager import DependencyManager
from src.core.plugin_base import PluginBase
from src.core.plugin_manager import PluginManager
from src.core.share_manager import ShareManager


def write_plugin(pid, **meta):
    folder = Path(paths.get_plugins_dir()) / pid
    folder.mkdir(exist_ok=True)
    (folder / 'plugin.json').write_text(json.dumps({'id': pid, **meta}), encoding='utf-8')
    (folder / 'widget.py').write_text(
        'from src.core.plugin_base import PluginBase\n'
        f'class PluginWidget(PluginBase):\n    plugin_id = {pid!r}\n')
    return folder


def test_shared_database_cannot_be_deleted_with_other_users():
    for pid in ('shared_a', 'shared_b'):
        write_plugin(pid, database={'shared_group': 'finance'})
    pm = PluginManager()
    pm.discover_plugins()
    db = Path(paths.get_plugin_db_path('shared_a', 'finance'))
    db.write_bytes(b'other plugin data')
    assert pm.get_plugin_db_info('shared_a')['shared_with'] == ['shared_b']
    with pytest.raises(ValueError, match='其他插件'):
        pm.delete_plugin('shared_a', keep_data=False)
    assert db.read_bytes() == b'other plugin data'
    assert 'shared_a' in pm._plugins
    assert pm.delete_plugin('shared_a', keep_data=True)
    assert db.exists()
    assert pm.delete_plugin('shared_b', keep_data=False)
    assert not db.exists()


def test_independent_database_is_deleted():
    write_plugin('independent', database={'version': 1})
    pm = PluginManager()
    pm.discover_plugins()
    db = Path(paths.get_plugin_db_path('independent'))
    db.write_bytes(b'data')
    assert pm.delete_plugin('independent', keep_data=False)
    assert not db.exists()


def make_package(tmp_path, version, dependencies):
    archive = tmp_path / f'plugin{version}.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr('plugin.json', json.dumps({
            'id': 'updated', 'name': f'Version {version}',
            'version': str(version), 'dependencies': dependencies,
        }))
        zf.writestr('widget.py', 'from src.core.plugin_base import PluginBase\n'
                    'class PluginWidget(PluginBase):\n'
                    f'    plugin_id = "updated"\n    code_version = {version}\n')
    return str(archive)


def test_reimport_refreshes_instance_manifest_dependencies_and_window(tmp_path, qapp):
    sm = ShareManager()
    pm = sm.pm
    sm.import_plugin(make_package(tmp_path, 1, ['requests>=2']))
    pm.set_plugin_category('updated', None)
    old = pm.get_plugin('updated')
    window = pm.open_plugin_window('updated')
    sm.import_plugin(make_package(tmp_path, 2, ['requests>=3']))
    assert not window.isVisible()
    assert 'updated' not in pm._windows
    new = pm.get_plugin('updated')
    assert new is not old
    assert new.code_version == 2  # 同长度源码快速替换也不能复用旧 pyc。
    assert pm.get_plugin_meta('updated')['version'] == '2'
    assert pm.dm.get_plugin_dependencies('updated') == [('requests', '>=3')]
    assert pm.get_plugin_category_name('updated') is None
    sm.import_plugin(make_package(tmp_path, 3, []))
    assert pm.dm.get_plugin_dependencies('updated') == []


def test_reimport_copy_failure_preserves_old_plugin(tmp_path, qapp, monkeypatch):
    import src.core.share_manager as sharing
    sm = ShareManager()
    sm.import_plugin(make_package(tmp_path, 1, []))
    old = sm.pm.get_plugin('updated')
    monkeypatch.setattr(sharing.shutil, 'copytree', lambda *a, **k: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError, match='disk full'):
        sm.import_plugin(make_package(tmp_path, 2, []))
    assert sm.pm.get_plugin('updated') is old
    assert json.loads((Path(sm.plugins_dir) / 'updated/plugin.json').read_text())['version'] == '1'


class MigrationPlugin(PluginBase):
    plugin_id = 'migration'

    def __init__(self):
        super().__init__()
        self.upgrades = []
        self.fail = False

    def on_db_upgrade(self, old, new):
        self.upgrades.append((old, new))
        if self.fail:
            raise RuntimeError('migration failed')
        db = self.get_db()
        try:
            db.execute('ALTER TABLE entries ADD COLUMN note TEXT')
            db.commit()
        finally:
            db.close()


def db_version(plugin):
    db = plugin.get_db()
    try:
        return db.execute("SELECT value FROM _plugin_db_meta WHERE key='db_version'").fetchone()[0]
    finally:
        db.close()


def test_migration_runs_once_and_initial_sql_is_not_repeated(tmp_path, qapp, monkeypatch):
    (tmp_path / 'init.sql').write_text('CREATE TABLE entries (value TEXT); INSERT INTO entries VALUES ("keep");')
    plugin = MigrationPlugin()
    monkeypatch.setattr(plugin, '_get_plugin_dir', lambda: str(tmp_path))
    plugin._db_config = {'version': 1, 'init_sql': 'init.sql'}
    plugin.init_database()
    plugin.init_database()  # 非幂等初始化 SQL 不能再次执行。
    plugin._db_config['version'] = 2
    plugin.init_database()
    plugin.init_database()
    assert plugin.upgrades == [(1, 2)]
    assert db_version(plugin) == '2'
    db = plugin.get_db()
    try:
        assert tuple(db.execute('SELECT value, note FROM entries').fetchone()) == ('keep', None)
    finally:
        db.close()
    plugin._db_config['version'] = 1
    with pytest.raises(RuntimeError, match='不能降级'):
        plugin.init_database()
    assert db_version(plugin) == '2'


def test_failed_migration_keeps_version_and_can_retry(tmp_path, qapp, monkeypatch):
    (tmp_path / 'init.sql').write_text('CREATE TABLE entries (value TEXT);')
    plugin = MigrationPlugin()
    monkeypatch.setattr(plugin, '_get_plugin_dir', lambda: str(tmp_path))
    plugin._db_config = {'version': 1, 'init_sql': 'init.sql'}
    plugin.init_database()
    plugin._db_config['version'] = 2
    plugin.fail = True
    with pytest.raises(RuntimeError, match='migration failed'):
        plugin.init_database()
    assert db_version(plugin) == '1'
    plugin.fail = False
    plugin.init_database()
    assert db_version(plugin) == '2'


def test_failed_database_initialization_is_a_load_failure(qapp):
    write_plugin('broken_db', database={'version': 1, 'init_sql': 'missing.sql'})
    pm = PluginManager()
    pm.discover_plugins()
    assert pm.get_plugin('broken_db') is None
    assert 'missing.sql' in pm.get_last_load_error('broken_db')
    assert not pm._plugins['broken_db']['loaded']


def test_reopening_plugin_reuses_window_and_preserves_widget(qapp):
    write_plugin('window_demo')
    pm = PluginManager()
    pm.discover_plugins()
    first = pm.open_plugin_window('window_demo')
    plugin = pm.get_plugin('window_demo')
    parent = plugin.parent()
    assert pm.open_plugin_window('window_demo') is first
    assert plugin.parent() is parent
    first.close()
    assert not plugin.is_active
    assert plugin.parent() is parent
    assert pm.open_plugin_window('window_demo') is first
    assert plugin.is_active
    pm.unload_plugin('window_demo')
    assert not first.isVisible()
    assert 'window_demo' not in pm._windows


@pytest.mark.parametrize('specs, expected', [
    ([], True), (['', '>=1'], True),
    (['>=2.31', '<2.30'], False), (['==1', '==2'], False),
    (['>=1', '<1'], False), (['>=1', '<=1'], True),
    (['==1.*', '>=2'], False), (['~=1.4.5', '>=1.5'], False),
    (['~=1.4.5', '<1.4.9'], True), (['>=1', '<2', '!=1.*'], False),
    (['>=1', '<2', '!=1.0'], True), (['>1', '<1.0.0.1'], True),
    (['>1.0', '<1.0.post2'], False),
    (['>=1.0rc1', '<=1.0rc2'], True),
    (['>1.0.dev1', '<1.0.dev3'], True),
    (['>1.0.post1', '<1.0.post3'], True),
    (['>=2!1', '<2!2'], True), (['>=2!1', '<1!9'], False),
    (['==1.0', '==1.0+local'], True), (['==1.0', '!=1.0'], False),
])
def test_dependency_constraint_intersection(specs, expected):
    assert DependencyManager()._specs_compatible([SpecifierSet(s) for s in specs]) is expected


def test_conflicts_are_reported_for_plugins_with_same_package():
    dm = DependencyManager()
    dm.save_dependencies('plugin_a', ['requests>=2.31'])
    dm.save_dependencies('plugin_b', ['requests<2.30'])
    assert dm.get_dependency_summary('plugin_a')['status'] == 'conflict'
    assert dm.get_conflicts('plugin_b')[0]['package'] == 'requests'


@pytest.mark.parametrize('actual, spec, expected', [
    ('1.0', '>=2', False), ('2.5', '>=2,<3', True), ('bad version', '>=2', False),
])
def test_environment_distribution_version_is_checked(monkeypatch, actual, spec, expected):
    from src.core import dependency_manager as module
    monkeypatch.setattr(module.metadata, 'version', lambda name: actual)
    assert DependencyManager()._is_package_installed('example', spec) is expected


def test_import_fallback_does_not_ignore_version(monkeypatch):
    from src.core import dependency_manager as module
    def missing(name):
        raise module.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(module.metadata, 'version', missing)
    monkeypatch.setattr(module.importlib, 'import_module', lambda name: SimpleNamespace(__version__='1.0'))
    dm = DependencyManager()
    assert not dm._is_package_installed('example', '>=2')
    monkeypatch.setattr(module.importlib, 'import_module', lambda name: SimpleNamespace())
    assert not dm._is_package_installed('example', '>=2')
    assert dm._is_package_installed('example')


def test_cached_version_and_extras_are_checked():
    dm = DependencyManager()
    dm.db.execute("INSERT INTO installed_packages (package_name, version) VALUES ('example', '1.0')")
    assert not dm._is_package_installed('example[extra]', '>=2')
    assert dm._is_package_installed('example[extra]', '<2')


def test_lock_excludes_competitor_before_pid_write(tmp_path, monkeypatch):
    from src.core import single_instance as lock
    path = str(tmp_path / 'race.lock')
    write = lock.os.write
    competitors = []
    def interleaved_write(fd, data):
        monkeypatch.setattr(lock.os, 'write', write)
        competitors.append(lock._attempt_file_lock(path))
        return write(fd, data)
    monkeypatch.setattr(lock.os, 'write', interleaved_write)
    fd, _ = lock._attempt_file_lock(path)
    try:
        assert competitors == [(None, None)]
    finally:
        os.close(fd)
        for competitor_fd, _ in competitors:
            if competitor_fd is not None:
                os.close(competitor_fd)


def test_process_lock_survives_stale_pid_and_is_released_after_crash(tmp_path):
    from src.core import single_instance as lock
    path = str(tmp_path / 'process.lock')
    Path(path).write_text('999999999')
    code = '''import sys
from src.core.single_instance import _attempt_file_lock
fd, _ = _attempt_file_lock(sys.argv[1])
print('locked' if fd is not None else 'blocked', flush=True)
sys.stdin.read()
'''
    child = subprocess.Popen([sys.executable, '-c', code, path], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'locked'
        assert lock._attempt_file_lock(path) == (None, child.pid)
        child.kill()
        child.wait(timeout=10)
        fd, _ = lock._attempt_file_lock(path)
        assert fd is not None
        os.close(fd)
        assert Path(path).exists()  # 不 unlink，避免其他进程锁住不同 inode。
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)


def test_dependency_installs_are_serial_and_callbacks_use_own_task(qapp, monkeypatch):
    from PyQt5.QtCore import QEventLoop, QTimer
    from PyQt5.QtGui import QCloseEvent
    from src.views import main_window as ui
    dm = DependencyManager()
    dm.save_dependencies('first', ['review-package-a>=1'])
    dm.save_dependencies('second', ['review-package-b>=1'])
    monkeypatch.setattr(dm, '_is_package_installed', lambda *a: False)
    monkeypatch.setattr(ui, 'MessageBox', lambda *a: SimpleNamespace(exec=lambda: True))
    entered = threading.Event()
    release = threading.Event()
    calls = []
    def install(packages):
        calls.append(packages)
        entered.set()
        if not release.wait(5):
            return False, 'test timeout'
        return True, packages[0]
    monkeypatch.setattr(dm, 'install_dependencies', install)
    # macOS 原生无边框窗口无法在 offscreen 后端创建；保留真实 Qt
    # 父子关系、QThread、事件循环和生产安装方法，仅替换原生外壳。
    from PyQt5.QtWidgets import QWidget
    class InstallHarness(QWidget):
        _install_plugin_dependencies = ui.MainWindow._install_plugin_dependencies
        _on_deps_installed = ui.MainWindow._on_deps_installed
        def __init__(self):
            super().__init__()
            self._install_thread = None
            self._state_tooltip = None
        def refresh_all(self):
            pass
    window = InstallHarness()
    results = []
    original = window._on_deps_installed
    def completed(pid, task):
        results.append((pid, task.message))
        original(pid, task)
    monkeypatch.setattr(window, '_on_deps_installed', completed)
    monkeypatch.setattr(window, 'refresh_all', lambda: None)
    try:
        window._install_plugin_dependencies('first')
        first = window._install_thread
        assert entered.wait(5)
        window._install_plugin_dependencies('second')
        assert window._install_thread is first
        assert len(calls) == 1
        close = QCloseEvent()
        ui.MainWindow.closeEvent(window, close)
        assert not close.isAccepted()
        loop = QEventLoop()
        first.finished.connect(loop.quit)
        QTimer.singleShot(5000, loop.quit)
        release.set()
        loop.exec_()
        assert results == [('first', 'review-package-a>=1')]
        assert window._install_thread is None
        window._install_plugin_dependencies('second')
        second = window._install_thread
        loop = QEventLoop()
        second.finished.connect(loop.quit)
        QTimer.singleShot(5000, loop.quit)
        loop.exec_()
        assert results[-1] == ('second', 'review-package-b>=1')
        assert window._install_thread is None
    finally:
        release.set()
        if window._install_thread is not None:
            window._install_thread.wait(6000)
            qapp.processEvents()
        window.close()
        window.deleteLater()
