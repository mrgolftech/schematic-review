"""确定性查询层：供 Agent 按需调用（CLI / Python API 共用）。

查询结果一律为 JSON 可序列化结构，并显式携带：

* ``truncated``：结果是否被限制截断；
* ``total_*``：截断前的真实规模；
* ``evidence``：事实来源（文件 + 行号/元素）；
* ``notes``：口径提醒（例如"网络表示电气连通，不表示方向"）。
"""

from __future__ import annotations

from typing import Any, Iterable

from ..model.circuit_graph import CircuitGraph, is_dnp, is_ground_like
from ..model.schema import Component, Design, Net, Pin

NOTES_NET_IS_NOT_DIRECTION = "同一网络表示电气连通，不表示供电方向。"
NOTES_SERIES_KEPT = "0Ω/磁珠/保险丝等串联器件保留为独立器件，未在图中合并网络。"
NOTES_GROUND_NOT_MERGED = "GND/AGND/PGND 等接地网络不自动合并。"


def _pin_json(pin: Pin, component: Component | None = None) -> dict[str, Any]:
    data = pin.to_json()
    if component is not None:
        data["part_name"] = component.part_name
        data["value"] = component.value
        data["category"] = component.category
        data["pages"] = component.pages
    return data


def _component_stub(component: Component | None, refdes: str) -> dict[str, Any]:
    if component is None:
        return {"refdes": refdes, "known": False}
    return {
        "refdes": refdes,
        "known": True,
        "part_name": component.part_name,
        "value": component.value,
        "footprint": component.footprint,
        "category": component.category,
        "pages": component.pages,
    }


# ---------------------------------------------------------------- 设计摘要


def design_summary(design: Design, graph: CircuitGraph) -> dict[str, Any]:
    stats = dict(design.statistics)
    graph_stats = graph.statistics()
    return {
        "design_id": design.design_id,
        "schema_version": design.schema_version,
        "sources": [s.to_json() for s in design.sources],
        "statistics": stats,
        "graph": graph_stats,
        "pages": [{"index": p.index, "name": p.name, "components": len(p.component_refdes)} for p in design.pages],
        "issue_counts": design.issue_counts(),
        "issues": [i.to_json() for i in design.issues],
        "unresolved": {k: len(v) for k, v in design.unresolved.items()},
        "bom": {
            "lines": len(design.bom_lines),
            "lines_with_diagnostics": len([b for b in design.bom_lines if b.diagnostics]),
            "assembly_states": _count_assembly(design.bom_lines),
        },
        "notes": [NOTES_NET_IS_NOT_DIRECTION, NOTES_SERIES_KEPT, NOTES_GROUND_NOT_MERGED],
    }


def _count_assembly(lines: Iterable) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in lines:
        key = line.assembly_state or "UNKNOWN"
        counts[key] = counts.get(key, 0) + 1
    return counts


# ---------------------------------------------------------------- 单实体查询


def component_query(
    design: Design, refdes: str, include_pins: bool = True, limit: int = 400
) -> dict[str, Any]:
    component = design.components.get(refdes)
    if component is None:
        return {"found": False, "refdes": refdes, "hint": "位号不存在；可用 search 命令按型号或属性检索"}
    pins = sorted(component.pins.values(), key=lambda p: _pin_sort_key(p.physical_pin))
    truncated = len(pins) > limit
    data: dict[str, Any] = component.to_json()
    data["found"] = True
    data["dnp_hint"] = is_dnp(component)
    data["dnp_hint_note"] = (
        "DNP 线索来自原理图命名约定，不是已确认装配状态" if is_dnp(component) else None
    )
    if include_pins:
        data["pins"] = [_pin_json(p) for p in pins[:limit]]
    else:
        data.pop("pins", None)
    data["pin_total"] = len(pins)
    data["truncated"] = truncated
    data["real_nets"] = sorted(
        {p.net for p in pins if p.net and p.net in design.nets and not design.nets[p.net].is_pseudo}
    )
    data["no_connect_pins"] = sorted(p.physical_pin for p in pins if p.is_no_connect)
    data["notes"] = [NOTES_NET_IS_NOT_DIRECTION]
    return data


