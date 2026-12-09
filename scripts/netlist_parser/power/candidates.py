"""候选电源网络与电源器件识别（只提供线索，不构成电源树结论）。

每一项候选都带可追溯证据（规则码 + 具体命中内容 + 来源），
并按证据强度分为：

* ``structural``  结构事实（引脚连接、器件属性、器件封装等来自 DAT/XML 的确定性数据）
* ``name_hint``   命名约定（网络名/引脚名/位号的命名习惯）
* ``heuristic``   经验规则（器件型号关键词等）

电压值只给出 ``name_hint`` 级推断，必须经数据手册核实后才能作为结论。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..model.assembly import STATE_NOT_PLACED, design_assembly_states
from ..model.circuit_graph import CircuitGraph, dnp_reasons, is_dnp, is_ground_like

#: 电源网络名线索（前缀/整词）
RAIL_NAME_PATTERNS = (
    r"^VCC(_|$)",
    r"^VDD(_|$)",
    r"^AVDD",
    r"^DVDD",
    r"^VDDIO",
    r"^VDDA?(_|$)",
    r"^VBAT",
    r"^VBUS",
    r"^VIN(_|$)",
    r"^VOUT",
    r"^V_\d",
    r"^\+?\d+V\d*$",
    r"^\d+V\d+",
    r"^P\d+V\d+",
    r"^V\d+P\d+",
    r"^RAIL",
    r"^PWR",
    r"^VCORE",
    r"^VSYS",
    r"^VM$",
)

#: 明确是信号/控制而非电源轨的名字，避免误报
NON_RAIL_PATTERNS = (
    r"^N\d+$",           # PSTWRITER 自动命名网络
    r"_EN$",
    r"_ENn$",
    r"_FB$",
    r"_SW$",
    r"_PG$",
    r"_BOOT$",
    r"_RST",
    r"_CLK$",
    r"_INT",
    r"_CS",
    r"_TX",
    r"_RX",
    r"^SW$",
    r"^NC$",
)

#: 电源管理器件型号/描述关键词（启发式）
REGULATOR_KEYWORDS = (
    "LDO",
    "DCDC",
    "DC-DC",
    "BUCK",
    "BOOST",
    "PMIC",
    "REGULATOR",
    "CONVERTER",
    "稳压",
    "降压",
    "升压",
    "电源管理",
    "SGM",
    "SCT",
    "TPS",
    "MP2",
    "MP1",
    "RT5",
    "RT8",
    "AMS1117",
    "XC6",
    "SY8",
)

#: 稳压器引脚名线索 → 角色。顺序重要：接地类必须先于其它角色判定，
#: 否则 ``PGND_1`` 会被 ``^PG`` 误判为 power_good。
REGULATOR_PIN_ROLES = {
    "ground": (r"^GND", r"^AGND", r"^PGND", r"^EP$", r"^VSS", r"^EGND", r"^DGND"),
    "input": (
        r"^VIN",
        r"^VIN_",
        r"^VIN\d",
        r"^VCC$",
        r"^VDD$",
        r"^IN$",
        r"^VBAT",
        r"^PVIN",
        r"^VIN[A-Z0-9_]*$",
        r"^DCDC_IN",
    ),
    "output": (
        r"^VOUT",
        r"^SW$",
        r"^SW\d$",
        r"^LX$",
        r"^VO$",
        r"^OUT$",
        r"^VOUT[0-9_]*$",
        r"^DCDC_OUT",
    ),
    "enable": (r"^EN", r"^EN_", r"^SHDN", r"^RUN", r"^ON$"),
    "feedback": (r"^FB", r"^FB_", r"^VFB", r"^ADJ"),
    "power_good": (r"^PG$", r"^PG_", r"^PGOOD", r"^PWRGD"),
    "boot": (r"^BOOT", r"^BST", r"^BS$"),
    "compensation": (r"^COMP", r"^ITH", r"^CC$"),
    "frequency": (r"^RT$", r"^FREQ", r"^SYNC", r"^FSW"),
    "current_limit": (r"^ILIM", r"^ISENSE", r"^CS$", r"^CSN", r"^CSP"),
    "soft_start": (r"^SS$", r"^SS_", r"^TRK"),
    "internal_supply": (r"^DCDC_LP", r"^VDD_SOC", r"^VDDCORE", r"^VCORE", r"^VDD_DCDC"),
}

#: 开关节点类引脚：命中即提示该器件可能与开关电源有关（不代表它一定是电源器件）
SWITCHING_PIN_PATTERNS = (r"^SW$", r"^SW\d$", r"^LX$", r"^DCDC_[A-Z]+", r"^BST$", r"^BOOT")

#: 可能作为串联通路的位号前缀（电容默认排除，见 AGENTS.md 6.3）
SERIES_ELEMENT_PREFIXES = ("FB", "FL", "F", "L", "R", "JP", "SW", "Q", "D")

#: 负载供电引脚名线索
LOAD_PIN_PATTERNS = (
    r"^VDD",
    r"^VCC",
    r"^AVDD",
    r"^DVDD",
    r"^VDDIO",
    r"^VDDA",
    r"^VBAT",
    r"^VIN$",
    r"^VIN_",
    r"^V_",
    r"^VBUS",
    r"^VANA",
    r"^VDDPHY",
    r"^VDDUSB",
    r"^PLL_?VDD",
    r"^IOVDD",
    r"^VDDIO",
)

VOLTAGE_DECIMAL = re.compile(r"(?<![A-Z0-9.])(\d+)\.(\d+)V(?![A-Z0-9])", re.IGNORECASE)
VOLTAGE_TOKEN = re.compile(r"(?<![\d.])(\d+)P(\d+)(?!\d)")
VOLTAGE_INLINE = re.compile(r"(?<![A-Z0-9.])(\d{1,2})V(\d)?(?![A-Z0-9])", re.IGNORECASE)


@dataclass
class Evidence:
    code: str
    detail: str
    source: str
    strength: str = "structural"

    def to_json(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail, "source": self.source, "strength": self.strength}


@dataclass
class Candidate:
    id: str
    kind: str
    label: str
    evidence: list[Evidence] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    voltage_hint_v: float | None = None
    voltage_hint_source: str | None = None

    @property
    def strengths(self) -> list[str]:
        return sorted({e.strength for e in self.evidence})

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "strengths": self.strengths,
            "voltage_hint_v": self.voltage_hint_v,
            "voltage_hint_source": self.voltage_hint_source,
            "evidence": [e.to_json() for e in self.evidence],
            "details": self.details,
        }


@dataclass
class PowerCandidateReport:
    rails: list[Candidate] = field(default_factory=list)
    ground_nets: list[Candidate] = field(default_factory=list)
    regulators: list[Candidate] = field(default_factory=list)
    series_elements: list[Candidate] = field(default_factory=list)
    shunt_elements: list[Candidate] = field(default_factory=list)
    load_pins: list[Candidate] = field(default_factory=list)
    dnp_components: list[Candidate] = field(default_factory=list)
    statistics: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "generated_by": "netlist_parser.power.candidates",
            "authority": "CANDIDATE_ONLY_NOT_A_POWER_TREE",
            "statistics": self.statistics,
            "notes": self.notes,
            "rails": [c.to_json() for c in self.rails],
            "ground_nets": [c.to_json() for c in self.ground_nets],
            "regulators": [c.to_json() for c in self.regulators],
            "series_elements": [c.to_json() for c in self.series_elements],
            "shunt_elements": [c.to_json() for c in self.shunt_elements],
            "load_pins": [c.to_json() for c in self.load_pins],
            "dnp_components": [c.to_json() for c in self.dnp_components],
        }


def _parse_voltage_hint(name: str) -> tuple[float | None, str | None]:
    """从网络名推断电压（仅命名线索，未经验证）。"""

    m = VOLTAGE_DECIMAL.search(name)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}"), f"网络名 {name} 中的 {m.group(0)} 记号"
    m = VOLTAGE_TOKEN.search(name)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}"), f"网络名 {name} 中的 {m.group(0)} 记号"
    m = VOLTAGE_INLINE.search(name)
    if m:
        whole, frac = m.group(1), m.group(2)
        return float(f"{whole}.{frac}") if frac else float(whole), f"网络名 {name} 中的 {m.group(0)} 记号"
    return None, None


def _is_rail_name(name: str) -> bool:
    upper = name.upper()
    if any(re.search(p, upper) for p in NON_RAIL_PATTERNS):
        return False
    return any(re.search(p, upper) for p in RAIL_NAME_PATTERNS)


def _pin_role(pin_name: str | None) -> str | None:
    if not pin_name:
        return None
    upper = pin_name.upper()
    for role, patterns in REGULATOR_PIN_ROLES.items():
        for pattern in patterns:
            if re.search(pattern, upper):
                return role
    return None


def _regulator_keyword_hits(component) -> list[str]:
    hits: list[str] = []
    blobs = {
        "part_name": component.part_name or "",
        "value": component.value or "",
        "primitive": component.primitive or "",
        "xml_tag": component.xml_props.get("symbol.Tag", "") or "",
        "xml_mpn": component.xml_props.get("symbol.Manufacturer_Part_Number", "") or "",
        "xml_vender_footprint": component.xml_props.get("symbol.Vender Footprint", "") or "",
    }
    for source, text in blobs.items():
        upper = text.upper()
        for keyword in REGULATOR_KEYWORDS:
            if keyword.upper() in upper:
                hits.append(f"{source} 含关键词 {keyword}：{text[:80]}")
                break
    return hits


def _bom_mpn_index(design) -> dict[str, list[str]]:
    """位号 → BOM 中的型号列表（用于与符号库型号交叉核对）。"""

    index: dict[str, list[str]] = {}
    for line in design.bom_lines:
        if not line.mpn:
            continue
        for refdes in line.refdes:
            bucket = index.setdefault(refdes, [])
            if line.mpn not in bucket:
                bucket.append(line.mpn)
    return index


def collect_candidates(graph: CircuitGraph, dnp_prefix_hint: bool = True) -> PowerCandidateReport:
    design = graph.design
    report = PowerCandidateReport()

    load_pin_net_hits: dict[str, list[dict[str, Any]]] = {}

    # ---------------- 负载引脚 ----------------
    for refdes in sorted(design.components):
        component = design.components[refdes]
        for physical, pin in sorted(component.pins.items()):
            name = pin.pin_name
            if not name:
                continue
            if not any(re.search(p, name.upper()) for p in LOAD_PIN_PATTERNS):
                continue
            if not pin.net:
                continue
            net = design.nets.get(pin.net)
            if net is None or net.is_pseudo:
                continue
            candidate = Candidate(
                id=f"{refdes}.{physical}",
                kind="load_pin",
                label=f"{refdes}.{physical} ({name})",
                evidence=[
                    Evidence(
                        code="pin_name_matches_load_vocabulary",
                        detail=f"引脚名 {name} 命中供电引脚命名线索",
                        source="pstchip+pstxnet",
                        strength="name_hint",
                    ),
                    Evidence(
                        code="pin_on_real_net",
                        detail=f"该引脚在网表中连到网络 {pin.net}",
                        source="pstxnet",
                        strength="structural",
                    ),
                ],
                details={"refdes": refdes, "physical_pin": physical, "pin_name": name, "net": pin.net},
            )
            report.load_pins.append(candidate)
            load_pin_net_hits.setdefault(pin.net, []).append(
                {"refdes": refdes, "physical_pin": physical, "pin_name": name}
            )

    # ---------------- 电源轨候选 ----------------
    for net_name, net in sorted(design.nets.items()):
        if net.is_pseudo:
            continue
        evidence: list[Evidence] = []
        if _is_rail_name(net_name):
            evidence.append(
                Evidence(
                    code="rail_name_pattern",
                    detail=f"网络名 {net_name} 命中电源轨命名线索",
                    source="pstxnet",
                    strength="name_hint",
                )
            )
        if is_ground_like(net_name):
            report.ground_nets.append(
                Candidate(
                    id=net_name,
                    kind="ground_net",
                    label=net_name,
                    evidence=[
                        Evidence(
                            code="ground_name_pattern",
                            detail=f"网络名 {net_name} 命中接地命名线索",
                            source="pstxnet",
                            strength="name_hint",
                        ),
                        Evidence(
                            code="node_count",
                            detail=f"该网络有 {len(net.nodes)} 个连接节点",
                            source="pstxnet",
                            strength="structural",
                        ),
                    ],
                    details={"nodes": len(net.nodes), "pages": net.pages},
                )
            )
            continue
        hits = load_pin_net_hits.get(net_name, [])
        if hits:
            evidence.append(
                Evidence(
                    code="load_pins_on_net",
                    detail=f"{len(hits)} 个负载供电引脚连接到该网络",
                    source="pstxnet",
                    strength="structural",
                )
            )
        # 只有"命名线索"或"负载供电引脚"这类电源相关证据才能把网络列为电源轨候选；
        # 单纯的跨页/全局标签出现在几乎所有命名网络上，不能作为判据。
        if not evidence:
            continue
        if net.pages:
            evidence.append(
                Evidence(
                    code="net_label_placement",
                    detail=f"该网络名在页面 {', '.join(net.pages[:5])} 上作为全局符号/跨页连接出现",
                    source="xml",
                    strength="structural",
                )
            )
        voltage, voltage_source = _parse_voltage_hint(net_name)
        candidate = Candidate(
            id=net_name,
            kind="rail",
            label=net_name,
            evidence=evidence,
            voltage_hint_v=voltage,
            voltage_hint_source=voltage_source,
            details={
                "node_count": len(net.nodes),
                "components": sorted({n.refdes for n in net.nodes}),
                "load_pin_count": len(hits),
                "pages": net.pages,
                "aliases": net.aliases,
            },
        )
        report.rails.append(candidate)

    # ---------------- 稳压器候选 ----------------
    bom_mpn_by_refdes = _bom_mpn_index(design)
    for refdes in sorted(design.components):
        component = design.components[refdes]
        roles: dict[str, list[dict[str, Any]]] = {}
        for physical, pin in sorted(component.pins.items()):
            role = _pin_role(pin.pin_name)
            if role:
                roles.setdefault(role, []).append(
                    {"physical_pin": physical, "pin_name": pin.pin_name, "net": pin.net}
                )
        switching_pins = [
            {"physical_pin": physical, "pin_name": pin.pin_name, "net": pin.net}
            for physical, pin in sorted(component.pins.items())
            if pin.pin_name and any(re.search(p, pin.pin_name.upper()) for p in SWITCHING_PIN_PATTERNS)
        ]
        keyword_hits = _regulator_keyword_hits(component)
        has_vin_vout = "input" in roles and "output" in roles
        has_control = bool({"enable", "feedback"} & set(roles))
        if not (keyword_hits or (has_vin_vout and has_control) or switching_pins):
            continue
        evidence: list[Evidence] = []
        for hit in keyword_hits:
            evidence.append(
                Evidence(code="regulator_keyword", detail=hit, source="dat+xml", strength="heuristic")
            )
        if has_vin_vout:
            evidence.append(
                Evidence(
                    code="input_output_pins_present",
                    detail=(
                        f"引脚名线索同时给出输入脚 {[p['pin_name'] for p in roles['input']]} "
                        f"与输出脚 {[p['pin_name'] for p in roles['output']]}"
                    ),
                    source="pstchip",
                    strength="name_hint",
                )
            )
        if switching_pins:
            evidence.append(
                Evidence(
                    code="switching_node_pins",
                    detail=(
                        "存在开关节点类引脚：" + ", ".join(f"{p['pin_name']}({p['net']})" for p in switching_pins[:6])
                        + "；可能是开关电源器件，也可能是 MCU/PMIC 内部 DC-DC 的外围引脚，需按型号核实"
                    ),
                    source="pstchip",
                    strength="name_hint",
                )
            )
        power_in_pins = [
            {"physical_pin": physical, "pin_name": pin.pin_name, "net": pin.net}
            for physical, pin in sorted(component.pins.items())
            if pin.properties.get("xml_electrical_type") == "power_in"
        ]
        if power_in_pins:
            evidence.append(
                Evidence(
                    code="xml_pin_electrical_type_power_in",
                    detail=(
                        "XML 中该器件的 "
                        + ", ".join(f"{p['pin_name']}({p['net']})" for p in power_in_pins[:8])
                        + " 引脚被标为 power_in（库作者设置的电气类型，非命名推断）"
                    ),
                    source="xml",
                    strength="structural",
                )
            )
        if has_control:
            evidence.append(
                Evidence(
                    code="control_pins_present",
                    detail=f"存在控制/反馈引脚线索：{sorted(set(roles) & {'enable', 'feedback', 'power_good', 'boot'})}",
                    source="pstchip",
                    strength="name_hint",
                )
            )
        symbol_mpn = component.xml_props.get("symbol.Manufacturer_Part_Number")
        symbol_desc = component.xml_props.get("symbol.Description")
        symbol_datasheet = component.xml_props.get("symbol.Datasheet Link") or component.xml_props.get(
            "symbol.Datasheet"
        )
        if symbol_mpn:
            evidence.append(
                Evidence(
                    code="symbol_library_mpn",
                    detail=f"符号库记录的厂商型号为 {symbol_mpn}" + (f"（{symbol_desc}）" if symbol_desc else ""),
                    source="xml",
                    strength="structural",
                )
            )
        bom_mpns = sorted(bom_mpn_by_refdes.get(refdes, []))
        if symbol_mpn and bom_mpns and symbol_mpn.strip().upper() not in {m.strip().upper() for m in bom_mpns}:
            evidence.append(
                Evidence(
                    code="mpn_conflict_symbol_vs_bom",
                    detail=(
                        f"符号库型号 {symbol_mpn} 与 BOM/网表型号 {bom_mpns} 不一致；"
                        "必须核对实际贴装物料后再引用手册参数"
                    ),
                    source="xml+bom",
                    strength="structural",
                )
            )
        report.regulators.append(
            Candidate(
                id=refdes,
                kind="regulator",
                label=f"{refdes} [{component.part_name or component.primitive}]",
                evidence=evidence,
                details={
                    "refdes": refdes,
                    "part_name": component.part_name,
                    "value": component.value,
                    "footprint": component.footprint,
                    "category": component.category,
                    "pin_roles": {role: pins for role, pins in sorted(roles.items())},
                    "switching_pins": switching_pins,
                    "xml_tag": component.xml_props.get("symbol.Tag"),
                    "xml_mpn": symbol_mpn,
                    "xml_description": symbol_desc,
                    "xml_datasheet": symbol_datasheet,
                    "bom_mpn": bom_mpns,
                    "pages": component.pages,
                },
            )
        )

    # ---------------- 串联元件候选 ----------------
    for candidate in graph.all_series_candidates():
        refdes = candidate["refdes"]
        component = design.components[refdes]
        value = (component.value or "").strip()
        if not any(refdes.upper().startswith(prefix) for prefix in SERIES_ELEMENT_PREFIXES):
            # 电容/测试点/安装孔等并联或非电气元件不作为串联通路候选
            report.shunt_elements.append(
                Candidate(
                    id=refdes,
                    kind="shunt_element",
                    label=f"{refdes} [{value or component.part_name}]",
                    evidence=[
                        Evidence(
                            code="shunt_branch_by_prefix",
                            detail=f"位号前缀 {refdes.upper()[:2]} 通常为并联支路或非电气元件，默认不作为串联通路",
                            source="netlist_parser.rule",
                            strength="heuristic",
                        ),
                        Evidence(
                            code="two_nets_on_component",
                            detail=f"该器件连接网络：{candidate['nets']}",
                            source="pstxnet",
                            strength="structural",
                        ),
                    ],
                    details={"nets": candidate["nets"], "value": component.value},
                )
            )
            continue
        evidence: list[Evidence] = [
            Evidence(
                code="two_nets_on_component",
                detail=f"该器件连接两个真实网络：{candidate['nets']}",
                source="pstxnet",
                strength="structural",
            )
        ]
        kind_detail = None
        if re.fullmatch(r"0[Rr]?", value):
            kind_detail = "0Ω 电阻"
            evidence.append(
                Evidence(
                    code="zero_ohm_value",
                    detail=f"VALUE={value}，符合 0Ω 电阻特征",
                    source="pstchip",
                    strength="structural",
                )
            )
        state = design_assembly_states(design).get(refdes)
        if state is not None and state.state == STATE_NOT_PLACED:
            evidence.append(
                Evidence(
                    code="not_placed",
                    detail="装配状态：" + "；".join(state.reasons),
                    source="bom" if state.strength == "structural" else "pstchip",
                    strength="structural" if state.strength == "structural" else "name_hint",
                )
            )
        if refdes.upper().startswith("FB"):
            kind_detail = kind_detail or "磁珠"
            evidence.append(
                Evidence(code="ferrite_bead_refdes", detail="位号前缀 FB", source="pstxprt", strength="name_hint")
            )
        if refdes.upper().startswith("F") and not refdes.upper().startswith("FB"):
            kind_detail = kind_detail or "保险丝"
            evidence.append(
                Evidence(code="fuse_refdes", detail="位号前缀 F", source="pstxprt", strength="name_hint")
            )
        if refdes.upper().startswith("L"):
            kind_detail = kind_detail or "电感"
            evidence.append(
                Evidence(code="inductor_refdes", detail="位号前缀 L", source="pstxprt", strength="name_hint")
            )
        if candidate.get("note"):
            evidence.append(
                Evidence(code="shunt_note", detail=candidate["note"], source="netlist_parser.rule", strength="heuristic")
            )
        report.series_elements.append(
            Candidate(
                id=refdes,
                kind="series_element",
                label=f"{refdes} [{value or component.part_name}]",
                evidence=evidence,
                details={"nets": candidate["nets"], "value": component.value, "element_kind": kind_detail},
            )
        )

    # ---------------- 未贴装器件（BOM 结构证据优先） ----------------
    if dnp_prefix_hint:
        states = design_assembly_states(design)
        for refdes in sorted(design.components):
            component = design.components[refdes]
            state = states[refdes]
            if state.state != STATE_NOT_PLACED:
                continue
            evidence: list[Evidence] = []
            for reason in state.reasons:
                evidence.append(
                    Evidence(
                        code="assembly_evidence",
                        detail=reason,
                        source="bom" if "BOM" in reason else "pstchip",
                        strength="structural" if state.strength == "structural" else "name_hint",
                    )
                )
            report.dnp_components.append(
                Candidate(
                    id=refdes,
                    kind="dnp_component",
                    label=f"{refdes} [{component.value or component.part_name}]",
                    evidence=evidence,
                    details={
                        "refdes": refdes,
                        "assembly_state": state.state,
                        "assembly_strength": state.strength,
                        "nets": graph.real_nets_of(refdes),
                    },
                )
            )

    report.statistics = {
        "rails": len(report.rails),
        "ground_nets": len(report.ground_nets),
        "regulators": len(report.regulators),
        "series_elements": len(report.series_elements),
        "shunt_elements": len(report.shunt_elements),
        "load_pins": len(report.load_pins),
        "dnp_components": len(report.dnp_components),
    }
    report.notes = [
        "本报告只是候选线索集合，不是电源树；供电方向必须由数据手册和原理结构进一步确认。",
        "电压值全部来自网络命名推断（name_hint），未经数据手册核实。",
        "DNP 标记来自原理图命名约定，BOM/装配图缺失时不能确认真实贴装状态。",
        "rail 候选只由电源相关证据触发（命名线索或负载供电引脚），跨页/全局标签仅作为附加证据。",
        "符号库型号与 BOM 型号不一致时同时保留两者，不自动采信任一方。",
    ]
    return report
