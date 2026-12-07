"""壳子整改 阶段0 验收测试

0.1 plugin_id 白名单(paths/plugin_manager/share_manager)
0.2 崩溃日志(app_logging)
0.3 依赖缓存刷新公开化(dependency_manager)
0.4 Database.execute 安全返回
0.5 discover 与 DB 对账(幽灵记录清理)
"""

import json
import os
import sys
import zipfile

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


# ── 0.1 ID 白名单 ─────────────────────────────────────────

class TestPluginIdValidation:
    @pytest.mark.parametrize("pid", [
        "excel_data_processor_v2", "a", "x1_2", "a" * 64,
    ])
    def test_valid(self, pid):
        from src.core.paths import is_valid_plugin_id
        assert is_valid_plugin_id(pid)

    @pytest.mark.parametrize("pid", [
        "", "../evil", "..\\evil", "ABC", "Upper", "with space",
        "带中文", "a" * 65, "semi;colon", "pipe|x", None, 123,
    ])
    def test_invalid(self, pid):
        from src.core.paths import is_valid_plugin_id
        assert not is_valid_plugin_id(pid)

    def test_db_path_rejects_traversal(self):
        from src.core.paths import get_plugin_db_path
        with pytest.raises(ValueError):
            get_plugin_db_path("../../data/treas")
        with pytest.raises(ValueError):
            get_plugin_db_path("ok", shared_group="../evil")

    def test_scan_skips_invalid_id(self, tmp_path, monkeypatch):
        """目录扫描遇到非法 id 的 plugin.json:跳过且不注册"""
        from src.core.plugin_manager import PluginManager
        bad_dir = tmp_path / ".." / "evil"      # 名字本身就非法的展示
        plugin_dir = tmp_path / "p1"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"id": "../evil", "name": "x", "entry": "widget.py",
                        "entry_class": "W"}), encoding="utf-8")
        pm = PluginManager.__new__(PluginManager)
        pm._plugins, pm._instances, pm._metas = {}, {}, {}
        pm._db = None
        pm._dm = None
        pm._load_errors = {}
        # 不连真实 DB 的最小扫描(mock ensure_registered)
        monkeypatch.setattr(pm, "ensure_registered", lambda *a, **k: None)
        pm._scan_plugin_dir(str(tmp_path))
        assert "../evil" not in pm._plugins
        assert not bad_dir.exists()

    def test_import_rejects_traversal_zip(self, tmp_path):
        """导入 zip 的 id 含路径穿越:导入被拒,不产生任何目录"""
        from src.core.share_manager import ShareManager
        zip_path = tmp_path / "evil.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("plugin.json", json.dumps(
                {"id": "../evil", "name": "x", "entry": "widget.py",
                 "entry_class": "W"}))
        sm = ShareManager.__new__(ShareManager)
        sm.pm = None
        sm.export_dir = str(tmp_path)
        sm.plugins_dir = str(tmp_path / "plugins")
        with pytest.raises(ValueError, match="不合法"):
            sm.import_plugin(str(zip_path))
        assert not (tmp_path / "evil").exists()
        assert not (tmp_path / "..").joinpath("evil").exists()


# ── 0.2 崩溃日志 ─────────────────────────────────────────

class TestCrashLogging:
    def test_install_and_capture(self, tmp_path, monkeypatch):
        from src.core import app_logging
        monkeypatch.setattr(app_logging, "get_log_dir", lambda: str(tmp_path))
        app_logging._installed = False
        app_logging.install()
        assert app_logging.is_installed()

        # 触发 excepthook(模拟未捕获异常)
        try:
            raise RuntimeError("阶段0验收-模拟崩溃")
        except RuntimeError:
            app_logging._excepthook(*sys.exc_info())

        log = (tmp_path / "treas.log").read_text(encoding="utf-8")
        assert "RuntimeError" in log
        assert "阶段0验收-模拟崩溃" in log
        assert "test_shell_phase0" in log          # 堆栈含本文件

    def test_write_log_never_raises(self, tmp_path, monkeypatch):
        from src.core import app_logging
        # 目录不可写也不抛异常
        monkeypatch.setattr(app_logging, "get_log_dir",
                            lambda: "/nonexistent/__/no")
        app_logging.write_log("should not raise")
        app_logging._installed = False
        app_logging.install()                       # 回退路径也不抛


# ── 0.3 依赖缓存刷新 ──────────────────────────────────────

class TestDependencyRefresh:
    def test_refresh_is_public_and_populates(self):
        from src.core.dependency_manager import DependencyManager
        from src.core.paths import get_plugins_site_packages_dir
        from pathlib import Path
        (Path(get_plugins_site_packages_dir()) / "openpyxl-3.1.5.dist-info").mkdir()
        dm = DependencyManager()
        assert hasattr(dm, "refresh_installed_packages")
        dm.refresh_installed_packages()
        row = dm.db.query_one(
            "SELECT version FROM installed_packages WHERE package_name='openpyxl'")
        assert row is not None, "测试依赖应被扫描到缓存中"


# ── 0.4 execute 安全返回 ──────────────────────────────────

class TestExecuteResult:
    def test_execute_returns_safe_result(self):
        from src.core.database import Database
        db = Database()
        db.execute("CREATE TABLE IF NOT EXISTS _phase0_test (id INTEGER PRIMARY KEY, v TEXT)")
        try:
            r = db.execute("INSERT INTO _phase0_test (v) VALUES (?)", ("x",))
            # 关闭连接后仍可安全访问(此前返回的是已关连接的 cursor)
            assert r.lastrowid is not None
            assert r.rowcount == 1
            rows = db.query("SELECT v FROM _phase0_test WHERE id = ?", (r.lastrowid,))
            assert rows[0]["v"] == "x"
        finally:
            db.execute("DROP TABLE IF EXISTS _phase0_test")


# ── 0.5 幽灵记录对账 ──────────────────────────────────────

class TestReconcile:
    def test_discover_cleans_ghost_records(self):
        from src.core.plugin_manager import PluginManager
        pm = PluginManager()
        db = pm.db
        # 造幽灵
        db.execute("INSERT OR REPLACE INTO plugin_registry (plugin_id) VALUES ('ghost_p0_test')")
        db.execute("INSERT OR REPLACE INTO plugin_dependencies "
                   "(plugin_id, package_name, version_spec) VALUES ('ghost_p0_test', 'requests', '>=2.28')")
        assert db.query_one("SELECT id FROM plugin_registry WHERE plugin_id='ghost_p0_test'")

        pm.discover_plugins()      # 末尾自动对账

        assert not db.query_one("SELECT id FROM plugin_registry WHERE plugin_id='ghost_p0_test'")
        assert not db.query_one(
            "SELECT id FROM plugin_dependencies WHERE plugin_id='ghost_p0_test'")

    def test_real_plugin_records_survive(self):
        from pathlib import Path
        from src.core.paths import get_plugins_dir
        from src.core.plugin_manager import PluginManager
        folder = Path(get_plugins_dir()) / "test_registered"
        folder.mkdir()
        (folder / "plugin.json").write_text(json.dumps({"id": "test_registered"}))
        pm = PluginManager()
        pm.discover_plugins()
        pm.discover_plugins()
        assert db_has(pm, "test_registered")


def db_has(pm, pid):
    return bool(pm.db.query_one(
        "SELECT id FROM plugin_registry WHERE plugin_id = ?", (pid,)))
