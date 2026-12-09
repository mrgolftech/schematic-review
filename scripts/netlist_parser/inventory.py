"""工程数据清单（inventory）：文件、哈希、类型与解析状态。

对应项目 AGENTS.md 第 2.1 / 10 节要求：建立数据清单，包含文件路径、类型、
大小、SHA-256 与解析状态；原始目录一律只读。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable

from .loader import BOM_EXTENSIONS, PST_CHIP, PST_NETLIST, PST_PARTS, DataFiles
from .model.schema import Design

HASH_CHUNK = 1 << 20


def file_sha256(path: Path) -> str:
    h = sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def classify(path: Path, files: DataFiles) -> str:
    name = path.name.lower()
    if name == PST_NETLIST:
        return "pst_netlist"
    if name == PST_PARTS:
        return "pst_parts"
    if name == PST_CHIP:
        return "pst_library"
    if path.suffix.lower() == ".xml":
        return "capture_xml"
    if path.suffix.lower() in BOM_EXTENSIONS:
        return "bom"
    if path.suffix.lower() == ".pdf":
        if path in files.datasheets:
            return "datasheet_pdf"
        if path in files.schematics:
            return "schematic_pdf"
        return "pdf_other"
    if path.suffix.lower() in {".log", ".txt"}:
        return "log_or_text"
    return "other"


@dataclass
class InventoryEntry:
    relative_path: str
    name: str
    kind: str
    bytes: int
    sha256: str
    modified_utc: str
    parse_status: str = "not_attempted"
    parse_note: str | None = None
    selected: bool = False
    # --- 资料登记字段（A3）：无法从文件推断，未登记时显式 UNKNOWN ---
    document_id: str = "UNKNOWN"
    revision: str = "UNKNOWN"
    license: str = "UNKNOWN"
    visibility: str = "UNKNOWN"
    supersedes: str | None = None
    registration_status: str = "UNREGISTERED"

    def to_json(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "name": self.name,
            "kind": self.kind,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "modified_utc": self.modified_utc,
            "parse_status": self.parse_status,
            "parse_note": self.parse_note,
            "selected_for_parse": self.selected,
            "document_id": self.document_id,
            "revision": self.revision,
            "license": self.license,
            "visibility": self.visibility,
            "supersedes": self.supersedes,
            "registration_status": self.registration_status,
        }


@dataclass
class Inventory:
    data_dir: str
    generated_at: str
    files: list[InventoryEntry] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    #: 登记覆盖率汇总（分母 = 文件总数），未登记项在报告中可见
    registration: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "data_dir": self.data_dir,
            "generated_at": self.generated_at,
            "summary": self.summary,
            "files": [f.to_json() for f in self.files],
            "registration": self.registration,
            "diagnostics": self.diagnostics,
        }


def build_inventory(
    files: DataFiles,
    design: Design | None = None,
    exclude_suffixes: Iterable[str] | None = None,
    registry: Any = None,
) -> Inventory:
    """递归扫描数据目录并生成清单；解析状态来自已完成的解析结果。

    `registry` 为 `checksdemo.documents.DocumentRegistry`；缺省时所有资料标记为
    `UNREGISTERED` + `UNKNOWN`，不猜测许可与可见范围。
    """

    from .documents import DocumentRegistry, unregistered_summary

    registry = registry if registry is not None else DocumentRegistry.empty()
    exclude = {s.lower() for s in (exclude_suffixes or [])}
    inventory = Inventory(
        data_dir=str(files.data_dir),
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    selected = {
        p.resolve()
        for p in [files.netlist, files.parts, files.chip, files.xml, files.bom]
        if p is not None
    }

    for path in sorted(p for p in files.data_dir.rglob("*") if p.is_file()):
        if path.suffix.lower() in exclude:
            continue
        try:
            stat = path.stat()
        except OSError as exc:
            inventory.diagnostics.append(f"无法读取文件信息：{path}（{exc}）")
            continue
        entry = InventoryEntry(
            relative_path=str(path.relative_to(files.data_dir)).replace("\\", "/"),
            name=path.name,
            kind=classify(path, files),
            bytes=stat.st_size,
            sha256=file_sha256(path),
            modified_utc=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
            selected=path.resolve() in selected,
        )
        annotation = registry.annotate(entry.relative_path)
        entry.document_id = annotation["document_id"]
        entry.revision = annotation["revision"]
        entry.license = annotation["license"]
        entry.visibility = annotation["visibility"]
        entry.supersedes = annotation["supersedes"]
        entry.registration_status = annotation["registration_status"]
        if entry.selected and design is not None:
            entry.parse_status = "parsed"
            if path.resolve() == (files.netlist or Path()).resolve():
                entry.parse_note = (
                    f"{design.statistics.get('nets_total')} 个网络 / "
                    f"{design.statistics.get('pins_connected')} 个连接节点"
                )
            elif path.resolve() == (files.parts or Path()).resolve():
                entry.parse_note = f"{design.statistics.get('components')} 个器件"
            elif path.resolve() == (files.chip or Path()).resolve():
                entry.parse_note = f"{design.statistics.get('primitive_count')} 个库 primitive"
            elif files.xml and path.resolve() == files.xml.resolve():
                xml_stats = design.statistics.get("xml") or {}
                entry.parse_note = f"{xml_stats.get('pages')} 页 / {xml_stats.get('part_instances')} 个器件实例"
            elif files.bom and path.resolve() == files.bom.resolve():
                entry.parse_note = f"{len(design.bom_lines)} 条 BOM 记录"
        elif entry.selected:
            entry.parse_status = "selected"
        inventory.files.append(entry)

    kinds: dict[str, int] = {}
    for entry in inventory.files:
        kinds[entry.kind] = kinds.get(entry.kind, 0) + 1
    inventory.summary = {
        "file_count": len(inventory.files),
        "total_bytes": sum(e.bytes for e in inventory.files),
        "kinds": dict(sorted(kinds.items())),
        "parsed_files": [e.relative_path for e in inventory.files if e.parse_status == "parsed"],
        "selected_files": [e.relative_path for e in inventory.files if e.selected],
    }
    inventory.registration = unregistered_summary(entry.to_json() for entry in inventory.files)
    if inventory.registration["unregistered"]:
        inventory.diagnostics.append(
            f"资料登记覆盖 {inventory.registration['registered']}/{inventory.registration['total']} 项；"
            "未登记项的 revision/许可/可见范围为 UNKNOWN（不猜测）。"
            f"登记文件：{'.hardbuddy/documents.yaml'}"
        )
    inventory.diagnostics.extend(files.diagnostics)
    return inventory
