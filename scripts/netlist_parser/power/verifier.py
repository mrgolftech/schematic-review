"""电源树确定性验证器。

验证器只做可以确定核验的事情（对应 AGENTS.md 7.2 步骤 E）：

* 器件、物理引脚、网络是否真实存在，引用是否与实际网表一致；
* 有向边是否被实际连接支持（上游网络、下游网络、串联器件是否完整）；
* 是否把接地、控制、反馈或伪网络误当作电源输出；
* 图中是否出现供电环路；
* 电压声明是否与**有来源的**约束冲突。

无法确定性核验的语义属性只能标记为"待确认"，不会因为写了规则就当作已验证。
验证器也不会把 Agent 的推断自动升级为 VERIFIED；缺少手册级证据的 VERIFIED
会被降级为 PROPOSED 并记录原因。
"""

from __future__ import annotations

import re
from typing import Any

from ..model.assembly import STATE_NOT_PLACED, design_assembly_states
from ..model.circuit_graph import CircuitGraph, is_dnp, is_ground_like
from ..model.schema import Design
from .schema import (
    Evidence,
    normalize_evidence,
    PinRef,
    PowerEdge,
    PowerTree,
    Rail,
    Stage,
    VerificationCheck,
)

CONTROL_NET_PATTERNS = (
    r"^FB(_|$)",
    r"_EN$",
    r"_ENN$",
    r"_FB$",
    r"_PG$",
    r"_PGOOD$",
    r"_BOOT$",
    r"_BST$",
    r"_COMP$",
    r"_SS$",
    r"_RT$",
    r"_SYNC$",
    r"_ILIM$",
)

SWITCH_NODE_PATTERNS = (r"^SW$", r"^SW\d+$", r"^SW(_|$)", r"^LX(_|$)")

POWER_PIN_PATTERNS = (r"^VDD", r"^VCC", r"^AVDD", r"^DVDD", r"^VIN", r"^VBAT", r"^V_", r"^VBUS", r"^VANA")

#: 串联元件位号前缀（用于"串联器件是否完整"检查）
SERIES_PREFIXES = ("FB", "FL", "F", "L", "R", "JP")


