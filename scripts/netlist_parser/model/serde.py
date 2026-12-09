"""Design ↔ JSON 序列化回读。

``Design.to_json()`` 是交付物（``circuit.json``）的格式；本模块负责把它读回
内存对象，使查询命令不必重新解析原始文件。回读不改变任何事实，
并且要求 schema 版本一致，否则拒绝加载（避免跨版本静默误用）。
"""

from __future__ import annotations

from typing import Any

from .schema import (
    SCHEMA_VERSION,
    BomLine,
    Component,
    Design,
    Net,
    NetNode,
    Page,
    ParseIssue,
    Pin,
    SectionRef,
    SourceRef,
)


class SchemaVersionError(ValueError):
    """circuit.json 的 schema 版本与当前代码不一致。"""


def _source(data: dict[str, Any]) -> SourceRef:
    return SourceRef(
        kind=data.get("kind", "derived"),
        file=data.get("file", ""),
        sha256=data.get("sha256", ""),
        locator=data.get("locator"),
    )


def _pin(data: dict[str, Any]) -> Pin:
    return Pin(
        id=data["id"],
        refdes=data["refdes"],
        physical_pin=data["physical_pin"],
        pin_name=data.get("pin_name"),
        pin_name_source=data.get("pin_name_source", "none"),
        pin_use=data.get("pin_use"),
        properties=dict(data.get("properties") or {}),
        net=data.get("net"),
        is_no_connect=bool(data.get("is_no_connect")),
        raw_pin_number=data.get("raw_pin_number"),
        sections=list(data.get("sections") or []),
        x=data.get("x"),
        y=data.get("y"),
        evidence=[_source(e) for e in data.get("evidence") or []],
    )


def _component(data: dict[str, Any]) -> Component:
    component = Component(
        refdes=data["refdes"],
        primitive=data.get("primitive"),
        part_name=data.get("part_name"),
        value=data.get("value"),
        footprint=data.get("footprint"),
        category=data.get("category"),
        category_source=data.get("category_source", "none"),
        properties=dict(data.get("properties") or {}),
        pages=list(data.get("pages") or []),
        xml_instances=list(data.get("xml_instances") or []),
        xml_props=dict(data.get("xml_props") or {}),
        evidence=[_source(e) for e in data.get("evidence") or []],
    )
    for section in data.get("sections") or []:
        component.sections.append(
            SectionRef(
                number=section.get("number", 0),
                section=section.get("section"),
                instance_name=section.get("instance_name"),
                p_path=section.get("p_path"),
                c_path=section.get("c_path"),
                prim_file=section.get("prim_file"),
                properties=dict(section.get("properties") or {}),
            )
        )
    for physical, pin_data in (data.get("pins") or {}).items():
        component.pins[physical] = _pin(pin_data)
    return component


def _net(data: dict[str, Any]) -> Net:
    net = Net(
        name=data["name"],
        is_pseudo=bool(data.get("is_pseudo")),
        pseudo_reason=data.get("pseudo_reason"),
        aliases=list(data.get("aliases") or []),
        pages=list(data.get("pages") or []),
        evidence=[_source(e) for e in data.get("evidence") or []],
    )
    for node in data.get("nodes") or []:
        net.nodes.append(
            NetNode(
                refdes=node["refdes"],
                physical_pin=node["physical_pin"],
                pin_name=node.get("pin_name"),
            )
        )
    return net


def _bom_line(data: dict[str, Any]) -> BomLine:
    line = BomLine(
        index=data.get("index", 0),
        raw=dict(data.get("raw") or {}),
        refdes=list(data.get("refdes") or []),
        mpn=data.get("mpn"),
        description=data.get("description"),
        footprint=data.get("footprint"),
        manufacturer=data.get("manufacturer"),
        quantity=data.get("quantity"),
        remarks=data.get("remarks"),
        assembly_state=data.get("assembly_state"),
        assembly_evidence=data.get("assembly_evidence"),
    )
    line.unmatched_refdes = list(data.get("unmatched_refdes") or [])
    line.diagnostics = list(data.get("diagnostics") or [])
    return line


def design_from_json(data: dict[str, Any], allow_version_mismatch: bool = False) -> Design:
    version = data.get("schema_version")
    if version != SCHEMA_VERSION and not allow_version_mismatch:
        raise SchemaVersionError(
            f"circuit.json schema 版本 {version!r} 与当前 {SCHEMA_VERSION!r} 不一致；请重新执行 parse"
        )
    design = Design(design_id=data.get("design_id", "unknown"), schema_version=version)
    design.statistics = dict(data.get("statistics") or {})
    design.sources = [_source(s) for s in data.get("sources") or []]
    for page in data.get("pages") or []:
        design.pages.append(
            Page(
                index=page.get("index", 0),
                name=page.get("name", ""),
                title_properties=dict(page.get("title_properties") or {}),
                component_refdes=list(page.get("component_refdes") or []),
                aliases=list(page.get("aliases") or []),
            )
        )
    for refdes, component_data in (data.get("components") or {}).items():
        design.components[refdes] = _component(component_data)
    for name, net_data in (data.get("nets") or {}).items():
        design.nets[name] = _net(net_data)
    design.bom_lines = [_bom_line(b) for b in data.get("bom_lines") or []]
    design.issues = [
        ParseIssue(
            level=i.get("level", "info"),
            code=i.get("code", ""),
            message=i.get("message", ""),
            context=dict(i.get("context") or {}),
        )
        for i in data.get("issues") or []
    ]
    design.unresolved = dict(data.get("unresolved") or {})
    return design
