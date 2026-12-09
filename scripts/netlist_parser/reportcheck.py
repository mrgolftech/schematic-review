"""报告与提案的一致性检查（design-proposal@1 ↔ report.md）。

为什么需要：`design-proposal-check` 只校验**提案**的结构与状态纪律，
完全不看报告。于是报告可以和提案脱节——实测过三类真实缺陷：

1. **过时表述**：读图之前报告写"元件取值不来自参考图"，读图之后没回改，
   读者会基于错误前提评审（比冗长严重得多）；
2. **数量漂移**：提案有 10 项 unresolved，报告标题还写"8 项"；
3. **空壳通过**：空报告 + 空提案 `{}` 曾直接 PASS——因为没有任何前置校验，
   集合比对在两边都为空时"天然一致"。

检查顺序（**固定，不可跳步**；`steps` 字段按此顺序输出）：

1. **Schema 检查**：提案必须先过 `hardbuddy/design-proposal@1`。
   不合法直接 FAIL（`REPORT_PROPOSAL_SCHEMA_INVALID`），**不再做后续集合比对**——
   在一份连必填字段都没有的提案上比集合，只会得到"两边都空所以一致"的假象。
2. **引用完整性**：ID 集合（UNR/ASM/CLM/REQ）、范围写法、calc_id、位号、篇幅。
3. **数值及单位**：提案 `calculations[].result` 的数值必须在报告中**按数字边界**出现，
   且单位必须一致（3.3 mA ≠ 3.3 A，3.3 ≠ 13.30，但 3.30 = 3.3）。
4. **语义复核**：确定性可判的表述一致性——声明状态（VERIFIED vs 待确认）、
   报告引用的证据页码能否在提案证据里找到、过时措辞（未读图/仅文字描述…）与已有证据冲突。
5. **工程师确认**：**工具不做**。前 4 步是工具做的，第 5 步必须人工；
   工具 PASS ≠ 设计 PASS（见输出 `human_review_required` / `disclaimer`）。

本模块只做**可确定性判定**的部分：集合与数量比对、数值出处与单位、状态措辞、
页码引用、篇幅。不做语义判断（报告是否写得清楚、电路结论是否正确），那属人工复核。
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

# 报告篇幅目标（SKILL.md §6.1）
LINE_TARGET = 250
LINE_HARD = 300

#: 提案 schema（契约真源在 schemas/hardbuddy.design-proposal.1.schema.json）
PROPOSAL_SCHEMA = "hardbuddy/design-proposal@1"

#: 检查步骤（顺序即执行顺序；输出里逐条给出"谁做的"）
CHECK_STEPS: tuple[dict[str, str], ...] = (
    {"step": "schema", "title": "Schema 检查", "by": "tool"},
    {"step": "references", "title": "引用完整性", "by": "tool"},
    {"step": "values", "title": "数值及单位", "by": "tool"},
    {"step": "semantics", "title": "语义复核（确定性部分）", "by": "tool"},
    {"step": "engineer", "title": "工程师确认", "by": "human"},
)

#: 工具 PASS 的含义边界——必须随结果一起输出，避免被当成"设计已通过"。
DISCLAIMER = (
    "前 4 步（Schema 检查 → 引用完整性 → 数值及单位 → 语义复核）由工具完成；"
    "第 5 步『工程师确认』必须人工完成。工具 PASS 只表示报告与提案在可确定性判定的范围内一致，"
    "**不等于设计 PASS**：电路结论是否正确、证据是否充分、表述是否清楚，均需人工复核。"
)

# ── ID 识别 ──────────────────────────────────────────────────────────────
# 为什么不再硬编码 `CLM-\d{3}`：design-proposal schema 对 ID 只要求 `minLength: 1`，
# 契约上 `CLM-1000`、`CLM-A1` 都是合法 ID。硬编码三位数会把它们判成"报告漏了声明"。
# 现在的策略是**优先从提案实际出现的 ID 集合派生**：提案里是什么 ID 就认什么 ID；
# 只有提案该项为空（无从派生）时，才退回宽松的通用格式做"未知引用"检测。
_ID_PATTERNS = {
    "unresolved": re.compile(r"\bUNR-\d{3,}\b"),
    "assumptions": re.compile(r"\bASM-\d{3,}\b"),
    "claims": re.compile(r"\bCLM-\d{3,}\b"),
    "requirements": re.compile(r"\bREQ-\d{3,}\b"),
}

#: 提案为空时用于"未知引用"检测的兜底格式（宽松：任意后缀，不限定数字位数）
_FALLBACK_ID_PATTERNS = {
    "unresolved": re.compile(r"\bUNR-[A-Za-z0-9][A-Za-z0-9_-]*"),
    "assumptions": re.compile(r"\bASM-[A-Za-z0-9][A-Za-z0-9_-]*"),
    "claims": re.compile(r"\bCLM-[A-Za-z0-9][A-Za-z0-9_-]*"),
    "requirements": re.compile(r"\bREQ-[A-Za-z0-9][A-Za-z0-9_-]*"),
}

# 范围写法：`CLM-001～CLM-010` / `CLM-001~004` / `CLM-001-CLM-010` / `CLM-001 至 CLM-010`。
# 这类写法**不算覆盖**：读者无法据此定位到具体条目，且容易掩盖漏项
# （实测：报告写"CLM-001～004"，但 002/003/004 正文里根本没出现）。
#
# 两个必须守住的边界（用户实测缺陷 P0-a#2）：
#   * **只允许同一行内**：早期用 `\s*` 连接，`\s` 含换行，于是
#     "- CLM-001\n- CLM-002" 这种普通项目符号列表被当成范围 `CLM-001 - CLM-002`，
#     两个合法 ID 被从"已覆盖集合"里删掉 → 逐个列出的报告被误判为漏项。
#     这里改用 `[ \t]*`，换行一律不跨。
#   * **`-` 必须两侧都是 ID**：`CLM-001 - 声明一` 是"ID + 破折号 + 正文"，
#     不是范围；只有 `CLM-001-CLM-002` / `CLM-001-002` 才算。
_RANGE_PATTERN = re.compile(
    r"\b(?P<prefix>UNR|ASM|CLM|REQ)-(?P<start>\d{3,})[ \t]*"
    r"(?:[～~—至到][ \t]*(?:(?P=prefix)-)?|-(?P=prefix)-)"
    r"(?P<end>\d{3,})\b"
)

# ── 数值与单位 ───────────────────────────────────────────────────────────
#: 数字边界（用户实测缺陷 P0-a#3 的根本修法）：
#:   * 前不能是数字/字母/小数点 → `13.30` 里的 `3.30` 不算，`x3.3` 里的 `3.3` 不算；
#:   * 后不能是数字/小数点 → `3.3` 不能从 `3.30` 里截出半截；
#:   * 后**可以**紧跟单位字母（`3.3mA`），因为 `mA`/`V`/`Ω` 不是数字，截断后单位由
#:     `_UNIT_SUFFIX_RE` 单独解析；真正要排除的是 `3.3x` 这类非单位字母，由单位正则兜底
#:     （匹配不到单位 → 单位视为缺失，不会误判成一致）。
_NUMBER_RE = re.compile(r"(?<![\dA-Za-z.])(?P<num>\d+(?:\.\d+)?)(?![\d.])")

#: 单位别名 → 规范单位。只做**同量纲内**的等价，不跨量纲换算：
#: `mA` 与 `A` 是同一量纲但数值不同，必须按数值比较（3.3 mA ≠ 3.3 A）；
#: `Ω`/`ohm`/`R` 视为同一单位的不同写法。
_UNIT_ALIASES = {
    "ma": "ma",
    "a": "a",
    "ua": "ua",
    "µa": "ua",
    "μa": "ua",
    "na": "na",
    "mv": "mv",
    "v": "v",
    "kv": "kv",
    "mw": "mw",
    "w": "w",
    "ohm": "ohm",
    "ω": "ohm",
    "r": "ohm",
    "nf": "nf",
    "pf": "pf",
    "uf": "uf",
    "µf": "uf",
    "μf": "uf",
    "f": "f",
    "nh": "nh",
    "uh": "uh",
    "µh": "uh",
    "μh": "uh",
    "mh": "mh",
    "h": "h",
    "hz": "hz",
    "khz": "khz",
    "mhz": "mhz",
    "ghz": "ghz",
    "ms": "ms",
    "us": "us",
    "µs": "us",
    "μs": "us",
    "ns": "ns",
    "s": "s",
    "°c": "c",
    "c": "c",
    "℃": "c",
    "%": "%",
    "mm": "mm",
    "mil": "mil",
    "db": "db",
}

#: 数字后面紧跟的单位（含 `mA`、`Ω`、`°C`、`%` 等）；大小写敏感地交给 _normalize_unit。
_UNIT_SUFFIX_RE = re.compile(
    r"[ \t]*(?P<unit>%|°C|℃|µA|μA|uA|mA|nA|kA|A|µV|μV|uV|mV|kV|V|mW|kW|W|MΩ|kΩ|Ω|ohm|R|"
    r"µF|μF|uF|nF|pF|mF|F|µH|μH|uH|nH|mH|H|GHz|MHz|kHz|Hz|ms|µs|μs|us|ns|s|mm|mil|dB)"
)

# ── 语义复核：状态措辞 ───────────────────────────────────────────────────
#: 表示"未确认"的措辞（PROPOSED 语义）
_PROPOSED_WORDS = (
    "PROPOSED",
    "待确认",
    "待核实",
    "待验证",
    "未确认",
    "未核实",
    "未验证",
    "尚待确认",
    "候选",
    "暂定",
)
#: 表示"已核实"的措辞（VERIFIED 语义）
_VERIFIED_WORDS = ("VERIFIED", "已核实", "已确认", "已验证", "已查证")

# ── 语义复核：证据页码 ───────────────────────────────────────────────────
_PAGE_PATTERNS = (
    re.compile(r"(?<![A-Za-z])[Pp]\.?\s?(?P<page>\d{1,4})(?![\d])"),
    re.compile(r"第\s*(?P<page>\d{1,4})\s*页"),
    re.compile(r"(?i)\bpage\s*(?P<page>\d{1,4})\b"),
    re.compile(r"(?i)\bpp?\.\s*(?P<page>\d{1,4})\b"),
)

# ── 语义复核：过时措辞 ───────────────────────────────────────────────────
#: 每条：(正则, 说明, 需要哪类证据才判定"过时")。
#: 只在提案**确实有**对应证据时才报 error——没有证据时这些措辞是诚实的，
#: 报错会让作者被迫删掉真实的不确定性（那才是更严重的错误）。
_STALE_PHRASES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"未读图|没有读图|未读原理图|未查看(?:参考)?图|未查看参考电路|未查看参考图"),
        "未读图/未查看参考图",
        "schematic",
    ),
    (
        re.compile(r"不来自参考图|不来自参考电路|并非来自参考图|非来自参考图"),
        "取值不来自参考图",
        "schematic",
    ),
    (
        re.compile(r"仅文字描述|只有文字描述|仅凭文字|仅依据文字"),
        "仅文字描述",
        "any",
    ),
    (
        re.compile(r"没有参考电路|无参考电路|缺少参考电路"),
        "没有参考电路",
        "schematic",
    ),
)


# --------------------------------------------------------------------------- #
# 提案读取
# --------------------------------------------------------------------------- #
def _proposal_ids(proposal: dict[str, Any]) -> dict[str, set[str]]:
    return {
        "unresolved": {u.get("id", "") for u in proposal.get("unresolved") or []} - {""},
        "assumptions": {a.get("id", "") for a in proposal.get("assumptions") or []} - {""},
        "claims": {c.get("claim_id", "") for c in proposal.get("claims") or []} - {""},
        "requirements": {r.get("id", "") for r in proposal.get("requirements") or []} - {""},
    }


def _calc_ids(proposal: dict[str, Any]) -> set[str]:
    return {c.get("calc_id", "") for c in proposal.get("calculations") or []} - {""}


def _refdes(proposal: dict[str, Any]) -> set[str]:
    return {
        c.get("refdes", "")
        for c in proposal.get("component_suggestions") or []
        if c.get("refdes")
    }


def _id_occurrences(text: str, ids: Iterable[str]) -> dict[str, int]:
    """统计每个提案 ID 在报告中的出现次数（按完整 ID 边界匹配）。

    直接 `id in text` 会让 `CLM-001` 命中 `CLM-0010`；这里用 `\\b` 边界。
    """

    out: dict[str, int] = {}
    for ident in ids:
        n = len(re.findall(rf"(?<![A-Za-z0-9_-]){re.escape(ident)}(?![A-Za-z0-9_-])", text))
        if n:
            out[ident] = n
    return out


def _report_ids(text: str, proposal_ids: dict[str, set[str]]) -> dict[str, set[str]]:
    """报告里出现的 ID 集合。

    两种来源**合并**，缺一不可：
      1. **提案实际 ID**（主）：提案里是什么 ID 就认什么 ID，不硬编码格式；
      2. 通用格式（辅）：用来发现"报告引用了提案中不存在的 ID"——
         只认提案 ID 的话，`UNR-009` 这种幽灵引用永远抓不到（提案里没有，自然匹配不上）。
    两者都按完整 ID 边界匹配，`CLM-001` 不会命中 `CLM-0010`。
    """

    out: dict[str, set[str]] = {}
    for key, known in proposal_ids.items():
        found = set(_id_occurrences(text, known))
        found |= set(_FALLBACK_ID_PATTERNS[key].findall(text))
        out[key] = found
    return out


def _ranged_ids(text: str, known: Iterable[str]) -> tuple[set[str], list[str]]:
    """找出范围写法覆盖的 ID 与范围原文。

    只返回**提案里真实存在**的 ID：`CLM-001～CLM-010` 而提案只有 001~005 时，
    只剔除 001~005，不凭空造出 006~010。
    """

    known_set = set(known)
    ranged: set[str] = set()
    spans: list[str] = []
    for match in _RANGE_PATTERN.finditer(text):
        prefix = match.group("prefix")
        start_s, end_s = match.group("start"), match.group("end")
        spans.append(match.group(0))
        start, end = int(start_s), int(end_s)
        if start > end:
            continue
        width = max(len(start_s), len(end_s))
        for n in range(start, end + 1):
            candidate = f"{prefix}-{n:0{width}d}"
            if candidate in known_set:
                ranged.add(candidate)
    return ranged, spans


# --------------------------------------------------------------------------- #
# 数值与单位
# --------------------------------------------------------------------------- #
def _normalize_unit(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = raw.strip().lower()
    return _UNIT_ALIASES.get(key, key)


def _number_tokens(text: str) -> list[tuple[Decimal, str | None, int]]:
    """把报告里的数字切成 (数值, 单位, 位置)。

    单位来源有两种，按优先级：
      1. 数字**紧邻**的后缀（允许一个空格）：`3.3 mA`、`3.3mA`；
      2. Markdown 表格的相邻单元格：`| c1 | 3.30 | mA |` —— 数值与单位分列是
         最常见的报告写法，不认这一种就会把"单位正确"的表格误判成缺单位。
    数值用 Decimal 比较，避免 `3.30`/`3.3` 的浮点误差。
    """

    tokens: list[tuple[Decimal, str | None, int]] = []
    for match in _NUMBER_RE.finditer(text):
        try:
            value = Decimal(match.group("num"))
        except InvalidOperation:  # pragma: no cover - 正则已保证可解析
            continue
        unit_match = _UNIT_SUFFIX_RE.match(text, match.end())
        unit = _normalize_unit(unit_match.group("unit")) if unit_match else None
        if unit is None:
            unit = _table_cell_unit(text, match.end())
        tokens.append((value, unit, match.start()))
    return tokens


def _table_cell_unit(text: str, pos: int) -> str | None:
    """数字位于表格单元格时，取**下一个**单元格作为单位（`| 3.30 | mA |`）。

    只认"本行内、紧邻的 `|` 分隔的单值单元格"，避免把任意后续文字当单位。
    """

    line_end = text.find("\n", pos)
    line = text[pos : line_end if line_end != -1 else len(text)]
    cell = re.match(r"[ \t]*\|[ \t]*(?:(?P<unit>[^|\n]{1,12}?)[ \t]*\|)?", line)
    if not cell or not cell.group("unit"):
        return None
    return _normalize_unit(cell.group("unit"))


def _value_shown(value: float, unit: str | None, tokens: list[tuple[Decimal, str | None, int]]) -> bool:
    """报告里是否以**正确的数值与单位**写出了该结果。

    规则（用户实测缺陷 P0-a#3）：
      * 数值按 Decimal 相等比较：`3.30`、`3.300` 都等于 `3.3`；
      * 数字边界匹配：`13.30` 里的 `3.30` 不算（正则已排除前导数字）；
      * 单位：提案给了单位时，报告数字**必须带同一单位**；带不同单位（mA vs A）
        视为不一致，不带单位也视为不一致（否则无法判断读者看到的是哪个量）。
    """

    try:
        want = Decimal(str(value))
    except InvalidOperation:  # pragma: no cover - schema 已保证是 number
        return False
    want_unit = _normalize_unit(unit)
    for got, got_unit, _pos in tokens:
        if got != want:
            continue
        if want_unit is None:
            return True
        if got_unit == want_unit:
            return True
    return False


# --------------------------------------------------------------------------- #
# 语义复核
# --------------------------------------------------------------------------- #
def _claim_evidence_pages(proposal: dict[str, Any]) -> set[int]:
    """提案里登记的证据页码（evidence[].page）。"""

    pages: set[int] = set()
    for item in proposal.get("evidence") or []:
        page = item.get("page")
        if isinstance(page, int) and page > 0:
            pages.add(page)
    return pages


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """按行切句：一行内按中英文句末标点切，行本身是硬边界。

    为什么按行：Markdown 的表格行/列表行里一个 ID 与一句状态描述属于同一条记录，
    跨行聚合会把相邻条目的状态串到一起（`CLM-001 已核实` 下一行 `CLM-002 待确认`
    会被误判成 001 同时"已核实"和"待确认"）。
    """

    spans: list[tuple[int, int]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        line_start = offset
        offset += len(line)
        body = line.rstrip("\r\n")
        pos = 0
        for match in re.finditer(r"[。；;！!？?]", body):
            spans.append((line_start + pos, line_start + match.end()))
            pos = match.end()
        if pos < len(body):
            spans.append((line_start + pos, line_start + len(body)))
    return spans


def _status_words(segment: str) -> set[str]:
    """片段里出现的状态措辞（已归一为 'PROPOSED' / 'VERIFIED' 两类）。

    为什么不能简单 `word in segment`：中文措辞存在包含关系——
    `未确认` 是 `确认` 的扩展、`已确认` 与 `未确认` 只差一个字。
    直接子串匹配会让 `已确认` 同时命中 `确认`，或让 `未确认` 被更长的 `已确认` 掩盖。
    这里的做法是**先按长度降序匹配并"挖掉"已匹配的片段**，长措辞优先：
    `未确认` 先于 `确认` 命中，`已确认` 不会把 `未确认` 也带走。
    """

    remaining = segment
    found: set[str] = set()
    for word, category in sorted(
        [(w, "PROPOSED") for w in _PROPOSED_WORDS] + [(w, "VERIFIED") for w in _VERIFIED_WORDS],
        key=lambda item: len(item[0]),
        reverse=True,
    ):
        if word in remaining:
            found.add(category)
            # 挖掉已匹配片段，避免短措辞从长措辞里再命中一次（如 未确认 → 确认）
            remaining = remaining.replace(word, "\0")
    return found


def _check_claim_status(
    text: str,
    proposal: dict[str, Any],
    add,
) -> None:
    """声明状态一致性：VERIFIED 的声明不得在报告里被写成待确认，反之亦然。

    判定范围是**同一行同一句**（见 `_sentence_spans`）。只对提案里**明确写了状态**
    的声明生效；声明文本本身（claims[].text）也参与匹配，这样报告用中文转述
    （不写 CLM ID）时同样能抓到。
    """

    claims = proposal.get("claims") or []
    if not claims:
        return
    spans = _sentence_spans(text)
    for claim in claims:
        status = claim.get("status")
        if status not in ("VERIFIED", "PROPOSED"):
            continue
        keys = [claim.get("claim_id") or ""]
        claim_text = (claim.get("text") or "").strip()
        if len(claim_text) >= 4:
            keys.append(claim_text)
        for key in keys:
            if not key:
                continue
            hits = [m.start() for m in re.finditer(re.escape(key), text)]
            if not hits:
                continue
            for pos in hits:
                for start, end in spans:
                    if not (start <= pos < end):
                        continue
                    segment = text[start:end]
                    words = _status_words(segment)
                    wrong = "PROPOSED" if status == "VERIFIED" else "VERIFIED"
                    if wrong in words and status not in words:
                        label = claim.get("claim_id") or claim_text
                        want = "已核实/VERIFIED" if status == "VERIFIED" else "待确认/PROPOSED"
                        got = "待确认/PROPOSED" if wrong == "PROPOSED" else "已核实/VERIFIED"
                        add(
                            "error",
                            "REPORT_CLAIM_STATUS_MISMATCH",
                            f"声明 {label} 在提案中 status={status}，报告却写成 {got}"
                            f"（{segment.strip()[:60]}）；状态必须与提案一致，"
                            f"应为 {want}，或先改提案再改报告",
                        )
                    break


def _check_evidence_pages(text: str, proposal: dict[str, Any], add) -> None:
    """报告引用的页码必须能在提案 evidence[] 里找到。

    只在提案**登记了证据**时生效：提案没有任何证据时报告本来就不该引页码
    （那种情况由"报告引用了不存在的证据"来管，不在这里重复报）。
    """

    pages = _claim_evidence_pages(proposal)
    if not pages:
        return
    cited: set[int] = set()
    for pattern in _PAGE_PATTERNS:
        for match in pattern.finditer(text):
            try:
                cited.add(int(match.group("page")))
            except (TypeError, ValueError):  # pragma: no cover
                continue
    unknown = sorted(cited - pages)
    if unknown:
        add(
            "error",
            "REPORT_EVIDENCE_PAGE_UNKNOWN",
            f"报告引用了提案证据中没有的页码：{', '.join(f'p{p}' for p in unknown)}；"
            f"提案已登记页码：{', '.join(f'p{p}' for p in sorted(pages))}。"
            "页码必须来自提案 evidence[]，否则无法追溯",
        )


def _has_kind(proposal: dict[str, Any], kind: str) -> bool:
    for item in proposal.get("evidence") or []:
        if kind == "any":
            return True
        if item.get("kind") == kind:
            # 证据必须能定位（有文件），否则"有证据"是空话
            if item.get("file"):
                return True
    return False


def _check_stale_phrases(text: str, proposal: dict[str, Any], add) -> None:
    """过时措辞：报告说"没读图/仅文字描述"，而提案已有对应证据 → error。

    反过来（提案没证据、报告也没说）不报——没有证据时保持诚实的不确定性是正确的。
    """

    for pattern, label, need in _STALE_PHRASES:
        match = pattern.search(text)
        if not match:
            continue
        if not _has_kind(proposal, need):
            continue
        where = "参考图/原理图" if need == "schematic" else "参考证据"
        add(
            "error",
            "REPORT_STALE_STATEMENT",
            f"报告仍写「{label}」（{match.group(0)}），但提案已有{where}证据；"
            "这是过时表述：读者会基于错误前提评审，请回改报告或说明为何该证据不适用",
        )


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def _schema_findings(proposal: Any) -> list[dict[str, str]]:
    """按 design-proposal@1 校验提案，返回 error 级 finding（空表示通过）。"""

    from .schema_registry import SchemaRegistryError, validate_document

    try:
        errors = validate_document(proposal, PROPOSAL_SCHEMA)
    except SchemaRegistryError as exc:
        return [
            {
                "level": "error",
                "code": "REPORT_PROPOSAL_SCHEMA_INVALID",
                "message": f"无法加载提案 schema（{exc.code}）：{exc.message}",
            }
        ]
    if not errors:
        return []
    head = errors[:5]
    detail = "；".join(f"{e.path or '<root>'} {e.code}: {e.message}" for e in head)
    more = "" if len(errors) <= 5 else f"（共 {len(errors)} 处，仅列前 5）"
    return [
        {
            "level": "error",
            "code": "REPORT_PROPOSAL_SCHEMA_INVALID",
            "message": f"提案不符合 {PROPOSAL_SCHEMA}：{detail}{more}；"
            "Schema 不合法时不再做后续集合比对——在缺字段的提案上比集合只会得到假一致",
        }
    ]


def check_report(
    report_path: Path,
    proposal_path: Path,
    line_target: int = LINE_TARGET,
    line_hard: int = LINE_HARD,
    *,
    strict_values: bool = False,
) -> dict[str, Any]:
    """比对报告与提案。

    返回 `findings[]`；`ok` 表示无 error 级问题。`steps` 逐条给出检查顺序与执行者，
    `human_review_required` 恒为 True——工具 PASS 不等于设计 PASS。

    `strict_values`（默认 False，向后兼容）控制"计算结果未在报告出现"的严重程度：

    * False：`REPORT_VALUE_NOT_SHOWN` 为 **warning**。有意省略数值是合法的
      （例如某计算仅用于方案对比），不该因此判报告不合格；
    * True：同一 finding **升为 error**，message 注明"严格模式"。用于"报告必须
      逐项给出计算结果"的交付场景。

    升级时**只改 level，不改 code**——调用方按 code 统计/过滤时不会因为模式切换而断。
    """

    result: dict[str, Any] = {
        "report": str(report_path),
        "proposal": str(proposal_path),
        "line_count": 0,
        "line_target": line_target,
        "line_hard": line_hard,
        "strict_values": bool(strict_values),
        "findings": [],
        "error_count": 0,
        "warning_count": 0,
        "ok": False,
        "error": None,
        "error_code": None,
        "steps": [dict(step) for step in CHECK_STEPS],
        "steps_run": [],
        "schema_checked": False,
        "human_review_required": True,
        "disclaimer": DISCLAIMER,
    }
    try:
        text = Path(report_path).read_text(encoding="utf-8")
        proposal = json.loads(Path(proposal_path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        result["error"] = f"文件不存在：{exc.filename}"
        result["error_code"] = "REPORT_FILE_NOT_FOUND"
        return result
    except json.JSONDecodeError as exc:
        result["error"] = f"提案不是合法 JSON：{exc}"
        result["error_code"] = "PROPOSAL_INVALID_JSON"
        return result

    result["line_count"] = len(text.splitlines())
    findings: list[dict[str, str]] = []

    def add(level: str, code: str, message: str) -> None:
        findings.append({"level": level, "code": code, "message": message})

    def finish() -> dict[str, Any]:
        result["findings"] = findings
        result["error_count"] = sum(1 for f in findings if f["level"] == "error")
        result["warning_count"] = sum(1 for f in findings if f["level"] == "warning")
        result["ok"] = result["error_count"] == 0
        return result

    # ── 步骤 1：Schema 检查（不合法则**停止**，不做集合比对）────────────────
    result["steps_run"].append("schema")
    schema_findings = _schema_findings(proposal)
    if schema_findings:
        findings.extend(schema_findings)
        result["schema_checked"] = False
        return finish()
    result["schema_checked"] = True
    if not isinstance(proposal, dict):  # pragma: no cover - schema 已保证 object
        return finish()

    # ── 步骤 2：引用完整性 ───────────────────────────────────────────────
    result["steps_run"].append("references")

    # 2.1 篇幅
    lines = result["line_count"]
    if lines > line_hard:
        add(
            "error",
            "REPORT_TOO_LONG",
            f"报告 {lines} 行，超过硬上限 {line_hard} 行；"
            "报告只给结论与关键判据，完整数据留在提案（SKILL.md §6.1）",
        )
    elif lines > line_target:
        add(
            "warning",
            "REPORT_OVER_TARGET",
            f"报告 {lines} 行，超过目标 {line_target} 行；需在报告中说明为何无法压缩",
        )

    # 2.2 ID 集合
    prop_ids = _proposal_ids(proposal)
    report_ids = _report_ids(text, prop_ids)

    # 范围写法里的 ID 不算覆盖（只剔除提案里真实存在的 ID）
    all_known = set().union(*prop_ids.values()) if prop_ids else set()
    ranged, range_spans = _ranged_ids(text, all_known)
    if range_spans:
        for key in report_ids:
            report_ids[key] -= ranged
        sample = ", ".join(sorted(ranged)[:3]) if ranged else ""
        add(
            "warning",
            "REPORT_RANGE_NOTATION",
            f"报告使用了范围写法 {'、'.join(range_spans[:3])}"
            + (f"（涉及 {len(ranged)} 个 ID：{sample}…）" if ranged else "")
            + "；范围写法不算覆盖，读者无法据此定位，建议逐个列出或改用索引表",
        )

    # unresolved / claims 必须全部在报告中出现（它们是读者要看的待确认与结论）
    for key, label in (("unresolved", "未解决项"), ("claims", "声明")):
        expected = prop_ids[key]
        missing = expected - report_ids[key]
        if missing:
            add(
                "error",
                f"REPORT_MISSING_{key.upper()}",
                f"报告未提及 {len(missing)} 个{label}：{', '.join(sorted(missing))}；"
                "报告必须覆盖全部未解决项，声明可用索引形式",
            )
        extra = report_ids[key] - expected
        if extra:
            add(
                "error",
                f"REPORT_UNKNOWN_{key.upper()}",
                f"报告引用了提案中不存在的{label}：{', '.join(sorted(extra))}；"
                "可能是提案改动后报告未回改",
            )

    # assumptions 只要求"报告里出现的都存在"（报告只列关键项，不要求全列）
    extra_asm = report_ids["assumptions"] - prop_ids["assumptions"]
    if extra_asm:
        add(
            "error",
            "REPORT_UNKNOWN_ASSUMPTIONS",
            f"报告引用了提案中不存在的假设：{', '.join(sorted(extra_asm))}",
        )

    # requirements：报告出现的必须存在
    extra_req = report_ids["requirements"] - prop_ids["requirements"]
    if extra_req:
        add(
            "error",
            "REPORT_UNKNOWN_REQUIREMENTS",
            f"报告引用了提案中不存在的需求：{', '.join(sorted(extra_req))}",
        )

    # 2.3 计算 ID
    calcs = _calc_ids(proposal)
    referenced = {c for c in calcs if c in text}
    if calcs and not referenced:
        add(
            "error",
            "REPORT_NO_CALC_REFERENCE",
            f"报告未引用任何 calc_id（提案有 {len(calcs)} 项计算）；"
            "数值结论必须能追溯到计算记录",
        )
    unknown_calcs = {
        m for m in re.findall(r"`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`", text) if m not in calcs
    }
    # 只报告"看起来像 calc_id 但提案里没有"的：带连字符的小写标识符
    suspicious = {
        m
        for m in unknown_calcs
        if any(
            token in m
            for token in (
                "calc",
                "budget",
                "current",
                "resistor",
                "dissipation",
                "charge",
            )
        )
    }
    if suspicious:
        add(
            "warning",
            "REPORT_UNKNOWN_CALC_ID",
            f"报告引用了提案中不存在的 calc_id：{', '.join(sorted(suspicious))}",
        )

    # 2.4 元件位号
    refs = _refdes(proposal)
    if refs:
        missing_refs = {r for r in refs if not re.search(rf"\b{re.escape(r)}\b", text)}
        if missing_refs:
            add(
                "error",
                "REPORT_MISSING_REFDES",
                f"报告未提及元件位号：{', '.join(sorted(missing_refs))}",
            )

    # ── 步骤 3：数值及单位 ───────────────────────────────────────────────
    result["steps_run"].append("values")
    tokens = _number_tokens(text)
    missing_values: list[str] = []
    unit_mismatch: list[str] = []
    for calc in proposal.get("calculations") or []:
        calc_result = calc.get("result") or {}
        value = calc_result.get("value")
        if value is None:
            continue
        unit = calc_result.get("unit")
        if _value_shown(value, unit, tokens):
            continue
        want = Decimal(str(value)).normalize()
        want_unit = _normalize_unit(unit)
        # 数值对但单位不对 → 单位问题；数值本身没出现 → 未展示
        same_number_other_unit = [
            got_unit
            for got, got_unit, _ in tokens
            if got == want and got_unit != want_unit
        ]
        if same_number_other_unit:
            unit_mismatch.append(
                f"{calc.get('calc_id')}={value} {unit or '(无单位)'}"
                f"（报告写作 {same_number_other_unit[0] or '(无单位)'}）"
            )
        else:
            missing_values.append(f"{calc.get('calc_id')}={value} {unit or ''}".strip())
    if unit_mismatch:
        add(
            "error",
            "REPORT_UNIT_MISMATCH",
            f"以下计算结果的数值出现在报告中但单位不一致：{', '.join(unit_mismatch)}；"
            "单位不同即量级不同（mA 与 A 差 1000 倍），必须按提案单位书写",
        )
    if missing_values:
        # 严格模式只改 level，**不改 code**：调用方按 code 统计/过滤时不会因模式切换而断。
        # message 必须同时给出 calc_id 与数值——只说"缺了"而不说"缺哪个数"，
        # 使用者还得回头翻提案才能补，等于把定位成本又推回给人。
        detail = f"以下计算结果未在报告中出现：{', '.join(missing_values)}；"
        add(
            "error" if strict_values else "warning",
            "REPORT_VALUE_NOT_SHOWN",
            detail
            + (
                "严格模式（strict_values）：计算结果必须出现在报告中，"
                "确属有意省略的需在报告中显式说明并改用非严格模式复核"
                if strict_values
                else "若属有意省略（例如仅方案对比用）应在报告中说明"
            ),
        )

    # ── 步骤 4：语义复核（确定性部分）────────────────────────────────────
    result["steps_run"].append("semantics")
    _check_claim_status(text, proposal, add)
    _check_evidence_pages(text, proposal, add)
    _check_stale_phrases(text, proposal, add)

    # ── 步骤 5：工程师确认 —— 工具不做，恒为人工 ──────────────────────────
    return finish()
