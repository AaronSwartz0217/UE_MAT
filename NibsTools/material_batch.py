"""NIBS 材质统一批处理替换（T-05 进阶版）。

在 T-04 单材质换父级能力之上做批量：按白名单扫描候选，预演不写盘，
按批应用并落独立日志，支持按批次回退与部分失败续跑。

两种策略：
    parent  —— 保留材质实例，把父级换成 TARGET_PARENT_MATERIAL。
    default —— 把父级退化为 DEFAULT_MATERIAL（仅对 MaterialInstanceConstant 生效；
               ALLOW_DEFAULT_MATERIAL 默认关闭）。

边界：
    - 只处理 /Game/ 下白名单目录内的 MaterialInstanceConstant。
    - Custom 节点、已分流 StaticSwitch、贴图参数会丢失的材质一律排除，转人工。
    - 不生成新资产；不替换场景/蓝图里的材质引用；不承诺零外观差异。

用法：
    py ".../material_batch.py" preview
    py ".../material_batch.py" apply [每批数量]
    py ".../material_batch.py" single            # 处理当前选中的 1 个材质实例
    py ".../material_batch.py" single_preview    # 只看选中材质的判断结果
    py ".../material_batch.py" revert_preview [batch_id]
    py ".../material_batch.py" revert [batch_id]
    py ".../material_batch.py" open

输出：
    Saved/NibsMaterialBatch/preview_<时间戳>.csv   人工查看 / 排序
    Saved/NibsMaterialBatch/preview_<时间戳>.json  预演指纹，apply 校验用
    Saved/NibsMaterialBatch/batch_<batch_id>.jsonl 批次日志（首行 batch_id）
    Saved/NibsMaterialBatch/batch_revert_<batch_id>_<时间戳>.jsonl
"""

import csv
import json
import os
import sys
from datetime import datetime

import unreal

try:
    from NibsTools import material_parent as mp
except ImportError:  # 直接 py 执行本文件时，同目录导入
    import material_parent as mp

TOOL_VERSION = "0.1"
OUTPUT_DIR_NAME = "NibsMaterialBatch"

# ---- 配置项（与规划文档第 7 节对齐） ----
BATCH_SIZE = 20                  # 每批处理数量
WHITELIST_DIRS = []              # 例：["AFCore/Materials"]；默认空表示全禁
STRATEGY_DEFAULT = "parent"      # parent / default
ALLOW_DEFAULT_MATERIAL = False   # 是否允许退化默认材质
REQUIRE_PREVIEW = True           # 未跑预演不允许应用
TARGET_PARENT_MATERIAL = mp.DEFAULT_PARENT_MATERIAL
DEFAULT_MATERIAL = "/Engine/EngineMaterials/DefaultMaterial"
# 命中这些路径关键词的材质优先走 default 策略（需要 ALLOW_DEFAULT_MATERIAL=True）
DEFAULT_KEYWORDS = ("deprecated", "temp", "placeholder", "_old", "废弃", "临时", "兜底")
NOOP_MAX_DEPTH = 2               # 链深与参数都低于阈值视为无需处理
NOOP_MAX_PARAMS = 30

CSV_FIELDS = [
    "material",
    "dir",
    "strategy",
    "target_parent",
    "current_parent",
    "depth_before",
    "inherited_params",
    "texture_total",
    "texture_local",
    "texture_retention",
    "dropped_count",
    "dropped_names",
    "static_switch_changes",
    "decision",
    "reason",
    "blockers",
]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _output_dir():
    base = unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_saved_dir())
    path = os.path.normpath(os.path.join(base, OUTPUT_DIR_NAME))
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


def _package_path(asset):
    try:
        raw = unreal.EditorAssetLibrary.get_path_name_for_loaded_asset(asset)
    except Exception:
        raw = asset.get_path_name()
    return raw.split(".")[0]


def _load(path):
    if not path:
        return None
    return unreal.EditorAssetLibrary.load_asset(path)


def _selected_assets():
    try:
        return list(unreal.EditorUtilityLibrary.get_selected_assets())
    except Exception:
        return []


