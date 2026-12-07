"""NIBS 材质父级替换工具（T-04 基础版）。

职责：
    inspect          —— 只读：父级链、参数 / 贴图 / StaticSwitch / MF / Custom 体检。
    preview          —— 只读：生成替换差异（将丢弃 / 将保留的参数、StaticSwitch 变化、贴图保留率）。
    apply            —— 人工确认后把选中的材质实例父级换成目标父材质，写 material_apply_*.jsonl。
    revert_preview   —— 只读：按最新日志打印将要还原的父级。
    revert           —— 按日志把父级还原，写 material_revert_*.jsonl（再执行一次等于重做）。

用法（编辑器 Output Log / Python 命令行）：
    py "D:/nibs/Content/Python/NibsTools/material_parent.py" inspect
    py "D:/nibs/Content/Python/NibsTools/material_parent.py" preview
    py "D:/nibs/Content/Python/NibsTools/material_parent.py" apply
    py "D:/nibs/Content/Python/NibsTools/material_parent.py" revert_preview
    py "D:/nibs/Content/Python/NibsTools/material_parent.py" revert

    也可显式指定资产（第 1 个为待替换实例，第 2 个为目标父材质）：
    py ".../material_parent.py" preview "/Game/Dir/MI_X" "/Game/Dir/M_Target"
    py ".../material_parent.py" revert "D:/nibs/Saved/NibsMaterialParent/material_apply_20261207_1600.jsonl"

选择规则（菜单方式）：
    1 个资产：作为待替换材质实例，目标父材质取 DEFAULT_PARENT_MATERIAL。
    2 个资产：第 1 个为待替换材质实例，第 2 个为目标父材质。

边界（与规划文档一致）：只处理单个材质实例；不批量；不自动迁移参数；
不处理 Custom 节点与已选分支的 StaticSwitch；不生成新资产。

T-05（批量版）扩展约定：
    本文件不实现批量，只为 material_batch.py 留出复用接口：
      - 预演：对候选逐个调用 preview_material(instance, target)
      - 应用：调用 apply_material(instance, target, assume_yes=True, confirm=False)，
        拿到 records 后自行写入 batch_<batch_id>.jsonl，并补 strategy 字段
      - 回退：按 batch_id 过滤出 parent 记录，调用 revert_material_records(records, log_path=...)
      - 重导入资产后调用 clear_cache() 清空体检缓存
    白名单、分批、命中筛选与「退化默认材质」策略都在 T-05 实现，不放进本文件。
"""

import json
import os
import sys
from datetime import datetime

import unreal

TOOL_VERSION = "0.1"
OUTPUT_DIR_NAME = "NibsMaterialParent"

# ---- 配置项（与规划文档第 7 节对齐） ----
MAX_PARENT_DEPTH = 2          # 超过即判为复杂父材质（Warn ≥3，Fail ≥5）
MAX_INHERITED_PARAMS = 30     # 继承参数上限
MAX_MF_DEPTH = 1              # MaterialFunction 嵌套上限
ALLOW_CUSTOM_NODE = False     # 含 Custom 节点时是否允许替换
DEFAULT_PARENT_MATERIAL = "/Engine/EngineMaterials/DefaultMaterial"
# 被这些材质域引用时不替换；与 F-03 的 PROTECTED_GROUPS 保持同一思路
PROTECTED_DOMAINS = {
    "MDUI",
    "MDDEFERREDDECAL",
    "MDPOSTPROCESS",
    "MDLANDSCAPE",
}

KIND_LABELS = {
    "scalar": "标量",
    "vector": "向量",
    "texture": "贴图",
    "static_switch": "StaticSwitch",
}
NAME_FUNCS = {
    "scalar": "get_scalar_parameter_names",
    "vector": "get_vector_parameter_names",
    "texture": "get_texture_parameter_names",
    "static_switch": "get_static_switch_parameter_names",
}

# 会话级缓存：同一父材质在批量预演/应用里只扫描一次；重导入资产后可调用 clear_cache()
_PROBE_CACHE = {}
_REGISTRY_DEPS_CACHE = {}
_MF_PACKAGE_CACHE = {}


def clear_cache():
    """清空体检缓存；T-05 批量运行或重新导入资产后可调用。"""
    _PROBE_CACHE.clear()
    _REGISTRY_DEPS_CACHE.clear()
    _MF_PACKAGE_CACHE.clear()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _enum_key(value):
    """把 UE 枚举压成大写字母数字串；必须去掉 Python 枚举的数值后缀。"""
    text = str(value)
    if "." in text:
        text = text.split(".")[-1]
    text = text.split(":")[0]
    return "".join(ch for ch in text.upper() if ch.isalnum())


def _package_path(asset):
    """返回包路径（/Game/Dir/Name），可作为 load_asset 的入参。"""
    try:
        raw = unreal.EditorAssetLibrary.get_path_name_for_loaded_asset(asset)
    except Exception:
        raw = asset.get_path_name()
    return raw.split(".")[0]


def _output_dir():
    base = unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_saved_dir())
    path = os.path.normpath(os.path.join(base, OUTPUT_DIR_NAME))
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


def _write_json(prefix, data):
    path = os.path.join(_output_dir(), "%s_%s.json" % (prefix, datetime.now().strftime("%Y%m%d_%H%M%S")))
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
    return path


def _load(path):
    if not path:
        return None
    return unreal.EditorAssetLibrary.load_asset(path)


def _selected_assets():
    try:
        return list(unreal.EditorUtilityLibrary.get_selected_assets())
    except Exception:
        return []


