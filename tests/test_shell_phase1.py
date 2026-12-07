"""壳子整改 阶段1 验收测试

1.1 导入 zip 全面校验(条目数/总量/路径穿越/绝对路径/清单 schema/内置冲突)
1.2 依赖安装防污染(宿主保护/格式校验防参数注入/--upgrade/包名映射)
1.3 Windows 可写目录回退(paths,以可测的辅助函数形态)
1.4 单实例锁(互斥/死锁接管/释放重取)
"""

import json
import os
import sys
import zipfile

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


def make_zip(path, files: dict):
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return str(path)


GOOD_META = {"id": "phase1_demo", "name": "演示", "entry": "widget.py",
             "entry_class": "W"}


def make_sm(tmp_path):
    """不连 UI 的 ShareManager 测试实例(自定义 plugins 目录)"""
    from src.core.share_manager import ShareManager
    sm = ShareManager.__new__(ShareManager)
    sm.pm = None
    sm.export_dir = str(tmp_path)
    sm.plugins_dir = str(tmp_path / "plugins")
    os.makedirs(sm.plugins_dir, exist_ok=True)
    # is_builtin 委托:内置名单用真实 PluginManager 的静态判定
    from src.core.plugin_manager import PluginManager
    class _StubDB:
        def execute(self, *a, **k):
            return None
    sm.pm = type("P", (), {
        "is_builtin": staticmethod(PluginManager.is_builtin),
        "db": _StubDB(),
        "discover_plugins": lambda self: None,
    })()
    return sm


# ── 1.1 zip 校验 ──────────────────────────────────────────

class TestZipValidation:
    def _zip_ok(self, tmp_path, files=None):
        files = files if files is not None else {
            "plugin.json": json.dumps(GOOD_META),
            "widget.py": "class W: pass",
        }
        return make_zip(tmp_path / "p.zip", files)

    def test_valid_zip_passes(self, tmp_path):
        sm = make_sm(tmp_path)
        pid = sm.import_plugin(self._zip_ok(tmp_path))
        assert pid == "phase1_demo"
        assert os.path.isfile(os.path.join(sm.plugins_dir, pid, "plugin.json"))

    def test_entry_count_limit(self, tmp_path):
        sm = make_sm(tmp_path)
        sm.MAX_ZIP_ENTRIES = 3
        files = {"plugin.json": json.dumps(GOOD_META), "widget.py": "x"}
        files.update({f"f{i}.txt": "x" for i in range(5)})
        with pytest.raises(ValueError, match="条目数"):
            sm.import_plugin(make_zip(tmp_path / "p.zip", files))

    def test_total_size_limit(self, tmp_path):
        sm = make_sm(tmp_path)
        sm.MAX_ZIP_TOTAL_SIZE = 100
        files = {"plugin.json": json.dumps(GOOD_META), "widget.py": "x",
                 "big.bin": "A" * 1000}
        with pytest.raises(ValueError, match="解压总量"):
            sm.import_plugin(make_zip(tmp_path / "p.zip", files))

    def test_zip_slip_member_rejected(self, tmp_path):
        """成员路径含 ..:解压前拒绝,不落盘"""
        sm = make_sm(tmp_path)
        victim = tmp_path / "victim.txt"
        files = {"plugin.json": json.dumps(GOOD_META), "widget.py": "x",
                 "../evil.txt": "pwned"}
        with pytest.raises(ValueError, match="越界|绝对路径"):
            sm.import_plugin(make_zip(tmp_path / "p.zip", files))
        assert not victim.exists()

    def test_absolute_path_member_rejected(self, tmp_path):
        sm = make_sm(tmp_path)
        files = {"plugin.json": json.dumps(GOOD_META), "widget.py": "x",
                 "/etc/evil.txt": "x"}
        with pytest.raises(ValueError, match="绝对路径"):
            sm.import_plugin(make_zip(tmp_path / "p.zip", files))

    def test_missing_manifest(self, tmp_path):
        sm = make_sm(tmp_path)
        with pytest.raises(ValueError, match="plugin.json"):
            sm.import_plugin(make_zip(tmp_path / "p.zip", {"widget.py": "x"}))

    def test_missing_entry_file(self, tmp_path):
        sm = make_sm(tmp_path)
        with pytest.raises(ValueError, match="入口文件不存在"):
            sm.import_plugin(make_zip(tmp_path / "p.zip",
                                      {"plugin.json": json.dumps(GOOD_META)}))

    def test_entry_escape_rejected(self, tmp_path):
        sm = make_sm(tmp_path)
        meta = dict(GOOD_META, entry="../outside.py")
        with pytest.raises(ValueError, match="越界"):
            sm.import_plugin(make_zip(tmp_path / "p.zip",
                                      {"plugin.json": json.dumps(meta),
                                       "../outside.py": "x"}))

    def test_builtin_id_conflict(self, tmp_path):
        sm = make_sm(tmp_path)
        meta = dict(GOOD_META, id="calculator")
        with pytest.raises(ValueError, match="内置插件冲突"):
            sm.import_plugin(make_zip(tmp_path / "p.zip",
                                      {"plugin.json": json.dumps(meta),
                                       "widget.py": "x"}))

    def test_bad_manifest_field_type(self, tmp_path):
        sm = make_sm(tmp_path)
        meta = dict(GOOD_META, name=123)
        with pytest.raises(ValueError, match="name"):
            sm.import_plugin(make_zip(tmp_path / "p.zip",
                                      {"plugin.json": json.dumps(meta),
                                       "widget.py": "x"}))


