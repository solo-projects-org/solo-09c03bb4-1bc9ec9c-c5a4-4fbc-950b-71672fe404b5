"""业务编排：上传换批、样例种子、查询分析。

路由层只做 HTTP 编解码，所有规则集中在这里，便于自测脚本直接调用。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import db
from .optimizer import ContradictionError, analyze_selection, assert_feasible
from .reference_audit import (
    get_batch_audit,
    upload_ambiguity_details,
    selection_ambiguity,
)
from .schema import SchemaError, parse_json_bytes

ROOT_DIR = Path(__file__).resolve().parent.parent
LEGACY_AMBIG_BATCH_NO = "LEGACY-AMB-0001"
LEGACY_NO_RAW_BATCH_NO = "LEGACY-NORAW-0001"
LEGACY_AMBIG_FIXTURE = ROOT_DIR / "sample" / "legacy_ambiguous.json"
LEGACY_NO_RAW_FIXTURE = ROOT_DIR / "sample" / "legacy_missing_raw.json"


class UploadError(Exception):
    def __init__(self, code: str, message: str, details: list[str] | None = None,
                 http_status: int = 422, audit: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or []
        self.http_status = http_status
        self.audit = audit


def sample_path() -> Path:
    return db.SAMPLE_PATH


def load_sample_bytes() -> bytes:
    return sample_path().read_bytes()


def ingest_raw(raw: bytes | str, *, source: str = "upload",
                filename: str | None = None,
                db_path: Path | str | None = None,
                fixed_batch_no: str | None = None) -> dict[str, Any]:
    """完整走一遍“解析 → 矛盾判定 → 事务保存并切换生效批次”。

    任何失败都不会切换生效批次：
      * SchemaError / ContradictionError → 422（数据本身问题）；
      * sqlite 保存异常 → 500（保存失败，事务已回滚，原批次保留）。
    """
    try:
        data = parse_json_bytes(raw)
    except SchemaError as exc:
        db.record_attempt(ok=False, source=source, code="schema",
                         reason=f"{exc.message}; {' | '.join(exc.details)}",
                         db_path=db_path)
        raise UploadError("invalid_data", exc.message, exc.details, 422) from exc

    raw_text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw

    # 材料引用核对（基于原文）：新报只要存在同名/多匹配引用就退回，
    # 不进入矛盾判定与换批事务，当前生效批次原封不动。
    from .reference_audit import audit_raw_text
    audit = audit_raw_text(raw_text)
    if audit.get("parse_error"):
        db.record_attempt(ok=False, source=source, code="invalid_data",
                         reason=audit["parse_error"], db_path=db_path)
        raise UploadError("invalid_data", audit["parse_error"], [], 422)
    if audit["recipe_problem_indexes"] or audit["reference_problem_indexes"]:
        details = upload_ambiguity_details(audit)
        msg = ("新报的材料引用存在同名/多匹配歧义（或无法唯一核对），已退回；"
               "请对重名材料改用精确编号（id），或使用与材料表同序的用量数组后重新上报。"
               "当前生效批次保持不变。")
        db.record_attempt(ok=False, source=source, code="ambiguous_references",
                         reason=" | ".join(details)[:2000], db_path=db_path)
        raise UploadError("ambiguous_references", msg, details, 422, audit=audit)

    try:
        assert_feasible(data)
    except ContradictionError as exc:
        db.record_attempt(ok=False, source=source, code="contradiction",
                         reason=str(exc), db_path=db_path)
        raise UploadError("contradiction", str(exc), [], 422) from exc

    try:
        summary = db.save_new_batch(
            data, raw_text=raw_text, source=source,
            batch_no=fixed_batch_no, db_path=db_path)
    except Exception as exc:  # 保存失败：事务回滚，原生效批次不动
        db.record_attempt(ok=False, source=source, code="save_failed",
                         reason=f"{type(exc).__name__}: {exc}", db_path=db_path)
        raise UploadError("save_failed",
                          f"批次保存失败，已沿用原生效批次：{type(exc).__name__}: {exc}",
                          [], 500) from exc

    db.record_attempt(ok=True, source=source, code="ok",
                     reason=filename or "", batch_id=summary["batch_id"],
                     db_path=db_path)
    return summary


def bootstrap_seed(*, db_path: Path | str | None = None,
                   force: bool = False) -> dict[str, Any] | None:
    """首次启动时把内置样例作为唯一生效批次入库（幂等）。

    若已有生效批次则什么都不做；``force=True`` 时再入库一个样例批次并切换。
    """
    db.init_schema(db_path)
    active = db.get_active_batch(db_path)
    if active is not None and not force:
        return active
    raw = load_sample_bytes()
    # 种子使用固定批号，便于文档/演示识别；重复引导时靠 active 存在性避免重复。
    return ingest_raw(raw, source="seed", filename="sample/sample.json",
                      db_path=db_path, fixed_batch_no="SAMPLE-0001")


def _load_fixture_bytes(path: Path) -> bytes:
    return path.read_bytes()


def ensure_demo_batches(*, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """把两个“旧批核对”演示批次归档入库（幂等，**不切换**生效指针）。

    * ``LEGACY-AMB-0001``：两种材料同名，部分配方按名称引用 → 引用歧义；
      原文随批留存，可在网页上取消勾选歧义配方后恢复核算。
    * ``LEGACY-NORAW-0001``：模拟更早的旧批，``raw_json`` 为空 → 整批停算。
    """
    db.init_schema(db_path)
    ensured: list[dict[str, Any]] = []

    amb_existing = db.get_batch_by_no(LEGACY_AMBIG_BATCH_NO, db_path)
    if amb_existing is None:
        raw = _load_fixture_bytes(LEGACY_AMBIG_FIXTURE)
        # 注意：这里故意走“宽容解析 + 直接归档”，模拟旧批入库时的状态
        # （重名名称引用被旧解析器静默记到后一种材料），但原文完整留存。
        data = parse_json_bytes(raw)
        summary = db.save_new_batch(
            data, raw_text=raw.decode("utf-8"), source="legacy_demo",
            batch_no=LEGACY_AMBIG_BATCH_NO, db_path=db_path, activate=False)
        ensured.append(summary)

    noraw_existing = db.get_batch_by_no(LEGACY_NO_RAW_BATCH_NO, db_path)
    if noraw_existing is None:
        raw = _load_fixture_bytes(LEGACY_NO_RAW_FIXTURE)
        data = parse_json_bytes(raw)
        summary = db.save_new_batch(
            data, raw_text=None, source="legacy_missing_raw",
            batch_no=LEGACY_NO_RAW_BATCH_NO, db_path=db_path, activate=False)
        ensured.append(summary)
    return ensured


def load_legacy_ambiguous_demo(*, db_path: Path | str | None = None) -> dict[str, Any]:
    """载入并生效“同名材料歧义”旧批演示（已存在则只切换生效指针）。"""
    ensure_demo_batches(db_path=db_path)
    batch = db.get_batch_by_no(LEGACY_AMBIG_BATCH_NO, db_path)
    if batch is None:  # 理论不可达
        raise UploadError("demo_unavailable", "旧批歧义演示数据缺失。", [], 500)
    db.activate_batch(batch["batch_id"], db_path)
    return db.get_active_batch(db_path)  # 含 raw_json，供路由附核对结论


def load_legacy_missing_raw_demo(*, db_path: Path | str | None = None) -> dict[str, Any]:
    """载入并生效“旧批缺原文”演示批次（整批停算）。"""
    ensure_demo_batches(db_path=db_path)
    batch = db.get_batch_by_no(LEGACY_NO_RAW_BATCH_NO, db_path)
    if batch is None:
        raise UploadError("demo_unavailable", "缺原文旧批演示数据缺失。", [], 500)
    db.activate_batch(batch["batch_id"], db_path)
    return db.get_active_batch(db_path)


def get_active_or_raise(db_path: Path | str | None = None) -> dict[str, Any]:
    active = db.get_active_batch(db_path)
    if active is None:
        raise UploadError("no_active_batch",
                          "数据库中还没有生效批次，请先上传 JSON 或载入内置样例。",
                          [], 503)
    return active


def resolve_selection(data: dict, selected: Any) -> list[int]:
    """把请求中的 selected（序号或配方 id 混合）归一化为去重升序的下标列表。"""
    if not isinstance(selected, list) or not selected:
        raise UploadError("bad_selection",
                          "请至少勾选 1 套配方（selected 为非空数组）。", [], 400)
    n = len(data["recipes"])
    ids = [r["id"] for r in data["recipes"]]
    id_to_idx = {rid: i for i, rid in enumerate(ids)}
    out: list[int] = []
    seen: set[int] = set()
    for item in selected:
        idx: int | None = None
        if isinstance(item, bool):
            raise UploadError("bad_selection", "勾选序号不能是布尔值。", [], 400)
        if isinstance(item, int):
            idx = item
        elif isinstance(item, str) and item.strip().lstrip("-").isdigit():
            idx = int(item.strip())
        elif isinstance(item, str):
            idx = id_to_idx.get(item)
            if idx is None:
                raise UploadError("bad_selection", f"勾选了不存在的配方编号：{item!r}",
                                  [], 400)
        else:
            raise UploadError("bad_selection",
                              f"勾选标识无法识别：{item!r}", [], 400)
        if idx is None or not (0 <= idx < n):
            raise UploadError("bad_selection",
                              f"配方序号 {item!r} 超出范围 0..{n - 1}。", [], 400)
        if idx not in seen:
            seen.add(idx)
            out.append(idx)
    return sorted(out)


def _batch_meta(active: dict[str, Any], data: dict[str, Any],
                sel: list[int]) -> dict[str, Any]:
    selected_recipes = [
        {"index": i, "id": data["recipes"][i]["id"], "name": data["recipes"][i]["name"]}
        for i in sel
    ]
    return {
        "batch_id": active["batch_id"],
        "batch_no": active["batch_no"],
        "batch_name": active["name"],
        "created_at": active["created_at"],
        "counts": {
            "materials": active["n_materials"],
            "recipes": active["n_recipes"],
            "references": active["n_references"],
        },
        "selected_recipes": selected_recipes,
    }


def run_analysis(selected: Any, *, db_path: Path | str | None = None) -> dict[str, Any]:
    """对当前生效批次执行分析。

    引用核对分两级阻断：

    * **整批停算**：旧批缺原文、原文损坏，或任意参考配方引用有歧义/
      无法唯一核对（参考约束整批共用因子）→ 返回 ``status=batch_halted``，
      不含任何 ``results``/差额/复算 JSON；
    * **勾选级阻断**：当前勾选中仍含歧义配方 → 返回
      ``status=selection_ambiguous`` 与歧义清单（配方、原引用、候选编号），
      同样不给差额与复算 JSON；取消勾选后再次调用即恢复正常求解。

    核对结论按 batch_id 缓存，同批反复勾选不会重读原文。
    """
    active = get_active_or_raise(db_path)
    data = active["data"]
    sel = resolve_selection(data, selected)
    audit = get_batch_audit(active)
    meta = _batch_meta(active, data, sel)

    # 第一级：参考配方 / 原文缺失 → 整批停算，与勾选内容无关。
    if audit.get("halted"):
        reason = audit["halt_reasons"][0]
        bad_refs = [h for h in audit.get("references", []) if h.get("status") != "ok"]
        return {
            **meta,
            "status": "batch_halted",
            "blocked": True,
            "block": {
                "code": reason.get("code", "batch_halted"),
                "message": reason.get("message", "该批次因材料引用核对未通过而整批停算。"),
                "halt_reasons": audit["halt_reasons"],
                "reference_holders": bad_refs,
            },
            "audit": audit,
        }

    # 第二级：当前勾选中的歧义配方 → 本次不给差额与复算 JSON。
    bad_selected = selection_ambiguity(audit, sel)
    if bad_selected:
        indexes = [h["index"] for h in bad_selected]
        return {
            **meta,
            "status": "selection_ambiguous",
            "blocked": True,
            "block": {
                "code": "ambiguous_material_reference",
                "message": (
                    f"当前勾选中仍有 {len(bad_selected)} 套配方存在材料同名/多匹配引用歧义，"
                    "本次不提供差额与复算 JSON。请取消勾选下列歧义配方，"
                    "即可继续比较同批其余配方。"),
                "recipe_indexes": indexes,
                "recipes": bad_selected,
            },
            "audit": audit,
        }

    analysis = analyze_selection(data, sel)
    return {
        **meta,
        "status": "ok",
        "audit": audit,
        **analysis,
    }