def _resolve_targets(instance_path=None, target_path=None):
    """返回 (instance, target_path)；目标为空时用 DEFAULT_PARENT_MATERIAL。"""
    if instance_path:
        instance = _load(instance_path)
        if instance is None:
            unreal.log_error("[NibsMP] 无法加载材质：%s" % instance_path)
            return None, None
        return instance, (target_path or DEFAULT_PARENT_MATERIAL)

    assets = _selected_assets()
    if len(assets) == 1:
        return assets[0], (target_path or DEFAULT_PARENT_MATERIAL)
    if len(assets) == 2:
        first, second = assets[0], assets[1]
        # 内容浏览器选区顺序不一定等于点击顺序：优先把 MaterialInstanceConstant 当作实例
        if isinstance(second, unreal.MaterialInstanceConstant) and not isinstance(
            first, unreal.MaterialInstanceConstant
        ):
            return second, _package_path(first)
        if isinstance(first, unreal.MaterialInstanceConstant) and not isinstance(
            second, unreal.MaterialInstanceConstant
        ):
            return first, _package_path(second)
        return first, _package_path(second)
    unreal.log_error(
        "[NibsMP] 请选中 1 个材质实例（使用内置默认父材质），或选中 2 个资产（第 2 个作为目标父材质）。"
    )
    return None, None


# ---------------------------------------------------------------------------
# 父级链与参数
# ---------------------------------------------------------------------------

def _chain_objects(interface):
    """从实例逐级向上 parent 到 UMaterial，返回对象列表（[0] 为选中资产）。"""
    result = []
    seen = set()
    node = interface
    guard = 0
    while node is not None and guard < 32:
        guard += 1
        try:
            key = node.get_path_name()
        except Exception:
            key = str(node)
        if key in seen:
            break
        seen.add(key)
        result.append(node)
        if isinstance(node, unreal.MaterialInstance):
            try:
                node = node.get_editor_property("parent")
            except Exception:
                node = None
        else:
            node = None
    return result


def _chain_info(interface):
    chain = []
    for index, node in enumerate(_chain_objects(interface)):
        chain.append(
            {
                "level": index,
                "class": node.get_class().get_name(),
                "path": _package_path(node),
            }
        )
    return chain


def _effective_names(interface):
    """返回 {类型: [参数名]}；接口不可用时该类型为 None。"""
    library = unreal.MaterialEditingLibrary
    names = {}
    for kind, func_name in NAME_FUNCS.items():
        try:
            func = getattr(library, func_name)
            names[kind] = sorted({str(item) for item in func(interface)})
        except Exception:
            names[kind] = None
    return names


def _entry_name(entry):
    """兼容不同 UE 版本：FScalarParameterValue 的 ParameterInfo / ParameterName。"""
    try:
        info = entry.get_editor_property("parameter_info")
        return str(info.get_editor_property("name"))
    except Exception:
        pass
    for prop in ("parameter_name", "parameter"):
        try:
            return str(entry.get_editor_property(prop))
        except Exception:
            continue
    return ""


def _local_overrides(instance):
    """读取实例自身覆盖的参数值（不含继承）。"""
    result = {"scalar": {}, "vector": {}, "texture": {}}
    props = (
        ("scalar", "scalar_parameter_values"),
        ("vector", "vector_parameter_values"),
        ("texture", "texture_parameter_values"),
    )
    for kind, prop in props:
        try:
            entries = instance.get_editor_property(prop)
        except Exception:
            continue
        for entry in entries or []:
            name = _entry_name(entry)
            if not name:
                continue
            try:
                value = entry.get_editor_property("parameter_value")
            except Exception:
                continue
            if kind == "scalar":
                result[kind][name] = round(float(value), 4)
            elif kind == "vector":
                result[kind][name] = [
                    round(float(value.r), 4),
                    round(float(value.g), 4),
                    round(float(value.b), 4),
                    round(float(value.a), 4),
                ]
            else:
                result[kind][name] = _package_path(value) if value is not None else None
    return result


def _static_switch_value(interface, name):
    """取任意材质的 StaticSwitch 生效值；取不到返回 None。"""
    library = unreal.MaterialEditingLibrary
    if isinstance(interface, unreal.MaterialInstanceConstant):
        try:
            return bool(library.get_material_instance_static_switch_parameter_value(interface, name))
        except Exception:
            return None
    if isinstance(interface, unreal.Material):
        try:
            return bool(library.get_material_default_static_switch_parameter_value(interface, name))
        except Exception:
            return None
    return None


def _effective_values(instance, names):
    """按参数名读取生效值，用于快照与差异预览。"""
    library = unreal.MaterialEditingLibrary
    values = {}
    for kind in KIND_LABELS:
        values[kind] = {}
        for name in (names.get(kind) or []):
            value = None
            try:
                if kind == "scalar":
                    value = round(float(library.get_material_instance_scalar_parameter_value(instance, name)), 4)
                elif kind == "vector":
                    color = library.get_material_instance_vector_parameter_value(instance, name)
                    value = [
                        round(float(color.r), 4),
                        round(float(color.g), 4),
                        round(float(color.b), 4),
                        round(float(color.a), 4),
                    ]
                elif kind == "texture":
                    texture = library.get_material_instance_texture_parameter_value(instance, name)
                    value = _package_path(texture) if texture is not None else None
                elif kind == "static_switch":
                    value = _static_switch_value(instance, name)
            except Exception:
                value = None
            values[kind][name] = value
    return values


# ---------------------------------------------------------------------------
# 复杂度体检：MaterialFunction 嵌套与 Custom 节点
# ---------------------------------------------------------------------------

def _expression_list(obj):
    """UE5.4 起表达式在编辑器扩展数据里；先试 properties，失败返回 None。"""
    for prop in ("expressions", "function_expressions"):
        try:
            return list(obj.get_editor_property(prop))
        except Exception:
            continue
    return None


