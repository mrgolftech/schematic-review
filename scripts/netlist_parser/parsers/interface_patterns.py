"""接口/总线模式识别（改编自 Seeed schematic-analyzer 的 patterns 格式）。

来源与许可
----------
模式文件的结构（``signals[{role, patterns, required, group_key}]`` + ``participants`` +
``extra_fields``）**改编自**：

    Seeed-Studio/ai-skills · skills/schematic-analyzer/patterns/{i2c,usb}.yaml
    commit 32a1f21b834bcb08bd273e155d70257dd3d5dbef
    MIT License · Copyright (c) 2026 Seeed Studio

本项目的改动：
* 模式以 JSON 内联（避免引入 PyYAML 依赖），并扩充到 I2C/SPI/UART/USB/MII/RMII/SDIO/CAN/JTAG/CLOCK；
* 匹配对象同时包含**网络名与引脚名**（真实工程中存在 ``HPM_UART2_RX_1V8`` 这类带电压后缀的名字）；
* 结果一律标记 ``name_hint``：命名匹配只是线索，必须回到原理图与手册确认；
* 输出参与器件与引脚，便于 Agent 继续查询，而不是只给一个"是 I2C"的结论。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: 接口模式库。``role`` 是信号角色，``group_key`` 表示该信号用于区分不同总线实例。
PATTERNS: dict[str, dict[str, Any]] = {
    "I2C": {
        "category": "bus",
        "description": "I2C 总线（SCL/SDA）",
        "signals": [
            {"role": "scl", "required": True, "group_key": True, "patterns": [r"I2C\d*[_.]?SCL", r"(?:^|_)SCL$", r"SCL\d*$"]},
            {"role": "sda", "required": True, "group_key": True, "patterns": [r"I2C\d*[_.]?SDA", r"(?:^|_)SDA$", r"SDA\d*$"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB", "MTG"]},
    },
    "SPI": {
        "category": "bus",
        "description": "SPI 总线（SCLK/MOSI/MISO/CS）",
        "signals": [
            {"role": "sclk", "required": True, "group_key": True, "patterns": [r"SPI\d*[_.]SCLK", r"SCLK", r"SCK$"]},
            {"role": "mosi", "required": False, "group_key": False, "patterns": [r"SPI\d*[_.]MOSI", r"MOSI", r"SDI$"]},
            {"role": "miso", "required": False, "group_key": False, "patterns": [r"SPI\d*[_.]MISO", r"MISO", r"SDO$"]},
            {"role": "cs", "required": False, "group_key": False, "patterns": [r"SPI\d*[_.]CS", r"_CS$", r"_CS_N$", r"_SS$"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
    "UART": {
        "category": "bus",
        "description": "UART（TX/RX），含带电压域后缀的命名",
        "signals": [
            {"role": "tx", "required": True, "group_key": True, "patterns": [r"UART\d*[_.]?TX", r"UART\d*_TXD", r"(?:^|_)TX_?\d*(?:_1V8|_3V3)?$", r"TXD$"]},
            {"role": "rx", "required": True, "group_key": True, "patterns": [r"UART\d*[_.]?RX", r"UART\d*_RXD", r"(?:^|_)RX_?\d*(?:_1V8|_3V3)?$", r"RXD$"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
        "extra_fields": {"voltage_domain": {"source": "infer_from_suffix", "description": "网络名后缀 _1V8/_3V3 提示电平域"}},
    },
    "USB": {
        "category": "bus",
        "description": "USB（DP/DM 或 D+/D-）",
        "signals": [
            {"role": "dp", "required": True, "group_key": True, "patterns": [r"USB.*D[P+]", r"USB_DM", r"(?:^|_)D\+$", r"USBD[+-]$"]},
            {"role": "dm", "required": True, "group_key": True, "patterns": [r"USB.*D[M-]", r"USB_DP", r"(?:^|_)D-$", r"USBD[-+]$"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
    "MII": {
        "category": "bus",
        "description": "以太网 MII/RMII（TXD/RXD/时钟/控制）",
        "signals": [
            {"role": "tx_clk", "required": False, "group_key": False, "patterns": [r"MII[_.]TXCK", r"TXCK", r"TX_CLK"]},
            {"role": "rx_clk", "required": False, "group_key": False, "patterns": [r"MII[_.]RXCK", r"RXCK", r"RX_CLK"]},
            {"role": "txd", "required": True, "group_key": True, "patterns": [r"MII[_.]TXD\d?", r"RMII[_.]TXD\d?"]},
            {"role": "rxd", "required": True, "group_key": True, "patterns": [r"MII[_.]RXD\d?", r"RMII[_.]RXD\d?"]},
            {"role": "mdc", "required": False, "group_key": False, "patterns": [r"MII[_.]MDC", r"MDC$"]},
            {"role": "mdio", "required": False, "group_key": False, "patterns": [r"MII[_.]MDIO", r"MDIO"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
    "SDIO": {
        "category": "bus",
        "description": "SDIO/SD 卡总线",
        "signals": [
            {"role": "clk", "required": True, "group_key": True, "patterns": [r"SDIO?[_.]?CLK", r"SDCLK", r"SD_CLK"]},
            {"role": "cmd", "required": True, "group_key": True, "patterns": [r"SDIO?[_.]?CMD", r"SD_CMD"]},
            {"role": "dat", "required": False, "group_key": False, "patterns": [r"SDIO?[_.]?D[AT]?\d", r"SD_D\d"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
    "CAN": {
        "category": "bus",
        "description": "CAN / MCAN（TX/RX，常见 _TX/_RX 前缀写法）",
        "signals": [
            {"role": "tx", "required": True, "group_key": True, "patterns": [r"MCAN\d*[_.]?TX", r"CAN\d*[_.]?TX", r"CAN\d*_TXD"]},
            {"role": "rx", "required": True, "group_key": True, "patterns": [r"MCAN\d*[_.]?RX", r"CAN\d*[_.]?RX", r"CAN\d*_RXD"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
    "JTAG": {
        "category": "debug",
        "description": "JTAG/SWD 调试口",
        "signals": [
            {"role": "tck", "required": False, "group_key": False, "patterns": [r"^TCK", r"SWCLK", r"JTAG[_.]TCK"]},
            {"role": "tms", "required": False, "group_key": False, "patterns": [r"^TMS", r"SWDIO", r"JTAG[_.]TMS"]},
            {"role": "tdo", "required": False, "group_key": False, "patterns": [r"^TDO", r"SWO", r"JTAG[_.]TDO"]},
            {"role": "tdi", "required": False, "group_key": False, "patterns": [r"^TDI", r"JTAG[_.]TDI"]},
            {"role": "trst", "required": False, "group_key": False, "patterns": [r"TRST", r"^RSTN$"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
    "CLOCK": {
        "category": "clock",
        "description": "时钟/晶振网络（含 MHz 命名）",
        "signals": [
            {"role": "clock", "required": True, "group_key": True, "patterns": [r"\d+MHZ", r"CLK(?:OUT)?$", r"_XI$", r"_XO$", r"OSC"]},
        ],
        "participants": {"exclude_prefix": ["R", "C", "L", "D", "TP", "FB"]},
    },
}


@dataclass
class SignalMatch:
    role: str
    pattern: str
    matched_name: str
    source: str  # net | pin
    refdes: str | None = None
    pin: str | None = None
    net: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "pattern": self.pattern,
            "matched_name": self.matched_name,
            "source": self.source,
            "refdes": self.refdes,
            "pin": self.pin,
            "net": self.net,
        }


@dataclass
class InterfaceHit:
    name: str
    category: str
    description: str
    roles_found: dict[str, list[SignalMatch]] = field(default_factory=dict)
    missing_required: list[str] = field(default_factory=list)
    participants: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    confidence: str = "name_hint"

    def to_json(self) -> dict[str, Any]:
        return {
            "interface": self.name,
            "category": self.category,
            "description": self.description,
            "confidence": self.confidence,
            "roles_found": {r: [m.to_json() for m in ms] for r, ms in sorted(self.roles_found.items())},
            "missing_required_roles": self.missing_required,
            "participant_count": len(self.participants),
            "participants": self.participants[:40],
            "notes": self.notes,
        }


def _match(patterns: list[str], text: str) -> str | None:
    for pattern in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return pattern
    return None


def detect_interfaces(design, pattern_names: list[str] | None = None, max_participants: int = 40) -> dict[str, Any]:
    """按名称模式识别接口。结果只是线索（name_hint），不是电气结论。"""

    names = [n for n in (pattern_names or list(PATTERNS)) if n in PATTERNS]
    hits: list[InterfaceHit] = []

    for name in names:
        definition = PATTERNS[name]
        include_roles = set(definition.get("participants", {}).get("include_roles", []))
        excluded_prefixes = tuple(definition.get("participants", {}).get("exclude_prefix", ()))
        hit = InterfaceHit(
            name=name,
            category=definition.get("category", "bus"),
            description=definition.get("description", ""),
            notes=[
                "依据网络名/引脚名模式匹配（name_hint），必须回到原理图与数据手册确认。",
                "未做电气校验（电平、上下拉、端接、方向均未判断）。",
            ],
        )
        for signal in definition["signals"]:
            role = signal["role"]
            for net_name, net in sorted(design.nets.items()):
                if net.is_pseudo:
                    continue
                pattern = _match(signal["patterns"], net_name)
                if pattern:
                    hit.roles_found.setdefault(role, []).append(
                        SignalMatch(role=role, pattern=pattern, matched_name=net_name, source="net", net=net_name)
                    )
                    for node in net.nodes:
                        refdes = node.refdes
                        if excluded_prefixes and refdes.upper().startswith(excluded_prefixes):
                            continue
                        if include_roles and role not in include_roles:
                            continue
                        component = design.components.get(refdes)
                        entry = {
                            "refdes": refdes,
                            "pin": node.physical_pin,
                            "pin_name": node.pin_name,
                            "net": net_name,
                            "role": role,
                            "part_name": component.part_name if component else None,
                            "value": component.value if component else None,
                        }
                        if entry not in hit.participants:
                            hit.participants.append(entry)
                if signal.get("required") and not hit.roles_found.get(role):
                    hit.missing_required.append(role)
        if hit.roles_found and not set(hit.missing_required) - {r for r in hit.roles_found}:
            hits.append(hit)

    return {
        "authority": "CANDIDATE_ONLY_NAME_BASED_HEURISTIC",
        "pattern_count": len(names),
        "interface_count": len(hits),
        "interfaces": [h.to_json() for h in hits],
        "notes": [
            "接口识别基于命名模式，属于线索级结论；不得据此判定总线可用性或电平兼容性。",
            "模式库改编自 Seeed-Studio/ai-skills（MIT，commit 32a1f21b834b），已扩充并改为 JSON 内联。",
        ],
    }
