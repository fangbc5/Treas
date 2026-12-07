"""v2 执行层 — 种子提取、流水线执行、类型化输出

与 v1 的差异(DESIGN.md §3/§5):
- 中间计算保留原生类型(数值保持数值),类型转换推迟到写输出,
  避免 v1 中"先转字符串再被后续字段 parse 回来"的精度/语义损耗
- 行错误结构化(RowError: 行号/字段/错误码/消息),不再拼字符串
- 输出格式按字段类型:text→"@",integer→"0",float→按精度,v1 一刀切 "@"
- 支持 should_cancel 取消
"""

import shutil
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from openpyxl import load_workbook

from edp2_models import DataSource, FieldConfig, RowContext, to_number
from edp2_engine import FormulaEngine, FormulaError, round_half_up


# ── 模板 ──────────────────────────────────────────────────

def read_template_headers(template_path: str) -> List[str]:
    """读取模板第一个工作表第一行表头(遇空截断)"""
    wb = load_workbook(template_path, read_only=True)
    try:
        ws = wb.active
        headers = []
        for cell in next(ws.iter_rows(min_row=1, max_row=1, values_only=True)):
            if cell is None or str(cell).strip() == "":
                break
            headers.append(str(cell).strip())
        return headers
    finally:
        wb.close()


# ── 种子提取 ──────────────────────────────────────────────

@dataclass
class SeedExtraction:
    values: List[object]
    message: str
    error: Optional[str] = None


def extract_seed_values(sources: Dict[str, DataSource], formula: str,
                        dedup: bool = True) -> SeedExtraction:
    """解析种子公式(源!列 [| 管道])并提取值。

    公式语法与普通字段完全一致(统一 DSL),管道函数逐值应用。
    """
    if not formula.strip():
        return SeedExtraction([], "", error="种子公式为空,请填写「数据源名!列名」")
    engine = FormulaEngine(sources)
    try:
        ref, stages = engine.parse_seed_formula(formula)
    except FormulaError as e:
        return SeedExtraction([], "", error=e.message)

    src = sources.get(ref.source)
    if src is None:
        return SeedExtraction([], "", error=f"数据源 '{ref.source}' 不存在")
    col = src.find_column(ref.column)
    if not col:
        preview = ", ".join(src.columns()[:8])
        return SeedExtraction([], "",
                              error=f"数据源 '{ref.source}' 中找不到列 '{ref.column}'(可用列: {preview}…)")
    src.ensure_loaded()

    values: List[object] = []
    seen = set()
    for row in src.rows():
        v = row.get(col)
        if v is None:
            continue
        if stages:
            try:
                v = engine.apply_pipe_stages(v, stages, RowContext())
            except FormulaError as e:
                return SeedExtraction([], "", error=f"种子管道执行失败: {e.message}")
            if v is None or str(v).strip() == "":
                continue
        if dedup:
            key = str(v)
            if key in seen:
                continue
            seen.add(key)
        values.append(v)

    tag = "去重后" if dedup else "全部"
    pipe_tag = "(含管道)" if stages else ""
    msg = f"从「{ref.source}」的「{col}」列提取 {len(values)} 个值({tag}{pipe_tag})"
    return SeedExtraction(values, msg)


# ── 流水线 ────────────────────────────────────────────────

@dataclass
class RowError:
    row_number: int          # 1 起的输出行号
    seed_value: object
    field: str
    code: str                # FormulaError.code
    message: str

    def __str__(self):
        return f"第{self.row_number}行({self.seed_value}) 字段'{self.field}': [{self.code}] {self.message}"


def execute_pipeline(
    fields: List[FieldConfig],
    sources: Dict[str, DataSource],
    seed_values: List[object],
    seed_field: str,
    on_progress: Optional[Callable[[int, int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> Tuple[List[dict], List[RowError]]:
    """执行流水线,生成所有输出行。

    种子字段直接写入种子值;其余启用字段按声明顺序求值(可引用前序字段);
    单字段失败记录 RowError 并置空,不中断整体执行。

    Returns:
        (rows, errors) — rows: [{字段名: 原生值}],errors: [RowError]
    """
    engine = FormulaEngine(sources)
    for src in sources.values():
        src.ensure_loaded()

    result_rows: List[dict] = []
    errors: List[RowError] = []
    total = len(seed_values)

    for i, seed_val in enumerate(seed_values):
        if should_cancel and should_cancel():
            break
        ctx = RowContext(row_index=i)
        if seed_field:
            ctx.set(seed_field, seed_val)

        for field in fields:
            if not field.enabled:
                continue
            if field.name == seed_field:
                continue
            if not field.formula.strip():
                ctx.set(field.name, "")
                continue
            try:
                value = engine.evaluate(field.formula, ctx)
                ctx.set(field.name, value)
            except FormulaError as e:
                errors.append(RowError(i + 1, seed_val, field.name, e.code, e.message))
                ctx.set(field.name, "")

        result_rows.append(dict(ctx.values))

        if on_progress and (i % 10 == 0 or i == total - 1):
            on_progress(i + 1, total)

    return result_rows, errors


# ── 类型化输出 ────────────────────────────────────────────

def format_value(value, value_type: str, precision: int):
    """按字段类型转换为单元格写入值(与 Excel number_format 配合)。

    数值上下文:空/空串→None(空单元格);非数值文本→原样文本。
    """
    if value is None or value == "":
        return None
    if value_type == "integer":
        n = to_number(value)
        if n is None:
            return str(value)
        return int(round_half_up(float(n), 0))
    if value_type == "float":
        n = to_number(value)
        if n is None:
            return str(value)
        return round_half_up(float(n), precision)
    return str(value)


def number_format_for(value_type: str, precision: int) -> str:
    if value_type == "integer":
        return "0"
    if value_type == "float":
        return "0" if precision == 0 else "0." + "0" * precision
    return "@"


def write_output(
    template_path: str,
    output_path: str,
    fields: List[FieldConfig],
    rows: List[dict],
):
    """复制模板并从第2行写入数据。

    - 列严格按模板/字段顺序对齐;禁用列写空(占位防错位)
    - text 列写文本 + "@";integer/float 列写数值 + 数字格式(见 DESIGN.md §5)
    """
    shutil.copy2(template_path, output_path)
    wb = load_workbook(output_path)
    try:
        ws = wb.active
        for row_idx, row_data in enumerate(rows, start=2):
            for col_idx, field in enumerate(fields, start=1):
                cell = ws.cell(row=row_idx, column=col_idx)
                if field.enabled:
                    raw = row_data.get(field.name, "")
                    cell.value = format_value(raw, field.value_type, field.precision)
                    cell.number_format = number_format_for(field.value_type, field.precision)
                else:
                    cell.value = None
                    cell.number_format = "@"
        wb.save(output_path)
    finally:
        wb.close()