def _expression_probe(material):
    """遍历材质与函数调用，返回 (可枚举, 含 Custom, MF 最大嵌套层数)。"""
    state = {"accessible": True, "custom": False, "depth": 0}
    visited = set()

    def walk(obj, depth):
        try:
            key = obj.get_path_name()
        except Exception:
            key = str(obj)
        if key in visited:
            return
        visited.add(key)
        expressions = _expression_list(obj)
        if expressions is None:
            state["accessible"] = False
            return
        for expression in expressions:
            try:
                class_name = expression.get_class().get_name()
                if class_name == "MaterialExpressionCustom":
                    state["custom"] = True
                if class_name != "MaterialExpressionMaterialFunctionCall":
                    continue
                try:
                    function = expression.get_editor_property("material_function")
                except Exception:
                    function = None
                if function is not None:
                    state["depth"] = max(state["depth"], depth + 1)
                    walk(function, depth + 1)
            except Exception:
                state["accessible"] = False

    walk(material, 0)
    return state["accessible"], state["custom"], state["depth"]


def _registry():
    try:
        return unreal.AssetRegistryHelpers.get_asset_registry()
    except Exception:
        return None


def _registry_dependencies(package_path):
    if package_path in _REGISTRY_DEPS_CACHE:
        return list(_REGISTRY_DEPS_CACHE[package_path])
    registry = _registry()
    if registry is None:
        return []
    try:
        options = unreal.AssetRegistryDependencyOptions(
            include_soft_package_references=False,
            include_hard_package_references=True,
        )
        result = registry.get_dependencies(package_path, options)
    except Exception:
        return []
    if isinstance(result, tuple):
        result = result[-1]
    try:
        dependencies = [str(item) for item in (result or [])]
    except TypeError:
        dependencies = []
    _REGISTRY_DEPS_CACHE[package_path] = list(dependencies)
    return dependencies


def _is_material_function_package(registry, package_path):
    if package_path in _MF_PACKAGE_CACHE:
        return _MF_PACKAGE_CACHE[package_path]
    if registry is None:
        return False
    is_function = False
    try:
        assets = registry.get_assets_by_package_name(package_path)
    except Exception:
        assets = []
    for asset in assets or []:
        class_name = ""
        try:
            class_name = str(asset.asset_class_name)
        except Exception:
            try:
                class_name = str(asset.asset_class_path.asset_name)
            except Exception:
                class_name = ""
        if "MaterialFunction" in class_name:
            is_function = True
            break
    _MF_PACKAGE_CACHE[package_path] = is_function
    return is_function


def _registry_mf_depth(package_path):
    """AssetRegistry 依赖图的兜底估算：MaterialFunction 引用的最长层数。"""
    registry = _registry()
    depth = 0
    queue = [(package_path, 0)]
    visited = {package_path}
    while queue:
        current, current_depth = queue.pop(0)
        for dependency in _registry_dependencies(current):
            if dependency in visited:
                continue
            if not _is_material_function_package(registry, dependency):
                continue
            visited.add(dependency)
            depth = max(depth, current_depth + 1)
            queue.append((dependency, current_depth + 1))
    return depth


def _package_file(package_path):
    """把包路径映射到磁盘 .uasset，用于无法枚举表达式时的二进制兜底扫描。"""
    try:
        if package_path.startswith("/Game/"):
            root = unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_content_dir())
            return os.path.join(root, *package_path[len("/Game/"):].split("/")) + ".uasset"
        if package_path.startswith("/Engine/"):
            root = unreal.Paths.convert_relative_path_to_full(unreal.Paths.engine_content_dir())
            return os.path.join(root, *package_path[len("/Engine/"):].split("/")) + ".uasset"
    except Exception:
        return None

    parts = package_path.strip("/").split("/", 1)
    if len(parts) != 2:
        return None
    mount, rest = parts
    try:
        plugin_roots = [
            unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_plugins_dir()),
            unreal.Paths.convert_relative_path_to_full(unreal.Paths.engine_plugins_dir()),
        ]
    except Exception:
        return None
    for root in plugin_roots:
        candidate = os.path.join(root, mount, "Content", *rest.split("/")) + ".uasset"
        if os.path.isfile(candidate):
            return candidate
    return None


def _contains_custom_token(data, final):
    """在字节块里找 MaterialExpressionCustom，排除 MaterialExpressionCustomOutput 等同前缀类。"""
    needle = b"MaterialExpressionCustom"
    start = 0
    while True:
        index = data.find(needle, start)
        if index < 0:
            return False
        end = index + len(needle)
        if end < len(data):
            if data[end:end + 1] != b"O":
                return True
        elif final:
            return True
        start = end


