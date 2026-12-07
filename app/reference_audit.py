"""材料引用核对：基于批次留存的原始 JSON 识别“同名材料”歧义。

背景
----
旧批的材料表里可能有两种材料**同名但编号不同**（例如两条都叫“水泥”，
id 分别为 ``CEM-PO425`` / ``CEM-PC325``）。旧版宽容解析在按名称填写
用量时，用 ``{name: material}`` 字典取值，重名键只会保留最后一种材料，
于是按名称填的用量被**直接记到其中一种**，盘查员无法判断本意。

本模块只用批次入库时留存的 ``raw_json``（原文）重做一次引用核对，规则：

1. **用量数组**按材料表顺序逐位识别（位置一一对应，同名也不产生歧义）；
2. **精确编号优先**：引用字符串恰好等于某材料 ``id`` 时直接命中，
   即使该字符串同时是另一种材料的名称；
3. 其余兼容写法（精确名称、忽略大小写/首尾空格的归一化匹配、
   用量明细行的 ``material`` 字段）必须**唯一匹配**；
   命中 0 个为未声明引用，命中 ≥2 个即为歧义，返回全部候选编号。

作用域与缓存
~~~~~~~~~~~~
* 配方（recipe）级歧义只在该配方被勾选时阻断本次分析；取消勾选后
  同批其余配方照常核算。
* 参考配方（reference）约束整批共用因子，**任一条**引用有歧义，
  或旧批没有留存原文，整批停算。
* 核对结论按 ``batch_id`` 进程内缓存：同批反复勾选只复用结论，
  不再重读/重解析原文；批次不可变，缓存无需失效。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .schema import (
    _ID_KEYS,
    _QTY_KEYS,
    _TOP_MATERIALS,
    _TOP_RECIPES,
    _TOP_REFERENCES,
    _USAGE_KEYS,
    _as_id,
    _key_norm,
    _pick,
    extract_batch_obj,
    _parse_materials,
)

# 歧义 / 问题代码
CODE_DUPLICATE_NAME = "duplicate_name"          # 精确名称命中多种材料
CODE_NON_UNIQUE_COMPAT = "non_unique_compat"    # 归一化兼容写法命中多种
CODE_UNDECLARED = "undeclared_material"          # 兼容写法一个都没命中
CODE_USAGE_FORMAT = "usage_format_unrecognized"
CODE_USAGE_LENGTH = "usage_array_length_mismatch"
CODE_MISSING_RAW = "missing_raw_original"        # 旧批缺原文
CODE_RAW_UNPARSEABLE = "raw_unparseable"

AMBIGUITY_CODES = {CODE_DUPLICATE_NAME, CODE_NON_UNIQUE_COMPAT}
PROBLEM_CODES = AMBIGUITY_CODES | {
    CODE_UNDECLARED, CODE_USAGE_FORMAT, CODE_USAGE_LENGTH,
}

# 明细行里材料引用字段（在通用 _ID_KEYS 之外补充常见写法）
_DETAIL_REF_KEYS = _ID_KEYS + (
    "material", "material_id", "material_name", "material_code",
    "材料", "材料编号", "材料名称", "材料代码",
)


# ---------------------------------------------------------------------------
# 单个材料引用的解析
# ---------------------------------------------------------------------------


def _mat_brief(m: dict, index: int) -> dict[str, Any]:
    return {"index": index, "id": m["id"], "name": m["name"]}


def resolve_material_ref(ref: Any, materials: list[dict]) -> dict[str, Any]:
    """把一个材料引用解析到材料表。

    返回::

        {"status": "resolved|ambiguous|unresolved",
         "basis": "exact_id|exact_name|normalized|...",
         "matches": [material, ...],
         "assigned_index": int | None}

    ``assigned_index`` 复刻旧版宽容解析器在重名时的静默落点
    （名称字典后写覆盖，即候选中的最后一个），仅供前端标出
    “这条按名称填的用量当前被记到了哪一列”。
    """
    if ref is None:
        return {"status": "unresolved", "basis": "missing_ref",
                "matches": [], "assigned_index": None}
    key = str(ref)

    # ① 精确编号优先（不做 strip/大小写折叠，与解析器精确键一致）。
    exact_id = [(i, m) for i, m in enumerate(materials) if m["id"] == key]
    if len(exact_id) == 1:
        i, m = exact_id[0]
        return {"status": "resolved", "basis": "exact_id",
                "matches": [m], "assigned_index": i}
    if len(exact_id) > 1:  # 正常入库数据 id 唯一；防御性按歧义处理
        return {"status": "ambiguous", "basis": "exact_id",
                "matches": [m for _, m in exact_id],
                "assigned_index": exact_id[-1][0]}

    # ② 精确名称匹配。
    exact_name = [(i, m) for i, m in enumerate(materials) if m["name"] == key]
    if len(exact_name) == 1:
        i, m = exact_name[0]
        return {"status": "resolved", "basis": "exact_name",
                "matches": [m], "assigned_index": i}
    if len(exact_name) >= 2:
        return {"status": "ambiguous", "basis": "duplicate_name",
                "matches": [m for _, m in exact_name],
                "assigned_index": exact_name[-1][0]}

    # ③ 兼容写法：去首尾空格 + 忽略大小写后，在 id/name 上唯一匹配。
    nk = _key_norm(key)
    norm_hits: list[tuple[int, dict, str]] = []
    seen_ids: set[str] = set()
    for i, m in enumerate(materials):
        basis = ""
        if _key_norm(m["id"]) == nk:
            basis = "normalized_id"
        elif _key_norm(m["name"]) == nk:
            basis = "normalized_name"
        if basis and m["id"] not in seen_ids:
            seen_ids.add(m["id"])
            norm_hits.append((i, m, basis))
    if len(norm_hits) == 1:
        i, m, basis = norm_hits[0]
        return {"status": "resolved", "basis": basis,
                "matches": [m], "assigned_index": i}
    if len(norm_hits) >= 2:
        # 旧解析器的 by_norm_id / by_norm_name 字典同样后写覆盖。
        return {"status": "ambiguous", "basis": "non_unique_compat",
                "matches": [m for _, m, _ in norm_hits],
                "assigned_index": norm_hits[-1][0]}

    return {"status": "unresolved", "basis": "none",
            "matches": [], "assigned_index": None}


def _finding_from_resolution(*, code: str, reference: Any, location: str,
                             resolution: dict[str, Any],
                             materials: list[dict],
                             quantity: Any = None,
                             message: str = "") -> dict[str, Any]:
    candidate_indexes = [materials.index(m) for m in resolution["matches"]]
    candidates = [_mat_brief(m, i)
                  for i, m in zip(candidate_indexes, resolution["matches"])]
    if not message:
        ref_display = "" if reference is None else str(reference)
        if code == CODE_DUPLICATE_NAME:
            message = (
                f"材料引用「{ref_display}」按名称同时匹配 {len(candidates)} 种材料，"
                f"候选编号：{', '.join(c['id'] for c in candidates)}")
        elif code == CODE_NON_UNIQUE_COMPAT:
            message = (
                f"兼容写法引用「{ref_display}」在忽略大小写/空格后仍匹配 "
                f"{len(candidates)} 种材料，候选编号："
                f"{', '.join(c['id'] for c in candidates)}")
        elif code == CODE_UNDECLARED:
            message = f"材料引用「{ref_display}」未在材料表中声明"
        elif code == CODE_USAGE_LENGTH:
            message = message or "用量数组长度与材料种数不一致"
        elif code == CODE_USAGE_FORMAT:
            message = "用量格式无法识别（需为同序数组、材料映射或明细数组）"
        else:
            message = code
    return {
        "code": code,
        "message": message,
        "reference": None if reference is None else str(reference),
        "reference_raw": reference,
        "location": location,
        "basis": resolution.get("basis"),
        "candidate_indexes": candidate_indexes,
        "candidate_ids": [c["id"] for c in candidates],
        "candidates": candidates,
        "assigned_index": resolution.get("assigned_index"),
        "quantity": quantity if isinstance(quantity, (int, float, str)) and not isinstance(quantity, bool)
        else None,
    }


# ---------------------------------------------------------------------------
# 单个配方 / 参考配方的用量核对
# ---------------------------------------------------------------------------


def audit_usage(raw_usage: Any, materials: list[dict]) -> dict[str, Any]:
    """核对一条 ``usage`` 原始值，返回形式、状态与问题清单。"""
    findings: list[dict[str, Any]] = []
    resolved_refs = 0
    form = "unknown"

    scalar_list = (
        isinstance(raw_usage, list)
        and bool(raw_usage)
        and all(isinstance(x, (int, float, str)) and not isinstance(x, bool)
                for x in raw_usage)
    )
    dict_list = (
        isinstance(raw_usage, list)
        and bool(raw_usage)
        and all(isinstance(x, dict) for x in raw_usage)
    )

    # 形式 A：与材料表同序的数值数组 —— 按位置识别，优先于任何名称匹配。
    if scalar_list:
        form = "array"
        if len(raw_usage) != len(materials):
            findings.append({
                "code": CODE_USAGE_LENGTH,
                "message": (f"用量数组长度 {len(raw_usage)} 与材料种数 "
                            f"{len(materials)} 不一致（数组须按材料表顺序一一对应）"),
                "reference": f"<array len={len(raw_usage)}>",
                "reference_raw": raw_usage,
                "location": "usage",
                "basis": "array_position",
                "candidate_indexes": [], "candidate_ids": [], "candidates": [],
                "assigned_index": None, "quantity": None,
            })
        else:
            resolved_refs = len(materials)
        return {"usage_form": form, "status": "ok" if not findings else "invalid",
                "findings": findings, "resolved_ref_count": resolved_refs}

    # 形式 B：[{"material": id/名称, "quantity": x}, ...] 明细数组。
    if dict_list:
        form = "detail_rows"
        for row_idx, row in enumerate(raw_usage):
            ref = _pick(row, _DETAIL_REF_KEYS, default=None)
            qv = _pick(row, _QTY_KEYS, default=None)
            location = f"usage[{row_idx}].material"
            if ref is None:
                findings.append({
                    "code": CODE_USAGE_FORMAT,
                    "message": f"用量明细第 {row_idx + 1} 行缺少材料引用：{row!r}",
                    "reference": None, "reference_raw": row, "location": location,
                    "basis": None, "candidate_indexes": [], "candidate_ids": [],
                    "candidates": [], "assigned_index": None, "quantity": None,
                })
                continue
            res = resolve_material_ref(ref, materials)
            if res["status"] == "resolved":
                resolved_refs += 1
            elif res["status"] == "ambiguous":
                code = (CODE_DUPLICATE_NAME if res["basis"] == "duplicate_name"
                        else CODE_NON_UNIQUE_COMPAT)
                findings.append(_finding_from_resolution(
                    code=code, reference=ref, location=location, resolution=res,
                    materials=materials, quantity=qv))
            else:
                findings.append(_finding_from_resolution(
                    code=CODE_UNDECLARED, reference=ref, location=location,
                    resolution=res, materials=materials, quantity=qv))
        return _holder_result(form, findings, resolved_refs)

    # 形式 C：{材料 id/名称: 用量} 映射。
    if isinstance(raw_usage, dict):
        form = "mapping"
        if not raw_usage:
            findings.append({
                "code": CODE_USAGE_FORMAT, "message": "用量映射为空对象",
                "reference": "<empty object>", "reference_raw": raw_usage,
                "location": "usage", "basis": None,
                "candidate_indexes": [], "candidate_ids": [], "candidates": [],
                "assigned_index": None, "quantity": None,
            })
            return _holder_result(form, findings, resolved_refs)
        for key, val in raw_usage.items():
            res = resolve_material_ref(key, materials)
            location = f"usage[{key!r}]"
            if res["status"] == "resolved":
                resolved_refs += 1
            elif res["status"] == "ambiguous":
                code = (CODE_DUPLICATE_NAME if res["basis"] == "duplicate_name"
                        else CODE_NON_UNIQUE_COMPAT)
                findings.append(_finding_from_resolution(
                    code=code, reference=key, location=location, resolution=res,
                    materials=materials, quantity=val))
            else:
                findings.append(_finding_from_resolution(
                    code=CODE_UNDECLARED, reference=key, location=location,
                    resolution=res, materials=materials, quantity=val))
        return _holder_result(form, findings, resolved_refs)

    findings.append({
        "code": CODE_USAGE_FORMAT,
        "message": ("用量格式无法识别：需为与材料同序的数值数组、"
                    "{材料 id/名称: 用量} 映射或用量明细数组"),
        "reference": None, "reference_raw": raw_usage,
        "location": "usage", "basis": None,
        "candidate_indexes": [], "candidate_ids": [], "candidates": [],
        "assigned_index": None, "quantity": None,
    })
    return _holder_result(form, findings, resolved_refs)


def _holder_result(form: str, findings: list[dict], resolved_refs: int) -> dict[str, Any]:
    if not findings:
        status = "ok"
    elif any(f["code"] in AMBIGUITY_CODES for f in findings):
        status = "ambiguous"
    else:
        status = "invalid"
    return {"usage_form": form, "status": status,
            "findings": findings, "resolved_ref_count": resolved_refs}


def _audit_holder_list(raw_list: Any, materials: list[dict], kind: str) -> list[dict]:
    """核对配方/参考配方数组中的每一套。kind: 'recipe' | 'reference'。"""
    label = "合格配方" if kind == "recipe" else "参考配方"
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        return [{
            "index": -1, "id": None, "name": label,
            "usage_form": "unknown", "status": "invalid",
            "findings": [{
                "code": CODE_USAGE_FORMAT,
                "message": f"{label}列表必须是数组，实际为 {type(raw_list).__name__}",
                "reference": None, "reference_raw": raw_list, "location": "list",
                "basis": None, "candidate_indexes": [], "candidate_ids": [],
                "candidates": [], "assigned_index": None, "quantity": None,
            }],
            "resolved_ref_count": 0,
        }]

    holders: list[dict] = []
    for idx, item in enumerate(raw_list):
        ctx = f"{label}第 {idx + 1} 套"
        if not isinstance(item, dict):
            holders.append({
                "index": idx, "id": None, "name": ctx,
                "usage_form": "unknown", "status": "invalid",
                "findings": [{
                    "code": CODE_USAGE_FORMAT,
                    "message": f"{ctx}必须是对象，实际为 {type(item).__name__}",
                    "reference": None, "reference_raw": item, "location": "item",
                    "basis": None, "candidate_indexes": [], "candidate_ids": [],
                    "candidates": [], "assigned_index": None, "quantity": None,
                }],
                "resolved_ref_count": 0,
            })
            continue
        rid = _as_id(_pick(item, _ID_KEYS), f"{'r' if kind == 'recipe' else 'ref'}{idx}")
        rname = _as_id(_pick(item, ("name", "recipe_name", "ref_name", "label",
                                     "title", "名称", "材料名称", "配方名称",
                                     "参考配方名称", "品名")), rid)
        usage_raw = _pick(item, _USAGE_KEYS, default=None)
        if usage_raw is None:
            audit_usage_result = _holder_result(
                "missing",
                [{
                    "code": CODE_USAGE_FORMAT,
                    "message": f"{ctx}（{rname}）缺少每立方米用料（usage / 用量）",
                    "reference": None, "reference_raw": None,
                    "location": "usage", "basis": None,
                    "candidate_indexes": [], "candidate_ids": [],
                    "candidates": [], "assigned_index": None, "quantity": None,
                }], 0)
        else:
            audit_usage_result = audit_usage(usage_raw, materials)
        holders.append({
            "index": idx, "id": rid, "name": rname,
            **audit_usage_result,
        })
    return holders


# ---------------------------------------------------------------------------
# 整批核对
# ---------------------------------------------------------------------------


def build_audit_from_obj(obj: dict) -> dict[str, Any]:
    """对已解析的原始批次 JSON 对象做完整引用核对（不做区间校验）。"""
    obj = extract_batch_obj(obj)
    materials_raw = _pick(obj, _TOP_MATERIALS, default=None)
    # 复用正式解析器得到与归一化载荷一致的材料表（id/name/顺序）。
    materials = _parse_materials(materials_raw if materials_raw is not None else [], [])

    mat_table = [_mat_brief(m, i) for i, m in enumerate(materials)]

    name_groups: dict[str, list[int]] = {}
    for i, m in enumerate(materials):
        name_groups.setdefault(m["name"], []).append(i)
    duplicate_groups = [
        {
            "name": name,
            "material_indexes": idxs,
            "candidate_ids": [materials[i]["id"] for i in idxs],
            "candidates": [_mat_brief(materials[i], i) for i in idxs],
        }
        for name, idxs in name_groups.items() if len(idxs) >= 2
    ]

    recipes_raw = _pick(obj, _TOP_RECIPES, default=None)
    references_raw = _pick(obj, _TOP_REFERENCES, default=[])
    recipes = _audit_holder_list(recipes_raw, materials, "recipe")
    references = _audit_holder_list(
        references_raw if references_raw is not None else [], materials, "reference")

    recipe_amb = [h["index"] for h in recipes if h["status"] == "ambiguous" and h["index"] >= 0]
    recipe_prob = [h["index"] for h in recipes if h["status"] != "ok" and h["index"] >= 0]
    ref_amb = [h["index"] for h in references if h["status"] == "ambiguous" and h["index"] >= 0]
    ref_prob = [h["index"] for h in references if h["status"] != "ok" and h["index"] >= 0]

    return {
        "schema": "material-reference-audit/v1",
        "raw_available": True,
        "materials": mat_table,
        "duplicate_name_groups": duplicate_groups,
        "recipes": recipes,
        "references": references,
        "recipe_ambiguity_indexes": sorted(recipe_amb),
        "recipe_problem_indexes": sorted(recipe_prob),
        "reference_ambiguity_indexes": sorted(ref_amb),
        "reference_problem_indexes": sorted(ref_prob),
        "parse_error": None,
    }


def audit_raw_text(raw_text: str) -> dict[str, Any]:
    """核对留存的原始 JSON 文本；JSON 本身损坏时返回停算结论而非抛异常。"""
    try:
        obj = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return {
            "schema": "material-reference-audit/v1",
            "raw_available": True,
            "raw_sha256": hashlib.sha256(raw_text.encode("utf-8", "replace")).hexdigest()[:16],
            "materials": [], "duplicate_name_groups": [],
            "recipes": [], "references": [],
            "recipe_ambiguity_indexes": [], "recipe_problem_indexes": [],
            "reference_ambiguity_indexes": [], "reference_problem_indexes": [],
            "parse_error": f"原始 JSON 无法解析：第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}",
        }
    if not isinstance(obj, dict):
        return {
            "schema": "material-reference-audit/v1",
            "raw_available": True,
            "raw_sha256": hashlib.sha256(raw_text.encode("utf-8", "replace")).hexdigest()[:16],
            "materials": [], "duplicate_name_groups": [],
            "recipes": [], "references": [],
            "recipe_ambiguity_indexes": [], "recipe_problem_indexes": [],
            "reference_ambiguity_indexes": [], "reference_problem_indexes": [],
            "parse_error": "原始 JSON 顶层不是对象",
        }
    audit = build_audit_from_obj(obj)
    audit["raw_sha256"] = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]
    return audit


def missing_raw_audit(batch: dict[str, Any] | None = None) -> dict[str, Any]:
    """旧批没有留存原文时的核对结论：整批停算。"""
    return {
        "schema": "material-reference-audit/v1",
        "raw_available": False,
        "raw_sha256": None,
        "materials": [], "duplicate_name_groups": [],
        "recipes": [], "references": [],
        "recipe_ambiguity_indexes": [], "recipe_problem_indexes": [],
        "reference_ambiguity_indexes": [], "reference_problem_indexes": [],
        "parse_error": None,
    }


def finalize_batch_audit(audit: dict[str, Any], batch: dict[str, Any] | None = None) -> dict[str, Any]:
    """补上批次标识与整批停算原因（参考歧义 / 缺原文 / 原文损坏）。"""
    if batch is not None:
        audit["batch_id"] = batch.get("batch_id")
        audit["batch_no"] = batch.get("batch_no")

    reasons: list[dict[str, Any]] = []
    if not audit.get("raw_available"):
        reasons.append({
            "code": CODE_MISSING_RAW,
            "message": "该旧批未留存原始 JSON，无法用原文核对材料引用；"
                       "按规则整批停算，不输出差额与复算 JSON。",
            "holder_indexes": [],
        })
    elif audit.get("parse_error"):
        reasons.append({
            "code": CODE_RAW_UNPARSEABLE,
            "message": audit["parse_error"] + "；无法核对材料引用，整批停算。",
            "holder_indexes": [],
        })

    amb_refs = [h for h in audit.get("references", [])
                if h.get("status") == "ambiguous" and h.get("index", -1) >= 0]
    if amb_refs:
        names = "、".join(f"#{h['index'] + 1} {h['name']}({h['id']})" for h in amb_refs)
        reasons.append({
            "code": "ambiguous_reference",
            "message": (f"参考配方 {names} 存在同名/多匹配材料引用；参考配方约束整批共用的"
                        "因子，任一条有歧义即整批停算。请改用材料编号或按材料表顺序的数组"
                        "重新上报修正后的 JSON。"),
            "holder_indexes": [h["index"] for h in amb_refs],
        })
    else:
        bad_refs = [h for h in audit.get("references", [])
                    if h.get("status") != "ok" and h.get("index", -1) >= 0]
        if bad_refs:
            names = "、".join(f"#{h['index'] + 1} {h['name']}({h['id']})" for h in bad_refs)
            reasons.append({
                "code": CODE_UNDECLARED,
                "message": (f"参考配方 {names} 的材料引用无法唯一核对；参考配方约束整批共用"
                            "因子，整批停算。"),
                "holder_indexes": [h["index"] for h in bad_refs],
            })

    audit["halted"] = bool(reasons)
    audit["halt_reasons"] = reasons
    return audit


# ---------------------------------------------------------------------------
# 按批次缓存（同批反复勾选不重读原文）
# ---------------------------------------------------------------------------

_AUDIT_CACHE: dict[str, dict[str, Any]] = {}


def clear_audit_cache() -> None:
    _AUDIT_CACHE.clear()


def get_batch_audit(batch: dict[str, Any], *, use_cache: bool = True) -> dict[str, Any]:
    """返回某批次的核对结论；批次字典需含 ``batch_id`` 与可选 ``raw_json``。"""
    bid = str(batch.get("batch_id") or "")
    if use_cache and bid and bid in _AUDIT_CACHE:
        return _AUDIT_CACHE[bid]
    raw = batch.get("raw_json")
    if isinstance(raw, str) and raw.strip():
        audit = audit_raw_text(raw)
    else:
        audit = missing_raw_audit(batch)
    audit = finalize_batch_audit(audit, batch)
    if use_cache and bid:
        _AUDIT_CACHE[bid] = audit
    return audit


# ---------------------------------------------------------------------------
# 面向上传退回 / 界面文案的辅助
# ---------------------------------------------------------------------------


def upload_ambiguity_details(audit: dict[str, Any]) -> list[str]:
    """把整批核对中的全部问题（配方 + 参考）展开为可读明细行。"""
    lines: list[str] = []
    for kind, holders, label in (
        ("recipe", audit.get("recipes", []), "合格配方"),
        ("reference", audit.get("references", []), "参考配方"),
    ):
        for h in holders:
            if h.get("status") == "ok":
                continue
            target = f"{label} 第 {h['index'] + 1} 套" if h.get("index", -1) >= 0 else label
            who = f"{target} {h.get('name') or ''}（编号 {h.get('id') or '—'}）"
            for f in h.get("findings", []):
                lines.append(f"{who}｜原引用 {f.get('reference')!r}｜{f.get('message')}")
    return lines


def selection_ambiguity(audit: dict[str, Any], selected_idx: list[int]) -> list[dict[str, Any]]:
    """返回当前勾选中仍有歧义/问题的配方核对条目（保持勾选顺序）。"""
    by_index = {h["index"]: h for h in audit.get("recipes", []) if h.get("index", -1) >= 0}
    out = []
    for i in selected_idx:
        h = by_index.get(int(i))
        if h is not None and h.get("status") != "ok":
            out.append(h)
    return out
