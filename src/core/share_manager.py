"""分享管理器 - 插件的导入/导出"""

import os
import shutil
import zipfile
from src.core.plugin_manager import PluginManager
from src.core.paths import get_export_dir, get_plugins_dir, is_valid_plugin_id


class ShareManager:
    """插件导入导出管理"""

    def __init__(self):
        self.pm = PluginManager()
        self.export_dir = get_export_dir()
        self.plugins_dir = get_plugins_dir()

    def export_plugin(self, plugin_id: str) -> str:
        """将插件打包为 zip 文件（含 requirements.txt），返回 zip 路径"""
        meta = self.pm.get_plugin_meta(plugin_id)
        if not meta:
            raise ValueError(f"插件 {plugin_id} 不存在")

        plugin_dir = self.pm._plugins[plugin_id]["dir"]
        if not os.path.isdir(plugin_dir):
            raise ValueError(f"插件目录不存在: {plugin_dir}")

        zip_name = f"{plugin_id}_v{meta.get('version', '1.0.0')}.zip"
        zip_path = os.path.join(self.export_dir, zip_name)

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(plugin_dir):
                # 跳过字节码缓存与系统杂项,保持分享包干净
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for file in files:
                    if file.endswith((".pyc", ".pyo", ".DS_Store")):
                        continue
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, plugin_dir)
                    zf.write(file_path, arcname)

            # 自动生成 requirements.txt（从 plugin.json 的 dependencies）
            dependencies = meta.get("dependencies", [])
            if dependencies:
                import io
                req_content = "\n".join(dependencies) + "\n"
                zf.writestr("requirements.txt", req_content)

        return zip_path

    # 导入校验上限(防 zip 炸弹;测试可覆写)
    MAX_ZIP_ENTRIES = 2000
    MAX_ZIP_TOTAL_SIZE = 200 * 1024 * 1024   # 200MB 未压缩总量

    def import_plugin(self, zip_path: str) -> str:
        """从 zip 文件导入插件(解压与清单全面校验后落盘),返回 plugin_id"""
        if not os.path.exists(zip_path):
            raise ValueError(f"文件不存在: {zip_path}")

        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            self._safe_extract(zip_path, tmp_dir)
            meta = self._validate_manifest(tmp_dir)
            plugin_id = meta["id"]

            # 先完整复制到同一文件系统，再替换；复制失败不会破坏旧版本。
            dest_dir = os.path.join(self.plugins_dir, plugin_id)
            with tempfile.TemporaryDirectory(prefix=".import-", dir=self.plugins_dir) as stage:
                staged_dir = os.path.join(stage, "new")
                backup_dir = os.path.join(stage, "old")
                shutil.copytree(tmp_dir, staged_dir)
                for cache_root, dirs, _ in os.walk(staged_dir):
                    if "__pycache__" in dirs:
                        shutil.rmtree(os.path.join(cache_root, "__pycache__"))
                        dirs.remove("__pycache__")
                replacing = os.path.exists(dest_dir)
                if replacing:
                    self.pm.unload_plugin(plugin_id)
                    os.replace(dest_dir, backup_dir)
                try:
                    os.replace(staged_dir, dest_dir)
                except OSError:
                    if replacing:
                        os.replace(backup_dir, dest_dir)
                    raise
                if replacing:
                    self.pm.forget_plugin(plugin_id)

        # 清除可能残留的隐藏标记（防御性处理）
        self.pm.db.execute(
            "DELETE FROM hidden_tools WHERE plugin_id = ?", (plugin_id,)
        )

        # 重新发现插件
        self.pm.discover_plugins()
        return plugin_id

    # ── 导入校验(阶段 1.1)─────────────────────────────────

    def _safe_extract(self, zip_path: str, dest_dir: str):
        """带校验的安全解压:条目数/解压总量/成员路径三重检查"""
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()

            if len(infos) > self.MAX_ZIP_ENTRIES:
                raise ValueError(
                    f"无效的插件包: 条目数 {len(infos)} 超过上限 {self.MAX_ZIP_ENTRIES}")

            total = sum(i.file_size for i in infos if not i.is_dir())
            if total > self.MAX_ZIP_TOTAL_SIZE:
                raise ValueError(
                    f"无效的插件包: 解压总量 {total / 1024 / 1024:.0f}MB "
                    f"超过上限 {self.MAX_ZIP_TOTAL_SIZE // 1024 // 1024}MB")

            # 成员路径:归一化后必须落在目标目录内(防 zip-slip 穿越写入)
            dest_root = os.path.realpath(dest_dir)
            for info in infos:
                name = info.filename
                if name.startswith(("/", "\\")) or ":" in name.split("/")[0]:
                    raise ValueError(f"无效的插件包: 成员路径为绝对路径: {name!r}")
                target = os.path.realpath(os.path.join(dest_root, name))
                if not (target == dest_root or target.startswith(dest_root + os.sep)):
                    raise ValueError(f"无效的插件包: 成员路径越界: {name!r}")

            zf.extractall(dest_dir)

    def _validate_manifest(self, plugin_dir: str) -> dict:
        """解压后校验 plugin.json:ID 白名单/内置冲突/入口文件/schema"""
        import json
        manifest_path = os.path.join(plugin_dir, "plugin.json")
        if not os.path.isfile(manifest_path):
            raise ValueError("无效的插件包: 缺少 plugin.json")
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except (ValueError, OSError) as e:
            raise ValueError(f"无效的插件包: plugin.json 解析失败: {e}")
        if not isinstance(meta, dict):
            raise ValueError("无效的插件包: plugin.json 不是 JSON 对象")

        plugin_id = meta.get("id")
        if not plugin_id:
            raise ValueError("无效的插件包: plugin.json 缺少 id")
        # ID 白名单:此 ID 将拼入 plugins_dir 路径并被 rmtree,必须先校验
        if not is_valid_plugin_id(plugin_id):
            raise ValueError(
                f"无效的插件包: 插件 ID {plugin_id!r} 不合法"
                "(仅允许小写字母/数字/下划线,长度 1~64)")
        if self.pm.is_builtin(plugin_id):
            raise ValueError(f"无效的插件包: ID '{plugin_id}' 与内置插件冲突")

        entry = meta.get("entry", "widget.py")
        if not isinstance(entry, str) or not entry:
            raise ValueError("无效的插件包: entry 必须是非空字符串")
        entry_path = os.path.realpath(os.path.join(plugin_dir, entry))
        if not (entry_path == os.path.realpath(plugin_dir)
                or entry_path.startswith(os.path.realpath(plugin_dir) + os.sep)):
            raise ValueError(f"无效的插件包: entry 路径越界: {entry!r}")
        if not os.path.isfile(entry_path):
            raise ValueError(f"无效的插件包: 入口文件不存在: {entry}")

        entry_class = meta.get("entry_class", "PluginWidget")
        if not isinstance(entry_class, str) or not entry_class:
            raise ValueError("无效的插件包: entry_class 必须是非空字符串")

        for field in ("name", "version", "description"):
            v = meta.get(field)
            if v is not None and not isinstance(v, str):
                raise ValueError(f"无效的插件包: {field} 必须是字符串")

        return meta

    def list_exported(self) -> list:
        """列出已导出的插件包"""
        if not os.path.isdir(self.export_dir):
            return []
        return [
            f for f in os.listdir(self.export_dir)
            if f.endswith(".zip")
        ]