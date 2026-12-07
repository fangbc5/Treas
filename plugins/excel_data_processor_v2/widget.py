"""Excel 数据处理 v2 插件 - 主界面

基于 v1 结构改造(差异见 DESIGN.md §6):
- 种子从字段勾选列改为独立配置栏(单一 source of truth)
- 字段固定模板列序(移除上移/下移 —— v1 允许移动导致输出列与模板表头错位,属缺陷)
- 公式支持统一管道语法;函数插入下拉
- 配置含数据源与模板信息;加载时指纹校验
- 导出可取消
"""

import json
import os
import sys
import threading

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QWidget, QFileDialog,
    QTableWidget, QTableWidgetItem, QTabWidget, QHeaderView,
    QMessageBox, QInputDialog, QLabel, QListWidget, QListWidgetItem,
    QDialog, QDialogButtonBox, QLineEdit, QSizePolicy,
)

from qfluentwidgets import (
    PushButton, PrimaryPushButton, CaptionLabel, TitleLabel,
    SubtitleLabel, InfoBar, InfoBarPosition, ComboBox, LineEdit,
    CheckBox, TextEdit, ProgressBar,
)

_plugin_dir = os.path.dirname(os.path.abspath(__file__))
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)

from src.core.plugin_base import PluginBase

from edp2_models import FieldConfig, PivotConfig, ExcelSource, PivotView, DataSource
from edp2_engine import FormulaEngine, FormulaError, round_half_up
from edp2_processor import (
    read_template_headers, extract_seed_values, execute_pipeline,
    write_output, format_value, number_format_for,
)
import edp2_config as cfg


class PipelineWorker(QThread):
    """后台执行流水线(支持取消)"""
    progress = pyqtSignal(int, int)
    finished_ok = pyqtSignal(list, list, bool)   # rows, errors, cancelled
    error = pyqtSignal(str)

    def __init__(self, fields, sources, seed_values, seed_field):
        super().__init__()
        self._fields = fields
        self._sources = sources
        self._seed_values = seed_values
        self._seed_field = seed_field
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        try:
            rows, errors = execute_pipeline(
                self._fields, self._sources, self._seed_values, self._seed_field,
                on_progress=lambda c, t: self.progress.emit(c, t),
                should_cancel=self._cancel.is_set,
            )
            self.finished_ok.emit(rows, errors, self._cancel.is_set())
        except Exception as e:
            self.error.emit(str(e))