def _pin_sort_key(physical: str) -> tuple[int, Any]:
    try:
        return (0, int(physical))
    except (TypeError, ValueError):
        return (1, physical)


def net_query(design: Design, name: str, limit: int = 200, include_nodes: bool = True) -> dict[str, Any]:
    net = design.nets.get(name)
    if net is None:
        normalized = name.strip().upper()
        candidates = [n for n in design.nets if n.strip().upper() == normalized]
        if not candidates:
            candidates = [n for n in design.nets if normalized in n.strip().upper()][:10]
        return {
            "found": False,
            "name": name,
            "similar": candidates,
            "hint": "网络名不存在；similar 为大小写归一化或子串匹配结果（仅用于检索）",
        }
    nodes = list(net.nodes)
    truncated = len(nodes) > limit
    nodes = nodes[:limit]
    enriched = []
    for node in nodes:
        component = design.components.get(node.refdes)
        enriched.append(
            {
                "refdes": node.refdes,
                "physical_pin": node.physical_pin,
                "pin_name": node.pin_name,
                "part_name": component.part_name if component else None,
                "value": component.value if component else None,
                "category": component.category if component else None,
                "pages": component.pages if component else [],
            }
        )
    return {
        "found": True,
        "name": net.name,
        "is_pseudo": net.is_pseudo,
        "pseudo_reason": net.pseudo_reason,
        "node_total": len(net.nodes),
        "nodes": enriched,
        "aliases": net.aliases,
        "pages": net.pages,
        "evidence": [e.to_json() for e in net.evidence],
        "truncated": truncated,
        "notes": (
            ["该网络是 PSTWRITER 导出的非真实网络（未连接引脚汇集桶），不代表电气连通。"]
            if net.is_pseudo
            else [NOTES_NET_IS_NOT_DIRECTION, NOTES_GROUND_NOT_MERGED if is_ground_like(net.name) else NOTES_SERIES_KEPT]
        ),
    }


def pin_query(design: Design, refdes: str, physical_pin: str) -> dict[str, Any]:
    component = design.components.get(refdes)
    if component is None:
        return {"found": False, "refdes": refdes, "hint": "位号不存在"}
    pin = component.pins.get(physical_pin)
    if pin is None:
        upper = physical_pin.strip().upper()
        alternatives = [p for p in component.pins if p.strip().upper() == upper]
        return {
            "found": False,
            "refdes": refdes,
            "physical_pin": physical_pin,
            "similar": alternatives[:10],
            "pin_total": len(component.pins),
        }
    data = _pin_json(pin, component)
    data["found"] = True
    net = design.nets.get(pin.net) if pin.net else None
    if net is not None:
        data["net_detail"] = {
            "node_total": len(net.nodes),
            "is_pseudo": net.is_pseudo,
            "peers": [
                {
                    "refdes": node.refdes,
                    "physical_pin": node.physical_pin,
                    "pin_name": node.pin_name,
                    "part_name": design.components[node.refdes].part_name
                    if node.refdes in design.components
                    else None,
                }
                for node in net.nodes
                if node.refdes != refdes or node.physical_pin != physical_pin
            ][:50],
        }
    data["notes"] = [NOTES_NET_IS_NOT_DIRECTION]
    return data


# ---------------------------------------------------------------- 邻居与搜索


#: 节点数超过该阈值的网络视为"大网络"（电源/地/总线），默认折叠而不逐条展开。
#: 该行为移植自本项目作者既有仓库 Gary-Hobson/skills `query_netlist.py::cmd_peripheral`
#: （commit 5279c49310fd，作者本人所有，已授权使用）。
DEFAULT_MAX_NET_NODES = 20


