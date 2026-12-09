"""OrCAD Capture / Allegro PST DAT 三件套解析（pstxnet / pstxprt / pstchip）。

实现依据来自对真实 PSTWRITER 16.6.0 导出的逐行实测，而非假设格式：

* ``pstchip.dat`` 中一个 primitive 的 ``PIN_NUMBER`` 可能是**多分区元组**，
  形如 ``PIN_NUMBER='(A1,0,0,...)'``，槽位下标对应 PSTXPRT 的 ``SECTION_NUMBER``。
  只取第 1 槽会把 289 脚 BGA 的绝大多数引脚映射错。
* 引脚名可能带 ``#<物理脚>`` 去重后缀（同一网络名在同一符号内重复时）。
* 引脚属性键不固定：除 ``PINUSE`` 外还可能出现 ``INPUT_LOAD`` 等，
  硬编码 ``PINUSE`` 会静默丢脚。
* ``pstxnet.dat`` 会把所有未连接引脚汇入一个伪网络（本例名为 ``NC``）。
  它与真实网络的区别是**缺少原理图实例路径**（``C_SIGNAL``/网络路径不以 ``@`` 开头），
  因此判定基于结构证据而不是网络名字符串。

本模块只做确定性解析，不做任何电气语义推断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .cadence_semantics import classify_component
from ..model.schema import (
    SCHEMA_VERSION,
    Component,
    Design,
    Net,
    NetNode,
    Page,
    Pin,
    SectionRef,
    SourceRef,
)

# ---------------------------------------------------------------- 基础工具

_REFDES_PREFIX = re.compile(r"^([A-Za-z]+)")
_QUOTED = re.compile(r"'([^']*)'")
_P_PATH_PAGE = re.compile(r":page(\d+)_", re.IGNORECASE)


def _extract_p_path_pages(sections: list[SectionRef]) -> list[int]:
    pages: list[int] = []
    for section in sections:
        if not section.p_path:
            continue
        m = _P_PATH_PAGE.search(section.p_path)
        if m:
            num = int(m.group(1))
            if num not in pages:
                pages.append(num)
    return sorted(pages)


def _read_lines(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    return text.splitlines()


def _quoted(text: str) -> str | None:
    m = _QUOTED.search(text)
    return m.group(1) if m else None


def _prop(line: str) -> tuple[str, str] | None:
    """解析 ``KEY='value';`` / ``KEY='value',`` 形式的属性行。"""

    m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'(.*)'\s*[;,]?\s*$", line)
    if not m:
        return None
    return m.group(1), m.group(2)


def _sha256(path: Path) -> str:
    from hashlib import sha256

    h = sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 原始结构


@dataclass
class RawPin:
    label: str
    properties: dict[str, str] = field(default_factory=dict)
    line: int = 0

    @property
    def pin_number_tokens(self) -> list[str]:
        """PIN_NUMBER 原文按多分区元组拆开（单槽即单元素列表）。"""

        raw = self.properties.get("PIN_NUMBER", "")
        raw = raw.strip()
        if raw.startswith("(") and raw.endswith(")"):
            raw = raw[1:-1]
        return [t.strip() for t in raw.split(",")] if raw else []


@dataclass
class RawPrimitive:
    name: str
    pins: list[RawPin] = field(default_factory=list)
    body: dict[str, str] = field(default_factory=dict)
    line: int = 0


@dataclass
class RawSection:
    number: int
    instance_name: str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    line: int = 0


@dataclass
class RawPart:
    refdes: str
    primitive: str
    properties: dict[str, str] = field(default_factory=dict)
    sections: list[RawSection] = field(default_factory=list)
    line: int = 0


@dataclass
class RawNode:
    refdes: str
    physical_pin: str
    pin_names: list[str] = field(default_factory=list)
    instance_name: str | None = None
    line: int = 0


@dataclass
class RawNet:
    name: str
    instance_name: str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    nodes: list[RawNode] = field(default_factory=list)
    line: int = 0


@dataclass
class ParseCoverage:
    lines_total: int = 0
    lines_consumed: int = 0
    unparsed: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "lines_total": self.lines_total,
            "lines_consumed": self.lines_consumed,
            "unparsed_count": len(self.unparsed),
            "unparsed": self.unparsed[:200],
            "coverage_ratio": round(self.lines_consumed / self.lines_total, 4) if self.lines_total else 1.0,
        }


# ---------------------------------------------------------------- pstchip


def parse_pstchip(path: Path) -> tuple[dict[str, RawPrimitive], ParseCoverage, dict]:
    primitives: dict[str, RawPrimitive] = {}
    coverage = ParseCoverage()
    meta: dict[str, str] = {}
    lines = _read_lines(path)
    coverage.lines_total = len(lines)
    current: RawPrimitive | None = None
    section: str | None = None
    pin: RawPin | None = None

    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            coverage.lines_consumed += 1
            continue
        if line.startswith("{") and "PSTWRITER" in line:
            meta["pstwriter"] = line.strip("{} ").strip()
            coverage.lines_consumed += 1
            continue
        if line.startswith("FILE_TYPE"):
            meta["file_type"] = line
            coverage.lines_consumed += 1
            continue
        if line.startswith("END."):
            coverage.lines_consumed += 1
            continue
        if line.startswith("primitive"):
            name = _quoted(line)
            if name is None:
                coverage.unparsed.append({"line": idx, "text": raw})
                continue
            current = RawPrimitive(name=name, line=idx)
            primitives.setdefault(name, current)
            section, pin = None, None
            coverage.lines_consumed += 1
            continue
        if line in {"pin", "pin;"}:
            section, pin = "pin", None
            coverage.lines_consumed += 1
            continue
        if line.startswith("end_pin"):
            section, pin = None, None
            coverage.lines_consumed += 1
            continue
        if line in {"body", "body;"}:
            section, pin = "body", None
            coverage.lines_consumed += 1
            continue
        if line.startswith("end_body"):
            section = None
            coverage.lines_consumed += 1
            continue
        if line.startswith("end_primitive"):
            current, section, pin = None, None, None
            coverage.lines_consumed += 1
            continue
        if current is not None and section == "pin":
            label = _quoted(line)
            if label is not None and line.rstrip().endswith(":"):
                pin = RawPin(label=label, line=idx)
                current.pins.append(pin)
                coverage.lines_consumed += 1
                continue
            prop = _prop(line)
            if prop and pin is not None:
                pin.properties[prop[0]] = prop[1]
                coverage.lines_consumed += 1
                continue
        if current is not None and section == "body":
            prop = _prop(line)
            if prop:
                current.body[prop[0]] = prop[1]
                coverage.lines_consumed += 1
                continue
        coverage.unparsed.append({"line": idx, "text": raw})

    return primitives, coverage, meta


# ---------------------------------------------------------------- pstxprt


def parse_pstxprt(path: Path) -> tuple[dict[str, RawPart], dict, ParseCoverage, dict]:
    parts: dict[str, RawPart] = {}
    duplicates: list[str] = []
    coverage = ParseCoverage()
    directives: dict[str, str] = {}
    meta: dict[str, str] = {}
    lines = _read_lines(path)
    coverage.lines_total = len(lines)
    part: RawPart | None = None
    sec: RawSection | None = None
    in_directives = False
    expect_part_header = False

    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            coverage.lines_consumed += 1
            continue
        if line.startswith("{") and "PSTWRITER" in line:
            meta["pstwriter"] = line.strip("{} ").strip()
            coverage.lines_consumed += 1
            continue
        if line.startswith("FILE_TYPE"):
            meta["file_type"] = line
            coverage.lines_consumed += 1
            continue
        if line.startswith("DIRECTIVES"):
            in_directives = True
            coverage.lines_consumed += 1
            continue
        if line.startswith("END_DIRECTIVES"):
            in_directives = False
            coverage.lines_consumed += 1
            continue
        if in_directives:
            prop = _prop(line)
            if prop:
                directives[prop[0]] = prop[1]
                coverage.lines_consumed += 1
                continue
        if line == "PART_NAME":
            expect_part_header = True
            part, sec = None, None
            coverage.lines_consumed += 1
            continue
        if line.startswith("END."):
            coverage.lines_consumed += 1
            continue
        if expect_part_header:
            # 真实文件中出现的两种结尾：``R1 'PRIM':`` 与无属性块的 ``MTG1 'PRIM':;``
            m = re.match(r"^(\S+)\s+'(.*?)'\s*[:;]*\s*$", line)
            if m:
                refdes, primitive = m.group(1), m.group(2)
                part = RawPart(refdes=refdes, primitive=primitive, line=idx)
                if refdes in parts:
                    duplicates.append(refdes)
                parts[refdes] = part
                expect_part_header = False
                coverage.lines_consumed += 1
                continue
        if line.startswith("SECTION_NUMBER"):
            token = line.split(None, 1)[1].strip() if len(line.split(None, 1)) > 1 else "0"
            try:
                number = int(token)
            except ValueError:
                number = -1
            sec = RawSection(number=number, line=idx)
            if part is not None:
                part.sections.append(sec)
            coverage.lines_consumed += 1
            continue
        prop = _prop(line)
        if prop and sec is not None:
            sec.properties[prop[0]] = prop[1]
            coverage.lines_consumed += 1
            continue
        if prop and part is not None:
            part.properties[prop[0]] = prop[1]
            coverage.lines_consumed += 1
            continue
        if sec is not None and line.rstrip().endswith(":"):
            name = _quoted(line)
            if name is not None:
                sec.instance_name = name
                coverage.lines_consumed += 1
                continue
        coverage.unparsed.append({"line": idx, "text": raw})

    meta["directives"] = directives
    return parts, directives, coverage, meta


# ---------------------------------------------------------------- pstxnet


def parse_pstxnet(path: Path) -> tuple[dict[str, RawNet], ParseCoverage, dict]:
    nets: dict[str, RawNet] = {}
    order: list[str] = []
    coverage = ParseCoverage()
    meta: dict[str, str] = {}
    lines = _read_lines(path)
    coverage.lines_total = len(lines)
    net: RawNet | None = None
    node: RawNode | None = None
    expect_net_name = False
    declared_node_count: int | None = None

    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            coverage.lines_consumed += 1
            continue
        if line.startswith("{") and "PSTWRITER" in line:
            meta["pstwriter"] = line.strip("{} ").strip()
            coverage.lines_consumed += 1
            continue
        if line.startswith("FILE_TYPE"):
            meta["file_type"] = line
            coverage.lines_consumed += 1
            continue
        if line.startswith("END."):
            coverage.lines_consumed += 1
            continue
        if line == "NET_NAME":
            expect_net_name, net, node = True, None, None
            coverage.lines_consumed += 1
            continue
        if line.startswith("NODE_COUNT"):
            digits = re.findall(r"\d+", line)
            declared_node_count = int(digits[0]) if digits else None
            coverage.lines_consumed += 1
            continue
        if expect_net_name:
            name = _quoted(line)
            if name is not None:
                net = RawNet(name=name, line=idx)
                nets.setdefault(name, net)
                order.append(name)
                expect_net_name, node = False, None
                coverage.lines_consumed += 1
                continue
        if line.startswith("NODE_NAME"):
            rest = line[len("NODE_NAME"):].strip()
            fields = rest.split()
            if len(fields) >= 2 and net is not None:
                node = RawNode(refdes=fields[0], physical_pin=fields[1], line=idx)
                net.nodes.append(node)
                coverage.lines_consumed += 1
                continue
            coverage.unparsed.append({"line": idx, "text": raw})
            continue
        prop = _prop(line)
        if prop and node is None and net is not None:
            net.properties[prop[0]] = prop[1]
            coverage.lines_consumed += 1
            continue
        quoted = _quoted(line)
        if quoted is not None and line.rstrip().endswith((":", ":;", ";")):
            if node is None and net is not None:
                net.instance_name = quoted
            elif node is not None:
                stripped = line.rstrip()
                if stripped.endswith(":;") or stripped.endswith(":;"):
                    node.pin_names.append(quoted)
                elif node.instance_name is None:
                    node.instance_name = quoted
                else:
                    node.pin_names.append(quoted)
            coverage.lines_consumed += 1
            continue
        if quoted is not None and node is not None:
            node.pin_names.append(quoted)
            coverage.lines_consumed += 1
            continue
        coverage.unparsed.append({"line": idx, "text": raw})

    if declared_node_count is not None:
        meta["declared_node_count"] = declared_node_count
    meta["net_order"] = order
    return nets, coverage, meta


# ---------------------------------------------------------------- 伪网络判定


def _is_instance_path(value: str | None) -> bool:
    """原理图实例路径以 ``@`` 开头（``@<design>.<view>(<schematic>):...``）。"""

    return bool(value) and value.lstrip().startswith("@")


def classify_pseudo_net(net: RawNet) -> tuple[bool, str | None]:
    signals: list[str] = []
    if not _is_instance_path(net.instance_name):
        signals.append("net_instance_path_missing")
    c_signal = net.properties.get("C_SIGNAL")
    if c_signal is not None and not _is_instance_path(c_signal):
        signals.append("c_signal_path_missing")
    if signals:
        return True, "+".join(signals)
    return False, None


# ---------------------------------------------------------------- 汇编


def parse_design(
    netlist_path: Path | str,
    parts_path: Path | str,
    chip_path: Path | str | None = None,
    design_id: str | None = None,
) -> Design:
    """解析 PST DAT 三件套，返回统一 Design。"""

    netlist_path = Path(netlist_path)
    parts_path = Path(parts_path)

    nets_raw, net_cov, net_meta = parse_pstxnet(netlist_path)
    parts_raw, directives, part_cov, part_meta = parse_pstxprt(parts_path)

    primitives: dict[str, RawPrimitive] = {}
    chip_cov = ParseCoverage()
    chip_meta: dict = {}
    chip_path_obj: Path | None = None
    if chip_path is not None:
        chip_path_obj = Path(chip_path)
        if chip_path_obj.exists():
            primitives, chip_cov, chip_meta = parse_pstchip(chip_path_obj)

    design_id = design_id or directives.get("ROOT_DRAWING") or netlist_path.stem

    design = Design(design_id=design_id, schema_version=SCHEMA_VERSION)
    design.statistics = {
        "pstwriter": net_meta.get("pstwriter") or part_meta.get("pstwriter"),
        "post_time": directives.get("POST_TIME"),
        "source_tool": directives.get("SOURCE_TOOL"),
        "pst_version": directives.get("PST_VERSION"),
        "root_drawing": directives.get("ROOT_DRAWING"),
        "parsed_from": {
            "netlist": str(netlist_path),
            "parts": str(parts_path),
            "chip": str(chip_path_obj) if chip_path_obj else None,
        },
        "coverage": {
            "pstxnet": net_cov.to_json(),
            "pstxprt": part_cov.to_json(),
            "pstchip": chip_cov.to_json(),
        },
        "primitive_count": len(primitives),
        "parts_in_xprt": len(parts_raw),
        "nets_in_xnet": len(nets_raw),
    }

    def add_source(kind, path: Path) -> str:
        digest = _sha256(path)
        design.sources.append(SourceRef(kind=kind, file=path.name, sha256=digest, locator=str(path)))
        return digest

    net_hash = add_source("pstxnet", netlist_path)
    part_hash = add_source("pstxprt", parts_path)
    chip_hash = add_source("pstchip", chip_path_obj) if chip_path_obj and chip_path_obj.exists() else None

    # ---- 器件 ----
    for refdes, raw_part in parts_raw.items():
        primitive = primitives.get(raw_part.primitive)
        props: dict[str, str] = {}
        props.update(raw_part.properties)
        if primitive:
            props.update(primitive.body)
        component = Component(
            refdes=refdes,
            primitive=raw_part.primitive,
            part_name=props.get("PART_NAME"),
            value=props.get("VALUE"),
            footprint=props.get("JEDEC_TYPE"),
            properties=props,
            sections=[
                SectionRef(
                    number=s.number,
                    section=s.properties.get("SECTION"),
                    instance_name=s.instance_name,
                    p_path=s.properties.get("P_PATH"),
                    c_path=s.properties.get("C_PATH"),
                    prim_file=s.properties.get("PRIM_FILE"),
                    properties=dict(s.properties),
                )
                for s in raw_part.sections
            ],
            evidence=[
                SourceRef(kind="pstxprt", file=parts_path.name, sha256=part_hash, locator=f"line {raw_part.line}")
            ],
        )
        category, matched_token, cat_source = classify_component(
            refdes,
            primitive=raw_part.primitive,
            part_name=component.part_name,
        )
        if category:
            component.category = category
            component.category_source = cat_source
            component.properties.setdefault("refdes_prefix", matched_token)
        page_nums = _extract_p_path_pages(component.sections)
        if page_nums:
            component.pages = [f"page{num}" for num in page_nums]
        # 库引脚：按物理脚建立索引，并记录其所属 section 槽位
        if primitive:
            for raw_pin in primitive.pins:
                tokens = raw_pin.pin_number_tokens
                if not tokens:
                    design.add_issue(
                        "warning",
                        "pin_without_number",
                        f"库引脚 {raw_part.primitive}::{raw_pin.label} 缺少 PIN_NUMBER",
                        refdes=refdes,
                        line=raw_pin.line,
                    )
                    continue
                for slot, token in enumerate(tokens):
                    if token in {"0", ""} and len(tokens) > 1:
                        continue
                    sections = [slot + 1] if len(tokens) > 1 else []
                    pin = component.pins.get(token)
                    if pin is None:
                        pin = Pin(
                            id=f"{refdes}.{token}",
                            refdes=refdes,
                            physical_pin=token,
                            raw_pin_number=raw_pin.properties.get("PIN_NUMBER"),
                            sections=[],
                            evidence=[
                                SourceRef(
                                    kind="pstchip",
                                    file=chip_path_obj.name if chip_path_obj else "",
                                    sha256=chip_hash or "",
                                    locator=f"line {raw_pin.line}",
                                )
                            ],
                        )
                        component.pins[token] = pin
                    else:
                        design.add_issue(
                            "info",
                            "duplicate_physical_pin_in_library",
                            f"{refdes} 的物理脚 {token} 在库定义中出现多次",
                            refdes=refdes,
                            labels=[pin.pin_name, raw_pin.label],
                        )
                    if pin.pin_name is None:
                        pin.pin_name = raw_pin.label
                        pin.pin_name_source = "pstchip"
                    pin.pin_use = raw_pin.properties.get("PINUSE") or pin.pin_use
                    for key, value in raw_pin.properties.items():
                        if key in {"PIN_NUMBER"}:
                            continue
                        pin.properties.setdefault(key, value)
                    for sec_no in sections:
                        if sec_no not in pin.sections:
                            pin.sections.append(sec_no)
        design.components[refdes] = component

    # ---- 网络 ----
    pin_net_index: dict[str, dict[str, str]] = {}
    for name, raw_net in nets_raw.items():
        is_pseudo, reason = classify_pseudo_net(raw_net)
        net = Net(
            name=name,
            is_pseudo=is_pseudo,
            pseudo_reason=reason,
            evidence=[
                SourceRef(kind="pstxnet", file=netlist_path.name, sha256=net_hash, locator=f"line {raw_net.line}")
            ],
        )
        for raw_node in raw_net.nodes:
            pin_name = raw_node.pin_names[0] if raw_node.pin_names else None
            net.nodes.append(
                NetNode(refdes=raw_node.refdes, physical_pin=raw_node.physical_pin, pin_name=pin_name)
            )
            # 网表是本设计中 pin-net 连接的权威来源
            component = design.components.get(raw_node.refdes)
            if component is None:
                design.unresolved.setdefault("net_nodes_without_component", []).append(
                    {"net": name, "refdes": raw_node.refdes, "physical_pin": raw_node.physical_pin}
                )
                continue
            pin = component.pins.get(raw_node.physical_pin)
            if pin is None:
                pin = Pin(
                    id=f"{raw_node.refdes}.{raw_node.physical_pin}",
                    refdes=raw_node.refdes,
                    physical_pin=raw_node.physical_pin,
                    evidence=[
                        SourceRef(
                            kind="pstxnet",
                            file=netlist_path.name,
                            sha256=net_hash,
                            locator=f"line {raw_node.line}",
                        )
                    ],
                )
                component.pins[raw_node.physical_pin] = pin
                design.unresolved.setdefault("net_pins_missing_in_library", []).append(
                    {"net": name, "refdes": raw_node.refdes, "physical_pin": raw_node.physical_pin}
                )
            if pin.pin_name is None and pin_name is not None:
                pin.pin_name = pin_name
                pin.pin_name_source = "pstxnet"
            elif pin_name is not None and pin.pin_name != pin_name:
                design.add_issue(
                    "warning",
                    "pin_name_mismatch",
                    f"{raw_node.refdes}.{raw_node.physical_pin} 网表引脚名与库定义不一致",
                    net=name,
                    pstxnet_name=pin_name,
                    pstchip_name=pin.pin_name,
                )
            if pin.net is not None:
                design.add_issue(
                    "error",
                    "pin_on_multiple_nets",
                    f"{raw_node.refdes}.{raw_node.physical_pin} 同时出现在多个网络",
                    nets=[pin.net, name],
                )
            pin.net = name
            pin.is_no_connect = is_pseudo
            pin_net_index.setdefault(raw_node.refdes, {})[raw_node.physical_pin] = name
        design.nets[name] = net

    # ---- 基于 P_PATH 的页码兜底（有 Capture XML 时由 fuse_xml 覆盖） ----
    page_members: dict[int, list[str]] = {}
    for refdes, component in sorted(design.components.items()):
        for page_name in component.pages:
            if page_name.startswith("page") and page_name[4:].isdigit():
                page_members.setdefault(int(page_name[4:]), []).append(refdes)
    if page_members:
        design.pages = [
            Page(
                index=num,
                name=f"page{num}",
                title_properties={"source": "pstxprt_p_path"},
                component_refdes=refs,
            )
            for num, refs in sorted(page_members.items())
        ]
        for net in design.nets.values():
            if net.is_pseudo:
                continue
            seen_pages: list[str] = []
            for node in net.nodes:
                comp = design.components.get(node.refdes)
                if comp is None:
                    continue
                for page_name in comp.pages:
                    if page_name not in seen_pages:
                        seen_pages.append(page_name)
            net.pages = sorted(seen_pages, key=lambda p: int(p[4:]) if p.startswith("page") and p[4:].isdigit() else 0)

    # ---- 统计 ----
    real_nets = sum(1 for n in design.nets.values() if not n.is_pseudo)
    connected_pins = sum(len(n.nodes) for n in design.nets.values() if not n.is_pseudo)
    pseudo_pins = sum(len(n.nodes) for n in design.nets.values() if n.is_pseudo)
    multi_section = [c.refdes for c in design.components.values() if len(c.sections) > 1]
    design.statistics.update(
        {
            "components": len(design.components),
            "nets_total": len(design.nets),
            "nets_real": real_nets,
            "nets_pseudo": len(design.nets) - real_nets,
            "pins_connected": connected_pins,
            "pins_no_connect": pseudo_pins,
            "pins_in_library": sum(len(c.pins) for c in design.components.values()),
            "components_multi_section": len(multi_section),
            "multi_section_refdes": multi_section[:20],
        }
    )

    # 组件级一致性检查
    for component in design.components.values():
        if not component.pins:
            design.add_issue(
                "warning", "component_without_pins", f"{component.refdes} 没有任何引脚记录", refdes=component.refdes
            )
        if component.primitive and component.primitive not in primitives:
            design.add_issue(
                "warning",
                "primitive_missing_in_chip",
                f"{component.refdes} 引用的 primitive 在 pstchip.dat 中不存在",
                refdes=component.refdes,
                primitive=component.primitive,
            )
    return design
