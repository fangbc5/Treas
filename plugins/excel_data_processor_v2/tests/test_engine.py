"""公式引擎测试:语法、函数、值语义、错误模型、索引"""

import pytest

from edp2_models import DataSource, RowContext
from edp2_engine import (
    FormulaEngine, FormulaError, tokenize, Parser,
)


# ── 测试用内存数据源 ──────────────────────────────────────

class MemSource(DataSource):
    def __init__(self, name, columns, rows):
        self.name = name
        self._cols = columns
        self._rows = rows
        self.load_count = 0

    def columns(self):
        return self._cols

    def rows(self):
        return self._rows

    def ensure_loaded(self):
        self.load_count += 1


@pytest.fixture
def sources():
    return {
        "A": MemSource("A", ["编码", "名称", "金额", "状态"], [
            {"编码": "P1", "名称": "项目一", "金额": 100, "状态": "已付款"},
            {"编码": "P2", "名称": "项目二", "金额": 200.5, "状态": "未付款"},
            {"编码": "P3", "名称": "项目三", "金额": None, "状态": "已付款"},
        ]),
        "B": MemSource("B", ["编码", "类别"], [
            {"编码": "P1", "类别": "基建"},
            {"编码": "P1", "类别": "技改"},
            {"编码": "P2", "类别": "基建"},
        ]),
    }


@pytest.fixture
def engine(sources):
    return FormulaEngine(sources)


def ev(engine, formula, ctx=None):
    return engine.evaluate(formula, ctx or RowContext())


# ── 语法 ──────────────────────────────────────────────────

class TestSyntax:
    def test_number_and_string(self, engine):
        assert ev(engine, "42") == 42
        assert ev(engine, "3.14") == 3.14
        assert ev(engine, '"hello"') == "hello"

    def test_string_escape(self, engine):
        assert ev(engine, r'"say ""hi"""'.replace('""', '\\"')) == 'say "hi"'

    def test_field_ref(self, engine):
        ctx = RowContext()
        ctx.set("金额", 5)
        assert ev(engine, "{金额}", ctx) == 5

    def test_field_ref_undefined_raises(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, "{不存在}")
        assert e.value.code == "UNDEFINED_FIELD"

    def test_arithmetic_priority(self, engine):
        assert ev(engine, "1 + 2 * 3") == 7
        assert ev(engine, "(1 + 2) * 3") == 9
        assert ev(engine, "-(2 + 3)") == -5
        assert ev(engine, "10 / 4") == 2.5

    def test_string_concat_via_plus(self, engine):
        ctx = RowContext()
        ctx.set("名称", "abc")
        assert ev(engine, '{名称} + "-x"', ctx) == "abc-x"

    def test_number_plus_string_is_concat(self, engine):
        assert ev(engine, '1 + "a"') == "1a"

    def test_comparison_operators(self, engine):
        assert ev(engine, "1 < 2") is True
        assert ev(engine, "2 <= 1") is False
        assert ev(engine, '"a" = "a"') is True
        assert ev(engine, '"a" <> "b"') is True
        assert ev(engine, "1 == 1") is True

    def test_syntax_error_unrecognized(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, "1 +")
        assert e.value.code == "SYNTAX_ERROR"

    def test_bare_ident_is_syntax_error(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, "随便一个词")
        assert e.value.code == "SYNTAX_ERROR"

    def test_trailing_garbage(self, engine):
        with pytest.raises(FormulaError):
            ev(engine, "1 2")

    def test_empty_formula(self, engine):
        assert ev(engine, "") == ""
        assert ev(engine, "   ") == ""

    def test_true_false(self, engine):
        assert ev(engine, "TRUE") is True
        assert ev(engine, "false") is False

    def test_div_zero(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, "1 / 0")
        assert e.value.code == "DIV_ZERO"

    def test_ast_cache(self, engine):
        ev(engine, "1 + 1")
        node1 = engine.compile("1 + 1")
        node2 = engine.compile("1 + 1")
        assert node1 is node2


class TestPipe:
    def test_pipe_syntax(self, engine):
        assert ev(engine, '"a b c" | SPLIT(" ", 1)') == "b"
        assert ev(engine, '"  x  " | TRIM') == "x"
        assert ev(engine, "3.14159 | ROUND(2)") == 3.14

    def test_pipe_chain(self, engine):
        assert ev(engine, '" a b " | TRIM | UPPER') == "A B"

    def test_pipe_equivalent_to_call(self, engine):
        assert ev(engine, '"a,b" | SPLIT(",", 0)') == ev(engine, 'SPLIT("a,b", ",", 0)')


# ── 源引用规范 ────────────────────────────────────────────

