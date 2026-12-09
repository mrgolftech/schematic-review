"""电源树数据模式（schema v1）。

设计原则（对应项目 AGENTS.md 第 7 节）：

* 电源树是**语义拓扑**，与"网络=电气连通"的图模型分开表达。
* 每条边必须携带可供 Python 核验的器件、引脚、网络引用。
* 可信状态三档：``VERIFIED`` / ``PROPOSED`` / ``REJECTED``；
  Agent 自身的推断不能直接标为 VERIFIED。
* 无法分析的对象进入 ``unresolved``，不得静默忽略。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

POWER_TREE_SCHEMA = "netlist_parser/power-tree@1"

TrustStatus = Literal["VERIFIED", "PROPOSED", "REJECTED"]
# Evidence / PinRef / 证据类型已上提为共享层（design.md §2.1、§5）。
# 这里重新导出，保证 `from netlist_parser.power.schema import Evidence` 仍然可用。
from ..model.evidence import (  # noqa: E402  (放在常量后以保持文件可读性)
    Evidence,
    EvidenceKind,
    EvidenceStrength,
    PinRef,
)


@dataclass
class VoltageClaim:
    """电压声明。``source`` 说明数值来自哪里，未核实的一律保持 name_hint/declared。"""

    nominal_v: float | None = None
    min_v: float | None = None
    max_v: float | None = None
    source: Literal["datasheet", "name_hint", "design_requirement", "unknown"] = "unknown"
    detail: str | None = None
    evidence: list[Evidence] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "nominal_v": self.nominal_v,
            "min_v": self.min_v,
            "max_v": self.max_v,
            "source": self.source,
            "detail": self.detail,
            "evidence": [evidence_to_json(e) for e in self.evidence],
        }

    @staticmethod
    def from_json(data: dict[str, Any] | None) -> "VoltageClaim | None":
        if not data:
            return None
        return VoltageClaim(
            nominal_v=data.get("nominal_v"),
            min_v=data.get("min_v"),
            max_v=data.get("max_v"),
            source=data.get("source", "unknown"),
            detail=data.get("detail"),
            evidence=[Evidence.from_json(e) for e in data.get("evidence") or []],
        )


@dataclass
class PowerNode:
    """非电源轨的中间电气节点（例如开关电源的 SW/LX 开关节点）。

    它们确实是电气网络，但**不是电源输出**，因此单列一类，
    避免把开关节点混作电源轨。
    """

    id: str
    net: str
    kind: str = "switch_node"
    status: TrustStatus = "PROPOSED"
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "net": self.net,
            "kind": self.kind,
            "status": self.status,
            "evidence": [evidence_to_json(e) for e in self.evidence],
            "notes": self.notes,
        }


@dataclass
class PowerSource:
    """外部电源输入。"""

    id: str
    net: str
    kind: str = "external_input"  # external_input | connector | battery | usb | derived
    voltage: VoltageClaim | None = None
    status: TrustStatus = "PROPOSED"
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "net": self.net,
            "kind": self.kind,
            "voltage": self.voltage.to_json() if self.voltage else None,
            "status": self.status,
            "evidence": [evidence_to_json(e) for e in self.evidence],
            "notes": self.notes,
        }


@dataclass
class Rail:
    """电源轨。"""

    id: str
    net: str
    voltage: VoltageClaim | None = None
    status: TrustStatus = "PROPOSED"
    produced_by: list[PinRef] = field(default_factory=list)
    consumers: list[PinRef] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "net": self.net,
            "voltage": self.voltage.to_json() if self.voltage else None,
            "status": self.status,
            "produced_by": [p.to_json() for p in self.produced_by],
            "consumers": [p.to_json() for p in self.consumers],
            "evidence": [evidence_to_json(e) for e in self.evidence],
            "notes": self.notes,
        }


@dataclass
class Stage:
    """一级电源变换或串联元件（稳压器、负载开关、保险丝、磁珠、0Ω 等）。"""

    id: str
    refdes: str
    kind: str  # buck | boost | ldo | load_switch | fuse | ferrite_bead | resistor | inductor | unknown
    input_rail: str | None = None
    output_rail: str | None = None
    control_pins: list[PinRef] = field(default_factory=list)
    status: TrustStatus = "PROPOSED"
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "refdes": self.refdes,
            "kind": self.kind,
            "input_rail": self.input_rail,
            "output_rail": self.output_rail,
            "control_pins": [p.to_json() for p in self.control_pins],
            "status": self.status,
            "evidence": [evidence_to_json(e) for e in self.evidence],
            "notes": self.notes,
        }


@dataclass
class PowerEdge:
    """有向供电边：从上游电源/轨到下游轨或负载。"""

    id: str
    from_id: str
    to_id: str
    via: str | None = None  # 经过的器件位号（串联元件/稳压器）
    pins: list[PinRef] = field(default_factory=list)
    status: TrustStatus = "PROPOSED"
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "from": self.from_id,
            "to": self.to_id,
            "via": self.via,
            "pins": [p.to_json() for p in self.pins],
            "status": self.status,
            "evidence": [evidence_to_json(e) for e in self.evidence],
            "notes": self.notes,
        }


@dataclass
class Load:
    """负载：某器件的一个供电引脚。"""

    id: str
    refdes: str
    pin: str
    net: str
    rail: str | None = None
    current_ma: float | None = None
    status: TrustStatus = "PROPOSED"
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "refdes": self.refdes,
            "pin": self.pin,
            "net": self.net,
            "rail": self.rail,
            "current_ma": self.current_ma,
            "status": self.status,
            "evidence": [evidence_to_json(e) for e in self.evidence],
            "notes": self.notes,
        }


@dataclass
class VerificationCheck:
    code: str
    status: str  # PASS | FAIL | ADJUSTED | INFO
    level: str  # error | warning | info
    detail: str
    target: str | None = None
    context: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status": self.status,
            "level": self.level,
            "detail": self.detail,
            "target": self.target,
            "context": self.context,
        }


def evidence_to_json(item: Any) -> dict[str, Any]:
    """容忍 Evidence 对象与原始 dict 两种写法（提案文件由 Agent 编写，格式可能有出入）。"""

    if isinstance(item, Evidence):
        return item.to_json()
    if isinstance(item, dict):
        return Evidence.from_json(item).to_json()
    return {"kind": "analysis", "strength": "heuristic", "detail": str(item)}


def normalize_evidence(tree: "PowerTree") -> None:
    """把树中所有 dict 形式的证据规范化为 Evidence 对象（就地修改）。"""

    def convert(items: list[Any]) -> list[Evidence]:
        return [item if isinstance(item, Evidence) else Evidence.from_json(item) for item in items]

    for collection in (tree.sources, tree.rails, tree.nodes, tree.stages, tree.edges, tree.loads):
        for item in collection:
            item.evidence = convert(item.evidence)


@dataclass
class PowerTree:
    """一份电源树（Agent 提出 → Python 验证 → Agent 修正）。"""

    design_id: str
    schema_version: str = POWER_TREE_SCHEMA
    generated_at: str | None = None
    proposal_source: str | None = None
    sources: list[PowerSource] = field(default_factory=list)
    rails: list[Rail] = field(default_factory=list)
    nodes: list[PowerNode] = field(default_factory=list)
    stages: list[Stage] = field(default_factory=list)
    edges: list[PowerEdge] = field(default_factory=list)
    loads: list[Load] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)
    verification: dict[str, Any] = field(default_factory=dict)
    source_manifest: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "design_id": self.design_id,
            "generated_at": self.generated_at,
            "proposal_source": self.proposal_source,
            "source_manifest": self.source_manifest,
            "power_sources": [s.to_json() for s in self.sources],
            "rails": [r.to_json() for r in self.rails],
            "nodes": [n.to_json() for n in self.nodes],
            "stages": [s.to_json() for s in self.stages],
            "edges": [e.to_json() for e in self.edges],
            "loads": [l.to_json() for l in self.loads],
            "warnings": self.warnings,
            "unresolved": self.unresolved,
            "verification": self.verification,
        }

    # ------------------------------------------------------------------ 读取

    @staticmethod
    def from_json(data: dict[str, Any]) -> "PowerTree":
        tree = PowerTree(
            design_id=data.get("design_id", "unknown"),
            schema_version=data.get("schema_version", POWER_TREE_SCHEMA),
            generated_at=data.get("generated_at"),
            proposal_source=data.get("proposal_source"),
            warnings=list(data.get("warnings") or []),
            unresolved=list(data.get("unresolved") or []),
            source_manifest=list(data.get("source_manifest") or []),
        )
        for item in data.get("power_sources") or []:
            tree.sources.append(
                PowerSource(
                    id=item["id"],
                    net=item["net"],
                    kind=item.get("kind", "external_input"),
                    voltage=VoltageClaim.from_json(item.get("voltage")),
                    status=item.get("status", "PROPOSED"),
                    evidence=[Evidence.from_json(e) for e in item.get("evidence") or []],
                    notes=list(item.get("notes") or []),
                )
            )
        for item in data.get("rails") or []:
            tree.rails.append(
                Rail(
                    id=item["id"],
                    net=item["net"],
                    voltage=VoltageClaim.from_json(item.get("voltage")),
                    status=item.get("status", "PROPOSED"),
                    produced_by=[PinRef.from_json(p) for p in item.get("produced_by") or []],
                    consumers=[PinRef.from_json(p) for p in item.get("consumers") or []],
                    evidence=[Evidence.from_json(e) for e in item.get("evidence") or []],
                    notes=list(item.get("notes") or []),
                )
            )
        for item in data.get("nodes") or []:
            tree.nodes.append(
                PowerNode(
                    id=item["id"],
                    net=item["net"],
                    kind=item.get("kind", "switch_node"),
                    status=item.get("status", "PROPOSED"),
                    evidence=[Evidence.from_json(e) for e in item.get("evidence") or []],
                    notes=list(item.get("notes") or []),
                )
            )
        for item in data.get("stages") or []:
            tree.stages.append(
                Stage(
                    id=item["id"],
                    refdes=item["refdes"],
                    kind=item.get("kind", "unknown"),
                    input_rail=item.get("input_rail"),
                    output_rail=item.get("output_rail"),
                    control_pins=[PinRef.from_json(p) for p in item.get("control_pins") or []],
                    status=item.get("status", "PROPOSED"),
                    evidence=[Evidence.from_json(e) for e in item.get("evidence") or []],
                    notes=list(item.get("notes") or []),
                )
            )
        for item in data.get("edges") or []:
            tree.edges.append(
                PowerEdge(
                    id=item["id"],
                    from_id=item["from"],
                    to_id=item["to"],
                    via=item.get("via"),
                    pins=[PinRef.from_json(p) for p in item.get("pins") or []],
                    status=item.get("status", "PROPOSED"),
                    evidence=[Evidence.from_json(e) for e in item.get("evidence") or []],
                    notes=list(item.get("notes") or []),
                )
            )
        for item in data.get("loads") or []:
            tree.loads.append(
                Load(
                    id=item["id"],
                    refdes=item["refdes"],
                    pin=item["pin"],
                    net=item["net"],
                    rail=item.get("rail"),
                    current_ma=item.get("current_ma"),
                    status=item.get("status", "PROPOSED"),
                    evidence=[Evidence.from_json(e) for e in item.get("evidence") or []],
                    notes=list(item.get("notes") or []),
                )
            )
        return tree

    # ------------------------------------------------------------------ 统计

    def node_ids(self) -> set[str]:
        return (
            {s.id for s in self.sources}
            | {r.id for r in self.rails}
            | {n.id for n in self.nodes}
            | {l.id for l in self.loads}
        )

    def status_counts(self) -> dict[str, int]:
        counts = {"VERIFIED": 0, "PROPOSED": 0, "REJECTED": 0}
        for collection in (self.sources, self.rails, self.nodes, self.stages, self.edges, self.loads):
            for item in collection:
                counts[item.status] = counts.get(item.status, 0) + 1
        return counts
