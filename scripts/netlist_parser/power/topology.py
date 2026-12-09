"""电源树**草稿**生成：把候选线索整理成一份结构化的 PROPOSED 草案。

草稿的定位（对应 AGENTS.md 7.2 步骤 A/B）：

* 只做结构性整理，不宣告任何已验证结论；
* 每个节点、每条边都带证据链，且一律标记 ``PROPOSED``；
* 开关电源的 SW/LX 节点不会被当成电源轨，而是沿着可能的串联元件
  （电感/磁珠/0Ω）继续追一层，并把该步标注为"结构推断，待手册确认"；
* 无法判断的内容进入 ``unresolved``。

Agent 拿到草案后应逐个核对手册与原理结构，再修改状态并重新提交验证。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from ..model.assembly import STATE_NOT_PLACED, design_assembly_states
from ..model.circuit_graph import CircuitGraph, is_dnp, is_ground_like
from ..model.schema import Design
from .candidates import PowerCandidateReport, collect_candidates
from .schema import (
    Load,
    PinRef,
    PowerEdge,
    PowerNode,
    PowerSource,
    PowerTree,
    Rail,
    Stage,
    VoltageClaim,
)
from .verifier import make_evidence

EXTERNAL_INPUT_HINTS = ("VCC_IN", "VBUS", "VBAT", "VIN", "DC_IN", "VIN_MAIN", "PWR_IN", "EXT")
PASS_ELEMENT_HINTS = ("FB", "L", "R")

STAGE_KIND_BY_HINT = (
    (r"LDO|AMS1117|XC6", "ldo"),
    (r"BUCK|DCDC|DC-DC|STEP-?DOWN|降压|SCT|TPS|MP2|SY8|RT5|LMR", "buck"),
    (r"BOOST|升压", "boost"),
    (r"LOAD.?SWITCH|负载开关", "load_switch"),
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _kind_from_source(source: str) -> str:
    """把候选证据的 source 字符串映射到证据种类。"""

    text = (source or "").lower()
    for token, kind in (
        ("datasheet", "datasheet"),
        ("pstxnet", "pstxnet"),
        ("pstxprt", "pstxprt"),
        ("pstchip", "pstchip"),
        ("xml", "xml"),
        ("bom", "bom"),
    ):
        if token in text:
            return kind
    return "analysis"


def _voltage_from_hint(rail_label: str, hint: float | None, source_text: str | None) -> VoltageClaim | None:
    if hint is None:
        return None
    return VoltageClaim(
        nominal_v=hint,
        source="name_hint",
        detail=f"来自网络命名推断（{source_text}），未经数据手册核实",
    )


def _stage_kind(component, keyword_hits: list[str]) -> str:
    blob = " ".join(
        filter(
            None,
            [
                component.part_name or "",
                component.value or "",
                component.primitive or "",
                component.xml_props.get("symbol.Tag") or "",
                component.xml_props.get("symbol.Description") or "",
            ],
        )
    ).upper()
    for pattern, kind in STAGE_KIND_BY_HINT:
        if re.search(pattern, blob):
            return kind
    return "unknown"


def _pass_elements_on_net(graph: CircuitGraph, net_name: str) -> list[dict[str, Any]]:
    """在网络上查找可能把电源引导到另一网络的串联元件（电感/磁珠/0Ω）。"""

    net = graph.design.nets.get(net_name)
    if net is None:
        return []
    out: list[dict[str, Any]] = []
    for node in net.nodes:
        component = graph.design.components.get(node.refdes)
        if component is None:
            continue
        if not node.refdes.upper().startswith(PASS_ELEMENT_HINTS):
            continue
        other_nets = [
            p.net
            for p in component.pins.values()
            if p.net and p.net != net_name and not is_ground_like(p.net or "")
        ]
        if len(other_nets) == 1:
            out.append(
                {
                    "refdes": node.refdes,
                    "value": component.value,
                    "from_net": net_name,
                    "to_net": other_nets[0],
                    "dnp": design_assembly_states(graph.design)[node.refdes].state == STATE_NOT_PLACED,
                }
            )
    return out


def draft_from_candidates(
    design: Design,
    graph: CircuitGraph,
    candidates: PowerCandidateReport | None = None,
) -> PowerTree:
    candidates = candidates or collect_candidates(graph)
    tree = PowerTree(design_id=design.design_id, generated_at=_now())
    tree.source_manifest = [s.to_json() for s in design.sources]

    candidate_rails = {c.id: c for c in candidates.rails}
    regulator_ids = {c.id for c in candidates.regulators}

    # ---------------- 电源轨 ----------------
    for candidate in candidates.rails:
        rail = Rail(
            id=f"rail:{candidate.id}",
            net=candidate.id,
            voltage=_voltage_from_hint(candidate.id, candidate.voltage_hint_v, candidate.voltage_hint_source),
            status="PROPOSED",
            evidence=[
                make_evidence(
                    design,
                    "pstxnet",
                    f"网络 {candidate.id} 有 {candidate.details.get('node_count')} 个连接节点",
                    refdes=None,
                    net=candidate.id,
                ),
                *[
                    make_evidence(
                        design,
                        "analysis",
                        item.detail,
                        strength=item.strength,  # type: ignore[arg-type]
                        net=candidate.id,
                    )
                    for item in candidate.evidence
                ],
            ],
            notes=["草案状态：尚未经数据手册确认供电方向与电压"],
        )
        tree.rails.append(rail)

    # ---------------- 稳压器级 ----------------
    for candidate in candidates.regulators:
        component = design.components[candidate.id]
        roles = candidate.details.get("pin_roles", {})
        kind = _stage_kind(component, [])

        def first_net(role: str) -> tuple[str | None, str | None]:
            for item in roles.get(role, []):
                if item.get("net") and item["net"] in design.nets and not design.nets[item["net"]].is_pseudo:
                    return item["net"], item["physical_pin"]
            return None, None

        input_net, input_pin = first_net("input")
        output_net, output_pin = first_net("output")
        output_pin_name = next(
            (item.get("pin_name") or "" for item in roles.get("output", []) if item.get("net") == output_net),
            "",
        )
        control_pins: list[PinRef] = []
        for role in ("enable", "feedback", "power_good", "boot", "compensation", "internal_supply"):
            for item in roles.get(role, []):
                control_pins.append(
                    PinRef(
                        refdes=candidate.id,
                        pin=item["physical_pin"],
                        net=item["net"],
                        role=role,
                        note=f"引脚名线索：{item['pin_name']}",
                    )
                )

        # 开关电源：输出脚往往是 SW/LX 开关节点，需要沿串联元件再追一层。
        # 判定依据是**引脚名**（SW/LX 是开关节点），而不是网络名，
        # 因为网络名可能带前缀（如 SGM61020_SW）。
        is_switch_output = bool(output_pin_name) and bool(
            re.search(r"^(SW|SW\d|LX|DCDC_OUT)$", output_pin_name.upper())
        )
        resolved_output = output_net
        output_node_id: str | None = None
        follow_notes: list[str] = []
        if output_net and is_switch_output:
            node_id = f"node:{output_net}"
            tree.nodes.append(
                PowerNode(
                    id=node_id,
                    net=output_net,
                    kind="switch_node",
                    status="PROPOSED",
                    evidence=[
                        make_evidence(
                            design,
                            "pstxnet",
                            f"{candidate.id} 的开关输出脚位于网络 {output_net}",
                            refdes=candidate.id,
                            net=output_net,
                        )
                    ],
                )
            )
            output_node_id = node_id
            follow = _pass_elements_on_net(graph, output_net)
            if follow:
                element = follow[0]
                resolved_output = element["to_net"]
                follow_notes.append(
                    f"输出脚位于开关节点 {output_net}，沿串联元件 {element['refdes']}"
                    f"（{element['value']}）追到 {resolved_output}；该步为结构推断，需手册确认"
                )
                element_pin = next(
                    (p for p, pin in design.components[element["refdes"]].pins.items() if pin.net == output_net),
                    "",
                )
                tree.edges.append(
                    PowerEdge(
                        id=f"edge:{output_net}->{resolved_output}@{element['refdes']}",
                        from_id=node_id,
                        to_id=f"rail:{resolved_output}",
                        via=element["refdes"],
                        pins=[
                            PinRef(
                                refdes=element["refdes"],
                                pin=element_pin,
                                net=output_net,
                                role="input",
                                note=f"握手网络 {output_net}",
                            )
                        ],
                        status="PROPOSED",
                        evidence=[
                            make_evidence(
                                design,
                                "pstxnet",
                                f"{element['refdes']} 同时连接 {output_net} 与 {resolved_output}",
                                refdes=element["refdes"],
                                net=resolved_output,
                            )
                        ],
                        notes=(
                            [f"{element['refdes']} 未列入焊接 BOM（未贴装），该边不能视为导通"]
                            if element["dnp"]
                            else []
                        ),
                    )
                )
            else:
                follow_notes.append(
                    f"输出脚位于开关节点 {output_net}，但未在该网络上找到明确的电感/磁珠/0Ω 串联元件，"
                    "输出轨待人工确认"
                )
                resolved_output = None

        stage = Stage(
            id=f"stage:{candidate.id}",
            refdes=candidate.id,
            kind=kind,
            input_rail=f"rail:{input_net}" if input_net else None,
            # 开关型输出的即时电气节点是 SW/LX 开关节点，不是电源轨
            output_rail=(output_node_id or f"rail:{resolved_output}") if (output_node_id or resolved_output) else None,
            control_pins=control_pins,
            status="PROPOSED",
            evidence=[
                *[
                    make_evidence(
                        design,
                        "analysis",
                        item.detail,
                        strength=item.strength,  # type: ignore[arg-type]
                        refdes=candidate.id,
                    )
                    for item in candidate.evidence
                ]
            ],
            notes=[
                "器件类型来自型号关键词/引脚线索，未由手册确认" if kind == "unknown" else "",
                *follow_notes,
            ],
        )
        stage.notes = [n for n in stage.notes if n]
        tree.stages.append(stage)

        if input_net and output_net:
            tree.edges.append(
                PowerEdge(
                    id=f"edge:{input_net}->{output_net}@{candidate.id}",
                    from_id=f"rail:{input_net}" if input_net in candidate_rails else f"net:{input_net}",
                    to_id=output_node_id or f"rail:{output_net}",
                    via=candidate.id,
                    pins=[
                        PinRef(refdes=candidate.id, pin=input_pin or "", net=input_net, role="input"),
                        PinRef(refdes=candidate.id, pin=output_pin or "", net=output_net, role="output"),
                    ],
                    status="PROPOSED",
                    evidence=[
                        make_evidence(
                            design,
                            "pstxnet",
                            f"{candidate.id} 的输入脚在 {input_net}、输出脚在 {output_net}",
                            refdes=candidate.id,
                        )
                    ],
                    notes=["供电方向来自引脚名线索，必须用手册确认后才能升级为 VERIFIED"],
                )
            )

    # ---------------- 外部输入 ----------------
    produced_rails = {edge.to_id for edge in tree.edges if edge.to_id.startswith("rail:")}
    produced_rails |= {
        stage.output_rail for stage in tree.stages if (stage.output_rail or "").startswith("rail:")
    }
    for rail in list(tree.rails):
        if rail.id in produced_rails:
            continue
        upper = rail.net.upper()
        if not any(hint in upper for hint in EXTERNAL_INPUT_HINTS):
            continue
        tree.sources.append(
            PowerSource(
                id=f"source:{rail.net}",
                net=rail.net,
                kind="external_input",
                voltage=rail.voltage,
                status="PROPOSED",
                evidence=[
                    make_evidence(
                        design,
                        "analysis",
                        f"{rail.net} 未被任何稳压器级声明为输出，且名称符合外部输入线索",
                        net=rail.net,
                        strength="heuristic",
                    )
                ],
                notes=["外部输入判定来自结构（无上游）与命名线索，需人工确认接口/保护器件"],
            )
        )

    # ---------------- 负载 ----------------
    rail_nets = {rail.net: rail.id for rail in tree.rails}
    for candidate in candidates.load_pins:
        details = candidate.details
        net = details["net"]
        tree.loads.append(
            Load(
                id=f"load:{details['refdes']}.{details['physical_pin']}",
                refdes=details["refdes"],
                pin=details["physical_pin"],
                net=net,
                rail=rail_nets.get(net),
                status="PROPOSED",
                evidence=[
                    make_evidence(
                        design,
                        _kind_from_source(e.source),
                        e.detail,
                        strength=e.strength,  # type: ignore[arg-type]
                        refdes=details["refdes"],
                        net=net,
                        pin=details["physical_pin"],
                    )
                    for e in candidate.evidence
                ],
            )
        )

    # ---------------- 待确认清单 ----------------
    unresolved: list[dict[str, Any]] = []
    for rail in tree.rails:
        if rail.voltage is None:
            unresolved.append(
                {
                    "kind": "rail_voltage_unknown",
                    "subject": rail.net,
                    "question": f"电源轨 {rail.net} 的实际电压是多少？来源是什么？",
                    "blocking_evidence": "网表与 XML 均未给出电压；需要数据手册或设计需求文档",
                }
            )
    for stage in tree.stages:
        if stage.kind == "unknown":
            unresolved.append(
                {
                    "kind": "device_kind_unknown",
                    "subject": stage.refdes,
                    "question": f"{stage.refdes} 是否为电源变换器件？输入输出脚分别是哪些？",
                    "blocking_evidence": "型号关键词与引脚名不足以确认器件功能，需要数据手册",
                }
            )
        if stage.input_rail is None or stage.output_rail is None:
            unresolved.append(
                {
                    "kind": "stage_rails_incomplete",
                    "subject": stage.refdes,
                    "question": f"{stage.refdes} 的输入/输出轨未能从网表结构确定",
                    "blocking_evidence": "缺少明确的输入/输出引脚线索，或输出经开关节点未闭合",
                }
            )
    for candidate in candidates.dnp_components:
        unresolved.append(
            {
                "kind": "dnp_assembly_state",
                "subject": candidate.id,
                "question": f"{candidate.id} 是否实际贴装？（影响串联通路是否导通）",
                "blocking_evidence": "只有原理图命名的 DNP 线索，缺少装配图/制造 BOM",
            }
        )
    tree.unresolved = unresolved
    tree.warnings = [
        "本文件是 PROPOSED 草案：所有节点与边都必须经数据手册/人工确认后才能升级为 VERIFIED。",
        "未连接引脚汇集网（伪网络）未被纳入任何电源节点。",
    ]
    return tree
