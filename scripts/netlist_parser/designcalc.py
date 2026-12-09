"""同步 Buck 降压子模块的**确定性计算器**（design.md §7「calculation」）。

本模块只做一件事：给定带单位的输入，按公开公式算出带单位的结果，并把
**公式、输入出处、适用条件、假设、告警**一并返回。它不做 I/O、不读文件、不联网、
不依赖当前时间——同一输入必须得到逐字节相同的输出（`skillverify.md` §7.3 T1）。

三条硬纪律
----------

1. **缺参数 → BLOCKED，不填默认值**。例如没有负载电流就不算电感；
   返回 ``status="BLOCKED"`` 与 ``missing`` 列表，``result`` 为 ``None``。
   默认值一旦填上，下游无法区分"用户给的值"与"工具猜的值"。
2. **单位缺失或不匹配 → 明确错误码**（:class:`CalcInputError`），不猜、不做隐式换算。
   ``12`` 没有单位就是错误，不是"大概是伏特"。
3. **计算不授予 VERIFIED**。每条记录 ``verification="PROPOSED"``：
   数值可复算 ≠ 工程结论已被核验。VERIFIED 需要手册页码证据 + 人工/复核，
   由 :mod:`netlist_parser.proposal` 与人工流程判定，不由本模块自评。

公式与符号
----------

同步 Buck（CCM，理想开关，忽略死区与开关损耗细节）::

    D      = Vout / Vin                     占空比
    ΔIL    = D (Vin - Vout) / (L fs)        电感纹波电流（峰峰值）
    L      = Vout (Vin - Vout) / (Vin fs ΔIL)   或按纹波系数 r = ΔIL / Iout 反推
    IL_pk  = Iout + ΔIL / 2                 电感峰值电流
    IL_rms = sqrt(Iout² + ΔIL² / 12)        电感有效电流
    Cout   = ΔIL / (8 fs ΔVout)             输出电容（按纹波）
    Cin    = Iout sqrt(D (1 - D))           输入电容 RMS 电流（单相、CCM）
    Rtop   = Rbot (Vout / Vref - 1)         反馈上分压电阻
    Ploss  = Iout² D Rds_on_HS + Iout² (1 - D) Rds_on_LS
             + Iout² R_DCR + (Vin Iout fs (tr + tf)) / 2 + Vin Qg fs
    Tj     = Ta + Ploss Rth_ja              结温

通用时序/无源计算器（A3 对比实验）::

    margin_setup = t_arrival - t_setup_required             建立时间余量
    margin_hold  = t_hold_actual - t_hold_required          保持时间余量
    C_load       = C1 C2 / (C1 + C2) + C_stray              晶振负载电容
    Z_diff       = 2 Z_single                               差分阻抗（弱耦合近似）

时序两个计算器**故意不用通用 ``a - b`` 两参数形式**：参数名本身携带语义
（``t_arrival`` = 实际到达，``t_setup_required`` = 接收端要求），并把
"要求值填 0/负数"用 ``domain`` 挡掉。目的是让"把要求值当到达值传"这类错误
在工具契约层面显形，而不是算出一个符号相反、看起来正常的数。

导通损耗用 ``Iout²·D·Rds``：按平均电流的平方乘占空比，是手册常用的保守估算；
更严格的写法要用三角波电流的 RMS²（含 ``1/3`` 修正项），本工具**不做**该修正，
因此导通损耗偏保守（偏大），不得据此宣称效率达标。
开关损耗项 ``Vin·Iout·fs·(tr+tf)/2`` 是**线性近似**，只用于量级判断，
不替代器件手册的开关损耗曲线。

单位表示
--------

单位是字符串记号，不做量纲自动推导：每个计算器显式声明期望单位，
用 :func:`_norm_unit` 归一（``V``/``v``/``volt`` 等价），不匹配即报错。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

CALC_SCHEMA = "hardbuddy/calculation@1"

#: 计算输出的可信状态。计算本身永远只到 PROPOSED。
PROPOSED = "PROPOSED"

#: 输入来源类型（与 schemas/hardbuddy.calculation.1.schema.json 的 source.kind 一致）。
#: ``calculation`` 表示"该输入来自另一条计算记录"（链式计算，如结温用损耗计算的输出）。
SOURCE_KINDS = ("requirement", "datasheet", "assumption", "rule", "user", "calculation")

#: 单位归一表：同义写法归到规范记号。**不做跨量纲换算**（V→mV 之类一律报错）。
_UNIT_ALIASES: dict[str, str] = {
    "v": "V",
    "volt": "V",
    "volts": "V",
    "a": "A",
    "amp": "A",
    "amps": "A",
    "w": "W",
    "watt": "W",
    "watts": "W",
    "hz": "Hz",
    "f": "F",
    "farad": "F",
    "h": "H",
    "henry": "H",
    "s": "s",
    "sec": "s",
    "second": "s",
    # 纳秒 / 皮法：时序与晶振计算器的常用单位。单位记号本身不做换算（ns 就是 ns），
    # 这里只把大小写与全称写法归一到规范记号，避免 ``NS``/``ns``/``nanosecond`` 被当成三种单位。
    "ns": "ns",
    "nanosecond": "ns",
    "nanoseconds": "ns",
    "pf": "pF",
    "pfarad": "pF",
    "pico-farad": "pF",
    "picofarad": "pF",
    "picofarads": "pF",
    "ohm": "Ohm",
    "ohms": "Ohm",
    "ω": "Ohm",
    "c/w": "C/W",
    "c_per_w": "C/W",
    "°c/w": "C/W",
    "degc/w": "C/W",
    "°c": "degC",
    "degc": "degC",
    "c": "degC",
    "1": "1",
    "": "1",
    "ratio": "1",
    "dimensionless": "1",
    "coulomb": "C",
    "coulombs": "C",
}

#: 单字符单位里 "C" 有歧义（库仑 / 摄氏度）。摄氏度一律写 degC 或 °C，
#: 裸 "C" 只在温度上下文中接受——这里显式记录该歧义，避免"静默当成摄氏度"。
_AMBIGUOUS_UNITS = {"C": "裸 'C' 既可能是库仑也可能是摄氏度；温度请写 degC 或 °C"}


class CalcInputError(ValueError):
    """输入不合法（缺单位、单位不匹配、数值非法、参数缺失）。

    ``code`` 是稳定错误码，CLI 直接透出；``detail`` 带上具体参数名。
    """

    def __init__(self, code: str, message: str, *, parameter: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.parameter = parameter

    def to_json(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "parameter": self.parameter}


#: 稳定错误码（写进 CLI 的 error_code，测试按它断言）。
ERROR_MISSING_UNIT = "CALC_UNIT_MISSING"
ERROR_UNIT_MISMATCH = "CALC_UNIT_MISMATCH"
ERROR_UNIT_AMBIGUOUS = "CALC_UNIT_AMBIGUOUS"
ERROR_VALUE_NOT_NUMBER = "CALC_VALUE_NOT_NUMBER"
ERROR_VALUE_OUT_OF_DOMAIN = "CALC_VALUE_OUT_OF_DOMAIN"
ERROR_SOURCE_INVALID = "CALC_SOURCE_INVALID"
ERROR_UNKNOWN_CALC = "CALC_UNKNOWN_ID"
ERROR_ARG_INVALID = "CALC_ARG_INVALID"


def _norm_unit(unit: Any, *, parameter: str, expected: str) -> str:
    """归一单位并校验。缺失/不匹配/有歧义一律报错，不猜。"""

    if unit is None:
        raise CalcInputError(
            ERROR_MISSING_UNIT, f"参数 {parameter} 缺少单位（期望 {expected}）", parameter=parameter
        )
    if not isinstance(unit, str):
        raise CalcInputError(
            ERROR_UNIT_MISMATCH, f"参数 {parameter} 的单位必须是字符串，收到 {type(unit).__name__}", parameter=parameter
        )
    raw = unit.strip()
    if raw == "":
        raise CalcInputError(
            ERROR_MISSING_UNIT, f"参数 {parameter} 的单位为空（期望 {expected}）", parameter=parameter
        )
    if raw in _AMBIGUOUS_UNITS:
        # 裸 "C" 只有在期望单位恰好是库仑时才无歧义；温度期望 degC 时必须要求写清楚。
        if expected != "C":
            raise CalcInputError(ERROR_UNIT_AMBIGUOUS, _AMBIGUOUS_UNITS[raw], parameter=parameter)
        normalized = "C"
    else:
        normalized = _UNIT_ALIASES.get(raw.lower(), raw)
    if normalized != expected:
        raise CalcInputError(
            ERROR_UNIT_MISMATCH,
            f"参数 {parameter} 的单位是 {raw!r}，期望 {expected!r}（本工具不做跨量纲换算）",
            parameter=parameter,
        )
    return normalized


def _to_number(value: Any, *, parameter: str) -> float:
    if isinstance(value, bool) or value is None:
        raise CalcInputError(ERROR_VALUE_NOT_NUMBER, f"参数 {parameter} 必须是数值，收到 {value!r}", parameter=parameter)
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError as exc:
            raise CalcInputError(
                ERROR_VALUE_NOT_NUMBER, f"参数 {parameter} 不是数值：{value!r}", parameter=parameter
            ) from exc
    else:
        raise CalcInputError(
            ERROR_VALUE_NOT_NUMBER, f"参数 {parameter} 必须是数值，收到 {type(value).__name__}", parameter=parameter
        )
    if math.isnan(number) or math.isinf(number):
        raise CalcInputError(ERROR_VALUE_NOT_NUMBER, f"参数 {parameter} 不是有限数：{value!r}", parameter=parameter)
    return number


#: 输入来源：``{"kind": "requirement"|"datasheet"|"assumption"|"rule"|"user", "ref": "..."}``。
Source = Mapping[str, Any]


def _norm_source(source: Any, *, parameter: str) -> dict[str, Any]:
    """校验输入出处。**没有出处就不算输入**：来源是设计值还是手册值必须可追溯。"""

    if source is None:
        raise CalcInputError(
            ERROR_SOURCE_INVALID, f"参数 {parameter} 缺少来源（source.kind/ref）", parameter=parameter
        )
    if isinstance(source, str):
        raise CalcInputError(
            ERROR_SOURCE_INVALID,
            f"参数 {parameter} 的来源必须是对象 {{kind, ref}}，收到字符串 {source!r}",
            parameter=parameter,
        )
    if not isinstance(source, Mapping):
        raise CalcInputError(
            ERROR_SOURCE_INVALID, f"参数 {parameter} 的来源必须是对象", parameter=parameter
        )
    kind = source.get("kind")
    ref = source.get("ref")
    if kind not in SOURCE_KINDS:
        raise CalcInputError(
            ERROR_SOURCE_INVALID,
            f"参数 {parameter} 的来源 kind 必须是 {list(SOURCE_KINDS)} 之一，收到 {kind!r}",
            parameter=parameter,
        )
    if not isinstance(ref, str) or not ref.strip():
        raise CalcInputError(
            ERROR_SOURCE_INVALID, f"参数 {parameter} 的来源 ref 不能为空", parameter=parameter
        )
    payload = {"kind": kind, "ref": ref.strip()}
    page = source.get("page")
    if page is not None:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise CalcInputError(
                ERROR_SOURCE_INVALID, f"参数 {parameter} 的来源 page 必须是正整数", parameter=parameter
            )
        payload["page"] = page
    return payload


@dataclass(frozen=True)
class Param:
    """一个输入参数的契约：名字、单位、是否必填、说明。"""

    name: str
    unit: str
    required: bool = True
    note: str = ""


@dataclass
class CalcResult:
    """计算结果记录（序列化即 ``hardbuddy/calculation@1``）。"""

    calc_id: str
    status: str
    formula: str
    inputs: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    missing: list[str] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": CALC_SCHEMA,
            "calc_id": self.calc_id,
            "status": self.status,
            "formula": self.formula,
            "inputs": list(self.inputs),
            "result": self.result,
            "conditions": list(self.conditions),
            "assumptions": list(self.assumptions),
            "warnings": list(self.warnings),
            "verification": PROPOSED,
        }
        if self.status == "BLOCKED":
            payload["missing"] = list(self.missing)
        if self.diagnostics:
            payload["diagnostics"] = list(self.diagnostics)
        return payload


@dataclass(frozen=True)
class Calculator:
    calc_id: str
    title: str
    formula: str
    params: tuple[Param, ...]
    compute: Callable[[dict[str, float]], tuple[float, str]]
    conditions: tuple[str, ...]
    assumptions: tuple[str, ...]
    domain: tuple[tuple[str, str, float], ...] = ()  # (name, op, bound)


def _fmt(value: float) -> str:
    """把浮点格式化成稳定、可复算的字符串（用于文本输出）。"""

    if value == 0:
        return "0"
    if abs(value) >= 1e4 or abs(value) < 1e-3:
        return f"{value:.6g}"
    return f"{value:.6f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- 各计算器


def _buck_duty_cycle(values: dict[str, float]) -> tuple[float, str]:
    duty = values["vout"] / values["vin"]
    return duty, "1"


def _buck_inductance(values: dict[str, float]) -> tuple[float, str]:
    vin, vout, iout, fs, ripple = values["vin"], values["vout"], values["iout"], values["fs"], values["ripple"]
    delta_il = ripple * iout
    inductance = vout * (vin - vout) / (vin * fs * delta_il)
    return inductance, "H"


def _buck_inductor_current(values: dict[str, float]) -> tuple[float, str]:
    vin, vout, iout, fs, inductance = values["vin"], values["vout"], values["iout"], values["fs"], values["inductance"]
    delta_il = vout * (vin - vout) / (vin * fs * inductance)
    peak = iout + delta_il / 2.0
    return peak, "A"


def _buck_inductor_rms(values: dict[str, float]) -> tuple[float, str]:
    vin, vout, iout, fs, inductance = values["vin"], values["vout"], values["iout"], values["fs"], values["inductance"]
    delta_il = vout * (vin - vout) / (vin * fs * inductance)
    rms = math.sqrt(iout * iout + delta_il * delta_il / 12.0)
    return rms, "A"


def _buck_output_capacitance(values: dict[str, float]) -> tuple[float, str]:
    vin, vout, iout, fs, inductance, ripple_v = (
        values["vin"], values["vout"], values["iout"], values["fs"], values["inductance"], values["ripple_v"]
    )
    delta_il = vout * (vin - vout) / (vin * fs * inductance)
    capacitance = delta_il / (8.0 * fs * ripple_v)
    return capacitance, "F"


def _buck_input_rms_current(values: dict[str, float]) -> tuple[float, str]:
    vin, vout, iout = values["vin"], values["vout"], values["iout"]
    duty = vout / vin
    rms = iout * math.sqrt(duty * (1.0 - duty))
    return rms, "A"


def _feedback_divider(values: dict[str, float]) -> tuple[float, str]:
    vref, vout, rbot = values["vref"], values["vout"], values["rbot"]
    rtop = rbot * (vout / vref - 1.0)
    return rtop, "Ohm"


def _buck_power_loss(values: dict[str, float]) -> tuple[float, str]:
    vin, vout, iout, fs = values["vin"], values["vout"], values["iout"], values["fs"]
    rds_hs, rds_ls = values["rds_on_hs"], values["rds_on_ls"]
    r_dcr, tr, tf, qg = values["dcr"], values["tr"], values["tf"], values["qg"]
    duty = vout / vin
    conduction_hs = iout * iout * duty * rds_hs
    conduction_ls = iout * iout * (1.0 - duty) * rds_ls
    dcr_loss = iout * iout * r_dcr
    switching = vin * iout * fs * (tr + tf) / 2.0
    gate = vin * qg * fs
    return conduction_hs + conduction_ls + dcr_loss + switching + gate, "W"


def _junction_temperature(values: dict[str, float]) -> tuple[float, str]:
    ambient, power, rth = values["ambient"], values["power"], values["rth_ja"]
    return ambient + power * rth, "degC"


def _timing_setup_margin(values: dict[str, float]) -> tuple[float, str]:
    # 参数名带语义：t_arrival 是"数据实际到达时间"，t_setup_required 是"接收端要求的建立时间"。
    # 二者不可互换——把要求值当到达值传进来，结果会符号相反却依然"算得出数"。
    return values["t_arrival"] - values["t_setup_required"], "ns"


def _timing_hold_margin(values: dict[str, float]) -> tuple[float, str]:
    return values["t_hold_actual"] - values["t_hold_required"], "ns"


def _crystal_load_capacitance(values: dict[str, float]) -> tuple[float, str]:
    c1, c2, c_stray = values["c1"], values["c2"], values["c_stray"]
    return c1 * c2 / (c1 + c2) + c_stray, "pF"


def _differential_impedance(values: dict[str, float]) -> tuple[float, str]:
    return 2.0 * values["z_single"], "Ohm"


CALCULATORS: dict[str, Calculator] = {
    "buck-duty-cycle": Calculator(
        calc_id="buck-duty-cycle",
        title="同步 Buck 占空比",
        formula="D = Vout / Vin",
        params=(
            Param("vin", "V", note="输入电压（取该工况下的实际值，不是绝对最大值）"),
            Param("vout", "V", note="输出电压"),
        ),
        compute=_buck_duty_cycle,
        conditions=("同步 Buck 拓扑", "CCM（连续导通模式）", "忽略开关管与电感导通压降"),
        assumptions=("Vin 取该工况下的工作值；若输入是范围，必须对 min/max 两端分别计算",),
        domain=(("vin", ">", 0.0), ("vout", ">", 0.0)),
    ),
    "buck-inductance": Calculator(
        calc_id="buck-inductance",
        title="同步 Buck 电感量（按纹波系数）",
        formula="L = Vout (Vin - Vout) / (Vin · fs · ΔIL)，ΔIL = r · Iout",
        params=(
            Param("vin", "V"),
            Param("vout", "V"),
            Param("iout", "A", note="最大负载电流"),
            Param("fs", "Hz", note="开关频率"),
            Param("ripple", "1", note="纹波系数 r = ΔIL / Iout（无量纲，典型 0.2–0.4 由项目规则给出）"),
        ),
        compute=_buck_inductance,
        conditions=("同步 Buck 拓扑", "CCM", "ΔIL 取最大负载下的纹波"),
        assumptions=("电感量按标称值计算，未计入电感容差与直流偏置下的电感下降",),
        domain=(("vin", ">", 0.0), ("vout", ">", 0.0), ("iout", ">", 0.0), ("fs", ">", 0.0), ("ripple", ">", 0.0)),
    ),
    "buck-inductor-peak-current": Calculator(
        calc_id="buck-inductor-peak-current",
        title="电感峰值电流",
        formula="IL_pk = Iout + ΔIL / 2，ΔIL = Vout (Vin - Vout) / (Vin · fs · L)",
        params=(
            Param("vin", "V"),
            Param("vout", "V"),
            Param("iout", "A"),
            Param("fs", "Hz"),
            Param("inductance", "H"),
        ),
        compute=_buck_inductor_current,
        conditions=("同步 Buck 拓扑", "CCM"),
        assumptions=("L 取标称值；未计电感容差与饱和时的电感下降（会使实际 ΔIL 更大）",),
        domain=(("vin", ">", 0.0), ("vout", ">", 0.0), ("iout", ">", 0.0), ("fs", ">", 0.0), ("inductance", ">", 0.0)),
    ),
    "buck-inductor-rms-current": Calculator(
        calc_id="buck-inductor-rms-current",
        title="电感有效（RMS）电流",
        formula="IL_rms = sqrt(Iout² + ΔIL² / 12)",
        params=(
            Param("vin", "V"),
            Param("vout", "V"),
            Param("iout", "A"),
            Param("fs", "Hz"),
            Param("inductance", "H"),
        ),
        compute=_buck_inductor_rms,
        conditions=("同步 Buck 拓扑", "CCM"),
        assumptions=("三角波电流近似；未计电感容差",),
        domain=(("vin", ">", 0.0), ("vout", ">", 0.0), ("iout", ">", 0.0), ("fs", ">", 0.0), ("inductance", ">", 0.0)),
    ),
    "buck-output-capacitance": Calculator(
        calc_id="buck-output-capacitance",
        title="输出电容（按输出纹波）",
        formula="Cout = ΔIL / (8 · fs · ΔVout)",
        params=(
            Param("vin", "V"),
            Param("vout", "V"),
            Param("iout", "A"),
            Param("fs", "Hz"),
            Param("inductance", "H"),
            Param("ripple_v", "V", note="允许的输出电压纹波（峰峰值）"),
        ),
        compute=_buck_output_capacitance,
        conditions=("同步 Buck 拓扑", "CCM", "只计电容容性纹波分量"),
        assumptions=(
            "未计 ESR 纹波分量（ESR · ΔIL）与负载瞬态响应；实际选型还需按瞬态与降额另算",
            "电容取标称容量；陶瓷电容在直流偏置下容量下降，必须按厂商曲线降额",
        ),
        domain=(
            ("vin", ">", 0.0),
            ("vout", ">", 0.0),
            ("iout", ">", 0.0),
            ("fs", ">", 0.0),
            ("inductance", ">", 0.0),
            ("ripple_v", ">", 0.0),
        ),
    ),
    "buck-input-rms-current": Calculator(
        calc_id="buck-input-rms-current",
        title="输入电容 RMS 电流",
        formula="Cin_rms = Iout · sqrt(D (1 - D))，D = Vout / Vin",
        params=(Param("vin", "V"), Param("vout", "V"), Param("iout", "A")),
        compute=_buck_input_rms_current,
        conditions=("同步 Buck 拓扑", "CCM", "单相单通道"),
        assumptions=("输入电流为方波近似；多相或前端有滤波时需按实际波形重算",),
        domain=(("vin", ">", 0.0), ("vout", ">", 0.0), ("iout", ">", 0.0)),
    ),
    "feedback-divider-top-resistance": Calculator(
        calc_id="feedback-divider-top-resistance",
        title="反馈上分压电阻",
        formula="Rtop = Rbot · (Vout / Vref - 1)",
        params=(
            Param("vref", "V", note="器件反馈基准电压（手册值，必须带页码）"),
            Param("vout", "V"),
            Param("rbot", "Ohm", note="下分压电阻（通常由手册推荐值或功耗/噪声约束确定）"),
        ),
        compute=_feedback_divider,
        conditions=("反馈脚为电压型基准比较", "分压电流远大于反馈脚漏电流"),
        assumptions=(
            "Vref 取手册典型值；手册给出的 min/typ/max 会直接改变 Vout 精度",
            "未计反馈脚输入偏置电流与电阻容差",
        ),
        domain=(("vref", ">", 0.0), ("vout", ">", 0.0), ("rbot", ">", 0.0)),
    ),
    "buck-power-loss": Calculator(
        calc_id="buck-power-loss",
        title="同步 Buck 功率损耗估算",
        formula=(
            "Ploss = Iout²·D·Rds_on_HS + Iout²·(1-D)·Rds_on_LS + Iout²·DCR "
            "+ Vin·Iout·fs·(tr+tf)/2 + Vin·Qg·fs"
        ),
        params=(
            Param("vin", "V"),
            Param("vout", "V"),
            Param("iout", "A"),
            Param("fs", "Hz"),
            Param("rds_on_hs", "Ohm", note="高边开关导通电阻（按结温修正后的值）"),
            Param("rds_on_ls", "Ohm", note="低边开关导通电阻（按结温修正后的值）"),
            Param("dcr", "Ohm", note="电感直流电阻"),
            Param("tr", "s", note="开关上升时间"),
            Param("tf", "s", note="开关下降时间"),
            Param("qg", "C", note="开关管栅极总电荷"),
        ),
        compute=_buck_power_loss,
        conditions=("同步 Buck 拓扑", "CCM", "损耗项只覆盖导通、电感 DCR、开关与驱动"),
        assumptions=(
            "开关损耗按三角近似 Vin·I·fs·(tr+tf)/2，只用于量级判断，不替代手册曲线",
            "未计死区损耗、输出电容 ESR 损耗、电感磁芯损耗与静态电流",
            "Rds_on 应取工作结温下的值；用 25°C 值会低估损耗",
        ),
        domain=(
            ("vin", ">", 0.0),
            ("vout", ">", 0.0),
            ("iout", ">", 0.0),
            ("fs", ">", 0.0),
            ("rds_on_hs", ">", 0.0),
            ("rds_on_ls", ">", 0.0),
            ("dcr", ">", 0.0),
            ("tr", ">=", 0.0),
            ("tf", ">=", 0.0),
            ("qg", ">=", 0.0),
        ),
    ),
    "junction-temperature": Calculator(
        calc_id="junction-temperature",
        title="结温估算",
        formula="Tj = Ta + Ploss · Rth_ja",
        params=(
            Param("ambient", "degC", note="环境温度（取最高工况温度）"),
            Param("power", "W", note="器件总损耗"),
            Param("rth_ja", "C/W", note="结到环境热阻（手册值；有铜箔/风冷时按实际热阻）"),
        ),
        compute=_junction_temperature,
        conditions=("稳态热平衡", "Rth_ja 为实际装配条件下的热阻"),
        assumptions=(
            "Rth_ja 取手册板级实测值；手册若只给 Rth_jc 则必须另行做热仿真或实测",
            "未计瞬态热阻抗与邻近器件热耦合",
        ),
        # power 必须 **> 0**：传 0 W 会让 Tj 恒等于 Ta，输出"OK + 70 degC"这种
        # 看起来算成功的假结论。H4 实测中 Agent 把损耗值硬编码成 0.0 W，
        # 得到 Tj=70 °C 后误判为"工具缺陷"（实际是自己传了 0）。
        domain=(("ambient", ">=", -273.15), ("power", ">", 0.0), ("rth_ja", ">", 0.0)),
    ),
    # ---- A3 对比实验：通用时序/无源计算器 ----
    #
    # 设计意图（A3 实验核心）：让"时序余量算错变量"在**工具层面**不可能发生。
    # 反例是通用两参数减法 ``a - b``：Agent 只要把"接收端要求值"和"数据到达值"传反，
    # 工具照样返回一个数值（符号相反），下游无法察觉。这里用**语义化参数名**把
    # "哪个是到达、哪个是要求"钉死在契约里：传反不会报错，但参数名与来源会在记录里
    # 留下可核对的不一致；而"要求值填 0/负数"直接被 domain 拒绝。
    "timing-setup-margin": Calculator(
        calc_id="timing-setup-margin",
        title="时序建立余量（setup margin）",
        formula="margin = t_arrival - t_setup_required",
        params=(
            Param(
                "t_arrival",
                "ns",
                note=(
                    "数据实际到达/有效时间：从发送端时钟沿算到数据稳定在接收端输入端的时刻（ns）。"
                    "**不是**接收端要求的建立时间——那是 t_setup_required"
                ),
            ),
            Param(
                "t_setup_required",
                "ns",
                note=(
                    "接收端要求的建立时间 t_su（ns，手册值，必须带页码/表格号）。"
                    "必须 > 0：填 0 或负数说明没填对（多数接口的 t_su 是正数）"
                ),
            ),
        ),
        compute=_timing_setup_margin,
        conditions=(
            "单一时钟域、单一时钟沿（上升沿或下降沿之一）的建立时间检查",
            "t_arrival 与 t_setup_required 取自同一参考平面（同一时钟沿、同一电压/温度工况）",
            "接收端采样沿与发送端输出沿属于同一时钟关系（同步接口）；异步接口需先做时钟域换算",
        ),
        assumptions=(
            "t_arrival 应已包含发送端时钟到输出延迟（t_co）、走线/连接器传播延迟与建立前的抖动余量；"
            "若只填了 t_co 而漏掉走线延迟，余量会被高估",
            "t_setup_required 取手册在该工况（电压/温度/工艺角）下的值；手册给 min/typ/max 时必须取最不利端",
            "未计串扰、电源噪声与时钟抖动对有效窗口的压缩（这些应作为额外降额从 margin 中扣除）",
            "余量为正是必要条件而非充分条件：仍需核对保持时间、占空比失真与时钟偏斜",
        ),
        # t_setup_required **必须 > 0**：建立时间要求为 0 在真实接口里几乎不存在，
        # 填 0 通常是"没找到手册值就先写 0"，会让 margin 恒等于 t_arrival 而假装算成功。
        domain=(("t_setup_required", ">", 0.0),),
    ),
    "timing-hold-margin": Calculator(
        calc_id="timing-hold-margin",
        title="时序保持余量（hold margin）",
        formula="margin = t_hold_actual - t_hold_required",
        params=(
            Param(
                "t_hold_actual",
                "ns",
                note=(
                    "数据实际保持时间：从接收端采样时钟沿之后，数据仍保持稳定的时间（ns）。"
                    "**不是**接收端要求的保持时间——那是 t_hold_required"
                ),
            ),
            Param(
                "t_hold_required",
                "ns",
                note=(
                    "接收端要求的保持时间 t_h（ns，手册值，必须带页码/表格号）。"
                    "允许为 0（部分接口手册标 t_h = 0 ns），但不得为负"
                ),
            ),
        ),
        compute=_timing_hold_margin,
        conditions=(
            "单一时钟域、单一时钟沿的保持时间检查",
            "t_hold_actual 与 t_hold_required 取自同一参考平面（同一时钟沿、同一电压/温度工况）",
            "接收端采样沿与发送端输出沿属于同一时钟关系（同步接口）；异步接口需先做时钟域换算",
        ),
        assumptions=(
            "t_hold_actual 应已包含发送端最小输出保持、走线最短传播延迟与时钟偏斜的最不利组合；"
            "保持时间通常按**最短**路径核算，与建立时间取最长路径相反",
            "t_hold_required 取手册在该工况下的值；手册给 min/typ/max 时必须取最不利端",
            "未计时钟抖动与电源噪声带来的额外偏斜",
            "余量为正是必要条件而非充分条件：仍需核对建立时间与占空比失真",
        ),
        # 保持要求可以是 0（手册常见 t_h = 0 ns），所以用 >= 0 而不是 > 0；
        # 但负数一定是填错（把"余量"当成"要求"填了）。
        domain=(("t_hold_required", ">=", 0.0),),
    ),
    "crystal-load-capacitance": Calculator(
        calc_id="crystal-load-capacitance",
        title="晶振负载电容（两端对地电容 + 杂散）",
        formula="C_load = C1 · C2 / (C1 + C2) + C_stray",
        params=(
            Param("c1", "pF", note="晶振一端到地的负载电容 C1（含该端 PCB 走线与焊盘电容，按标称值）"),
            Param("c2", "pF", note="晶振另一端到地的负载电容 C2（通常与 C1 取相同值）"),
            Param(
                "c_stray",
                "pF",
                note="杂散电容 C_stray：芯片引脚 + PCB 走线 + 焊盘，典型 3–5 pF，由布局决定，须作为显式假设给出",
            ),
        ),
        compute=_crystal_load_capacitance,
        conditions=(
            "并联谐振（Pierce）振荡器拓扑：晶振两端各有一个对地负载电容",
            "晶振工作在标称负载电容 C_L 附近；C1、C2 为**实际装配**的电容值（含容差后的标称值）",
            "C_stray 已计入芯片引脚与 PCB 走线电容，不重复计入 C1/C2",
        ),
        assumptions=(
            "C_load 必须与晶振手册的标称 C_L 匹配（偏差会拉偏振荡频率，通常要求 |Δf| 在 ppm 预算内）",
            "C1、C2 取标称值；陶瓷电容容差（常见 ±5%/±10%）会直接改变实际 C_load，需按最不利端复核",
            "C_stray 是估计值而非实测值：取值不确定时应给出范围并做灵敏度分析，不能当成已验证事实",
            "未计振荡器负阻（negative resistance）裕量与驱动电平（drive level），这两项需另按手册核算",
        ),
        domain=(("c1", ">", 0.0), ("c2", ">", 0.0), ("c_stray", ">=", 0.0)),
    ),
    "differential-impedance": Calculator(
        calc_id="differential-impedance",
        title="差分阻抗（由单端阻抗推算）",
        formula="Z_diff = 2 · Z_single",
        params=(
            Param(
                "z_single",
                "Ohm",
                note=(
                    "单端阻抗：片内端接电阻值（如 PHY 内部 50 Ω）或走线的单端特征阻抗 Z0。"
                    "**不是**差分阻抗——差分阻抗是本工具的输出"
                ),
            ),
        ),
        compute=_differential_impedance,
        conditions=(
            "差分对的两条线完全对称（等长、等宽、等间距、同一参考平面）",
            "单端阻抗为走线特征阻抗 Z0 时，两线间耦合较弱（弱耦合近似：Z_diff ≈ 2·Z0）",
            "用于端接匹配判断时，端接电阻按手册给出的差分/单端定义取值",
        ),
        assumptions=(
            "Z_diff = 2·Z0 是**弱耦合近似**：强耦合差分对（间距接近线宽）的实际 Z_diff 明显小于 2·Z0，"
            "必须用场求解器或叠层阻抗计算工具复核",
            "z_single 取标称阻抗（如 50 Ω ±10%）；PCB 厂商实际阻抗偏差会直接传递到 Z_diff",
            "未计过孔、连接器、分支与参考平面不连续处的阻抗突变；这些位置需单独做 SI 检查",
        ),
        domain=(("z_single", ">", 0.0),),
    ),
}


def list_calculators() -> list[dict[str, Any]]:
    """列出全部计算器及其参数契约（供 CLI `--list` 与 Skill 文档引用）。"""

    return [
        {
            "calc_id": calc.calc_id,
            "title": calc.title,
            "formula": calc.formula,
            "params": [
                {"name": p.name, "unit": p.unit, "required": p.required, "note": p.note}
                for p in calc.params
            ],
            "conditions": list(calc.conditions),
        }
        for calc in CALCULATORS.values()
    ]


def _check_domain(calc: Calculator, values: dict[str, float]) -> None:
    for name, op, bound in calc.domain:
        value = values[name]
        ok = {
            ">": value > bound,
            ">=": value >= bound,
            "<": value < bound,
            "<=": value <= bound,
        }[op]
        if not ok:
            raise CalcInputError(
                ERROR_VALUE_OUT_OF_DOMAIN,
                f"参数 {name}={_fmt(value)} 不满足公式适用条件（要求 {op} {_fmt(bound)}）",
                parameter=name,
            )


def compute(calc_id: str, inputs: Mapping[str, Any]) -> CalcResult:
    """执行一个计算。

    ``inputs`` 形如 ``{"vin": {"value": 12, "unit": "V", "source": {"kind": "requirement", "ref": "REQ-001"}}}``。

    * 缺必填参数 → ``status="BLOCKED"``、``missing`` 列出缺失项、``result=None``（**不填默认值**）；
    * 单位缺失/不匹配、数值非法、来源缺失 → 抛 :class:`CalcInputError`（稳定错误码）；
    * 其余 → 返回 ``status="OK"`` 的记录，``verification`` 恒为 ``PROPOSED``。
    """

    calc = CALCULATORS.get(calc_id)
    if calc is None:
        raise CalcInputError(
            ERROR_UNKNOWN_CALC,
            f"未知计算器 {calc_id!r}；可用：{', '.join(sorted(CALCULATORS))}",
        )
    if not isinstance(inputs, Mapping):
        raise CalcInputError(ERROR_ARG_INVALID, "inputs 必须是映射（参数名 -> {value, unit, source}）")

    known = {p.name for p in calc.params}
    unknown = sorted(set(inputs) - known)
    if unknown:
        raise CalcInputError(
            ERROR_ARG_INVALID,
            f"计算器 {calc_id} 不认识参数：{', '.join(unknown)}；可用参数：{', '.join(sorted(known))}",
        )

    record = CalcResult(
        calc_id=calc.calc_id,
        status="OK",
        formula=calc.formula,
        conditions=list(calc.conditions),
        assumptions=list(calc.assumptions),
    )
    values: dict[str, float] = {}
    missing: list[str] = []

    # 先做**结构校验**（单位/来源/数值），再判断缺失：单位写错不是"缺参数"，
    # 两者混在一起会让"我漏填了"和"我填错了"无法区分。
    for param in calc.params:
        raw = inputs.get(param.name)
        if raw is None:
            if param.required:
                missing.append(param.name)
            continue
        if not isinstance(raw, Mapping):
            raise CalcInputError(
                ERROR_ARG_INVALID,
                f"参数 {param.name} 必须是 {{value, unit, source}} 对象，收到 {type(raw).__name__}",
                parameter=param.name,
            )
        unit = _norm_unit(raw.get("unit"), parameter=param.name, expected=param.unit)
        number = _to_number(raw.get("value"), parameter=param.name)
        source = _norm_source(raw.get("source"), parameter=param.name)
        values[param.name] = number
        record.inputs.append(
            {"name": param.name, "value": number, "unit": unit, "source": source}
        )

    if missing:
        record.status = "BLOCKED"
        record.result = None
        record.missing = missing
        record.diagnostics.append(
            {
                "code": "CALC_PARAMETER_MISSING",
                "message": "缺少必填参数：" + "、".join(missing) + "；本工具不填默认值，请向用户确认或明确假设后再算",
            }
        )
        return record

    _check_domain(calc, values)
    value, unit = calc.compute(values)
    if math.isnan(value) or math.isinf(value):
        raise CalcInputError(ERROR_VALUE_OUT_OF_DOMAIN, f"计算 {calc_id} 得到非有限结果，请检查输入")
    record.result = {"value": value, "unit": unit}
    record.warnings.extend(_context_warnings(calc, values))
    return record


def _context_warnings(calc: Calculator, values: dict[str, float]) -> list[str]:
    """跨参数一致性告警（只提示，不改结果）。"""

    warnings: list[str] = []
    if "vin" in values and "vout" in values:
        if values["vout"] >= values["vin"]:
            warnings.append(
                "Vout 不低于 Vin：Buck 拓扑不成立，本计算结果不可用（请改用升压/升降压方案）"
            )
    if calc.calc_id in ("buck-inductance", "buck-inductor-peak-current", "buck-inductor-rms-current", "buck-output-capacitance"):
        if "vin" in values and "vout" in values and values["vin"] > 0:
            duty = values["vout"] / values["vin"]
            if duty > 0.9:
                warnings.append(
                    "占空比偏高（> 0.9）：CCM 假设与压降影响显著，需复核最小输入电压下的实际占空比"
                )
    if calc.calc_id == "buck-inductance" and "ripple" in values:
        if values["ripple"] > 1.0:
            warnings.append("纹波系数 r > 1：电感电流会进入 DCM，本公式的 CCM 前提不再成立")
    if calc.calc_id == "junction-temperature" and "power" in values:
        # 损耗很小但非零时提醒：多数场景下 0.0x W 的损耗意味着"损耗值没接上"，
        # 而不是"这颗器件真的只损耗几十毫瓦"。
        if values["power"] < 0.01:
            warnings.append(
                f"损耗仅 {values['power']:.4g} W：若该值来自另一条计算记录，"
                "请核对是否真的把损耗结果传了进来（传 0 会让 Tj 恒等于 Ta）"
            )
    # 时序余量为负 = 该接口在此工况下不满足时序要求。这是**结论性告警**：
    # 结果数值仍然是 OK（公式算得出），但下游不得把它当成"通过"。
    if calc.calc_id == "timing-setup-margin":
        margin = values["t_arrival"] - values["t_setup_required"]
        if margin < 0:
            warnings.append(
                f"建立余量为负（{margin:.6g} ns）：该接口在此工况下不满足时序要求，"
                "必须调整时钟/走线/器件或增加时序余量设计，不得据此宣称时序通过"
            )
    if calc.calc_id == "timing-hold-margin":
        margin = values["t_hold_actual"] - values["t_hold_required"]
        if margin < 0:
            warnings.append(
                f"保持余量为负（{margin:.6g} ns）：该接口在此工况下不满足时序要求，"
                "必须调整时钟/走线/器件或增加时序余量设计，不得据此宣称时序通过"
            )
    if calc.calc_id == "crystal-load-capacitance":
        c1, c2 = values["c1"], values["c2"]
        if c1 > 0 and c2 > 0:
            larger, smaller = max(c1, c2), min(c1, c2)
            if (larger - smaller) / larger > 0.20:
                warnings.append(
                    "两个负载电容通常取相同值，差异过大会引入占空比偏差"
                    f"（C1={c1:.6g} pF，C2={c2:.6g} pF，相差 {(larger - smaller) / larger:.1%}）"
                )
    return warnings


def compute_from_spec(spec: Mapping[str, Any]) -> CalcResult:
    """按 ``{"calc_id": ..., "inputs": {...}}`` 或 ``{"calculations": [...]}`` 批量计算。

    返回单条记录；批量请用 :func:`compute_batch`。
    """

    if not isinstance(spec, Mapping):
        raise CalcInputError(ERROR_ARG_INVALID, "spec 必须是对象")
    calc_id = spec.get("calc_id")
    if not isinstance(calc_id, str) or not calc_id:
        raise CalcInputError(ERROR_ARG_INVALID, "spec 缺少 calc_id")
    return compute(calc_id, spec.get("inputs") or {})


def compute_batch(specs: list[Mapping[str, Any]]) -> list[CalcResult]:
    return [compute_from_spec(spec) for spec in specs]


# ---------------------------------------------------------------- 规则评估

#: 规则比较算子（规则包里的 compare.op）。
_RULE_OPS: dict[str, Callable[[float, float], bool]] = {
    ">=": lambda left, right: left >= right,
    ">": lambda left, right: left > right,
    "<=": lambda left, right: left <= right,
    "<": lambda left, right: left < right,
    "==": lambda left, right: left == right,
}

#: 规则强度：must 违反即 FAIL；should 违反为 WARN；may 只作提示。
RULE_STRENGTHS = ("must", "should", "may")


def _normalize_rule_unit(unit: Any) -> str:
    """把规则/观测里的单位记号归一，供一致性比较用。

    只做记号归一（大小写、全称、`°C`），**不做量级换算**：`mV` 与 `V` 归一后仍然不同，
    因此会被判为不一致并要求显式换算——这正是我们要的行为（不替用户猜 1000 倍）。
    """

    if unit is None:
        return "1"
    if not isinstance(unit, str):
        return str(unit)
    raw = unit.strip()
    if raw == "":
        return "1"
    return _UNIT_ALIASES.get(raw.lower(), raw)


def _check_rule_units(
    rule: Mapping[str, Any],
    observed: Mapping[str, Any],
    operands: tuple[Any, Any],
) -> str | None:
    """校验规则两侧观测值的单位是否等于规则声明的 `expected_unit`。

    返回问题描述（字符串）表示应判 BLOCKED；返回 None 表示单位一致或规则未声明单位。

    为什么"未声明就放行"：`expected_unit` 是可选字段，仓库既有规则包没有它。
    若强制要求，这些规则会从"能算"变成"全部 BLOCKED"，属于用新契约破坏旧资产。
    因此只在规则**明确声明**了单位时严格校验；未声明时保持历史行为，
    但这也意味着单位安全取决于规则作者是否填了 `expected_unit`。
    """

    expected = rule.get("expected_unit")
    if not isinstance(expected, str) or not expected.strip():
        return None
    want = _normalize_rule_unit(expected)
    problems: list[str] = []
    for key in operands:
        if not isinstance(key, str):
            continue  # 数值常量（如右侧写 0）没有单位
        item = observed.get(key)
        if not isinstance(item, Mapping):
            continue  # 缺值已由调用方判 BLOCKED
        if item.get("value") is None:
            continue
        supplied = item.get("unit")
        if supplied is None:
            problems.append(f"{key} 缺少单位（规则要求 {expected}）")
        elif _normalize_rule_unit(supplied) != want:
            problems.append(
                f"{key} 的单位是 {supplied!r}，规则要求 {expected!r}；需显式换算后再比较"
            )
    return "；".join(problems) if problems else None


def evaluate_rule(
    rule: Mapping[str, Any],
    observed: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """评估一条可判定规则。

    ``rule`` 形如::

        {"id": "PWR-001", "statement": "...", "strength": "must", "version": "1.0.0",
         "applies_when": {"topology": "buck"}, "compare": {"left": "vin", "op": ">=", "right": "vin_min"},
         "source": {"kind": "datasheet", "ref": "..."}}

    ``observed`` 是 ``{"vin": {"value": 12, "unit": "V"}, ...}``。

    判定结果三档：``PASS`` / ``FAIL`` / ``WARN`` / ``NOT_APPLICABLE`` / ``BLOCKED``。
    ``applies_when`` 与 ``context`` 不匹配 → NOT_APPLICABLE（**不当作通过**）；
    观测缺值 → BLOCKED（不猜）。
    """

    rule_id = rule.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise CalcInputError(ERROR_ARG_INVALID, "规则缺少 id")
    strength = rule.get("strength")
    if strength not in RULE_STRENGTHS:
        raise CalcInputError(
            ERROR_ARG_INVALID, f"规则 {rule_id} 的 strength 必须是 {list(RULE_STRENGTHS)}，收到 {strength!r}"
        )
    applies = rule.get("applies_when") or {}
    if not isinstance(applies, Mapping):
        raise CalcInputError(ERROR_ARG_INVALID, f"规则 {rule_id} 的 applies_when 必须是对象")
    ctx = dict(context or {})
    for key, expected in applies.items():
        if key in observed:  # 观测值优先于外部上下文
            actual = observed[key].get("value") if isinstance(observed[key], Mapping) else observed[key]
        else:
            actual = ctx.get(key)
        if actual is None:
            return {
                "rule_id": rule_id,
                "strength": strength,
                "verdict": "BLOCKED",
                "reason": f"applies_when 需要 {key}={expected!r}，但未提供该上下文",
                "statement": rule.get("statement"),
                "source": rule.get("source"),
                "version": rule.get("version"),
            }
        if actual != expected:
            return {
                "rule_id": rule_id,
                "strength": strength,
                "verdict": "NOT_APPLICABLE",
                "reason": f"applies_when 不匹配：{key}={actual!r}，规则要求 {expected!r}",
                "statement": rule.get("statement"),
                "source": rule.get("source"),
                "version": rule.get("version"),
            }

    compare = rule.get("compare") or {}
    if not isinstance(compare, Mapping):
        raise CalcInputError(ERROR_ARG_INVALID, f"规则 {rule_id} 的 compare 必须是对象")
    left_key, right_key = compare.get("left"), compare.get("right")
    op = compare.get("op")
    if op not in _RULE_OPS:
        raise CalcInputError(
            ERROR_ARG_INVALID, f"规则 {rule_id} 的 compare.op 必须是 {list(_RULE_OPS)}，收到 {op!r}"
        )

    def pick(key: Any) -> tuple[float | None, str | None]:
        if isinstance(key, (int, float)) and not isinstance(key, bool):
            return float(key), None
        if not isinstance(key, str):
            return None, None
        item = observed.get(key)
        if item is None:
            return None, key
        if isinstance(item, Mapping):
            value = item.get("value")
            unit = item.get("unit")
        else:
            value, unit = item, None
        if value is None:
            return None, key
        return _to_number(value, parameter=key), unit

    left, left_missing = pick(left_key)
    right, right_missing = pick(right_key)
    absent = [name for name in (left_missing, right_missing) if name]
    if left is None or right is None:
        return {
            "rule_id": rule_id,
            "strength": strength,
            "verdict": "BLOCKED",
            "reason": "缺少观测值：" + "、".join(absent),
            "statement": rule.get("statement"),
            "source": rule.get("source"),
            "version": rule.get("version"),
        }

    # 单位一致性（quota #157）：此前 pick() 取出 unit 后直接丢弃，2400 mV 与 2.0 V
    # 会被当成 2400 与 2.0 直接比较并判 PASS——数值比对了，物理量却差 1000 倍。
    # 现在：规则**声明了** expected_unit 才严格校验；未声明则保持旧行为（不猜单位）。
    # 这样既补上了漏洞，又不让现有不带 expected_unit 的规则包突然全部 BLOCKED。
    unit_problem = _check_rule_units(rule, observed, (left_key, right_key))
    if unit_problem is not None:
        return {
            "rule_id": rule_id,
            "strength": strength,
            "verdict": "BLOCKED",
            "reason": unit_problem,
            "statement": rule.get("statement"),
            "source": rule.get("source"),
            "version": rule.get("version"),
        }

    passed = _RULE_OPS[op](left, right)
    verdict = "PASS" if passed else ("FAIL" if strength == "must" else "WARN")
    return {
        "rule_id": rule_id,
        "strength": strength,
        "verdict": verdict,
        "reason": f"{left_key}={_fmt(left)} {op} {right_key}={_fmt(right)} → {'成立' if passed else '不成立'}",
        "statement": rule.get("statement"),
        "source": rule.get("source"),
        "version": rule.get("version"),
    }


def evaluate_rules(
    rules: list[Mapping[str, Any]],
    observed: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """批量评估规则，返回汇总（FAIL 数决定整体是否通过）。"""

    results = [evaluate_rule(rule, observed, context=context) for rule in rules]
    summary = {"PASS": 0, "FAIL": 0, "WARN": 0, "BLOCKED": 0, "NOT_APPLICABLE": 0}
    for item in results:
        summary[item["verdict"]] += 1
    return {
        "schema_version": "hardbuddy/rule-evaluation@1",
        "rule_count": len(results),
        "summary": summary,
        "verdict": "FAIL" if summary["FAIL"] else ("BLOCKED" if summary["BLOCKED"] else "PASS"),
        "results": results,
    }
