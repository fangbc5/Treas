"""执行层测试:种子提取、流水线、类型化输出、取消、端到端黄金用例"""

from openpyxl import load_workbook

from edp2_models import ExcelSource, FieldConfig
from edp2_processor import (
    read_template_headers, extract_seed_values, execute_pipeline,
    write_output, format_value, number_format_for,
)


# ── 模板 ──────────────────────────────────────────────────

class TestTemplateHeaders:
    def test_read_headers(self, make_xlsx):
        path = make_xlsx("t.xlsx", {"S": [["编码", "名称", "金额"], ["x", "y", 1]]})
        assert read_template_headers(path) == ["编码", "名称", "金额"]

    def test_trailing_empty_columns_truncated(self, make_xlsx):
        path = make_xlsx("t2.xlsx", {"S": [["编码", None, None], ["x", 1, 2]]})
        assert read_template_headers(path) == ["编码"]


# ── 种子提取 ──────────────────────────────────────────────

class TestSeedExtraction:
    def make(self, make_xlsx):
        path = make_xlsx("seed.xlsx", {"S": [
            ["项目库", "其他"],
            ["P1 项目一", "a"],
            ["P2 项目二", "b"],
            ["P1 项目一", "c"],
        ]})
        return {"A": ExcelSource("A", path, "S")}

    def test_plain_ref_with_dedup(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx), "A!其他", dedup=True)
        assert ext.values == ["a", "b", "c"]
        assert "去重" in ext.message

    def test_no_dedup(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx), "A!其他", dedup=False)
        assert ext.values == ["a", "b", "c"]

    def test_pipe_extractor(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx),
                                  'A!项目库 | SPLIT(" ", 0)', dedup=True)
        assert ext.values == ["P1", "P2"]

    def test_pipe_chain(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx),
                                  'A!项目库 | SPLIT(" ", 1) | TRIM', dedup=True)
        assert ext.values == ["项目一", "项目二"]

    def test_empty_formula_error(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx), "  ")
        assert ext.error and "为空" in ext.error

    def test_non_ref_formula_error(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx), 'CONCATENATE("a")')
        assert ext.error and "数据源名!列名" in ext.error

    def test_unknown_source(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx), "没有!列")
        assert ext.error and "不存在" in ext.error

    def test_unknown_column(self, make_xlsx):
        ext = extract_seed_values(self.make(make_xlsx), "A!没有")
        assert ext.error and "找不到列" in ext.error


# ── 流水线 ────────────────────────────────────────────────

