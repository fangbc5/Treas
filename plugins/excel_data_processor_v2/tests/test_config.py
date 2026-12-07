"""配置层测试:schema v2 roundtrip、指纹校验、v1→v2 迁移"""

import json
import os

import pytest

import edp2_config as cfg


def sample_v2(name="测试配置"):
    return {
        "version": 2,
        "name": name,
        "created_at": "2026-01-01 00:00:00",
        "updated_at": "2026-01-01 00:00:00",
        "template": {
            "path": "/tmp/tpl.xlsx",
            "headers": ["编码", "名称", "金额"],
            "fingerprint": cfg.fingerprint(["编码", "名称", "金额"]),
        },
        "seed": {"field": "编码", "formula": "A!编码", "dedup": True},
        "fields": [
            {"name": "编码", "value_type": "text", "precision": 2, "formula": "", "enabled": True},
            {"name": "名称", "value_type": "text", "precision": 2,
             "formula": "VLOOKUP({编码}, A!编码, 名称)", "enabled": True},
            {"name": "金额", "value_type": "float", "precision": 2,
             "formula": "SUMIF(A!编码, {编码}, A!金额)", "enabled": True},
            {"name": "废弃", "value_type": "text", "precision": 2, "formula": "", "enabled": False},
        ],
        "data_sources": [
            {"name": "A", "path": "/tmp/a.xlsx", "sheet": "Sheet1", "header_row": 1, "pivot": None},
            {"name": "P", "path": "/tmp/p.xlsx", "sheet": "S", "header_row": 1,
             "pivot": {"row_field": "部门", "value_field": "金额", "agg_func": "sum",
                       "filter_field": "", "filter_value": ""}},
        ],
    }


class TestSchemaV2:
    def test_roundtrip(self, tmp_path):
        data = sample_v2()
        cfg.save_config(str(tmp_path), data)
        loaded = cfg.load_config(str(tmp_path), "测试配置")
        assert loaded["name"] == "测试配置"
        assert loaded["seed"]["formula"] == "A!编码"
        assert len(loaded["data_sources"]) == 2
        assert loaded["data_sources"][1]["pivot"]["agg_func"] == "sum"
        assert loaded["fields"][3]["enabled"] is False

    def test_save_updates_timestamp_and_version(self, tmp_path):
        data = sample_v2()
        data["updated_at"] = "2000-01-01 00:00:00"
        cfg.save_config(str(tmp_path), data)
        loaded = cfg.load_config(str(tmp_path), "测试配置")
        assert loaded["updated_at"] != "2000-01-01 00:00:00"
        assert loaded["version"] == cfg.CONFIG_VERSION == 2

    def test_list_configs(self, tmp_path):
        for n in ("配置A", "配置B"):
            cfg.save_config(str(tmp_path), sample_v2(n))
        items = cfg.list_configs(str(tmp_path))
        assert {i["name"] for i in items} == {"配置A", "配置B"}
        assert all(i["source_count"] == 2 and i["field_count"] == 4 for i in items)

    def test_delete_config(self, tmp_path):
        cfg.save_config(str(tmp_path), sample_v2())
        assert cfg.delete_config(str(tmp_path), "测试配置") is True
        assert cfg.list_configs(str(tmp_path)) == []
        assert cfg.delete_config(str(tmp_path), "测试配置") is False

    def test_safe_name_sanitizes(self):
        assert cfg.safe_name('a/b\\c:d*e?f"g<h>i|j') == "abcdefghij"
        assert cfg.safe_name("   ") == "untitled"

    def test_build_config_shape(self):
        data = cfg.build_config(
            name="n", template_path="/t.xlsx", headers=["a", "b"],
            seed={"field": "a", "formula": "S!a", "dedup": False},
            fields=[{"name": "a", "value_type": "text", "precision": 2,
                     "formula": "", "enabled": True}],
            data_sources=[],
            created_at="2020-01-01 00:00:00")
        assert data["version"] == 2
        assert data["created_at"] == "2020-01-01 00:00:00"
        assert data["template"]["fingerprint"] == cfg.fingerprint(["a", "b"])
        assert data["seed"] == {"field": "a", "formula": "S!a", "dedup": False}


class TestFingerprint:
    def test_match(self):
        assert cfg.check_template_match(sample_v2(), ["编码", "名称", "金额"]) is None

    def test_missing_and_extra(self):
        report = cfg.check_template_match(sample_v2(), ["编码", "名称", "新字段"])
        assert report and "配置含当前模板没有的字段" in report
        assert "当前模板含配置没有的字段" in report

    def test_order_change_detected(self):
        report = cfg.check_template_match(sample_v2(), ["名称", "编码", "金额"])
        assert report and "顺序" in report

    def test_empty_config_headers_pass(self):
        data = sample_v2()
        data["template"] = {}
        assert cfg.check_template_match(data, ["任意"]) is None


