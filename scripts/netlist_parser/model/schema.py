"""统一电路数据模型（schema v1）。

设计约束（源自项目 AGENTS.md 第 6 节）：

* 稳定实体 ID、schema 版本、可序列化 JSON、明确的缺失值表示、数据来源引用。
* 原始网络名与物理引脚号作为规范值保留；大小写归一化仅用于检索。
* 网络表示电气连通，**不表示方向**；0Ω/磁珠/保险丝等串联器件保持为独立器件。
* 解析错误与告警必须显式记录，不得静默丢弃。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

SCHEMA_VERSION = "netlist_parser/circuit@1"

SourceKind = Literal["pstxnet", "pstxprt", "pstchip", "xml", "bom", "datasheet", "derived"]
IssueLevel = Literal["error", "warning", "info"]

#: 归一化字段取值的显式缺失标记（避免用空串/None 混淆"未知"与"空"）
UNKNOWN = None


@dataclass(frozen=True)
class SourceRef:
    """一条数据来源引用：文件 + 内容哈希 + 文件内定位。"""

    kind: SourceKind
    file: str
    sha256: str
    locator: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "file": self.file, "sha256": self.sha256, "locator": self.locator}


@dataclass
class Pin:
    """器件物理引脚。

    ``physical_pin`` 一律为 PST 网表导出的原始引脚标识（BGA 球号 / 引脚号）。
    ``raw_pin_number`` 保留 pstchip 中未解析的 PIN_NUMBER 原文（可能是多分区元组）。
    """

    id: str  # 稳定 ID：<refdes>.<physical_pin>
    refdes: str
    physical_pin: str
    pin_name: str | None = None
    pin_name_source: Literal["pstxnet", "pstchip", "none"] = "none"
    pin_use: str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    net: str | None = None
    is_no_connect: bool = False
    raw_pin_number: str | None = None
    sections: list[int] = field(default_factory=list)
    x: int | None = None
    y: int | None = None
    evidence: list[SourceRef] = field(default_factory=list)

    @property
    def name(self) -> str | None:
        return self.pin_name

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "refdes": self.refdes,
            "physical_pin": self.physical_pin,
            "pin_name": self.pin_name,
            "pin_name_source": self.pin_name_source,
            "pin_use": self.pin_use,
            "properties": dict(sorted(self.properties.items())),
            "net": self.net,
            "is_no_connect": self.is_no_connect,
            "raw_pin_number": self.raw_pin_number,
            "sections": self.sections,
            "x": self.x,
            "y": self.y,
            "evidence": [e.to_json() for e in self.evidence],
        }


@dataclass
class SectionRef:
    """多单元/多分区器件的一个 section（PSTXPRT 的 SECTION_NUMBER 块）。"""

    number: int
    section: str | None = None
    instance_name: str | None = None
    p_path: str | None = None
    c_path: str | None = None
    prim_file: str | None = None
    properties: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "section": self.section,
            "instance_name": self.instance_name,
            "p_path": self.p_path,
            "c_path": self.c_path,
            "prim_file": self.prim_file,
            "properties": dict(sorted(self.properties.items())),
        }


@dataclass
class Component:
    """器件实例。"""

    refdes: str
    primitive: str | None = None
    part_name: str | None = None
    value: str | None = None
    footprint: str | None = None
    category: str | None = None  # 由位号前缀派生的启发式分类
    category_source: Literal["refdes_prefix", "none"] = "none"
    properties: dict[str, str] = field(default_factory=dict)
    sections: list[SectionRef] = field(default_factory=list)
    pins: dict[str, Pin] = field(default_factory=dict)  # key = physical_pin
    pages: list[str] = field(default_factory=list)  # 来自 XML
    xml_instances: list[dict[str, Any]] = field(default_factory=list)
    xml_props: dict[str, str] = field(default_factory=dict)  # 来自 XML 的属性（符号库/实例）
    evidence: list[SourceRef] = field(default_factory=list)
    bom: list[dict[str, Any]] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.refdes

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.refdes,
            "refdes": self.refdes,
            "primitive": self.primitive,
            "part_name": self.part_name,
            "value": self.value,
            "footprint": self.footprint,
            "category": self.category,
            "category_source": self.category_source,
            "properties": dict(sorted(self.properties.items())),
            "sections": [s.to_json() for s in self.sections],
            "pins": {k: v.to_json() for k, v in sorted(self.pins.items())},
            "pages": self.pages,
            "xml_instances": self.xml_instances,
            "xml_props": dict(sorted(self.xml_props.items())),
            "bom": self.bom,
            "evidence": [e.to_json() for e in self.evidence],
        }


@dataclass
class NetNode:
    """网络上的一个连接节点（器件 + 物理引脚）。"""

    refdes: str
    physical_pin: str
    pin_name: str | None = None

    @property
    def id(self) -> str:
        return f"{self.refdes}.{self.physical_pin}"

    def to_json(self) -> dict[str, Any]:
        return {"refdes": self.refdes, "physical_pin": self.physical_pin, "pin_name": self.pin_name}


@dataclass
class Net:
    """电气网络。``is_pseudo`` 为 True 表示 PSTWRITER 导出的非真实网络（NC 汇集桶）。"""

    name: str
    nodes: list[NetNode] = field(default_factory=list)
    is_pseudo: bool = False
    pseudo_reason: str | None = None
    aliases: list[str] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)
    evidence: list[SourceRef] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.name

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "is_pseudo": self.is_pseudo,
            "pseudo_reason": self.pseudo_reason,
            "aliases": self.aliases,
            "pages": self.pages,
            "nodes": [n.to_json() for n in self.nodes],
            "evidence": [e.to_json() for e in self.evidence],
        }


@dataclass
class Page:
    """原理图页面（来自 Capture XML）。"""

    index: int  # 1-based 文档顺序
    name: str
    title_properties: dict[str, str] = field(default_factory=dict)
    component_refdes: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "title_properties": dict(sorted(self.title_properties.items())),
            "component_refdes": self.component_refdes,
            "aliases": self.aliases,
        }


@dataclass
class BomLine:
    """BOM 行（一条记录可对应多个位号）。"""

    index: int
    raw: dict[str, str]
    refdes: list[str] = field(default_factory=list)
    mpn: str | None = None
    description: str | None = None
    footprint: str | None = None
    manufacturer: str | None = None
    quantity: str | None = None
    remarks: str | None = None
    assembly_state: str | None = None  # 明确 / DNP / 未知
    assembly_evidence: str | None = None
    matched_refdes: list[str] = field(default_factory=list)
    unmatched_refdes: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "refdes": self.refdes,
            "mpn": self.mpn,
            "description": self.description,
            "footprint": self.footprint,
            "manufacturer": self.manufacturer,
            "quantity": self.quantity,
            "remarks": self.remarks,
            "assembly_state": self.assembly_state,
            "assembly_evidence": self.assembly_evidence,
            "matched_refdes_count": len(self.matched_refdes),
            "unmatched_refdes": self.unmatched_refdes,
            "diagnostics": self.diagnostics,
            "raw": self.raw,
        }


@dataclass
class ParseIssue:
    """解析问题记录。"""

    level: IssueLevel
    code: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"level": self.level, "code": self.code, "message": self.message, "context": self.context}


@dataclass
class Design:
    """一次解析得到的完整设计（Circuit Graph 的数据来源）。"""

    design_id: str
    schema_version: str = SCHEMA_VERSION
    sources: list[SourceRef] = field(default_factory=list)
    components: dict[str, Component] = field(default_factory=dict)
    nets: dict[str, Net] = field(default_factory=dict)
    pages: list[Page] = field(default_factory=list)
    bom_lines: list[BomLine] = field(default_factory=list)
    statistics: dict[str, Any] = field(default_factory=dict)
    issues: list[ParseIssue] = field(default_factory=list)
    unresolved: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    # ---- 便捷访问 ----
    @property
    def real_nets(self) -> dict[str, Net]:
        return {k: v for k, v in self.nets.items() if not v.is_pseudo}

    def component(self, refdes: str) -> Component | None:
        return self.components.get(refdes) or self.components.get(refdes.upper())

    def net(self, name: str) -> Net | None:
        return self.nets.get(name) or self.nets.get(name.upper())

    def add_issue(self, level: IssueLevel, code: str, message: str, **context: Any) -> None:
        self.issues.append(ParseIssue(level=level, code=code, message=message, context=context))

    def issue_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {"error": 0, "warning": 0, "info": 0}
        for issue in self.issues:
            counts[issue.level] = counts.get(issue.level, 0) + 1
        return counts

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "design_id": self.design_id,
            "statistics": self.statistics,
            "sources": [s.to_json() for s in self.sources],
            "pages": [p.to_json() for p in self.pages],
            "components": {k: v.to_json() for k, v in sorted(self.components.items())},
            "nets": {k: v.to_json() for k, v in sorted(self.nets.items())},
            "bom_lines": [b.to_json() for b in self.bom_lines],
            "issues": [i.to_json() for i in self.issues],
            "unresolved": self.unresolved,
        }


def normalize_key(text: str) -> str:
    """检索用归一化：仅用于查询匹配，不改变规范值。"""

    return text.strip().upper()


def iter_pins(components: Iterable[Component]) -> Iterable[Pin]:
    for comp in components:
        yield from comp.pins.values()
