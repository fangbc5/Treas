"""v2 公式引擎 — Tokenizer → 递归下降 Parser → AST → 求值

与 v1 的关键差异(DESIGN.md §2):
- 真 parser 替代"正则替换 + eval",运算符优先级对齐常规语言,彻底移除 eval
- 统一 DSL:列寻址一律 "源名!列名"(列字母 A/B 为别名,支持 "源名"!"列 名" 引号形式);
  管道 `|` 后处理为通用语法(种子与普通字段一致),v1 的 `>>` 提取器为其子集
- 错误标准化:FormulaError 携带错误码,任何位置不再静默替换为 0
- IFERROR 为严格错误模型提供用户侧兜底
- 聚合/查找函数按 (源, 列) 惰性构建哈希索引,O(N) 扫描降为 O(1) 定位
- SUMIF 族要求所有列来自同一数据源(v1 跨源时静默读错列,属缺陷,见 DESIGN.md §1.4)

值语义(文档化约定):
- 数值上下文:None/""→0(Excel 空单元格语义);数字字符串去逗号/百分号后转换;
  非数值字符串 → TYPE_MISMATCH 错误
- '+':两侧均为数值(或空)→ 加法;任一侧为非数值字符串 → 文本拼接
- 聚合函数跳过非数值单元格(Excel SUM 忽略文本)
"""

import re
from typing import Dict, List, Optional

from edp2_models import DataSource, RowContext, to_number


# ── 错误模型 ──────────────────────────────────────────────

class FormulaError(Exception):
    """公式错误(带错误码,便于 UI 分类展示与测试断言)"""

    CODES = (
        "SYNTAX_ERROR",        # 语法错误
        "UNDEFINED_FIELD",     # {字段} 未定义(拼写错误或顺序问题)
        "UNKNOWN_FUNCTION",    # 不支持的函数
        "BAD_ARGS",            # 参数个数/形式错误
        "TYPE_MISMATCH",       # 类型不匹配
        "DIV_ZERO",            # 除零
        "SOURCE_NOT_FOUND",    # 数据源不存在
        "COLUMN_NOT_FOUND",    # 列不存在
        "NOT_FOUND",           # 查找无结果(VLOOKUP/LOOKUPI)
        "INVALID_REF",         # 数据源引用出现在非法位置
    )

    def __init__(self, code: str, message: str):
        if code not in self.CODES:
            code = "SYNTAX_ERROR"
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


# ── Tokenizer ─────────────────────────────────────────────

_TOKEN_SPEC = [
    ("SPACE",   r"[ \t\r\n]+"),
    # IDENT 先于 NUMBER:以数字开头的名称(如源名 "2.项目查询")必须整体成词;
    # 纯数字/小数点组成的 IDENT 在 tokenize() 中回落为 NUMBER
    ("IDENT",   r'[^(),|+\-*/<>=!"{} \t\r\n]+'),
    ("NUMBER",  r"\d+(?:\.\d+)?"),
    ("STRING",  r'"(?:[^"\\]|\\.)*"'),
    ("FIELD",   r"\{[^{}]+\}"),
    ("OP",      r"<>|!=|<=|>=|==|[+\-*/(),|<>=!]"),
]
_TOKEN_RE = re.compile("|".join(f"(?P<{n}>{p})" for n, p in _TOKEN_SPEC))
_NUMBER_LIKE_RE = re.compile(r"\d+(?:\.\d+)?")


class Token:
    __slots__ = ("type", "value", "pos")

    def __init__(self, type_, value, pos):
        self.type = type_
        self.value = value
        self.pos = pos

    def __repr__(self):
        return f"Token({self.type},{self.value!r})"


def tokenize(text: str) -> List[Token]:
    tokens: List[Token] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise FormulaError("SYNTAX_ERROR", f"无法识别的字符 {text[pos]!r} (位置 {pos})")
        kind = m.lastgroup
        val = m.group()
        if kind == "IDENT" and re.fullmatch(r"[\d.]+", val):
            # 数字开头的 IDENT:仅当整体是合法数字时回落为 NUMBER
            if _NUMBER_LIKE_RE.fullmatch(val):
                kind = "NUMBER"
            # 否则保留 IDENT(如 "1.2.3"),由 parser 报语法错误
        if kind != "SPACE":
            tokens.append(Token(kind, val, pos))
        pos = m.end()
    tokens.append(Token("EOF", "", pos))
    return tokens