def neighbors_query(
    design: Design,
    graph: CircuitGraph,
    refdes: str,
    depth: int = 1,
    limit: int = 200,
    include_ground: bool = False,
    max_net_nodes: int = DEFAULT_MAX_NET_NODES,
) -> dict[str, Any]:
    component = design.components.get(refdes)
    if component is None:
        return {"found": False, "refdes": refdes, "hint": "位号不存在"}
    depth = max(1, min(depth, 3))
    frontier = {refdes}
    visited = {refdes}
    levels: list[dict[str, Any]] = []
    truncated = False
    edges: list[dict[str, Any]] = graph.neighbors(refdes, include_ground=include_ground, limit=limit)

    # 大网络折叠：只给出汇总（网络名 + 节点数 + 少量对端），不逐条展开，避免上下文被电源/地淹没
    collapsed: dict[str, dict[str, Any]] = {}
    if max_net_nodes > 0:
        kept: list[dict[str, Any]] = []
        for edge in edges:
            net = design.nets.get(edge["net"])
            if net is not None and not net.is_pseudo and len(net.nodes) > max_net_nodes:
                entry = collapsed.setdefault(
                    edge["net"],
                    {"net": edge["net"], "node_total": len(net.nodes), "peers_sample": [], "reason": f"节点数 > {max_net_nodes}，判定为电源/地/总线类网络"},
                )
                if len(entry["peers_sample"]) < 5:
                    entry["peers_sample"].append(f"{edge['peer_refdes']}.{edge['peer_pin']}")
                continue
            kept.append(edge)
        edges = kept
    collapsed_summary = [collapsed[key] for key in sorted(collapsed)]
    for level in range(1, depth + 1):
        next_frontier: set[str] = set()
        level_nodes: list[dict[str, Any]] = []
        for node in sorted(frontier):
            for edge in graph.neighbors(node, include_ground=include_ground, limit=limit):
                peer = edge["peer_refdes"]
                if peer in visited:
                    continue
                next_frontier.add(peer)
                level_nodes.append({**edge, "from": node})
                if len(level_nodes) >= limit:
                    truncated = True
                    break
            if truncated:
                break
        levels.append({"depth": level, "nodes": level_nodes})
        visited |= next_frontier
        frontier = next_frontier
        if not frontier or truncated:
            break
    return {
        "found": True,
        "refdes": refdes,
        "part_name": component.part_name,
        "value": component.value,
        "category": component.category,
        "pages": component.pages,
        "direct_edges": edges,
        "direct_edge_total": len(edges),
        "collapsed_nets": collapsed_summary,
        "collapsed_net_count": len(collapsed_summary),
        "max_net_nodes": max_net_nodes,
        "levels": levels,
        "include_ground": include_ground,
        "truncated": truncated,
        "notes": [
            NOTES_NET_IS_NOT_DIRECTION,
            NOTES_GROUND_NOT_MERGED,
            "节点数超过 max_net_nodes 的网络被折叠进 collapsed_nets（仍然列出，不会被静默丢弃）。",
        ],
    }


def search(
    design: Design,
    keyword: str,
    limit: int = 50,
    kinds: Iterable[str] = ("component", "net", "pin", "property"),
) -> dict[str, Any]:
    needle = keyword.strip().upper()
    kinds = set(kinds)
    results: dict[str, list[dict[str, Any]]] = {"components": [], "nets": [], "pins": [], "properties": []}
    totals = {k: 0 for k in results}

    for refdes, component in sorted(design.components.items()):
        if "component" in kinds:
            haystacks = [refdes, component.part_name or "", component.value or "", component.primitive or ""]
            if any(needle in h.upper() for h in haystacks):
                totals["components"] += 1
                if len(results["components"]) < limit:
                    results["components"].append(
                        {
                            "refdes": refdes,
                            "part_name": component.part_name,
                            "value": component.value,
                            "category": component.category,
                            "pages": component.pages,
                        }
                    )
        if "property" in kinds:
            for key, value in component.properties.items():
                if needle in key.upper() or needle in str(value).upper():
                    totals["properties"] += 1
                    if len(results["properties"]) < limit:
                        results["properties"].append(
                            {"refdes": refdes, "key": key, "value": value}
                        )
                    break
        if "pin" in kinds:
            for physical, pin in sorted(component.pins.items()):
                if pin.pin_name and needle in pin.pin_name.upper():
                    totals["pins"] += 1
                    if len(results["pins"]) < limit:
                        results["pins"].append(
                            {
                                "refdes": refdes,
                                "physical_pin": physical,
                                "pin_name": pin.pin_name,
                                "net": pin.net,
                                "part_name": component.part_name,
                            }
                        )
                    break

    for name, net in sorted(design.nets.items()):
        if "net" in kinds and needle in name.upper():
            totals["nets"] += 1
            if len(results["nets"]) < limit:
                results["nets"].append(
                    {"name": name, "nodes": len(net.nodes), "is_pseudo": net.is_pseudo, "pages": net.pages}
                )

    truncated = {k: totals[k] > len(results[k]) for k in results}
    return {
        "keyword": keyword,
        "totals": totals,
        "results": results,
        "truncated": truncated,
        "limit": limit,
        "notes": ["检索忽略大小写；网络名与位号的规范值未被修改。"],
    }


