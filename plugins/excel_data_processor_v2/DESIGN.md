# Excel 数据处理 v2 — 标准化设计文档

> 状态:已实现(v2.0.0)。本文档是 v1(`plugins/excel_data_processor`)分析后的标准化重构方案,
> 同时作为 v2 的行为规范 —— 实现与本文冲突时,以测试(`tests/`)固化的行为为准并回改本文。

## 0. 工具定位

以 Excel 模板为目标结构、以「种子值」驱动行数、从多个数据源按公式取数装配,
批量产出成品报表的工具。本质是窄版 ETL:**按键驱动,跨扁平表查找 + 条件聚合 + 派生计算,按模板成型**。

四个核心抽象:

| 概念 | v2 模块 | 说明 |
|---|---|---|
| 输出模板 | `edp2_processor.read_template_headers` | 第一行表头 = 字段列表,**列序固定** |
| 种子 | `edp2_processor.extract_seed_values` | `源!列` 提取值(可去重、可管道加工),每值一行 |
| 字段公式 | `edp2_engine.FormulaEngine` | 每列一条取值逻辑,按序求值,可引用前序字段 |
| 数据源 | `edp2_models.DataSource` | 抽象接口;Excel 是一种实现,透视是派生视图 |

## 1. v1 的问题清单(标准化动因)

| # | 级别 | 问题 | v1 位置 |
|---|---|---|---|
| 1 | P0 | 种子(`>>` 提取器)与普通字段是两套公式方言 | widget `_parse_seed_extractor` |
| 2 | P0 | `A:D` 范围引用是假语义(只取第一列) | formula_engine `_parse_source_ref` |
| 3 | P0 | VLOOKUP 用列序号、LOOKUPI 用列引用,寻址不一致 | formula_engine |
| 4 | P0 | 错误静默替换为 0(未定义字段/嵌套函数失败),用户无感知 | formula_engine `_eval_arithmetic` |
| 5 | P1 | 算术用 Python `eval` 执行,优先级与 Excel 不一致 | formula_engine |
| 6 | P1 | 配置只存 fields,不含数据源/模板,重开全部重配 | widget `_save_config` |
| 7 | P1 | 无加载缓存、无索引:聚合 O(种子×字段×行) 全表扫描 | models/processor |
| 8 | P1 | SUMIFS 跨数据源时静默读错列(v1 按求和源的行取条件列) | formula_engine `_sumifs` |
| 9 | P2 | 输出一律文本格式 `@` | processor `write_output` |
| 10 | P2 | 字段上移/下移导致输出列与模板表头错位 | widget `_move_field` |
| 11 | P2 | 类型转换在流水线内完成,后续字段引用拿到的是字符串 | processor `execute_pipeline` |
| 12 | P2 | `_row_index` 以魔法键混入字段值,泄漏进输出行 | processor |

## 2. DSL 规范(统一公式语法)

### 2.1 文法(EBNF)

```ebnf
pipeline  = cmp { "|" IDENT "(" [ args ] ")" } ;   (* 管道 *)
cmp       = add { ("="|"=="|"<>"|"!="|"<"|">"|"<="|">=") add } ;
add       = mul { ("+"|"-") mul } ;
mul       = unary { ("*"|"/") unary } ;
unary     = ("-"|"+") unary | primary ;
primary   = NUMBER
          | STRING [ "!" ( STRING | IDENT ) ]        (* "源名"!"列 名" *)
          | "{" IDENT "}"                            (* {字段} *)
          | IDENT                                    (* 源!列 / 函数 / TRUE / FALSE *)
          | "(" pipeline ")" ;
args      = pipeline { "," pipeline } ;
```