class _Checker:
    def __init__(self, design: Design, graph: CircuitGraph, tree: PowerTree) -> None:
        self.design = design
        self.graph = graph
        self.tree = tree
        self.checks: list[VerificationCheck] = []
        self.node_ids = tree.node_ids()
        self.node_net = _node_net_map(tree)

    def _net_of_node(self, node_id: str) -> str | None:
        return self.node_net.get(node_id)

    def _resolve_net(self, ref: str | None) -> str | None:
        """字段可能引用节点 ID（如 ``rail:VCC_IN``），也可能直接写网络名。"""

        if not ref:
            return None
        if ref in self.node_net:
            return self.node_net[ref]
        return ref

    def check(self, code: str, ok: bool, detail: str, level: str = "error", target: str | None = None, **context: Any) -> bool:
        self.checks.append(
            VerificationCheck(
                code=code,
                status="PASS" if ok else "FAIL",
                level=level,
                detail=detail,
                target=target,
                context=context,
            )
        )
        return ok

    def adjust(self, code: str, detail: str, target: str | None = None, **context: Any) -> None:
        self.checks.append(
            VerificationCheck(
                code=code, status="ADJUSTED", level="warning", detail=detail, target=target, context=context
            )
        )

    def info(self, code: str, detail: str, target: str | None = None, **context: Any) -> None:
        self.checks.append(
            VerificationCheck(
                code=code, status="INFO", level="info", detail=detail, target=target, context=context
            )
        )

    # ------------------------------------------------------------ 引用核验

    def pin_exists(self, ref: PinRef) -> bool:
        component = self.design.components.get(ref.refdes)
        if component is None:
            self.check(
                "refdes_exists",
                False,
                f"{ref.refdes} 在网表中不存在",
                refdes=ref.refdes,
                target=f"{ref.refdes}.{ref.pin}",
            )
            return False
        pin = component.pins.get(ref.pin)
        if pin is None:
            self.check(
                "physical_pin_exists",
                False,
                f"{ref.refdes} 没有物理引脚 {ref.pin}",
                refdes=ref.refdes,
                target=f"{ref.refdes}.{ref.pin}",
                available=sorted(component.pins)[:20],
            )
            return False
        if ref.net and pin.net != ref.net:
            self.check(
                "pin_net_consistency",
                False,
                f"{ref.refdes}.{ref.pin} 实际在网络上 {pin.net}，声明为 {ref.net}",
                target=f"{ref.refdes}.{ref.pin}",
                actual=pin.net,
                declared=ref.net,
            )
            return False
        return True

    def net_exists(self, name: str, target: str) -> bool:
        net = self.design.nets.get(name)
        if net is None:
            self.check("net_exists", False, f"网络 {name} 在网表中不存在", target=target)
            return False
        if net.is_pseudo:
            self.check(
                "net_not_pseudo",
                False,
                f"网络 {name} 是 PSTWRITER 伪网络（{net.pseudo_reason}），不能作为电源节点",
                target=target,
            )
            return False
        return True

    def component_nets(self, refdes: str) -> set[str]:
        component = self.design.components.get(refdes)
        if component is None:
            return set()
        return {p.net for p in component.pins.values() if p.net}

    # ------------------------------------------------------------ 各实体检查

    def check_nodes(self) -> None:
        for node in self.tree.nodes:
            if not self.net_exists(node.net, f"node:{node.id}"):
                node.status = "REJECTED"
                continue
            if is_ground_like(node.net):
                self.check(
                    "node_not_ground",
                    False,
                    f"中间节点 {node.id} 指向接地网络 {node.net}",
                    target=node.id,
                )
                node.status = "REJECTED"
            if node.kind == "switch_node":
                node.notes.append("开关节点不是电源输出，其上电压是开关波形，不能作为供电轨使用")

    def check_sources(self) -> None:
        for source in self.tree.sources:
            if not self.net_exists(source.net, f"source:{source.id}"):
                source.status = "REJECTED"
                continue
            if is_ground_like(source.net):
                self.check(
                    "source_not_ground",
                    False,
                    f"电源输入 {source.id} 指向接地网络 {source.net}",
                    target=source.id,
                )
                source.status = "REJECTED"
                continue
            structural = [e for e in source.evidence if e.strength in {"structural", "datasheet"}]
            if not structural:
                self.adjust(
                    "source_requires_structural_evidence",
                    f"电源输入 {source.id} 缺少结构性证据（连接器/保护器件/手册），降级为 PROPOSED",
                    target=source.id,
                )
                if source.status == "VERIFIED":
                    source.status = "PROPOSED"
            if source.voltage and source.voltage.source == "name_hint":
                _append_note(source.notes, "电压值仅为网络命名线索，未经数据手册核实")
        self.check(
            "sources_have_evidence",
            all(s.evidence for s in self.tree.sources) if self.tree.sources else True,
            f"{len(self.tree.sources)} 个电源输入",
            level="warning",
        )

    def check_rails(self) -> None:
        for rail in self.tree.rails:
            if not self.net_exists(rail.net, f"rail:{rail.id}"):
                rail.status = "REJECTED"
                continue
            if is_ground_like(rail.net) or any(re.search(p, rail.net.upper()) for p in SWITCH_NODE_PATTERNS):
                self.check(
                    "rail_not_ground_or_switch_node",
                    False,
                    f"电源轨 {rail.id}（{rail.net}）是接地或开关节点网络，不能当作电源输出",
                    target=rail.id,
                )
                rail.status = "REJECTED"
                continue
            conflicting = [
                node
                for node in self.tree.nodes
                if node.net == rail.net and node.kind in {"switch_node", "internal_regulator_cap"}
            ]
            if conflicting:
                self.check(
                    "rail_not_internal_node",
                    False,
                    f"电源轨 {rail.id}（{rail.net}）与树中声明的 {conflicting[0].kind} 节点 {conflicting[0].id} 同网，"
                    "不能同时作为供电轨",
                    target=rail.id,
                )
                rail.status = "REJECTED"
                continue
            if any(re.search(p, rail.net.upper()) for p in CONTROL_NET_PATTERNS):
                self.check(
                    "rail_not_control_net",
                    False,
                    f"电源轨 {rail.id}（{rail.net}）看起来是使能/反馈/控制网络，不能当作电源输出",
                    target=rail.id,
                )
                rail.status = "REJECTED"
                continue
            for ref in rail.produced_by:
                if not self.pin_exists(ref):
                    rail.status = "REJECTED"
            if rail.produced_by and rail.status == "VERIFIED":
                has_datasheet = any(e.strength == "datasheet" for e in rail.evidence)
                if not has_datasheet:
                    self.adjust(
                        "rail_verified_requires_datasheet",
                        f"电源轨 {rail.id} 标注为 VERIFIED 但缺少数据手册级证据，降级为 PROPOSED",
                        target=rail.id,
                    )
                    rail.status = "PROPOSED"
            if rail.voltage is None:
                _append_note(rail.notes, "电压值未知：未找到有来源的电压声明")
            elif rail.voltage.source == "name_hint":
                _append_note(rail.notes, "电压值仅为网络命名线索，未经数据手册核实")

    def check_stages(self) -> None:
        for stage in self.tree.stages:
            component = self.design.components.get(stage.refdes)
            if component is None:
                self.check("stage_refdes_exists", False, f"级 {stage.id} 的器件不存在", target=stage.id)
                stage.status = "REJECTED"
                continue
            nets = self.component_nets(stage.refdes)
            input_net = self._resolve_net(stage.input_rail)
            output_net = self._resolve_net(stage.output_rail)
            if stage.input_rail:
                if input_net is None or not self.net_exists(input_net, f"stage:{stage.id}"):
                    stage.status = "REJECTED"
                elif input_net not in nets:
                    self.check(
                        "stage_input_connected",
                        False,
                        f"{stage.refdes} 并未连接到声明的输入网络 {input_net}",
                        target=stage.id,
                        actual=sorted(n for n in nets if n),
                    )
                    stage.status = "REJECTED"
            if stage.output_rail:
                if output_net is None or not self.net_exists(output_net, f"stage:{stage.id}"):
                    stage.status = "REJECTED"
                elif output_net not in nets:
                    self.check(
                        "stage_output_connected",
                        False,
                        f"{stage.refdes} 并未连接到声明的输出网络 {output_net}",
                        target=stage.id,
                        actual=sorted(n for n in nets if n),
                    )
                    stage.status = "REJECTED"
                elif input_net and output_net == input_net:
                    self.check(
                        "stage_input_output_distinct",
                        False,
                        f"{stage.refdes} 的输入与输出被声明为同一网络 {input_net}",
                        target=stage.id,
                    )
                    stage.status = "REJECTED"
            for ref in stage.control_pins:
                if not self.pin_exists(ref):
                    stage.status = "REJECTED"
            if "switch" in stage.kind or stage.kind == "unknown":
                stage.notes.append("器件类型未由手册确认，仅按命名/引脚线索归类")
            if stage.status == "VERIFIED":
                has_datasheet = any(e.strength == "datasheet" for e in stage.evidence)
                if not has_datasheet:
                    self.adjust(
                        "stage_verified_requires_datasheet",
                        f"级 {stage.id}（{stage.refdes}）标注为 VERIFIED 但缺少数据手册级证据，降级为 PROPOSED",
                        target=stage.id,
                    )
                    stage.status = "PROPOSED"

    def check_edges(self) -> None:
        for edge in self.tree.edges:
            problems = 0
            if edge.from_id not in self.node_ids:
                self.check("edge_from_exists", False, f"边 {edge.id} 的起点 {edge.from_id} 不存在", target=edge.id)
                problems += 1
            if edge.to_id not in self.node_ids:
                self.check("edge_to_exists", False, f"边 {edge.id} 的终点 {edge.to_id} 不存在", target=edge.id)
                problems += 1
            for ref in edge.pins:
                if not self.pin_exists(ref):
                    problems += 1
            if problems:
                edge.status = "REJECTED"
                continue

            from_net = self._net_of_node(edge.from_id)
            to_net = self._net_of_node(edge.to_id)
            if edge.via:
                via_nets = self.component_nets(edge.via)
                component = self.design.components.get(edge.via)
                if component is None:
                    self.check("edge_via_exists", False, f"边 {edge.id} 经过的器件 {edge.via} 不存在", target=edge.id)
                    edge.status = "REJECTED"
                    continue
                missing = [n for n in (from_net, to_net) if n and n not in via_nets]
                if missing:
                    self.check(
                        "edge_via_connects_both_nets",
                        False,
                        f"边 {edge.id} 声明经过 {edge.via}，但该器件并未连接 {missing}",
                        target=edge.id,
                        via_nets=sorted(n for n in via_nets if n),
                    )
                    edge.status = "REJECTED"
                    continue
                # 串联元件的完整性：位号为串联类前缀时，除输入输出外不应再挂其它信号网络
                if edge.via.upper().startswith(SERIES_PREFIXES) and len(
                    [n for n in via_nets if n and not is_ground_like(n)]
                ) > 2:
                    self.info(
                        "edge_series_element_extra_nets",
                        f"{edge.via} 连接了超过两个非地网络：{sorted(n for n in via_nets if n)}；"
                        "可能不是纯串联通路，需核对",
                        target=edge.id,
                    )
                assembly = design_assembly_states(self.design).get(edge.via)
                not_placed = (assembly is not None and assembly.state == STATE_NOT_PLACED) or is_dnp(component)
                if not_placed:
                    reason = (
                        "；".join(assembly.reasons) if assembly is not None else "命名层 DNP 线索"
                    )
                    edge.notes.append(f"{edge.via} 未贴装（{reason}），该边不能视为已确认导通")
                    if edge.status == "VERIFIED":
                        self.adjust(
                            "edge_verified_through_dnp",
                            f"边 {edge.id} 经过 DNP 器件 {edge.via}，不能标注为 VERIFIED，已降级",
                            target=edge.id,
                        )
                        edge.status = "PROPOSED"
            else:
                # 没有串联器件的边只能表示"同一网络内"的供电关系
                if from_net != to_net:
                    self.check(
                        "edge_without_via_requires_same_net",
                        False,
                        f"边 {edge.id} 没有经过任何器件，却跨越 {from_net} → {to_net}",
                        target=edge.id,
                    )
                    edge.status = "REJECTED"
                    continue

            if edge.to_id.startswith("rail:"):
                rail = next((r for r in self.tree.rails if r.id == edge.to_id), None)
                if rail and (is_ground_like(rail.net) or any(re.search(p, rail.net.upper()) for p in CONTROL_NET_PATTERNS)):
                    self.check(
                        "edge_target_not_control_or_ground",
                        False,
                        f"边 {edge.id} 的终点 {rail.net} 是接地或控制网络",
                        target=edge.id,
                    )
                    edge.status = "REJECTED"
                    continue

            if edge.status == "VERIFIED":
                has_datasheet = any(e.strength == "datasheet" for e in edge.evidence)
                if not has_datasheet:
                    self.adjust(
                        "edge_verified_requires_datasheet",
                        f"边 {edge.id} 标注为 VERIFIED 但只有结构性证据（无数据手册方向证据），降级为 PROPOSED",
                        target=edge.id,
                    )
                    edge.status = "PROPOSED"

    def check_loads(self) -> None:
        load_nets: dict[str, set[str]] = {}
        for load in self.tree.loads:
            ref = PinRef(refdes=load.refdes, pin=load.pin, net=load.net)
            ok = self.pin_exists(ref)
            if not self.net_exists(load.net, f"load:{load.id}"):
                ok = False
            if not ok:
                load.status = "REJECTED"
                continue
            pin = self.design.components[load.refdes].pins[load.pin]
            name = (pin.pin_name or "").upper()
            has_power_name = any(re.search(p, name) for p in POWER_PIN_PATTERNS)
            has_datasheet = any(e.strength == "datasheet" for e in load.evidence)
            if load.status == "VERIFIED" and not (has_power_name or has_datasheet):
                self.adjust(
                    "load_verified_requires_role_evidence",
                    f"负载 {load.id}（引脚名 {pin.pin_name}）标注为 VERIFIED 但缺少供电引脚角色证据，降级为 PROPOSED",
                    target=load.id,
                )
                load.status = "PROPOSED"
            load_nets.setdefault(load.net, set()).add(load.refdes)
        for load in self.tree.loads:
            if not load.rail:
                self.info("load_without_rail", f"负载 {load.id} 未归入任何电源轨", target=load.id)

    def check_cycle(self) -> None:
        adjacency: dict[str, set[str]] = {}
        for edge in self.tree.edges:
            if edge.status == "REJECTED":
                continue
            adjacency.setdefault(edge.from_id, set()).add(edge.to_id)
        visiting: set[str] = set()
        visited: set[str] = set()

        def walk(node: str, path: list[str]) -> list[str] | None:
            if node in visiting:
                return path + [node]
            if node in visited:
                return None
            visiting.add(node)
            for nxt in adjacency.get(node, ()):
                found = walk(nxt, path + [node])
                if found:
                    return found
            visiting.discard(node)
            visited.add(node)
            return None

        for node in list(adjacency):
            cycle = walk(node, [])
            if cycle:
                self.check("no_power_cycle", False, f"供电关系存在环路：{' -> '.join(cycle)}", level="warning")
                return
        self.check("no_power_cycle", True, "供电关系无环路", level="warning")

    def check_voltage_consistency(self, declared_constraints: list[dict[str, Any]]) -> None:
        """只核对**有来源的**声明之间是否矛盾，不凭空推断电压。"""

        if not declared_constraints:
            self.info("voltage_consistency_skipped", "未提供声明式电压约束，跳过电压一致性核对")
            return
        rails = {r.id: r for r in self.tree.rails}
        for constraint in declared_constraints:
            rid = constraint.get("rail") or constraint.get("stage")
            low, high = constraint.get("min_v"), constraint.get("max_v")
            declared = constraint.get("declared_nominal_v")
            if rid in rails and rails[rid].voltage and rails[rid].voltage.nominal_v is not None and low is not None and high is not None:
                value = rails[rid].voltage.nominal_v
                if not (low - 1e-9 <= value <= high + 1e-9):
                    self.check(
                        "voltage_within_declared_range",
                        False,
                        f"{rid} 声明电压 {value}V 超出有来源的允许范围 [{low}, {high}]V",
                        target=rid,
                        constraint=constraint,
                    )
                    continue
            if declared is not None and low is not None and high is not None:
                if not (low - 1e-9 <= declared <= high + 1e-9):
                    self.check(
                        "declared_nominal_within_range",
                        False,
                        f"{rid} 的标称值 {declared}V 与允许范围 [{low}, {high}]V 冲突",
                        target=str(rid),
                    )
                    continue
        self.info("voltage_consistency_checked", f"核对了 {len(declared_constraints)} 条声明式电压约束")