# ---------------------------------------------------------------- 路径


def paths_query(
    design: Design,
    graph: CircuitGraph,
    start: str,
    goal: str,
    max_depth: int = 6,
    max_paths: int = 5,
    allow_shunt: bool = False,
    max_fanout: int = 60,
    include_ground: bool = False,
    exclude_nets: Iterable[str] | None = None,
) -> dict[str, Any]:
    if start not in design.components:
        return {"found": False, "hint": f"起点器件 {start} 不存在"}
    if goal not in design.components:
        return {"found": False, "hint": f"终点器件 {goal} 不存在"}
    excluded = [n for n in (exclude_nets or ()) if n]
    paths, truncated = graph.find_paths(
        start,
        goal,
        max_depth=max_depth,
        max_paths=max_paths,
        allow_shunt=allow_shunt,
        max_fanout=max_fanout,
        include_ground=include_ground,
        exclude_nets=excluded,
    )
    return {
        "found": bool(paths),
        "start": start,
        "goal": goal,
        "path_count": len(paths),
        "paths": [p.to_json() for p in paths],
        "truncated": truncated,
        "max_depth": max_depth,
        "max_fanout": max_fanout,
        "include_ground": include_ground,
        "exclude_nets": excluded,
        "notes": [
            NOTES_NET_IS_NOT_DIRECTION,
            NOTES_SERIES_KEPT,
            "路径中的 via_component 必须逐一核对，特别是 0Ω/磁珠/DNP 器件与未确定状态的开关器件。",
            "默认跳过接地网络及超过 max_fanout 的高扇出网络；可用 --max-fanout / --exclude-net 调整。",
        ],
    }


# ---------------------------------------------------------------- BOM


def bom_lookup(design: Design, refdes: str) -> dict[str, Any]:
    component = design.components.get(refdes)
    matches = [b for b in design.bom_lines if refdes in b.refdes]
    if component is None and not matches:
        return {"found": False, "refdes": refdes, "hint": "位号既不在网表也不在 BOM 中"}
    lines = [b.to_json() for b in matches]
    from ..model.assembly import design_assembly_states

    state = design_assembly_states(design).get(refdes)
    return {
        "assembly_state": state.to_json() if state else None,
        "found": True,
        "refdes": refdes,
        "component": _component_stub(component, refdes),
        "dnp_hint_from_schematic": is_dnp(component) if component else None,
        "bom_lines": lines,
        "bom_line_count": len(lines),
        "discrepancies": _bom_discrepancies(component, matches),
        "notes": [
            "BOM 是物料清单，不是装配确认；DNP/不装判定需同时核对装配图或制造 BOM。",
        ],
    }


def _bom_discrepancies(component: Component | None, matches: list) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if component is None:
        return out
    if not matches:
        out.append({"code": "refdes_missing_in_bom", "detail": f"{component.refdes} 在 BOM 中没有对应记录"})
        return out
    for line in matches:
        if line.footprint and component.footprint:
            if line.footprint.strip().upper() not in component.footprint.strip().upper() and (
                component.footprint.strip().upper() not in line.footprint.strip().upper()
            ):
                out.append(
                    {
                        "code": "footprint_mismatch",
                        "detail": f"BOM 封装 {line.footprint} vs 网表封装 {component.footprint}",
                        "bom_line": line.index,
                    }
                )
    return out


