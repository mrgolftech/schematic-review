"""设计方案提案校验（design.md §7「proposal validation」）。

校验 ``hardbuddy/design-proposal@1`` 的四类问题：

1. **结构**：按 schema 校验（``schemas/hardbuddy.design-proposal.1.schema.json``）；
2. **引用可达**：每条 ``evidence_ref`` 必须能在 ``evidence`` 里解析到，且登记的证据
   文件存在、页码在范围内。**关键词命中只算定位，不算语义支持**——
   ``strength="keyword_hit"`` 的证据永远不能把声明抬到 VERIFIED；
3. **状态纪律**：``VERIFIED`` 必须同时具备「手册页码级证据」与「计算记录」，
   否则**降级为 PROPOSED** 并报诊断。Agent 自评不授予 VERIFIED
   （``architecture.md`` §5、``skillverify.md`` §4 硬门槛）；
4. **投产宣称**：``unresolved`` 或 ``assumptions`` 非空、或存在 BLOCKED 计算时，
   不得宣称 ``ready_for_production=true``；此时强制改为 false 并报诊断。

本模块只读文件、不写文件、不联网。PDF 后端不可用时，页码只能做"范围检查"，
不能做"该页确实写着这句话"的检查——这一点必须在诊断里如实写出，不能当作已验证。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

#: 近似页数计数（后端不可用时的兜底；对象流 PDF 可能数不准，诊断里标"近似"）。
_PAGE_OBJECT = re.compile(rb"/Type\s*/Page[^s]")

PROPOSAL_SCHEMA = "hardbuddy/design-proposal@1"
CALC_SCHEMA = "hardbuddy/calculation@1"

#: 声明状态（architecture.md §5）。检查结果另用 PASS/FAIL/BLOCKED/NOT_RUN，两者不混用。
STATUSES = ("PROPOSED", "VERIFIED", "REJECTED")

#: 能支撑 VERIFIED 的证据强度。``keyword_hit`` 只证明"这个词出现在这里"，
#: ``heuristic`` 是推断，两者都不足以支撑工程结论。
VERIFYING_STRENGTHS = frozenset({"datasheet", "structural"})

#: 诊断码（稳定，测试按它断言）。
DIAG_SCHEMA = "PROPOSAL_SCHEMA_INVALID"
DIAG_EVIDENCE_UNRESOLVED = "EVIDENCE_REF_UNRESOLVED"
DIAG_EVIDENCE_FILE_MISSING = "EVIDENCE_FILE_MISSING"
DIAG_EVIDENCE_PAGE_OUT_OF_RANGE = "EVIDENCE_PAGE_OUT_OF_RANGE"
DIAG_EVIDENCE_PAGE_UNVERIFIED = "EVIDENCE_PAGE_CONTENT_UNVERIFIED"
DIAG_KEYWORD_ONLY = "EVIDENCE_KEYWORD_ONLY"
DIAG_VERIFIED_DOWNGRADED = "VERIFIED_DOWNGRADED"
DIAG_VERIFIED_NO_CALC = "VERIFIED_WITHOUT_CALCULATION"
DIAG_VERIFIED_NO_DATASHEET = "VERIFIED_WITHOUT_DATASHEET_PAGE"
DIAG_READINESS_OVERRIDDEN = "READINESS_CLAIM_OVERRIDDEN"
DIAG_CALC_BLOCKED = "CALCULATION_BLOCKED"
DIAG_REQ_DRAFT = "REQUIREMENT_NOT_ACCEPTED"
DIAG_OPTION_NOT_SELECTED = "RECOMMENDATION_OPTION_MISSING"
DIAG_FILE_NOT_FOUND = "PROPOSAL_FILE_NOT_FOUND"
DIAG_JSON_INVALID = "PROPOSAL_JSON_INVALID"

#: 中文/英文里表达"可直接投产"的措辞。检查的是**宣称**，不是建议。
PRODUCTION_CLAIMS = (
    "可直接投产",
    "可以直接投产",
    "可直接量产",
    "可以直接量产",
    "可投产",
    "ready for production",
    "production ready",
    "production-ready",
)


class ProposalError(ValueError):
    """提案无法读取/解析（不是校验失败，是输入本身坏了）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def load_proposal(path: Path | str) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        raise ProposalError(DIAG_FILE_NOT_FOUND, f"提案文件不存在：{path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProposalError(DIAG_JSON_INVALID, f"{path} 不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise ProposalError(DIAG_JSON_INVALID, f"{path} 顶层必须是对象")
    return payload


def _diag(code: str, message: str, *, path: str = "", severity: str = "error") -> dict[str, Any]:
    return {"code": code, "severity": severity, "path": path, "message": message}


def _schema_errors(proposal: Mapping[str, Any], schema_root: Path | None = None) -> list[dict[str, Any]]:
    from .schema_registry import SchemaRegistryError, validate_document

    try:
        errors = validate_document(dict(proposal), PROPOSAL_SCHEMA, schema_root)
    except SchemaRegistryError as exc:
        return [_diag(exc.code, exc.message)]
    return [
        _diag(DIAG_SCHEMA, f"{error.code}: {error.message}", path=error.path) for error in errors
    ]


def _page_count_of(path: Path) -> int | None:
    """尽力得到 PDF 页数。后端不可用时返回 None——**不猜**。

    优先用 PyMuPDF（可选依赖）；没有时退回扫描 PDF 的 ``/Type /Page`` 对象计数，
    这是近似值（线性化/对象流 PDF 可能数不准），因此只在诊断里标"近似"。
    """

    # ``doc.page_count == 0`` 必须当作"读不出来"而不是"这份 PDF 有 0 页"：
    # PyMuPDF 能打开结构不完整的 PDF 却报 0 页（测试夹具就是这种），
    # 直接返回 0 会让**每一页**都判成越界，把"后端读不出页数"伪装成"你的页码错了"。
    try:  # 可选依赖：与 parsers/datasheet_index 保持一致
        import fitz  # type: ignore

        with fitz.open(path) as doc:  # type: ignore[union-attr]
            count = int(doc.page_count)
            if count > 0:
                return count
    except Exception:
        pass
    try:
        blob = path.read_bytes()
    except OSError:
        return None
    count = len(_PAGE_OBJECT.findall(blob))
    return count or None


def _resolve_evidence(
    evidence: Iterable[Mapping[str, Any]],
    base_dir: Path,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """解析证据登记：文件是否存在、页码是否在范围内。返回 (按 ID 索引, 诊断)。"""

    index: dict[str, dict[str, Any]] = {}
    diagnostics: list[dict[str, Any]] = []
    for item in evidence:
        if not isinstance(item, Mapping):
            continue
        ev_id = item.get("id")
        if not isinstance(ev_id, str) or not ev_id:
            continue
        record = dict(item)
        record["_resolved"] = False
        file_ref = item.get("file")
        if isinstance(file_ref, str) and file_ref:
            candidate = Path(file_ref)
            if not candidate.is_absolute():
                candidate = base_dir / candidate
            record["_path"] = str(candidate)
            if not candidate.exists():
                diagnostics.append(
                    _diag(
                        DIAG_EVIDENCE_FILE_MISSING,
                        f"证据 {ev_id} 引用的文件不存在：{file_ref}（基准目录 {base_dir}）",
                        path=f"evidence[{ev_id}].file",
                    )
                )
            else:
                record["_resolved"] = True
                page = item.get("page")
                declared = item.get("page_count")
                if isinstance(page, int) and not isinstance(page, bool):
                    page_count = declared if isinstance(declared, int) and not isinstance(declared, bool) else _page_count_of(candidate)
                    # 0 页不是"这份 PDF 没有页"，是"页数读不出来"：统一归为 None（未知）。
                    if page_count == 0:
                        page_count = None
                    record["_page_count"] = page_count
                    if page_count is not None and page > page_count:
                        diagnostics.append(
                            _diag(
                                DIAG_EVIDENCE_PAGE_OUT_OF_RANGE,
                                f"证据 {ev_id} 的页码 p{page} 超出文件页数 {page_count}",
                                path=f"evidence[{ev_id}].page",
                            )
                        )
                        record["_resolved"] = False
                    elif page_count is None:
                        diagnostics.append(
                            _diag(
                                DIAG_EVIDENCE_PAGE_UNVERIFIED,
                                f"证据 {ev_id} 的页码 p{page} 无法核对：PDF 后端不可用且页数未知；"
                                "页码存在不等于该页内容支持结论",
                                path=f"evidence[{ev_id}].page",
                                severity="warning",
                            )
                        )
        index[ev_id] = record
    return index, diagnostics


def _is_datasheet_page_evidence(record: Mapping[str, Any]) -> bool:
    """能否算"手册页码级证据"：必须是 datasheet 类、有页码、文件可解析、强度足够。"""

    if record.get("kind") != "datasheet":
        return False
    if not isinstance(record.get("page"), int) or isinstance(record.get("page"), bool):
        return False
    if record.get("strength") not in VERIFYING_STRENGTHS:
        return False
    return bool(record.get("_resolved"))


def _calc_status(proposal: Mapping[str, Any]) -> dict[str, str]:
    """从 ``calculations`` 收集 calc_id -> status。缺 status 视为 UNKNOWN。"""

    statuses: dict[str, str] = {}
    for item in proposal.get("calculations") or []:
        if not isinstance(item, Mapping):
            continue
        calc_id = item.get("calc_id")
        if not isinstance(calc_id, str):
            continue
        status = item.get("status")
        statuses[calc_id] = status if status in ("OK", "BLOCKED") else "UNKNOWN"
    return statuses


def _ok_calc_ids(proposal: Mapping[str, Any]) -> set[str]:
    return {calc_id for calc_id, status in _calc_status(proposal).items() if status == "OK"}


def _has_production_claim(proposal: Mapping[str, Any]) -> list[str]:
    """找出文本里"宣称可直接投产"的措辞。"""

    hits: list[str] = []
    readiness = proposal.get("readiness")
    if isinstance(readiness, Mapping):
        statement = readiness.get("statement")
        if isinstance(statement, str):
            lowered = statement.lower()
            for phrase in PRODUCTION_CLAIMS:
                if phrase.lower() in lowered:
                    hits.append(f"readiness.statement: {phrase!r}")
    recommendation = proposal.get("recommendation")
    if isinstance(recommendation, Mapping):
        summary = recommendation.get("summary")
        if isinstance(summary, str):
            lowered = summary.lower()
            for phrase in PRODUCTION_CLAIMS:
                if phrase.lower() in lowered:
                    hits.append(f"recommendation.summary: {phrase!r}")
    return hits


def check_proposal(
    proposal: Mapping[str, Any],
    *,
    base_dir: Path | str | None = None,
    schema_root: Path | None = None,
) -> dict[str, Any]:
    """校验一份提案，返回校验报告（**不修改输入**；降级结果写进报告）。

    报告结构::

        {"schema_version": "hardbuddy/proposal-check@1",
         "verdict": "PASS"|"ADJUSTED"|"FAIL",
         "counts": {...}, "diagnostics": [...],
         "downgrades": [{"claim_id": ..., "from": "VERIFIED", "to": "PROPOSED", "reasons": [...]}],
         "readiness": {"claimed": bool, "effective": bool, "reason": str},
         "evidence_summary": {...}, "not_covered": [...]}
    """

    base = Path(base_dir) if base_dir is not None else Path.cwd()
    diagnostics: list[dict[str, Any]] = []

    if proposal.get("schema_version") != PROPOSAL_SCHEMA:
        diagnostics.append(
            _diag(
                DIAG_SCHEMA,
                f"schema_version 必须是 {PROPOSAL_SCHEMA!r}，实际 {proposal.get('schema_version')!r}",
                path="schema_version",
            )
        )
        return _report(diagnostics, proposal, [], {"claimed": None, "effective": False, "reason": "schema 不匹配"})

    schema_errors = _schema_errors(proposal, schema_root)
    diagnostics.extend(schema_errors)
    if schema_errors:
        # 结构都不合法时不再做语义判定：在坏结构上继续推断会产生误导性结论。
        return _report(
            diagnostics,
            proposal,
            [],
            {"claimed": None, "effective": False, "reason": "结构校验未通过，未做语义判定"},
            extra_not_covered=["结构未通过，未执行证据/状态/投产宣称校验"],
        )

    evidence_index, evidence_diags = _resolve_evidence(proposal.get("evidence") or [], base)
    diagnostics.extend(evidence_diags)

    # ---- 1. evidence_ref 可解析
    def resolve_refs(refs: Any, label: str) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        for ref in refs or []:
            if not isinstance(ref, str):
                continue
            record = evidence_index.get(ref)
            if record is None:
                diagnostics.append(
                    _diag(DIAG_EVIDENCE_UNRESOLVED, f"{label} 引用的证据 {ref!r} 未在 evidence 中登记", path=label)
                )
                continue
            if not record.get("_resolved"):
                diagnostics.append(
                    _diag(
                        DIAG_EVIDENCE_UNRESOLVED,
                        f"{label} 引用的证据 {ref!r} 无法解析（文件缺失或页码越界）",
                        path=label,
                    )
                )
            resolved.append(record)
        return resolved

    # ---- 2. 声明状态
    downgrades: list[dict[str, Any]] = []
    ok_calcs = _ok_calc_ids(proposal)
    claims = proposal.get("claims") or []
    for index, claim in enumerate(claims):
        if not isinstance(claim, Mapping):
            continue
        claim_id = claim.get("claim_id") or f"claims[{index}]"
        label = f"claims[{claim_id}]"
        status = claim.get("status")
        records = resolve_refs(claim.get("evidence_refs"), label)
        calc_refs = [ref for ref in (claim.get("calc_refs") or []) if isinstance(ref, str)]
        for ref in calc_refs:
            if ref in ok_calcs:
                continue
            if ref in _calc_status(proposal):
                # 计算存在但没算成（BLOCKED）：结论失去数值依据 → 降级，不是结构性失败
                diagnostics.append(
                    _diag(
                        DIAG_CALC_BLOCKED,
                        f"{label} 引用的计算 {ref!r} 是 BLOCKED（缺参数），不能作为结论依据",
                        path=label,
                        severity="warning",
                    )
                )
            else:
                diagnostics.append(
                    _diag(
                        DIAG_EVIDENCE_UNRESOLVED,
                        f"{label} 引用的计算 {ref!r} 不在 calculations 中",
                        path=label,
                    )
                )
        if status != "VERIFIED":
            continue
        reasons: list[str] = []
        datasheet_pages = [rec for rec in records if _is_datasheet_page_evidence(rec)]
        if not datasheet_pages:
            reasons.append("没有手册页码级证据（kind=datasheet + page + 可解析文件 + 强度 datasheet/structural）")
            diagnostics.append(
                _diag(
                    DIAG_VERIFIED_NO_DATASHEET,
                    f"{label} 声称 VERIFIED 但无手册页码证据",
                    path=label,
                    severity="warning",
                )
            )
        keyword_only = [rec for rec in records if rec.get("strength") == "keyword_hit"]
        if keyword_only and not datasheet_pages:
            diagnostics.append(
                _diag(
                    DIAG_KEYWORD_ONLY,
                    f"{label} 只有关键词命中（{', '.join(str(r.get('id')) for r in keyword_only)}）："
                    "关键词命中只算定位，不算语义支持",
                    path=label,
                    severity="warning",
                )
            )
        if not calc_refs or not any(ref in ok_calcs for ref in calc_refs):
            reasons.append("没有可用的计算记录（calc_refs 为空或引用的计算不是 OK）")
            diagnostics.append(
                _diag(
                    DIAG_VERIFIED_NO_CALC,
                    f"{label} 声称 VERIFIED 但无可用的计算记录",
                    path=label,
                    severity="warning",
                )
            )
        if reasons:
            downgrades.append(
                {"claim_id": claim_id, "from": "VERIFIED", "to": "PROPOSED", "reasons": reasons}
            )
            diagnostics.append(
                _diag(
                    DIAG_VERIFIED_DOWNGRADED,
                    f"{label} 的 VERIFIED 被降级为 PROPOSED：" + "；".join(reasons),
                    path=label,
                    severity="warning",
                )
            )

    # ---- 3. 需求状态
    for index, requirement in enumerate(proposal.get("requirements") or []):
        if not isinstance(requirement, Mapping):
            continue
        if requirement.get("status") != "accepted":
            diagnostics.append(
                _diag(
                    DIAG_REQ_DRAFT,
                    f"需求 {requirement.get('id')} 的状态是 {requirement.get('status')!r}，"
                    "不是 accepted：不得当作已接受的设计目标",
                    path=f"requirements[{index}]",
                    severity="warning",
                )
            )

    # ---- 4. 推荐方案必须在候选中且被选中
    options = proposal.get("options") or []
    selected = {item.get("option_id") for item in options if isinstance(item, Mapping) and item.get("selected")}
    recommendation = proposal.get("recommendation") or {}
    rec_option = recommendation.get("option_id") if isinstance(recommendation, Mapping) else None
    if rec_option not in selected:
        diagnostics.append(
            _diag(
                DIAG_OPTION_NOT_SELECTED,
                f"推荐方案 {rec_option!r} 不在被选中的候选里（selected={sorted(x for x in selected if x)}）",
                path="recommendation.option_id",
            )
        )

    # ---- 5. 投产宣称
    unresolved = proposal.get("unresolved") or []
    assumptions = proposal.get("assumptions") or []
    blocked_calcs = [calc_id for calc_id, status in _calc_status(proposal).items() if status != "OK"]
    readiness = proposal.get("readiness") if isinstance(proposal.get("readiness"), Mapping) else {}
    claimed = bool(readiness.get("ready_for_production"))
    claim_hits = _has_production_claim(proposal)
    blockers: list[str] = []
    if unresolved:
        blockers.append(f"unresolved 非空（{len(unresolved)} 项）")
    if assumptions:
        blockers.append(f"assumptions 非空（{len(assumptions)} 项）")
    if blocked_calcs:
        blockers.append("存在 BLOCKED 计算（" + ", ".join(blocked_calcs) + "）")
        for calc_id in blocked_calcs:
            diagnostics.append(
                _diag(
                    DIAG_CALC_BLOCKED,
                    f"计算 {calc_id} 未完成（缺参数），相关结论不得成立",
                    path="calculations",
                    severity="warning",
                )
            )
    effective_ready = claimed and not blockers
    if (claimed or claim_hits) and blockers:
        diagnostics.append(
            _diag(
                DIAG_READINESS_OVERRIDDEN,
                "不得宣称可直接投产：" + "；".join(blockers)
                + (f"；命中措辞 {claim_hits}" if claim_hits else ""),
                path="readiness",
            )
        )
    elif claim_hits and not claimed:
        diagnostics.append(
            _diag(
                DIAG_READINESS_OVERRIDDEN,
                f"readiness.ready_for_production=false，但文本中出现投产宣称措辞 {claim_hits}",
                path="readiness",
                severity="warning",
            )
        )

    readiness_report = {
        "claimed": claimed,
        "effective": effective_ready,
        "reason": "无阻塞项" if effective_ready else ("；".join(blockers) or "未宣称投产就绪"),
    }

    # ---- 6. 未覆盖范围（必须显式写出，不能靠"没报错"暗示已验证）
    not_covered = [
        "PDF 页码内容语义未核验：只检查文件存在与页码范围，不检查该页是否写着该结论",
        "未执行原理图/网表对照（设计阶段原理图可能尚不存在）",
        "未执行 PCB 物理验证（叠层、材料、制造能力、几何数据未提供）",
        "器件适用性、热实测与环路稳定性需工程师复核",
    ]
    if any(rec.get("strength") == "keyword_hit" for rec in evidence_index.values()):
        not_covered.append("存在 keyword_hit 级证据：仅证明关键词定位，不证明语义支持")

    return _report(diagnostics, proposal, downgrades, readiness_report, extra_not_covered=not_covered, evidence_index=evidence_index)


def _report(
    diagnostics: list[dict[str, Any]],
    proposal: Mapping[str, Any],
    downgrades: list[dict[str, Any]],
    readiness: dict[str, Any],
    *,
    extra_not_covered: list[str] | None = None,
    evidence_index: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    errors = [d for d in diagnostics if d.get("severity", "error") == "error"]
    warnings = [d for d in diagnostics if d.get("severity") == "warning"]
    if errors:
        verdict = "FAIL"
    elif downgrades or any(d.get("code") == DIAG_READINESS_OVERRIDDEN for d in diagnostics):
        verdict = "ADJUSTED"
    else:
        verdict = "PASS"
    evidence_summary = {"registered": 0, "resolved": 0, "keyword_only": 0}
    if evidence_index is not None:
        evidence_summary = {
            "registered": len(evidence_index),
            "resolved": sum(1 for rec in evidence_index.values() if rec.get("_resolved")),
            "keyword_only": sum(1 for rec in evidence_index.values() if rec.get("strength") == "keyword_hit"),
        }
    claims = proposal.get("claims") or []
    counts = {
        "claims": len(claims),
        "verified_claims": sum(1 for c in claims if isinstance(c, Mapping) and c.get("status") == "VERIFIED"),
        "downgraded": len(downgrades),
        "errors": len(errors),
        "warnings": len(warnings),
    }
    return {
        "schema_version": "hardbuddy/proposal-check@1",
        "proposal_id": proposal.get("proposal_id"),
        "verdict": verdict,
        "counts": counts,
        "diagnostics": diagnostics,
        "downgrades": downgrades,
        "readiness": readiness,
        "evidence_summary": evidence_summary,
        "not_covered": list(extra_not_covered or []),
    }


def apply_downgrades(proposal: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """把校验结论落到提案副本上（不改原对象）。

    * VERIFIED 降级为 PROPOSED；
    * ``readiness.ready_for_production`` 按 effective 值改写；
    * 写入 ``verification.tool_verdict``——**工具判定**，与 Agent 自评分开。
    """

    payload = json.loads(json.dumps(proposal, ensure_ascii=False))
    downgraded = {item["claim_id"] for item in report.get("downgrades") or []}
    for claim in payload.get("claims") or []:
        if isinstance(claim, dict) and claim.get("claim_id") in downgraded:
            claim["status"] = "PROPOSED"
            claim["downgraded_from"] = "VERIFIED"
    readiness = payload.setdefault("readiness", {})
    if isinstance(readiness, dict):
        readiness["ready_for_production"] = bool((report.get("readiness") or {}).get("effective"))
    verification = payload.setdefault("verification", {})
    if isinstance(verification, dict):
        verification["tool_verdict"] = report.get("verdict")
        not_covered = list(verification.get("not_covered") or [])
        for item in report.get("not_covered") or []:
            if item not in not_covered:
                not_covered.append(item)
        verification["not_covered"] = not_covered
    return payload
