"""装配状态判定（BOM 结构证据优先，命名线索仅作补充）。

背景（真实数据，2026-11-05 实测）
--------------------------------
本工程的 `41-DT-1V1焊接BOM.xlsx` 是**焊接/装配 BOM**：它覆盖 322 个位号中的 311 个，
未列入的 11 个恰好是：

* `C12, R32, R33, R73, R76, R116` —— 值以 `DNP_` 开头的 6 个器件（命名线索被 BOM 独立确证）；
* `MTG1..MTG4` —— 机械件，装配 BOM 不含它们属正常；
* `R24` —— 值为 **`NDP_10K`**（疑似 `DNP_10K` 笔误），命名规则漏判，**只有 BOM 能发现**。

结论（对应 quota.md #35）：
1. 装配状态以 BOM 是否收录为准（structural），命名约定只作补充（heuristic）；
2. 机械件不在 BOM 中**不等于**未贴装，必须按位号类别排除；
3. 命名的 DNP 标记可能有笔误（`NDP`），不能作为唯一依据。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..parsers.cadence_semantics import dnp_signals
from .schema import Component, Design

MECHANICAL_CATEGORIES = frozenset({"mechanical"})

#: 真实数据里观测到的笔误写法：R24 的值为 `NDP_10K`（疑为 DNP 笔误）。
#: 其余 DNP 判定统一复用 parsers.cadence_semantics.dnp_signals，避免两套正则漂移。
TYPO_NAME_PATTERN = r"\bNDP\b"

STATE_NOT_PLACED = "NOT_PLACED"
STATE_PLACED = "PLACED"
STATE_UNKNOWN = "UNKNOWN"


@dataclass
class AssemblyState:
    refdes: str
    state: str
    strength: str  # structural | heuristic | unknown
    reasons: list[str] = field(default_factory=list)
    conflict: bool = False

    def to_json(self) -> dict:
        return {
            "refdes": self.refdes,
            "state": self.state,
            "strength": self.strength,
            "reasons": self.reasons,
            "conflict": self.conflict,
        }


def bom_refdes(design: Design) -> set[str]:
    """BOM 中出现的有效装贴位号集合（排除显式标为 DNP 的行）。"""

    return {
        refdes
        for line in design.bom_lines
        if line.assembly_state != "DNP"
        for refdes in line.refdes
    }


def bom_dnp_refdes(design: Design) -> dict[str, list[str]]:
    """BOM 中显式标为 DNP 的位号 → 依据列表。"""

    out: dict[str, list[str]] = {}
    for line in design.bom_lines:
        if line.assembly_state != "DNP":
            continue
        reason = line.assembly_evidence or f"BOM 第 {line.index} 行标记为 DNP"
        for refdes in line.refdes:
            out.setdefault(refdes, []).append(reason)
    return out


def _naming_signals(component: Component) -> list[str]:
    """命名/属性层面的未贴装线索（统一取自 cadence_semantics.dnp_signals）。"""

    signals = list(dnp_signals(component.properties, value=component.value, part_name=component.part_name))
    for label, text in (("VALUE", component.value), ("PART_NAME", component.part_name), ("PRIMITIVE", component.primitive)):
        if text and re.search(TYPO_NAME_PATTERN, text.upper()):
            signals.append(f"{label}={text} 命中疑似笔误的未贴装线索（NDP）")
            break
    return signals


def resolve_assembly_state(
    component: Component,
    bom_refdes_set: set[str],
    bom_available: bool,
    bom_dnp_reasons: list[str] | None = None,
) -> AssemblyState:
    """判定装配状态：BOM 结构证据优先，命名线索补充。"""

    naming = _naming_signals(component)
    is_mechanical = (component.category or "") in MECHANICAL_CATEGORIES

    if not bom_available:
        if naming:
            return AssemblyState(
                component.refdes, STATE_NOT_PLACED, "heuristic", naming + ["缺少装配 BOM，仅有命名线索"]
            )
        return AssemblyState(component.refdes, STATE_UNKNOWN, "unknown", ["缺少装配 BOM，也无命名线索"])

    in_bom = component.refdes in bom_refdes_set
    if bom_dnp_reasons:
        if in_bom:
            return AssemblyState(
                component.refdes,
                STATE_NOT_PLACED,
                "structural",
                [*bom_dnp_reasons, "冲突：该位号同时出现在 BOM 的装贴行与 DNP 行，按保守策略记为未贴装"],
                conflict=True,
            )
        return AssemblyState(component.refdes, STATE_NOT_PLACED, "structural", [*bom_dnp_reasons, *naming])

    if in_bom:
        state = AssemblyState(component.refdes, STATE_PLACED, "structural", ["该位号列入焊接 BOM"])
        if naming:
            state.conflict = True
            state.reasons.append(
                "冲突：命名显示未贴装但该位号在焊接 BOM 中 → " + "；".join(naming) + "（以 BOM 为准，需人工确认）"
            )
        return state

    if is_mechanical:
        return AssemblyState(
            component.refdes,
            STATE_UNKNOWN,
            "structural",
            ["该位号未列入焊接 BOM，但属于机械件（装配 BOM 通常不含机械件）→ 不能据此判定未贴装"],
        )

    reasons = ["该位号未列入焊接 BOM（装配 BOM 覆盖 %d 个位号）" % len(bom_refdes_set)]
    reasons.extend(naming)
    if not naming:
        reasons.append("命名层无 DNP 线索 → 仅凭 BOM 缺失判定，建议复核 BOM 版本")
    return AssemblyState(component.refdes, STATE_NOT_PLACED, "structural", reasons)


def design_assembly_states(design: Design) -> dict[str, AssemblyState]:
    """对全设计计算装配状态（供电源树、报告与查询共用）。"""

    bom_set = bom_refdes(design)
    dnp_map = bom_dnp_refdes(design)
    available = bool(design.bom_lines)
    return {
        refdes: resolve_assembly_state(component, bom_set, available, dnp_map.get(refdes))
        for refdes, component in design.components.items()
    }


def is_not_placed(design: Design, refdes: str, states: dict[str, AssemblyState] | None = None) -> bool:
    states = states or design_assembly_states(design)
    state = states.get(refdes)
    return bool(state and state.state == STATE_NOT_PLACED)