class TestMigration:
    def test_migrate_v1_full(self):
        v1 = {
            "version": 1,
            "saved_at": "2025-06-01 10:00:00",
            "name": "旧配置",
            "fields": [
                {"name": "项目编码", "value_type": "text", "precision": 2,
                 "formula": '数据源A!项目库 >> SPLIT(" ", 0)', "is_seed": True, "enabled": True},
                {"name": "项目名称", "value_type": "text", "precision": 2,
                 "formula": "VLOOKUP({项目编码}, 数据源A!A:D, 2, FALSE)", "is_seed": False, "enabled": True},
                {"name": "旧列", "value_type": "text", "precision": 2,
                 "formula": "1", "is_seed": False, "enabled": False},
            ],
        }
        v2 = cfg.migrate(v1)
        assert v2["version"] == 2
        # 种子提升为顶层配置,>> 翻译为 | 管道
        assert v2["seed"]["field"] == "项目编码"
        assert v2["seed"]["formula"] == '数据源A!项目库 | SPLIT(" ", 0)'
        # 种子字段本身的 formula 清空
        assert v2["fields"][0]["formula"] == ""
        # 非种子字段公式原样保留(v1 的 A:D/FALSE 语法由 v2 引擎在执行时报错提示修正)
        assert v2["fields"][1]["formula"].startswith("VLOOKUP(")
        assert v2["fields"][2]["enabled"] is False
        # 数据源无法恢复
        assert v2["data_sources"] == []
        # 头部来自字段名
        assert v2["template"]["headers"] == ["项目编码", "项目名称", "旧列"]

    def test_migrate_v1_plain_seed(self):
        v1 = {"fields": [{"name": "编码", "formula": "A!编码", "is_seed": True}]}
        v2 = cfg.migrate(v1)
        assert v2["seed"]["formula"] == "A!编码"

    def test_migrate_v1_default_seed_first(self):
        v1 = {"fields": [{"name": "编码", "formula": "A!编码"}]}   # 无 is_seed → 默认第一个
        v2 = cfg.migrate(v1)
        assert v2["seed"]["field"] == "编码"

    def test_v2_passthrough(self):
        data = sample_v2()
        assert cfg.migrate(data) is data       # 已是 v2,原样返回

    def test_load_config_migrates_on_disk_v1(self, tmp_path):
        path = os.path.join(str(tmp_path), "旧.json")
        v1 = {"version": 1, "name": "旧", "saved_at": "2025-01-01 00:00:00",
              "fields": [{"name": "编码", "formula": "A!编码", "is_seed": True}]}
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(v1, fp, ensure_ascii=False)
        loaded = cfg.load_config(str(tmp_path), "旧")
        assert loaded["version"] == 2
        assert loaded["seed"]["field"] == "编码"


class TestBundledPreset:
    """插件目录 presets/ 下随插件分发的内置预设"""

    PRESETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "presets")

    def test_preset_exists_and_valid(self):
        files = [f for f in os.listdir(self.PRESETS_DIR) if f.endswith(".json")]
        assert files, "presets/ 目录应为空目录或包含预设"
        for fn in files:
            with open(os.path.join(self.PRESETS_DIR, fn), encoding="utf-8") as fp:
                data = cfg.migrate(json.load(fp))
            assert data["version"] == cfg.CONFIG_VERSION
            assert data["fields"], f"{fn} 无字段"
            assert data["seed"].get("field"), f"{fn} 无种子配置"

    def test_sci_project_preset_shape(self):
        path = os.path.join(self.PRESETS_DIR, "科研成本项目配置.json")
        if not os.path.exists(path):
            pytest.skip("科研成本项目预设未随仓库分发")
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
        assert len(data["fields"]) == 44
        assert data["seed"]["formula"].startswith('"1.多维凭证明细-费用化+资本化"!')
        assert len(data["data_sources"]) == 6
        # 数据源路径有效性仅在本机存在 test_data 时校验(大文件不入库,克隆环境跳过)
        local_data = any(os.path.exists(s["path"]) for s in data["data_sources"])
        if local_data:
            for s in data["data_sources"]:
                assert os.path.exists(s["path"]), f"数据源路径失效: {s['path']}"
