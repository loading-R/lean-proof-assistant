#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""功能模式（mode）定义（v0.9：三个功能 + 中英文标签）。

对应 PROTOCOL.md §15.1 / §15.4 / §20.3：
- 产品是“Lean 证明助手”，v0.3 起保留两个功能，v0.8 新增第三个
  「定理名称查询」（mathlib_lookup）；
- 每个模式对应 `prompts/<mode_id>.md` 一个独立提示词文件（顶层文件，
  不再是 `prompts/modes/` 目录）；
- 不再有 `coach_level` / `coach_policy`（三档提示强度）概念，本模块也不提供
  任何教练等级相关函数；
- 每个模式的运行时行为（是否强制 Lean 编译校验、允许的编译尝试次数、
  单洞机械证明行数上限）由 modes 常量集中给出，agent.py 按此执行。

v0.9（协议 §21.3）：每个模式新增英文标签 `label_en`（Fill Mechanical Steps /
Explain Lean Error / Look Up Theorems）；`mode_label(mode, language="zh-CN")`
默认仍返回中文标签（旧调用/测试不变），language=en 时返回英文标签；
`mode_catalog` 保留原有字段并附加 `label_en`。

本模块只依赖标准库与 i18n（纯标准库），兼容 Python 3.9+。
"""

import i18n

# 默认模式（PROTOCOL §15.5：mode 缺省/未知时回退 fill_mechanical）
DEFAULT_MODE = "fill_mechanical"

# 三个功能的 mode id（顺序固定，供 UI / 测试遍历；v0.8 新增 MATHLIB_LOOKUP）
FILL_MECHANICAL = "fill_mechanical"
EXPLAIN_ERROR = "explain_error"
MATHLIB_LOOKUP = "mathlib_lookup"
MODE_ORDER = [FILL_MECHANICAL, EXPLAIN_ERROR, MATHLIB_LOOKUP]

# 模式定义，key 与 `prompts/<id>.md` 文件名一一对应
MODES = {
    FILL_MECHANICAL: {
        "label": "补充机械步骤",
        "label_en": "Fill Mechanical Steps",
        "purpose": "只补全用户文件里的机械性 sorry；非机械洞保留 sorry + TODO",
        # 该模式必须在固定次数的编译尝试内通过（后端强制执行）
        "require_compile": True,
        # 首轮生成 + 至多 2 轮按真实 Lean 报错修复 = 3 次尝试（PROTOCOL §15.2）
        "max_attempts": 3,
        # 单个洞新增/替换的证明行数上限（超过即判定“非机械”，回退该声明）
        "max_hole_lines": 10,
        # 是否优先输出完整修改后的文件（便于「应用修改」按最小 diff 写回）
        "prefer_full_file": True,
    },
    EXPLAIN_ERROR: {
        "label": "解释 Lean 报错",
        "label_en": "Explain Lean Error",
        "purpose": "解释 Lean 报错的根因并给出修改建议；仍需证明处用 have ... := by sorry",
        # 解释报错不要求通过编译，后端不自动跑 Lean 校验（PROTOCOL §15.3）
        "require_compile": False,
        "max_attempts": 1,
        "max_hole_lines": None,
        "prefer_full_file": False,
    },
    MATHLIB_LOOKUP: {
        "label": "定理名称查询",
        "label_en": "Look Up Theorems",
        "purpose": "用自然语言描述数学事实或需求，查证并给出匹配的 Mathlib 定理名、真实类型、模块与适用场景；只基于查证结果回答",
        # v0.8（协议 §20.3）：定理名称查询不要求编译、不自动跑 Lean 校验
        "require_compile": False,
        "max_attempts": 1,
        "max_hole_lines": None,
        "prefer_full_file": False,
    },
}


def normalize_mode(mode_id):
    """规范化模式 id：未知或为空时回退到默认模式 fill_mechanical。

    协议 §15.5 / §20.3：mode 只接受三个新 id，其他值（含 v0.2 的 6 个旧 id）一律回退。
    """
    mode = str(mode_id or "").strip()
    if mode in MODES:
        return mode
    return DEFAULT_MODE


def get_mode(mode_id):
    """取模式定义的副本；未知模式回退到默认模式。"""
    mode = normalize_mode(mode_id)
    info = dict(MODES[mode])
    info["id"] = mode
    return info


def mode_label(mode_id, language="zh-CN"):
    """取模式的界面标签。

    v0.9（协议 §21.3）：`language` 缺省为 zh-CN（返回中文标签，兼容旧调用）；
    language=en（含 en-US / english 等别名）时返回英文标签。
    """
    info = MODES[normalize_mode(mode_id)]
    if i18n.is_english(language):
        return info.get("label_en") or info["label"]
    return info["label"]


def mode_requires_compile(mode_id):
    """该模式是否要求 Lean 编译通过（仅 fill_mechanical=True）。"""
    return bool(MODES[normalize_mode(mode_id)]["require_compile"])


def mode_max_attempts(mode_id):
    """该模式允许的生成/编译尝试次数（fill_mechanical=3；其余=1）。"""
    return int(MODES[normalize_mode(mode_id)]["max_attempts"])


def mode_max_hole_lines(mode_id):
    """该模式单个洞允许的证明行数上限（explain_error / mathlib_lookup 返回 None）。"""
    value = MODES[normalize_mode(mode_id)]["max_hole_lines"]
    return None if value is None else int(value)


def mode_prefers_full_file(mode_id):
    """该模式是否优先输出完整修改后的文件。"""
    return bool(MODES[normalize_mode(mode_id)]["prefer_full_file"])


def mode_prompt_filename(mode_id):
    """模式的提示词文件名（顶层文件，如 fill_mechanical.md）。"""
    return normalize_mode(mode_id) + ".md"


def mode_catalog(language="zh-CN"):
    """返回模式列表（顺序固定），供 UI / 调试 / --check 使用。

    v0.9：`language` 缺省 zh-CN（`label` 中文，兼容旧调用）；language=en 时
    `label` 为英文标签；`label_en` 始终是英文标签、其余字段不变。
    """
    lang = i18n.normalize_language(language)
    return [
        {
            "id": mode_id,
            "label": mode_label(mode_id, language=lang),
            "label_en": MODES[mode_id].get("label_en", MODES[mode_id]["label"]),
            "purpose": MODES[mode_id]["purpose"],
            "require_compile": MODES[mode_id]["require_compile"],
            "max_attempts": MODES[mode_id]["max_attempts"],
            "max_hole_lines": MODES[mode_id]["max_hole_lines"],
        }
        for mode_id in MODE_ORDER
    ]
