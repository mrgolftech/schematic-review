"""资料登记（architecture.md §4、§5 的 Document 契约；里程碑 A 的 A3）。

Document 契约要求的字段：ID、revision、sha256、类型、来源、存储位置、许可/范围、替代关系。

其中 `sha256` / 类型 / 位置可由扫描自动得到，但 **revision / 许可 / 可见范围 / 替代关系
无法从文件本身推断**——它们属于人的声明。因此本模块的规则是：

> 没有登记就明确写 `UNKNOWN`，并给出 `UNREGISTERED` 状态与诊断；
> **绝不**用文件名、猜测或"通常如此"去填充这些字段。

理由：许可与可见范围一旦被猜错，可能导致把受限资料当作可分发资料使用；
这比"字段为空"危险得多（`skillverify.md` §4 硬门槛同源）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .config.miniyaml import MiniYamlError, load as yaml_load

REGISTRY_SCHEMA = "netlist_parser/documents@1"
REGISTRY_FILE = ".hardbuddy/documents.yaml"

UNKNOWN = "UNKNOWN"

#: 允许的可见范围。`internal` 仅本组织；`shared` 可进共享资料库；`public` 可再分发。
VISIBILITIES = ("internal", "shared", "public", UNKNOWN)

#: 允许的替代关系写法（"取代"用被替代文档的 document_id）。
#: 为了不丢信息，本模块不校验它指向的 ID 是否存在——那需要全量登记表，属后续里程碑 B。


class DocumentError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class DocumentRegistration:
    """一份资料的登记信息（除 sha256/位置外，全部由人声明）。"""

    relative_path: str
    document_id: str | None = None
    revision: str | None = None
    license: str | None = None
    visibility: str = UNKNOWN
    supersedes: str | None = None
    source: str | None = None
    note: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id or UNKNOWN,
            "revision": self.revision or UNKNOWN,
            "license": self.license or UNKNOWN,
            "visibility": self.visibility or UNKNOWN,
            "supersedes": self.supersedes,
            "source": self.source,
            "note": self.note,
        }

    @property
    def is_registered(self) -> bool:
        """至少声明了 document_id 与 revision 才算登记过；只填一半视为未登记。"""

        return bool(self.document_id) and bool(self.revision)


@dataclass
class DocumentRegistry:
    """按相对路径索引的登记表。"""

    documents: dict[str, DocumentRegistration] = field(default_factory=dict)
    schema_version: str = REGISTRY_SCHEMA
    diagnostics: list[str] = field(default_factory=list)

    def lookup(self, relative_path: str) -> DocumentRegistration:
        """查登记；未登记时返回**显式 UNKNOWN** 记录，而不是 None 或猜测值。"""

        key = relative_path.replace("\\", "/").lstrip("./")
        found = self.documents.get(key)
        if found is not None:
            return found
        return DocumentRegistration(relative_path=key)

    def annotate(self, relative_path: str) -> dict[str, Any]:
        """给清单条目附上登记字段与登记状态。"""

        registration = self.lookup(relative_path)
        payload = registration.to_json()
        payload["registration_status"] = "REGISTERED" if registration.is_registered else "UNREGISTERED"
        return payload

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "count": len(self.documents),
            "documents": {key: value.to_json() for key, value in self.documents.items()},
            "diagnostics": self.diagnostics,
        }

    @staticmethod
    def empty() -> "DocumentRegistry":
        return DocumentRegistry()


def _normalize_visibility(value: Any, relative_path: str, diagnostics: list[str]) -> str:
    text = str(value or UNKNOWN).strip().lower()
    if text not in VISIBILITIES:
        diagnostics.append(
            f"{relative_path} 的 visibility={value!r} 不在允许集合 {VISIBILITIES} 中，已按 {UNKNOWN} 处理"
        )
        return UNKNOWN
    return text


def load_registry(path: Path | str | None) -> DocumentRegistry:
    """读取 `.hardbuddy/documents.yaml`。文件不存在时返回空登记表（全部 UNKNOWN）。

    空登记表不是错误：项目刚建立时本来就没有登记。但它会让所有资料显示 `UNREGISTERED`，
    从而在报告里可见——这正是我们想要的行为。
    """

    registry = DocumentRegistry()
    if path is None:
        return registry
    path = Path(path)
    if not path.exists():
        return registry
    try:
        data = yaml_load(path)
    except MiniYamlError as exc:
        raise DocumentError("DOCUMENTS_YAML_INVALID", f"{path} 解析失败：{exc}") from exc
    if data is None:
        return registry
    if not isinstance(data, dict):
        raise DocumentError("DOCUMENTS_INVALID", f"{path} 顶层必须是映射")

    version = data.get("schema_version")
    if version is not None and version != REGISTRY_SCHEMA:
        raise DocumentError(
            "DOCUMENTS_SCHEMA_MISMATCH",
            f"{path} 的 schema_version 必须是 {REGISTRY_SCHEMA!r}，实际是 {version!r}",
        )
    documents = data.get("documents") or {}
    if not isinstance(documents, dict):
        raise DocumentError("DOCUMENTS_INVALID", f"{path} 的 documents 必须是映射（相对路径 -> 登记信息）")

    for relative_path, item in documents.items():
        key = str(relative_path).replace("\\", "/").lstrip("./")
        if not isinstance(item, dict):
            raise DocumentError("DOCUMENTS_INVALID", f"{path} 中 {key} 的登记信息必须是映射")
        registry.documents[key] = DocumentRegistration(
            relative_path=key,
            document_id=item.get("document_id"),
            revision=item.get("revision"),
            license=item.get("license"),
            visibility=_normalize_visibility(item.get("visibility"), key, registry.diagnostics),
            supersedes=item.get("supersedes"),
            source=item.get("source"),
            note=item.get("note"),
        )
    return registry


def unregistered_summary(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """汇总登记覆盖率。报告必须给出分母，不能用"通过率"冒充覆盖率。"""

    total = registered = 0
    unregistered: list[str] = []
    unknown_license: list[str] = []
    for entry in entries:
        total += 1
        if entry.get("registration_status") == "REGISTERED":
            registered += 1
        else:
            unregistered.append(str(entry.get("relative_path")))
        if str(entry.get("license", UNKNOWN)) == UNKNOWN:
            unknown_license.append(str(entry.get("relative_path")))
    return {
        "total": total,
        "registered": registered,
        "unregistered": len(unregistered),
        "coverage": round(registered / total, 4) if total else 0.0,
        "unregistered_paths": unregistered[:50],
        "unknown_license_count": len(unknown_license),
        "unknown_license_paths": unknown_license[:50],
    }