class ExcelDataProcessorV2Widget(PluginBase):
    plugin_id = "excel_data_processor_v2"
    plugin_name = "Excel 数据处理 v2"
    plugin_version = "2.0.0"
    plugin_description = "标准化版:统一 DSL(管道语法)、严格错误模型、哈希索引、自包含配置"
    plugin_icon = "TABLE"

    def __init__(self, parent=None):
        super().__init__(parent)
        self._template_path = ""
        self._original_headers = []
        self._fields = []            # List[FieldConfig],固定模板列序
        self._data_sources = {}      # {名称: DataSource}
        self._seed_values = []
        self._current_config_name = ""
        self._config_snapshot = ""
        self._worker = None
        self._init_ui()

    # ══════════════════ UI 骨架 ══════════════════

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(TitleLabel("📊 Excel 数据处理 v2"))

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._init_template_tab()
        self._init_fields_tab()
        self._init_source_tab()
        self._init_run_tab()
        self._init_help_tab()
        layout.addWidget(self._tabs)

    # ── Tab 1: 模板 ──

    def _init_template_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setSpacing(10)
        lay.addWidget(SubtitleLabel("1️⃣ 选择输出模板"))
        row = QHBoxLayout()
        self._template_label = CaptionLabel("未选择模板文件")
        row.addWidget(self._template_label, 1)
        btn = PushButton("📂 选择模板")
        btn.clicked.connect(self._pick_template)
        row.addWidget(btn)
        lay.addLayout(row)

        self._template_headers_view = TextEdit()
        self._template_headers_view.setReadOnly(True)
        self._template_headers_view.setPlaceholderText("选择模板后,表头字段将显示在这里...")
        lay.addWidget(self._template_headers_view, 1)
        self._tabs.addTab(tab, "📋 输出模板")

    def _pick_template(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Excel 模板", "", "Excel 文件 (*.xlsx *.xlsm)")
        if not path:
            return
        try:
            headers = read_template_headers(path)
            if not headers:
                InfoBar.error("读取失败", "模板第一行没有表头", parent=self,
                              duration=3000, position=InfoBarPosition.TOP)
                return
            self._template_path = path
            self._original_headers = headers
            self._template_label.setText(f"📄 {os.path.basename(path)} ({len(headers)} 个字段)")
            self._template_headers_view.setPlainText(
                f"模板文件: {path}\n共 {len(headers)} 个字段:\n\n"
                + "\n".join(f"  {i+1}. {h}" for i, h in enumerate(headers)))
            self._rebuild_fields(headers)
        except Exception as e:
            InfoBar.error("读取失败", str(e), parent=self,
                          duration=3000, position=InfoBarPosition.TOP)

    def _rebuild_fields(self, headers):
        self._fields = [FieldConfig(name=h) for h in headers]
        self._refresh_fields_table()
        self._refresh_seed_field_combo()

    # ── Tab 2: 字段配置 ──

    def _init_fields_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setSpacing(8)
        lay.addWidget(SubtitleLabel("2️⃣ 种子与字段配置"))
        lay.addWidget(CaptionLabel(
            "种子决定输出行数:公式填「数据源名!列名」,可用 | 管道加工(如 | SPLIT(\" \", 0))。"
            "字段公式用 {字段名} 引用前序字段;VLOOKUP/聚合函数引用数据源列。"))

        # 种子配置栏
        seed_row = QHBoxLayout()
        seed_row.addWidget(CaptionLabel("🌱 种子字段:"))
        self._seed_field_combo = ComboBox()
        self._seed_field_combo.setMinimumWidth(140)
        self._seed_field_combo.currentTextChanged.connect(self._on_seed_field_changed)
        seed_row.addWidget(self._seed_field_combo)
        self._seed_formula_edit = LineEdit()
        self._seed_formula_edit.setPlaceholderText('数据源A!项目编码 | SPLIT(" ", 0) | TRIM')
        self._seed_formula_edit.setMinimumWidth(320)
        seed_row.addWidget(self._seed_formula_edit, 1)
        self._dedup_check = CheckBox("去重")
        self._dedup_check.setChecked(True)
        seed_row.addWidget(self._dedup_check)
        lay.addLayout(seed_row)

        # 字段编辑操作
        btn_row1 = QHBoxLayout()
        reset_btn = PushButton("🔄 重置字段")
        reset_btn.clicked.connect(self._reset_fields)
        btn_row1.addWidget(reset_btn)
        del_btn = PushButton("🗑️ 删除字段")
        del_btn.clicked.connect(self._delete_field)
        btn_row1.addWidget(del_btn)
        restore_btn = PushButton("♻️ 恢复字段")
        restore_btn.clicked.connect(self._restore_field)
        btn_row1.addWidget(restore_btn)

        # 函数插入
        self._func_combo = ComboBox()
        self._func_combo.addItem("➕ 插入函数")
        for item in [
            'VLOOKUP({字段}, 源!查找列, "返回列")',
            'LOOKUPI({字段}, 源!查找列, 源!返回列)',
            'SUMIF(源!条件列, {字段}, 源!求和列)',
            'SUMIFS(源!求和列, 源!条件列, {字段})',
            'COUNTIF(源!条件列, {字段})',
            'IF(条件, 真值, 假值)',
            'IFERROR(表达式, 兜底值)',
            'ROUND({字段}, 2)',
            'CONCATENATE({字段}, "-", {字段2})',
            'SPLIT({字段}, " ", 0)',
            'TRIM({字段})',
            'SEQ("A-001")',
        ]:
            self._func_combo.addItem(item)
        self._func_combo.currentIndexChanged.connect(self._on_insert_function)
        btn_row1.addWidget(self._func_combo)
        btn_row1.addStretch()
        lay.addLayout(btn_row1)

        # 配置管理
        btn_row2 = QHBoxLayout()
        save_btn = PushButton("💾 保存配置")
        save_btn.clicked.connect(self._save_config_dialog)
        btn_row2.addWidget(save_btn)
        load_btn = PushButton("📂 加载配置")
        load_btn.clicked.connect(self._load_config_dialog)
        btn_row2.addWidget(load_btn)
        import_btn = PushButton("📥 导入配置")
        import_btn.clicked.connect(self._import_config_dialog)
        btn_row2.addWidget(import_btn)
        preset_btn = PushButton("⭐ 存为预设")
        preset_btn.clicked.connect(self._save_preset_dialog)
        btn_row2.addWidget(preset_btn)
        manage_btn = PushButton("🗂️ 管理配置")
        manage_btn.clicked.connect(self._manage_configs_dialog)
        btn_row2.addWidget(manage_btn)
        btn_row2.addStretch()
        lay.addLayout(btn_row2)

        # 字段表格:4 列(名称/类型/精度/公式)—— 种子独立配置,不再占列;
        # 列序固定 = 模板列序(移除上移/下移,v1 允许移动导致输出错位)
        self._fields_table = QTableWidget(0, 4)
        self._fields_table.setHorizontalHeaderLabels(
            ["字段名称", "取值类型", "精度", "取值逻辑(公式,可用 | 管道)"])
        header = self._fields_table.horizontalHeader()
        for col, width, mode in ((0, 150, QHeaderView.Interactive),
                                 (1, 100, QHeaderView.Interactive),
                                 (2, 80, QHeaderView.Interactive),
                                 (3, None, QHeaderView.Stretch)):
            header.setSectionResizeMode(col, mode)
            if width:
                self._fields_table.setColumnWidth(col, width)
        self._fields_table.verticalHeader().setDefaultSectionSize(44)
        self._fields_table.verticalHeader().setMinimumSectionSize(44)
        lay.addWidget(self._fields_table, 1)
        self._tabs.addTab(tab, "⚙️ 字段配置")

    def _refresh_seed_field_combo(self):
        self._seed_field_combo.blockSignals(True)
        self._seed_field_combo.clear()
        self._seed_field_combo.addItems([f.name for f in self._fields])
        self._seed_field_combo.blockSignals(False)

    def _on_seed_field_changed(self, _name):
        pass  # 种子字段名在提取/执行时读取,无需即时处理

    def _refresh_fields_table(self):
        table = self._fields_table
        table.clearContents()
        table.setRowCount(len(self._fields))
        for i, f in enumerate(self._fields):
            name_item = QTableWidgetItem(f.name)
            name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if not f.enabled:
                name_item.setForeground(Qt.gray)
                font = name_item.font()
                font.setStrikeOut(True)
                name_item.setFont(font)
            name_item.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
            table.setItem(i, 0, name_item)

            type_combo = ComboBox()
            type_combo.addItems(["文本", "整数", "浮点数"])
            type_combo.setCurrentIndex({"text": 0, "integer": 1, "float": 2}[f.value_type])
            idx = i
            type_combo.currentIndexChanged.connect(
                lambda v, idx=idx: setattr(self._fields[idx], "value_type",
                                           ["text", "integer", "float"][v]))
            table.setCellWidget(i, 1, type_combo)

            prec = ComboBox()
            prec.addItems([str(n) for n in range(11)])
            prec.setCurrentIndex(min(f.precision, 10))
            prec.currentIndexChanged.connect(
                lambda v, idx=idx: setattr(self._fields[idx], "precision", v))
            table.setCellWidget(i, 2, prec)

            formula_edit = LineEdit()
            formula_edit.setMinimumHeight(0)
            formula_edit.setMaximumHeight(16777215)
            formula_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            formula_edit.setText(f.formula)
            formula_edit.setPlaceholderText(
                '如: VLOOKUP({项目编码}, 数据源A!项目编码, "项目名称") | TRIM')
            formula_edit.textChanged.connect(
                lambda v, idx=idx: setattr(self._fields[idx], "formula", v))
            table.setCellWidget(i, 3, formula_edit)

            if f.name == self.seed_field_name():
                cap = QTableWidgetItem("🌱")
                cap.setFlags(Qt.ItemIsEnabled)
                table.setItem(i, 0, name_item)
                name_item.setText(f"🌱 {f.name}")

    def seed_field_name(self) -> str:
        return self._seed_field_combo.currentText().strip()

    def seed_formula(self) -> str:
        return self._seed_formula_edit.text().strip()

    def _on_insert_function(self, index):
        if index <= 0:
            return
        text = self._func_combo.itemText(index)
        row = self._fields_table.currentRow()
        if row < 0:
            InfoBar.warning("提示", "请先在表格中选择要插入公式的字段行",
                            parent=self, duration=2000, position=InfoBarPosition.TOP)
        else:
            edit = self._fields_table.cellWidget(row, 3)
            if edit:
                edit.setText(text)
        self._func_combo.setCurrentIndex(0)

    def _reset_fields(self):
        if self._original_headers:
            self._rebuild_fields(self._original_headers)

    def _delete_field(self):
        row = self._fields_table.currentRow()
        if row < 0:
            InfoBar.warning("提示", "请先选择要删除的字段行",
                            parent=self, duration=2000, position=InfoBarPosition.TOP)
            return
        f = self._fields[row]
        if not f.enabled:
            InfoBar.warning("提示", "该字段已删除", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        if f.name == self.seed_field_name():
            InfoBar.warning("提示", "种子字段不可删除,请先在种子栏更换字段",
                            parent=self, duration=2500, position=InfoBarPosition.TOP)
            return
        f.enabled = False
        self._refresh_fields_table()
        InfoBar.success("已删除", "该字段不参与输出(可「恢复字段」还原)",
                        parent=self, duration=2500, position=InfoBarPosition.TOP)

    def _restore_field(self):
        row = self._fields_table.currentRow()
        if row < 0:
            InfoBar.warning("提示", "请先选择要恢复的字段行",
                            parent=self, duration=2000, position=InfoBarPosition.TOP)
            return
        f = self._fields[row]
        if f.enabled:
            InfoBar.warning("提示", "该字段未被删除", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        f.enabled = True
        self._refresh_fields_table()
        InfoBar.success("已恢复", parent=self, duration=1500, position=InfoBarPosition.TOP)

    def _sync_fields_from_table(self):
        for i, f in enumerate(self._fields):
            if i >= self._fields_table.rowCount():
                break
            type_combo = self._fields_table.cellWidget(i, 1)
            prec = self._fields_table.cellWidget(i, 2)
            formula = self._fields_table.cellWidget(i, 3)
            if type_combo:
                f.value_type = ["text", "integer", "float"][type_combo.currentIndex()]
            if prec:
                f.precision = prec.currentIndex()
            if formula:
                f.formula = formula.text()

    # ── 配置持久化(schema v2,自包含)──

    def _get_configs_dir(self) -> str:
        from src.core.paths import get_plugin_data_dir
        path = os.path.join(get_plugin_data_dir(), self.plugin_id, "configs")
        os.makedirs(path, exist_ok=True)
        return path

    def _serialize_current(self) -> dict:
        self._sync_fields_from_table()
        sources = []
        for name, ds in self._data_sources.items():
            item = {"name": name, "path": "", "sheet": "", "header_row": 1, "pivot": None}
            if isinstance(ds, ExcelSource):
                item.update({"path": ds.file_path, "sheet": ds.sheet_name,
                             "header_row": ds.header_row})
            elif isinstance(ds, PivotView):
                item.update({"path": getattr(ds.base, "file_path", ""),
                             "sheet": getattr(ds.base, "sheet_name", ""),
                             "header_row": getattr(ds.base, "header_row", 1),
                             "pivot": {
                                 "row_field": ds.pivot.row_field,
                                 "value_field": ds.pivot.value_field,
                                 "agg_func": ds.pivot.agg_func,
                                 "filter_field": ds.pivot.filter_field,
                                 "filter_value": ds.pivot.filter_value,
                             }})
            sources.append(item)
        return cfg.build_config(
            name=self._current_config_name or "未命名",
            template_path=self._template_path,
            headers=self._original_headers,
            seed={"field": self.seed_field_name(),
                  "formula": self.seed_formula(),
                  "dedup": self._dedup_check.isChecked()},
            fields=[
                {"name": f.name, "value_type": f.value_type,
                 "precision": f.precision, "formula": f.formula, "enabled": f.enabled}
                for f in self._fields
            ],
            data_sources=sources,
        )

    def _save_snapshot(self):
        self._config_snapshot = json.dumps(self._serialize_current(), ensure_ascii=False)

    def _is_config_dirty(self) -> bool:
        if not self._fields:
            return False
        current = json.dumps(self._serialize_current(), ensure_ascii=False)
        return current != self._config_snapshot

    def _save_config_dialog(self):
        if not self._fields:
            InfoBar.warning("提示", "当前没有字段可保存", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        if self._current_config_name:
            try:
                data = self._serialize_current()
                data["name"] = self._current_config_name
                cfg.save_config(self._get_configs_dir(), data)
                self._save_snapshot()
                InfoBar.success("配置已保存",
                                f"已更新 '{self._current_config_name}'(含 {len(self._data_sources)} 个数据源)",
                                parent=self, duration=2500, position=InfoBarPosition.TOP)
            except Exception as e:
                InfoBar.error("保存失败", str(e), parent=self,
                              duration=3000, position=InfoBarPosition.TOP)
            return

        name, ok = QInputDialog.getText(self, "保存配置", "配置名称:", QLineEdit.Normal, "")
        if not ok or not name.strip():
            return
        name = name.strip()
        if os.path.exists(cfg.config_path(self._get_configs_dir(), name)):
            ret = QMessageBox.question(
                self, "确认覆盖", f"配置 '{name}' 已存在,是否覆盖?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                return
        try:
            data = self._serialize_current()
            data["name"] = name
            cfg.save_config(self._get_configs_dir(), data)
            self._current_config_name = name
            self._save_snapshot()
            InfoBar.success("保存成功", f"已保存 {len(self._fields)} 个字段到 '{name}'",
                            parent=self, duration=2500, position=InfoBarPosition.TOP)
        except Exception as e:
            InfoBar.error("保存失败", str(e), parent=self,
                          duration=3000, position=InfoBarPosition.TOP)

    def _load_config_dialog(self):
        configs = cfg.list_configs(self._get_configs_dir())
        if not configs:
            InfoBar.warning("提示", "没有已保存的配置", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("加载配置")
        dlg.setMinimumWidth(480)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("选择要加载的配置(含数据源绑定):"))
        list_widget = QListWidget()
        for c in configs:
            item = QListWidgetItem(
                f"{c['name']}  ({c['field_count']} 字段, {c['source_count']} 数据源, {c['saved_at']})")
            item.setData(Qt.UserRole, c["name"])
            list_widget.addItem(item)
        if list_widget.count() > 0:
            list_widget.setCurrentRow(0)
        lay.addWidget(list_widget)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)
        if dlg.exec_() != QDialog.Accepted:
            return
        item = list_widget.currentItem()
        if not item:
            return
        name = item.data(Qt.UserRole)
        try:
            data = cfg.load_config(self._get_configs_dir(), name)
        except Exception as e:
            InfoBar.error("加载失败", str(e), parent=self,
                          duration=3000, position=InfoBarPosition.TOP)
            return

        # 指纹校验:配置与当前模板是否匹配
        if self._original_headers:
            mismatch = cfg.check_template_match(data, self._original_headers)
            if mismatch:
                ret = QMessageBox.warning(
                    self, "模板不匹配", mismatch + "\n\n公式可能失效,是否继续加载?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if ret != QMessageBox.Yes:
                    return
        elif data.get("template", {}).get("headers"):
            # 未选模板:直接采用配置中的表头结构
            self._original_headers = data["template"].get("headers", [])
            self._template_path = data["template"].get("path", "")
            self._rebuild_fields(self._original_headers)

        if self._current_config_name and self._is_config_dirty():
            ret = QMessageBox.question(
                self, "未保存的修改",
                f"配置 '{self._current_config_name}' 已修改但未保存,是否先保存?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
            if ret == QMessageBox.Cancel:
                return
            if ret == QMessageBox.Yes:
                try:
                    d = self._serialize_current()
                    d["name"] = self._current_config_name
                    cfg.save_config(self._get_configs_dir(), d)
                    self._save_snapshot()
                except Exception as e:
                    InfoBar.error("保存失败", str(e), parent=self,
                                  duration=3000, position=InfoBarPosition.TOP)
                    return

        self._apply_config(data)
        self._current_config_name = name
        self._save_snapshot()
        InfoBar.success("加载成功", f"已加载 '{name}'(数据源绑定已恢复)",
                        parent=self, duration=2500, position=InfoBarPosition.TOP)

    def _apply_config(self, data: dict):
        # 模板信息先行(仅补缺,不重建字段 —— 字段以配置为准,避免清空已加载的公式)
        tpl = data.get("template", {})
        if tpl.get("headers") and not self._original_headers:
            self._original_headers = tpl["headers"]
            if tpl.get("path"):
                self._template_path = tpl["path"]
            self._template_label.setText(
                f"📄 {os.path.basename(tpl.get('path', ''))} "
                f"({len(tpl.get('headers', []))} 个字段)")

        # 字段
        new_fields = []
        for i, fd in enumerate(data.get("fields", [])):
            new_fields.append(FieldConfig(
                name=fd.get("name", f"字段{i+1}"),
                value_type=fd.get("value_type", "text"),
                precision=fd.get("precision", 2),
                formula=fd.get("formula", ""),
                enabled=bool(fd.get("enabled", True)),
            ))
        self._fields = new_fields
        self._refresh_fields_table()
        self._refresh_seed_field_combo()

        # 种子
        seed = data.get("seed", {})
        if seed.get("field"):
            self._seed_field_combo.setCurrentText(seed["field"])
        self._seed_formula_edit.setText(seed.get("formula", ""))
        self._dedup_check.setChecked(bool(seed.get("dedup", True)))

        # 数据源
        self._data_sources = {}
        for sd in data.get("data_sources", []):
            name = sd.get("name", "")
            path = sd.get("path", "")
            if not name or not path or not os.path.exists(path):
                continue
            base = ExcelSource(name, path, sd.get("sheet", ""),
                               int(sd.get("header_row", 1)))
            pv = sd.get("pivot")
            if pv:
                self._data_sources[name] = PivotView(name, base, PivotConfig(
                    row_field=pv.get("row_field", ""),
                    value_field=pv.get("value_field", ""),
                    agg_func=pv.get("agg_func", "sum"),
                    filter_field=pv.get("filter_field", ""),
                    filter_value=pv.get("filter_value", ""),
                ))
            else:
                self._data_sources[name] = base
        self._refresh_source_table()

    # ── 配置导入(内置预设 / 外部 JSON 文件)──

    def _presets_dir(self) -> str:
        """插件目录下的 presets/(随插件分发/导出)"""
        return os.path.join(_plugin_dir, "presets")

    def _list_presets(self) -> list:
        d = self._presets_dir()
        items = []
        if not os.path.isdir(d):
            return items
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json"):
                continue
            full = os.path.join(d, fn)
            try:
                with open(full, "r", encoding="utf-8") as fp:
                    data = json.load(fp)
                items.append({
                    "name": data.get("name", os.path.splitext(fn)[0]),
                    "file": full,
                    "saved_at": data.get("updated_at", data.get("saved_at", "")),
                    "field_count": len(data.get("fields", [])),
                    "source_count": len(data.get("data_sources", [])),
                    "version": data.get("version", 1),
                })
            except Exception:
                continue
        return items

    def _import_config_dialog(self):
        """预设与导入:内置预设可导入/更新/删除,也可从外部 JSON 导入(支持 v1 自动迁移)"""
        dlg = QDialog(self)
        dlg.setWindowTitle("预设与导入")
        dlg.setMinimumWidth(600)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(
            "内置预设(随插件分发与导出;导入后成为「我的配置」,可自由编辑):"))
        list_widget = QListWidget()
        presets = self._list_presets()
        for p in presets:
            ver_tag = "" if p["version"] >= 2 else "(v1 格式,导入时自动迁移)"
            item = QListWidgetItem(
                f"{p['name']}  ({p['field_count']} 字段, {p['source_count']} 数据源{ver_tag})")
            item.setData(Qt.UserRole, p)
            list_widget.addItem(item)
        if not presets:
            list_widget.addItem(QListWidgetItem(
                "(暂无预设 — 可用「⭐ 存为预设」把当前配置加入)"))
        list_widget.itemDoubleClicked.connect(
            lambda _: self._dialog_import_preset(dlg, list_widget))
        lay.addWidget(list_widget)

        row = QHBoxLayout()
        import_btn = PushButton("📥 导入到我的配置")
        import_btn.clicked.connect(lambda: self._dialog_import_preset(dlg, list_widget))
        row.addWidget(import_btn)
        update_btn = PushButton("⬆️ 用当前配置更新")
        update_btn.clicked.connect(lambda: self._dialog_update_preset(list_widget))
        row.addWidget(update_btn)
        del_btn = PushButton("🗑️ 删除预设")
        del_btn.setStyleSheet("color: #d04040;")
        del_btn.clicked.connect(lambda: self._dialog_delete_preset(list_widget))
        row.addWidget(del_btn)
        file_btn = PushButton("📄 从 JSON 文件导入…")
        file_btn.clicked.connect(lambda: self._dialog_pick_config_file(dlg))
        row.addWidget(file_btn)
        close_btn = PushButton("关闭")
        close_btn.clicked.connect(dlg.reject)
        row.addWidget(close_btn)
        lay.addLayout(row)
        dlg.exec_()

    def _dialog_import_preset(self, dlg, list_widget):
        item = list_widget.currentItem()
        if not item:
            return
        p = item.data(Qt.UserRole)
        if not p:
            return
        dlg.accept()
        self._import_config_file(p["file"])

    def _dialog_pick_config_file(self, dlg):
        path, _ = QFileDialog.getOpenFileName(
            dlg, "选择配置 JSON", "", "配置文件 (*.json)")
        if path:
            dlg.accept()
            self._import_config_file(path)

    def _dialog_update_preset(self, list_widget):
        item = list_widget.currentItem()
        if not item or not item.data(Qt.UserRole):
            return
        p = item.data(Qt.UserRole)
        if not self._fields:
            InfoBar.warning("提示", "当前没有字段可更新", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        ret = QMessageBox.question(
            self, "更新预设",
            f"用当前配置覆盖预设 '{p['name']}'?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        self._save_preset(p["name"])
        InfoBar.success("预设已更新", f"'{p['name']}' 已被当前配置覆盖",
                        parent=self, duration=2500, position=InfoBarPosition.TOP)

    def _dialog_delete_preset(self, list_widget):
        item = list_widget.currentItem()
        if not item or not item.data(Qt.UserRole):
            return
        p = item.data(Qt.UserRole)
        ret = QMessageBox.question(
            self, "删除预设",
            f"确定删除预设 '{p['name']}' 吗?(不影响「我的配置」中的同名配置)",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        if self._delete_preset_file(p["file"]):
            list_widget.takeItem(list_widget.currentRow())
            InfoBar.success("已删除", f"预设 '{p['name']}' 已删除", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)

    # ── 预设核心操作(供对话框与测试调用)──

    def _save_preset(self, name: str) -> str:
        """把当前配置保存为插件目录下的预设(随插件导出分发)"""
        data = self._serialize_current()
        data["name"] = name
        return cfg.save_config(self._presets_dir(), data)

    def _delete_preset_file(self, path: str) -> bool:
        if path and os.path.exists(path):
            os.remove(path)
            return True
        return False

    def _save_preset_dialog(self):
        if not self._fields:
            InfoBar.warning("提示", "当前没有字段可保存为预设", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        name, ok = QInputDialog.getText(
            self, "存为预设", "预设名称(随插件分享打包一起分发):",
            QLineEdit.Normal, self._current_config_name or "")
        if not ok or not name.strip():
            return
        name = name.strip()
        if os.path.exists(cfg.config_path(self._presets_dir(), name)):
            ret = QMessageBox.question(
                self, "确认覆盖", f"预设 '{name}' 已存在,是否覆盖?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                return
        try:
            self._save_preset(name)
            InfoBar.success("已存为预设",
                            f"'{name}' 已保存,插件导出分享时将一并打包",
                            parent=self, duration=3000, position=InfoBarPosition.TOP)
        except Exception as e:
            InfoBar.error("保存失败", str(e), parent=self,
                          duration=3000, position=InfoBarPosition.TOP)

    def _import_config_file(self, path: str):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except Exception as e:
            InfoBar.error("导入失败", f"读取文件失败: {e}", parent=self,
                          duration=3000, position=InfoBarPosition.TOP)
            return
        data = cfg.migrate(data)          # v1 → v2 自动迁移
        if not data.get("fields"):
            InfoBar.error("导入失败", "配置中没有字段", parent=self,
                          duration=3000, position=InfoBarPosition.TOP)
            return
        if not data.get("name"):
            data["name"] = os.path.splitext(os.path.basename(path))[0]

        # 同名覆盖确认
        target = cfg.config_path(self._get_configs_dir(), data["name"])
        if os.path.exists(target):
            ret = QMessageBox.question(
                self, "确认覆盖",
                f"已有同名配置 '{data['name']}',导入将覆盖它,是否继续?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                return

        # 数据源路径有效性检查(导入后提示,不阻断)
        missing = [s.get("name", "?") for s in data.get("data_sources", [])
                   if not os.path.exists(s.get("path", ""))]

        cfg.save_config(self._get_configs_dir(), data)
        self._apply_config(data)
        self._current_config_name = data["name"]
        self._save_snapshot()
        msg = f"已导入 '{data['name']}'({len(data['fields'])} 字段)"
        if missing:
            InfoBar.warning("已导入(注意)", msg + f";{len(missing)} 个数据源路径无效: "
                            + ", ".join(missing[:5]), parent=self,
                            duration=6000, position=InfoBarPosition.TOP)
        else:
            InfoBar.success("导入成功", msg, parent=self,
                            duration=3000, position=InfoBarPosition.TOP)

    def _manage_configs_dialog(self):
        configs = cfg.list_configs(self._get_configs_dir())
        if not configs:
            InfoBar.warning("提示", "没有已保存的配置", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("管理配置")
        dlg.setMinimumWidth(480)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("选择配置并删除:"))
        list_widget = QListWidget()
        for c in configs:
            item = QListWidgetItem(
                f"{c['name']}  ({c['field_count']} 字段, {c['source_count']} 数据源, {c['saved_at']})")
            item.setData(Qt.UserRole, c["name"])
            list_widget.addItem(item)
        lay.addWidget(list_widget)
        btn_row = QHBoxLayout()
        del_btn = PushButton("🗑️ 删除选中")
        del_btn.setStyleSheet("color: #d04040;")
        del_btn.clicked.connect(lambda: self._delete_selected_config(list_widget, dlg))
        btn_row.addWidget(del_btn)
        btn_row.addStretch()
        close_btn = PushButton("关闭")
        close_btn.clicked.connect(dlg.reject)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)
        dlg.exec_()

    def _delete_selected_config(self, list_widget, dlg):
        item = list_widget.currentItem()
        if not item:
            return
        name = item.data(Qt.UserRole)
        ret = QMessageBox.question(
            self, "确认删除", f"确定要删除配置 '{name}' 吗?此操作不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        if cfg.delete_config(self._get_configs_dir(), name):
            list_widget.takeItem(list_widget.currentRow())
            InfoBar.success("删除成功", f"已删除 '{name}'", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            if list_widget.count() == 0:
                dlg.reject()
        else:
            InfoBar.error("删除失败", "文件不存在", parent=self,
                          duration=2000, position=InfoBarPosition.TOP)

    # ── Tab 3: 数据源 ──

    def _init_source_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setSpacing(8)
        lay.addWidget(SubtitleLabel("3️⃣ 数据源配置"))
        lay.addWidget(CaptionLabel(
            "数据源名默认取文件名,公式中通过「源名!列名」引用(列名或 A/B 列字母均可)。"
            "透视数据源按 (行字段, 值字段, 聚合) 预先分组。配置随字段一起保存。"))

        btn_row = QHBoxLayout()
        add_btn = PushButton("➕ 添加数据源")
        add_btn.clicked.connect(self._add_source)
        btn_row.addWidget(add_btn)
        del_btn = PushButton("🗑️ 删除选中")
        del_btn.clicked.connect(self._del_source)
        btn_row.addWidget(del_btn)
        btn_row.addStretch()
        lay.addLayout(btn_row)

        self._source_table = QTableWidget(0, 6)
        self._source_table.setHorizontalHeaderLabels(
            ["名称", "文件", "Sheet", "透视", "透视配置", "操作"])
        sh = self._source_table.horizontalHeader()
        for col, width, mode in ((0, 120, QHeaderView.Interactive),
                                 (1, None, QHeaderView.Stretch),
                                 (2, 100, QHeaderView.Interactive),
                                 (3, 60, QHeaderView.Interactive),
                                 (4, None, QHeaderView.Stretch),
                                 (5, 80, QHeaderView.Interactive)):
            sh.setSectionResizeMode(col, mode)
            if width:
                self._source_table.setColumnWidth(col, width)
        lay.addWidget(self._source_table, 1)
        self._tabs.addTab(tab, "📂 数据源")

    def _add_source(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择数据源 Excel(可多选)", "", "Excel 文件 (*.xlsx *.xlsm)")
        if not paths:
            return
        for path in paths:
            name = os.path.splitext(os.path.basename(path))[0]
            base, i = name, 2
            while name in self._data_sources:
                name = f"{base}{i}"
                i += 1
            ds = ExcelSource(name, path)
            try:
                from openpyxl import load_workbook
                wb = load_workbook(path, read_only=True)
                if wb.sheetnames:
                    ds.sheet_name = wb.sheetnames[0]
                wb.close()
            except Exception:
                pass
            self._data_sources[name] = ds
        self._refresh_source_table()
        if len(paths) > 1:
            InfoBar.success("已添加", f"已批量添加 {len(paths)} 个数据源",
                            parent=self, duration=2500, position=InfoBarPosition.TOP)

    def _del_source(self):
        row = self._source_table.currentRow()
        if row < 0:
            return
        name_item = self._source_table.item(row, 0)
        if name_item and name_item.text() in self._data_sources:
            del self._data_sources[name_item.text()]
            self._refresh_source_table()

    def _refresh_source_table(self):
        table = self._source_table
        table.setRowCount(len(self._data_sources))
        for i, (name, ds) in enumerate(self._data_sources.items()):
            table.setItem(i, 0, QTableWidgetItem(name))
            base = ds.base if isinstance(ds, PivotView) else ds
            table.setItem(i, 1, QTableWidgetItem(
                os.path.basename(getattr(base, "file_path", ""))))
            table.setItem(i, 2, QTableWidgetItem(getattr(base, "sheet_name", "")))
            table.setItem(i, 3, QTableWidgetItem("✅" if isinstance(ds, PivotView) else "—"))
            if isinstance(ds, PivotView):
                pv = ds.pivot
                table.setItem(i, 4, QTableWidgetItem(
                    f"{pv.row_field}→{pv.value_field}({pv.agg_func})"))
            else:
                table.setItem(i, 4, QTableWidgetItem(""))
            config_btn = PushButton("配置")
            config_btn.clicked.connect(lambda _, n=name: self._config_source(n))
            table.setCellWidget(i, 5, config_btn)

    def _config_source(self, name):
        from PyQt5.QtWidgets import QFormLayout
        ds = self._data_sources.get(name)
        if not ds:
            return
        base = ds.base if isinstance(ds, PivotView) else ds
        pivot_cfg = ds.pivot if isinstance(ds, PivotView) else PivotConfig()
        is_pivot = isinstance(ds, PivotView)

        dlg = QDialog(self)
        dlg.setWindowTitle(f"配置 {name}")
        dlg.setMinimumWidth(400)
        form = QFormLayout(dlg)

        sheet_combo = ComboBox()
        try:
            from openpyxl import load_workbook
            wb = load_workbook(base.file_path, read_only=True)
            sheet_combo.addItems(wb.sheetnames)
            wb.close()
            if base.sheet_name:
                sheet_combo.setCurrentText(base.sheet_name)
        except Exception:
            sheet_combo.addItem(base.sheet_name or "Sheet1")
        form.addRow("工作表:", sheet_combo)

        pivot_check = CheckBox("启用数据透视")
        pivot_check.setChecked(is_pivot)
        form.addRow("透视模式:", pivot_check)

        row_edit = LineEdit()
        row_edit.setText(pivot_cfg.row_field or "")
        row_edit.setPlaceholderText("行标签字段名")
        form.addRow("行标签:", row_edit)
        val_edit = LineEdit()
        val_edit.setText(pivot_cfg.value_field or "")
        val_edit.setPlaceholderText("值字段名")
        form.addRow("值字段:", val_edit)
        agg_combo = ComboBox()
        agg_combo.addItems(["sum 求和", "count 计数", "avg 平均", "max 最大", "min 最小"])
        agg_combo.setCurrentIndex(
            {"sum": 0, "count": 1, "avg": 2, "max": 3, "min": 4}.get(pivot_cfg.agg_func, 0))
        form.addRow("聚合方式:", agg_combo)
        filter_edit = LineEdit()
        filter_edit.setText(pivot_cfg.filter_field or "")
        filter_edit.setPlaceholderText("可选")
        form.addRow("筛选字段:", filter_edit)
        filter_val = LineEdit()
        filter_val.setText(pivot_cfg.filter_value or "")
        filter_val.setPlaceholderText("可选")
        form.addRow("筛选值:", filter_val)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)

        if dlg.exec_():
            base.sheet_name = sheet_combo.currentText()
            if pivot_check.isChecked():
                new_pivot = PivotConfig(
                    row_field=row_edit.text().strip(),
                    value_field=val_edit.text().strip(),
                    agg_func=agg_combo.currentText().split()[0],
                    filter_field=filter_edit.text().strip(),
                    filter_value=filter_val.text().strip(),
                )
                if isinstance(ds, PivotView):
                    ds.pivot = new_pivot
                else:
                    self._data_sources[name] = PivotView(name, ds, new_pivot)
            else:
                if isinstance(ds, PivotView):
                    self._data_sources[name] = ds.base
            self._refresh_source_table()

    # ── Tab 4: 执行输出 ──

    def _init_run_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setSpacing(8)
        lay.addWidget(SubtitleLabel("4️⃣ 执行输出"))

        self._seed_info_label = CaptionLabel(
            "种子值: 未提取(请在「字段配置」填写种子公式「数据源名!列名」)")
        lay.addWidget(self._seed_info_label)

        self._progress = ProgressBar()
        self._progress.setVisible(False)
        lay.addWidget(self._progress)

        btn_row = QHBoxLayout()
        refresh_btn = PushButton("🔄 刷新种子值")
        refresh_btn.clicked.connect(self._refresh_seed_info)
        btn_row.addWidget(refresh_btn)
        preview_btn = PushButton("👁️ 预览(前10条)")
        preview_btn.clicked.connect(self._preview)
        btn_row.addWidget(preview_btn)
        export_btn = PrimaryPushButton("💾 导出 Excel")
        export_btn.clicked.connect(self._export)
        btn_row.addWidget(export_btn)
        self._cancel_btn = PushButton("⏹️ 取消")
        self._cancel_btn.setVisible(False)
        self._cancel_btn.clicked.connect(self._cancel_export)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addStretch()
        lay.addLayout(btn_row)

        self._result_view = TextEdit()
        self._result_view.setReadOnly(True)
        lay.addWidget(self._result_view, 1)
        self._tabs.addTab(tab, "🚀 执行输出")

    def _refresh_seed_info(self):
        ext = extract_seed_values(self._data_sources, self.seed_formula(),
                                  self._dedup_check.isChecked())
        if ext.error:
            self._seed_info_label.setText(f"🌱 ❌ {ext.error}")
        else:
            self._seed_info_label.setText(f"🌱 {ext.message}")
        self._seed_values = ext.values
        return ext

    def _preview(self):
        if not self._fields or not self._template_path:
            InfoBar.warning("提示", "请先选择模板并配置字段", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        ext = self._refresh_seed_info()
        if ext.error or not ext.values:
            InfoBar.warning("提示", ext.error or "未提取到种子值", parent=self,
                            duration=3000, position=InfoBarPosition.TOP)
            return
        try:
            rows, errors = execute_pipeline(
                self._fields, self._data_sources, ext.values[:10], self.seed_field_name())
            self._show_results(rows, errors, is_preview=True)
        except Exception as e:
            InfoBar.error("执行失败", str(e), parent=self,
                          duration=3000, position=InfoBarPosition.TOP)

    def _export(self):
        if not self._fields or not self._template_path:
            InfoBar.warning("提示", "请先选择模板", parent=self,
                            duration=2000, position=InfoBarPosition.TOP)
            return
        ext = self._refresh_seed_info()
        if ext.error or not ext.values:
            InfoBar.warning("提示", ext.error or "未提取到种子值", parent=self,
                            duration=3000, position=InfoBarPosition.TOP)
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出到", "output.xlsx", "Excel (*.xlsx)")
        if not path:
            return
        self._progress.setVisible(True)
        self._progress.setValue(0)
        self._cancel_btn.setVisible(True)
        self._worker = PipelineWorker(self._fields, dict(self._data_sources),
                                      ext.values, self.seed_field_name())
        self._worker.progress.connect(
            lambda c, t: self._progress.setValue(int(c / t * 100)))
        self._worker.finished_ok.connect(lambda rows, errs, cancelled:
                                         self._on_export_done(rows, errs, path, cancelled))
        self._worker.error.connect(self._on_export_error)
        self._worker.start()

    def _cancel_export(self):
        if self._worker:
            self._worker.cancel()

    def _on_export_done(self, rows, errors, path, cancelled):
        self._progress.setVisible(False)
        self._cancel_btn.setVisible(False)
        if cancelled:
            InfoBar.warning("已取消", f"已停止,共完成 {len(rows)} 行(未写出文件)",
                            parent=self, duration=3000, position=InfoBarPosition.TOP)
            self._show_results(rows, errors, is_preview=True,
                               title="⏹️ 已取消(部分结果)")
            return
        try:
            write_output(self._template_path, path, self._fields, rows)
            self._show_results(rows, errors, is_preview=False, path=path)
            InfoBar.success("导出成功", f"已保存到 {path}", parent=self,
                            duration=3000, position=InfoBarPosition.TOP)
        except Exception as e:
            InfoBar.error("写入失败", str(e), parent=self,
                          duration=3000, position=InfoBarPosition.TOP)

    def _on_export_error(self, msg):
        self._progress.setVisible(False)
        self._cancel_btn.setVisible(False)
        InfoBar.error("执行失败", msg, parent=self, duration=3000,
                      position=InfoBarPosition.TOP)

    def _show_results(self, rows, errors, is_preview=True, path=None, title=None):
        fields = self._fields
        parts = []
        t = title or ("👁️ 预览结果" if is_preview else f"✅ 导出完成: {path}")
        parts.append(f"<h3>{t}</h3>")
        parts.append(f"<p>共 {len(rows)} 行数据"
                     + (f",⚠️ {len(errors)} 处错误" if errors else "") + "</p>")
        parts.append("<table border='1' cellpadding='4' style='border-collapse:collapse;'>")
        parts.append("<tr>" + "".join(
            f"<th>{('🌱' if f.name == self.seed_field_name() else '')}{f.name}</th>"
            for f in fields) + "</tr>")
        for r in rows:
            parts.append("<tr>" + "".join(
                f"<td>{r.get(f.name, '')}</td>" for f in fields) + "</tr>")
        parts.append("</table>")
        if errors:
            parts.append("<h4>错误详情(行/字段/错误码):</h4><pre style='color:#f44747'>"
                         + "\n".join(str(e) for e in errors[:30]) + "</pre>")
        self._result_view.setHtml("".join(parts))

    # ── Tab 5: 帮助 ──

    def _init_help_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        view = TextEdit()
        view.setReadOnly(True)
        view.setHtml(HELP_HTML)
        lay.addWidget(view)
        self._tabs.addTab(tab, "📖 使用帮助")

    def on_activate(self):
        super().on_activate()


HELP_HTML = '''
<h2>📊 Excel 数据处理 v2 — 使用帮助</h2>
<p>v2 相比 v1:统一公式语法(管道)、严格错误提示(不再静默得 0)、大数据源哈希索引加速、
配置自包含(含数据源绑定,重开即用)。详见插件目录 DESIGN.md。</p>

<h3>📦 配置与预设</h3>
<ul>
<li><b>我的配置</b>:保存在本机,含字段/种子/数据源绑定,重开即用</li>
<li><b>预设</b>:「⭐ 存为预设」把当前配置放进插件目录,导出分享插件时一并打包;
在「📥 导入配置」中可导入/更新/删除预设,也可从外部 JSON 导入(v1 格式自动迁移)</li>
</ul>

<h3>🔄 工作流程</h3>
<ol>
<li><b>选择输出模板</b> — 第一行表头作为字段,列序固定</li>
<li><b>配置种子与字段</b> — 种子公式决定行数;字段公式按序求值,可引用前序字段</li>
<li><b>添加数据源</b> — 多个 Excel,可配透视;引用格式「源名!列名」</li>
<li><b>执行输出</b> — 预览/导出,支持取消</li>
</ol>

<h3>🌱 种子公式</h3>
<pre>数据源A!项目编码                     -- 整列作为种子
数据源A!项目库 | SPLIT(" ", 0) | TRIM -- 管道加工后作为种子</pre>
<p>管道把当前值作为函数第一个参数,语法与字段公式完全一致。</p>

<h3>📝 字段公式</h3>
<pre>{项目编码}                          -- 引用前序字段
{合同金额} - {已付金额}               -- 算术
{项目名称} + " - " + {项目编码}       -- 拼接
IF({金额} > 0, "有", "无")           -- 条件
IFERROR(VLOOKUP({编码}, A!编码, "名称"), "未找到")  -- 容错查找</pre>

<h4>查找</h4>
<pre>VLOOKUP(查找值, 源!查找列, "返回列")   -- 精确匹配;未命中报 NOT_FOUND,用 IFERROR 兜底
LOOKUPI(查找值, 源!查找列, 源!返回列)   -- 包含匹配</pre>

<h4>条件聚合(所有列须来自同一数据源)</h4>
<pre>SUMIF(源!条件列, 条件, 源!求和列)
SUMIFS(源!求和列, 源!条件列1, 条件1, 源!条件列2, 条件2)
COUNTIF(源!条件列, 条件)
AVERAGEIF / MAXIFS / MINIFS(值列, 条件列, 条件, ...)</pre>

<h4>管道与文本</h4>
<pre>SPLIT("a b c", " ", 1) → "b"     TRIM / UPPER / LOWER / LEN / SEARCH
CONCATENATE(a, "-", b)          ROUND({x}, 2)(Excel 语义四舍五入)</pre>

<h4>序列</h4>
<pre>SEQ("A-001") → A-001, A-002, ...   SEQ(1) → 1, 2, 3...</pre>

<h3>⚠️ 值语义</h3>
<ul>
<li>算术中空值按 0 处理(Excel 空单元格语义);非数值文本参与算术会报 TYPE_MISMATCH</li>
<li>字段引用未定义、除零、查找未命中都是<b>显式错误</b>(带错误码),可用 IFERROR 兜底</li>
<li>输出格式按字段类型:文本→文本格式,整数/浮点→数值格式(下游可直接计算)</li>
</ul>
'''