def _asset_class_name(asset_data):
    try:
        return str(asset_data.asset_class_name)
    except Exception:
        try:
            return str(asset_data.asset_class_path.asset_name)
        except Exception:
            return ""


def _normalize_whitelist():
    result = []
    for item in WHITELIST_DIRS:
        text = str(item).strip().replace("\\", "/").strip("/")
        if text.lower().startswith("game/"):
            text = text[5:]
        if text:
            result.append(text)
    return result


def _config_fingerprint():
    return {
        "tool": TOOL_VERSION,
        "whitelist": sorted(_normalize_whitelist()),
        "strategy_default": STRATEGY_DEFAULT,
        "allow_default": bool(ALLOW_DEFAULT_MATERIAL),
        "target_parent": TARGET_PARENT_MATERIAL,
        "default_material": DEFAULT_MATERIAL,
        "batch_size": BATCH_SIZE,
        "noop_depth": NOOP_MAX_DEPTH,
        "noop_params": NOOP_MAX_PARAMS,
        "max_depth": mp.MAX_PARENT_DEPTH,
        "max_params": mp.MAX_INHERITED_PARAMS,
    }


def _validate_config(require_whitelist=True):
    errors = []
    whitelist = _normalize_whitelist()
    if require_whitelist and not whitelist:
        errors.append("WHITELIST_DIRS 为空：默认全禁，请先配置允许处理的目录")
    if STRATEGY_DEFAULT not in ("parent", "default"):
        errors.append("STRATEGY_DEFAULT 只能是 parent 或 default")
    if STRATEGY_DEFAULT == "default" and not ALLOW_DEFAULT_MATERIAL:
        errors.append("STRATEGY_DEFAULT=default 时必须同时打开 ALLOW_DEFAULT_MATERIAL")
    if int(BATCH_SIZE) <= 0:
        errors.append("BATCH_SIZE 必须大于 0")
    return errors


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return json.load(stream)
    except Exception:
        return None