- **列寻址统一**:`源名!列名`;列字母 `A`/`AA` 为位置别名;名称含空格/特殊字符用引号形式
  `"源 名"!"列 名"`。**删除 `A:D` 假范围语义**(v1 #2)。
- **管道 `|`**:`expr | F(a, b)` ≡ `F(expr, a, b)`;无参函数可省括号(`| TRIM` ≡ `| TRIM()`) —— 输入作为函数第一个参数。
  种子与普通字段同用此语法,v1 的 `>>` 提取器为其子集(v1 #1)。
- **VLOOKUP 返回列**:引号列名 `"名称"` / `源!列` / 列字母,兼容数字序号(v1 #3);仅精确匹配,近似匹配不再提供假实现。

### 2.2 值语义

| 场景 | 规则 |
|---|---|
| 数值上下文 | `None`/`""` → 0(Excel 空单元格);数字字符串去 `,`/`%` 后转换;其余 → `TYPE_MISMATCH` |
| `+` | 两侧可数值化 → 加法;任一侧为非数值字符串 → 文本拼接 |
| 聚合 | 跳过非数值单元格(Excel SUM 忽略文本) |
| 真值 | bool 自身;数值 ≠0;字符串 `FALSE`/空串为假,其余为真 |
| 比较 | 双方可数值化 → 数值比较;否则文本比较 |
| ROUND | half away from zero(Excel 语义,非 Python 银行家舍入) |

### 2.3 错误模型(不再有静默 0)

`FormulaError(code, message)`,错误码:`SYNTAX_ERROR` / `UNDEFINED_FIELD` /
`UNKNOWN_FUNCTION` / `BAD_ARGS` / `TYPE_MISMATCH` / `DIV_ZERO` / `SOURCE_NOT_FOUND` /
`COLUMN_NOT_FOUND` / `NOT_FOUND`(查找未命中)/ `INVALID_REF`(源引用出现在非法位置)。

**IFERROR(表达式, 兜底值)** 为严格模型提供用户侧兜底。行内单字段错误记录为
`RowError(行号, 种子值, 字段, 错误码, 消息)`,置空该字段但不中断整体执行。

### 2.4 函数表(24 个)

- **查找**:`VLOOKUP(值, 源!查找列, "返回列")` 精确匹配;
  `LOOKUPI(值, 源!查找列, 源!返回列)` 包含匹配、跳过空返回值
- **条件聚合**(同源约束,v1 #8):`SUMIF` / `SUMIFS` / `COUNTIF` / `AVERAGEIF` /
  `MAXIFS` / `MINIFS`(值列在前,条件列/条件值成对;SUMIF/AVERAGEIF 保持 Excel 参数序)
- **数学**:`ROUND` / `ABS` / `SUM` / `AVG` / `MIN` / `MAX` / `COUNT`
- **文本**:`CONCATENATE` / `LEN` / `TRIM` / `UPPER` / `LOWER` / `SEARCH`(返回 1 起位置,未找到 0)
  / `SPLIT(文本, 分隔符, 索引)`
- **流程**:`IF` / `IFERROR` / `AND` / `OR`(惰性求值)
- **序列**:`SEQ(起始值)` 行号自增末尾数字、保持位数

## 3. 数据层(`edp2_models.py`)

```
DataSource(ABC)          columns() / rows() / ensure_loaded() / find_column(ref)
 ├── ExcelSource         openpyxl 解析;read_only 异常回退(v1 兼容经验)
 │                        解析缓存:类级 {(path, mtime_ns, size, sheet, header_row)}
 └── PivotView(base)     (行字段, 值字段, agg, 筛选) 分组视图;sum/count/avg/max/min
```

- 缓存键含 `mtime_ns/size`,文件变化自动失效(v1 #7 前半)。
- `find_column`:字母 → 位置;名称精确;名称去空白兜底。
- 表头遇空截断(v1 语义保留,文档化)。

## 4. 引擎与索引(`edp2_engine.py`)

- **Tokenizer → 递归下降 Parser → AST → 求值**;AST 按公式字符串缓存;彻底移除 eval(v1 #5)。
- **哈希索引**:按 `(id(源), 列)` 惰性构建 `{str(值): [行号]}`;
  VLOOKUP/COUNTIF 直接 O(1) 定位,聚合函数首条件走索引、其余条件在候选集上过滤(v1 #7 后半)。
- 惰性函数(IF/IFERROR/AND/OR/查找类)自行求值参数节点,以支持短路与引用参数。

## 5. 执行与输出(`edp2_processor.py`)

- 流水线逐行求值;`RowContext.row_index` 为显式属性,不再污染字段值(v1 #12)。
- **中间值保持原生类型**(数值保持数值),类型化推迟到写出(v1 #11)。
- 输出按字段类型(v1 #9):

| value_type | 单元格值 | number_format |
|---|---|---|
| text | `str` | `@` |
| integer | `int`(half-up) | `0` |
| float | `float`(按精度 half-up) | `0.00…` |

- 禁用列写空占位,列与模板表头严格对齐;支持 `should_cancel` 取消。

## 6. 配置 schema v2(`edp2_config.py`)

自包含配置单元(解决 v1 #6):字段 + 种子 + **数据源绑定** + 模板信息(路径、表头、指纹)。

```json
{
  "version": 2, "name": "…", "created_at": "…", "updated_at": "…",
  "template": {"path": "…", "headers": ["…"], "fingerprint": "sha1(headers)"},
  "seed": {"field": "项目编码", "formula": "数据源A!项目库 | SPLIT(\" \", 0)", "dedup": true},
  "fields": [{"name": "…", "value_type": "text", "precision": 2, "formula": "…", "enabled": true}],
  "data_sources": [{"name": "数据源A", "path": "…", "sheet": "Sheet1", "header_row": 1,
                    "pivot": null}]
}
```

- **指纹校验**:加载时 `check_template_match` 对比 headers 指纹,输出结构化差异(字段缺/多/顺序变化)。
- **迁移**:`migrate_v1` 把 v1 配置升到 v2 —— `is_seed` 提升为顶层 seed、`>>` 语法翻译为 `|` 管道;
  数据源 v1 未存储,无法恢复(迁移结果中为空,需重绑)。
- 版本策略:`load_config` 按 `version` 逐级迁移,与平台 `on_db_upgrade` 模式一致。
  长期可将配置迁入 `PluginBase.get_db()` 的 SQLite,JSON 降级为导入/导出交换格式。

### 6.1 预设(presets)闭环

配置分两级:**我的配置**(用户数据目录,日常编辑)与**预设**(插件目录 `presets/`,
随插件导出分享一起打包)。两者同为 schema v2 JSON,操作闭环:

| 操作 | 说明 |
|---|---|
| 📥 导入到我的配置 | 预设/外部 JSON(v1 格式自动迁移)→ 复制进我的配置,自由编辑 |
| ⭐ 存为预设 | 当前配置 → presets/(同名覆盖需确认) |
| ⬆️ 用当前配置更新 | 以当前配置覆盖指定预设(预设可修改) |
| 🗑️ 删除预设 | 删除 presets/ 下文件,不影响我的配置中的同名配置 |

## 7. UI(`widget.py`)

- 五 Tab 向导保持;**种子独立配置栏**(字段下拉 + 公式 + 去重),不再是字段表勾选列。
- **移除上移/下移**(v1 #10):列序 = 模板列序,输出永不与表头错位。软删除/恢复保留。
- 函数插入下拉;导出带进度与**取消**;错误详情按 `行/字段/错误码` 展示。
- 帮助页与 DESIGN.md 同步维护 v2 语法。

## 8. 模块命名约定

插件内部模块一律 `edp2_` 前缀(`edp2_models` / `edp2_engine` / `edp2_processor` / `edp2_config`)。
原因:`PluginManager` 给入口文件唯一模块名,但插件内部 `import models` 走 `sys.path`,
v1/v2 同会话加载时 `models` 会冲突导致 v2 静默引用 v1 代码。此约定应成为多版本并存插件的规范。

依赖策略:第三方包(openpyxl)由**平台统一安装**,插件不内嵌。
`plugin.json` 的 `dependencies` 声明 + 平台侧 `main_window._import_plugin`
导入后检查缺失依赖并弹安装确认(走 `_install_plugin_dependencies`,pip 安装到
`plugins/.site-packages` 共享目录)。曾评估过插件内嵌 vendor 的自包含方案,因体积与
维护成本放弃 —— 旧发行版如无依赖安装机制,需升级发行版或手动 pip 安装。

## 9. 测试策略(`tests/`)

纯逻辑模块(引擎/模型/执行/配置)全覆盖 pytest;UI 做 offscreen 冒烟:

| 文件 | 覆盖 |
|---|---|
| `test_engine.py` | tokenizer/parser 语法与错误、全部 24 函数、值语义、错误码、无静默 0 回归、索引正确性 |
| `test_models.py` | ExcelSource 解析/缓存失效、PivotView 五种聚合、find_column 三种形式 |
| `test_processor.py` | 种子提取(含管道/去重)、流水线端到端、RowError、类型化输出、取消 |
| `test_config.py` | schema roundtrip、指纹校验差异报告、v1→v2 迁移(含 `>>` 翻译) |
| `test_widget_smoke.py` | offscreen 实例化、模板加载、种子栏、字段表刷新 |

黄金用例 = 帮助文档「典型场景」:种子 → VLOOKUP → SUMIF → 派生算术,小 fixture 进、断言结果出。

## 10. 路线图残留项

- [x] v1 配置导入(「导入配置 → 从 JSON 文件」选 v1 配置,自动迁移;v1 公式中的
  `A:D` 范围/`FALSE` 参数会在执行时由错误码提示修正)
- [x] 预设分发闭环(存为预设/更新/删除,随插件导出打包,见 §6.1)
- [ ] CSV / SQLite 数据源实现 `DataSource` 接口
- [ ] 配置迁入插件 SQLite(`get_db()`),JSON 作为交换格式
- [ ] 公式静态校验(依赖图、未定义字段在编辑时提示,而非执行时)
- [ ] 大结果集分页预览
