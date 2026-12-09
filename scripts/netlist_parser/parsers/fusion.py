"""XML ↔ DAT 融合层。

规则（对应项目 AGENTS.md 第 4.3 / 5.2 节）：

* **DAT 是 pin-net 连接的权威来源**，XML 不新增电气连接。
* XML 提供页面归属、器件属性、引脚放置坐标、跨页/全局网络标签。
* 两个来源都能给出的信息（引脚映射、封装、NC 标记）必须**并列保留**，
  冲突写进解析告警，而不是任选一个。
* 无法可靠关联的 XML 对象记录为 unmatched，不静默丢弃、不强绑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..model.schema import Component, Design, Page
from .cadence_semantics import normalize_pin_type
from .xml_parser import XmlDesign, XmlPartInstance


@dataclass
class FusionReport:
    xml_parts_matched: int = 0
    xml_parts_unmatched: list[str] = field(default_factory=list)
    dat_components_without_xml: list[str] = field(default_factory=list)
    pin_coords_attached: int = 0
    pin_types_evidential: int = 0
    pin_types_unspecified: int = 0
    pin_map_matched_unique: int = 0
    pin_map_strategies: dict[str, int] = field(default_factory=dict)
    pin_map_ambiguous: list[dict[str, Any]] = field(default_factory=list)
    pin_map_unmatched: list[dict[str, Any]] = field(default_factory=list)
    crosswalk_checked: int = 0
    crosswalk_agreements: int = 0
    crosswalk_disagreements: list[dict[str, Any]] = field(default_factory=list)
    net_labels_matched: int = 0
    net_label_strategies: dict[str, int] = field(default_factory=dict)
    net_labels_unmatched: list[dict[str, Any]] = field(default_factory=list)
    no_connect_conflicts: list[dict[str, Any]] = field(default_factory=list)
    footprint_conflicts: list[dict[str, Any]] = field(default_factory=list)
    value_conflicts: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "xml_parts_matched": self.xml_parts_matched,
            "xml_parts_unmatched": self.xml_parts_unmatched[:50],
            "dat_components_without_xml": self.dat_components_without_xml[:50],
            "pin_coords_attached": self.pin_coords_attached,
            "pin_types_evidential": self.pin_types_evidential,
            "pin_types_unspecified": self.pin_types_unspecified,
            "pin_map_matched_unique": self.pin_map_matched_unique,
            "pin_map_strategies": dict(sorted(self.pin_map_strategies.items())),
            "pin_map_ambiguous_count": len(self.pin_map_ambiguous),
            "pin_map_ambiguous": self.pin_map_ambiguous[:20],
            "pin_map_unmatched_count": len(self.pin_map_unmatched),
            "pin_map_unmatched": self.pin_map_unmatched[:20],
            "crosswalk_checked": self.crosswalk_checked,
            "crosswalk_agreements": self.crosswalk_agreements,
            "crosswalk_disagreements": self.crosswalk_disagreements[:20],
            "net_labels_matched": self.net_labels_matched,
            "net_label_strategies": dict(sorted(self.net_label_strategies.items())),
            "net_labels_unmatched_count": len(self.net_labels_unmatched),
            "net_labels_unmatched": self.net_labels_unmatched[:40],
            "no_connect_conflicts": self.no_connect_conflicts[:20],
            "footprint_conflicts": self.footprint_conflicts[:20],
            "value_conflicts": self.value_conflicts[:20],
        }


#: PST 导出的引脚名长度上限（实测：206/1170 个引脚名恰好撞到该长度并被截断）
PST_PIN_NAME_MAX = 31

#: 匹配策略说明，用于让 Agent 知道一条映射是"同一字符串"还是"按约定归一化"
STRATEGY_NOTES = {
    "exact": "两侧字符串完全一致",
    "case_insensitive": "仅大小写不同（DAT 侧网络名/部分引脚名被大写归一化）",
    "truncated_prefix": f"DAT 侧引脚名被截断到 {PST_PIN_NAME_MAX} 字符，按唯一前缀匹配",
    "base_name": "去除库引脚名的 #<物理脚> 去重后缀后匹配",
}


@dataclass
class LabelIndex:
    """符号引脚名 → 物理引脚的解析器（每种策略都必须唯一，否则记录歧义）。"""

    exact: dict[str, str] = field(default_factory=dict)
    upper: dict[str, str] = field(default_factory=dict)
    upper_collisions: list[str] = field(default_factory=list)
    truncated: dict[str, str] = field(default_factory=dict)
    truncated_collisions: list[str] = field(default_factory=list)
    base_exact: dict[str, str] = field(default_factory=dict)
    ambiguous_bases: list[str] = field(default_factory=list)

    def resolve(self, symbol_pin: str) -> tuple[str | None, str | None]:
        if symbol_pin in self.exact:
            return self.exact[symbol_pin], "exact"
        upper = symbol_pin.upper()
        if upper in self.upper:
            return self.upper[upper], "case_insensitive"
        if len(symbol_pin) > PST_PIN_NAME_MAX and symbol_pin[:PST_PIN_NAME_MAX] in self.truncated:
            return self.truncated[symbol_pin[:PST_PIN_NAME_MAX]], "truncated_prefix"
        if symbol_pin in self.base_exact:
            return self.base_exact[symbol_pin], "base_name"
        if upper in {k.upper() for k in self.base_exact}:
            for key, physical in self.base_exact.items():
                if key.upper() == upper:
                    return physical, "base_name"
        return None, None


def build_label_index(component: Component) -> LabelIndex:
    """从 DAT 侧构建 符号引脚名 → 物理引脚号 的索引。"""

    index = LabelIndex()
    base_hits: dict[str, set[str]] = {}
    for physical, pin in component.pins.items():
        name = pin.pin_name
        if not name:
            continue
        index.exact.setdefault(name, physical)
        upper = name.upper()
        if upper in index.upper and index.upper[upper] != physical:
            if upper not in index.upper_collisions:
                index.upper_collisions.append(upper)
        index.upper.setdefault(upper, physical)
        if len(name) == PST_PIN_NAME_MAX:
            if name in index.truncated and index.truncated[name] != physical:
                if name not in index.truncated_collisions:
                    index.truncated_collisions.append(name)
            index.truncated.setdefault(name, physical)
        base = name.split("#")[0]
        base_hits.setdefault(base, set()).add(physical)
    for base, physicals in base_hits.items():
        if base in index.exact:
            continue
        if len(physicals) == 1:
            index.base_exact[base] = next(iter(physicals))
        else:
            index.ambiguous_bases.append(base)
    return index


def _label_to_physical_map(component: Component) -> tuple[dict[str, str], list[str]]:
    """兼容旧调用：返回 (符号引脚名→物理脚 映射, 歧义基础名列表)。"""

    index = build_label_index(component)
    mapping = dict(index.exact)
    mapping.update({k: v for k, v in index.base_exact.items() if k not in mapping})
    return mapping, index.ambiguous_bases


def fuse_xml(design: Design, xml: XmlDesign) -> FusionReport:
    """把 XML 的页面、属性、坐标、标签并入 Design。"""

    report = FusionReport()
    # XML 页面归属权威覆盖 DAT P_PATH 兜底页码
    design.pages.clear()
    for component in design.components.values():
        component.pages = []
    for net in design.nets.values():
        net.pages = []

    # ---- 页面 ----
    for xml_page in xml.pages:
        design.pages.append(
            Page(
                index=xml_page.index,
                name=xml_page.name,
                title_properties=dict(xml_page.title_props),
                aliases=sorted({a for a in xml_page.aliases}),
            )
        )

    # ---- 器件实例 ----
    index = xml.refdes_index()
    for refdes, instances in index.items():
        component = design.components.get(refdes)
        primary = instances[0]
        if component is None:
            report.xml_parts_unmatched.append(refdes)
            continue
        report.xml_parts_matched += 1
        pages = []
        for inst in instances:
            if inst.page_name and inst.page_name not in pages:
                pages.append(inst.page_name)
            component.xml_instances.append(
                {
                    "page_index": inst.page_index,
                    "page_name": inst.page_name,
                    "pkg_name": inst.pkg_name,
                    "value": inst.value,
                    "x": inst.x,
                    "y": inst.y,
                    "rotation": inst.rotation,
                    "user_props": dict(sorted(inst.user_props.items())),
                    "pin_count": len(inst.pins),
                }
            )
        component.pages = pages

        # 器件属性交叉核对
        xml_footprint = primary.user_props.get("PCB Footprint")
        if xml_footprint and component.footprint and xml_footprint.upper() != component.footprint.upper():
            report.footprint_conflicts.append(
                {
                    "refdes": refdes,
                    "dat_JEDEC_TYPE": component.footprint,
                    "xml_PCB_Footprint": xml_footprint,
                }
            )
        if primary.value and component.value and primary.value != component.value:
            report.value_conflicts.append(
                {"refdes": refdes, "dat_VALUE": component.value, "xml_PartValue": primary.value}
            )
        package = xml.packages.get(primary.pkg_name or "")
        if package:
            component.xml_props.update(
                {f"symbol.{k}": v for k, v in package.symbol_props.items() if v}
            )
        component.xml_props.update({f"inst.{k}": v for k, v in primary.user_props.items()})

        # ---- 引脚映射与坐标 ----
        label_index = build_label_index(component)
        for name in label_index.ambiguous_bases:
            report.pin_map_ambiguous.append({"refdes": refdes, "symbol_pin": name, "reason": "基础名对应多个物理脚"})

        xml_pins: dict[str, list[Any]] = {}
        for inst in instances:
            for xml_pin in inst.pins:
                xml_pins.setdefault(xml_pin.name, []).append(xml_pin)

        for name, occurrences in xml_pins.items():
            physical, strategy = label_index.resolve(name)
            if physical is None:
                report.pin_map_unmatched.append(
                    {
                        "refdes": refdes,
                        "symbol_pin": name,
                        "occurrences": len(occurrences),
                        "reason": "DAT 侧无同名/同前缀库引脚",
                    }
                )
                continue
            pin = component.pins.get(physical)
            if pin is None:
                report.pin_map_unmatched.append(
                    {"refdes": refdes, "symbol_pin": name, "physical_pin": physical, "reason": "物理脚不在 DAT 中"}
                )
                continue
            report.pin_map_matched_unique += 1
            report.pin_map_strategies[strategy or "unknown"] = (
                report.pin_map_strategies.get(strategy or "unknown", 0) + 1
            )
            occurrence = occurrences[0]
            pin.x = occurrence.x
            pin.y = occurrence.y
            pin.properties.setdefault("xml_symbol_pin", name)
            type_info = normalize_pin_type(occurrence.pin_type)
            if type_info.raw is not None:
                pin.properties.setdefault("xml_pin_type", type_info.raw)
            if type_info.electrical_type:
                pin.properties.setdefault("xml_electrical_type", type_info.electrical_type)
            if type_info.evidential:
                report.pin_types_evidential += 1
            elif type_info.raw is not None:
                report.pin_types_unspecified += 1
            pin.properties.setdefault("xml_pin_match_strategy", strategy or "unknown")
            report.pin_coords_attached += 1
            # 明确标了 NC 的引脚却出现在真实网络上 → 冲突，保留双方事实
            net = design.nets.get(pin.net) if pin.net else None
            if occurrence.is_no_connect and net is not None and not net.is_pseudo:
                report.no_connect_conflicts.append(
                    {
                        "refdes": refdes,
                        "physical_pin": physical,
                        "symbol_pin": name,
                        "net": pin.net,
                        "xml_IsNoConnect": True,
                    }
                )
            if occurrence.is_no_connect:
                pin.properties.setdefault("xml_IsNoConnect", "1")

        # ---- 独立交叉源：XML Package 的 position 对齐映射 ----
        if package is not None:
            crosswalk = package.crosswalk()
            for symbol_pin, physical in crosswalk.items():
                dat_physical, _strategy = label_index.resolve(symbol_pin)
                if dat_physical is None:
                    continue
                report.crosswalk_checked += 1
                if dat_physical == physical:
                    report.crosswalk_agreements += 1
                else:
                    report.crosswalk_disagreements.append(
                        {
                            "refdes": refdes,
                            "symbol_pin": symbol_pin,
                            "dat_physical_pin": dat_physical,
                            "xml_physical_pin": physical,
                        }
                    )

    for refdes in design.components:
        if refdes not in index:
            report.dat_components_without_xml.append(refdes)

    # ---- 网络标签 ----
    # PSTWRITER 会把网络名大写归一化（实测本设计 222/222 全大写），
    # 而 XML 侧保留原始大小写，因此标签关联必须大小写不敏感；
    # 规范值仍按各自来源原样保留，归一化只用于检索。
    net_upper: dict[str, str] = {}
    net_upper_collisions: list[str] = []
    for name in design.nets:
        upper = name.strip().upper()
        if upper in net_upper and net_upper[upper] != name:
            net_upper_collisions.append(upper)
        net_upper.setdefault(upper, name)

    def resolve_net(label: str) -> tuple[str | None, str | None]:
        if label in design.nets:
            return label, "exact"
        upper = label.strip().upper()
        if upper in net_upper:
            return net_upper[upper], "case_insensitive"
        return None, None

    def attach(label: str, page_name: str | None, kind: str) -> bool:
        canonical, strategy = resolve_net(label)
        if canonical is None:
            report.net_labels_unmatched.append({"label": label, "page": page_name, "kind": kind})
            return False
        net = design.nets[canonical]
        report.net_labels_matched += 1
        report.net_label_strategies[strategy or "unknown"] = (
            report.net_label_strategies.get(strategy or "unknown", 0) + 1
        )
        if canonical != label and label not in net.aliases:
            net.aliases.append(label)
        if page_name and page_name not in net.pages:
            net.pages.append(page_name)
        return True

    for xml_page in xml.pages:
        for placement in xml_page.globals + xml_page.off_page_connectors:
            name = placement.get("name")
            if name:
                attach(name, xml_page.name, str(placement.get("kind")))
        for alias in xml_page.aliases:
            attach(alias, xml_page.name, "Alias")

    if net_upper_collisions:
        design.add_issue(
            "warning",
            "net_name_case_collision",
            f"{len(net_upper_collisions)} 个网络名仅大小写不同，大小写不敏感匹配可能产生歧义",
            examples=net_upper_collisions[:10],
        )

    # 页面 → 器件位号
    for page in design.pages:
        xml_page = xml.pages[page.index - 1] if 0 < page.index <= len(xml.pages) else None
        if xml_page is None:
            continue
        seen: list[str] = []
        for part in xml_page.parts:
            if part.refdes and part.refdes not in seen:
                seen.append(part.refdes)
        page.component_refdes = seen

    # ---- 写入设计级记录 ----
    design.statistics["xml"] = xml.counts
    design.statistics["xml_fusion"] = report.to_json()
    if report.no_connect_conflicts:
        design.add_issue(
            "warning",
            "xml_no_connect_conflict",
            f"{len(report.no_connect_conflicts)} 个引脚在 XML 中标记为不连接，但在 DAT 中属于真实网络",
            examples=report.no_connect_conflicts[:5],
        )
    if report.crosswalk_disagreements:
        design.add_issue(
            "error",
            "pin_crosswalk_disagreement",
            f"XML 与 DAT 的引脚映射存在 {len(report.crosswalk_disagreements)} 处不一致",
            examples=report.crosswalk_disagreements[:5],
        )
    if report.xml_parts_unmatched:
        design.add_issue(
            "info",
            "xml_parts_without_dat_component",
            f"{len(report.xml_parts_unmatched)} 个 XML 器件在 DAT 中没有对应器件",
            examples=report.xml_parts_unmatched[:10],
        )
    return report
