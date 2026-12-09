"""工程数据发现与装载。

在真实工程目录中递归定位 PST DAT 三件套、Capture XML、BOM 与数据手册。
发现规则是**确定性且保守**的：

* 三件套必须位于同一个目录；若在多个目录各找到一套，直接报错要求显式指定，
  不把不同版本的设计混在一起。
* XML / BOM 若存在多个候选，选取体积最大的一个并记录告警。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PST_NETLIST = "pstxnet.dat"
PST_PARTS = "pstxprt.dat"
PST_CHIP = "pstchip.dat"

PST_KINDS = {PST_NETLIST: "netlist", PST_PARTS: "parts", PST_CHIP: "library"}
SHEET_EXTENSIONS = {".pdf"}
BOM_EXTENSIONS = {".xlsx", ".xlsm", ".csv"}


@dataclass
class DataFiles:
    data_dir: Path
    netlist_dir: Path | None = None
    netlist: Path | None = None
    parts: Path | None = None
    chip: Path | None = None
    xml: Path | None = None
    bom: Path | None = None
    schematics: list[Path] = field(default_factory=list)
    datasheets: list[Path] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    @property
    def dat_triplet_complete(self) -> bool:
        return all([self.netlist, self.parts])

    def to_json(self) -> dict[str, Any]:
        return {
            "data_dir": str(self.data_dir),
            "netlist_dir": str(self.netlist_dir) if self.netlist_dir else None,
            "pstxnet": str(self.netlist) if self.netlist else None,
            "pstxprt": str(self.parts) if self.parts else None,
            "pstchip": str(self.chip) if self.chip else None,
            "xml": str(self.xml) if self.xml else None,
            "bom": str(self.bom) if self.bom else None,
            "schematics": [str(p) for p in self.schematics],
            "datasheets": [str(p) for p in self.datasheets],
            "diagnostics": self.diagnostics,
        }


def _find_all(root: Path, name: str) -> list[Path]:
    """按文件名查找，**大小写不敏感**（跨平台差异）。

    Windows/macOS 文件系统不区分大小写，`rglob("pstxnet.dat")` 能匹配 `PSTXNET.DAT`；
    Linux 区分大小写，同一条通配符会**静默找不到**。OrCAD 在 Windows 上导出的 PST
    文件名大小写不一（`PSTXNET.DAT` / `pstxnet.dat` 都可能出现），因此统一按
    `name.lower()` 比较，而不是依赖文件系统语义（quota #42）。
    """

    target = name.lower()
    return sorted(p for p in root.rglob("*") if p.is_file() and p.name.lower() == target)


def _find_by_suffix(root: Path, suffixes: set[str]) -> list[Path]:
    """按扩展名查找，**大小写不敏感**。

    不能写 `rglob("*.xml")`：Windows 会把 `FOO.XML` 匹配进来，Linux 不会，
    于是同一份工程在 Windows 能解析、在 Linux 上静默缺失 XML/BOM/PDF（quota #42）。
    """

    lowered = {s.lower() for s in suffixes}
    skip_dirs = {"outputs", "评审结果", ".git", "__pycache__", "images"}
    return sorted(
        p for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in lowered
        and not (skip_dirs & {part.lower() for part in p.relative_to(root).parts[:-1]})
    )


def _pick_in_dir(directory: Path, name: str) -> Path:
    """在指定目录里按**大小写不敏感**匹配文件名；找不到时退回按字面名拼出的路径。

    退回字面路径是为了让后续 `exists()` 检查产生既有的诊断信息，而不是在这里静默返回 None。
    """

    target = name.lower()
    for candidate in sorted(directory.iterdir() if directory.is_dir() else []):
        if candidate.is_file() and candidate.name.lower() == target:
            return candidate
    return directory / name


def discover(
    data_dir: Path | str,
    netlist_dir: Path | str | None = None,
    xml: Path | str | None = None,
    bom: Path | str | None = None,
) -> DataFiles:
    data_dir = Path(data_dir).resolve()
    files = DataFiles(data_dir=data_dir)
    if not data_dir.exists():
        files.diagnostics.append(f"数据目录不存在：{data_dir}")
        return files

    if netlist_dir is not None:
        candidate_dirs = [Path(netlist_dir).resolve()]
    else:
        candidate_dirs = sorted({p.parent for p in _find_all(data_dir, PST_NETLIST)})

    if len(candidate_dirs) > 1:
        files.diagnostics.append(
            "发现多套 PST 网表目录，拒绝自动选择，请用 --netlist-dir 指定其一："
            + "、".join(str(d) for d in candidate_dirs)
        )
        return files
    if not candidate_dirs:
        files.diagnostics.append(f"在 {data_dir} 下未找到 {PST_NETLIST}")
        return files

    netlist_dir_path = candidate_dirs[0]
    files.netlist_dir = netlist_dir_path
    # 用 _pick_in_dir 而不是 `directory / NAME`：Windows 导出的文件常为大写（quota #42）
    files.netlist = _pick_in_dir(netlist_dir_path, PST_NETLIST)
    files.parts = _pick_in_dir(netlist_dir_path, PST_PARTS)
    files.chip = _pick_in_dir(netlist_dir_path, PST_CHIP)
    if not files.parts.exists():
        files.diagnostics.append(f"缺少 {PST_PARTS}：{files.parts}")
        files.parts = None
    if not files.chip.exists():
        files.diagnostics.append(f"缺少 {PST_CHIP}（可选，但会降低引脚名与属性的证据强度）")
        files.chip = None

    if xml is not None:
        files.xml = Path(xml).resolve()
        if not files.xml.exists():
            files.diagnostics.append(f"指定的 XML 不存在：{files.xml}")
            files.xml = None
    else:
        candidates = [p for p in _find_by_suffix(data_dir, {".xml"}) if p.parent != netlist_dir_path]
        if len(candidates) > 1:
            files.diagnostics.append(
                f"发现 {len(candidates)} 个 XML，选用体积最大者；如需指定请用 --xml"
            )
        if candidates:
            files.xml = max(candidates, key=lambda p: p.stat().st_size)

    if bom is not None:
        files.bom = Path(bom).resolve()
        if not files.bom.exists():
            files.diagnostics.append(f"指定的 BOM 不存在：{files.bom}")
            files.bom = None
    else:
        candidates = _find_by_suffix(data_dir, set(BOM_EXTENSIONS))
        bom_named = [
            p
            for p in candidates
            if any(token in p.stem.lower() for token in ("bom", "物料", "焊接", "装焊", "清单"))
        ]
        pool = bom_named or candidates
        if len(candidates) > 1:
            note = "选用文件名命中 BOM 且体积最大者" if bom_named else "选用体积最大者"
            files.diagnostics.append(
                f"发现 {len(candidates)} 个 BOM 候选，{note}；如需指定请用 --bom"
            )
        if pool:
            files.bom = max(pool, key=lambda p: p.stat().st_size)

    pdfs = _find_by_suffix(data_dir, {".pdf"})
    for pdf in pdfs:
        parts = {part.lower() for part in pdf.parts}
        ds_tokens = ("datasheet", "datasheets", "手册", "规格书", "参考资料", "数据手册", "应用笔记")
        if any(tok in str(pdf).lower() for tok in ds_tokens):
            files.datasheets.append(pdf)
        else:
            files.schematics.append(pdf)
    return files


def peek_design_id(parts_path: Path | None) -> str | None:
    """廉价读取 `ROOT_DRAWING`（只读前若干行），用于在**完整解析前**确定设计 ID。

    缓存判定必须先知道 design_id（`design.md` §4.4），而完整解析要 440 ms。
    这里只扫描 `pstxprt.dat` 的 DIRECTIVES 段，成本约 0.1 ms。
    """

    if parts_path is None:
        return None
    try:
        with parts_path.open("r", encoding="utf-8", errors="replace") as stream:
            for number, line in enumerate(stream):
                if number > 60:
                    break
                match = re.search(r"ROOT_DRAWING\s*=\s*'([^']+)'", line)
                if match:
                    return match.group(1)
    except OSError:
        return None
    return None
