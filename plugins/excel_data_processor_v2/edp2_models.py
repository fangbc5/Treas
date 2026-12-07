"""v2 数据层 — DataSource 抽象、ExcelSource、PivotView、加载缓存

与 v1 的差异:
- DataSource 成为抽象基类,Excel 只是其中一种实现(未来可扩展 CSV/SQLite)
- 解析结果按 (path, mtime, size, sheet, header_row) 进程级缓存,预览→导出不重读
- 透视(PivotView)作为派生视图,不修改底层数据
- 模块名带 edp2_ 前缀,避免与 v1 插件的 models 模块在 sys.path 上冲突
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


# ── 配置对象 ──────────────────────────────────────────────

@dataclass
class FieldConfig:
    """字段配置(对应模板的一个表头列)"""
    name: str
    value_type: str = "text"       # text / integer / float
    precision: int = 2             # float 时的精度
    formula: str = ""              # 取值逻辑(表达式,可含管道)
    enabled: bool = True           # 禁用列不参与计算和输出,但保留列占位


@dataclass
class SeedConfig:
    """种子配置(独立于字段,单source of truth)"""
    field: str = ""                # 种子字段名(必须是模板字段之一)
    formula: str = ""              # 数据源名!列名 [| 管道函数]*
    dedup: bool = True             # 提取时是否去重


@dataclass
class PivotConfig:
    """数据透视配置"""
    row_field: str = ""
    value_field: str = ""
    agg_func: str = "sum"          # sum/count/avg/max/min
    filter_field: str = ""
    filter_value: str = ""


# ── 数值工具 ──────────────────────────────────────────────

def to_number(val):
    """宽松数值转换,失败返回 None(不去逗号/百分号,与 Excel 文本数字习惯一致)"""
    if val is None:
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return val
    try:
        s = str(val).strip().replace(",", "").replace("%", "")
        if not s:
            return None
        if "." in s:
            return float(s)
        return int(s)
    except (ValueError, TypeError):
        return None


def col_letter_to_index(letters: str) -> int:
    """A→0, B→1, ... AA→26"""
    result = 0
    for ch in letters.upper():
        result = result * 26 + (ord(ch) - ord("A") + 1)
    return result - 1


# ── DataSource 抽象 ───────────────────────────────────────

class DataSource(ABC):
    """数据源接口:公式引擎只依赖此接口"""

    name: str = ""

    @abstractmethod
    def columns(self) -> List[str]:
        """列名列表(按原始顺序)"""

    @abstractmethod
    def rows(self) -> List[dict]:
        """数据行 [{列名: 值}, ...](已加载)"""

    @abstractmethod
    def ensure_loaded(self):
        """确保数据已解析(幂等,带缓存)"""

    def find_column(self, ref: str) -> Optional[str]:
        """解析列引用:列字母(A/B/AA)或列名,返回规范列名;找不到返回 None"""
        ref = ref.strip()
        if not ref:
            return None
        cols = self.columns()
        # 1. 列字母(≤3个纯字母)→ 按位置
        if len(ref) <= 3 and ref.isalpha():
            idx = col_letter_to_index(ref)
            if 0 <= idx < len(cols):
                return cols[idx]
        # 2. 列名精确匹配
        if ref in cols:
            return ref
        # 3. 去空白后匹配
        stripped = {c.strip(): c for c in cols}
        return stripped.get(ref)


# ── Excel 源 ──────────────────────────────────────────────

class ExcelSource(DataSource):
    """Excel 数据源,解析结果进程级缓存(按 path/mtime/size/sheet/header_row)"""

    # 类级缓存:{cache_key: (columns, rows)}
    _parse_cache: Dict[tuple, Tuple[List[str], List[dict]]] = {}

    def __init__(self, name: str, file_path: str, sheet_name: str = "",
                 header_row: int = 1):
        self.name = name
        self.file_path = file_path
        self.sheet_name = sheet_name
        self.header_row = max(1, header_row)
        self._columns: List[str] = []
        self._rows: List[dict] = []

    # -- 加载 --

    def ensure_loaded(self):
        key = self._cache_key()
        if key is None:
            return
        cached = ExcelSource._parse_cache.get(key)
        if cached is not None:
            self._columns, self._rows = cached
            return
        self._parse()
        ExcelSource._parse_cache[key] = (self._columns, self._rows)

    def _cache_key(self) -> Optional[tuple]:
        import os
        try:
            st = os.stat(self.file_path)
        except OSError:
            return None
        return (self.file_path, st.st_mtime_ns, st.st_size,
                self.sheet_name, self.header_row)

    def _parse(self):
        rows = self._read_rows(read_only=True)
        # read_only 模式对某些 xlsx 兼容性差(只读到极少行列),回退普通模式
        if not rows or len(rows) <= 1 or (rows and len(rows[0]) <= 1):
            rows = self._read_rows(read_only=False)
        if not rows:
            self._columns, self._rows = [], []
            return
        header_idx = self.header_row - 1
        if header_idx >= len(rows):
            self._columns, self._rows = [], []
            return
        header = rows[header_idx]
        columns = []
        for i, c in enumerate(header):
            # 空表头用占位名:保留列位置完整性,列字母(A/B/AC)与序号引用仍然可用;
            # 占位名不会与真实列名冲突(真实列名引用不受影响)
            name = str(c).strip() if c is not None else ""
            columns.append(name if name else f"__列{i+1}__")
        data_rows = []
        for row in rows[header_idx + 1:]:
            if all(v is None for v in row):
                continue
            record = {}
            for i, col in enumerate(columns):
                record[col] = row[i] if i < len(row) else None
            data_rows.append(record)
        self._columns = columns
        self._rows = data_rows

    def _read_rows(self, read_only: bool):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(self.file_path, data_only=True, read_only=read_only)
            ws = wb[self.sheet_name] if self.sheet_name else wb.active
            rows = list(ws.iter_rows(values_only=True))
            wb.close()
            return rows
        except Exception:
            return []

    # -- 接口 --

    def columns(self) -> List[str]:
        self.ensure_loaded()
        return self._columns

    def rows(self) -> List[dict]:
        self.ensure_loaded()
        return self._rows

    @classmethod
    def clear_cache(cls):
        """清空进程级解析缓存(测试用)"""
        cls._parse_cache.clear()


# ── 透视视图 ──────────────────────────────────────────────

class PivotView(DataSource):
    """透视数据源:对底层数据源按 (行字段, 值字段, 聚合) 分组,可选筛选"""

    _AGG_FUNCS = ("sum", "count", "avg", "max", "min")

    def __init__(self, name: str, base: DataSource, pivot: PivotConfig):
        self.name = name
        self.base = base
        self.pivot = pivot
        self._columns: List[str] = []
        self._rows: List[dict] = []
        self._loaded_key = None

    def ensure_loaded(self):
        self.base.ensure_loaded()
        # 基础数据或透视配置变化时重算
        key = (len(self.base.rows()), self.pivot)
        if self._loaded_key == key:
            return
        self._build()
        self._loaded_key = key

    def _build(self):
        p = self.pivot
        groups: Dict[object, list] = {}
        order: List[object] = []
        for row in self.base.rows():
            key = row.get(p.row_field)
            if key is None:
                continue
            if p.filter_field and p.filter_value:
                fv = row.get(p.filter_field)
                if str(fv) != str(p.filter_value):
                    continue
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(to_number(row.get(p.value_field)))

        agg = (p.agg_func or "sum").lower()
        if agg not in self._AGG_FUNCS:
            agg = "sum"
        result = []
        for key in order:
            vv = [v for v in groups[key] if v is not None]
            if agg == "count":
                av = len(vv)
            elif agg == "avg":
                av = sum(vv) / len(vv) if vv else 0
            elif agg == "max":
                av = max(vv) if vv else 0
            elif agg == "min":
                av = min(vv) if vv else 0
            else:
                av = sum(vv)
            result.append({p.row_field: key, p.value_field: av})

        self._columns = [p.row_field, p.value_field]
        self._rows = result

    def columns(self) -> List[str]:
        self.ensure_loaded()
        return self._columns

    def rows(self) -> List[dict]:
        self.ensure_loaded()
        return self._rows


# ── 行上下文 ──────────────────────────────────────────────

class RowContext:
    """单行求值上下文:字段值 + 行号(从0起,供 SEQ 使用)

    与 v1 差异:row_index 是显式属性,不再以 "_row_index" 魔法键混进字段值,
    输出行因此只包含真实字段。
    """

    def __init__(self, row_index: int = 0):
        self.values: dict = {}
        self.row_index = row_index

    def get(self, name: str):
        return self.values.get(name)

    def set(self, name: str, value):
        self.values[name] = value

    def has(self, name: str) -> bool:
        return name in self.values