# ── AST 节点 ──────────────────────────────────────────────

class Node:
    pass


class NumNode(Node):
    def __init__(self, value): self.value = value


class StrNode(Node):
    def __init__(self, value): self.value = value


class BoolNode(Node):
    def __init__(self, value): self.value = value


class FieldNode(Node):
    def __init__(self, name, pos): self.name, self.pos = name, pos


class SrcRefNode(Node):
    """数据源列引用:源名!列名(仅允许作为函数参数)"""
    def __init__(self, source, column, pos): self.source, self.column, self.pos = source, column, pos


class CallNode(Node):
    def __init__(self, name, args, pos): self.name, self.args, self.pos = name, args, pos


class UnaryNode(Node):
    def __init__(self, op, operand): self.op, self.operand = op, operand


class BinOpNode(Node):
    def __init__(self, op, left, right): self.op, self.left, self.right = op, left, right


class PipeNode(Node):
    """expr | FUNC(args)  ≡  FUNC(expr, args...)"""
    def __init__(self, expr, stages): self.expr, self.stages = expr, stages


# ── Parser(递归下降)─────────────────────────────────────

class Parser:
    """
    文法:
        pipeline  := cmp ('|' IDENT '(' args? ')')*
        cmp       := add (('='|'=='|'<>'|'!='|'<'|'>'|'<='|'>=') add)*
        add       := mul (('+'|'-') mul)*
        mul       := unary (('*'|'/') unary)*
        unary     := ('-'|'+') unary | primary
        primary   := NUMBER | STRING ['!' (STRING|IDENT)]      -- "源"!"列" 引号形式
                   | '{'字段'}' | IDENT ['!' (STRING|IDENT)]    -- 源!列 / 函数 / TRUE / FALSE
                   | '(' pipeline ')'
    """

    def __init__(self, tokens: List[Token]):
        self.tokens = tokens
        self.i = 0

    # -- 工具 --

    def peek(self) -> Token:
        return self.tokens[self.i]

    def next(self) -> Token:
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def expect_op(self, op: str):
        tok = self.peek()
        if tok.type == "OP" and tok.value == op:
            return self.next()
        raise FormulaError("SYNTAX_ERROR", f"期望 '{op}',得到 {tok.value or 'EOF'!r} (位置 {tok.pos})")

    def at_op(self, *ops) -> bool:
        tok = self.peek()
        return tok.type == "OP" and tok.value in ops

    # -- 文法 --

    def parse(self) -> Node:
        node = self.parse_pipeline()
        if self.peek().type != "EOF":
            raise FormulaError("SYNTAX_ERROR", f"多余的内容 {self.peek().value!r} (位置 {self.peek().pos})")
        return node

    def parse_pipeline(self) -> Node:
        node = self.parse_cmp()
        stages = []
        while self.at_op("|"):
            self.next()
            name_tok = self.peek()
            if name_tok.type != "IDENT":
                raise FormulaError("SYNTAX_ERROR", f"管道后应为函数名 (位置 {name_tok.pos})")
            self.next()
            if self.at_op("("):
                stages.append(self._parse_call_from_name(name_tok))
            else:
                # 无参数管道函数可省略括号:| TRIM ≡ | TRIM()
                stages.append(CallNode(name_tok.value.upper(), [], name_tok.pos))
        return PipeNode(node, stages) if stages else node

    def parse_cmp(self) -> Node:
        node = self.parse_add()
        while self.at_op("=", "==", "<>", "!=", "<", ">", "<=", ">="):
            op = self.next().value
            if op == "==":
                op = "="
            if op == "!=":
                op = "<>"
            node = BinOpNode(op, node, self.parse_add())
        return node

    def parse_add(self) -> Node:
        node = self.parse_mul()
        while self.at_op("+", "-"):
            op = self.next().value
            node = BinOpNode(op, node, self.parse_mul())
        return node

    def parse_mul(self) -> Node:
        node = self.parse_unary()
        while self.at_op("*", "/"):
            op = self.next().value
            node = BinOpNode(op, node, self.parse_unary())
        return node

    def parse_unary(self) -> Node:
        if self.at_op("-", "+"):
            op = self.next().value
            return UnaryNode(op, self.parse_unary())
        return self.parse_primary()

    def parse_primary(self) -> Node:
        tok = self.peek()

        if tok.type == "NUMBER":
            self.next()
            return NumNode(float(tok.value) if "." in tok.value else int(tok.value))

        if tok.type == "STRING":
            self.next()
            s = _unquote(tok.value)
            # "源名"!列名 — 引号形式的源引用(名称含空格/特殊字符时使用)
            if self.at_op("!"):
                self.next()
                col_tok = self.peek()
                if col_tok.type in ("STRING", "IDENT"):
                    self.next()
                    col = _unquote(col_tok.value) if col_tok.type == "STRING" else col_tok.value
                    return SrcRefNode(s, col, tok.pos)
                raise FormulaError("SYNTAX_ERROR", f"'!' 后应为列名 (位置 {col_tok.pos})")
            return StrNode(s)

        if tok.type == "FIELD":
            self.next()
            return FieldNode(tok.value[1:-1].strip(), tok.pos)

        if tok.type == "IDENT":
            self.next()
            ident = tok.value
            upper = ident.upper()
            if upper == "TRUE":
                return BoolNode(True)
            if upper == "FALSE":
                return BoolNode(False)
            if self.at_op("("):
                return self._parse_call_from_name(tok)
            # 源名!列名(裸形式)
            if self.at_op("!"):
                self.next()
                col_tok = self.peek()
                if col_tok.type in ("STRING", "IDENT"):
                    self.next()
                    col = _unquote(col_tok.value) if col_tok.type == "STRING" else col_tok.value
                    return SrcRefNode(ident.strip(), col.strip(), tok.pos)
                raise FormulaError("SYNTAX_ERROR",
                                   f"'!' 后应为列名 (位置 {col_tok.pos})")
            raise FormulaError(
                "SYNTAX_ERROR",
                f"无法识别的标识符 {ident!r}(引用字段请用 {{字段名}},引用数据源列请用 源名!列名)(位置 {tok.pos})")

        if self.at_op("("):
            self.next()
            node = self.parse_pipeline()
            self.expect_op(")")
            return node

        raise FormulaError("SYNTAX_ERROR", f"意外的符号 {tok.value or 'EOF'!r} (位置 {tok.pos})")

    def _parse_call_from_name(self, name_tok: Token) -> CallNode:
        self.expect_op("(")
        args = []
        if not self.at_op(")"):
            args.append(self.parse_pipeline())
            while self.at_op(","):
                self.next()
                args.append(self.parse_pipeline())
        self.expect_op(")")
        return CallNode(name_tok.value.upper(), args, name_tok.pos)


