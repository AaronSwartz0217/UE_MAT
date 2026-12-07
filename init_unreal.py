"""NIBS 材质工具菜单注册（编辑器启动时自动执行）。

菜单位置：Tools 菜单下的「NIBS 材质父级」与「NIBS 材质批处理」子菜单。

安装方式：把 NibsTools 目录与本文件放到项目的 `Content/Python/`，重启编辑器。
"""

import unreal

MAIN_MENU = "LevelEditor.MainMenu"
PARENT_SUBMENU_NAME = "NibsMaterialParent"
PARENT_SUBMENU_LABEL = "NIBS 材质父级"
BATCH_SUBMENU_NAME = "NibsMaterialBatch"
BATCH_SUBMENU_LABEL = "NIBS 材质批处理"

# 每次点击 reload，改完脚本不必重启编辑器
RELOAD_MP = "import importlib; from NibsTools import material_parent as _mp; importlib.reload(_mp); "
RELOAD_MB = "import importlib; from NibsTools import material_batch as _mb; importlib.reload(_mb); "

PARENT_ENTRIES = [
    (
        "NibsMaterialParentInspect",
        "1. 检视选中材质父级（只读）",
        "输出父级链、参数 / 贴图 / StaticSwitch / MaterialFunction / Custom 体检结果，不修改资产；选中 1 个材质或材质实例",
        RELOAD_MP + "_mp.run_inspect()",
    ),
    (
        "NibsMaterialParentPreview",
        "2. 生成替换差异预览（不写资产）",
        "选中 1 个资产时使用内置默认父材质；选中 2 个资产时第 2 个作为目标父材质",
        RELOAD_MP + "_mp.run_preview()",
    ),
    (
        "NibsMaterialParentApply",
        "3. 应用替换（人工确认后写入）",
        "重新生成差异并弹窗确认；存在 Custom / StaticSwitch / 贴图丢失等阻断项时拒绝写入",
        RELOAD_MP + "_mp.run_apply()",
    ),
    (
        "NibsMaterialParentOpen",
        "4. 打开输出目录",
        "打开 Saved/NibsMaterialParent，查看体检、差异预览与变更日志",
        RELOAD_MP + "_mp.open_output_dir()",
    ),
    (
        "NibsMaterialParentRevertPreview",
        "5. 回退：预览（不写资产）",
        "按最近一次变更日志打印将要还原的父级，不修改任何资产",
        RELOAD_MP + "_mp.run_revert(dry_run=True)",
    ),
    (
        "NibsMaterialParentRevert",
        "6. 回退：执行（还原父级）",
        "按最近一次变更日志还原父级并写入回退日志，再执行一次等于重做",
        RELOAD_MP + "_mp.run_revert()",
    ),
]

BATCH_ENTRIES = [
    (
        "NibsMaterialBatchSingle",
        "0. 单个处理（选中材质）",
        "对内容浏览器中选中的 1 个材质实例按同一套规则体检、确认后替换，并写入独立批次日志",
        RELOAD_MB + "_mb.run_single()",
    ),
    (
        "NibsMaterialBatchPreview",
        "1. 预演（只读）",
        "按白名单扫描 MaterialInstanceConstant，输出 CSV / JSON；不写 Content",
        RELOAD_MB + "_mb.run_preview()",
    ),
    (
        "NibsMaterialBatchApply",
        "2. 应用一批（人工确认）",
        "按 BATCH_SIZE 执行一批，弹窗确认；先预演才允许应用",
        RELOAD_MB + "_mb.run_apply()",
    ),
    (
        "NibsMaterialBatchRevertPreview",
        "3. 回退最近一批：预览",
        "打印最近一批批次日志将要还原的父级，不修改资产",
        RELOAD_MB + "_mb.run_revert(dry_run=True)",
    ),
    (
        "NibsMaterialBatchRevert",
        "4. 回退最近一批：执行",
        "按最近一批批次日志还原父级，并核对快照参数一致性",
        RELOAD_MB + "_mb.run_revert()",
    ),
    (
        "NibsMaterialBatchOpen",
        "5. 打开输出目录",
        "打开 Saved/NibsMaterialBatch，查看预演 CSV / JSON 与批次日志",
        RELOAD_MB + "_mb.open_output_dir()",
    ),
]


def _make_entry(name, label, tooltip, command):
    """构造菜单项；不同版本对必填字段的校验不一致，做一次回退。"""
    try:
        entry = unreal.ToolMenuEntry(name=name, type=unreal.MultiBlockType.MENU_ENTRY)
    except TypeError:
        entry = unreal.ToolMenuEntry(
            name=name,
            type=unreal.MultiBlockType.MENU_ENTRY,
            user_interface_action_type=unreal.UserInterfaceActionType.BUTTON,
            insert_position=unreal.ToolMenuInsert(name="", position=unreal.ToolMenuInsertType.DEFAULT),
        )
    entry.set_label(label)
    entry.set_tool_tip(tooltip)
    entry.set_string_command(unreal.ToolMenuStringCommandType.PYTHON, "", command)
    return entry


def _register_submenu(menus, main_menu, name, label, entries, tag):
    submenu = main_menu.add_sub_menu(MAIN_MENU, "Tools", name, label)
    if submenu is None:
        unreal.log_warning("[%s] 创建子菜单失败，跳过菜单注册" % tag)
        return False
    for entry_name, entry_label, tooltip, command in entries:
        submenu.add_menu_entry("NibsSection", _make_entry(entry_name, entry_label, tooltip, command))
    unreal.log("[%s] 已注册菜单：Tools > %s" % (tag, label))
    return True


def _register_menu():
    menubar = unreal.ToolMenus.get()
    main_menu = menubar.find_menu(MAIN_MENU)
    if main_menu is None:
        unreal.log_warning("[NibsMAT] 未找到主菜单 %s，跳过菜单注册" % MAIN_MENU)
        return

    _register_submenu(
        menubar, main_menu, PARENT_SUBMENU_NAME, PARENT_SUBMENU_LABEL, PARENT_ENTRIES, "NibsMP"
    )
    _register_submenu(
        menubar, main_menu, BATCH_SUBMENU_NAME, BATCH_SUBMENU_LABEL, BATCH_ENTRIES, "NibsMB"
    )
    menubar.refresh_all_widgets()


_register_menu()
