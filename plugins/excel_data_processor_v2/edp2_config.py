"""v2 配置层 — schema v2:版本化、含数据源、模板指纹、v1 迁移

v1 的痛点(DESIGN.md §1.6):配置只存 fields,不存数据源与模板信息,
重开后数据源全部重配、改名后公式全挂。v2 配置为自包含单元:

schema v2:
    {
      "version": 2,
      "name": "...",
      "created_at": "...", "updated_at": "...",
      "template": {"path", "headers", "fingerprint"},
      "seed": {"field", "formula", "dedup"},
      "fields": [{name, value_type, precision, formula, enabled}],
      "data_sources": [{name, path, sheet, header_row,
                        pivot: {row_field, value_field, agg_func,
                                filter_field, filter_value} | null}]
    }
"""

import hashlib
import json
import os
import re
from datetime import datetime
from typing import Dict, List, Optional

CONFIG_VERSION = 2


# ── 指纹 ──────────────────────────────────────────────────

def fingerprint(headers: List[str]) -> str:
    """模板表头指纹(sha1),用于加载配置时校验模板是否匹配"""
    payload = json.dumps(list(headers), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


# ── 构建 ──────────────────────────────────────────────────

def build_config(
    name: str,
    template_path: str,
    headers: List[str],
    seed: dict,
    fields: List[dict],
    data_sources: List[dict],
    created_at: Optional[str] = None,
) -> dict:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "version": CONFIG_VERSION,
        "name": name,
        "created_at": created_at or now,
        "updated_at": now,
        "template": {
            "path": template_path,
            "headers": list(headers),
            "fingerprint": fingerprint(headers),
        },
        "seed": {
            "field": seed.get("field", ""),
            "formula": seed.get("formula", ""),
            "dedup": bool(seed.get("dedup", True)),
        },
        "fields": fields,
        "data_sources": data_sources,
    }


# ── 读写 ──────────────────────────────────────────────────

def safe_name(name: str) -> str:
    safe = "".join(c for c in name if c not in r'\/:*?"<>|').strip()
    return safe or "untitled"


def config_path(configs_dir: str, name: str) -> str:
    return os.path.join(configs_dir, f"{safe_name(name)}.json")


def save_config(configs_dir: str, data: dict) -> str:
    os.makedirs(configs_dir, exist_ok=True)
    data = dict(data)
    data["version"] = CONFIG_VERSION
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    path = config_path(configs_dir, data.get("name", "untitled"))
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    return path


def load_config(configs_dir: str, name: str) -> dict:
    """加载并按版本迁移到当前 schema"""
    path = config_path(configs_dir, name)
    with open(path, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    return migrate(data)


def list_configs(configs_dir: str) -> List[dict]:
    if not os.path.isdir(configs_dir):
        return []
    items = []
    for fn in os.listdir(configs_dir):
        if not fn.endswith(".json"):
            continue
        full = os.path.join(configs_dir, fn)
        try:
            with open(full, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            items.append({
                "name": data.get("name", os.path.splitext(fn)[0]),
                "file": full,
                "saved_at": data.get("updated_at", data.get("saved_at", "")),
                "field_count": len(data.get("fields", [])),
                "source_count": len(data.get("data_sources", [])),
                "mtime": os.path.getmtime(full),
            })
        except Exception:
            continue
    items.sort(key=lambda x: x.get("mtime", 0), reverse=True)
    return items


def delete_config(configs_dir: str, name: str) -> bool:
    path = config_path(configs_dir, name)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


# ── 校验 ──────────────────────────────────────────────────

def check_template_match(config: dict, current_headers: List[str]) -> Optional[str]:
    """配置与当前模板的匹配校验。

    返回 None 表示匹配;否则返回人类可读的差异报告(不抛异常,由 UI 决定是否继续)。
    """
    tpl = config.get("template", {})
    cfg_headers = tpl.get("headers", [])
    if not cfg_headers:
        return None
    if tpl.get("fingerprint") == fingerprint(current_headers):
        return None
    missing = [h for h in cfg_headers if h not in current_headers]
    extra = [h for h in current_headers if h not in cfg_headers]
    parts = []
    if missing:
        parts.append(f"配置含当前模板没有的字段: {', '.join(missing[:5])}"
                     + ("…" if len(missing) > 5 else ""))
    if extra:
        parts.append(f"当前模板含配置没有的字段: {', '.join(extra[:5])}"
                     + ("…" if len(extra) > 5 else ""))
    if not parts:
        parts.append("字段顺序发生变化")
    return "模板与配置不匹配(可能已更换模板)。" + ";".join(parts)


# ── 迁移 ──────────────────────────────────────────────────

def migrate(data: dict) -> dict:
    """按 version 逐级迁移到当前 schema"""
    version = data.get("version", 1)
    if version >= CONFIG_VERSION:
        return data
    if version == 1:
        data = migrate_v1(data)
    return data


def migrate_v1(data: dict) -> dict:
    """v1 → v2:
    - fields 中的 is_seed 字段提升为顶层 seed 配置
    - 种子公式的 ">> 提取器" 语法翻译为 "| 管道" 语法
    - 数据源无法恢复(v1 未存储),置空并标记 migrated 提示
    """
    fields_in = data.get("fields", [])
    seed_field = ""
    seed_formula = ""
    fields_out: List[dict] = []
    for i, fd in enumerate(fields_in):
        formula = fd.get("formula", "")
        is_seed = bool(fd.get("is_seed", i == 0))
        if is_seed:
            seed_field = fd.get("name", "")
            seed_formula = _translate_seed_formula(formula)
            fields_out.append({
                "name": fd.get("name", f"字段{i+1}"),
                "value_type": fd.get("value_type", "text"),
                "precision": fd.get("precision", 2),
                "formula": "",       # 种子字段公式移入 seed 配置
                "enabled": bool(fd.get("enabled", True)),
            })
        else:
            fields_out.append({
                "name": fd.get("name", f"字段{i+1}"),
                "value_type": fd.get("value_type", "text"),
                "precision": fd.get("precision", 2),
                "formula": formula,
                "enabled": bool(fd.get("enabled", True)),
            })

    return build_config(
        name=data.get("name", "迁移配置"),
        template_path="",
        headers=[f["name"] for f in fields_out],
        seed={"field": seed_field, "formula": seed_formula, "dedup": True},
        fields=fields_out,
        data_sources=[],
        created_at=data.get("saved_at"),
    )


def _translate_seed_formula(formula: str) -> str:
    """v1 种子语法 → v2 管道语法:
    数据源A!列名 >> SPLIT(" ", 0)  →  数据源A!列名 | SPLIT(" ", 0)
    (管道自动把当前值作为函数第一个参数,提取器参数原样顺延)
    """
    if ">>" not in formula:
        return formula.strip()
    ref_part, extractor = formula.split(">>", 1)
    ref = ref_part.strip()
    extractor = extractor.strip()
    m = re.match(r'^(\w+)\s*\((.*)\)$', extractor)
    if not m:
        return ref       # 无法解析的提取器,丢弃(保留引用部分)
    name = m.group(1).upper()
    args = m.group(2).strip()
    stage = f"{name}({args})" if args else f"{name}()"
    return f"{ref} | {stage}"