def _node_net_map(tree: PowerTree) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for source in tree.sources:
        mapping[source.id] = source.net
    for rail in tree.rails:
        mapping[rail.id] = rail.net
    for node in tree.nodes:
        mapping[node.id] = node.net
    for load in tree.loads:
        mapping[load.id] = load.net
    return mapping


def _append_note(notes: list[str], note: str) -> None:
    """同一条提醒只保留一次，避免重复提交验证时累积。"""

    if note not in notes:
        notes.append(note)


def _summary_checks(checker: "_Checker", tree: PowerTree) -> None:
    """为一棵通过核验的电源树留下可审计的分阶段汇总记录。"""

    def summarize(code: str, items: list, label: str) -> None:
        if not items:
            checker.info(code, f"没有{label}需要核验")
            return
        ok = [i for i in items if i.status != "REJECTED"]
        with_ds = [
            i
            for i in items
            if any(e.strength == "datasheet" for e in i.evidence)
        ]
        checker.check(
            code,
            len(ok) == len(items),
            f"{label}：{len(items)} 项引用核验，"
            f"{len(ok)} 项通过、{len(items) - len(ok)} 项被拒绝；"
            f"其中 {len(with_ds)} 项带数据手册级证据",
            level="warning" if len(ok) != len(items) else "info",
        )

    summarize("summary_nodes", tree.nodes, "中间节点")
    summarize("summary_sources", tree.sources, "电源输入")
    summarize("summary_rails", tree.rails, "电源轨")
    summarize("summary_stages", tree.stages, "变换级/串联元件")
    summarize("summary_edges", tree.edges, "供电边")
    summarize("summary_loads", tree.loads, "负载")


