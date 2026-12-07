"""测试配置:sys.path 注入 + xlsx fixture 工厂

路径说明:
- 仓库根:widget 导入 src.core.plugin_base 需要
- 插件目录:导入 edp2_* 模块
- plugins/.site-packages:运行时由 DependencyManager 注入的 vendored 依赖(openpyxl),
  测试环境下手动注入同一目录
"""

import os
import sys

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PLUGIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SITE_PKGS = os.path.join(REPO_ROOT, "plugins", ".site-packages")

for p in (REPO_ROOT, PLUGIN_DIR, SITE_PKGS):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture
def make_xlsx(tmp_path):
    """xlsx 工厂:make_xlsx('名', {'表头': [行], ...}, header_row=1) → 路径"""
    from openpyxl import Workbook

    def _make(name, sheets, header_row=1):
        wb = Workbook()
        wb.remove(wb.active)
        for sheet, rows in sheets.items():
            ws = wb.create_sheet(title=sheet)
            for _ in range(header_row - 1):
                ws.append([])
            for row in rows:
                ws.append(list(row))
        path = tmp_path / name
        wb.save(path)
        wb.close()
        return str(path)

    return _make


@pytest.fixture
def clean_source_cache():
    """每个用例清空 ExcelSource 解析缓存,保证隔离"""
    from edp2_models import ExcelSource
    ExcelSource.clear_cache()
    yield
    ExcelSource.clear_cache()
