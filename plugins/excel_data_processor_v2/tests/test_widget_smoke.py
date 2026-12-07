"""UI 冒烟测试:offscreen 平台实例化并驱动核心交互

不依赖显示设备(QT_QPA_PLATFORM=offscreen),在 conftest 之后由本文件
在导入 PyQt 前设置环境变量(见模块顶部)。
"""

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("qfluentwidgets")


@pytest.fixture(scope="session")
def qapp():
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def widget(qapp, monkeypatch, tmp_path):
    """实例化插件 UI,数据目录指到临时目录,弹窗类操作全部 mock 掉"""
    from src.core import paths as core_paths

    monkeypatch.setattr(core_paths, "get_plugin_data_dir", lambda: str(tmp_path))

    from widget import ExcelDataProcessorV2Widget
    w = ExcelDataProcessorV2Widget()
    yield w
    w.deleteLater()


class TestWidgetSmoke:
    def test_instantiate(self, widget):
        assert widget.plugin_id == "excel_data_processor_v2"
        assert widget._tabs.count() == 5

    def test_load_template(self, widget, make_xlsx):
        path = make_xlsx("tpl.xlsx", {"S": [["编码", "名称", "金额"], [None, None, None]]})
        # 直接驱动内部状态(等价于文件对话框选中之 path 后)
        widget._template_path = path
        headers = ["编码", "名称", "金额"]
        widget._original_headers = headers
        widget._rebuild_fields(headers)
        assert len(widget._fields) == 3
        assert widget._fields_table.rowCount() == 3
        assert widget._seed_field_combo.count() == 3

    def test_seed_config_roundtrip(self, widget, make_xlsx, clean_source_cache):
        from edp2_models import ExcelSource
        path = make_xlsx("s.xlsx", {"S": [
            ["项目库", "x"],
            ["P1 甲", "1"],
            ["P2 乙", "2"],
            ["P1 甲", "3"],
        ]})
        widget._data_sources = {"A": ExcelSource("A", path, "S")}
        widget._seed_formula_edit.setText('A!项目库 | SPLIT(" ", 0)')
        widget._dedup_check.setChecked(True)

        ext = widget._refresh_seed_info()
        assert ext.error is None
        assert widget._seed_values == ["P1", "P2"]

    def test_preview_golden(self, widget, make_xlsx, clean_source_cache, monkeypatch, tmp_path):
        """端到端:模板 + 数据源 + 种子 + 公式 → 预览(不弹文件对话框)"""
        from PyQt5.QtWidgets import QFileDialog
        from edp2_models import ExcelSource, FieldConfig

        tpl = make_xlsx("tpl.xlsx", {"OUT": [["编码", "名称", "余额"], [None, None, None]]})
        a = make_xlsx("a.xlsx", {"S": [
            ["编码", "名称", "金额"],
            ["P1", "项目一", 100],
            ["P2", "项目二", 200],
        ]})
        c = make_xlsx("c.xlsx", {"S": [
            ["编码", "已付"], ["P1", 30], ["P1", 20], ["P2", 50],
        ]})

        widget._template_path = tpl
        widget._original_headers = ["编码", "名称", "余额"]
        widget._rebuild_fields(["编码", "名称", "余额"])
        widget._data_sources = {"A": ExcelSource("A", a, "S"),
                                "C": ExcelSource("C", c, "S")}
        widget._seed_formula_edit.setText("A!编码")
        widget._fields[1].formula = 'VLOOKUP({编码}, A!编码, "名称")'
        widget._fields[2].formula = 'VLOOKUP({编码}, A!编码, "金额") - SUMIF(C!编码, {编码}, C!已付)'
        widget._refresh_seed_info()
        widget._preview()

        html = widget._result_view.toHtml()
        assert "项目一" in html and "项目二" in html
        assert "50" in html and "150" in html

    def test_save_and_load_config(self, widget, make_xlsx, monkeypatch):
        """配置自包含:保存含数据源绑定,重新应用后数据源恢复"""
        from PyQt5.QtWidgets import QFileDialog, QMessageBox, QDialog
        from edp2_models import ExcelSource, PivotView

        tpl = make_xlsx("tpl.xlsx", {"OUT": [["编码", "名称"], [None, None]]})
        a = make_xlsx("a.xlsx", {"S": [["编码", "名称"], ["P1", "x"]]})

        widget._template_path = tpl
        widget._original_headers = ["编码", "名称"]
        widget._rebuild_fields(["编码", "名称"])
        widget._data_sources = {"A": ExcelSource("A", a, "S")}
        widget._seed_field_combo.setCurrentText("编码")
        widget._seed_formula_edit.setText("A!编码")
        # 通过表格公式编辑框设置(真实用户路径,_sync_fields_from_table 以表格为准)
        widget._fields_table.cellWidget(1, 3).setText('VLOOKUP({编码}, A!编码, "名称")')
        widget._current_config_name = "冒烟配置"

        data = widget._serialize_current()
        import edp2_config as cfg
        cfg.save_config(widget._get_configs_dir(), data)
        widget._save_snapshot()

        # 模拟重开:新实例(数据源为空)加载配置
        from widget import ExcelDataProcessorV2Widget
        w2 = ExcelDataProcessorV2Widget()
        loaded = cfg.load_config(widget._get_configs_dir(), "冒烟配置")
        # 指纹匹配,不弹警告
        assert cfg.check_template_match(loaded, ["编码", "名称"]) is None
        w2._apply_config(loaded)
        assert "A" in w2._data_sources
        assert w2.seed_formula() == "A!编码"
        assert w2._fields[1].formula.startswith("VLOOKUP")
        w2.deleteLater()

    def test_import_v1_config_file(self, widget, tmp_path):
        """导入 v1 格式 JSON:自动迁移 → 落库 → 应用(v1 未存数据源,按设计为空)"""
        import edp2_config as cfg
        v1 = {
            "version": 1, "name": "导入的v1配置", "saved_at": "2025-01-01 00:00:00",
            "fields": [
                {"name": "编码", "formula": "A!编码", "is_seed": True, "enabled": True,
                 "value_type": "text", "precision": 2},
                {"name": "名称", "formula": 'VLOOKUP({编码}, A!A:B, 2, FALSE)',
                 "is_seed": False, "enabled": True, "value_type": "text", "precision": 2},
            ],
        }
        v1_file = tmp_path / "v1_import.json"
        v1_file.write_text(json.dumps(v1, ensure_ascii=False), encoding="utf-8")

        widget._import_config_file(str(v1_file))

        # 已迁移为 v2 并落库
        saved = cfg.list_configs(widget._get_configs_dir())
        assert any(c["name"] == "导入的v1配置" for c in saved)
        # 已应用:种子提升为顶层配置、公式保留、v1 数据源无法恢复(设计如此)
        assert widget._current_config_name == "导入的v1配置"
        assert widget.seed_formula() == "A!编码"
        assert widget._data_sources == {}
        assert widget._fields[1].formula.startswith("VLOOKUP")

    def test_import_invalid_file_reports_error(self, widget, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{不是json", encoding="utf-8")
        widget._import_config_file(str(bad))
        assert widget._current_config_name == ""      # 未应用

    def test_list_presets_finds_bundled(self, widget):
        presets = widget._list_presets()
        names = [p["name"] for p in presets]
        assert "科研成本项目配置" in names

    def test_preset_save_update_delete_cycle(self, widget, make_xlsx, tmp_path, monkeypatch):
        """预设闭环:存为预设 → 更新(覆盖)→ 删除;preset 与插件目录同级随导出分发"""
        import edp2_config as cfg
        preset_dir = tmp_path / "presets"
        monkeypatch.setattr(widget, "_presets_dir", lambda: str(preset_dir))

        # 准备当前配置
        tpl = make_xlsx("tpl.xlsx", {"OUT": [["编码", "名称"], [None, None]]})
        widget._template_path = tpl
        widget._original_headers = ["编码", "名称"]
        widget._rebuild_fields(["编码", "名称"])
        widget._seed_field_combo.setCurrentText("编码")
        widget._seed_formula_edit.setText("A!编码")
        widget._fields_table.cellWidget(1, 3).setText('VLOOKUP({编码}, A!编码, "名称")')

        # 1. 存为预设
        path = widget._save_preset("我的预设")
        assert os.path.exists(path)
        data = cfg.migrate(json.load(open(path, encoding="utf-8")))
        assert data["name"] == "我的预设"
        assert data["seed"]["formula"] == "A!编码"
        assert data["fields"][1]["formula"].startswith("VLOOKUP")
        assert any(p["name"] == "我的预设" for p in widget._list_presets())

        # 2. 修改当前公式后更新预设(覆盖)
        widget._fields_table.cellWidget(1, 3).setText('LOOKUPI({编码}, A!编码, A!名称)')
        widget._save_preset("我的预设")
        data2 = json.load(open(path, encoding="utf-8"))
        assert data2["fields"][1]["formula"].startswith("LOOKUPI")

        # 3. 删除预设
        assert widget._delete_preset_file(path) is True
        assert not os.path.exists(path)
        assert widget._delete_preset_file(path) is False
        assert all(p["name"] != "我的预设" for p in widget._list_presets())