def _unquote(raw: str) -> str:
    """去除字符串字面量的引号,处理 \\" 和 \\\\ 转义"""
    body = raw[1:-1]
    return body.replace('\\"', '"').replace("\\\\", "\\")


# ── 数值/文本语义 ─────────────────────────────────────────

def num_lenient(val):
    """数值上下文转换:None/""→0;bool→1/0;数字串去 , % 后转换;失败返回 None"""
    if val is None or val == "":
        return 0
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return val
    return to_number(val)


def num_strict(val, what="值"):
    """数值上下文转换,失败抛 TYPE_MISMATCH"""
    n = num_lenient(val)
    if n is None:
        raise FormulaError("TYPE_MISMATCH", f"{what} 不是数值: {val!r}")
    return n


def as_text(val) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, float) and val == int(val) and abs(val) < 1e15:
        return str(int(val))
    return str(val)


def truthy(val) -> bool:
    """真值判定:bool 自身;数值 ≠0;字符串 TRUE/FALSE;空串为假"""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        s = val.strip().upper()
        if s == "FALSE" or s == "":
            return False
        return True
    return bool(val)


def round_half_up(x: float, digits: int):
    """Excel 语义的四舍五入(half away from zero,非 Python 的银行家舍入)。

    经 Decimal(repr(x)) 处理,规避二进制浮点误差
    (如 1.005 的 float 值实际 < 1.005,直接 floor 会舍成 1.00)。
    """
    from decimal import Decimal, ROUND_HALF_UP
    q = Decimal(1).scaleb(-digits)
    return float(Decimal(repr(x)).quantize(q, rounding=ROUND_HALF_UP))


