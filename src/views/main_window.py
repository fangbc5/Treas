"""主窗口 - 基于 QFluentWidgets FluentWindow"""

import sys
import os

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QScrollArea, QFileDialog,
    QInputDialog,
)
from PyQt5.QtCore import Qt, QSize
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QDialog

from qfluentwidgets import (
    FluentWindow, FluentIcon, SubtitleLabel, PushButton, PrimaryPushButton,
    InfoBar, InfoBarPosition, StateToolTip,
    RoundMenu, Action, MessageBox,
)

from src.core.plugin_manager import PluginManager
from src.core.category_manager import CategoryManager
from src.core.share_manager import ShareManager
from src.utils.icons import (
    fluent_icon_from_name,
)
from src.views.tool_card import ToolCard, AddToolCard
from src.views.category_dialog import CategoryDialog
from src.views.add_tool_dialog import AddToolDialog
from src.utils.flow_layout import FlowLayout


class ToolGridPage(QWidget):
    """工具网格页面 - 展示一组工具卡片

    设计原则：结构固定，内容可变
    - _init_ui() 中一次性创建所有固定结构（header、scroll、grid、empty_label）
    - update_plugins() 只更新网格内的卡片内容，不创建/销毁容器
    """

    def __init__(self, parent=None, show_actions: bool = False, title: str = "全部工具"):
        super().__init__(parent)
        self.tool_cards = []
        self.show_actions = show_actions
        self._plugins = []
        self._page_title = title
        self._is_all_page = (title == "全部工具")
        self._title_label = None
        self._scroll = None
        self._grid = None
        self._grid_container = None
        self._empty_label = None
        self._add_card = None
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(36, 20, 36, 20)
        layout.setSpacing(12)

        # 顶部操作栏
        header_layout = QHBoxLayout()
        self._title_label = SubtitleLabel(self._page_title)
        header_layout.addWidget(self._title_label)
        header_layout.addStretch()

        if self.show_actions:
            reset_btn = self._create_header_button("重置内置工具", FluentIcon.SYNC)
            reset_btn.clicked.connect(lambda: self._get_main_window()._reset_builtin_plugins())
            header_layout.addWidget(reset_btn)

            add_btn = self._create_header_button("新建分类", FluentIcon.ADD, primary=True)
            add_btn.clicked.connect(lambda: self._get_main_window()._add_category())
            header_layout.addWidget(add_btn)

            import_btn = self._create_header_button("导入插件", FluentIcon.DOWNLOAD)
            import_btn.clicked.connect(lambda: self._get_main_window()._import_plugin())
            header_layout.addWidget(import_btn)

        layout.addLayout(header_layout)

        # 占位空提示（固定结构，与 scroll 互斥显示）
        self._empty_label = QLabel("暂无工具")
        self._empty_label.setAlignment(Qt.AlignCenter)
        self._empty_label.setStyleSheet("color: gray; font-size: 16px; padding: 60px;")
        layout.addWidget(self._empty_label)

        # 滚动区域 + 网格容器（固定结构，初始化一次）
        self._grid_container = QWidget()
        self._grid = FlowLayout(self._grid_container, spacing=16)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setWidget(self._grid_container)
        layout.addWidget(self._scroll)

        # 初始状态
        if self._is_all_page:
            # 全部工具页：无工具时显示空提示
            self._empty_label.show()
            self._scroll.hide()
        else:
            # 分类页：始终显示滚动区（至少有添加卡片）
            self._empty_label.hide()
            self._scroll.show()
            self._add_add_tool_card()

    @staticmethod
    def _create_header_button(text: str, fluent_icon, primary: bool = False):
        """创建工具栏按钮"""
        btn = PrimaryPushButton(text) if primary else PushButton(text)
        btn.setIcon(fluent_icon)
        return btn

    def _get_main_window(self):
        """向上遍历父级链找到 MainWindow"""
        p = self.parent()
        while p is not None:
            if isinstance(p, MainWindow):
                return p
            p = p.parent()
        return None

    def _add_add_tool_card(self):
        """添加「添加工具」卡片到网格末尾"""
        if self._add_card is not None:
            self._grid.removeWidget(self._add_card)
            self._add_card.deleteLater()
        self._add_card = AddToolCard()
        self._add_card.add_requested.connect(self._on_add_tool_clicked)
        self._place_add_card()

    def _place_add_card(self):
        """将添加卡片放到布局末尾"""
        if self._add_card is None:
            return
        self._grid.addWidget(self._add_card)

    def _on_add_tool_clicked(self):
        """添加工具卡片被点击"""
        mw = self._get_main_window()
        if mw:
            mw._add_tool_to_category(self._page_title)

    def update_plugins(self, plugins: list):
        """刷新页面内容（只更新网格内的卡片，不重建容器）"""
        # 1. 清理旧卡片
        for card in self.tool_cards:
            self._grid.removeWidget(card)
            card.deleteLater()
        self.tool_cards.clear()
        self._plugins = plugins

        # 2. 更新标题
        count = len(plugins)
        self._title_label.setText(f"{self._page_title} ({count})")

        # 3. 全部工具页：无工具时显示空提示
        if self._is_all_page:
            if not plugins:
                self._empty_label.show()
                self._scroll.hide()
                return
            self._empty_label.hide()
            self._scroll.show()

        # 4. 创建新卡片并加入布局
        for i, plugin in enumerate(plugins):
            card = ToolCard(plugin)
            self._grid.addWidget(card)
            self.tool_cards.append(card)

        # 5. 分类页：末尾放添加卡片
        if not self._is_all_page:
            self._place_add_card()


