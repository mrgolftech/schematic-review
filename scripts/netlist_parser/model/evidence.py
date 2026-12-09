"""证据、声明与审查发现（design.md §5，L2 共享层）。

这一层从 `power/schema.py` 上提而来：`Evidence` / `PinRef` 本身与电源树无关，
放在 power 域里会导致每新增一类检查都复制一遍证据语义（design.md §2.1 已指出）。

三层结构：

* `Evidence`：单位证据（文件 + 行号/页码 + refdes/pin/net + 强度）；
* `Claim`：一条可被 Python 验证器核验的声明；
* `Finding`：审查发现，带生命周期与豁免，是工作台的最终产物。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal

EVIDENCE_SCHEMA = "netlist_parser/evidence@1"
FINDING_SCHEMA = "netlist_parser/finding@1"

# 证据来源。新增数据源时在此登记，便于统计"结论靠什么支撑"。
EvidenceKind = Literal[
    "pstxnet", "pstxprt", "pstchip", "xml", "bom", "datasheet", "name_convention", "analysis"
]
# 证据强度：只有 structural 与 datasheet 能让声明进入 VERIFIED（见 CLAIM_RULES）。
EvidenceStrength = Literal["structural", "datasheet", "name_hint", "heuristic"]
ClaimStatus = Literal["VERIFIED", "PROPOSED", "REJECTED", "UNRESOLVED"]
FindingStatus = Literal["OPEN", "CONFIRMED", "DISMISSED", "WAIVED", "UNRESOLVED"]
Severity = Literal["info", "warning", "error"]

#: 允许直接支撑 VERIFIED 的证据强度。`name_hint`/`heuristic` 一律不足以定论。
VERIFYING_STRENGTHS: frozenset[str] = frozenset({"structural", "datasheet"})

#: 合法的状态迁移。禁止跳变（如 OPEN 直接 WAIVED 需先 CONFIRMED 之外的路径见下）。
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "OPEN": frozenset({"CONFIRMED", "DISMISSED", "UNRESOLVED", "WAIVED"}),
    "UNRESOLVED": frozenset({"CONFIRMED", "DISMISSED", "WAIVED"}),
    "CONFIRMED": frozenset({"WAIVED", "DISMISSED"}),
    "DISMISSED": frozenset({"OPEN"}),
    "WAIVED": frozenset({"OPEN"}),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- Evidence


@dataclass
class Evidence:
    """一条可追溯证据。"""

    kind: EvidenceKind
    detail: str
    strength: EvidenceStrength = "structural"
    refdes: str | None = None
    net: str | None = None
    pin: str | None = None
    file: str | None = None
    page: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "strength": self.strength,
            "detail": self.detail,
            "refdes": self.refdes,
            "net": self.net,
            "pin": self.pin,
            "file": self.file,
            "page": self.page,
        }

    @staticmethod
    def from_json(data: dict[str, Any]) -> "Evidence":
        return Evidence(
            kind=data.get("kind", "analysis"),
            detail=data.get("detail", ""),
            strength=data.get("strength", "structural"),
            refdes=data.get("refdes"),
            net=data.get("net"),
            pin=data.get("pin"),
            file=data.get("file"),
            page=data.get("page"),
        )

    @property
    def is_verifying(self) -> bool:
        """该条证据是否足以支撑 VERIFIED。"""

        return self.strength in VERIFYING_STRENGTHS


@dataclass
class PinRef:
    """引脚引用，必须能被网表核验。"""

    refdes: str
    pin: str
    net: str | None = None
    role: str | None = None  # input / output / enable / feedback / ground / ...
    note: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "refdes": self.refdes,
            "pin": self.pin,
            "net": self.net,
            "role": self.role,
            "note": self.note,
        }

    @staticmethod
    def from_json(data: dict[str, Any]) -> "PinRef":
        return PinRef(
            refdes=data["refdes"],
            pin=data["pin"],
            net=data.get("net"),
            role=data.get("role"),
            note=data.get("note"),
        )


# ---------------------------------------------------------------- Claim


@dataclass
class Claim:
    """一条可被验证器核验的声明。

    `verification_status` **只能由验证器写入**；Agent 自述不改变它
    （`AGENTS.md` §7.3：不得将自身推断标为 VERIFIED）。
    """

    subject: str
    statement: str
    evidence: list[Evidence] = field(default_factory=list)
    verification_status: ClaimStatus = "PROPOSED"
    verifier_notes: list[str] = field(default_factory=list)

    def add(self, evidence: Evidence | None) -> "Claim":
        if evidence is not None:
            self.evidence.append(evidence)
        return self

    @property
    def has_verifying_evidence(self) -> bool:
        return any(item.is_verifying for item in self.evidence)

    def can_be_verified(self) -> bool:
        """能否进入 VERIFIED：必须有结构性或手册级证据。"""

        return self.has_verifying_evidence

    def to_json(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "statement": self.statement,
            "evidence": [item.to_json() for item in self.evidence],
            "verification_status": self.verification_status,
            "verifier_notes": list(self.verifier_notes),
        }


# ---------------------------------------------------------------- Finding


def stable_finding_id(kind: str, subject: str, discriminator: str = "") -> str:
    """内容寻址的稳定 ID：同一检查重跑得到同一 ID，从而自动去重。"""

    raw = "\0".join((kind.strip().lower(), subject.strip(), discriminator.strip()))
    return "F-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


@dataclass
class Waiver:
    reason: str
    actor: str = "user"
    at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not self.reason or not self.reason.strip():
            raise ValueError("豁免必须给出非空理由（禁止静默关闭发现）")
        if not self.actor or not self.actor.strip():
            raise ValueError("豁免必须记录 actor")

    def to_json(self) -> dict[str, Any]:
        return {"reason": self.reason, "actor": self.actor, "at": self.at}


@dataclass
class Finding:
    """审查发现。状态由事件日志折叠得出，此处是可物化的当前视图。"""

    kind: str
    subject: str
    title: str
    severity: Severity = "warning"
    detail: str = ""
    evidence: list[Evidence] = field(default_factory=list)
    status: FindingStatus = "OPEN"
    waiver: Waiver | None = None
    discriminator: str = ""
    suggestions: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    history: list[dict[str, Any]] = field(default_factory=list)

    @property
    def id(self) -> str:
        return stable_finding_id(self.kind, self.subject, self.discriminator)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": FINDING_SCHEMA,
            "id": self.id,
            "kind": self.kind,
            "subject": self.subject,
            "discriminator": self.discriminator,
            "title": self.title,
            "severity": self.severity,
            "detail": self.detail,
            "evidence": [item.to_json() for item in self.evidence],
            "status": self.status,
            "waiver": self.waiver.to_json() if self.waiver else None,
            "suggestions": list(self.suggestions),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "history": list(self.history),
        }

    # ------------------------------------------------------- 事件与迁移

    def open_event(self, actor: str = "python") -> dict[str, Any]:
        return {
            "event": "open",
            "id": self.id,
            "at": _utc_now(),
            "actor": actor,
            "kind": self.kind,
            "subject": self.subject,
            "discriminator": self.discriminator,
            "title": self.title,
            "severity": self.severity,
            "detail": self.detail,
            "evidence": [item.to_json() for item in self.evidence],
            "suggestions": list(self.suggestions),
        }

    def transition_event(
        self,
        new_status: FindingStatus,
        actor: str = "python",
        reason: str = "",
    ) -> dict[str, Any]:
        """校验并生成状态迁移事件。非法迁移直接抛错，不做"尽力而为"。"""

        if new_status == self.status:
            raise ValueError(f"发现 {self.id} 已是 {self.status}，无需迁移")
        allowed = ALLOWED_TRANSITIONS.get(self.status, frozenset())
        if new_status not in allowed:
            raise ValueError(
                f"发现 {self.id} 不允许从 {self.status} 迁移到 {new_status}；"
                f"允许的目标：{sorted(allowed) or '无'}"
            )
        event: dict[str, Any] = {
            "event": "transition",
            "id": self.id,
            "at": _utc_now(),
            "actor": actor,
            "from": self.status,
            "to": new_status,
            "reason": reason,
        }
        if new_status == "WAIVED":
            event["waiver"] = Waiver(reason=reason, actor=actor).to_json()
        return event


# ------------------------------------------------------------ FindingStore


class FindingStore:
    """追加式事件日志（design.md §5.3）。

    选择追加式而非"可覆盖的 JSON"的理由：状态由折叠事件得出，便于保留历史，
    且不需要读-改-写整份文件，从而回避**单进程内**的覆盖竞争与半截文件。

    **并发边界（不要夸大）**：单行 append 本身**不构成跨平台、多进程的并发安全保证**。
    当前实现只适用于单写者场景；若允许多进程/多 Agent 同时写，必须按
    architecture.md §7.4 引入单写者或锁并验证崩溃恢复，不能仅凭本类宣称并发安全。
    """

    FILENAME = "findings.jsonl"

    def __init__(self, design_dir: Path | str) -> None:
        self.design_dir = Path(design_dir)
        self.path = self.design_dir / "findings" / self.FILENAME

    # ---------------------------------------------------------------- 读

    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        for number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                # 坏行不得让整个发现库不可用：跳过并保留可见性（调用方可从 history 察觉）
                out.append({"event": "corrupt", "line": number, "raw": line[:200]})
        return out

    def findings(self) -> dict[str, Finding]:
        """折叠事件得到当前状态。"""

        state: dict[str, Finding] = {}
        for event in self.events():
            kind = event.get("event")
            if kind == "open":
                finding = Finding(
                    kind=event.get("kind", "unknown"),
                    subject=event.get("subject", ""),
                    discriminator=event.get("discriminator", ""),
                    title=event.get("title", ""),
                    severity=event.get("severity", "warning"),
                    detail=event.get("detail", ""),
                    evidence=[Evidence.from_json(item) for item in event.get("evidence", [])],
                    suggestions=list(event.get("suggestions", [])),
                    created_at=event.get("at", _utc_now()),
                    updated_at=event.get("at", _utc_now()),
                )
                finding.history.append({"event": "open", "at": finding.created_at,
                                        "actor": event.get("actor")})
                state[finding.id] = finding
            elif kind == "transition":
                finding = state.get(event.get("id", ""))
                if finding is None:
                    continue
                finding.status = event.get("to", finding.status)  # type: ignore[assignment]
                finding.updated_at = event.get("at", _utc_now())
                if event.get("waiver"):
                    finding.waiver = Waiver(
                        reason=event["waiver"].get("reason", ""),
                        actor=event["waiver"].get("actor", "user"),
                        at=event["waiver"].get("at", _utc_now()),
                    )
                finding.history.append(
                    {
                        "event": "transition",
                        "at": finding.updated_at,
                        "actor": event.get("actor"),
                        "from": event.get("from"),
                        "to": event.get("to"),
                        "reason": event.get("reason", ""),
                    }
                )
        return state

    # ---------------------------------------------------------------- 写

    def _append(self, event: dict[str, Any]) -> None:
        """单行原子追加：用 O_APPEND 写整行，避免并发覆盖。"""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)

    def record(self, finding: Finding, actor: str = "python") -> str:
        """登记发现；同一 ID 已存在则**不重复追加**（幂等）。返回 id。"""

        existing = self.findings()
        if finding.id in existing:
            return finding.id
        self._append(finding.open_event(actor=actor))
        return finding.id

    def record_many(self, findings: Iterable[Finding], actor: str = "python") -> list[str]:
        return [self.record(item, actor=actor) for item in findings]

    def transition(
        self,
        finding_id: str,
        new_status: FindingStatus,
        actor: str = "python",
        reason: str = "",
    ) -> None:
        current = self.findings().get(finding_id)
        if current is None:
            raise KeyError(f"未登记发现：{finding_id}")
        self._append(current.transition_event(new_status, actor=actor, reason=reason))

    def waive(self, finding_id: str, reason: str, actor: str = "user") -> None:
        self.transition(finding_id, "WAIVED", actor=actor, reason=reason)

    def summary(self) -> dict[str, Any]:
        state = self.findings()
        by_status: dict[str, int] = {}
        by_severity: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        for finding in state.values():
            by_status[finding.status] = by_status.get(finding.status, 0) + 1
            by_severity[finding.severity] = by_severity.get(finding.severity, 0) + 1
            by_kind[finding.kind] = by_kind.get(finding.kind, 0) + 1
        return {
            "schema_version": FINDING_SCHEMA,
            "total": len(state),
            "by_status": by_status,
            "by_severity": by_severity,
            "by_kind": by_kind,
            "events": len(self.events()),
        }