def verify_power_tree(
    design: Design,
    graph: CircuitGraph,
    tree: PowerTree,
    declared_constraints: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """验证电源树，就地更新各实体状态，返回验证报告。"""

    normalize_evidence(tree)
    checker = _Checker(design, graph, tree)
    mapping = checker.node_net

    duplicate_nodes = [n for n in mapping if list(mapping.values()).count(mapping[n]) > 1]
    checker.check(
        "node_ids_unique",
        len(mapping) == len(set(mapping)),
        f"电源树节点 {len(mapping)} 个，节点 ID 唯一"
        + (f"；有 {len(set(duplicate_nodes))} 个网络被多个节点引用（例如同一网络既是输入又是轨），需确认是否重复建模" if duplicate_nodes else ""),
        level="warning",
        duplicates=sorted(set(duplicate_nodes))[:10],
    )
    checker.check(
        "design_id_matches",
        tree.design_id == design.design_id,
        f"电源树 design_id={tree.design_id}，当前设计={design.design_id}",
        level="warning",
    )

    checker.check_nodes()
    checker.check_sources()
    checker.check_rails()
    checker.check_stages()
    checker.check_edges()
    checker.check_loads()
    checker.check_cycle()
    checker.check_voltage_consistency(declared_constraints or [])
    _summary_checks(checker, tree)

    failed = [c for c in checker.checks if c.status == "FAIL"]
    adjusted = [c for c in checker.checks if c.status == "ADJUSTED"]
    counts = tree.status_counts()
    status = "REJECTED_ITEMS_PRESENT" if failed else ("ADJUSTED" if adjusted else "PASS")
    report = {
        "status": status,
        "checked_at": None,
        "checks": [c.to_json() for c in checker.checks],
        "failed": len(failed),
        "adjusted": len(adjusted),
        "passed": len([c for c in checker.checks if c.status == "PASS"]),
        "info": len([c for c in checker.checks if c.status == "INFO"]),
        "trust_status_counts": counts,
        "policy": {
            "verified_requires_datasheet_evidence": True,
            "agent_assertion_never_grants_verified": True,
            "unverifiable_semantics_marked_pending": True,
        },
    }
    tree.verification = report
    if failed:
        for check in failed:
            tree.warnings.append(f"[{check.code}] {check.detail}")
    for check in adjusted:
        tree.warnings.append(f"[已降级] {check.detail}")
    return report


def make_evidence(
    design: Design,
    kind: str,
    detail: str,
    strength: str = "structural",
    refdes: str | None = None,
    net: str | None = None,
    pin: str | None = None,
    file: str | None = None,
    page: int | None = None,
) -> Evidence:
    """构造证据，自动补上文件来源（若设计记录了来源）。"""

    if file is None:
        for source in design.sources:
            if source.kind == kind:
                file = source.file
                break
    return Evidence(
        kind=kind,  # type: ignore[arg-type]
        detail=detail,
        strength=strength,  # type: ignore[arg-type]
        refdes=refdes,
        net=net,
        pin=pin,
        file=file,
        page=page,
    )