def _write_csv(path, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        pass
    return rows


def _write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def _preview_files():
    directory = _output_dir()
    result = []
    for name in os.listdir(directory):
        if name.startswith("preview_") and name.endswith(".json"):
            full = os.path.join(directory, name)
            result.append((os.path.getmtime(full), full))
    return sorted(result, reverse=True)


def _latest_preview():
    files = _preview_files()
    return _read_json(files[0][1]) if files else None


def _batch_logs():
    directory = _output_dir()
    result = []
    for name in os.listdir(directory):
        if name.startswith("batch_") and not name.startswith("batch_revert_") and name.endswith(".jsonl"):
            full = os.path.join(directory, name)
            result.append((os.path.getmtime(full), full))
    return sorted(result, reverse=True)


def _find_batch_log(batch_id=None):
    logs = _batch_logs()
    if not logs:
        return None
    if batch_id:
        for _, full in logs:
            name = os.path.basename(full)
            if batch_id in name:
                return full
        return None
    return logs[0][1]


# ---------------------------------------------------------------------------
# 扫描与筛选
# ---------------------------------------------------------------------------

def _scan_packages():
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    paths = []
    seen = set()
    for directory in _normalize_whitelist():
        root = "/Game/" + directory
        try:
            assets = registry.get_assets_by_path(root, recursive=True)
        except Exception as exc:
            unreal.log_warning("[NibsMB] 扫描目录失败 %s：%s" % (root, exc))
            continue
        if not assets:
            unreal.log_warning("[NibsMB] 白名单目录不存在或为空：%s" % root)
            continue
        for asset_data in assets:
            if _asset_class_name(asset_data) != "MaterialInstanceConstant":
                continue
            package = str(asset_data.package_name)
            if package in seen:
                continue
            seen.add(package)
            paths.append(package)
    paths.sort()
    return paths


def _select_strategy(package_path):
    lower = package_path.lower()
    if ALLOW_DEFAULT_MATERIAL:
        for keyword in DEFAULT_KEYWORDS:
            if keyword.lower() in lower:
                return "default", DEFAULT_MATERIAL
    if STRATEGY_DEFAULT == "default" and ALLOW_DEFAULT_MATERIAL:
        return "default", DEFAULT_MATERIAL
    return "parent", TARGET_PARENT_MATERIAL


def _evaluate(package_path, single=False):
    row = {
        "material": package_path,
        "dir": package_path.split("/")[2] if package_path.count("/") >= 2 else "",
        "strategy": "",
        "target_parent": "",
        "current_parent": "",
        "depth_before": 0,
        "inherited_params": 0,
        "texture_total": 0,
        "texture_local": 0,
        "texture_retention": 1.0,
        "dropped_count": 0,
        "dropped_names": "",
        "static_switch_changes": "",
        "decision": "exclude",
        "reason": "",
        "blockers": "",
    }

    instance = _load(package_path)
    if instance is None or not isinstance(instance, unreal.MaterialInstanceConstant):
        row["reason"] = "不是 MaterialInstanceConstant"
        return row

    strategy, target = _select_strategy(package_path)
    row["strategy"] = strategy
    row["target_parent"] = target
    try:
        row["current_parent"] = _package_path(instance.get_editor_property("parent"))
    except Exception:
        row["current_parent"] = ""
    if row["current_parent"] == target:
        row["reason"] = "已是目标父级"
        return row

    protected = mp.protected_reason(instance)
    if protected:
        row["reason"] = protected
        return row

    diff = mp.preview_material(instance, target)
    if "error" in diff:
        row["reason"] = diff["error"]
        return row

    health = diff["health"]
    row["depth_before"] = health["depth"]
    row["inherited_params"] = health["inherited_count"]
    row["texture_total"] = health["texture_total"]
    row["texture_local"] = health["texture_local"]
    row["texture_retention"] = diff["texture_retention"]["rate"]
    row["dropped_count"] = len(diff["will_drop"])
    row["dropped_names"] = ";".join(
        "%s:%s" % (item["type"], item["name"]) for item in diff["will_drop"][:50]
    )
    row["static_switch_changes"] = ";".join(
        change["name"] for change in diff["static_switch_changes"]
    )
    row["blockers"] = "；".join(diff["blockers"])

    if not single and health["depth"] <= NOOP_MAX_DEPTH and health["inherited_count"] <= NOOP_MAX_PARAMS:
        row["reason"] = "无需处理：链深 ≤ %d 且参数 ≤ %d" % (NOOP_MAX_DEPTH, NOOP_MAX_PARAMS)
        return row
    if health["has_custom"] is True:
        row["reason"] = "含 Custom 节点，转人工"
        return row
    if health["static_switch_overrides"] or diff["static_switch_changes"]:
        row["reason"] = "StaticSwitch 已分流，转人工"
        return row
    if diff["blockers"]:
        row["reason"] = "阻断：%s" % "；".join(diff["blockers"])
        return row

    row["decision"] = "apply"
    row["reason"] = "进入候选"
    return row


def _evaluate_all():
    rows = []
    packages = _scan_packages()
    for index, package in enumerate(packages):
        rows.append(_evaluate(package))
        if (index + 1) % 50 == 0:
            unreal.log("[NibsMB] 已检查 %d/%d" % (index + 1, len(packages)))
    return rows, len(packages)


# ---------------------------------------------------------------------------
# 预演
# ---------------------------------------------------------------------------

def run_preview():
    errors = _validate_config()
    if errors:
        for error in errors:
            unreal.log_error("[NibsMB] 配置错误：%s" % error)
        return None

    rows, scanned = _evaluate_all()
    rows.sort(key=lambda item: (item["dir"], item["strategy"], -int(item["depth_before"]), item["material"]))
    candidates = [row for row in rows if row["decision"] == "apply"]
    strategies = {}
    excluded_reasons = {}
    for row in rows:
        if row["decision"] == "apply":
            strategies[row["strategy"]] = strategies.get(row["strategy"], 0) + 1
        else:
            key = row["reason"].split("：")[0]
            excluded_reasons[key] = excluded_reasons.get(key, 0) + 1

    path_csv = os.path.join(_output_dir(), "preview_%s.csv" % _stamp())
    path_json = path_csv[:-4] + ".json"
    _write_csv(path_csv, rows)
    _write_json(
        path_json,
        {
            "tool": TOOL_VERSION,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "config": _config_fingerprint(),
            "scanned": scanned,
            "candidate_count": len(candidates),
            "rows": rows,
        },
    )

    unreal.log("[NibsMB] 预演完成：扫描 %d，候选 %d" % (scanned, len(candidates)))
    if strategies:
        unreal.log(
            "[NibsMB] 策略分布：%s"
            % "，".join("%s=%d" % (key, value) for key, value in sorted(strategies.items()))
        )
    if excluded_reasons:
        unreal.log(
            "[NibsMB] 排除原因：%s"
            % "，".join("%s=%d" % (key, value) for key, value in sorted(excluded_reasons.items()))
        )
    if len(candidates) > BATCH_SIZE:
        unreal.log_warning(
            "[NibsMB] 候选 %d 超过单批上限 %d，apply 会自动分批提示剩余量。"
            % (len(candidates), BATCH_SIZE)
        )
    unreal.log("[NibsMB] 预演 CSV：%s" % path_csv)
    unreal.log("[NibsMB] 预演指纹：%s" % path_json)
    if not candidates:
        unreal.log_warning("[NibsMB] 没有进入候选的材质，检查白名单与筛选阈值。")
    return path_csv


# ---------------------------------------------------------------------------
# 应用
# ---------------------------------------------------------------------------

def _confirm_batch(batch_id, planned, remaining):
    strategies = {}
    for row in planned:
        strategies[row["strategy"]] = strategies.get(row["strategy"], 0) + 1
    message = (
        "批次：%s\n"
        "本次执行：%d 个材质\n"
        "策略：%s\n"
        "剩余未执行：%d 个\n\n"
        "执行后请观察编辑器 Shader 重编与画面差异，确认后继续下一批。\n"
        "确认执行本批？"
        % (
            batch_id,
            len(planned),
            "，".join("%s=%d" % (key, value) for key, value in sorted(strategies.items())),
            remaining,
        )
    )
    try:
        answer = unreal.EditorDialog.show_message(
            "NIBS 材质批处理", message, unreal.AppMsgType.YES_NO
        )
    except Exception as exc:
        unreal.log_error("[NibsMB] 无法弹出确认框，已取消：%s" % exc)
        return False
    return answer == unreal.AppReturnType.YES


def _failed_record(batch_id, row, current, error):
    return {
        "time": datetime.now().isoformat(timespec="seconds"),
        "batch_id": batch_id,
        "material": row["material"],
        "field": "parent",
        "before": current,
        "after": row["target_parent"],
        "strategy": row["strategy"],
        "result": "failed",
        "error": error,
    }


def _apply_candidate(row, batch_id):
    """执行一条候选，返回 (status, records, instance)，status 为 ok / failed / skipped。"""
    package = row["material"]
    target = row["target_parent"]
    instance = _load(package)
    if instance is None:
        return "failed", [_failed_record(batch_id, row, None, "加载失败")], None

    current = ""
    try:
        current = _package_path(instance.get_editor_property("parent"))
    except Exception:
        pass
    if current == target:
        return (
            "skipped",
            [
                {
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "batch_id": batch_id,
                    "material": package,
                    "field": "parent",
                    "before": current,
                    "after": target,
                    "strategy": row["strategy"],
                    "result": "skipped",
                    "error": "已是目标父级",
                }
            ],
            instance,
        )

    result = mp.apply_material(instance, target, assume_yes=True, confirm=False, verbose=False)
    if result["ok"]:
        records = []
        for record in result["records"]:
            record["batch_id"] = batch_id
            record["strategy"] = row["strategy"]
            records.append(record)
        return "ok", records, instance
    return "failed", [_failed_record(batch_id, row, current, result["error"])], instance


def _confirm_single(row):
    message = (
        "材质：%s\n"
        "当前父级：%s\n"
        "目标父级：%s\n"
        "策略：%s\n\n"
        "链深：%d，继承参数：%d\n"
        "将丢弃参数：%d 个\n"
        "本地贴图保留率：%.0f%%\n\n"
        "确认写入父级？"
        % (
            row["material"],
            row["current_parent"] or "(无)",
            row["target_parent"],
            row["strategy"],
            int(row["depth_before"]),
            int(row["inherited_params"]),
            int(row["dropped_count"]),
            row["texture_retention"] * 100.0,
        )
    )
    try:
        answer = unreal.EditorDialog.show_message(
            "NIBS 材质批处理 - 单个处理", message, unreal.AppMsgType.YES_NO
        )
    except Exception as exc:
        unreal.log_error("[NibsMB] 无法弹出确认框，已取消：%s" % exc)
        return False
    return answer == unreal.AppReturnType.YES


def run_apply(limit=None, assume_yes=False):
    errors = _validate_config()
    if errors:
        for error in errors:
            unreal.log_error("[NibsMB] 配置错误：%s" % error)
        return None

    preview = _latest_preview()
    if REQUIRE_PREVIEW:
        if preview is None:
            unreal.log_error("[NibsMB] 未找到预演结果；请先执行 preview。")
            return None
        if preview.get("config") != _config_fingerprint():
            unreal.log_error("[NibsMB] 配置已变化，请重新执行 preview。")
            return None

    rows, _ = _evaluate_all()
    candidates = [row for row in rows if row["decision"] == "apply"]
    if REQUIRE_PREVIEW:
        approved = {
            row["material"]
            for row in preview.get("rows", [])
            if row.get("decision") == "apply"
        }
        candidates = [row for row in candidates if row["material"] in approved]

    if not candidates:
        unreal.log_warning("[NibsMB] 没有可执行候选。")
        return None

    batch_limit = int(BATCH_SIZE)
    if limit:
        try:
            batch_limit = int(limit)
        except Exception:
            unreal.log_error("[NibsMB] 每批数量必须是整数：%s" % limit)
            return None
    if batch_limit <= 0:
        unreal.log_error("[NibsMB] 每批数量必须大于 0。")
        return None
    if batch_limit > BATCH_SIZE:
        unreal.log_warning(
            "[NibsMB] 单批数量 %d 超过配置上限 %d，已按 %d 执行。"
            % (batch_limit, BATCH_SIZE, BATCH_SIZE)
        )
        batch_limit = BATCH_SIZE

    planned = candidates[:batch_limit]
    remaining = len(candidates) - len(planned)
    batch_id = _stamp()
    if not assume_yes and not _confirm_batch(batch_id, planned, remaining):
        unreal.log_warning("[NibsMB] 用户取消，未写入任何资产。")
        return None

    records = [
        {
            "time": datetime.now().isoformat(timespec="seconds"),
            "batch_id": batch_id,
            "field": "batch",
            "before": _config_fingerprint(),
            "after": {"planned": len(planned), "remaining": remaining},
            "result": "started",
        }
    ]
    ok = 0
    failed = 0
    skipped = 0
    depth_after = []
    retention_values = []

    for index, row in enumerate(planned, 1):
        status, candidate_records, instance = _apply_candidate(row, batch_id)
        records.extend(candidate_records)
        if status == "ok":
            ok += 1
            retention_values.append(row["texture_retention"])
            depth_after.append(_safe_depth(instance))
            unreal.log("[NibsMB] %d/%d 已替换 %s" % (index, len(planned), row["material"]))
        elif status == "skipped":
            skipped += 1
            depth_after.append(_safe_depth(instance))
        else:
            failed += 1
            unreal.log_error(
                "[NibsMB] %d/%d 替换失败 %s：%s"
                % (index, len(planned), row["material"], candidate_records[-1].get("error"))
            )

    attempted = ok + failed
    success_rate = 1.0 if attempted == 0 else round(ok / float(attempted), 4)
    avg_depth = round(sum(depth_after) / float(len(depth_after)), 2) if depth_after else 0.0
    min_retention = min(retention_values) if retention_values else 1.0
    summary = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "batch_id": batch_id,
        "field": "batch_summary",
        "before": {"planned": len(planned)},
        "after": {
            "ok": ok,
            "failed": failed,
            "skipped": skipped,
            "success_rate": success_rate,
            "avg_depth_after": avg_depth,
            "texture_retention_min": min_retention,
            "shader_recompiles": ok,
            "remaining": remaining,
        },
        "result": "ok" if failed == 0 else "partial",
    }
    records.append(summary)
    log_path = os.path.join(_output_dir(), "batch_%s.jsonl" % batch_id)
    _write_jsonl(log_path, records)

    unreal.log(
        "[NibsMB] 批次 %s 完成：成功 %d，失败 %d，跳过 %d，成功率 %.0f%%"
        % (batch_id, ok, failed, skipped, success_rate * 100.0)
    )
    unreal.log(
        "[NibsMB] 替换后平均链深 %.2f，贴图保留率 %.0f%%，参考 Shader 重编 %d 个"
        % (avg_depth, min_retention * 100.0, ok)
    )
    if remaining:
        unreal.log_warning("[NibsMB] 还有 %d 个候选未执行，可再次运行 apply。" % remaining)
    if failed:
        unreal.log_error("[NibsMB] 本批标记 partial；再次运行 apply 会重试失败条目。")
    unreal.log("[NibsMB] 批次日志：%s" % log_path)
    return log_path