class TestPipeline:
    def make_sources(self, make_xlsx):
        a = make_xlsx("a.xlsx", {"S": [
            ["编码", "名称", "金额"],
            ["P1", "项目一", 100],
            ["P2", "项目二", 200],
        ]})
        c = make_xlsx("c.xlsx", {"S": [
            ["编码", "已付"],
            ["P1", 30],
            ["P1", 20],
            ["P2", 50],
        ]})
        return {"A": ExcelSource("A", a, "S"), "C": ExcelSource("C", c, "S")}

    def golden_fields(self):
        return [
            FieldConfig(name="编码"),
            FieldConfig(name="名称", formula='VLOOKUP({编码}, A!编码, "名称")'),
            FieldConfig(name="金额", value_type="float", precision=2,
                        formula='VLOOKUP({编码}, A!编码, "金额")'),
            FieldConfig(name="已付", value_type="float", precision=2,
                        formula='SUMIF(C!编码, {编码}, C!已付)'),
            FieldConfig(name="未付", value_type="float", precision=2,
                        formula='{金额} - {已付}'),
        ]

    def test_golden_scenario(self, make_xlsx):
        """黄金用例:种子 → VLOOKUP → SUMIF → 派生算术"""
        rows, errors = execute_pipeline(
            self.golden_fields(), self.make_sources(make_xlsx),
            ["P1", "P2"], seed_field="编码")
        assert errors == []
        assert [r["名称"] for r in rows] == ["项目一", "项目二"]
        assert rows[0]["已付"] == 50
        assert rows[0]["未付"] == 50            # 100 - 50
        assert rows[1]["未付"] == 150           # 200 - 50

    def test_row_error_structured(self, make_xlsx):
        fields = [
            FieldConfig(name="编码"),
            FieldConfig(name="名称", formula='VLOOKUP({编码}, A!编码, "名称")'),
        ]
        rows, errors = execute_pipeline(
            fields, self.make_sources(make_xlsx), ["P1", "P99"], seed_field="编码")
        assert len(rows) == 2                    # 错误不中断
        assert rows[1]["名称"] == ""              # 出错字段置空
        assert len(errors) == 1
        e = errors[0]
        assert e.row_number == 2 and e.seed_value == "P99"
        assert e.field == "名称" and e.code == "NOT_FOUND"

    def test_row_index_for_seq(self, make_xlsx):
        fields = [FieldConfig(name="编码"),
                  FieldConfig(name="序号", formula='SEQ("A-001")')]
        rows, errors = execute_pipeline(
            fields, self.make_sources(make_xlsx), ["x", "y", "z"], seed_field="编码")
        assert [r["序号"] for r in rows] == ["A-001", "A-002", "A-003"]
        # 回归:输出行不含 _row_index 魔法键
        assert all(set(r) == {"编码", "序号"} for r in rows)

    def test_disabled_field_skipped(self, make_xlsx):
        fields = [FieldConfig(name="编码"),
                  FieldConfig(name="名称", formula='VLOOKUP({编码}, A!编码, "名称")'),
                  FieldConfig(name="隐藏列", enabled=False, formula='1/0')]
        rows, errors = execute_pipeline(
            fields, self.make_sources(make_xlsx), ["P1"], seed_field="编码")
        assert errors == []                      # 禁用字段不求值
        assert "隐藏列" not in rows[0]

    def test_cancel(self, make_xlsx):
        fields = [FieldConfig(name="编码")]
        rows, errors = execute_pipeline(
            fields, self.make_sources(make_xlsx),
            [f"P{i}" for i in range(100)], seed_field="编码",
            should_cancel=lambda: True)
        assert rows == []                         # 立即取消 → 零行

    def test_progress_callback(self, make_xlsx):
        fields = [FieldConfig(name="编码")]
        seen = []
        execute_pipeline(fields, self.make_sources(make_xlsx),
                         ["a", "b", "c"], seed_field="编码",
                         on_progress=lambda c, t: seen.append((c, t)))
        assert seen[-1] == (3, 3)

    def test_intermediate_values_keep_native_type(self, make_xlsx):
        """回归:v1 类型转换发生在流水线内,后续字段拿到字符串;v2 保持原生数值"""
        fields = [FieldConfig(name="编码"),
                  FieldConfig(name="金额", value_type="float", precision=0,
                              formula='VLOOKUP({编码}, A!编码, "金额")'),
                  FieldConfig(name="翻倍", formula="{金额} * 2")]
        rows, _ = execute_pipeline(
            fields, self.make_sources(make_xlsx), ["P1"], seed_field="编码")
        assert rows[0]["金额"] == 100             # 数值,不是 "100"
        assert rows[0]["翻倍"] == 200


# ── 类型化输出 ────────────────────────────────────────────

class TestTypedOutput:
    def test_format_value(self):
        assert format_value("abc", "text", 2) == "abc"
        assert format_value("123", "integer", 0) == 123
        assert format_value(1.005, "float", 2) == 1.01
        assert format_value("", "integer", 0) is None
        assert format_value(None, "text", 2) is None
        assert format_value("xyz", "integer", 0) == "xyz"   # 非数值保文本

    def test_number_format(self):
        assert number_format_for("text", 2) == "@"
        assert number_format_for("integer", 0) == "0"
        assert number_format_for("float", 2) == "0.00"
        assert number_format_for("float", 0) == "0"

    def test_write_output(self, make_xlsx, tmp_path):
        template = make_xlsx("tpl.xlsx", {"OUT": [["编码", "数量", "单价"], [None, None, None]]})
        out = str(tmp_path / "result.xlsx")
        fields = [
            FieldConfig(name="编码"),
            FieldConfig(name="数量", value_type="integer"),
            FieldConfig(name="单价", value_type="float", precision=2),
        ]
        rows = [{"编码": "P1", "数量": 3, "单价": 1.5},
                {"编码": "P2", "数量": "abc", "单价": ""}]   # 非数值/空
        write_output(template, out, fields, rows)

        wb = load_workbook(out)
        ws = wb.active
        assert ws.cell(1, 1).value == "编码"        # 模板表头保留
        assert ws.cell(2, 1).value == "P1"
        assert ws.cell(2, 2).value == 3             # 整数写数值
        assert ws.cell(2, 2).number_format == "0"
        assert ws.cell(2, 3).value == 1.5
        assert ws.cell(2, 3).number_format == "0.00"
        assert ws.cell(3, 2).value == "abc"         # 非数值保文本
        assert ws.cell(3, 3).value is None          # 空 → 空单元格
        wb.close()

    def test_write_output_disabled_column_blank(self, make_xlsx, tmp_path):
        template = make_xlsx("tpl2.xlsx", {"OUT": [["a", "b"], [None, None]]})
        out = str(tmp_path / "r2.xlsx")
        fields = [FieldConfig(name="a"),
                  FieldConfig(name="b", enabled=False)]
        write_output(template, out, fields, [{"a": 1, "b": 2}])
        wb = load_workbook(out)
        assert wb.active.cell(2, 1).value == "1"
        assert wb.active.cell(2, 2).value is None    # 禁用列空占位,不错位
        wb.close()
