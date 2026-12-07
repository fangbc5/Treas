"""数据层测试:ExcelSource 解析/缓存、PivotView 聚合、find_column"""

import os
import time

from edp2_models import (
    ExcelSource, PivotView, PivotConfig, FieldConfig, SeedConfig,
    RowContext, to_number, col_letter_to_index,
)


class TestExcelSource:
    def test_parse_headers_and_rows(self, make_xlsx, clean_source_cache):
        path = make_xlsx("a.xlsx", {"Sheet1": [
            ["编码", "名称", "金额"],
            ["P1", "项目一", 100],
            ["P2", "项目二", None],
            [None, None, None],          # 全空行跳过
        ]})
        src = ExcelSource("A", path, "Sheet1")
        assert src.columns() == ["编码", "名称", "金额"]
        rows = src.rows()
        assert len(rows) == 2
        assert rows[0]["编码"] == "P1"
        assert rows[1]["金额"] is None

    def test_header_row_offset(self, make_xlsx, clean_source_cache):
        path = make_xlsx("b.xlsx", {"S": [
            ["编码", "数量"],
            ["P1", 3],
        ]}, header_row=2)   # 第1行为空行,表头在第2行
        src = ExcelSource("B", path, "S", header_row=2)
        assert src.columns() == ["编码", "数量"]
        assert src.rows()[0]["数量"] == 3

    def test_header_empty_gets_placeholder(self, make_xlsx, clean_source_cache):
        """空表头不截断:占位名保持列位置,字母/序号引用仍可用(真实数据常见)"""
        path = make_xlsx("c.xlsx", {"S": [
            ["编码", "", "备注"],
            ["P1", "x", "y"],
        ]})
        src = ExcelSource("C", path, "S")
        assert src.columns() == ["编码", "__列2__", "备注"]
        assert src.find_column("B") == "__列2__"   # 字母仍可引用空名列
        assert src.find_column("备注") == "备注"
        assert src.rows()[0]["备注"] == "y"

    def test_parse_cache_hit(self, make_xlsx, clean_source_cache):
        path = make_xlsx("d.xlsx", {"S": [["a"], [1]]})
        s1 = ExcelSource("D1", path, "S")
        s2 = ExcelSource("D2", path, "S")
        s1.rows()
        s2.rows()
        # 相同 key → 共享缓存条目
        assert len(ExcelSource._parse_cache) == 1

    def test_cache_invalidated_by_mtime(self, make_xlsx, clean_source_cache):
        from openpyxl import load_workbook
        path = make_xlsx("e.xlsx", {"S": [["a"], [1]]})
        src = ExcelSource("E", path, "S")
        assert len(src.rows()) == 1
        # 修改文件(mtime 变化)→ 重新解析
        wb = load_workbook(path)
        wb["S"].append([2])
        wb.save(path)
        wb.close()
        # 确保 mtime 变化(某些文件系统精度问题)
        st = os.stat(path)
        os.utime(path, (st.st_atime, st.st_mtime + 1))
        src2 = ExcelSource("E2", path, "S")
        assert len(src2.rows()) == 2

    def test_missing_file_yields_empty(self, clean_source_cache):
        src = ExcelSource("X", "/nonexistent/x.xlsx")
        assert src.columns() == []
        assert src.rows() == []