def run_single(dry_run=False, assume_yes=False):
    """对当前选中的 1 个材质实例走同一套批处理规则；不要求白名单。"""
    errors = _validate_config(require_whitelist=False)
    if errors:
        for error in errors:
            unreal.log_error("[NibsMB] 配置错误：%s" % error)
        return None

    assets = _selected_assets()
    if len(assets) != 1:
        unreal.log_error(
            "[NibsMB] 单个处理需要在内容浏览器中选中 1 个材质实例（当前 %d 个）。" % len(assets)
        )
        return None
    instance = assets[0]
    if not isinstance(instance, unreal.MaterialInstanceConstant):
        unreal.log_error("[NibsMB] 单个处理只支持 MaterialInstanceConstant。")
        return None

    package = _package_path(instance)
    row = _evaluate(package, single=True)
    unreal.log(
        "[NibsMB] 单个处理：%s -> %s（策略 %s）"
        % (package, row["target_parent"] or "-", row["strategy"] or "-")
    )
    unreal.log(
        "[NibsMB] 链深 %d，继承参数 %d，丢弃参数 %d，贴图保留率 %.0f%%"
        % (
            int(row["depth_before"]),
            int(row["inherited_params"]),
            int(row["dropped_count"]),
            row["texture_retention"] * 100.0,
        )
    )
    if row["decision"] != "apply":
        unreal.log_error("[NibsMB] 不符合批处理规则：%s" % row["reason"])
        if row["blockers"]:
            unreal.log_error("[NibsMB] 阻断项：%s" % row["blockers"])
        return None
    if dry_run:
        unreal.log("[NibsMB] 单个预演通过；执行 single 应用。")
        return row
    if not assume_yes and not _confirm_single(row):
        unreal.log_warning("[NibsMB] 用户取消，未写入任何资产。")
        return None

    batch_id = _stamp()
    records = [
        {
            "time": datetime.now().isoformat(timespec="seconds"),
            "batch_id": batch_id,
            "field": "batch",
            "before": _config_fingerprint(),
            "after": {"planned": 1, "remaining": 0, "mode": "single"},
            "result": "started",
        }
    ]
    status, candidate_records, applied = _apply_candidate(row, batch_id)
    records.extend(candidate_records)

    ok = 1 if status == "ok" else 0
    failed = 1 if status == "failed" else 0
    skipped = 1 if status == "skipped" else 0
    attempted = ok + failed
    success_rate = 1.0 if attempted == 0 else round(ok / float(attempted), 4)
    depth_after = _safe_depth(applied) if applied is not None else 0.0
    retention = row["texture_retention"] if status == "ok" else 1.0
    records.append(
        {
            "time": datetime.now().isoformat(timespec="seconds"),
            "batch_id": batch_id,
            "field": "batch_summary",
            "before": {"planned": 1},
            "after": {
                "ok": ok,
                "failed": failed,
                "skipped": skipped,
                "success_rate": success_rate,
                "avg_depth_after": depth_after,
                "texture_retention_min": retention,
                "shader_recompiles": ok,
                "remaining": 0,
                "mode": "single",
            },
            "result": "ok" if failed == 0 else "partial",
        }
    )
    log_path = os.path.join(_output_dir(), "batch_%s.jsonl" % batch_id)
    _write_jsonl(log_path, records)

    if status == "ok":
        unreal.log(
            "[NibsMB] 单个处理完成：%s 链深 %.2f，贴图保留率 %.0f%%"
            % (package, depth_after, retention * 100.0)
        )
    elif status == "skipped":
        unreal.log_warning("[NibsMB] 单个处理跳过：已是目标父级。")
    else:
        unreal.log_error(
            "[NibsMB] 单个处理失败：%s" % (candidate_records[-1].get("error") if candidate_records else "未知错误")
        )
    unreal.log("[NibsMB] 批次日志：%s" % log_path)
    return log_path