# ---------------------------------------------------------------- 校验


def validate_design(design: Design, graph: CircuitGraph) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(code: str, ok: bool, detail: str, level: str = "error", **context: Any) -> None:
        checks.append(
            {"code": code, "status": "PASS" if ok else "FAIL", "level": level, "detail": detail, "context": context}
        )

    # 1. 网络中的每个节点都必须能解析到器件与引脚
    unresolved_nodes = [
        {"net": name, "refdes": node.refdes, "physical_pin": node.physical_pin}
        for name, net in design.nets.items()
        for node in net.nodes
        if node.refdes not in design.components
        or node.physical_pin not in design.components[node.refdes].pins
    ]
    check(
        "net_nodes_resolvable",
        not unresolved_nodes,
        f"{len(unresolved_nodes)} 个网络节点无法解析到器件引脚",
        examples=unresolved_nodes[:5],
    )

    # 2. 每个引脚最多属于一个网络
    multi = []
    for refdes, component in design.components.items():
        seen: dict[str, str] = {}
        for net_name, net in design.nets.items():
            for node in net.nodes:
                if node.refdes != refdes:
                    continue
                key = node.physical_pin
                if key in seen and seen[key] != net_name:
                    multi.append({"refdes": refdes, "pin": key, "nets": [seen[key], net_name]})
                seen[key] = net_name
    check("pin_single_net", not multi, f"{len(multi)} 个引脚出现在多个网络中", examples=multi[:5])

    # 3. 伪网络与真实网络必须完全分离
    pseudo_nets = [n for n, net in design.nets.items() if net.is_pseudo]
    real_pins = {(n.refdes, n.physical_pin) for name, net in design.nets.items() if not net.is_pseudo for n in net.nodes}
    pseudo_pins = {(n.refdes, n.physical_pin) for name, net in design.nets.items() if net.is_pseudo for n in net.nodes}
    check(
        "pseudo_net_separated",
        not (real_pins & pseudo_pins),
        f"真实网络与伪网络（{pseudo_nets}）共享 {len(real_pins & pseudo_pins)} 个引脚",
    )

    # 4. 库引脚数 == 已连接引脚数 + 未连接引脚数
    library_pins = sum(len(c.pins) for c in design.components.values())
    connected = len(real_pins) + len(pseudo_pins)
    check(
        "pin_bookkeeping",
        library_pins == connected,
        f"库引脚 {library_pins} vs 网表引脚 {connected}",
        level="warning",
        difference=library_pins - connected,
    )

    # 5. 属性名合法的网络（网络名非空、无未转义引号）
    bad_names = [n for n in design.nets if not n.strip() or "'" in n]
    check("net_names_wellformed", not bad_names, f"{len(bad_names)} 个网络名异常", examples=bad_names[:5])

    # 6. 器件位号唯一
    check(
        "refdes_unique",
        len(design.components) == len(set(design.components)),
        f"器件数 {len(design.components)}，唯一位号数 {len(set(design.components))}",
    )

    # 7. 孤立网络（只有 1 个节点）单独列出，不静默忽略
    single_node = sorted(n for n, net in design.nets.items() if not net.is_pseudo and len(net.nodes) == 1)
    checks.append(
        {
            "code": "single_node_nets",
            "status": "INFO",
            "level": "info",
            "detail": f"{len(single_node)} 个网络只有 1 个连接节点",
            "context": {"examples": single_node[:10]},
        }
    )

    failed = [c for c in checks if c["status"] == "FAIL"]
    warnings = [c for c in checks if c["status"] == "PASS" and c["level"] == "warning" and c.get("context")]
    return {
        "design_id": design.design_id,
        "checks": checks,
        "passed": len([c for c in checks if c["status"] == "PASS"]),
        "failed": len(failed),
        "info": len([c for c in checks if c["status"] == "INFO"]),
        "notes": warnings,
        "conclusion": "ALL_CHECKS_PASSED" if not failed else "CHECKS_FAILED",
    }