class TestSourceRef:
    def test_srcref_outside_function_is_invalid(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, "A!编码")
        assert e.value.code == "INVALID_REF"

    def test_column_by_letter_alias(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P1")
        assert ev(engine, 'VLOOKUP({编码}, A!A, "B")', ctx) == "项目一"

    def test_column_by_name(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P2")
        assert ev(engine, 'VLOOKUP({编码}, A!编码, "名称")', ctx) == "项目二"

    def test_column_by_quoted_form(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P1")
        assert ev(engine, 'VLOOKUP({编码}, "A"!"编码", "名称")', ctx) == "项目一"

    def test_source_not_found(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, 'COUNTIF(不存在的源!编码, "P1")')
        assert e.value.code == "SOURCE_NOT_FOUND"

    def test_column_not_found(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, 'COUNTIF(A!没有这列, "P1")')
        assert e.value.code == "COLUMN_NOT_FOUND"


# ── 查找函数 ──────────────────────────────────────────────

class TestLookup:
    def test_vlookup_exact(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P1")
        assert ev(engine, 'VLOOKUP({编码}, A!编码, "名称")', ctx) == "项目一"

    def test_vlookup_return_by_index_compat(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P3")
        assert ev(engine, 'VLOOKUP({编码}, A!编码, 2)', ctx) == "项目三"

    def test_vlookup_not_found_raises(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P99")
        with pytest.raises(FormulaError) as e:
            ev(engine, 'VLOOKUP({编码}, A!编码, "名称")', ctx)
        assert e.value.code == "NOT_FOUND"

    def test_vlookup_iferror_fallback(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P99")
        assert ev(engine, 'IFERROR(VLOOKUP({编码}, A!编码, "名称"), "未找到")', ctx) == "未找到"

    def test_vlookup_fourth_arg_rejected(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P1")
        with pytest.raises(FormulaError) as e:
            ev(engine, 'VLOOKUP({编码}, A!编码, "名称", FALSE)', ctx)
        assert e.value.code == "BAD_ARGS"

    def test_lookupi_contains_match(self, engine):
        ctx = RowContext()
        ctx.set("词", "二")
        assert ev(engine, 'LOOKUPI({词}, A!名称, A!金额)', ctx) == 200.5

    def test_lookupi_skips_empty_return(self, sources):
        sources["A"] = MemSource("A", ["编码", "名称", "金额"], [
            {"编码": "P1", "名称": "x项目一", "金额": None},
            {"编码": "P1", "名称": "y项目一", "金额": 88},
        ])
        engine = FormulaEngine(sources)
        ctx = RowContext()
        ctx.set("词", "项目一")
        assert ev(engine, 'LOOKUPI({词}, A!名称, A!金额)', ctx) == 88

    def test_lookupi_no_match_returns_empty(self, engine):
        ctx = RowContext()
        ctx.set("词", "不存在")
        assert ev(engine, 'LOOKUPI({词}, A!名称, A!金额)', ctx) == ""


# ── 条件聚合 ──────────────────────────────────────────────

class TestAggregates:
    def test_sumif(self, engine):
        ctx = RowContext()
        ctx.set("状态", "已付款")
        assert ev(engine, "SUMIF(A!状态, {状态}, A!金额)", ctx) == 100  # P3 金额 None 跳过

    def test_sumifs_multi_conditions(self, engine):
        assert ev(engine, 'SUMIFS(A!金额, A!编码, "P1", A!状态, "已付款")') == 100

    def test_countif(self, engine):
        assert ev(engine, 'COUNTIF(B!编码, "P1")') == 2

    def test_averageif(self, engine):
        ctx = RowContext()
        ctx.set("编码", "P1")
        v = ev(engine, "AVERAGEIF(A!编码, {编码}, A!金额)", ctx)
        assert v == 100

    def test_averageif_no_match_returns_none(self, engine):
        assert ev(engine, 'AVERAGEIF(A!编码, "P99", A!金额)') is None

    def test_maxifs_minifs(self, engine):
        assert ev(engine, 'MAXIFS(A!金额, A!状态, "已付款")') == 100
        assert ev(engine, 'MINIFS(A!金额, A!状态, "已付款")') == 100

    def test_cross_source_rejected(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, 'SUMIFS(B!编码, A!编码, "P1", B!类别, "基建")')
        assert e.value.code == "BAD_ARGS"

    def test_sumif_cross_source_rejected(self, engine):
        with pytest.raises(FormulaError) as e:
            ev(engine, 'SUMIF(A!编码, "P1", B!类别)')
        assert e.value.code == "BAD_ARGS"

    def test_sumif_criteria_from_number_value(self, engine):
        # 数值条件的字符串化匹配(索引键为 str)
        assert ev(engine, "COUNTIF(A!金额, 100)") == 1

    def test_match_rows_multiple_conditions(self, engine):
        # 多条件交集:候选集逐条件过滤
        assert ev(engine, 'COUNTIF(B!编码, "P1") + COUNTIF(B!类别, "基建")') == 4


# ── 数学/文本/流程 ────────────────────────────────────────

class TestMathText:
    def test_round_half_up(self, engine):
        assert ev(engine, "ROUND(2.5, 0)") == 3          # 非 Python 银行家舍入
        assert ev(engine, "ROUND(-2.5, 0)") == -3
        assert ev(engine, "ROUND(1.005, 2)") == 1.01

    def test_abs(self, engine):
        assert ev(engine, "ABS(-3)") == 3

    def test_sum_avg_min_max_count(self, engine):
        assert ev(engine, "SUM(1, 2, 3)") == 6
        assert ev(engine, "AVG(1, 2, 3)") == 2
        assert ev(engine, "MIN(3, 1, 2)") == 1
        assert ev(engine, "MAX(3, 1, 2)") == 3
        assert ev(engine, 'COUNT(1, "", 2)') == 2

    def test_concatenate(self, engine):
        assert ev(engine, 'CONCATENATE("a", 1, TRUE)') == "a1TRUE"

    def test_len_trim_upper_lower(self, engine):
        assert ev(engine, 'LEN("abc")') == 3
        assert ev(engine, 'TRIM("  x ")') == "x"
        assert ev(engine, 'UPPER("aBc")') == "ABC"
        assert ev(engine, 'LOWER("aBc")') == "abc"

    def test_search(self, engine):
        assert ev(engine, 'SEARCH("b", "abc")') == 2
        assert ev(engine, 'SEARCH("z", "abc")') == 0

    def test_split(self, engine):
        assert ev(engine, 'SPLIT("a,b,c", ",", 1)') == "b"
        assert ev(engine, 'SPLIT("a,b", ",", 5)') == ""


class TestFlow:
    def test_if_lazy(self, engine):
        # IF 惰性:未走分支即使出错也不求值
        with pytest.raises(FormulaError):
            ev(engine, "IF(1, 1/0, 2)")          # 走真值分支 → 报错
        assert ev(engine, "IF(0, 1/0, 2)") == 2   # 走假值分支 → 不报错

    def test_if_truthy_semantics(self, engine):
        assert ev(engine, 'IF(0.5, "y", "n")') == "y"
        assert ev(engine, 'IF("", "y", "n")') == "n"
        assert ev(engine, 'IF("FALSE", "y", "n")') == "n"
        assert ev(engine, 'IF("任意文本", "y", "n")') == "y"

    def test_and_or(self, engine):
        assert ev(engine, "AND(1, 2, 3)") is True
        assert ev(engine, "AND(1, 0)") is False
        assert ev(engine, "OR(0, 0)") is False
        assert ev(engine, "OR(0, 3)") is True

    def test_iferror_only_catches_formula_error(self, engine):
        # IFERROR 不吞语法错误以外的实现 bug?语法错误在 compile 阶段,直接抛
        with pytest.raises(FormulaError):
            ev(engine, 'IFERROR(1 +, 0)')


class TestSeq:
    def test_seq_plain(self, engine):
        assert ev(engine, 'SEQ(1)', RowContext(row_index=0)) == "1"
        assert ev(engine, 'SEQ(1)', RowContext(row_index=4)) == "5"

    def test_seq_keeps_width_and_prefix(self, engine):
        assert ev(engine, 'SEQ("A-001")', RowContext(row_index=2)) == "A-003"
        assert ev(engine, 'SEQ("001")', RowContext(row_index=1)) == "002"

    def test_seq_no_digits(self, engine):
        assert ev(engine, 'SEQ("abc")', RowContext(row_index=3)) == "abc"


# ── 值语义与错误模型 ──────────────────────────────────────

class TestValueSemantics:
    def test_empty_is_zero_in_arithmetic(self, engine):
        ctx = RowContext()
        ctx.set("空", "")
        ctx.set("数", 5)
        assert ev(engine, "{数} + {空}", ctx) == 5      # Excel 空单元格语义

    def test_none_is_zero_in_arithmetic(self, engine):
        ctx = RowContext()
        ctx.set("x", None)
        assert ev(engine, "{x} * 2", ctx) == 0

    def test_nonnumeric_string_in_arithmetic_raises(self, engine):
        ctx = RowContext()
        ctx.set("s", "abc")
        with pytest.raises(FormulaError) as e:
            ev(engine, "{s} - 1", ctx)
        assert e.value.code == "TYPE_MISMATCH"

    def test_numeric_string_in_arithmetic(self, engine):
        ctx = RowContext()
        ctx.set("s", "1,200")
        assert ev(engine, "{s} + 1", ctx) == 1201       # 去逗号

    def test_no_silent_zero_regression(self, engine):
        """回归:v1 中算术里未定义字段静默替换为 0 —— v2 必须显式报错"""
        with pytest.raises(FormulaError) as e:
            ev(engine, "{拼错的字段} + 1")
        assert e.value.code == "UNDEFINED_FIELD"

    def test_nested_function_error_not_swallowed(self, engine):
        """回归:v1 中嵌套函数求值失败静默代 0 —— v2 必须上抛"""
        with pytest.raises(FormulaError):
            ev(engine, '1 + VLOOKUP("不存在", A!编码, 名称)')

    def test_bool_in_arithmetic(self, engine):
        assert ev(engine, "TRUE + 1") == 2


# ── 索引正确性 ────────────────────────────────────────────

class TestIndex:
    def test_index_built_once_and_correct(self, sources):
        engine = FormulaEngine(sources)
        # 同一 (源,列) 反复查询,索引复用
        for _ in range(3):
            assert ev(engine, 'COUNTIF(B!编码, "P1")') == 2
        idx = engine._col_index[(id(sources["B"]), "编码")]
        assert idx == {"P1": [0, 1], "P2": [2]}

    def test_aggregate_uses_index_result(self, sources):
        engine = FormulaEngine(sources)
        assert ev(engine, 'SUMIF(B!编码, "P1", B!编码)') == 0  # 值列全是文本 → 0
        # 换成数值列
        sources["B"] = MemSource("B", ["编码", "数量"], [
            {"编码": "P1", "数量": 10},
            {"编码": "P1", "数量": 20},
            {"编码": "P2", "数量": 5},
        ])
        engine2 = FormulaEngine(sources)
        assert ev(engine2, 'SUMIF(B!编码, "P1", B!数量)') == 30


# ── tokenizer/parser 单元 ────────────────────────────────

class TestTokenizer:
    def test_token_kinds(self):
        toks = tokenize('VLOOKUP({a}, B!c, 2) | ROUND(2)')
        kinds = [t.type for t in toks]
        assert kinds[0] == "IDENT"
        assert "FIELD" in kinds and "NUMBER" in kinds and "OP" in kinds
        assert kinds[-1] == "EOF"

    def test_unrecognized_char(self):
        with pytest.raises(FormulaError):
            tokenize("1 } 2")          # '}' 不可切词

    def test_at_sign_is_ident_then_rejected_by_parser(self, engine):
        # '@' 属 IDENT 字符集,tokenizer 接受,由 parser 报语法错误
        with pytest.raises(FormulaError) as e:
            ev(engine, "1 @ 2")
        assert e.value.code == "SYNTAX_ERROR"

    def test_parser_rejects_dangling_pipe(self):
        with pytest.raises(FormulaError):
            Parser(tokenize('"x" |')).parse()

    def test_digit_leading_source_name(self):
        """真实文件名常以数字开头(如 2.项目查询.xlsx)"""
        toks = tokenize("2.项目查询!A")
        assert [(t.type, t.value) for t in toks[:3]] == [
            ("IDENT", "2.项目查询"), ("OP", "!"), ("IDENT", "A")]

    def test_digit_leading_source_name_evaluates(self, sources):
        sources["2.项目查询"] = MemSource("2.项目查询", ["编码", "名称"],
                                          [{"编码": "P1", "名称": "甲"}])
        engine = FormulaEngine(sources)
        ctx = RowContext()
        ctx.set("编码", "P1")
        assert ev(engine, 'VLOOKUP({编码}, 2.项目查询!A, 2)', ctx) == "甲"

    def test_quoted_source_name_with_operator_chars(self, sources):
        """含 -/+ 等运算符字符的源名必须用引号形式"""
        name = "1.多维凭证明细-费用化+资本化"
        sources[name] = MemSource(name, ["项目库", "科目名称"],
                                  [{"项目库": "X1 某项目", "科目名称": "费用化支出"}])
        engine = FormulaEngine(sources)
        ctx = RowContext()
        ctx.set("编码", "X1")
        assert ev(engine, f'LOOKUPI({{编码}}, "{name}"!项目库, "{name}"!科目名称)', ctx) == "费用化支出"

    def test_plain_number_still_number(self):
        toks = tokenize("2.5 + 3")
        assert toks[0].type == "NUMBER" and toks[0].value == "2.5"