def _safe_depth(instance):
    try:
        return int(mp.inspect_material(instance)["depth"])
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# 回退
# ---------------------------------------------------------------------------

def run_revert(batch_id=None, dry_run=False):
    path = _find_batch_log(batch_id)
    if not path:
        unreal.log_error("[NibsMB] 找不到批次日志，无法回退。")
        return None

    rows = _read_jsonl(path)
    if not rows:
        unreal.log_error("[NibsMB] 批次日志为空：%s" % path)
        return None
    batch = rows[0].get("batch_id") or os.path.basename(path)[len("batch_"):-len(".jsonl")]
    parent_rows = [
        row for row in rows if row.get("field") == "parent" and row.get("result") == "ok"
    ]
    if not parent_rows:
        unreal.log_warning("[NibsMB] 批次 %s 没有成功的父级记录。" % batch)
        return None

    snapshots = {}
    for row in rows:
        if row.get("field") == "snapshot" and isinstance(row.get("before"), dict):
            material = row["before"].get("material")
            if material:
                snapshots[material] = row["before"]

    output = None
    if not dry_run:
        output = os.path.join(_output_dir(), "batch_revert_%s_%s.jsonl" % (batch, _stamp()))
    unreal.log(
        "[NibsMB]%s回退批次 %s：%d 条父级记录"
        % ("[预览] " if dry_run else "", batch, len(parent_rows))
    )
    stats = mp.revert_material_records(parent_rows, dry_run=dry_run, log_path=output)

    consistent = 0
    inconsistent = 0
    if not dry_run:
        for material, snapshot in snapshots.items():
            if not any(row.get("material") == material for row in parent_rows):
                continue
            instance = _load(material)
            if instance is None:
                inconsistent += 1
                unreal.log_error("[NibsMB] 回退校验：无法加载 %s" % material)
                continue
            result = mp.verify_snapshot(instance, snapshot)
            if result["ok"]:
                consistent += 1
            else:
                inconsistent += 1
                unreal.log_warning("[NibsMB] 回退校验不一致：%s" % material)

    unreal.log(
        "[NibsMB] 回退%s：还原 %d，已是原值 %d，失败 %d"
        % ("预览完成" if dry_run else "完成", stats["restored"], stats["skipped"], stats["failed"])
    )
    if not dry_run:
        unreal.log(
            "[NibsMB] 回退一致性：一致 %d，不一致 %d（阈值 100%% 复原）" % (consistent, inconsistent)
        )
        unreal.log("[NibsMB] 回退日志：%s" % output)
    return output


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def open_output_dir():
    directory = _output_dir()
    unreal.log("[NibsMB] 输出目录：%s" % directory)
    try:
        os.startfile(directory)
    except Exception as exc:
        unreal.log_warning("[NibsMB] 打开目录失败：%s" % exc)


def main(argv):
    args = list(argv[1:])
    mode = args[0].strip().lower() if args else "preview"
    rest = args[1:]

    if mode == "preview":
        run_preview()
    elif mode == "apply":
        run_apply(rest[0] if rest else None)
    elif mode == "single":
        run_single()
    elif mode == "single_preview":
        run_single(dry_run=True)
    elif mode == "revert":
        run_revert(rest[0] if rest else None)
    elif mode == "revert_preview":
        run_revert(rest[0] if rest else None, dry_run=True)
    elif mode == "open":
        open_output_dir()
    else:
        unreal.log_error(
            "[NibsMB] 未知模式：%s（可用：preview / apply / single / single_preview / revert / revert_preview / open）"
            % mode
        )


if __name__ == "__main__":
    main(sys.argv)
