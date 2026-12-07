# UE_MAT — NIBS 材质工具

NIBS 的编辑器侧材质工具，包含两件：

| 编号 | 工具 | 作用 |
|-|-|-|
| T-04 | 材质父级替换（基础版） | 单个 MaterialInstanceConstant 换父级：体检 → 差异预览 → 人工确认 → 回退 |
| T-05 | 材质统一批处理替换（进阶版） | 按白名单批量预演、分批换父级或退化默认材质、按批次回退 |

## 目录

```
NibsTools/
  material_parent.py   # T-04 单体能力，也是 T-05 的复用底座
  material_batch.py    # T-05 批处理
  __init__.py
init_unreal.py         # Tools > NIBS 材质父级 / NIBS 材质批处理
```

## 安装

1. 把 `NibsTools/` 与 `init_unreal.py` 复制到项目的 `Content/Python/`。
2. 重启编辑器；Tools 菜单下出现「NIBS 材质父级」与「NIBS 材质批处理」。

菜单每次点击都会 `importlib.reload`，改完脚本不必重启。

## T-04 使用

- 选中 1 个材质实例：目标父材质取 `material_parent.DEFAULT_PARENT_MATERIAL`。
- 选中 2 个资产：第 1 个为待替换实例，第 2 个为目标父材质（自动识别 MaterialInstanceConstant 作为实例）。
- 菜单顺序：检视 → 生成差异预览 → 应用（弹窗确认）→ 回退。
- 硬阻断：Custom 节点、已分流 StaticSwitch、保护域（UI / Decal / PostProcess / Landscape）、
  引擎 / 插件内容、目标域不一致、循环引用、本地贴图参数会失效。
- 日志：`Saved/NibsMaterialParent/material_apply_<时间戳>.jsonl`，含完整参数快照。

命令行：

```powershell
py "D:/nibs/Content/Python/NibsTools/material_parent.py" inspect
py "D:/nibs/Content/Python/NibsTools/material_parent.py" preview
py "D:/nibs/Content/Python/NibsTools/material_parent.py" apply
py "D:/nibs/Content/Python/NibsTools/material_parent.py" revert
```

## T-05 使用

先改 `material_batch.py` 顶部配置：

| 配置 | 默认 | 说明 |
|-|-|-|
| `BATCH_SIZE` | 20 | 每批数量；单批不会超过该值 |
| `WHITELIST_DIRS` | `[]` | 允许处理的 `/Game/` 子目录，如 `["AFCore/Materials"]`；空表示全禁 |
| `STRATEGY_DEFAULT` | `parent` | `parent` 换父级 / `default` 退化默认材质 |
| `ALLOW_DEFAULT_MATERIAL` | `False` | 是否允许退化策略 |
| `REQUIRE_PREVIEW` | `True` | 未预演或配置变化时拒绝应用 |
| `TARGET_PARENT_MATERIAL` | 引擎默认材质 | 换父级的目标材质 |
| `DEFAULT_MATERIAL` | 引擎默认材质 | 退化策略的目标材质 |

流程：

0. **单个处理**：在内容浏览器选中 1 个材质实例，菜单「0. 单个处理（选中材质）」或 CLI `single`。
   走与批处理相同的筛选与硬阻断规则，但不要求白名单；确认后替换并写入一条独立批次日志，
   可像普通批次一样回退。`single_preview` 只检查不写入。
1. **预演**（只读）：扫描白名单内的 MaterialInstanceConstant，按 §5 流水线排除，输出
   `preview_<时间戳>.csv`（材料 / 策略 / 目录 / 链深 / 参数 / 丢弃数 / 贴图保留率 / 结论 / 原因）
   与同名 `.json`（配置指纹 + 完整行，供 apply 校验）。
2. **应用一批**：校验预演指纹 → 重新体检 → 取前 `BATCH_SIZE` 个候选 → 弹窗确认 → 逐条调用 T-04
   `apply_material`，写 `batch_<batch_id>.jsonl`。首行是 `batch_id`，末行是批次摘要。
3. **回退**：按 `batch_<batch_id>.jsonl` 中成功的父级记录逐条还原，写
   `batch_revert_<batch_id>_<时间戳>.jsonl`，并用快照核对参数是否 100% 复原。

部分失败：批次摘要 `result=partial`；再次运行 apply 时，已是目标父级的条目跳过，
失败条目重试。

命令行：

```powershell
py "D:/nibs/Content/Python/NibsTools/material_batch.py" preview
py "D:/nibs/Content/Python/NibsTools/material_batch.py" apply
py "D:/nibs/Content/Python/NibsTools/material_batch.py" apply 10
py "D:/nibs/Content/Python/NibsTools/material_batch.py" single
py "D:/nibs/Content/Python/NibsTools/material_batch.py" single_preview
py "D:/nibs/Content/Python/NibsTools/material_batch.py" revert_preview 20261207_161500
py "D:/nibs/Content/Python/NibsTools/material_batch.py" revert 20261207_161500
```

## 安全规则

- 预演与 `single_preview` 不写 Content；只有 apply / single 会改资产，且先经过 `EditorDialog` 人工确认。
- 单批默认 ≤ 20，批间留观察窗口，避免 Shader 重编卡顿。
- 任何贴图参数保留率低于 100%、Custom 节点、已分流 StaticSwitch 的材质都不会进入候选。
- `default` 策略默认关闭；它只改材质实例父级，不替换场景 / 蓝图里的引用。
- T-05 复用 T-04 的体检缓存；重导入资产后可在 Python 里调用
  `material_parent.clear_cache()`。

## 已知限制

- UE5.4 材质表达式在编辑器扩展数据里，Python 通常无法直接枚举；MF 嵌套与 Custom 检测
  走 AssetRegistry + `.uasset` 二进制兜底，报告会标「估算」。
- StaticSwitch 是否已分流通过「实例生效值 vs 父级生效值」判断；显式覆盖为同值的场景无法识别。
- 保护规则依据材质域与 `/Game/` 路径，未逐个解析引用者类型。
- `default` 策略不会替换引用，只把 MaterialInstanceConstant 的父级退化为默认材质。