# ── 1.2 依赖防污染 ────────────────────────────────────────

class TestDependencyHardening:
    def test_valid_deps_pass(self):
        from src.core.dependency_manager import validate_dependency_string
        for dep in ("requests>=2.28", "openpyxl>=3.1", "beautifulsoup4",
                    "cryptography>=41,<45", "some_pkg[extra1,extra2]>=1.0"):
            ok, reason = validate_dependency_string(dep)
            assert ok, f"{dep}: {reason}"

    @pytest.mark.parametrize("dep", [
        "PyQt5", "pyqt5-sip", "PyQt-Fluent-Widgets", "PYQT-FLUENT-WIDGETS[full]",
        "packaging==0.1", "numpy", "darkdetect", "scipy>=1.0",
    ])
    def test_protected_packages_rejected(self, dep):
        from src.core.dependency_manager import validate_dependency_string
        ok, reason = validate_dependency_string(dep)
        assert not ok and "宿主关键包" in reason

    @pytest.mark.parametrize("dep", [
        "--find-links=http://evil",       # 参数注入
        "-r requirements.txt",
        "x; rm -rf /",                    # 环境标记注入
        "", "  ", "a b c", "name with space",
        "$(cmd)",
    ])
    def test_malformed_strings_rejected(self, dep):
        from src.core.dependency_manager import validate_dependency_string
        ok, _ = validate_dependency_string(dep)
        assert not ok

    def test_install_rejects_protected_without_pip(self, tmp_path, monkeypatch):
        """宿主关键包:安装入口整体拒绝,pip 根本不被调用"""
        from src.core.dependency_manager import DependencyManager
        dm = DependencyManager.__new__(DependencyManager)
        dm._site_packages_added = True
        called = []
        monkeypatch.setattr(dm, "_install_via_subprocess",
                            lambda p, s: called.append(p) or (True, ""))
        ok, msg = dm.install_dependencies(["PyQt5<5.15"])
        assert not ok and "宿主关键包" in msg
        assert called == []                # pip 未被调用

    def test_pip_cmd_includes_upgrade(self):
        from src.core.dependency_manager import DependencyManager
        import inspect
        src = inspect.getsource(DependencyManager._install_via_subprocess)
        assert '"--upgrade"' in src
        src2 = inspect.getsource(DependencyManager._install_via_pip_internal)
        assert '"--upgrade"' in src2

    def test_save_dependencies_skips_invalid(self, tmp_path):
        from src.core.dependency_manager import DependencyManager
        dm = DependencyManager()
        dm.save_dependencies("phase1_demo", ["requests>=2.28", "PyQt5", "--evil"])
        deps = dm.get_plugin_dependencies("phase1_demo")
        assert [d[0] for d in deps] == ["requests"]
        dm.clear_plugin_dependencies("phase1_demo")

    def test_package_module_map(self):
        from src.core.dependency_manager import _PACKAGE_MODULE_MAP
        assert _PACKAGE_MODULE_MAP["beautifulsoup4"] == "bs4"
        assert _PACKAGE_MODULE_MAP["python-dateutil"] == "dateutil"


# ── 1.4 单实例锁 ──────────────────────────────────────────

class TestSingleInstance:
    def test_mutual_exclusion_and_release(self, tmp_path, monkeypatch):
        from src.core import single_instance as si
        monkeypatch.setattr(si, "get_data_dir", lambda: str(tmp_path))
        si._lock_fd = None
        si._lock_path = None

        ok1, other = si.try_acquire_lock()
        assert ok1 and other is None
        assert si.is_locked_by_us()

        # 文件级互斥:直接再试同一锁文件(绕过进程内幂等)
        fd2, pid = si._attempt_file_lock(str(tmp_path / si.LOCK_NAME))
        assert fd2 is None and pid == os.getpid()

        si.release_lock()                      # 释放后可重取
        ok3, _ = si.try_acquire_lock()
        assert ok3
        si.release_lock()

    def test_stale_lock_taken_over(self, tmp_path, monkeypatch):
        """持有者已死(不存在的大 PID):自动清锁接管"""
        from src.core import single_instance as si
        monkeypatch.setattr(si, "get_data_dir", lambda: str(tmp_path))
        si._lock_fd = None
        si._lock_path = None
        lock = tmp_path / si.LOCK_NAME
        lock.write_text("999999999")          # 几乎不可能存活的 PID
        ok, other = si.try_acquire_lock()
        assert ok and other is None
        si.release_lock()
