"""Cadence 语义常量与规则（含第三方许可材料的改编）。

来源与许可
----------
本文件中的 Cadence 引脚电气类型映射表与 DNP 属性规则**改编自**：

    Seeed-Studio/ai-skills · skills/schematic-analyzer/scripts/tools/cadence/xml_parser.py
    commit 32a1f21b834bcb08bd273e155d70257dd3d5dbef
    MIT License · Copyright (c) 2026 Seeed Studio

改动（不是逐字复制）：
* ``normalize_pin_type`` 增加**门控**：``type=4`` 视为"库作者未设置"，不解释为 passive；
* 增加本项目在真实数据上观测到的 DNP 命名约定（``DNP_`` 前缀）；
* 增加 `NC` 不得当作 DNP 的显式约束（与上游一致，并写明理由）。

实测校准（真实工程 41-DT-1V1，1170 个器件引脚）
------------------------------------------------
* ``type`` 分布：4 → 1089，7 → 78，0 → 3。
* 非 4 值确实有意义：U3(HPM6E8Y) 的 74 个电源脚（VSS/VDD_SOC/DCDC_IN/DCDC_LP/DCDC_GND/
  VANA/VREFH 等）均为 ``type=7``；Q1/Q2/Q3 的栅极均为 ``type=0``（input），
  与 pstchip 中的 ``INPUT_LOAD='(*)'`` 互为旁证。
* **但** ``type=4`` 并不代表 passive：U1(SCT2434) 的 VIN_1/VIN_2、U2(SGM61020) 的 VIN 都是 4，
  即库作者没有设置这些引脚的电气类型。

结论：只有非 4 值可以作为（结构性的）电气角色证据；4 必须记为"未设置"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Cadence 数字引脚类型 → 电气类型（改编自 Seeed，MIT）
CADENCE_PIN_TYPES: dict[str, str] = {
    "0": "input",
    "1": "output",
    "2": "bidirectional",
    "3": "tri_state",
    "4": "unspecified",  # 上游标注为 passive；实测为"库作者未设置"，故改名
    "5": "open_collector",
    "6": "open_emitter",
    "7": "power_in",
}

#: 只有这些电气类型可以当作角色证据（4=unspecified 不算）
EVIDENTIAL_PIN_TYPES = frozenset({"input", "output", "bidirectional", "tri_state", "open_collector", "open_emitter", "power_in"})

#: 属性式 DNP 规则（改编自 Seeed，MIT；键名不区分大小写）
CADENCE_DNP_PROP_RULES: tuple[tuple[str, frozenset[str]], ...] = (
    ("ASSY", frozenset({"DNP"})),
    ("DNP", frozenset({"TRUE", "1", "YES", "Y"})),
    ("DNI", frozenset({"TRUE", "1", "YES", "Y"})),
    ("POPULATE", frozenset({"NO", "FALSE", "0"})),
    ("EXCLUDE_FROM_BOM", frozenset({"TRUE", "1", "YES"})),
    ("STATUS", frozenset({"DNP", "DNI", "DO NOT POPULATE", "NOT FITTED", "NF"})),
    ("装配状态", frozenset({"不装", "不焊接", "未装", "空贴"})),
)

#: 取值完全等于这些字符串时视为 DNP（改编自 Seeed，MIT）
CADENCE_DNP_VALUE_MARKERS: frozenset[str] = frozenset(
    {"DNP", "DNI", "NF", "NO STUFF", "DNS", "DO NOT POPULATE", "NOT FITTED"}
)

#: 本项目在真实数据上观测到的命名约定：VALUE/PART_NAME 以 `DNP_` 开头
LOCAL_DNP_PREFIX = re.compile(r"^DNP[_-]", re.IGNORECASE)

#: 明确**不**作为 DNP 的信号（与上游一致）：`NC` 在这个工程里是正经网络名，
#: 未连接由 PortInstScalar 的 IsNoConnect 表达，两者不可混用。
NOT_DNP_MARKERS: frozenset[str] = frozenset({"NC", "N/C", "NO CONNECT"})


@dataclass(frozen=True)
class PinTypeInfo:
    raw: str | None
    electrical_type: str | None
    evidential: bool
    note: str

    def to_json(self) -> dict:
        return {
            "raw": self.raw,
            "electrical_type": self.electrical_type,
            "evidential": self.evidential,
            "note": self.note,
        }


def normalize_pin_type(raw: str | None) -> PinTypeInfo:
    """把 XML 的 ``type`` 属性规范化，并说明它是否可作为角色证据。"""

    if raw is None or raw == "":
        return PinTypeInfo(None, None, False, "XML 未提供引脚类型")
    key = str(raw).strip()
    electrical = CADENCE_PIN_TYPES.get(key)
    if electrical is None:
        return PinTypeInfo(key, None, False, f"未知的 Cadence 引脚类型码 {key}")
    if electrical == "unspecified":
        return PinTypeInfo(
            key,
            None,
            False,
            "type=4：库作者未设置电气类型（实测 U1/U2 的 VIN 也是 4），不能当作 passive 使用",
        )
    return PinTypeInfo(key, electrical, electrical in EVIDENTIAL_PIN_TYPES, f"type={key} → {electrical}")


def dnp_signals(properties: dict[str, str], *, value: str | None = None, part_name: str | None = None) -> list[str]:
    """返回 DNP 线索（每条都说明来源），没有则返回空列表。"""

    signals: list[str] = []
    upper_props = {str(k).upper(): (str(v) if v is not None else "") for k, v in properties.items()}
    for prop, values in CADENCE_DNP_PROP_RULES:
        raw = upper_props.get(prop.upper())
        if raw and raw.strip().upper() in values:
            signals.append(f"属性 {prop}={raw}")
    for candidate, label in ((value, "VALUE"), (part_name, "PART_NAME")):
        if not candidate:
            continue
        text = candidate.strip()
        if text.upper() in NOT_DNP_MARKERS:
            continue
        if text.upper() in CADENCE_DNP_VALUE_MARKERS:
            signals.append(f"{label}={text} 命中 DNP 标记")
        elif LOCAL_DNP_PREFIX.match(text):
            signals.append(f"{label}={text} 命中本工程 DNP_ 前缀约定")
    return signals


#: 位号前缀 → 语义类别。**移植自**本项目作者的既有仓库
#: Gary-Hobson/skills `netlist-query/scripts/parse_netlist.py::classify_component`
#: （commit 5279c49310fd，作者本人所有，已授权使用），并补充本工程观测到的前缀。
REFDES_CATEGORIES: dict[str, str] = {
    "R": "resistor",
    "C": "capacitor",
    "L": "inductor",
    "FB": "ferrite_bead",
    "FL": "ferrite_bead",
    "D": "diode",
    "LED": "led",
    "Q": "transistor",
    "U": "ic",
    "IC": "ic",
    "J": "connector",
    "CON": "connector",
    "P": "connector",
    "TP": "testpoint",
    "F": "fuse",
    "Y": "crystal",
    "X": "crystal",
    "SW": "switch",
    "S": "switch",
    "MTG": "mechanical",
    "M": "mechanical",
    "T": "transformer",
    "K": "relay",
    "Z": "other",
}


def classify_refdes(refdes: str) -> tuple[str | None, str]:
    """按位号前缀给出语义类别，返回 ``(类别, 匹配到的前缀)``。

    只在**前缀最长匹配**处命中（``FB1`` 归 ferrite_bead 而不是 fuse）。
    类别是命名约定派生的启发式信息，不是器件功能的证据。
    """

    upper = (refdes or "").upper()
    prefix_match = re.match(r"^([A-Z]+)", upper)
    if not prefix_match:
        return None, ""
    prefix = prefix_match.group(1)
    for key in sorted(REFDES_CATEGORIES, key=len, reverse=True):
        if prefix.startswith(key):
            return REFDES_CATEGORIES[key], key
    return None, prefix


#: 当位号前缀为泛用 U/IC 时，依据库器件名（primitive）明确前缀细化分类
PRIMITIVE_CATEGORY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("INDUC_", "inductor"),
    ("DIODE_", "diode"),
    ("TVS_", "diode"),
    ("CAP_", "capacitor"),
    ("RES_", "resistor"),
    ("FB_", "ferrite_bead"),
    ("CON_", "connector"),
    ("CRYSTAL_", "crystal"),
)


def classify_component(
    refdes: str,
    *,
    primitive: str | None = None,
    part_name: str | None = None,
) -> tuple[str | None, str, str]:
    """结合位号前缀与库器件前缀判定类别，返回 ``(类别, 命中标记, 来源)``。"""

    category, matched = classify_refdes(refdes)
    if category == "ic":
        for text, source in ((primitive, "primitive_prefix"), (part_name, "part_name_prefix")):
            if not text:
                continue
            upper = text.strip().upper()
            for prefix, refined in PRIMITIVE_CATEGORY_PREFIXES:
                if upper.startswith(prefix):
                    return refined, prefix.rstrip("_"), source
    return category, matched, "refdes_prefix"
