"""Circuit Graph：在统一数据模型之上的图索引与受限遍历。

严格遵守项目 AGENTS.md 第 6.3 节：

* 同一个 Net 表示电气连通，**不代表供电方向**。
* 0Ω 电阻、磁珠、保险丝、电感等串联器件保持为独立器件，遍历时必须显式经过，
  并作为"经过元件"记录，绝不在原始图中合并网络。
* 电容视为并联支路，默认不作为串联通路。
* 不合并 GND / AGND / PGND 等接地网络。
* 未知装配状态的器件不会被当作导通。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from .schema import Component, Design, Net, Pin

#: 位号前缀 → 是否可能作为串联通路元件（仅作为遍历策略，不构成电气结论）
SERIES_PREFIXES = ("R", "FB", "L", "F", "FL", "JP", "SW", "Q", "D")

#: 默认不作为串联通路的元件（并联支路）
SHUNT_PREFIXES = ("C", "TP", "MTG")

GROUND_LIKE = ("GND", "AGND", "PGND", "DGND", "GNDA", "GNDD", "VSS", "VSSA", "EARTH")


@dataclass
class PathStep:
    """一条受限路径中的一步。"""

    net: str
    from_pin: str
    to_pin: str
    via_component: str | None = None
    via_category: str | None = None
    note: str | None = None

    def to_json(self) -> dict:
        return {
            "net": self.net,
            "from_pin": self.from_pin,
            "to_pin": self.to_pin,
            "via_component": self.via_component,
            "via_category": self.via_category,
            "note": self.note,
        }


@dataclass
class TraversalPath:
    nodes: list[str]
    steps: list[PathStep]
    truncated: bool = False

    def to_json(self) -> dict:
        return {
            "nodes": self.nodes,
            "steps": [s.to_json() for s in self.steps],
            "via_components": [s.via_component for s in self.steps if s.via_component],
            "truncated": self.truncated,
        }


@dataclass
class CircuitGraph:
    design: Design
    component_nets: dict[str, set[str]] = field(default_factory=dict)
    net_components: dict[str, set[str]] = field(default_factory=dict)
    pin_index: dict[str, dict[str, Pin]] = field(default_factory=dict)
    net_lookup: dict[str, str] = field(default_factory=dict)  # 归一化名 → 规范名
    component_lookup: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(cls, design: Design) -> "CircuitGraph":
        graph = cls(design=design)
        for net_name, net in design.nets.items():
            graph.net_lookup.setdefault(net_name.strip().upper(), net_name)
        for refdes in design.components:
            graph.component_lookup.setdefault(refdes.strip().upper(), refdes)
        for refdes, component in design.components.items():
            nets: set[str] = set()
            for pin in component.pins.values():
                if pin.net:
                    nets.add(pin.net)
                    graph.net_components.setdefault(pin.net, set()).add(refdes)
            graph.component_nets[refdes] = nets
            graph.pin_index[refdes] = dict(component.pins)
        # 网络中出现的器件若不在 components 中，也要登记索引（不掩盖异常）
        for net_name, net in design.nets.items():
            for node in net.nodes:
                graph.net_components.setdefault(net_name, set()).add(node.refdes)
        return graph

    # ---------------------------------------------------------------- 基本访问
    def component(self, refdes: str) -> Component | None:
        return self.design.components.get(self.component_lookup.get(refdes.strip().upper(), refdes))

    def net(self, name: str) -> Net | None:
        return self.design.nets.get(self.net_lookup.get(name.strip().upper(), name))

    def canonical_net(self, name: str) -> str:
        return self.net_lookup.get(name.strip().upper(), name)

    def pin(self, refdes: str, physical_pin: str) -> Pin | None:
        comp = self.component(refdes)
        if comp is None:
            return None
        return comp.pins.get(physical_pin) or comp.pins.get(physical_pin.upper())

    def pins_on_net(self, name: str) -> list[tuple[str, Pin]]:
        net = self.net(name)
        if net is None:
            return []
        out: list[tuple[str, Pin]] = []
        for node in net.nodes:
            pin = self.pin(node.refdes, node.physical_pin)
            if pin is not None:
                out.append((node.refdes, pin))
        return out

    def real_nets_of(self, refdes: str) -> list[str]:
        return sorted(
            n
            for n in self.component_nets.get(refdes, set())
            if n in self.design.nets and not self.design.nets[n].is_pseudo
        )

    # ---------------------------------------------------------------- 邻接
    def neighbors(self, refdes: str, include_ground: bool = False, limit: int = 200) -> list[dict]:
        """器件的直接邻居：按网络展开，保留经由的网络与对端引脚。"""

        out: list[dict] = []
        for net_name in self.real_nets_of(refdes):
            if not include_ground and is_ground_like(net_name):
                continue
            net = self.design.nets[net_name]
            for node in net.nodes:
                if node.refdes == refdes:
                    continue
                out.append(
                    {
                        "net": net_name,
                        "peer_refdes": node.refdes,
                        "peer_pin": node.physical_pin,
                        "peer_pin_name": node.pin_name,
                        "peer_part": (self.component(node.refdes).part_name if self.component(node.refdes) else None),
                        "node_count": len(net.nodes),
                    }
                )
                if len(out) >= limit:
                    return out
        return out

    def shared_nets(self, refdes_a: str, refdes_b: str, include_ground: bool = True) -> list[str]:
        a = self.component_nets.get(refdes_a, set())
        b = self.component_nets.get(refdes_b, set())
        shared = sorted(a & b)
        if include_ground:
            return shared
        return [n for n in shared if not is_ground_like(n)]

    # ---------------------------------------------------------------- 串联元件
    def series_candidates(self, refdes: str) -> list[dict]:
        """返回该器件作为"两个不同网络之间的串联元件"的证据（不是结论）。"""

        comp = self.component(refdes)
        if comp is None:
            return []
        nets = self.real_nets_of(refdes)
        out: list[dict] = []
        if len(nets) == 2 and len(comp.pins) <= 3:
            note = None
            if is_shunt_prefix(refdes):
                note = "该器件前缀通常为并联支路，默认不作为串联通路"
            out.append(
                {
                    "refdes": refdes,
                    "nets": nets,
                    "pin_count": len(comp.pins),
                    "category": comp.category,
                    "value": comp.value,
                    "note": note,
                }
            )
        return out

    def all_series_candidates(self) -> list[dict]:
        out: list[dict] = []
        for refdes in sorted(self.design.components):
            out.extend(self.series_candidates(refdes))
        return out

    # ---------------------------------------------------------------- 受限路径搜索
    def find_paths(
        self,
        start: str,
        goal: str,
        max_depth: int = 6,
        max_paths: int = 5,
        allow_shunt: bool = False,
        max_fanout: int = 60,
        include_ground: bool = False,
        exclude_nets: Iterable[str] | None = None,
    ) -> tuple[list[TraversalPath], bool]:
        """在两个器件之间搜索受限长度路径。

        路径在"器件 → 网络 → 下一器件"之间行进，经过的每个器件都显式记录。
        为避免组合爆炸，限制深度、返回路径数与单网络扇出；被截断时明确标记。

        默认**排除接地类网络**及节点数超过 ``max_fanout`` 的高扇出网络：
        GND/大型电源轨几乎连接全板，允许穿越会让任意两点之间都看似存在路径。
        """

        start_ref = self.component_lookup.get(start.strip().upper(), start)
        goal_ref = self.component_lookup.get(goal.strip().upper(), goal)
        if start_ref not in self.design.components or goal_ref not in self.design.components:
            return [], False

        excluded_upper = {n.strip().upper() for n in (exclude_nets or ()) if n and n.strip()}
        results: list[TraversalPath] = []
        truncated = False

        def walk(current: str, visited: set[str], steps: list[PathStep]) -> None:
            nonlocal truncated
            if len(results) >= max_paths:
                truncated = True
                return
            if len(steps) > max_depth:
                truncated = True
                return
            for net_name in self.real_nets_of(current):
                if net_name.strip().upper() in excluded_upper:
                    continue
                if not include_ground and is_ground_like(net_name):
                    continue
                net = self.design.nets[net_name]
                if len(net.nodes) > max_fanout:
                    truncated = True
                    continue
                for node in net.nodes:
                    peer = node.refdes
                    if peer in visited or peer == current:
                        continue
                    comp = self.component(peer)
                    if comp is None:
                        continue
                    if not allow_shunt and is_shunt_prefix(peer):
                        # 并联支路仍然记录，但不继续从它向外扩展
                        if peer == goal_ref:
                            step = PathStep(
                                net=net_name,
                                from_pin=self._pin_of(current, net_name),
                                to_pin=node.physical_pin,
                                via_component=peer,
                                via_category=comp.category,
                                note="目标器件本身是并联支路元件",
                            )
                            results.append(
                                TraversalPath(nodes=[*[s.via_component for s in steps if s.via_component], current, peer], steps=[*steps, step])
                            )
                        continue
                    step = PathStep(
                        net=net_name,
                        from_pin=self._pin_of(current, net_name),
                        to_pin=node.physical_pin,
                        via_component=peer,
                        via_category=comp.category,
                        note=self._series_note(peer),
                    )
                    if peer == goal_ref:
                        results.append(
                            TraversalPath(
                                nodes=[*[s.via_component for s in steps if s.via_component], current, peer],
                                steps=[*steps, step],
                            )
                        )
                        continue
                    walk(peer, visited | {peer}, [*steps, step])

        walk(start_ref, {start_ref}, [])
        return results, truncated

    def _series_note(self, refdes: str) -> str | None:
        comp = self.component(refdes)
        if comp is None:
            return None
        if is_ground_like(comp.refdes):
            return None
        notes: list[str] = []
        if is_shunt_prefix(refdes):
            notes.append("并联支路元件")
        for candidate in self.series_candidates(refdes):
            if candidate["note"]:
                notes.append(candidate["note"])
            else:
                notes.append(f"可能为两网之间的串联元件（{len(candidate['nets'])} 个网络）")
        if is_dnp(comp):
            notes.append("器件带有 DNP 标记，未知装配状态，不能视为导通")
        return "；".join(notes) if notes else None

    def _pin_of(self, refdes: str, net_name: str) -> str:
        comp = self.component(refdes)
        if comp is None:
            return ""
        for physical, pin in comp.pins.items():
            if pin.net == net_name:
                return physical
        return ""

    # ---------------------------------------------------------------- 统计
    def statistics(self) -> dict:
        isolated = [
            refdes
            for refdes, nets in self.component_nets.items()
            if not any(not self.design.nets[n].is_pseudo for n in nets)
        ]
        largest = sorted(
            (
                {"net": name, "nodes": len(net.nodes)}
                for name, net in self.design.nets.items()
                if not net.is_pseudo
            ),
            key=lambda item: -item["nodes"],
        )[:5]
        return {
            "components": len(self.design.components),
            "nets_real": len(self.design.real_nets),
            "components_without_real_net": len(isolated),
            "isolated_examples": sorted(isolated)[:10],
            "largest_nets": largest,
            "series_candidates": len(self.all_series_candidates()),
        }


def is_ground_like(name: str) -> bool:
    upper = (name or "").strip().upper()
    return any(upper == g or upper.startswith(g + "_") or upper.endswith("_" + g) for g in GROUND_LIKE)


def is_shunt_prefix(refdes: str) -> bool:
    upper = (refdes or "").upper()
    return any(upper.startswith(prefix) for prefix in SHUNT_PREFIXES)


def is_series_prefix(refdes: str) -> bool:
    upper = (refdes or "").upper()
    for prefix in sorted(SERIES_PREFIXES, key=len, reverse=True):
        if upper.startswith(prefix):
            return True
    return False


def is_dnp(component: Component) -> bool:
    """DNP 线索来自属性规则与原理图命名约定，**不是**已确认的装配状态。

    规则表改编自 Seeed-Studio/ai-skills（MIT，commit 32a1f21b834b），
    并加入本项目在真实数据上观测到的 ``DNP_`` 前缀约定；``NC`` 明确不算 DNP。
    """

    from ..parsers.cadence_semantics import dnp_signals

    if dnp_signals(component.properties, value=component.value, part_name=component.part_name):
        return True
    for name in (component.value, component.part_name, component.primitive):
        if name and "DNP" in name.upper():
            return True
    return False


def dnp_reasons(component: Component) -> list[str]:
    """返回可追溯的 DNP 线索文本（供证据使用）。"""

    from ..parsers.cadence_semantics import dnp_signals

    reasons = dnp_signals(component.properties, value=component.value, part_name=component.part_name)
    if not reasons:
        reasons = [f"{name}={getattr(component, name)} 含 DNP"
                   for name in ("value", "part_name", "primitive")
                   if getattr(component, name) and "DNP" in getattr(component, name).upper()]
    return reasons


def re_search_dnp(text: str) -> bool:
    import re

    return bool(re.search(r"\bDNP\b|\bDNI\b", text, re.IGNORECASE))


def iter_component_pins(components: Iterable[Component]) -> Iterable[tuple[str, Pin]]:
    for comp in components:
        for pin in comp.pins.values():
            yield comp.refdes, pin


def build_net_component_index(design: Design) -> dict[str, list[str]]:
    index: dict[str, list[str]] = defaultdict(list)
    for net_name, net in design.nets.items():
        for node in net.nodes:
            if node.refdes not in index[net_name]:
                index[net_name].append(node.refdes)
    return {k: sorted(v) for k, v in index.items()}