# ── 函数规格 ──────────────────────────────────────────────

class FunctionSpec:
    __slots__ = ("impl", "min_args", "max_args", "doc")
    def __init__(self, impl, min_args, max_args, doc):
        self.impl = impl
        self.min_args = min_args
        self.max_args = max_args        # None = 不限
        self.doc = doc


# ── 引擎 ─────────────────────────────────────────────────

class FormulaEngine:
    """公式引擎:持有数据源集合,提供 compile(带缓存)/evaluate/种子解析"""

    def __init__(self, sources: Dict[str, DataSource]):
        self._sources = sources
        self._ast_cache: Dict[str, Node] = {}
        self._col_index: Dict[tuple, Dict[str, List[int]]] = {}
        self._functions = self._build_registry()

    # -- 对外接口 --

    def compile(self, formula: str) -> Node:
        if formula in self._ast_cache:
            return self._ast_cache[formula]
        ast = Parser(tokenize(formula)).parse()
        self._ast_cache[formula] = ast
        return ast

    def evaluate(self, formula: str, ctx: RowContext):
        if not formula or not formula.strip():
            return ""
        return self.eval_node(self.compile(formula), ctx)

    def parse_seed_formula(self, formula: str):
        """解析种子公式:顶层必须为 源!列 引用 + 可选管道。

        返回 (SrcRefNode, stages) 或抛 FormulaError。
        """
        ast = self.compile(formula)
        stages = []
        node = ast
        while isinstance(node, PipeNode):
            stages = node.stages + stages
            node = node.expr
        if not isinstance(node, SrcRefNode):
            raise FormulaError(
                "BAD_ARGS",
                f"种子公式必须为「数据源名!列名」(可加 | 管道),当前顶层不是源引用: {formula}")
        return node, stages

    def apply_pipe_stages(self, value, stages, ctx: RowContext):
        """对单个值依次应用管道函数(输入作为函数第一个参数)"""
        for stage in stages:
            value = self._call_function(stage, [value], ctx)
        return value

    # -- 求值 --

    def eval_node(self, node: Node, ctx: RowContext):
        if isinstance(node, (NumNode, StrNode, BoolNode)):
            return node.value

        if isinstance(node, FieldNode):
            if not ctx.has(node.name):
                raise FormulaError("UNDEFINED_FIELD",
                                   f"字段 '{node.name}' 未定义(可能拼写错误或需要调整字段顺序)")
            return ctx.get(node.name)

        if isinstance(node, SrcRefNode):
            raise FormulaError("INVALID_REF",
                               f"数据源引用 '{node.source}!{node.column}' 只能作为函数参数使用")

        if isinstance(node, UnaryNode):
            v = num_strict(self.eval_node(node.operand, ctx), "一元运算操作数")
            return -v if node.op == "-" else v

        if isinstance(node, BinOpNode):
            return self._eval_binop(node, ctx)

        if isinstance(node, PipeNode):
            value = self.eval_node(node.expr, ctx)
            for stage in node.stages:
                value = self._call_function(stage, [value], ctx)
            return value

        if isinstance(node, CallNode):
            return self._call_function(node, [], ctx)

        raise FormulaError("SYNTAX_ERROR", f"未知 AST 节点: {node!r}")

    def _eval_binop(self, node: BinOpNode, ctx: RowContext):
        op = node.op
        if op in ("=", "<>", "<", ">", "<=", ">="):
            return self._compare(op, self.eval_node(node.left, ctx),
                                 self.eval_node(node.right, ctx))

        left = self.eval_node(node.left, ctx)
        right = self.eval_node(node.right, ctx)

        if op == "+":
            ln, rn = num_lenient(left), num_lenient(right)
            if ln is not None and rn is not None:
                return ln + rn
            # 任一侧为非数值字符串 → 文本拼接
            return as_text(left) + as_text(right)

        ln = num_strict(left, "左操作数")
        rn = num_strict(right, "右操作数")
        if op == "-":
            return ln - rn
        if op == "*":
            return ln * rn
        if op == "/":
            if rn == 0:
                raise FormulaError("DIV_ZERO", f"除数为零: {as_text(left)} / {as_text(right)}")
            return ln / rn
        raise FormulaError("SYNTAX_ERROR", f"未知运算符 {op}")

    @staticmethod
    def _compare(op, a, b):
        an, bn = num_lenient(a), num_lenient(b)
        if an is not None and bn is not None and not (
                isinstance(a, str) and isinstance(b, str) and an == 0 and bn == 0):
            x, y = float(an), float(bn)
        else:
            x, y = as_text(a), as_text(b)
        if op == "=":
            return x == y
        if op == "<>":
            return x != y
        if op == "<":
            return x < y
        if op == ">":
            return x > y
        if op == "<=":
            return x <= y
        return x >= y

    # -- 函数调用 --

    def _call_function(self, call: CallNode, prefix_args: list, ctx: RowContext):
        spec = self._functions.get(call.name)
        if not spec:
            raise FormulaError("UNKNOWN_FUNCTION", f"不支持的函数: {call.name}")
        # 惰性求值函数(IF/IFERROR/AND/OR)自己 eval 参数
        if getattr(spec.impl, "lazy", False):
            return spec.impl(self, call, ctx)
        args = list(prefix_args) + [self.eval_node(a, ctx) for a in call.args]
        self._check_argc(call.name, spec, len(args))
        return spec.impl(self, args, ctx)

    @staticmethod
    def _check_argc(name, spec, n):
        if n < spec.min_args or (spec.max_args is not None and n > spec.max_args):
            lo = spec.min_args
            hi = spec.max_args if spec.max_args is not None else "∞"
            raise FormulaError("BAD_ARGS", f"{name} 需要 {lo}~{hi} 个参数,得到 {n} 个")

    # -- 数据源/索引 --

    def _source(self, name: str) -> DataSource:
        src = self._sources.get(name)
        if not src:
            raise FormulaError("SOURCE_NOT_FOUND", f"数据源 '{name}' 不存在")
        src.ensure_loaded()
        return src

    def _column(self, src: DataSource, ref: str) -> str:
        col = src.find_column(ref)
        if not col:
            preview = ", ".join(src.columns()[:8])
            raise FormulaError("COLUMN_NOT_FOUND",
                               f"数据源 '{src.name}' 中找不到列 '{ref}'(可用列: {preview}…)")
        return col

    def _index(self, src: DataSource, col: str) -> Dict[str, List[int]]:
        """(源, 列) 哈希索引 {str(值): [行号]},惰性构建"""
        key = (id(src), col)
        idx = self._col_index.get(key)
        if idx is None:
            idx = {}
            for i, row in enumerate(src.rows()):
                v = row.get(col)
                if v is not None:
                    idx.setdefault(str(v), []).append(i)
            self._col_index[key] = idx
        return idx

    def _resolve_ref(self, node: Node) -> tuple:
        """参数节点 → (DataSource, 列名);非源引用则报错"""
        if not isinstance(node, SrcRefNode):
            raise FormulaError("BAD_ARGS", "该参数必须是「数据源名!列名」形式的引用")
        src = self._source(node.source)
        col = self._column(src, node.column)
        return src, col

    def _same_source(self, *refs: tuple) -> None:
        """校验多个 (源, 列) 引用来自同一数据源"""
        first = refs[0][0]
        for src, col in refs[1:]:
            if src is not first:
                raise FormulaError(
                    "BAD_ARGS",
                    f"条件聚合函数的所有列必须来自同一数据源('{src.name}' ≠ '{first.name}')。"
                    "跨源统计请先将数据合并或使用透视数据源")

    # ── 函数注册表 ─────────────────────────────────────────

    def _build_registry(self) -> Dict[str, FunctionSpec]:
        F = {}

        def reg(name, min_args, max_args, doc):
            def deco(fn):
                F[name] = FunctionSpec(fn, min_args, max_args, doc)
                return fn
            return deco

        # -- 查找 --
        # VLOOKUP/LOOKUPI 需要拿到"未求值"的引用参数节点,注册为 lazy 形式

        def _vlookup_impl(self, call, ctx):
            if len(call.args) not in (3, 4):
                raise FormulaError("BAD_ARGS", "VLOOKUP 需要3个参数(查找值, 源!查找列, 返回列)")
            val = self.eval_node(call.args[0], ctx)
            src, lookup_col = self._resolve_ref(call.args[1])
            ret_ref = call.args[2]
            # 返回列:列名/列字母,或数字序号(v1 兼容)
            if isinstance(ret_ref, NumNode):
                idx = int(ret_ref.value) - 1
                cols = src.columns()
                if not (0 <= idx < len(cols)):
                    raise FormulaError("COLUMN_NOT_FOUND",
                                       f"返回列序号 {idx + 1} 超出范围(共 {len(cols)} 列)")
                ret_col = cols[idx]
            else:
                ret_node = ret_ref
                if isinstance(ret_node, StrNode):
                    ret_col = self._column(src, ret_node.value)
                elif isinstance(ret_node, SrcRefNode):
                    ret_col = self._column(src, ret_node.column)
                else:
                    raise FormulaError("BAD_ARGS", "VLOOKUP 第3参数应为列名或列序号")
            if len(call.args) == 4:
                raise FormulaError(
                    "BAD_ARGS",
                    "v2 的 VLOOKUP 仅支持精确匹配(默认),第4参数不再使用;如需容错请用 IFERROR")
            for i in self._index(src, lookup_col).get(str(val), []):
                return src.rows()[i].get(ret_col)
            raise FormulaError("NOT_FOUND",
                               f"VLOOKUP: '{val}' 在 {src.name}!{lookup_col} 中无匹配")
        F["VLOOKUP"] = FunctionSpec(_vlookup_impl, 3, 4, "VLOOKUP(查找值, 源!查找列, 返回列) — 精确匹配")
        F["VLOOKUP"].impl.lazy = True

        @reg("LOOKUPI", 3, 3, "LOOKUPI(查找值, 源!查找列, 源!返回列) — 包含匹配,跳过返回值为空的行")
        def _lookupi(self, call, ctx):
            lookup_val = as_text(self.eval_node(call.args[0], ctx))
            if not lookup_val:
                return ""
            src, lookup_col = self._resolve_ref(call.args[1])
            rsrc, ret_col = self._resolve_ref(call.args[2])
            self._same_source((src, lookup_col), (rsrc, ret_col))
            for row in src.rows():
                if lookup_val in as_text(row.get(lookup_col)):
                    ret = row.get(ret_col)
                    if ret is not None and str(ret).strip():
                        return ret
            return ""
        F["LOOKUPI"].impl.lazy = True

        # -- 条件聚合 --

        def _match_rows(self, pairs):
            """pairs: [((src,col), criteria_value), ...] — 第一对用索引,其余逐行过滤"""
            (src0, col0), cv0 = pairs[0]
            rows = src0.rows()
            cand = [rows[i] for i in self._index(src0, col0).get(str(cv0), [])]
            for (s, c), cv in pairs[1:]:
                cand = [r for r in cand if str(r.get(c)) == str(cv)]
            return cand

        def _parse_agg_args(self, call, ctx, name, min_args):
            """通用解析:args = [求和/值列引用, 条件列引用, 条件值, ...](SUMIF 为 条件列,条件值,求和列)"""
            if len(call.args) < min_args or (len(call.args) - 1) % 2 != 0:
                raise FormulaError("BAD_ARGS", f"{name} 参数形式错误(值列引用 + 条件列/条件值成对出现)")
            if name in ("SUMIF", "AVERAGEIF"):
                # SUMIF(条件列, 条件, 求和列) — Excel 顺序
                crit_ref = self._resolve_ref(call.args[0])
                criteria = self.eval_node(call.args[1], ctx)
                val_ref = self._resolve_ref(call.args[2])
                pairs = [(crit_ref, criteria)]
                rest = call.args[3:]
                if rest:
                    raise FormulaError("BAD_ARGS", f"{name} 仅支持单一条件,多条件请用 {'SUMIFS' if name == 'SUMIF' else 'AVERAGEIFS'}")
            else:
                # SUMIFS/MAXIFS/MINIFS(值列, 条件列1, 条件值1, ...)
                val_ref = self._resolve_ref(call.args[0])
                pairs = []
                for i in range(1, len(call.args), 2):
                    ref = self._resolve_ref(call.args[i])
                    cv = self.eval_node(call.args[i + 1], ctx)
                    pairs.append((ref, cv))
            return val_ref, pairs

        def make_agg(name, combine):
            def impl(self, call, ctx):
                val_ref, pairs = _parse_agg_args(self, call, ctx, name,
                                                 3 if name in ("SUMIF", "AVERAGEIF") else 3)
                all_refs = [val_ref] + [p[0] for p in pairs]
                self._same_source(*all_refs)
                rows = _match_rows(self, pairs)
                vals = [to_number(r.get(val_ref[1])) for r in rows]
                vals = [v for v in vals if v is not None]
                return combine(vals)
            impl.lazy = True
            return impl

        F["SUMIF"] = FunctionSpec(make_agg("SUMIF", lambda vv: sum(vv)), 3, 3,
                                  "SUMIF(源!条件列, 条件, 源!求和列) — 同一数据源")
        F["SUMIFS"] = FunctionSpec(make_agg("SUMIFS", lambda vv: sum(vv)), 3, None,
                                   "SUMIFS(源!求和列, 源!条件列1, 条件1, ...) — 多条件求和")
        F["AVERAGEIF"] = FunctionSpec(make_agg("AVERAGEIF",
                                               lambda vv: (sum(vv) / len(vv)) if vv else None), 3, 3,
                                      "AVERAGEIF(源!条件列, 条件, 源!值列) — 无匹配返回空")
        F["MAXIFS"] = FunctionSpec(make_agg("MAXIFS", lambda vv: max(vv) if vv else None), 3, None,
                                   "MAXIFS(源!值列, 源!条件列, 条件, ...) — 无匹配返回空")
        F["MINIFS"] = FunctionSpec(make_agg("MINIFS", lambda vv: min(vv) if vv else None), 3, None,
                                   "MINIFS(源!值列, 源!条件列, 条件, ...) — 无匹配返回空")

        @reg("COUNTIF", 2, 2, "COUNTIF(源!条件列, 条件) — 计数")
        def _countif(self, call, ctx):
            src, col = self._resolve_ref(call.args[0])
            criteria = self.eval_node(call.args[1], ctx)
            return len(self._index(src, col).get(str(criteria), []))
        F["COUNTIF"].impl.lazy = True

        # -- 数学 --

        @reg("ROUND", 1, 2, "ROUND(数值, 位数=0) — 四舍五入(half away from zero,Excel 语义)")
        def _round(self, args, ctx):
            n = num_strict(args[0], "ROUND 数值")
            d = int(num_strict(args[1], "ROUND 位数")) if len(args) >= 2 else 0
            return round_half_up(float(n), d)

        @reg("ABS", 1, 1, "ABS(数值) — 绝对值")
        def _abs(self, args, ctx):
            return abs(num_strict(args[0], "ABS 数值"))

        @reg("SUM", 1, None, "SUM(值1, 值2, ...) — 求和")
        def _sum(self, args, ctx):
            return sum(num_strict(a, "SUM 参数") for a in args)

        @reg("AVG", 1, None, "AVG(值1, 值2, ...) — 平均")
        def _avg(self, args, ctx):
            return sum(num_strict(a, "AVG 参数") for a in args) / len(args)

        @reg("MIN", 1, None, "MIN(值1, ...) / MAX(值1, ...)")
        def _min(self, args, ctx):
            return min(num_strict(a, "MIN 参数") for a in args)

        @reg("MAX", 1, None, "MAX(值1, ...)")
        def _max(self, args, ctx):
            return max(num_strict(a, "MAX 参数") for a in args)

        @reg("COUNT", 1, None, "COUNT(值1, ...) — 参数个数(非空)")
        def _count(self, args, ctx):
            return sum(1 for a in args if a is not None and a != "")

        # -- 文本 --

        @reg("CONCATENATE", 1, None, "CONCATENATE(值1, ...) — 拼接为文本")
        def _concatenate(self, args, ctx):
            return "".join(as_text(a) for a in args)

        @reg("LEN", 1, 1, "LEN(文本) — 字符数")
        def _len(self, args, ctx):
            return len(as_text(args[0]))

        @reg("TRIM", 1, 1, "TRIM(文本) — 去首尾空白(适合管道)")
        def _trim(self, args, ctx):
            return as_text(args[0]).strip()

        @reg("UPPER", 1, 1, "UPPER(文本) — 大写")
        def _upper(self, args, ctx):
            return as_text(args[0]).upper()

        @reg("LOWER", 1, 1, "LOWER(文本) — 小写")
        def _lower(self, args, ctx):
            return as_text(args[0]).lower()

        @reg("SEARCH", 2, 2, "SEARCH(找什么, 在哪找) — 返回位置(1起),找不到返回 0(与 Excel #VALUE! 不同)")
        def _search(self, args, ctx):
            find_text = as_text(args[0])
            within = as_text(args[1])
            if not find_text:
                return 0
            idx = within.find(find_text)
            return idx + 1 if idx >= 0 else 0

        @reg("SPLIT", 3, 3, 'SPLIT(文本, 分隔符, 索引) — 取分割后第索引段(0起),越界返回空')
        def _split(self, args, ctx):
            value = as_text(args[0])
            sep = as_text(args[1])
            idx = int(num_strict(args[2], "SPLIT 索引"))
            parts = value.split(sep)
            if 0 <= idx < len(parts):
                return parts[idx].strip()
            return ""

        # -- 流程 --

        def _if_impl(self, call, ctx):
            if len(call.args) != 3:
                raise FormulaError("BAD_ARGS", "IF 需要3个参数: IF(条件, 真值, 假值)")
            cond = self.eval_node(call.args[0], ctx)
            return self.eval_node(call.args[1] if truthy(cond) else call.args[2], ctx)
        _if_impl.lazy = True
        F["IF"] = FunctionSpec(_if_impl, 3, 3, "IF(条件, 真值, 假值) — 条件判断")

        def _iferror_impl(self, call, ctx):
            if len(call.args) != 2:
                raise FormulaError("BAD_ARGS", "IFERROR 需要2个参数: IFERROR(表达式, 兜底值)")
            try:
                return self.eval_node(call.args[0], ctx)
            except FormulaError:
                return self.eval_node(call.args[1], ctx)
        _iferror_impl.lazy = True
        F["IFERROR"] = FunctionSpec(_iferror_impl, 2, 2,
                                    "IFERROR(表达式, 兜底值) — 表达式出错时返回兜底值(如 VLOOKUP 未命中)")

        def _and_impl(self, call, ctx):
            return all(truthy(self.eval_node(a, ctx)) for a in call.args)
        _and_impl.lazy = True
        F["AND"] = FunctionSpec(_and_impl, 1, None, "AND(条件1, ...) — 全部为真")

        def _or_impl(self, call, ctx):
            return any(truthy(self.eval_node(a, ctx)) for a in call.args)
        _or_impl.lazy = True
        F["OR"] = FunctionSpec(_or_impl, 1, None, "OR(条件1, ...) — 任一为真")

        # -- 序列 --

        @reg("SEQ", 1, 1, 'SEQ(起始值) — 按行号自增末尾数字并保持位数(如 "A-001"→"A-002")')
        def _seq(self, args, ctx):
            start = as_text(args[0])
            row_idx = ctx.row_index
            m = re.search(r"(\d+)$", start)
            if not m:
                return start
            prefix = start[:m.start()]
            num_str = m.group(1)
            width = len(num_str)
            return f"{prefix}{str(int(num_str) + row_idx).zfill(width)}"

        return F

    # -- 帮助数据(UI 函数列表用)--

    def function_docs(self) -> List[dict]:
        return [
            {"name": name, "signature": spec.doc}
            for name, spec in sorted(self._functions.items())
        ]
