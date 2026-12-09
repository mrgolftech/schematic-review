"""OrCAD Capture XML 导出解析（流式，内存安全）。

只提取能够与 DAT 可靠对应的结构信息：

* 设计名称、根图纸名、页面编号与页面名。
* 器件实例：位号、Value、封装名、符号库、位置、旋转、用户属性、引脚放置信息。
* 网络标签（``WireScalar`` 上的 ``Alias``）。
* 库缓存：``Package`` 的符号引脚与物理引脚（通过 ``position`` 对齐），
  作为 ``pstchip.dat`` 之外**独立**的引脚映射交叉来源。
* 实例层级（``InstOccurrence``）的规模与深度。

本模块不根据图形坐标推断电气连接；坐标只用于定位与显示。
解析在流式迭代中逐个元素处理，因此 12 MB 级 XML 不会整体驻留内存。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFN = "Defn"


def _int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


@dataclass
class XmlPin:
    name: str
    is_no_connect: bool = False
    x: int | None = None
    y: int | None = None
    visible: int | None = None
    position: int | None = None
    db_id: str | None = None
    pin_type: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "is_no_connect": self.is_no_connect,
            "x": self.x,
            "y": self.y,
            "visible": self.visible,
            "position": self.position,
            "pin_type": self.pin_type,
        }


@dataclass
class XmlPartInstance:
    refdes: str
    value: str | None = None
    pkg_name: str | None = None
    lib_name: str | None = None
    instance_id: str | None = None
    x: int | None = None
    y: int | None = None
    rotation: str | None = None
    mirror: str | None = None
    graphic_name: str | None = None
    user_props: dict[str, str] = field(default_factory=dict)
    pins: list[XmlPin] = field(default_factory=list)
    page_index: int | None = None
    page_name: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "refdes": self.refdes,
            "value": self.value,
            "pkg_name": self.pkg_name,
            "lib_name": self.lib_name,
            "instance_id": self.instance_id,
            "x": self.x,
            "y": self.y,
            "rotation": self.rotation,
            "mirror": self.mirror,
            "graphic_name": self.graphic_name,
            "page_index": self.page_index,
            "page_name": self.page_name,
            "user_props": dict(sorted(self.user_props.items())),
            "pins": [p.to_json() for p in self.pins],
        }


@dataclass
class XmlPage:
    index: int
    name: str = ""
    size: str | None = None
    title_props: dict[str, str] = field(default_factory=dict)
    parts: list[XmlPartInstance] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    globals: list[dict[str, Any]] = field(default_factory=list)
    off_page_connectors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def label_names(self) -> list[str]:
        names = list(self.aliases)
        names += [str(g.get("name")) for g in self.globals if g.get("name")]
        names += [str(g.get("name")) for g in self.off_page_connectors if g.get("name")]
        return names

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "size": self.size,
            "title_props": dict(sorted(self.title_props.items())),
            "global_symbols": len(self.globals),
            "off_page_connectors": len(self.off_page_connectors),
            "aliases": self.aliases,
            "globals": self.globals,
            "off_page_connectors_detail": self.off_page_connectors,
            "parts": [p.to_json() for p in self.parts],
        }


@dataclass
class XmlPackage:
    name: str
    refdes_prefix: str | None = None
    pcb_footprint: str | None = None
    source_lib: str | None = None
    symbol_props: dict[str, str] = field(default_factory=dict)
    symbol_pins_by_position: dict[int, str] = field(default_factory=dict)
    physical_pins_by_position: dict[int, str] = field(default_factory=dict)
    duplicate_symbol_pin_names: list[str] = field(default_factory=list)

    def crosswalk(self) -> dict[str, str]:
        """符号引脚名 → 物理引脚号；仅在 ``position`` 唯一对齐时成立。"""

        out: dict[str, str] = {}
        for pos in sorted(self.symbol_pins_by_position):
            name = self.symbol_pins_by_position[pos]
            physical = self.physical_pins_by_position.get(pos)
            if physical is None:
                continue
            if name in out and out[name] != physical:
                if name not in self.duplicate_symbol_pin_names:
                    self.duplicate_symbol_pin_names.append(name)
                continue
            out[name] = physical
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "refdes_prefix": self.refdes_prefix,
            "pcb_footprint": self.pcb_footprint,
            "symbol_props": dict(sorted(self.symbol_props.items())),
            "symbol_pins": len(self.symbol_pins_by_position),
            "physical_pins": len(self.physical_pins_by_position),
            "crosswalk_entries": len(self.crosswalk()),
            "duplicate_symbol_pin_names": self.duplicate_symbol_pin_names[:20],
        }


@dataclass
class XmlDesign:
    source_file: str
    dsn_path: str | None = None
    root_name: str | None = None
    pages: list[XmlPage] = field(default_factory=list)
    packages: dict[str, XmlPackage] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    hierarchy: dict[str, Any] = field(default_factory=dict)
    notes: list[dict[str, Any]] = field(default_factory=list)

    def refdes_index(self) -> dict[str, list[XmlPartInstance]]:
        index: dict[str, list[XmlPartInstance]] = {}
        for page in self.pages:
            for part in page.parts:
                index.setdefault(part.refdes, []).append(part)
        return index

    def to_json(self, include_parts: bool = True) -> dict[str, Any]:
        if include_parts:
            pages = [p.to_json() for p in self.pages]
        else:
            pages = [
                {
                    "index": p.index,
                    "name": p.name,
                    "parts": len(p.parts),
                    "aliases": len(p.aliases),
                    "globals": len(p.globals),
                    "off_page_connectors": len(p.off_page_connectors),
                }
                for p in self.pages
            ]
        return {
            "source_file": self.source_file,
            "dsn_path": self.dsn_path,
            "root_name": self.root_name,
            "counts": self.counts,
            "hierarchy": self.hierarchy,
            "packages": {k: v.to_json() for k, v in sorted(self.packages.items())},
            "pages": pages,
            "notes": self.notes,
        }


def parse_orcad_xml(path: Path | str) -> XmlDesign:
    """流式解析 OrCAD Capture XML 导出。"""

    path = Path(path)
    design = XmlDesign(source_file=path.name)

    stack: list[str] = []
    page_counter = 0
    current_page: XmlPage | None = None
    current_part: XmlPartInstance | None = None
    current_pin: XmlPin | None = None
    current_pkg: XmlPackage | None = None
    symbol_buf: dict[int, str] = {}
    physical_buf: dict[int, str] = {}
    in_package = False
    pending_placement: dict[str, Any] | None = None

    inst_depth = 0
    max_inst_depth = 0
    inst_occurrences = 0
    port_occurrences = 0
    title_block_occurrences = 0

    try:
        for event, el in ET.iterparse(str(path), events=("start", "end")):
            if event == "start":
                stack.append(el.tag)
                tag = el.tag
                if tag == "Page":
                    page_counter += 1
                    current_page = XmlPage(index=page_counter)
                elif tag == "PartInst" and current_page is not None:
                    current_part = XmlPartInstance(refdes="", page_index=current_page.index)
                elif tag == "PortInstScalar" and current_part is not None:
                    current_pin = XmlPin(name="")
                elif tag == "Package":
                    in_package = True
                    current_pkg = XmlPackage(name="")
                    symbol_buf, physical_buf = {}, {}
                elif tag == "InstOccurrence":
                    inst_depth += 1
                    inst_occurrences += 1
                    max_inst_depth = max(max_inst_depth, inst_depth)
                elif tag == "PortOccurrence":
                    port_occurrences += 1
                elif tag == "TitleBlockOccurrence":
                    title_block_occurrences += 1
                elif tag in {"Global", "OffPageConnector"} and current_page is not None:
                    pending_placement = {"kind": tag, "name": None, "x": None, "y": None, "symbol": None}
                continue

            # ---------------- end ----------------
            tag = el.tag
            parent = stack[-2] if len(stack) >= 2 else None
            attrs = el.attrib

            if tag == "Defn":
                if parent == "Design":
                    design.dsn_path = attrs.get("name")
                    design.root_name = attrs.get("rootName")
                elif parent == "Page" and current_page is not None:
                    current_page.name = attrs.get("name", "")
                elif parent == "PageSize" and current_page is not None:
                    current_page.size = attrs.get("val")
                elif parent == "PartInst" and current_part is not None:
                    current_part.instance_id = attrs.get("name")
                    current_part.lib_name = attrs.get("libName")
                    current_part.pkg_name = attrs.get("pkgName")
                    current_part.x = _int(attrs.get("locX"))
                    current_part.y = _int(attrs.get("locY"))
                    current_part.rotation = attrs.get("rotation")
                    current_part.mirror = attrs.get("mirror")
                elif parent == "Reference" and current_part is not None:
                    current_part.refdes = attrs.get("name", "")
                elif parent == "PartValue" and current_part is not None:
                    current_part.value = attrs.get("name")
                elif parent == "PartInstUserProp" and current_part is not None:
                    current_part.user_props[attrs.get("name", "")] = attrs.get("val", "")
                elif parent == "GraphicName" and current_part is not None:
                    current_part.graphic_name = attrs.get("name")
                elif parent == "TitleBlock" and current_page is not None:
                    name = attrs.get("name")
                    if name:
                        current_page.title_props[name] = attrs.get("val", "")
                elif parent == "IsNoConnect" and current_pin is not None:
                    # val 位于子元素上；必须在子元素自身的事件里读取，
                    # 因为子元素在结束事件后即被 clear()，属性不再可用。
                    current_pin.is_no_connect = attrs.get("val") == "1"
                elif parent == "PortInstScalar" and current_pin is not None:
                    current_pin.name = attrs.get("name", "")
                    current_pin.x = _int(attrs.get("hotptX"))
                    current_pin.y = _int(attrs.get("hotptY"))
                    current_pin.visible = _int(attrs.get("visible"))
                    current_pin.position = _int(attrs.get("position"))
                    current_pin.db_id = attrs.get("dbId")
                    current_pin.pin_type = attrs.get("type")
                elif parent in {"Global", "OffPageConnector"} and pending_placement is not None:
                    pending_placement["name"] = attrs.get("name")
                    pending_placement["x"] = _int(attrs.get("locX"))
                    pending_placement["y"] = _int(attrs.get("locY"))
                    pending_placement["symbol"] = attrs.get("symbolName")
                elif parent == "Alias" and current_page is not None:
                    name = attrs.get("name")
                    if name:
                        current_page.aliases.append(name)
                elif parent == "SymbolPinScalar" and in_package:
                    pos = _int(attrs.get("position"))
                    if pos is not None:
                        symbol_buf[pos] = attrs.get("name", "")
                elif parent == "PinNumber" and in_package:
                    pos = _int(attrs.get("position"))
                    if pos is not None:
                        physical_buf[pos] = attrs.get("number", "")
                elif parent == "SymbolUserProp" and in_package and current_pkg is not None:
                    current_pkg.symbol_props[attrs.get("name", "")] = attrs.get("val", "")
                elif parent == "Package" and current_pkg is not None:
                    current_pkg.name = attrs.get("name", "")
                    current_pkg.refdes_prefix = attrs.get("refdesPrefix")
                    current_pkg.pcb_footprint = attrs.get("pcbFootprint")
                    current_pkg.source_lib = attrs.get("sourceLibName")
            elif tag == "PortInstScalar":
                if current_part is not None and current_pin is not None and current_pin.name:
                    current_part.pins.append(current_pin)
                current_pin = None
            elif tag == "PartInst":
                if current_page is not None and current_part is not None:
                    if not current_part.refdes:
                        design.notes.append(
                            {
                                "level": "warning",
                                "code": "part_instance_without_reference",
                                "message": "XML PartInst 缺少 Reference",
                                "page": current_page.name,
                            }
                        )
                    current_part.page_name = current_page.name
                    current_page.parts.append(current_part)
                current_part = None
            elif tag == "Page":
                if current_page is not None:
                    design.pages.append(current_page)
                current_page = None
            elif tag == "Package":
                if current_pkg is not None:
                    current_pkg.symbol_pins_by_position = dict(symbol_buf)
                    current_pkg.physical_pins_by_position = dict(physical_buf)
                    if current_pkg.name:
                        design.packages[current_pkg.name] = current_pkg
                    else:
                        design.notes.append(
                            {
                                "level": "warning",
                                "code": "package_without_name",
                                "message": "Cache/Package 缺少 name，已跳过",
                            }
                        )
                current_pkg = None
                in_package = False
                symbol_buf, physical_buf = {}, {}
            elif tag == "InstOccurrence":
                inst_depth = max(0, inst_depth - 1)
            elif tag in {"Global", "OffPageConnector"}:
                if current_page is not None and pending_placement is not None:
                    if tag == "Global":
                        current_page.globals.append(pending_placement)
                    else:
                        current_page.off_page_connectors.append(pending_placement)
                pending_placement = None

            el.clear()
            if stack:
                stack.pop()
    except ET.ParseError as exc:
        design.notes.append(
            {
                "level": "error",
                "code": "xml_parse_error",
                "message": str(exc),
                "context": {"file": str(path)},
            }
        )

    alias_list = [a for page in design.pages for a in page.aliases]
    design.counts = {
        "pages": len(design.pages),
        "part_instances": sum(len(p.parts) for p in design.pages),
        "unique_refdes": len(design.refdes_index()),
        "placed_pins": sum(len(part.pins) for page in design.pages for part in page.parts),
        "aliases": len(alias_list),
        "unique_aliases": len(set(alias_list)),
        "packages": len(design.packages),
        "inst_occurrences": inst_occurrences,
        "port_occurrences": port_occurrences,
        "title_block_occurrences": title_block_occurrences,
        "off_page_connectors": sum(len(p.off_page_connectors) for p in design.pages),
        "global_symbols": sum(len(p.globals) for p in design.pages),
        "unique_labels": len({name for p in design.pages for name in p.label_names}),
        "label_placements": sum(len(p.label_names) for p in design.pages),
    }
    design.hierarchy = {
        "max_instance_depth": max_inst_depth,
        "inst_occurrences": inst_occurrences,
        "port_occurrences": port_occurrences,
        "note": "实例树仅用于规模与层次统计；本模块不据此推断电气连接。",
    }
    return design
