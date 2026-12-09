"""数据手册索引与按需文本检索。

本阶段只建立：

* PDF 文件清单（路径、大小、SHA-256、页数估计）。
* 文件名 / 文本关键词与 BOM、器件型号之间的**候选**关联（未验证）。
* 可复用的按需文本检索入口：默认使用 PyMuPDF；未安装时明确报出不可用，
  而不是把"提取失败"解释成"器件不存在对应引脚"。

绝不把文件名相似当作已验证的型号匹配。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable

try:  # 可选依赖
    import fitz  # type: ignore  # PyMuPDF

    PYMUPDF_AVAILABLE = True
except Exception:  # pragma: no cover - 取决于运行环境
    fitz = None  # type: ignore
    PYMUPDF_AVAILABLE = False

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9\-_/]{3,}")
_PAGE_OBJECT = re.compile(rb"/Type\s*/Page[^s]")


@dataclass
class DatasheetEntry:
    file: str
    relative_path: str
    bytes: int
    sha256: str
    page_count: int | None = None
    page_count_source: str | None = None
    filename_tokens: list[str] = field(default_factory=list)
    candidate_mpn_matches: list[dict[str, Any]] = field(default_factory=list)
    text_extractable: bool | None = None
    outline: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "relative_path": self.relative_path,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "page_count": self.page_count,
            "page_count_source": self.page_count_source,
            "filename_tokens": self.filename_tokens,
            "candidate_mpn_matches": self.candidate_mpn_matches,
            "text_extractable": self.text_extractable,
            "outline_entry_count": len(self.outline),
            "outline": self.outline[:60],
            "notes": self.notes,
        }


@dataclass
class DatasheetIndex:
    pdf_backend: str
    entries: list[DatasheetEntry] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "pdf_backend": self.pdf_backend,
            "pdf_text_available": PYMUPDF_AVAILABLE,
            "entry_count": len(self.entries),
            "entries": [e.to_json() for e in self.entries],
            "notes": self.notes,
        }


def _sha256(path: Path) -> str:
    h = sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _approx_page_count(path: Path) -> tuple[int | None, str | None]:
    try:
        data = path.read_bytes()
    except OSError:
        return None, None
    count = len(_PAGE_OBJECT.findall(data))
    if count:
        return count, "粗略统计 /Type /Page 出现次数（非权威页数）"
    return None, None


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text)]


def build_index(
    pdf_paths: Iterable[Path],
    component_tokens: dict[str, list[str]],
    data_dir: Path,
    base_dir: Path | None = None,
    with_text_probe: bool = False,
) -> DatasheetIndex:
    """建立数据手册索引。

    ``component_tokens``：器件型号/位号 → 用于匹配的 token 列表（由调用方从 Design 提供）。
    """

    index = DatasheetIndex(pdf_backend="pymupdf" if PYMUPDF_AVAILABLE else "unavailable")
    if not PYMUPDF_AVAILABLE:
        index.notes.append(
            "未安装 PyMuPDF，无法进行 PDF 文本提取；索引仅包含文件清单、哈希与候选型号关联。"
            "安装方式：python -m pip install -e '.[pdf]'"
        )

    for pdf in sorted(pdf_paths):
        try:
            relative = str(pdf.relative_to(data_dir)).replace("\\", "/")
        except ValueError:
            relative = str(pdf)
        entry = DatasheetEntry(
            file=pdf.name,
            relative_path=relative,
            bytes=pdf.stat().st_size,
            sha256=_sha256(pdf),
            filename_tokens=_tokens(pdf.stem),
        )
        if PYMUPDF_AVAILABLE:
            try:
                with fitz.open(pdf) as doc:  # type: ignore[union-attr]
                    entry.page_count = doc.page_count
                    entry.page_count_source = "PyMuPDF"
                    try:  # 目录/书签：让 Agent 能按章节定位页码，而不是盲猜关键词
                        toc = doc.get_toc(simple=True) or []
                        entry.page_count_source = f"PyMuPDF（目录 {len(toc)} 项）"
                        for level, title, page_no in toc[:200]:
                            entry.outline.append({"level": level, "title": str(title)[:120], "page": page_no})
                    except Exception as exc:  # noqa: BLE001
                        entry.notes.append(f"目录读取失败：{type(exc).__name__}: {exc}")
                    if with_text_probe and doc.page_count:
                        probe = doc.load_page(0).get_text("text")
                        entry.text_extractable = bool(probe.strip())
                        if not entry.text_extractable:
                            entry.notes.append(
                                "首页未提取到文本层，可能是扫描件或矢量图形页，需要 OCR 或人工核对。"
                            )
            except Exception as exc:  # noqa: BLE001
                entry.notes.append(f"PyMuPDF 打开失败：{type(exc).__name__}: {exc}")
        else:
            entry.page_count, entry.page_count_source = _approx_page_count(pdf)

        # 候选型号关联：只做 token 重叠，并明确标注为未验证
        for token in entry.filename_tokens:
            upper = token.upper()
            for mpn, candidate_tokens in component_tokens.items():
                if not mpn:
                    continue
                if upper in {t.upper() for t in candidate_tokens} or upper == mpn.upper():
                    entry.candidate_mpn_matches.append(
                        {
                            "mpn": mpn,
                            "matched_token": token,
                            "status": "CANDIDATE_FILENAME_TOKEN_OVERLAP_NOT_VERIFIED",
                        }
                    )
        index.entries.append(entry)

    index.notes.append("候选型号关联仅基于文件名 token 与器件型号的字符串重叠，未打开 PDF 核对。")
    return index


# --------------------------------------------------------------- 按需文本检索


_WORD_CACHE: dict[str, re.Pattern[str]] = {}


def _WORD_PATTERN(needle: str) -> re.Pattern[str]:
    """整词匹配用：边界限定为"非字母数字"，这样 `EN` 不会命中 `ConvENter`。

    用 `(?<![a-z0-9])` / `(?![a-z0-9])` 而非 `\\b`，因为 `\\b` 在 `EN_GPIO` 这类
    含下划线的引脚名上会漏配，而手册里下划线极常见（quota #40）。
    """

    pattern = _WORD_CACHE.get(needle)
    if pattern is None:
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])")
        _WORD_CACHE[needle] = pattern
    return pattern


def resolve_pdf_path(file_arg: Path, search_dirs: tuple[Path, ...] = ()) -> Path:
    """把 `--file` 解析成真实路径。

    支持直接给路径，或给裸文件名（依次在 `search_dirs` 中查找）。
    找不到时抛 FileNotFoundError——调用方必须渲染成错误，**不得**当成 0 命中（quota #38）。
    """

    if file_arg.exists():
        return file_arg
    if file_arg.parent == Path("."):  # 裸文件名才做兜底搜索
        for directory in search_dirs:
            candidate = directory / file_arg.name
            if candidate.exists():
                return candidate
    raise FileNotFoundError(f"找不到 PDF：{file_arg}")


def search_pdf(
    path: Path,
    keyword: str,
    max_hits: int = 20,
    context_chars: int = 120,
    pages: tuple[int, ...] | None = None,
    search_dirs: tuple[Path, ...] = (),
    word_boundary: bool = False,
) -> dict[str, Any]:
    """在单个 PDF 中检索关键词，返回页码 + 片段（按需调用，避免整份注入上下文）。

    "文件不存在"与"命中 0 处"必须可区分：前者写 `error`/`error_code` 并由 CLI 非零退出（quota #38）。

    `word_boundary=True` 时按整词匹配：短引脚名（`EN`/`SW`/`PG`）用子串匹配会命中
    "Conv**en**ter"、"s**w**itch" 之类的噪声，第 1 页就能耗尽 `max_hits`，
    导致真实目标页根本轮不到被检索（quota #40）。
    """

    result: dict[str, Any] = {
        "file": str(path),
        "keyword": keyword,
        "backend": "pymupdf" if PYMUPDF_AVAILABLE else "unavailable",
        "hits": [],
        "hit_count": 0,
        "truncated": False,
        "word_boundary": word_boundary,
    }
    if not PYMUPDF_AVAILABLE:
        result["error"] = (
            "未安装 PyMuPDF，无法提取 PDF 文本。请先安装：python -m pip install -e '.[pdf]'；"
            "注意：提取失败不代表器件没有对应引脚。"
        )
        result["error_code"] = "PDF_BACKEND_UNAVAILABLE"
        return result
    try:
        resolved = resolve_pdf_path(path, search_dirs)
    except FileNotFoundError as exc:
        result["error"] = str(exc)
        result["error_code"] = "PDF_NOT_FOUND"
        return result
    result["file"] = str(resolved)
    needle = keyword.lower()
    with fitz.open(resolved) as doc:  # type: ignore[union-attr]
        # 统一成 1-based 页码：不传 pages 时是 range(1, page_count+1)，
        # 否则第 1 页会被下面的 "< 1" 过滤掉（quota #39：只测多页手册掩盖了单页漏检）。
        page_numbers = pages if pages else range(1, doc.page_count + 1)
        for page_number in page_numbers:
            if page_number < 1 or page_number > doc.page_count:
                continue
            page = doc.load_page(page_number - 1)
            text = page.get_text("text")
            lowered = text.lower()
            start = 0
            while True:
                if word_boundary:
                    match = _WORD_PATTERN(needle).search(lowered, start)
                    hit = match.start() if match else -1
                else:
                    hit = lowered.find(needle, start)
                if hit < 0:
                    break
                if len(result["hits"]) >= max_hits:
                    result["truncated"] = True
                    break
                snippet = text[max(0, hit - context_chars) : hit + len(keyword) + context_chars]
                result["hits"].append(
                    {
                        "page": page_number,
                        "snippet": " ".join(snippet.split()),
                    }
                )
                start = hit + len(needle)
            if result["truncated"]:
                break
    result["hit_count"] = len(result["hits"])
    # 截断时必须报告覆盖到哪一页，避免把"只搜了前几页"读成"全文都查过"（quota #30/#40）
    if result["truncated"] and result["hits"]:
        result["truncated_at_page"] = result["hits"][-1]["page"]
    return result


def verify_citation(
    file_rel: str,
    page: int,
    detail: str,
    data_dir: Path,
    min_keyword_hits: int = 1,
) -> dict[str, Any]:
    """核验一条手册引用：该页是否真的包含 `detail` 里的关键词。

    这是把"Agent 声称引用 p121"变成"p121 上确实写着 DCDC_IN"的机器检查。
    关键词取自 detail 中长度 >= 3 的英文/数字 token；命中数不足即判 UNVERIFIED，
    **不**代表器件没有该信息（也可能 detail 是中文概述、或该页是扫描件无文本层）。
    """

    payload: dict[str, Any] = {
        "file": file_rel,
        "page": page,
        "status": "UNKNOWN",
        "keywords": [],
        "matched": [],
        "detail": detail,
    }
    if not PYMUPDF_AVAILABLE:
        payload["status"] = "BACKEND_UNAVAILABLE"
        return payload
    target = Path(data_dir) / file_rel
    if not target.exists():
        payload["status"] = "PDF_NOT_FOUND"
        return payload
    keywords = [t for t in re.findall(r"[A-Za-z0-9_]{3,}", detail)]
    # 去重保序
    seen: set[str] = set()
    keywords = [k for k in keywords if not (k.lower() in seen or seen.add(k.lower()))]
    payload["keywords"] = keywords
    with fitz.open(target) as doc:  # type: ignore[union-attr]
        if page < 1 or page > doc.page_count:
            payload["status"] = "PAGE_OUT_OF_RANGE"
            payload["page_count"] = doc.page_count
            return payload
        payload["page_count"] = doc.page_count
        text = doc.load_page(page - 1).get_text("text").lower()
    matched = [k for k in keywords if k.lower() in text]
    payload["matched"] = matched
    if not keywords:
        payload["status"] = "NO_KEYWORDS"
    elif len(matched) >= min_keyword_hits:
        payload["status"] = "VERIFIED"
    else:
        payload["status"] = "UNVERIFIED"
    payload["text_extractable"] = bool(re.sub(r"\s+", "", text))
    return payload


def load_index(path: Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 图片/图形内容提取（手册里的原理图、应用电路、引脚图通常是位图）
# ---------------------------------------------------------------------------
#
# 背景：`search_pdf` 只检索 PDF 的**文本层**。器件手册里的参考电路、应用电路、
# 引脚排列图绝大多数是位图（PNG/JPEG 内嵌对象），文本层里只有图注文字，
# 拿不到图中任何元件位号与取值。只做文本检索会得出"手册没给参考电路"的错误结论，
# 进而漏掉厂商规定的具体元件值（实测：CH343 手册 p10 参考图里 C9=1uF 是
# VIO 退耦电容的唯一具体规定值，正文只说"需要外接退耦电容"不给值）。
#
# 因此必须提供独立的图形内容发现与导出入口，并在 Skill 里强制要求执行。

_FIGURE_MIN_PIXELS = 48  # 小于此边长的内嵌图多为项目符号/图标，不是原理图

# ---------------------------------------------------------------- 相关性打分
#
# 背景（用户 P2 缺陷）：只按"有内嵌位图 / 矢量绘图 >= 20"判定 `pages_with_graphics`，
# 会把**每一页**都标成含图——厂商 logo 是每页页眉都有的小位图：
#   * SCT2434CQ 手册 21 页，每页都有 175x76 的 logo → 21/21 页被判含图；
#   * YT8522E 手册 78 页，每页都有 125x177 的 logo → 78/78 页被判含图。
# Agent 按"含图页"逐页导出查看，上下文立刻被灌满，而真正有参考电路/框图/封装图的
# 只有寥寥几页。因此必须给出**可解释、可测**的页级相关性排序。
#
# 打分只依赖三项可确定性复算的输入（全部写进输出，便于复核）：
#   1. 页面文本关键词（图注 + 章节标题，中英文）——权重最高；
#   2. 图片像素尺寸（logo/图标级小图被过滤，不参与判定）；
#   3. 图片数量与页面文本长度（修正项）。
# 分数只代表"值得先看"的程度，**不是**"该页一定有参考电路"的内容判定。

# logo/图标级小图：两条边都小于该值，或像素面积小于 _LOGO_MAX_AREA。
# 175x76=13300px²、125x177=22125px² 都落在阈值内；真实参考电路图最小实测为
# 320x240=76800px²（SCT2434CQ p18）、386x186（历史 CH343 案例）——留足余量。
_LOGO_MAX_SIDE = 260
_LOGO_MAX_AREA = 40_000

# 关键词分组：每组有独立权重上限，组内取最高命中项（避免同一页堆叠同义词刷分）。
# 每项是 (正则, 说明, 分值)。英文用大小写不敏感整词边界，中文直接子串匹配。
_KEYWORD_GROUPS: tuple[tuple[str, float, tuple[tuple[str, str, float], ...]], ...] = (
    (
        "reference_circuit",
        0.50,
        (
            (r"application\s+(?:diagram|circuit|information|note)s?", "Application Diagram/Circuit", 0.50),
            (r"typical\s+application", "Typical Application", 0.50),
            (r"reference\s+(?:circuit|design|schematic)", "Reference Circuit/Design", 0.50),
            (r"design\s+example", "Design Example", 0.45),
            (r"schematic", "Schematic", 0.45),
            (r"connection\s+diagram", "Connection Diagram", 0.45),
            (r"(?:参考|典型|应用)(?:电路|原理图|设计|方案)", "参考/典型应用电路", 0.50),
            (r"应用(?:电路|原理图|方案|图)", "应用电路", 0.45),
        ),
    ),
    (
        "block_diagram",
        0.45,
        (
            (r"(?:functional\s+|internal\s+)?block\s+diagram", "Block Diagram", 0.45),
            (r"(?:功能)?框图", "框图", 0.45),
        ),
    ),
    (
        "pinout",
        0.40,
        (
            (r"pin\s+(?:configuration|assignment|map|out)", "Pin Configuration/Map", 0.40),
            (r"pinout", "Pinout", 0.40),
            (r"(?:引脚|管脚)(?:配置|定义|排列|分布|图)", "引脚/管脚图", 0.40),
        ),
    ),
    (
        "package_mechanical",
        0.35,
        (
            (r"(?:package|mechanical)\s+(?:information|outline|drawing|dimensions?)", "Package/Mechanical", 0.35),
            (r"land\s+pattern", "Land Pattern", 0.35),
            (r"footprint", "Footprint", 0.30),
            (r"(?:封装|机械|外形)(?:信息|图|尺寸|尺寸图)", "封装/机械图", 0.35),
        ),
    ),
    (
        "layout",
        0.30,
        (
            (r"layout\s+(?:guideline|guide|example|recommendation)s?", "Layout Guideline", 0.30),
            (r"(?:pcb\s+)?layout", "Layout", 0.25),
            (r"布线|布局", "布线/布局", 0.30),
        ),
    ),
    (
        "timing",
        0.25,
        (
            (r"timing\s+(?:diagram|characteristic|requirement|specification)s?", "Timing", 0.25),
            (r"(?:transmission|reception|cycle)\s+timing", "Cycle Timing", 0.25),
            (r"时序(?:图|要求|特性)?", "时序", 0.25),
        ),
    ),
    (
        "figure_caption",
        0.20,
        (
            (r"(?<![a-z])fig(?:ure)?\.?\s*\d", "Figure N 图注", 0.20),
            (r"图\s*\d", "图 N 图注", 0.20),
        ),
    ),
)
_KEYWORD_GROUP_WEIGHT = {name: weight for name, weight, _ in _KEYWORD_GROUPS}

# 章节标题级命中：关键词独占一行（允许 "3.1." 之类编号前缀与全大写）。
# 标题行 = 可选章节编号 + 关键词 + 可选冒号，且**整行**就是它。
# 直接复用各组的关键词正则（它们是完整可用的正则，不能再 re.escape 一遍——
# 那样 `\s` 会变成字面量 `\\s`，"Typical Application" 就匹配不上，实测踩到）。
_heading_line_re = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?\s*)?(?:"
    + "|".join(f"(?:{p})" for _g, _w, items in _KEYWORD_GROUPS for p, _l, _s in items)
    + r")\s*[:：]?$",
    re.IGNORECASE,
)

# 分数含义（写进输出，供 Agent 与人工复核）：
#   >= 0.50 high  → 参考电路/应用图/框图类，**必须**先看
#   >= 0.30 medium → 引脚/封装/布线/时序类，按需查看
#   <  0.30 low   → 只有 logo/小图或仅正文提到 Figure，默认跳过
_PRIORITY_HIGH = 0.50
_PRIORITY_MEDIUM = 0.30
DEFAULT_MIN_RELEVANCE = 0.50

_SCORE_CAP = 1.0
_SIZE_BONUS_MAX = 0.30
_COUNT_BONUS_MAX = 0.10
_TEXT_BONUS_MAX = 0.05
_TEXT_BONUS_MIN_CHARS = 800
_LOGO_PENALTY = 0.60  # 整页只有 logo/图标级小图：明确压低，避免靠正文关键词混进 medium

# 目录页/图目录页（TOC）是最大的误判源：它们逐行列出 "Figure 2. Connection diagram of MII ... 12"，
# 一页就能命中几乎所有关键词，但**页面上并没有任何图**。实测 YT8522E p3/p4/p9 就这样被判 high。
# 判定依据必须是结构性的（点线引导符占比 + 目录标题），不能靠"文本里出现 Figure"。
_TOC_TITLE = re.compile(
    r"(?im)^\s*(?:list\s+of\s+(?:figures|tables)|table\s+of\s+contents|contents)\s*$"
)
_DOT_LEADER = re.compile(r"\.{4,}\s*\d+\s*$", re.MULTILINE)
_TOC_DOT_LEADER_MIN = 5  # 至少 5 行"……页码"才判为目录页
_TOC_PENALTY = 0.35
_HEADING_WITHOUT_GRAPHICS_PENALTY = 0.5  # 有图名标题但页上没有任何图形
_VECTOR_LARGE_AREA_RATIO = 0.15  # 矢量绘图并集覆盖 >= 15% 页面才算"成图规模"
_VECTOR_MIN_SHAPE_SIDE = 4.0  # 短边小于 4pt 的矢量对象按细线处理，不计入覆盖

# 正文里"顺带提到"关键词的典型句式：句子中间出现，不是标题。
# 实测 SCT2434CQ p13 正文只有 "The typical application ..."、YT8522E p3 修订记录里
# 只有 "Add block diagram and modify pin map"，按子串命中会把纯文字页误判 high。
_PROSE_MENTION = re.compile(
    r"(?im)^.*\b(?:the|a|an|see|refer(?:\s+to)?|add(?:ed)?|modify(?:ied)?|update(?:d)?|"
    r"shown\s+in|as\s+shown|per|in)\b[^.\n]{0,60}$"
)
_PROSE_WORD_RATIO_MIN = 0.6  # 标题行里"实词占比"低（<60%）视为散文句
_PROSE_MENTION_SCALE = 0.5  # 只在正文句子里提到关键词时的打折系数


def _toc_page_signal(text: str) -> dict[str, Any]:
    """判断该页是否目录/图目录页（只有条目文字，没有正文图）。"""

    dot_lines = len(_DOT_LEADER.findall(text))
    has_title = bool(_TOC_TITLE.search(text))
    is_toc = dot_lines >= _TOC_DOT_LEADER_MIN or (has_title and dot_lines >= 2)
    return {"is_toc_page": is_toc, "dot_leader_lines": dot_lines}


def _heading_lines(text: str) -> list[str]:
    """抽出"可能算标题"的行：短行、无句末标点、不像散文句。"""

    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or len(stripped) > 80:
            continue
        if stripped.endswith((".", ";", ",")):
            continue
        if _PROSE_MENTION.match(stripped):
            continue
        lines.append(stripped)
    return lines


def _keyword_hits(text: str) -> tuple[float, list[dict[str, Any]]]:
    """返回 (关键词得分, 命中明细)。组内取最高分项，组间相加。

    每个命中项额外标注 `in_heading`：关键词是否出现在"独占一行"的标题里。
    只在正文句子里顺带提到的（"The typical application ..."、"Add block diagram"）
    按 `_PROSE_MENTION_SCALE` 打折——否则一句正文就能让纯文字页进 high。
    """

    lowered = text.lower()
    heading_text = "\n".join(_heading_lines(text)).lower()
    total = 0.0
    hits: list[dict[str, Any]] = []
    for group, _weight, items in _KEYWORD_GROUPS:
        best: tuple[str, str, float, bool] | None = None
        for pattern, label, score in items:
            if not re.search(pattern, lowered):
                continue
            in_heading = bool(re.search(pattern, heading_text))
            effective = score if in_heading else round(score * _PROSE_MENTION_SCALE, 4)
            if best is None or effective > best[2]:
                best = (pattern, label, effective, in_heading)
        if best is not None:
            total += best[2]
            hits.append(
                {"group": group, "label": best[1], "score": best[2], "in_heading": best[3]}
            )
    return total, hits


def _has_section_heading(text: str) -> bool:
    """该页是否有"章节标题级"的设计图标题（而不是正文里顺带提到）。

    区分依据：真实图版页的标题是**独占一行**的（"APPLICATION INFORMATION"、
    "3.1. Application Diagram"、"FUNCTIONAL BLOCK DIAGRAM"）；正文顺带提到
    "typical application" 时它嵌在句子中间。实测 SCT2434CQ p13 正文只有
    "The typical application ... " 一句，若按子串命中会误判 high。
    """

    return any(_heading_line_re.search(line) for line in _heading_lines(text))


def is_logo_like_image(width: int, height: int) -> bool:
    """该内嵌图是否属 logo/图标级（不参与相关性判定，但仍保留在输出里）。

    两条边都小于 `_LOGO_MAX_SIDE`，或像素面积小于 `_LOGO_MAX_AREA`。
    实测：SCT2434CQ 页眉 logo 175x76=13300px²、YT8522E 页眉 logo 125x177=22125px²；
    真实参考电路最小 320x240=76800px²（SCT2434CQ p18）。阈值留足余量。
    """

    return (width < _LOGO_MAX_SIDE and height < _LOGO_MAX_SIDE) or (width * height) < _LOGO_MAX_AREA


def _is_logo_like(width: int, height: int) -> bool:  # 兼容内部旧名
    return is_logo_like_image(width, height)


def _vector_coverage(drawing_rects: list[tuple[float, float, float, float]], page_w: float, page_h: float) -> float:
    """矢量绘图的**并集**覆盖面积占页面比例（栅格近似，200x260 网格）。

    为什么不用"最大单条绘图"：矢量画的参考电路由几十条短线/小矩形组成，
    最大单条只占页面 2.3%（SCT2434CQ p12 实测），按单条判定会漏掉真正的参考电路。
    为什么不用"绘图条数"：页眉横线、下划线、项目符号都是矢量路径
    （SCT2434CQ p1 有 94 条却没有任何图）。
    """

    if page_w <= 0 or page_h <= 0 or not drawing_rects:
        return 0.0
    grid_w, grid_h = 200, 260
    grid = bytearray(grid_w * grid_h)
    for x0, y0, x1, y1 in drawing_rects:
        if (x1 - x0) < _VECTOR_MIN_SHAPE_SIDE or (y1 - y0) < _VECTOR_MIN_SHAPE_SIDE:
            continue  # 细线/点：不构成"图"
        cx0 = max(0, min(grid_w - 1, int(x0 / page_w * grid_w)))
        cx1 = max(0, min(grid_w - 1, int(x1 / page_w * grid_w)))
        cy0 = max(0, min(grid_h - 1, int(y0 / page_h * grid_h)))
        cy1 = max(0, min(grid_h - 1, int(y1 / page_h * grid_h)))
        for cy in range(cy0, cy1 + 1):
            base = cy * grid_w
            for cx in range(cx0, cx1 + 1):
                grid[base + cx] = 1
    return sum(grid) / (grid_w * grid_h)


def _has_large_vector_graphic(drawing_rects: list[tuple[float, float, float, float]], page_w: float, page_h: float) -> bool:
    """页上是否有"成图规模"的矢量绘图（矢量画的原理图/框图/波形图）。

    阈值由实测标定：真实矢量图页并集覆盖 0.17~0.48（SCT2434CQ p6/p7/p19、
    YT8522E p16/p17），封面与正文页 0.00~0.12（SCT2434CQ p1/p2/p12）。
    """

    return _vector_coverage(drawing_rects, page_w, page_h) >= _VECTOR_LARGE_AREA_RATIO


def score_page_relevance(
    text: str,
    images: list[dict[str, Any]],
    drawings: int = 0,
    has_large_vector_graphic: bool = False,
) -> dict[str, Any]:
    """给单页算相关性（0~1）与优先级。纯函数，便于单元测试与复算。

    `images` 是 `list_pdf_figures` 已按 `min_pixels` 过滤后的图片列表；本函数再按
    logo/图标阈值把"小图"排除出判定（但**不**从输出里删掉它们）。

    `has_large_vector_graphic` 由调用方按页面几何算出（见 `_has_large_vector_graphic`）：
    矢量画的框图/原理图没有内嵌位图，只能靠这个信号识别。
    """

    content_images = [img for img in images if not _is_logo_like(int(img.get("width") or 0), int(img.get("height") or 0))]
    filtered_images = [img for img in images if _is_logo_like(int(img.get("width") or 0), int(img.get("height") or 0))]

    keyword_score, keyword_hits = _keyword_hits(text)
    text_chars = len(re.sub(r"\s+", "", text))
    toc = _toc_page_signal(text)
    has_heading = _has_section_heading(text)

    # 章节标题级命中：关键词独占一行，说明该页确实以"应用图/框图/引脚图"为主题。
    # 正文顺带提到的（如 "The typical application ..."）只拿基础分。
    heading_bonus = 0.10 if (has_heading and keyword_hits) else 0.0
    # 尺寸加分：取该页最大内容图的像素面积，>= 300k px²（约 600x500）给满 0.30。
    # 实测：YT8522E p11 框图 2048x1206=2.47M px²；SCT2434CQ p17 波形图 800x480=384k px²。
    max_area = max((int(i.get("width") or 0) * int(i.get("height") or 0) for i in content_images), default=0)
    size_bonus = round(_SIZE_BONUS_MAX * min(1.0, max_area / 300_000), 4) if max_area else 0.0

    # 数量加分：内容图 2 张以上说明该页是"图版页"（多子图拼排），最多 0.10。
    count_bonus = round(_COUNT_BONUS_MAX * min(1.0, len(content_images) / 4), 4) if content_images else 0.0

    # 文本长度加分：图注信息丰富的页更可能是图文混排的设计页，最多 0.05。
    text_bonus = round(_TEXT_BONUS_MAX * min(1.0, text_chars / _TEXT_BONUS_MIN_CHARS), 4)

    score = keyword_score + heading_bonus + size_bonus + count_bonus + text_bonus

    # 该页是否真的有"图"。三个证据，任一成立即算：
    #   1. 有内容级内嵌位图（非 logo 尺寸）；
    #   2. 有"成图规模"的矢量绘图（并集覆盖 >= 15%，见 _has_large_vector_graphic）；
    #   3. 有**标题级**图注（"Figure 11. ..."独占一行）+ 页上有可观的矢量绘图。
    # 第 3 条是必需的：矢量画的参考电路由几十条细线组成，并集覆盖只有 2.9%
    # （SCT2434CQ p12 实测），单靠面积阈值会把它当成"只有 logo 的正文页"。
    # 注意 `drawings >= 20` 不能单独当证据：页眉横线/下划线/项目符号都是矢量路径
    # （实测 SCT2434CQ p1 有 94 条绘图，却一个图也没有）。
    caption_heading = any(h["group"] == "figure_caption" and h["in_heading"] for h in keyword_hits)
    has_figure = bool(content_images) or has_large_vector_graphic or (caption_heading and drawings >= 20)

    # 只有 logo/图标级小图、也没有成图规模的矢量绘图：压低。
    # 关键：这里**只压关键词分**，不压尺寸/数量/文本加分（那三项本身要求有内容图）。
    # 实测 SCT2434CQ p12 的参考电路是几十条细线画的矢量图，并集覆盖只有 2.9%，
    # 低于矢量阈值；但该页有 "APPLICATION INFORMATION" + "Figure 11. Design Example"
    # 的标题级证据，必须保持 high——所以惩罚不能吃掉关键词分。
    only_small_graphics = not has_figure
    if only_small_graphics and keyword_score > 0:
        keyword_score *= _LOGO_PENALTY
        score = keyword_score + heading_bonus + size_bonus + count_bonus + text_bonus
    # 目录页：逐行列出图名但没有图本身，必须压低，否则一页目录就能刷满关键词得分
    if toc["is_toc_page"]:
        score *= _TOC_PENALTY
    # 封面/正文页只有"标题"却没有任何图形：标题说明不了有图可看。
    # 实测 SCT2434CQ p1 封面上有 "TYPICAL APPLICATION" 小标题（属于特性罗列），
    # 但该页只有 logo 级小图，按标题命中会误判 high。
    if has_heading and not has_figure:
        score *= _HEADING_WITHOUT_GRAPHICS_PENALTY
    score = round(min(_SCORE_CAP, max(0.0, score)), 4)

    if score >= _PRIORITY_HIGH:
        priority = "high"
        action = "view_now"
    elif score >= _PRIORITY_MEDIUM:
        priority = "medium"
        action = "view_if_needed"
    else:
        priority = "low"
        action = "skip"

    reasons: list[str] = []
    if keyword_hits:
        reasons.append("关键词:" + "/".join(h["label"] for h in keyword_hits))
    if has_heading:
        reasons.append("章节标题级命中")
    if toc["is_toc_page"]:
        reasons.append(f"目录页（点线引导 {toc['dot_leader_lines']} 行，无图本身）")
    if content_images:
        biggest = max(content_images, key=lambda i: int(i.get("width") or 0) * int(i.get("height") or 0))
        reasons.append(f"内容图 {len(content_images)} 张，最大 {biggest.get('width')}x{biggest.get('height')}")
    if has_large_vector_graphic:
        reasons.append("成图规模的矢量绘图（无内嵌位图，需 pdf-render-page 渲染后查看）")
    if filtered_images:
        reasons.append(f"logo/图标级小图 {len(filtered_images)} 张（不参与判定）")
    if only_small_graphics:
        reasons.append("无内容级图片，仅 logo/小图或矢量表格线")
    if not reasons:
        reasons.append("无图形内容")

    return {
        "relevance": score,
        "priority": priority,
        "recommended_action": action,
        "relevance_reasons": reasons,
        "keyword_hits": keyword_hits,
        "score_breakdown": {
            "keyword": round(keyword_score, 4),
            "heading_bonus": heading_bonus,
            "size": size_bonus,
            "count": count_bonus,
            "text": text_bonus,
            "logo_only_penalty_applied": bool(only_small_graphics and keyword_score > 0),
            "toc_penalty_applied": toc["is_toc_page"],
            "heading_without_graphics_penalty_applied": bool(has_heading and not has_figure),
        },
        "is_toc_page": toc["is_toc_page"],
        "has_figure": has_figure,
        "content_image_count": len(content_images),
        "filtered_small_image_count": len(filtered_images),
        "text_chars": text_chars,
    }


def _summarize_figures(pages: list[dict[str, Any]], min_relevance: float) -> dict[str, Any]:
    """顶层汇总：各优先级页数、被过滤的小图数、必看页清单。"""

    counts = {"high": 0, "medium": 0, "low": 0}
    for entry in pages:
        counts[entry["priority"]] += 1
    must_view = [e["page"] for e in pages if e["relevance"] >= min_relevance]
    return {
        "page_count": len(pages),
        "priority_counts": counts,
        "must_view_page_count": len(must_view),
        "must_view_pages": must_view,
        "pages_with_any_graphics": len([e for e in pages if e["images"] or e["has_vector_graphics"]]),
        "pages_with_content_images": len([e for e in pages if e["content_image_count"] > 0]),
        "image_count": sum(len(e["images"]) for e in pages),
        "content_image_count": sum(e["content_image_count"] for e in pages),
        "filtered_small_images": sum(e["filtered_small_image_count"] for e in pages),
        "min_relevance": min_relevance,
        "scoring": {
            "high_threshold": _PRIORITY_HIGH,
            "medium_threshold": _PRIORITY_MEDIUM,
            "logo_max_side": _LOGO_MAX_SIDE,
            "logo_max_area": _LOGO_MAX_AREA,
            "note": (
                "relevance 只表示'值得先看'的程度，不是内容判定；"
                "被过滤的 logo/图标级小图仍保留在 pages[].images[] 中，只是不参与优先级。"
            ),
        },
    }


def list_pdf_figures(
    path: Path,
    pages: tuple[int, ...] | None = None,
    search_dirs: tuple[Path, ...] = (),
    min_pixels: int = _FIGURE_MIN_PIXELS,
    min_relevance: float = DEFAULT_MIN_RELEVANCE,
) -> dict[str, Any]:
    """列出 PDF 每页的图形内容：内嵌位图 + 矢量绘图数量 + 相关性排序。

    返回每页的 `images[]`（xref / 像素尺寸 / 格式 / 字节数 / 是否疑似原理图）
    与 `drawings`（矢量路径条数）。矢量绘制的图（部分手册的原理图是矢量画的）
    文本层同样拿不到图中文字，必须靠 `render_pdf_page` 渲染后查看。

    每页**新增** `relevance`（0~1）/ `priority`（high/medium/low）/
    `recommended_action`（view_now/view_if_needed/skip）/ `relevance_reasons` 等字段；
    顶层**新增** `summary`。已有字段一律不改名不删除（向后兼容）。

    "没有图片"与"后端不可用"必须可区分，后者以 `error_code` 返回。
    """

    result: dict[str, Any] = {
        "file": str(path),
        "backend": "pymupdf" if PYMUPDF_AVAILABLE else "unavailable",
        "page_count": None,
        "pages": [],
        "image_count": 0,
        "pages_with_graphics": [],
        "min_relevance": min_relevance,
        "summary": None,
        "error": None,
        "error_code": None,
    }
    if not PYMUPDF_AVAILABLE:
        result["error"] = (
            "未安装 PyMuPDF，无法检查 PDF 图形内容。请先安装：python -m pip install -e '.[pdf]'；"
            "注意：无法检查图形不代表手册里没有参考电路。"
        )
        result["error_code"] = "PDF_BACKEND_UNAVAILABLE"
        return result
    try:
        resolved = resolve_pdf_path(path, search_dirs)
    except FileNotFoundError as exc:
        result["error"] = str(exc)
        result["error_code"] = "PDF_NOT_FOUND"
        return result
    result["file"] = str(resolved)

    with fitz.open(resolved) as doc:  # type: ignore[union-attr]
        result["page_count"] = doc.page_count
        page_numbers = pages if pages else range(1, doc.page_count + 1)
        for page_number in page_numbers:
            if page_number < 1 or page_number > doc.page_count:
                continue
            page = doc.load_page(page_number - 1)
            images = []
            for info in page.get_images(full=True):
                xref = info[0]
                try:
                    meta = doc.extract_image(xref)
                except Exception:  # pragma: no cover - 损坏的内嵌对象
                    continue
                width = int(meta.get("width") or 0)
                height = int(meta.get("height") or 0)
                if width < min_pixels or height < min_pixels:
                    continue
                images.append(
                    {
                        "xref": xref,
                        "width": width,
                        "height": height,
                        "ext": meta.get("ext"),
                        "bytes": len(meta.get("image") or b""),
                        # 原理图类图片通常横向、有一定面积；图标/项目符号被 min_pixels 过滤
                        "likely_schematic": width >= 160 and height >= 80,
                    }
                )
            try:
                drawing_items = page.get_drawings()
                drawings = len(drawing_items)
                drawing_rects = [
                    (d["rect"].x0, d["rect"].y0, d["rect"].x1, d["rect"].y1) for d in drawing_items
                ]
            except Exception:  # pragma: no cover
                drawings = 0
                drawing_rects = []
            page_box = page.rect
            large_vector = _has_large_vector_graphic(
                drawing_rects, float(page_box.width), float(page_box.height)
            )
            try:
                page_text = page.get_text("text")
            except Exception:  # pragma: no cover - 损坏页
                page_text = ""
            entry = {
                "page": page_number,
                "images": images,
                "image_count": len(images),
                "drawings": drawings,
                # 矢量绘图多说明该页可能是矢量画的原理图/框图，文本层同样读不到图中标注
                "has_vector_graphics": drawings >= 20,
            }
            # 相关性字段：只新增，不改动上面任何已有字段
            entry.update(score_page_relevance(page_text, images, drawings, large_vector))
            entry["text_excerpt"] = " ".join(page_text.split())[:160]
            result["pages"].append(entry)
            result["image_count"] += len(images)
            if images or entry["has_vector_graphics"]:
                result["pages_with_graphics"].append(page_number)
    result["summary"] = _summarize_figures(result["pages"], min_relevance)
    return result


def extract_pdf_figure(
    path: Path,
    xref: int,
    out_dir: Path,
    search_dirs: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """导出单个内嵌图片对象到磁盘，返回实际写出的路径与哈希。

    导出的是**原始内嵌字节**（不重新编码），保证与 PDF 内的图一致。
    """

    result: dict[str, Any] = {
        "file": str(path),
        "xref": xref,
        "out": None,
        "sha256": None,
        "bytes": 0,
        "error": None,
        "error_code": None,
    }
    if not PYMUPDF_AVAILABLE:
        result["error"] = "未安装 PyMuPDF，无法导出 PDF 图片。"
        result["error_code"] = "PDF_BACKEND_UNAVAILABLE"
        return result
    try:
        resolved = resolve_pdf_path(path, search_dirs)
    except FileNotFoundError as exc:
        result["error"] = str(exc)
        result["error_code"] = "PDF_NOT_FOUND"
        return result
    with fitz.open(resolved) as doc:  # type: ignore[union-attr]
        try:
            meta = doc.extract_image(xref)
        except Exception as exc:
            result["error"] = f"无法提取 xref={xref}：{exc}"
            result["error_code"] = "IMAGE_XREF_INVALID"
            return result
        data = meta.get("image") or b""
        if not data:
            result["error"] = f"xref={xref} 的图片数据为空"
            result["error_code"] = "IMAGE_EMPTY"
            return result
        ext = meta.get("ext") or "bin"
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"xref{xref}.{ext}"
        out_path.write_bytes(data)
        result["out"] = str(out_path)
        result["sha256"] = sha256(data).hexdigest()
        result["bytes"] = len(data)
        result["width"] = meta.get("width")
        result["height"] = meta.get("height")
    return result


def render_pdf_page(
    path: Path,
    page: int,
    out_dir: Path,
    zoom: float = 4.0,
    search_dirs: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """把整页渲染成 PNG，用于查看矢量绘制的原理图或放大低分辨率位图。

    低分辨率位图（如 386x186 的参考电路）直接看会读错元件值，
    必须按 `zoom` 放大后再看；`zoom=4` 表示 4 倍。
    """

    result: dict[str, Any] = {
        "file": str(path),
        "page": page,
        "out": None,
        "zoom": zoom,
        "width": None,
        "height": None,
        "error": None,
        "error_code": None,
    }
    if not PYMUPDF_AVAILABLE:
        result["error"] = "未安装 PyMuPDF，无法渲染 PDF 页面。"
        result["error_code"] = "PDF_BACKEND_UNAVAILABLE"
        return result
    try:
        resolved = resolve_pdf_path(path, search_dirs)
    except FileNotFoundError as exc:
        result["error"] = str(exc)
        result["error_code"] = "PDF_NOT_FOUND"
        return result
    with fitz.open(resolved) as doc:  # type: ignore[union-attr]
        if page < 1 or page > doc.page_count:
            result["error"] = f"页码 {page} 超出范围（共 {doc.page_count} 页）"
            result["error_code"] = "PAGE_OUT_OF_RANGE"
            return result
        pix = doc.load_page(page - 1).get_pixmap(matrix=fitz.Matrix(zoom, zoom))  # type: ignore[union-attr]
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"page{page:03d}_x{zoom:g}.png"
        pix.save(str(out_path))
        result["out"] = str(out_path)
        result["width"] = pix.width
        result["height"] = pix.height
    return result