def _file_has_custom_node(file_path):
    """分块扫描 .uasset，避免整包读入内存；跨块匹配用尾部重叠兜底。"""
    needle_length = len(b"MaterialExpressionCustom")
    tail = b""
    with open(file_path, "rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            data = tail + chunk
            if _contains_custom_token(data, final=False):
                return True
            tail = data[-(needle_length + 1):]
    return _contains_custom_token(tail, final=True)


def _scan_custom_binary(package_path):
    """扫描材质包与引用的 MaterialFunction 包，返回 True / False / None（无法确认）。"""
    registry = _registry()
    queue = [package_path]
    visited = set()
    unknown = False
    while queue:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        file_path = _package_file(current)
        if not file_path or not os.path.isfile(file_path):
            unknown = True
        else:
            try:
                if _file_has_custom_node(file_path):
                    return True
            except Exception:
                unknown = True
        for dependency in _registry_dependencies(current):
            if dependency not in visited and _is_material_function_package(registry, dependency):
                queue.append(dependency)
    return None if unknown else False


# ---------------------------------------------------------------------------
# 体检与保护规则
# ---------------------------------------------------------------------------

def _material_domain(interface):
    try:
        base = _chain_objects(interface)[-1]
        return _enum_key(base.get_editor_property("material_domain"))
    except Exception:
        return ""


def _protected_reason(interface):
    path = _package_path(interface)
    if not path.startswith("/Game/"):
        return "资产位于 %s，属于引擎或插件内容" % path.split("/")[1]
    domain = _material_domain(interface)
    if domain in PROTECTED_DOMAINS:
        return "材质域为 %s，属于 UI / Decal / PostProcess / Landscape" % domain
    return ""


def _health(instance):
    objects = _chain_objects(instance)
    chain = _chain_info(instance)
    depth = max(0, len(objects) - 1)

    names = _effective_names(instance)
    if any(value is None for value in names.values()):
        unreal.log_warning(
            "[NibsMP] 部分参数类型无法枚举，继承参数与差异预览可能不完整；请确认当前引擎版本支持 MaterialEditingLibrary 参数接口。"
        )
    local = _local_overrides(instance)
    static_overrides = {}
    static_names = names.get("static_switch") or []
    parent = objects[1] if len(objects) > 1 else None
    for name in static_names:
        current = _static_switch_value(instance, name)
        inherited = _static_switch_value(parent, name) if parent is not None else None
        if current is not None and inherited is not None and current != inherited:
            static_overrides[name] = current

    local_sets = {
        "scalar": set(local["scalar"].keys()),
        "vector": set(local["vector"].keys()),
        "texture": set(local["texture"].keys()),
        "static_switch": set(static_overrides.keys()),
    }
    effective_sets = {}
    inherited = {}
    for kind in KIND_LABELS:
        effective_sets[kind] = set(names.get(kind) or [])
        inherited[kind] = sorted(effective_sets[kind] - local_sets[kind])

    inherited_count = sum(len(inherited[kind]) for kind in inherited)

    base = objects[-1]
    base_package = _package_path(base)
    cached = _PROBE_CACHE.get(base_package)
    if cached is None:
        accessible, has_custom, mf_depth = _expression_probe(base)
        mf_estimated = not accessible
        if not accessible:
            mf_depth = _registry_mf_depth(base_package)
            has_custom = _scan_custom_binary(base_package)
        cached = (has_custom, mf_depth, mf_estimated)
        _PROBE_CACHE[base_package] = cached
    has_custom, mf_depth, mf_estimated = cached

    reasons = []
    verdict = "OK"
    if has_custom is True:
        verdict = "FAIL"
        reasons.append("含 Custom 节点，禁止自动替换，只能人工重做")
    elif has_custom is None:
        verdict = "WARN"
        reasons.append("无法确认是否含 Custom 节点（表达式不可枚举且资产文件不可读）")
    if depth >= 5:
        verdict = "FAIL"
        reasons.append("父级链深 %d ≥ 5" % depth)
    elif depth >= 3:
        if verdict == "OK":
            verdict = "WARN"
        reasons.append("父级链深 %d ≥ 3（阈值 ≤ %d）" % (depth, MAX_PARENT_DEPTH))
    if inherited_count > MAX_INHERITED_PARAMS:
        if verdict == "OK":
            verdict = "WARN"
        reasons.append("继承参数 %d 超过阈值 %d" % (inherited_count, MAX_INHERITED_PARAMS))
    if mf_depth >= 2:
        if verdict == "OK":
            verdict = "WARN"
        reasons.append("MaterialFunction 嵌套 %d ≥ 2（阈值 ≤ %d）" % (mf_depth, MAX_MF_DEPTH))
    if static_overrides:
        verdict = "FAIL"
        reasons.append("实例已选择 StaticSwitch 分支：%s" % ", ".join(sorted(static_overrides)))

    return {
        "chain": chain,
        "depth": depth,
        "param_counts": {kind: len(effective_sets[kind]) for kind in KIND_LABELS},
        "local_counts": {kind: len(local_sets[kind]) for kind in KIND_LABELS},
        "inherited_count": inherited_count,
        "inherited": inherited,
        "mf_depth": mf_depth,
        "mf_estimated": mf_estimated,
        "has_custom": has_custom,
        "static_switch_overrides": static_overrides,
        "texture_total": len(effective_sets["texture"]),
        "texture_local": len(local_sets["texture"]),
        "verdict": verdict,
        "verdict_reasons": reasons,
    }


def _print_health(health):
    unreal.log("[NibsMP] === 1. 父级链 ===")
    for item in health["chain"]:
        unreal.log("[NibsMP] [%d] %-24s %s" % (item["level"], item["class"], item["path"]))
    unreal.log("[NibsMP] 链深 = %d（阈值 ≤ %d，Warn ≥ 3，Fail ≥ 5）" % (health["depth"], MAX_PARENT_DEPTH))

    counts = health["param_counts"]
    local = health["local_counts"]
    unreal.log("[NibsMP] === 2. 现状体检 ===")
    unreal.log(
        "[NibsMP] 参数：标量 %d / 向量 %d / 贴图 %d / StaticSwitch %d（本地覆盖 %d/%d/%d/%d）"
        % (
            counts["scalar"],
            counts["vector"],
            counts["texture"],
            counts["static_switch"],
            local["scalar"],
            local["vector"],
            local["texture"],
            local["static_switch"],
        )
    )
    unreal.log(
        "[NibsMP] 继承参数 = %d（阈值 ≤ %d）" % (health["inherited_count"], MAX_INHERITED_PARAMS)
    )
    unreal.log(
        "[NibsMP] MaterialFunction 嵌套 = %d%s（阈值 ≤ %d）"
        % (health["mf_depth"], "（估算）" if health["mf_estimated"] else "", MAX_MF_DEPTH)
    )
    custom = health["has_custom"]
    custom_text = "是" if custom is True else ("否" if custom is False else "未知")
    unreal.log("[NibsMP] Custom 节点 = %s" % custom_text)
    unreal.log(
        "[NibsMP] 判定 = %s%s"
        % (health["verdict"], "：" + "；".join(health["verdict_reasons"]) if health["verdict_reasons"] else "")
    )


# ---------------------------------------------------------------------------
# 差异预览
# ---------------------------------------------------------------------------

def _build_diff(instance, target_path):
    """计算替换差异；返回可直接落盘的字典。"""
    if not isinstance(instance, unreal.MaterialInterface):
        return {"error": "选中的资产不是材质或材质实例：%s" % _package_path(instance)}

    health = _health(instance)
    objects = _chain_objects(instance)
    before_names = _effective_names(instance)
    before_values = _effective_values(instance, before_names)
    local = _local_overrides(instance)

    target = _load(target_path)
    blockers = []

    protected = _protected_reason(instance)
    if protected:
        blockers.append(protected)

    if health["has_custom"] is True and not ALLOW_CUSTOM_NODE:
        blockers.append("含 Custom 节点，禁止自动替换")

    if health["static_switch_overrides"]:
        blockers.append(
            "实例已选择 StaticSwitch 分支：%s" % ", ".join(sorted(health["static_switch_overrides"]))
        )

    if isinstance(instance, unreal.Material):
        blockers.append("UMaterial 没有父级，只能体检；请选择材质实例")

    if not isinstance(instance, unreal.MaterialInstanceConstant):
        blockers.append("只有 MaterialInstanceConstant 可以安全写入父级")

    target_names = None
    target_domain = ""
    if target is None:
        blockers.append("目标父材质加载失败：%s" % target_path)
    elif not isinstance(target, unreal.MaterialInterface):
        blockers.append("目标不是材质或材质实例：%s" % target_path)
    elif isinstance(target, unreal.MaterialInstanceDynamic):
        blockers.append("目标不能是动态材质实例")
    else:
        target_path = _package_path(target)
        target_names = _effective_names(target)
        target_domain = _material_domain(target)
        if _package_path(target) == _package_path(instance):
            blockers.append("目标父材质与选中资产相同")
        if _package_path(instance) in {_package_path(obj) for obj in _chain_objects(target)}:
            blockers.append("目标父材质继承自当前资产，替换会形成循环")
        if target_domain and _material_domain(instance) != target_domain:
            blockers.append(
                "材质域不一致：源 %s，目标 %s" % (_material_domain(instance), target_domain)
            )

    if target_names is None:
        target_names = {kind: set() for kind in KIND_LABELS}

    keep = {}
    drop = {}
    for kind in KIND_LABELS:
        before = set(before_names.get(kind) or [])
        after = set(target_names.get(kind) or [])
        keep[kind] = sorted(before & after)
        drop[kind] = sorted(before - after)

    dropped = []
    for kind in KIND_LABELS:
        for name in drop[kind]:
            dropped.append({"type": KIND_LABELS[kind], "name": name, "value": before_values[kind].get(name)})

    kept = []
    for kind in KIND_LABELS:
        for name in keep[kind]:
            kept.append({"type": KIND_LABELS[kind], "name": name, "value": before_values[kind].get(name)})

    static_changes = []
    for name in sorted(set(before_names.get("static_switch") or [])):
        before_value = before_values["static_switch"].get(name)
        after_value = _static_switch_value(target, name) if target is not None else None
        if after_value is None or before_value != after_value:
            static_changes.append({"name": name, "before": before_value, "after": after_value})
    if static_changes:
        blockers.append("StaticSwitch 分支会变化，需人工重做")

    local_texture_names = set(local["texture"].keys())
    target_texture_names = set(target_names.get("texture") or [])
    local_texture_kept = sorted(local_texture_names & target_texture_names)
    local_texture_lost = sorted(local_texture_names - target_texture_names)
    retention = 1.0 if not local_texture_names else round(len(local_texture_kept) / float(len(local_texture_names)), 4)
    if local_texture_lost:
        blockers.append("替换后本地贴图参数会失效：%s" % ", ".join(local_texture_lost))

    local_other_lost = sorted(
        (set(local["scalar"].keys()) - set(target_names.get("scalar") or []))
        | (set(local["vector"].keys()) - set(target_names.get("vector") or []))
    )

    return {
        "tool_version": TOOL_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "material": _package_path(instance),
        "material_class": instance.get_class().get_name(),
        "current_parent": _package_path(objects[1]) if len(objects) > 1 else "",
        "target_parent": target_path,
        "target_domain": target_domain,
        "health": health,
        "protected": protected,
        "will_keep": kept,
        "will_drop": dropped,
        "texture_retention": {
            "rate": retention,
            "local_before": sorted(local_texture_names),
            "kept": local_texture_kept,
            "lost": local_texture_lost,
        },
        "local_other_lost": local_other_lost,
        "static_switch_changes": static_changes,
        "blockers": blockers,
        "can_apply": not blockers,
    }


def inspect_material(instance):
    """T-04 / T-05 共用：返回单个材质实例的体检结果，无副作用。"""
    return _health(instance)


def preview_material(instance, target_path):
    """T-04 / T-05 共用：返回单个材质实例的替换差异，无副作用、不写日志。"""
    return _build_diff(instance, target_path)


def protected_reason(instance):
    """T-04 / T-05 共用：返回保护区原因；空字符串表示可处理。"""
    return _protected_reason(instance)


def verify_snapshot(instance, snapshot):
    """T-04 / T-05 共用：回退后与快照对比，返回 {ok, missing, extra, changed}。"""
    return _verify_snapshot(instance, snapshot)


def _print_diff(diff):
    if "error" in diff:
        unreal.log_error("[NibsMP] %s" % diff["error"])
        return
    _print_health(diff["health"])
    unreal.log("[NibsMP] === 3. 替换目标 ===")
    unreal.log("[NibsMP] 目标父材质 = %s（域 %s）" % (diff["target_parent"], diff["target_domain"] or "未知"))
    unreal.log("[NibsMP] 将保留参数 %d 个；将丢弃参数 %d 个" % (len(diff["will_keep"]), len(diff["will_drop"])))

    kept_textures = [item for item in diff["will_keep"] if item["type"] == KIND_LABELS["texture"]]
    if kept_textures:
        unreal.log(
            "[NibsMP]   保留贴图参数：%s" % ", ".join(item["name"] for item in kept_textures[:20])
        )

    dropped = diff["will_drop"]
    if dropped:
        for item in dropped[:20]:
            unreal.log("[NibsMP]   丢弃 %s %s = %s" % (item["type"], item["name"], item["value"]))
        if len(dropped) > 20:
            unreal.log("[NibsMP]   ……其余 %d 个见预览 JSON" % (len(dropped) - 20))

    texture = diff["texture_retention"]
    unreal.log(
        "[NibsMP] 贴图保留率 = %.0f%%（本地贴图 %d，保留 %d，失效 %d）"
        % (
            texture["rate"] * 100.0,
            len(texture["local_before"]),
            len(texture["kept"]),
            len(texture["lost"]),
        )
    )
    if texture["lost"]:
        unreal.log_error("[NibsMP]   失效贴图参数：%s" % ", ".join(texture["lost"]))
    if diff["local_other_lost"]:
        unreal.log_warning(
            "[NibsMP]   本地标量/向量覆盖将在新父级失效：%s" % ", ".join(diff["local_other_lost"])
        )
    for change in diff["static_switch_changes"]:
        unreal.log_warning(
            "[NibsMP]   StaticSwitch %s：%s -> %s" % (change["name"], change["before"], change["after"])
        )

    if diff["blockers"]:
        unreal.log_error("[NibsMP] 结论：阻止替换")
        for reason in diff["blockers"]:
            unreal.log_error("[NibsMP]   - %s" % reason)
    else:
        unreal.log("[NibsMP] 结论：允许应用（仍需人工确认）")


# ---------------------------------------------------------------------------
# 命令实现
# ---------------------------------------------------------------------------

def run_inspect(instance_path=None):
    instance, _ = _resolve_targets(instance_path)
    if instance is None:
        return None
    if not isinstance(instance, unreal.MaterialInterface):
        unreal.log_error("[NibsMP] 选中资产不是材质或材质实例：%s" % _package_path(instance))
        return None

    health = _health(instance)
    _print_health(health)
    data = {
        "tool_version": TOOL_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "material": _package_path(instance),
        "material_class": instance.get_class().get_name(),
        "health": health,
        "protected": _protected_reason(instance),
    }
    path = _write_json("inspect", data)
    unreal.log("[NibsMP] 体检报告：%s" % path)
    return path


def run_preview(instance_path=None, target_path=None):
    instance, target = _resolve_targets(instance_path, target_path)
    if instance is None:
        return None

    diff = _build_diff(instance, target)
    if "error" in diff:
        unreal.log_error("[NibsMP] %s" % diff["error"])
        return None

    _print_diff(diff)
    path = _write_json("preview", diff)
    unreal.log("[NibsMP] 差异预览：%s" % path)
    if diff["target_parent"] == DEFAULT_PARENT_MATERIAL:
        unreal.log_warning(
            "[NibsMP] 当前使用内置默认父材质 %s；正式替换前请确认美术是否接受外观差异。"
            % DEFAULT_PARENT_MATERIAL
        )
    return path


def _confirm(diff):
    drop_names = [
        "%s:%s" % (item["type"], item["name"]) for item in diff["will_drop"][:8]
    ]
    if len(diff["will_drop"]) > 8:
        drop_names.append("等")
    drop_preview = ("（%s）" % "，".join(drop_names)) if drop_names else ""
    message = (
        "材质：%s\n"
        "当前父级：%s\n"
        "目标父级：%s\n\n"
        "将丢弃参数：%d 个%s\n"
        "本地贴图保留率：%.0f%%\n"
        "StaticSwitch 变化：%d 个\n\n"
        "确认写入父级？"
        % (
            diff["material"],
            diff["current_parent"] or "(无)",
            diff["target_parent"],
            len(diff["will_drop"]),
            drop_preview,
            diff["texture_retention"]["rate"] * 100.0,
            len(diff["static_switch_changes"]),
        )
    )
    try:
        answer = unreal.EditorDialog.show_message(
            "NIBS 材质父级替换", message, unreal.AppMsgType.YES_NO
        )
    except Exception as exc:
        unreal.log_error("[NibsMP] 无法弹出确认框，已取消写入：%s" % exc)
        return False
    return answer == unreal.AppReturnType.YES


def apply_material(instance, target_path, assume_yes=False, confirm=True, verbose=True):
    """对单个材质实例执行父级替换；不弹选资产、不写日志，供 T-04 / T-05 复用。

    返回 {"ok": bool, "diff": dict, "records": [...], "error": str|None}。
    T-05 拿到 records 后可自行写入 batch_<batch_id>.jsonl，并补 strategy 字段。
    """
    diff = _build_diff(instance, target_path)
    if "error" in diff:
        return {"ok": False, "diff": diff, "records": [], "error": diff["error"]}
    if verbose:
        _print_diff(diff)

    if not diff["can_apply"]:
        return {"ok": False, "diff": diff, "records": [], "error": "存在阻断项"}
    if confirm and not assume_yes and not _confirm(diff):
        return {"ok": False, "diff": diff, "records": [], "error": "用户取消"}

    old_parent_path = diff["current_parent"]
    snapshot = {
        "material": diff["material"],
        "parent": old_parent_path,
        "chain": diff["health"]["chain"],
        "health": diff["health"],
        "effective": _effective_values(instance, _effective_names(instance)),
        "local_overrides": _local_overrides(instance),
    }

    target_asset = _load(diff["target_parent"])
    if target_asset is None:
        return {"ok": False, "diff": diff, "records": [], "error": "目标父材质加载失败"}

    try:
        unreal.MaterialEditingLibrary.set_material_instance_parent(instance, target_asset)
    except Exception:
        try:
            instance.set_editor_property("parent", target_asset)
        except Exception as exc:
            return {"ok": False, "diff": diff, "records": [], "error": "设置父级失败：%s" % exc}

    read_back = ""
    try:
        read_back = _package_path(instance.get_editor_property("parent"))
    except Exception:
        pass
    if read_back != diff["target_parent"]:
        try:
            old_parent = _load(old_parent_path) if old_parent_path else None
            if old_parent is not None:
                unreal.MaterialEditingLibrary.set_material_instance_parent(instance, old_parent)
                unreal.log_warning("[NibsMP] 已在内存中把父级还原为 %s（未保存）" % old_parent_path)
        except Exception as exc:
            unreal.log_warning("[NibsMP] 还原父级失败，请在编辑器里手动撤销：%s" % exc)
        return {
            "ok": False,
            "diff": diff,
            "records": [],
            "error": "写后校验失败：当前父级 %s，预期 %s" % (read_back or "?", diff["target_parent"]),
        }

    # 强制保存：bOnlyIfIsDirty=False，避免“资产未标记脏”时误判为保存失败
    if unreal.EditorAssetLibrary.save_loaded_asset(instance, False) is False:
        return {"ok": False, "diff": diff, "records": [], "error": "保存资产失败"}

    # 写后校验：本地贴图覆盖是否仍生效，参数是否被意外清空
    after_names = _effective_names(instance)
    after_local = _local_overrides(instance)
    retained = [
        name
        for name in diff["texture_retention"]["kept"]
        if name in set(after_names.get("texture") or [])
    ]
    lost_local = sorted(set(after_local["texture"].keys()) - set(diff["texture_retention"]["kept"]))
    if len(retained) != len(diff["texture_retention"]["kept"]):
        unreal.log_warning(
            "[NibsMP] 写后校验：预期保留的贴图参数未全部生效（%d/%d）"
            % (len(retained), len(diff["texture_retention"]["kept"]))
        )
    if lost_local:
        unreal.log_warning("[NibsMP] 写后校验：本地贴图覆盖失效：%s" % ", ".join(lost_local))

    now = datetime.now().isoformat(timespec="seconds")
    records = [
        {
            "time": now,
            "material": diff["material"],
            "field": "snapshot",
            "before": snapshot,
            "after": None,
            "result": "ok",
        },
        {
            "time": now,
            "material": diff["material"],
            "field": "parent",
            "before": old_parent_path,
            "after": diff["target_parent"],
            "result": "ok",
        },
    ]
    unreal.log(
        "[NibsMP] 已替换父级：%s -> %s" % (old_parent_path or "(无)", diff["target_parent"])
    )
    return {"ok": True, "diff": diff, "records": records, "error": None}


def _write_records(path, records):
    with open(path, "w", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_apply(instance_path=None, target_path=None, assume_yes=False):
    instance, target = _resolve_targets(instance_path, target_path)
    if instance is None:
        return None

    result = apply_material(instance, target, assume_yes=assume_yes)
    if not result["ok"]:
        if result["error"] == "用户取消":
            unreal.log_warning("[NibsMP] 用户取消，未写入任何资产。")
        elif result["error"] == "存在阻断项":
            unreal.log_error("[NibsMP] 存在阻断项，未写入任何资产。")
        else:
            unreal.log_error("[NibsMP] 未写入任何资产：%s" % result["error"])
        return None

    log_path = os.path.join(
        _output_dir(), "material_apply_%s.jsonl" % datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    _write_records(log_path, result["records"])
    unreal.log("[NibsMP] 变更日志：%s" % log_path)
    return log_path


def _latest_changelog_with_parents():
    """从新到旧找第一份含 parent 记录的日志，避免失败的 revert 日志挡住回退。"""
    directory = _output_dir()
    candidates = []
    for name in os.listdir(directory):
        if (name.startswith("material_apply_") or name.startswith("material_revert_")) and name.endswith(
            ".jsonl"
        ):
            full = os.path.join(directory, name)
            candidates.append((os.path.getmtime(full), full))
    for _, full in sorted(candidates, reverse=True):
        try:
            if any(item.get("field") == "parent" for item in _read_changelog(full)):
                return full
        except Exception:
            continue
    return None


def _read_changelog(path):
    rows = []
    with open(path, "r", encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            if item.get("result") == "ok" and item.get("field"):
                rows.append(item)
    return rows


def _snapshot_from(rows):
    for item in rows:
        if item.get("field") == "snapshot" and isinstance(item.get("before"), dict):
            return item["before"]
    return None


def _verify_snapshot(instance, snapshot):
    """回退后与快照对比：参数名集合与取值都要复原，返回 {ok, missing, extra, changed}。"""
    result = {"ok": True, "missing": [], "extra": [], "changed": []}
    if not snapshot:
        return result
    expected = snapshot.get("effective") or {}
    current = _effective_values(instance, _effective_names(instance))
    for kind in KIND_LABELS:
        want = expected.get(kind) or {}
        have = current.get(kind) or {}
        missing = sorted(set(want.keys()) - set(have.keys()))
        extra = sorted(set(have.keys()) - set(want.keys()))
        changed = sorted(
            name for name in set(want.keys()) & set(have.keys()) if want[name] != have[name]
        )
        if missing:
            result["ok"] = False
            result["missing"].append("%s:%s" % (KIND_LABELS[kind], ",".join(missing)))
            unreal.log_warning("[NibsMP]   回退校验：%s 缺少 %s" % (KIND_LABELS[kind], ", ".join(missing)))
        if extra:
            result["ok"] = False
            result["extra"].append("%s:%s" % (KIND_LABELS[kind], ",".join(extra)))
            unreal.log_warning("[NibsMP]   回退校验：%s 多出 %s" % (KIND_LABELS[kind], ", ".join(extra)))
        if changed:
            result["ok"] = False
            result["changed"].append("%s:%s" % (KIND_LABELS[kind], ",".join(changed)))
            unreal.log_warning(
                "[NibsMP]   回退校验：%s 取值变化 %s" % (KIND_LABELS[kind], ", ".join(changed))
            )
        if want and not missing and not extra and not changed:
            unreal.log("[NibsMP]   回退校验：%s 与快照一致（%d）" % (KIND_LABELS[kind], len(want)))
    return result


def revert_material_records(parent_rows, dry_run=False, log_path=None):
    """按 parent 记录逐条还原父级，供 T-04 / T-05 复用。

    parent_rows 为日志中的 parent 记录列表；T-05 可按 batch_id 过滤后传入。
    返回 {"restored": n, "skipped": n, "failed": n, "log_path": ...}。
    """
    stream = open(log_path, "w", encoding="utf-8") if (log_path and not dry_run) else None
    restored = 0
    skipped = 0
    failed = 0
    try:
        for item in reversed(parent_rows):
            material_path = item.get("material", "")
            before = item.get("before", "")
            after = item.get("after", "")
            try:
                instance = _load(material_path)
                if instance is None:
                    raise RuntimeError("加载失败")
                if not isinstance(instance, unreal.MaterialInstanceConstant):
                    raise RuntimeError("不是 MaterialInstanceConstant")
                current = _package_path(instance.get_editor_property("parent"))
                if current == before:
                    skipped += 1
                    continue
                if dry_run:
                    unreal.log("[NibsMP][预览] %s 父级 %s -> %s" % (material_path, current, before))
                    restored += 1
                    continue

                if current not in (before, after):
                    unreal.log_warning(
                        "[NibsMP] %s 当前父级 %s 与日志 after %s 不一致，仍按日志还原到 %s"
                        % (material_path, current, after or "(空)", before)
                    )
                target = _load(before)
                if target is None:
                    raise RuntimeError("原父级加载失败：%s" % before)
                unreal.MaterialEditingLibrary.set_material_instance_parent(instance, target)
                if unreal.EditorAssetLibrary.save_loaded_asset(instance, False) is False:
                    raise RuntimeError("保存资产失败")
                restored += 1
                unreal.log("[NibsMP] 已还原 %s 父级 -> %s" % (material_path, before))
                if stream is not None:
                    stream.write(
                        json.dumps(
                            {
                                "time": datetime.now().isoformat(timespec="seconds"),
                                "material": material_path,
                                "field": "parent",
                                "before": after,
                                "after": before,
                                "result": "ok",
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            except Exception as exc:
                failed += 1
                unreal.log_error("[NibsMP] 回退失败 %s：%s" % (material_path, exc))
                if stream is not None:
                    stream.write(
                        json.dumps(
                            {
                                "time": datetime.now().isoformat(timespec="seconds"),
                                "material": material_path,
                                "field": "parent",
                                "result": "failed",
                                "error": str(exc),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
    finally:
        if stream is not None:
            stream.close()
    return {"restored": restored, "skipped": skipped, "failed": failed, "log_path": log_path}


def run_revert(log_path=None, dry_run=False):
    path = log_path or _latest_changelog_with_parents()
    if not path or not os.path.isfile(path):
        unreal.log_error("[NibsMP] 找不到变更日志，无法回退。")
        return None

    rows = _read_changelog(path)
    parent_rows = [item for item in rows if item.get("field") == "parent"]
    if not parent_rows:
        unreal.log_warning("[NibsMP] 日志中没有父级记录：%s" % path)
        return None
    snapshot = _snapshot_from(rows)

    unreal.log(
        "[NibsMP]%s回退来源：%s，共 %d 条父级记录"
        % ("[预览] " if dry_run else "", path, len(parent_rows))
    )

    output = None
    if not dry_run:
        output = os.path.join(
            _output_dir(), "material_revert_%s.jsonl" % datetime.now().strftime("%Y%m%d_%H%M%S")
        )
    stats = revert_material_records(parent_rows, dry_run=dry_run, log_path=output)

    if not dry_run and snapshot and stats["restored"]:
        instance = _load(snapshot.get("material", ""))
        if instance is not None:
            _verify_snapshot(instance, snapshot)

    unreal.log(
        "[NibsMP] 回退%s：还原 %d，已是原值 %d，失败 %d"
        % ("预览完成" if dry_run else "完成", stats["restored"], stats["skipped"], stats["failed"])
    )
    if output:
        unreal.log("[NibsMP] 回退日志：%s" % output)
        unreal.log("[NibsMP] 再执行一次 revert 会把这次回退重做（日志里 before/after 已互换）。")
    return output


def open_output_dir():
    directory = _output_dir()
    unreal.log("[NibsMP] 输出目录：%s" % directory)
    try:
        os.startfile(directory)
    except Exception as exc:
        unreal.log_warning("[NibsMP] 打开目录失败：%s（可手动访问上述路径）" % exc)


def main(argv):
    args = list(argv[1:])
    mode = args[0].strip().lower() if args else "inspect"
    rest = args[1:]

    if mode == "inspect":
        run_inspect(rest[0] if rest else None)
    elif mode == "preview":
        run_preview(rest[0] if rest else None, rest[1] if len(rest) > 1 else None)
    elif mode == "apply":
        run_apply(rest[0] if rest else None, rest[1] if len(rest) > 1 else None)
    elif mode == "revert":
        run_revert(rest[0] if rest else None)
    elif mode == "revert_preview":
        run_revert(rest[0] if rest else None, dry_run=True)
    elif mode == "open":
        open_output_dir()
    else:
        unreal.log_error(
            "[NibsMP] 未知模式：%s（可用：inspect / preview / apply / revert / revert_preview / open）"
            % mode
        )


if __name__ == "__main__":
    main(sys.argv)