class TestFindColumn:
    def make(self, make_xlsx, clean_source_cache):
        path = make_xlsx("f.xlsx", {"S": [
            ["编码", "名称", "金额"], ["P1", "x", 1]]})
        return ExcelSource("F", path, "S")

    def test_by_name(self, make_xlsx, clean_source_cache):
        assert self.make(make_xlsx, clean_source_cache).find_column("名称") == "名称"

    def test_by_letter(self, make_xlsx, clean_source_cache):
        assert self.make(make_xlsx, clean_source_cache).find_column("C") == "金额"

    def test_by_letter_alias_AA(self, make_xlsx, clean_source_cache):
        assert col_letter_to_index("A") == 0
        assert col_letter_to_index("AA") == 26

    def test_not_found(self, make_xlsx, clean_source_cache):
        assert self.make(make_xlsx, clean_source_cache).find_column("不存在") is None

    def test_whitespace_tolerant(self, make_xlsx, clean_source_cache):
        path = make_xlsx("g.xlsx", {"S": [[" 编码 ", "名称"], ["P1", "x"]]})
        src = ExcelSource("G", path, "S")
        # 表头本身带空格 → 列名规范化为 strip 后
        assert src.columns() == ["编码", "名称"]
        assert src.find_column("编码") == "编码"


class TestPivotView:
    def make_base(self, make_xlsx, clean_source_cache):
        path = make_xlsx("p.xlsx", {"S": [
            ["部门", "金额", "年度"],
            ["A", 100, "2024"],
            ["B", 200, "2024"],
            ["A", 50, "2025"],
            ["B", 60, "2024"],
        ]})
        return ExcelSource("P", path, "S")

    def test_sum(self, make_xlsx, clean_source_cache):
        pv = PivotView("PV", self.make_base(make_xlsx, clean_source_cache),
                       PivotConfig(row_field="部门", value_field="金额", agg_func="sum"))
        rows = pv.rows()
        assert {r["部门"]: r["金额"] for r in rows} == {"A": 150, "B": 260}

    def test_count_avg_max_min(self, make_xlsx, clean_source_cache):
        base = self.make_base(make_xlsx, clean_source_cache)
        for agg, expect in (("count", {"A": 2, "B": 2}),
                            ("avg", {"A": 75, "B": 130}),
                            ("max", {"A": 100, "B": 200}),
                            ("min", {"A": 50, "B": 60})):
            pv = PivotView("PV", base, PivotConfig(
                row_field="部门", value_field="金额", agg_func=agg))
            assert {r["部门"]: r["金额"] for r in pv.rows()} == expect, agg

    def test_filter(self, make_xlsx, clean_source_cache):
        pv = PivotView("PV", self.make_base(make_xlsx, clean_source_cache),
                       PivotConfig(row_field="部门", value_field="金额",
                                   agg_func="sum", filter_field="年度", filter_value="2024"))
        assert {r["部门"]: r["金额"] for r in pv.rows()} == {"A": 100, "B": 260}

    def test_nonnumeric_cells_skipped(self, make_xlsx, clean_source_cache):
        path = make_xlsx("q.xlsx", {"S": [
            ["k", "v"], ["x", 1], ["x", "abc"], ["x", 2]]})
        base = ExcelSource("Q", path, "S")
        pv = PivotView("PV", base, PivotConfig(row_field="k", value_field="v", agg_func="sum"))
        assert pv.rows() == [{"k": "x", "v": 3}]

    def test_columns(self, make_xlsx, clean_source_cache):
        pv = PivotView("PV", self.make_base(make_xlsx, clean_source_cache),
                       PivotConfig(row_field="部门", value_field="金额"))
        assert pv.columns() == ["部门", "金额"]


class TestUtilities:
    def test_to_number(self):
        assert to_number(None) is None
        assert to_number("") is None
        assert to_number(True) is 1
        assert to_number(5) == 5
        assert to_number("1,234.5") == 1234.5
        assert to_number("12%") == 12
        assert to_number("abc") is None

    def test_row_context(self):
        ctx = RowContext(row_index=3)
        assert not ctx.has("x")
        ctx.set("x", 1)
        assert ctx.has("x") and ctx.get("x") == 1
        assert ctx.row_index == 3
        # values 只含真实字段(回归:_row_index 不再混入)
        assert ctx.values == {"x": 1}

    def test_field_config_defaults(self):
        f = FieldConfig(name="a")
        assert (f.value_type, f.precision, f.enabled, f.formula) == ("text", 2, True, "")