class MainWindow(FluentWindow):
    """应用程序主窗口 - Fluent 风格"""

    def __init__(self):
        super().__init__()
        self.pm = PluginManager()
        self.cm = CategoryManager()
        self.sm = ShareManager()

        self._category_pages = {}  # category_name -> ToolGridPage
        self._all_page = None
        self._state_tooltip = None  # 安装依赖状态提示
        self._install_thread = None

        self._init_window()
        self._init_navigation()

    def _init_window(self):
        self.setWindowTitle("Treas - 淼淼百宝箱")
        self.setMinimumSize(900, 600)
        self.resize(1100, 700)
        # 使用自定义图标（Windows 使用 ICO 含多尺寸，其他平台使用 PNG）
        if sys.platform == 'win32':
            icon_name = 'icon.ico'
        else:
            icon_name = 'icon_1024.png'
        if getattr(sys, 'frozen', False):
            icon_path = os.path.join(sys._MEIPASS, 'resources', icon_name)
        else:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            icon_path = os.path.join(project_root, 'resources', icon_name)
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        else:
            self.setWindowIcon(FluentIcon.APPLICATION.icon())

        # macOS：标题栏适配（DBeaver 风格 - 交通灯+标题独占一行，全宽）
        if sys.platform == 'darwin':
            # 隐藏窗口图标
            self.titleBar.iconLabel.hide()
            # 隐藏导航栏返回按钮
            self.navigationInterface.setReturnButtonVisible(False)
            # 标题栏高度：macOS 标准约 28px
            TITLE_BAR_H = 28
            self.titleBar.setFixedHeight(TITLE_BAR_H)
            # 显示标题文字（FluentWidgetTitleBar 在 macOS 上默认隐藏了）
            self.titleBar.titleLabel.show()
            self.titleBar.titleLabel.setStyleSheet(
                "font-size: 13px; font-weight: 500; color: #333;"
            )
            # 标题居中：清空布局中多余的隐藏元素，重建干净布局
            tb = self.titleBar
            # 移除所有子项（iconLabel, titleLabel, buttonLayout 等）
            while tb.hBoxLayout.count():
                item = tb.hBoxLayout.takeAt(0)
                if item.widget():
                    item.widget().setParent(None)
                elif item.layout():
                    # 子布局中的 widget 也解绑
                    while item.layout().count():
                        sub = item.layout().takeAt(0)
                        if sub.widget():
                            sub.widget().setParent(None)

            # 重建：[spacing 78px] [stretch] [titleLabel] [stretch] [spacing 78px]
            # 左右各 78px 对称，标题视觉居中不受交通灯影响
            tb.hBoxLayout.addSpacing(78)
            tb.hBoxLayout.addStretch(1)
            tb.hBoxLayout.addWidget(tb.titleLabel, 0, Qt.AlignVCenter)
            tb.hBoxLayout.addStretch(1)
            tb.hBoxLayout.addSpacing(78)

            # 导航面板内容下移，避免与标题栏重叠
            self.navigationInterface.panel.layout().setContentsMargins(0, 28, 0, 0)
            # 主内容区顶部边距也设为 28px，与导航区对齐
            self.widgetLayout.setContentsMargins(0, 28, 0, 0)
            # 标题栏横跨全宽（覆盖 resizeEvent 的行为）
            self.titleBar.move(0, 0)
            self.titleBar.resize(self.width(), self.titleBar.height())

        # 缩小导航栏展开宽度 (默认约 300，太宽)
        self.navigationInterface.setExpandWidth(200)

        # 延迟安装导航项的右键菜单（需要在导航面板完全构建后）
        from PyQt5.QtCore import QTimer
        QTimer.singleShot(100, self._install_nav_context_menus)

    def _init_navigation(self):
        """初始化导航栏"""
        # 「全部工具」页
        self._all_page = ToolGridPage(self, show_actions=True)
        self._all_page.setObjectName("allPage")
        self.addSubInterface(self._all_page, FluentIcon.HOME, "全部工具")

        # 加载分类页面
        self._load_category_pages()

        # 刷新全部工具页内容
        self._refresh_all_page()

    def _load_category_pages(self):
        """加载分类页面到导航"""
        categories = self.cm.get_all()

        for cat in categories:
            plugins = self.pm.get_plugins_by_category(cat["name"])
            page = ToolGridPage(self, title=cat["name"])
            page.setObjectName(f"catPage_{cat['id']}")
            page.update_plugins(plugins)
            icon = fluent_icon_from_name(cat.get("icon", "APPLICATION"))

            self.addSubInterface(page, icon, cat["name"])
            self._category_pages[cat["name"]] = page

            # 连接卡片信号
            self._connect_card_signals(page)

    def _connect_card_signals(self, page: ToolGridPage):
        """连接页面中卡片的信号"""
        for card in page.tool_cards:
            try:
                card.open_requested.disconnect()
            except Exception:
                pass
            try:
                card.export_requested.disconnect()
            except Exception:
                pass
            try:
                card.delete_requested.disconnect()
            except Exception:
                pass
            card.open_requested.connect(self._open_plugin)
            card.export_requested.connect(self._export_single_plugin)
            card.delete_requested.connect(self._delete_plugin)
            card.change_category_requested.connect(self._change_plugin_category)
            card.install_deps_requested.connect(self._install_plugin_dependencies)

    def _refresh_all_page(self):
        """刷新全部工具页"""
        all_plugins = self.pm.list_plugins()
        self._all_page.update_plugins(all_plugins)
        self._connect_card_signals(self._all_page)

    def _refresh_category_pages(self):
        """刷新分类页内容"""
        for name, page in self._category_pages.items():
            plugins = self.pm.get_plugins_by_category(name)
            page.update_plugins(plugins)
            self._connect_card_signals(page)

    def _add_tool_to_category(self, category_name: str):
        """向指定分类添加工具"""
        # 获取所有未被分类的工具
        all_plugins = self.pm.list_plugins()
        uncategorized = [p for p in all_plugins if not p.get("_db_category")]

        if not uncategorized:
            # 无未分类工具 → 导入插件
            self._import_plugin()
            return

        # 弹出多选对话框
        dialog = AddToolDialog(self, category_name=category_name, uncategorized_tools=uncategorized)
        if dialog.exec_() != QDialog.Accepted:
            return

        selected = dialog.get_selected_tools()
        if not selected:
            return

        # 批量设置分类
        for tool in selected:
            self.pm.set_plugin_category(tool["id"], category_name)

        self.refresh_all()
        names = "、".join(t["name"] for t in selected)
        InfoBar.success(
            "已添加",
            f"已将 {names} 加入「{category_name}」",
            parent=self,
            duration=2000,
            position=InfoBarPosition.TOP,
        )

    def refresh_all(self):
        """刷新所有页面内容（不重建导航）"""
        self._refresh_category_pages()
        self._refresh_all_page()

    def _add_category(self):
        dialog = CategoryDialog(self)
        if dialog.exec_() == QDialog.Accepted:
            data = dialog.get_data()
            try:
                max_order = len(self.cm.get_all())
                icon_name = data.get("icon", "APPLICATION")
                cat_id = self.cm.create(data["name"], icon_name, max_order + 1)

                # 添加新页面到导航
                page = ToolGridPage(self, title=data["name"])
                page.setObjectName(f"catPage_{cat_id}")
                icon = fluent_icon_from_name(icon_name)
                self.addSubInterface(page, icon, data["name"])
                self._category_pages[data["name"]] = page

                self._refresh_all_page()

                InfoBar.success(
                    "成功",
                    f"分类「{data['name']}」已创建",
                    parent=self,
                    duration=3000,
                    position=InfoBarPosition.TOP,
                )
            except Exception as e:
                InfoBar.error(
                    "错误",
                    f"创建分类失败: {e}",
                    parent=self,
                    duration=3000,
                    position=InfoBarPosition.TOP,
                )

    def _manage_category_from_toolbar(self):
        """管理分类 - 从工具栏触发"""
        categories = self.cm.get_all()
        if not categories:
            InfoBar.warning("提示", "暂无分类可管理", parent=self, duration=2000)
            return

        menu = RoundMenu(parent=self)
        for cat in categories:
            action = Action(FluentIcon.EDIT.icon(), cat["name"])
            action.triggered.connect(
                lambda checked, c=cat: self._edit_category(c)
            )
            menu.addAction(action)

        menu.addSeparator()

        import_action = Action(FluentIcon.DOWNLOAD.icon(), "导入插件包")
        import_action.triggered.connect(self._import_plugin)
        menu.addAction(import_action)

        menu.exec_(self.mapToGlobal(self.rect().center()))

    def _edit_category(self, cat: dict):
        """编辑分类"""
        dialog = CategoryDialog(self, cat)
        if dialog.exec_() == QDialog.Accepted:
            data = dialog.get_data()
            action = data.get("action")
            if action == "delete":
                msg = MessageBox(
                    "确认删除",
                    f"确定要删除分类「{cat['name']}」吗？",
                    self,
                )
                if msg.exec():
                    self.cm.delete(cat["id"])
                    # 标记页面待删除（实际无法从导航移除，只清空内容）
                    if cat["name"] in self._category_pages:
                        page = self._category_pages[cat["name"]]
                        page.update_plugins([])
                        page._title_label.setText(f"{cat['name']} (已删除)")
                    del self._category_pages[cat["name"]]
                    self._refresh_all_page()
                    InfoBar.success(
                        "已删除",
                        f"分类「{cat['name']}」已删除（重启后生效）",
                        parent=self,
                        duration=3000,
                    )
            else:
                try:
                    self.cm.update(cat["id"], name=data["name"], icon=data.get("icon"))
                    # 更新页面标题
                    if cat["name"] in self._category_pages:
                        page = self._category_pages[cat["name"]]
                        page._page_title = data["name"]
                        page._title_label.setText(f"{data['name']} ({len(page._plugins)})")
                        # 更新映射
                        self._category_pages[data["name"]] = page
                        if data["name"] != cat["name"]:
                            del self._category_pages[cat["name"]]
                    self._refresh_all_page()
                    InfoBar.success(
                        "已更新",
                        "分类信息已更新",
                        parent=self,
                        duration=3000,
                    )
                except Exception as e:
                    InfoBar.error("错误", f"更新失败: {e}", parent=self, duration=3000)

    def _open_plugin(self, plugin_id: str):
        plugin = self.pm.get_plugin(plugin_id)
        if plugin is None:
            # 展示真实失败原因(此前只写控制台,打包版用户只看到插件 ID 无从排查)
            reason = self.pm.get_last_load_error(plugin_id) or "未知原因"
            msg = MessageBox(
                "无法加载插件",
                f"插件 {plugin_id} 加载失败:\n\n{reason}\n\n"
                "常见原因:缺少第三方依赖(在卡片上点「安装依赖」)、"
                "插件代码与本版本不兼容。",
                self,
            )
            msg.yesButton.setText("关闭")
            msg.cancelButton.hide()
            msg.exec()
            return
        self.pm.open_plugin_window(plugin_id, self)

    def _change_plugin_category(self, plugin_id: str):
        """修改插件分类"""
        categories = self.cm.get_all()
        cat_names = [c["name"] for c in categories]
        # 添加"无分类"选项
        items = ["无分类"] + cat_names

        # 获取当前分类
        current_cat = self.pm.get_plugin_category_name(plugin_id)
        current_text = current_cat if current_cat else "无分类"

        item, ok = QInputDialog.getItem(
            self, "修改分类",
            f"选择工具「{plugin_id}」的分类:",
            items,
            items.index(current_text) if current_text in items else 0,
            False,
        )
        if not ok:
            return

        new_cat = None if item == "无分类" else item
        self.pm.set_plugin_category(plugin_id, new_cat)
        self.refresh_all()
        InfoBar.success(
            "已更新",
            f"工具分类已修改为「{item}」",
            parent=self,
            duration=2000,
            position=InfoBarPosition.TOP,
        )

    def _import_plugin(self):
        zip_path, _ = QFileDialog.getOpenFileName(
            self, "选择插件包", "", "Zip 文件 (*.zip)",
            options=QFileDialog.DontUseNativeDialog,
        )
        if not zip_path:
            return
        try:
            plugin_id = self.sm.import_plugin(zip_path)

            # 导入成功后，弹出分类选择
            categories = self.cm.get_all()
            cat_names = [c["name"] for c in categories]
            items = ["不选择（仅在全部工具中显示）"] + cat_names

            item, ok = QInputDialog.getItem(
                self, "选择分类",
                f"插件「{plugin_id}」导入成功，请选择分类:",
                items, 0, False,
            )
            if ok and item != items[0]:
                self.pm.set_plugin_category(plugin_id, item)

            # 依赖缺失检查:导入后立即提示安装
            # (此前导入流程不含依赖检查,缺依赖的插件要等用户在卡片上
            #  看到「缺少依赖」才能安装;旧发行版甚至无此 UI,直接加载失败)
            from src.core.dependency_manager import DependencyManager
            if DependencyManager().get_missing_dependencies(plugin_id):
                self._install_plugin_dependencies(plugin_id)

            self.refresh_all()
            InfoBar.success(
                "导入成功",
                f"插件 {plugin_id} 已成功导入",
                parent=self,
                duration=3000,
            )
        except Exception as e:
            InfoBar.error("导入失败", str(e), parent=self, duration=5000)

    def _export_plugin(self):
        plugins = self.pm.list_plugins()
        if not plugins:
            InfoBar.info("提示", "暂无可导出的插件", parent=self, duration=2000)
            return
        names = [f"{p['name']} ({p['id']})" for p in plugins]
        name, ok = QInputDialog.getItem(
            self, "导出插件", "选择要导出的插件:", names, 0, False
        )
        if not ok:
            return
        plugin_id = name.split("(")[-1].rstrip(")")
        self._export_single_plugin(plugin_id)

    def _export_single_plugin(self, plugin_id: str):
        try:
            zip_path = self.sm.export_plugin(plugin_id)
            InfoBar.success(
                "导出成功",
                f"已导出到: {zip_path}",
                parent=self,
                duration=5000,
            )
        except Exception as e:
            InfoBar.error("导出失败", str(e), parent=self, duration=5000)

    def _delete_plugin(self, plugin_id: str):
        """删除插件"""
        meta = self.pm.get_plugin_meta(plugin_id)
        if not meta:
            return

        plugin_name = meta.get("name", plugin_id)
        is_builtin = self.pm.is_builtin(plugin_id)

        # 根据是否内置插件显示不同提示
        if is_builtin:
            hint = f"确定要删除内置工具「{plugin_name}」吗？\n\n可通过「重置内置工具」按钮恢复。"
            msg = MessageBox("确认删除", hint, self)
            if not msg.exec():
                return
            keep_data = True  # 内置插件不涉及数据删除
        else:
            # 自定义插件：检查是否有数据库
            db_info = self.pm.get_plugin_db_info(plugin_id)
            if db_info["has_db"] and db_info["db_exists"]:
                keep_data = self._show_delete_with_data_dialog(plugin_name, db_info)
                if keep_data is None:
                    return  # 用户取消
            else:
                hint = f"确定要删除工具「{plugin_name}」吗？"
                msg = MessageBox("确认删除", hint, self)
                if not msg.exec():
                    return
                keep_data = True

        try:
            self.pm.delete_plugin(plugin_id, keep_data=keep_data)
            self.refresh_all()
            data_msg = ""
            if not is_builtin:
                data_msg = "（数据已保留）" if keep_data else "（数据已清除）"
            InfoBar.success(
                "已删除",
                f"工具「{plugin_name}」已删除{data_msg}",
                parent=self,
                duration=3000,
                position=InfoBarPosition.TOP,
            )
        except Exception as e:
            InfoBar.error(
                "删除失败",
                str(e),
                parent=self,
                duration=3000,
                position=InfoBarPosition.TOP,
            )

    def _show_delete_with_data_dialog(self, plugin_name: str, db_info: dict):
        """显示自定义插件的删除对话框（含数据保留选项）

        Returns:
            True: 保留数据并删除
            False: 彻底删除（含数据）
            None: 用户取消
        """
        size_str = self._format_file_size(db_info["db_size"])

        dialog = QDialog(self)
        dialog.setWindowTitle("确认删除")
        dialog.setMinimumWidth(400)
        layout = QVBoxLayout(dialog)

        # 提示文字
        from PyQt5.QtWidgets import QRadioButton, QButtonGroup

        hint = QLabel(f"确定要删除工具「{plugin_name}」吗？\n\n"
                      f"该工具包含数据文件（{size_str}），请选择处理方式：")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # 选项
        group = QButtonGroup(dialog)
        radio_keep = QRadioButton(f"保留数据并删除插件（数据文件：{size_str}）")
        radio_delete = QRadioButton("彻底删除（同时清除所有数据）")
        shared_with = db_info.get("shared_with", [])
        if shared_with:
            radio_delete.setEnabled(False)
            radio_delete.setText("共享数据仍被其他工具使用，必须保留：" + ", ".join(shared_with))
        radio_keep.setChecked(True)
        group.addButton(radio_keep)
        group.addButton(radio_delete)
        layout.addWidget(radio_keep)
        layout.addWidget(radio_delete)

        # 按钮
        btn_layout = QHBoxLayout()
        cancel_btn = PushButton("取消")
        confirm_btn = PrimaryPushButton("确认删除")
        btn_layout.addStretch()
        btn_layout.addWidget(cancel_btn)
        btn_layout.addWidget(confirm_btn)
        layout.addLayout(btn_layout)

        result = [None]

        def on_cancel():
            result[0] = None
            dialog.reject()

        def on_confirm():
            result[0] = radio_keep.isChecked()  # True=保留, False=彻底删除
            dialog.accept()

        cancel_btn.clicked.connect(on_cancel)
        confirm_btn.clicked.connect(on_confirm)

        dialog.exec_()
        return result[0]

    @staticmethod
    def _format_file_size(size_bytes: int) -> str:
        """格式化文件大小"""
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        else:
            return f"{size_bytes / (1024 * 1024):.1f} MB"

    def _reset_builtin_plugins(self):
        """重置所有内置工具（恢复被删除的内置工具）"""
        count = self.pm.reset_builtin_plugins()
        if count > 0:
            self.refresh_all()
            InfoBar.success(
                "重置成功",
                f"已恢复 {count} 个内置工具",
                parent=self,
                duration=3000,
                position=InfoBarPosition.TOP,
            )
        else:
            InfoBar.info(
                "提示",
                "所有内置工具均未隐藏，无需重置",
                parent=self,
                duration=2000,
                position=InfoBarPosition.TOP,
            )

    def _install_plugin_dependencies(self, plugin_id: str):
        """安装插件的缺失依赖"""
        from src.core.dependency_manager import DependencyManager
        from PyQt5.QtCore import QThread

        if self._install_thread is not None:
            InfoBar.info("正在安装依赖", "请等待当前安装完成后再试。", parent=self, duration=2000)
            return

        dm = DependencyManager()
        missing = dm.get_missing_dependencies(plugin_id)

        if not missing:
            InfoBar.info("提示", "无缺失依赖", parent=self, duration=2000)
            return

        # 构建安装列表
        packages = []
        details = []
        for pkg_name, version_spec in missing:
            if version_spec:
                packages.append(f"{pkg_name}{version_spec}")
                details.append(f"{pkg_name} {version_spec}")
            else:
                packages.append(pkg_name)
                details.append(pkg_name)

        # 确认安装
        msg = MessageBox(
            "安装依赖",
            f"工具「{plugin_id}」需要安装以下依赖:\n\n"
            + "\n".join(f"  • {d}" for d in details)
            + "\n\n确认安装？",
            self,
        )
        if not msg.exec():
            return

        # 显示状态提示（带旋转动画，跨平台通用，居中显示）
        self._state_tooltip = StateToolTip(
            "正在安装依赖...",
            f"正在安装: {', '.join(details)}，请稍候...",
            self,
        )
        # 延迟居中（先 show 让控件获得实际尺寸，再移动到窗口中央）
        self._state_tooltip.show()
        from PyQt5.QtCore import QTimer
        def _center_tooltip():
            if self._state_tooltip:
                self._state_tooltip.move(
                    (self.width() - self._state_tooltip.width()) // 2,
                    (self.height() - self._state_tooltip.height()) // 2,
                )
        QTimer.singleShot(0, _center_tooltip)

        # 在后台线程中安装
        class InstallThread(QThread):
            success = False
            message = ""

            def __init__(self, pkgs, dep_mgr):
                super().__init__(self_window)
                self.pkgs = pkgs
                self.dep_mgr = dep_mgr

            def run(self):
                try:
                    self.success, self.message = self.dep_mgr.install_dependencies(self.pkgs)
                except Exception as exc:
                    self.success, self.message = False, str(exc)

        self_window = self
        thread = InstallThread(packages, dm)
        self._install_thread = thread
        thread.finished.connect(
            lambda: self._on_deps_installed(plugin_id, thread)
        )
        thread.start()

    def _on_deps_installed(self, plugin_id: str, thread):
        """依赖安装完成回调"""
        if hasattr(self, '_state_tooltip') and self._state_tooltip:
            if thread.success:
                self._state_tooltip.setContent("依赖安装成功 ✅")
                self._state_tooltip.setState(True)
                self._state_tooltip = None
            else:
                self._state_tooltip.setContent(f"安装失败: {thread.message}")
                self._state_tooltip.setState(False)
                self._state_tooltip = None

        if self._install_thread is thread:
            self._install_thread = None
        thread.deleteLater()
        if thread.success:
            self.refresh_all()

    def closeEvent(self, event):
        if self._install_thread is not None:
            InfoBar.info("正在安装依赖", "请等待安装完成后再关闭。", parent=self, duration=2000)
            event.ignore()
            return
        super().closeEvent(event)

    def resizeEvent(self, e):
        """重写：macOS 上标题栏横跨全宽"""
        if sys.platform == 'darwin':
            self.titleBar.move(0, 0)
            self.titleBar.resize(self.width(), self.titleBar.height())
        else:
            super().resizeEvent(e)

    def systemTitleBarRect(self, size: QSize):
        """macOS 系统交通灯按钮位置 - 左上角"""
        from PyQt5.QtCore import QRect
        return QRect(0, 0 if self.isFullScreen() else 2, 75, size.height())

    # ========== 导航栏右键排序 ==========

    def eventFilter(self, obj, event):
        """事件过滤器 - 捕获导航项右键点击"""
        from PyQt5.QtCore import QEvent
        if hasattr(self, '_nav_cat_map') and obj in self._nav_cat_map:
            if event.type() == QEvent.ContextMenu:
                cat_name = self._nav_cat_map[obj]
                global_pos = event.globalPos()
                self._show_nav_context_menu(cat_name, global_pos)
                return True
        return super().eventFilter(obj, event)

    def _show_nav_context_menu(self, cat_name, global_pos):
        """显示导航项右键菜单"""
        categories = self.cm.get_all()
        cat = next((c for c in categories if c["name"] == cat_name), None)
        if not cat:
            return

        clicked_idx = next(
            (i for i, c in enumerate(categories) if c["id"] == cat["id"]),
            None,
        )
        if clicked_idx is None:
            return

        menu = RoundMenu(parent=self)

        # 编辑分类
        edit_action = Action(FluentIcon.EDIT.icon(), "编辑分类")
        edit_action.triggered.connect(lambda: self._edit_category(cat))
        menu.addAction(edit_action)

        menu.addSeparator()

        if clicked_idx > 0:
            up_action = Action(FluentIcon.UP.icon(), "上移")
            up_action.triggered.connect(lambda: self._move_category(cat, "up"))
            menu.addAction(up_action)

        if clicked_idx < len(categories) - 1:
            down_action = Action(FluentIcon.DOWN.icon(), "下移")
            down_action.triggered.connect(lambda: self._move_category(cat, "down"))
            menu.addAction(down_action)

        menu.exec_(global_pos)

    def _install_nav_context_menus(self):
        """为每个分类导航项安装事件过滤器（右键菜单）"""
        panel = self.navigationInterface.panel
        self._nav_cat_map = {}  # nav_widget -> cat_name
        for cat_name, page in self._category_pages.items():
            obj_name = page.objectName()
            if obj_name in panel.items:
                nav_widget = panel.items[obj_name].widget
                self._nav_cat_map[nav_widget] = cat_name
                nav_widget.installEventFilter(self)

    def _move_category(self, cat: dict, direction: str):
        """移动分类顺序（up / down）"""
        categories = self.cm.get_all()
        cat_ids = [c["id"] for c in categories]

        idx = next(
            (i for i, c in enumerate(categories) if c["id"] == cat["id"]),
            None,
        )
        if idx is None:
            return

        if direction == "up" and idx > 0:
            cat_ids[idx], cat_ids[idx - 1] = cat_ids[idx - 1], cat_ids[idx]
        elif direction == "down" and idx < len(cat_ids) - 1:
            cat_ids[idx], cat_ids[idx + 1] = cat_ids[idx + 1], cat_ids[idx]
        else:
            return

        # 更新数据库排序
        self.cm.update_order(cat_ids)

        # 即时重建导航顺序
        self._rebuild_navigation()

        InfoBar.success(
            "排序已更新",
            f"分类「{cat['name']}」已{'上移' if direction == 'up' else '下移'}",
            parent=self,
            duration=2000,
            position=InfoBarPosition.TOP,
        )

    def _rebuild_navigation(self):
        """重建导航栏分类顺序（即时生效）"""
        # 1. 从导航中移除所有分类页面（不删除页面对象）
        old_pages = {}
        for name in list(self._category_pages.keys()):
            page = self._category_pages[name]
            old_pages[name] = page
            # 从导航中移除（只移除导航项，不操作 stackedWidget）
            self.navigationInterface.removeWidget(page.objectName())
        self._category_pages.clear()

        # 2. 按新顺序重新追加到导航末尾
        categories = self.cm.get_all()
        for cat in categories:
            name = cat["name"]
            page = old_pages[name]
            routeKey = page.objectName()
            icon = fluent_icon_from_name(cat.get("icon", "APPLICATION"))

            # addItem 会追加到导航列表末尾
            self.navigationInterface.addItem(
                routeKey=routeKey,
                icon=icon,
                text=name,
                onClick=lambda checked=False, p=page: self.switchTo(p),
                selectable=True,
                tooltip=name,
            )

            self._category_pages[name] = page

        # 3. 重新安装右键菜单
        self._install_nav_context_menus()
