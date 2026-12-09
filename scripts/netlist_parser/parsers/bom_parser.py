"""BOM 解析（XLSX / CSV）。

XLSX 用 ``openpyxl`` 读取：手写 zipfile+ElementTree 版本只能读第一个工作表，
且不处理合并单元格、公式缓存值、日期格式和富文本，真实 BOM 很容易踩到。
``openpyxl`` 与它的依赖 ``et-xmlfile`` 都是纯 Python wheel，不引入平台相关依赖
（依赖策略见 quota #6）。

支持实际工程中常见的表头（中英文），一条记录对应多个位号；
无法确定装配状态、型号冲突或位号不匹配时保留原始记录并给出诊断，
不猜测、不静默丢弃。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from openpyxl import load_workbook

from ..model.schema import BomLine

#: openpyxl 读取时用的数据模式：data_only=True 取公式的**缓存值**（Excel 上次计算的结果），
#: 因为 BOM 里的数量/位号通常是公式算出来的，读公式文本没有意义。
_OPENPYXL_KWARGS: dict[str, object] = {"data_only": True, "read_only": True}

#: 表头关键词 → 归一化字段。匹配时忽略大小写与空白。
HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    "refdes": ("标号", "位号", "元件号", "器件位号", "refdes", "reference", "designator", "references"),
    "mpn": ("型号", "物料编码", "料号", "制造商型号", "mpn", "part number", "partnumber", "manufacturer part"),
    "description": ("名称", "描述", "物料描述", "description", "value", "器件名称"),
    "footprint": ("封装", "footprint", "package", "pcb footprint", "封装形式"),
    "manufacturer": ("生产厂家", "厂家", "制造商", "厂商", "manufacturer", "vendor", "mfr"),
    "quantity": ("单机数量", "数量", "qty", "quantity", "用量"),
    "remarks": ("备注", "说明", "remark", "remarks", "comment", "note"),
    "change_flag": ("变更标识", "变更", "change", "eco"),
    "assembly": ("装配", "装配状态", "dnp", "dni", "贴装", "装焊"),
}

#: 仅允许整格精确匹配的同义词（避免 "part" 误命中 "Part Reference" 等复合表头）
EXACT_HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    "mpn": ("part", "partname", "器件型号"),
}

DNP_PATTERNS = (
    r"\bDNP\b",
    r"^DNP[_-]",
    r"\bDNI\b",
    r"\bNOT\s+PLACED\b",
    r"\bNO\s+PLACE\b",
    r"\bNC\b",
    r"不装",
    r"未装",
    r"不贴",
    r"不焊",
    r"空贴",
)

#: 型号/描述列中仅识别明确 DNP 标记，不把 "NC"（未连接）误判为 DNP
MPN_DNP_PATTERNS = tuple(p for p in DNP_PATTERNS if p != r"\bNC\b")

KNOWN_HEADER_HITS = 3  # 一行内命中多少个已知表头才认定为表头行


@dataclass
class BomParseResult:
    lines: list[BomLine] = field(default_factory=list)
    header_row: int | None = None
    column_map: dict[str, int] = field(default_factory=dict)
    unmapped_headers: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    source: str = ""
    sheet_name: str | None = None

    def to_json(self) -> dict:
        return {
            "source": self.source,
            "sheet_name": self.sheet_name,
            "header_row": self.header_row,
            "column_map": self.column_map,
            "unmapped_headers": self.unmapped_headers,
            "line_count": len(self.lines),
            "diagnostics": self.diagnostics,
        }


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).strip().lower()


def _match_header(cell: str) -> str | None:
    norm = _norm(cell)
    if not norm:
        return None
    for target, synonyms in HEADER_SYNONYMS.items():
        if any(norm == _norm(synonym) for synonym in synonyms):
            return target
    for target, synonyms in EXACT_HEADER_SYNONYMS.items():
        if any(norm == _norm(synonym) for synonym in synonyms):
            return target
    for target, synonyms in HEADER_SYNONYMS.items():
        for synonym in synonyms:
            key = _norm(synonym)
            if len(key) >= 2 and key in norm:
                return target
    return None


def _split_refdes(value: str) -> tuple[list[str], list[str]]:
    """拆分位号列表，返回 (位号, 诊断)。支持逗号/分号/空白分隔，保守展开简单区间。"""

    diagnostics: list[str] = []
    if not value:
        return [], diagnostics
    tokens = [t.strip() for t in re.split(r"[,;，、\s]+", value) if t.strip()]
    out: list[str] = []
    for token in tokens:
        m = re.fullmatch(r"([A-Za-z]+)(\d+)\s*[-~]\s*([A-Za-z]*)(\d+)", token)
        if m:
            prefix, start, prefix2, end = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
            if prefix2 and prefix2.upper() != prefix.upper():
                diagnostics.append(f"位号区间前缀不一致，未展开：{token}")
                out.append(token)
                continue
            if end - start > 500:
                diagnostics.append(f"位号区间过大，未展开：{token}")
                out.append(token)
                continue
            diagnostics.append(f"已展开位号区间：{token} -> {prefix}{start}..{prefix}{end}")
            out.extend(f"{prefix}{i}" for i in range(start, end + 1))
            continue
        out.append(token)
    return out, diagnostics


def _detect_assembly(
    *values: str | None, mpn: str | None = None, description: str | None = None
) -> tuple[str | None, str | None]:
    """从备注/变更/装配/型号字段判断装配状态，返回 (状态, 依据)。"""

    for value in values:
        if not value:
            continue
        text = value.strip()
        if not text:
            continue
        for pattern in DNP_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                return "DNP", f"BOM 字段命中 {pattern}：{text}"
        if re.search(r"装|place", text, re.IGNORECASE):
            return "ASSEMBLED", f"BOM 字段：{text}"
    for value in (mpn, description):
        if not value:
            continue
        text = value.strip()
        if not text:
            continue
        for pattern in MPN_DNP_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                return "DNP", f"BOM 型号/描述字段命中 {pattern}：{text}"
    return None, None


# --------------------------------------------------------------- XLSX


def _cell_text(value: object) -> str:
    """把 openpyxl 的单元格值转成去空白的字符串。

    openpyxl 会返回 ``int`` / ``float`` / ``datetime`` / ``None`` / ``str``：
    数量列常是数字，日期列是 ``datetime``，空单元格是 ``None``。
    统一转成字符串交给下游的表头匹配与位号拆分，避免下游到处做类型判断。
    """

    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        # 数量 3.0 应显示成 "3"，而不是 "3.0"
        return str(int(value))
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _xlsx_rows(path: Path, sheet_index: int = 0) -> tuple[list[list[str]], str | None]:
    """读 XLSX 的指定工作表，返回 (行列表, 工作表名)。

    行内单元格按列位置补齐：openpyxl 的 ``iter_rows`` 会跳过空单元格，
    但 BOM 的表头与数据必须按列对齐，因此以 ``max_column`` 为准补空串。
    """

    workbook = load_workbook(path, **_OPENPYXL_KWARGS)  # type: ignore[arg-type]
    try:
        sheets = workbook.worksheets
        if not sheets:
            raise ValueError("XLSX 中没有工作表")
        sheet = sheets[min(sheet_index, len(sheets) - 1)]
        sheet_name = sheet.title
        width = sheet.max_column or 0
        rows: list[list[str]] = []
        for row in sheet.iter_rows(values_only=True):
            cells = [_cell_text(value) for value in row]
            if len(cells) < width:
                cells.extend([""] * (width - len(cells)))
            rows.append(cells)
        return rows, sheet_name
    finally:
        workbook.close()


def _csv_rows(path: Path) -> tuple[list[list[str]], str | None]:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - 所有编码均失败
        text = raw.decode("utf-8", errors="replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    return [list(row) for row in reader], None


def parse_bom(path: Path | str, sheet_index: int = 0) -> BomParseResult:
    """解析 BOM 文件（xlsx / csv）。"""

    path = Path(path)
    result = BomParseResult(source=str(path))
    if not path.exists():
        result.diagnostics.append(f"BOM 文件不存在：{path}")
        return result

    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        rows, sheet_name = _xlsx_rows(path, sheet_index)
        result.sheet_name = sheet_name
    elif path.suffix.lower() in {".csv", ".txt"}:
        rows, _ = _csv_rows(path)
    else:
        result.diagnostics.append(f"暂不支持的 BOM 扩展名：{path.suffix}")
        return result

    header_row_index, column_map, unmapped = _find_header(rows)
    if header_row_index is None:
        result.diagnostics.append("未能在 BOM 中识别出表头行（已知关键词命中不足）")
        return result
    result.header_row = header_row_index + 1
    result.column_map = {k: v for k, v in sorted(column_map.items())}
    result.unmapped_headers = unmapped

    for offset, row in enumerate(rows[header_row_index + 1 :]):
        if not row or not any(cell.strip() for cell in row):
            continue
        raw = {k: _cell(row, idx) for k, idx in column_map.items()}
        refdes_value = raw.get("refdes", "")
        refdes, refdes_diag = _split_refdes(refdes_value)
        state, evidence = _detect_assembly(
            raw.get("remarks"),
            raw.get("change_flag"),
            raw.get("assembly"),
            mpn=raw.get("mpn"),
            description=raw.get("description"),
        )
        line = BomLine(
            index=offset + 1,
            raw={k: v for k, v in raw.items() if k != "assembly"},
            refdes=refdes,
            mpn=raw.get("mpn") or None,
            description=raw.get("description") or None,
            footprint=raw.get("footprint") or None,
            manufacturer=raw.get("manufacturer") or None,
            quantity=raw.get("quantity") or None,
            remarks=raw.get("remarks") or None,
            assembly_state=state,
            assembly_evidence=evidence,
        )
        line.diagnostics.extend(refdes_diag)
        if not refdes:
            line.diagnostics.append("该行没有可识别的位号")
        if not line.mpn:
            line.diagnostics.append("该行缺少型号（MPN）")
        result.lines.append(line)

    if not result.lines:
        result.diagnostics.append("表头识别成功，但未解析到任何数据行")
    return result


def _cell(row: list[str], idx: int) -> str:
    return row[idx].strip() if 0 <= idx < len(row) else ""


def _find_header(rows: list[list[str]]) -> tuple[int | None, dict[str, int], list[str]]:
    for row_index, row in enumerate(rows[:30]):
        mapping: dict[str, int] = {}
        unmapped: list[str] = []
        for idx, cell in enumerate(row):
            text = (cell or "").strip()
            if not text:
                continue
            target = _match_header(text)
            if target and target not in mapping:
                mapping[target] = idx
            elif text:
                unmapped.append(text)
        hits = len([k for k in mapping if k not in {"assembly"}])
        if hits >= KNOWN_HEADER_HITS and "refdes" in mapping:
            return row_index, mapping, unmapped
    return None, {}, []


def link_bom_to_design(lines: Iterable[BomLine], known_refdes: set[str]) -> dict[str, list[int]]:
    """把 BOM 行与设计中的位号互相挂接，返回 refdes → BOM 行号。"""

    index: dict[str, list[int]] = {}
    for line in lines:
        for refdes in line.refdes:
            if refdes in known_refdes:
                line.matched_refdes.append(refdes)
                index.setdefault(refdes, []).append(line.index)
            else:
                line.unmatched_refdes.append(refdes)
        if len(line.matched_refdes) != len(line.refdes):
            missing = sorted(set(line.refdes) - set(line.matched_refdes))
            line.diagnostics.append(f"位号不在网表中：{','.join(missing[:20])}")
        if line.quantity:
            try:
                declared = int(re.sub(r"[^0-9]", "", line.quantity) or 0)
            except ValueError:
                declared = -1
            if declared >= 0 and declared != len(line.refdes):
                line.diagnostics.append(
                    f"数量与位号数不一致：BOM 数量={declared}，位号数={len(line.refdes)}"
                )
    return index
