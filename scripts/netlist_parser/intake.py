"""附件登记批次（design.md §5、verifyskill.md §5.1；里程碑 H2）。

设计要点（每一条都对应 design.md §5 的具体条款）：

* **原件只读、受控副本**（§5 第 2–3 条）：文件被复制到 `<项目>/inbox/<batch-id>/`，
  原件一个字节都不改；外部路径只作 `source_location` 定位，不作为后续可达性的依据。
* **重名不同内容不覆盖**（§5 第 3 条）：同名同哈希 → 复用；同名不同哈希 →
  自动分配 `<stem>__<sha8><ext>`，并用 `renamed_from` 保留原名映射。两个版本都在。
* **未知就写 UNKNOWN**（§5 第 4 条）：revision / 许可 / 可见范围无法从文件推断，
  缺省一律 `UNKNOWN`。类型只给**候选**（扩展名 + 内容嗅探），不冒充工程事实。
* **不猜资料角色**：未显式声明 `--role` 时记 `unknown` 并标 `role_source=default`。
  把一份手册猜成"项目规则"会让它悄悄变成强制约束，这正是 §5 第 5 条禁止的。
* **登记表复用**：`.hardbuddy/documents.yaml` 仍由 `documents.py` 的 schema 与
  `load_registry` 负责读写校验，本模块只负责**追加**条目，不另立第二套登记格式。

为什么批次索引单独存 `.hardbuddy/intake.json`：`documents.yaml` 的契约是
"相对路径 → 人声明的元数据"（`netlist_parser/documents@1`），把原名、批次、嗅探结果、
去重标记塞进去会破坏它的稳定契约；批次索引是**机器生成的接收记录**，两者职责不同。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import write_text
from .config.miniyaml import MiniYamlError, load as yaml_load
from .documents import (
    REGISTRY_FILE,
    REGISTRY_SCHEMA,
    UNKNOWN,
    DocumentError,
    DocumentRegistration,
    load_registry,
)
from .project import dump_yaml

INTAKE_SCHEMA = "hardbuddy/intake@1"
INTAKE_FILE = ".hardbuddy/intake.json"
INBOX_DIR = "inbox"

#: 允许的资料角色（design.md §5 第 4 条的分类）。`unknown` 是缺省值，不是"猜出来的类型"。
ROLES: tuple[str, ...] = (
    "requirement",
    "datasheet",
    "reference-design",
    "project-rule",
    "netlist",
    "bom",
    "unknown",
)
DEFAULT_ROLE = "unknown"

#: 批次 ID 允许的字符。它会成为目录名，必须文件系统安全且跨平台一致
#: （与 identity.py 同一收窄理由：拼进路径的片段不能有分隔符/大小写歧义）。
_BATCH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BATCH_ID_MAX = 96

#: 扩展名 → 候选类型。**只是候选**，写进 `candidate_type.by_extension`。
_EXTENSION_TYPES: dict[str, str] = {
    ".pdf": "pdf",
    ".txt": "text",
    ".md": "text",
    ".csv": "table",
    ".xlsx": "spreadsheet",
    ".xls": "spreadsheet",
    ".doc": "document",
    ".docx": "document",
    ".dat": "orcad-pst-dat",
    ".xml": "xml",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".zip": "archive",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".tif": "image",
    ".tiff": "image",
}

#: 同名不同内容时追加的哈希片段长度（与 identity 的短 ID 取同一量级）。
_HASH_SLICE = 8

#: 受控副本的只读权限位（保留属主读写以便清理；组/其他只读）。
_READ_ONLY_MODE = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH


class IntakeError(ValueError):
    """登记失败。`code` 是稳定错误码，CLI 直接透出，不拼接自由文本。"""

    def __init__(self, code: str, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _source_kind(project_dir: Path, source: str) -> str:
    """来源位置相对项目根的分类：`inside` / `outside` / `unknown`。

    只作**定位元数据**，不参与内容身份（内容身份是 sha256）。`outside` 不是错误：
    用户从外部目录把文件交给 Harness 是正常流程；但评测/审计需要能一眼看出
    "这个项目的资料来自项目外某个路径"，而不是被埋在一个绝对路径字符串里。
    """

    try:
        resolved = Path(source).resolve()
        root = Path(project_dir).resolve()
    except (OSError, RuntimeError):
        return "unknown"
    try:
        resolved.relative_to(root)
    except ValueError:
        return "outside"
    return "inside"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _relative(path: Path, root: Path) -> str:
    """相对项目根的 POSIX 路径；不在项目内时退回绝对路径（只作定位）。"""

    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


# ---------------------------------------------------------------- 类型候选


def sniff_content(head: bytes) -> str | None:
    """内容嗅探（只看开头若干字节）。返回**候选**类型名，无法判断时返回 None。

    刻意保守：认不出来就返回 None，不按文件名硬猜。嗅探结果进
    `candidate_type.by_content`，与 `by_extension` 并列展示，冲突时由人判断。
    """

    if not head:
        return "empty"
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        return "zip-container"  # xlsx/docx 都是 zip 容器，不细分
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole2"  # 老式 .doc/.xls
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped[:1] == b"<":
        return "xml-like"
    # 可打印 ASCII / UTF-8 文本判定：允许 \t \n \r，其余控制字符视为二进制
    sample = head[:512]
    if all(byte in (9, 10, 13) or 32 <= byte < 127 or byte >= 128 for byte in sample):
        return "text-like"
    return None


def candidate_type(path: Path) -> dict[str, Any]:
    """扩展名 + 内容嗅探得到的候选类型（仅作线索，不是工程事实）。"""

    by_extension = _EXTENSION_TYPES.get(path.suffix.lower())
    try:
        with path.open("rb") as handle:
            head = handle.read(1024)
    except OSError:
        head = b""
    by_content = sniff_content(head)
    note = "候选类型：扩展名与内容嗅探仅作线索，不能作为工程事实或强制约束的依据"
    return {"by_extension": by_extension, "by_content": by_content, "note": note}


def extraction_status_for(path: Path) -> tuple[str, str | None]:
    """PDF 文本层状态。**不探测**就写 `NOT_PROBED`，绝不默认"没有文本层"。

    PyMuPDF 是可选依赖（architecture.md §3），缺失时同样只能报 `NOT_PROBED`——
    "没探测"与"探测过但没有文本层"是两件不同的事（design.md §5 第 6 条）。
    """

    if path.suffix.lower() != ".pdf":
        return "NOT_APPLICABLE", None
    try:
        import fitz  # type: ignore[import-not-found]  # 可选依赖
    except Exception:
        return "NOT_PROBED", "PyMuPDF 不可用，未探测文本层"
    try:
        with fitz.open(str(path)) as document:
            for page in document:
                if page.get_text().strip():
                    return "TEXT_LAYER_PRESENT", None
            return "NO_TEXT_LAYER", "全部页面提取不到文本（可能是扫描件）"
    except Exception as exc:  # pragma: no cover - 依赖具体 PDF
        return "NOT_PROBED", f"探测失败：{exc}"


# ---------------------------------------------------------------- 批次索引


@dataclass
class IntakeIndex:
    """`.hardbuddy/intake.json` 的内存表示。"""

    project_dir: str = ""
    batches: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    schema_version: str = INTAKE_SCHEMA

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_dir": self.project_dir,
            "batches": [dict(item) for item in self.batches],
            "entries": [dict(item) for item in self.entries],
            "diagnostics": list(self.diagnostics),
        }

    def find_by_hash(self, digest: str) -> dict[str, Any] | None:
        for entry in self.entries:
            if entry.get("sha256") == digest:
                return entry
        return None

    def has_batch(self, batch_id: str) -> bool:
        return any(item.get("batch_id") == batch_id for item in self.batches)


def intake_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / INTAKE_FILE


def documents_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / REGISTRY_FILE


def load_intake(project_dir: Path | str) -> IntakeIndex:
    """读取批次索引。文件不存在时返回空索引（新项目本来就没有附件）。"""

    path = intake_path(project_dir)
    if not path.exists():
        return IntakeIndex(project_dir=str(Path(project_dir).resolve()))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntakeError("INTAKE_INDEX_INVALID", f"{path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise IntakeError("INTAKE_INDEX_INVALID", f"{path} 顶层必须是对象")
    version = data.get("schema_version")
    if version != INTAKE_SCHEMA:
        raise IntakeError(
            "INTAKE_INDEX_SCHEMA_MISMATCH",
            f"{path} 的 schema_version 必须是 {INTAKE_SCHEMA!r}，实际是 {version!r}",
        )
    return IntakeIndex(
        project_dir=str(data.get("project_dir") or Path(project_dir).resolve()),
        batches=[dict(item) for item in (data.get("batches") or [])],
        entries=[dict(item) for item in (data.get("entries") or [])],
        diagnostics=[str(item) for item in (data.get("diagnostics") or [])],
    )


def _validate_index(index: IntakeIndex) -> None:
    """写出前用 schema 自证：写出的东西必须能通过属于自己的契约。"""

    from .schema_registry import SchemaRegistryError, validate_document

    try:
        errors = validate_document(index.to_json(), INTAKE_SCHEMA)
    except SchemaRegistryError as exc:  # pragma: no cover - schema 缺失属构建问题
        raise IntakeError(exc.code, exc.message) from exc
    if errors:
        detail = "；".join(f"{error.path or '<root>'}: {error.code} {error.message}" for error in errors[:8])
        raise IntakeError("INTAKE_INDEX_SCHEMA_INVALID", f"生成的批次索引未通过 schema 校验：{detail}")


def save_intake(index: IntakeIndex) -> Path:
    _validate_index(index)
    path = intake_path(index.project_dir)
    write_text(path, json.dumps(index.to_json(), ensure_ascii=False, indent=2, sort_keys=False))
    return path


# ---------------------------------------------------------------- 登记表写入


def _load_registry_documents(project_dir: Path) -> dict[str, DocumentRegistration]:
    """读取既有登记表（`DocumentError` 原样透出：坏登记表必须让调用失败）。"""

    return dict(load_registry(documents_path(project_dir)).documents)


def save_registry(project_dir: Path | str, documents: dict[str, DocumentRegistration]) -> Path:
    """把登记表写回 `.hardbuddy/documents.yaml`（schema 仍是 `netlist_parser/documents@1`）。

    为什么自己序列化而不是新增 documents.py 的写函数：本模块只**追加**条目，
    且必须保证写出的 YAML 能被 `load_registry` 原样读回——用 `project.dump_yaml`
    的"所有字符串加引号"策略，`1.0` / `on` / `null` 这类值不会被隐式类型化。
    """

    # 注意：**不能**用 `DocumentRegistration.to_json()` 序列化。它把空值渲染成字符串
    # "UNKNOWN"（那是给人看的投影），写进文件后再被 `load_registry` 读回就成了真正的值，
    # `is_registered` 于是把未登记资料判成 REGISTERED。落盘必须写**原始值**（None）。
    payload = {
        "schema_version": REGISTRY_SCHEMA,
        "documents": {
            key: _registration_to_storage(value) for key, value in sorted(documents.items())
        },
    }
    path = documents_path(project_dir)
    write_text(path, dump_yaml(payload))
    # 回读自证：写出的登记表必须能被既有 loader 原样读回（否则就是"自己读不回来的数据"）
    try:
        reloaded = load_registry(path)
    except DocumentError as exc:
        raise IntakeError(exc.code, f"登记表写出后无法读回：{exc.message}") from exc
    if set(reloaded.documents) != set(documents):
        raise IntakeError(
            "DOCUMENTS_ROUNDTRIP_MISMATCH",
            "登记表写出后条目集合发生变化：" f"{sorted(set(documents) - set(reloaded.documents))}",
        )
    for key, value in documents.items():
        restored = reloaded.documents[key]
        if restored.is_registered != value.is_registered:
            raise IntakeError(
                "DOCUMENTS_ROUNDTRIP_MISMATCH",
                f"{key} 的登记状态写出后发生变化：{value.is_registered} → {restored.is_registered}",
            )
    return path


def _registration_to_storage(registration: DocumentRegistration) -> dict[str, Any]:
    """登记信息 → 落盘字段（原始值，空值写 null，不写 "UNKNOWN" 字符串）。"""

    return {
        "document_id": registration.document_id,
        "revision": registration.revision,
        "license": registration.license,
        "visibility": registration.visibility or UNKNOWN,
        "supersedes": registration.supersedes,
        "source": registration.source,
        "note": registration.note,
    }


# ---------------------------------------------------------------- 登记


def _check_batch_id(batch_id: str) -> str:
    text = str(batch_id).strip()
    if not text:
        raise IntakeError("INTAKE_BATCH_ID_INVALID", "batch_id 不能为空")
    if len(text) > _BATCH_ID_MAX:
        raise IntakeError("INTAKE_BATCH_ID_INVALID", f"batch_id 超过 {_BATCH_ID_MAX} 字符：{text[:40]}…")
    if not _BATCH_ID.match(text):
        raise IntakeError(
            "INTAKE_BATCH_ID_INVALID",
            f"batch_id 含非法字符（只允许字母数字与 . _ -，且首字符为字母数字）：{text!r}",
        )
    return text


def default_batch_id(now: datetime | None = None) -> str:
    """自动批次 ID：`batch-<UTC 时间戳>`。同一秒内重复时由调用方追加序号。"""

    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return f"batch-{stamp}"


def _unique_batch_id(index: IntakeIndex, base: str) -> str:
    if not index.has_batch(base):
        return base
    for counter in range(2, 1000):
        candidate = f"{base}-{counter}"
        if not index.has_batch(candidate):
            return candidate
    raise IntakeError("INTAKE_BATCH_ID_EXHAUSTED", f"无法为 {base} 分配唯一 batch_id")


def _stored_name(original: str, digest: str, taken: set[str]) -> tuple[str, bool]:
    """决定受控副本的文件名。返回 `(文件名, 是否因重名不同内容而改名)`。

    `taken` 必须包含**整个 inbox 里已存在的文件名**（不只是本批次）：同名不同内容
    即使分两次登记，也不能因为落在不同批次目录里就"看起来没冲突"——人按原名检索时
    仍会撞车，而 design.md §5 第 3 条要求的是"重名不同内容保留两个版本且可区分"。
    """

    if original not in taken:
        return original, False
    stem, suffix = os.path.splitext(original)
    renamed = f"{stem}__{digest[:_HASH_SLICE]}{suffix}"
    if renamed not in taken:
        return renamed, True
    # 极端情况：同一内容已用同名哈希片段存过（理论上被哈希去重拦住），再追加序号
    for counter in range(2, 1000):
        candidate = f"{stem}__{digest[:_HASH_SLICE]}-{counter}{suffix}"
        if candidate not in taken:
            return candidate, True
    raise IntakeError("INTAKE_NAME_EXHAUSTED", f"无法为 {original} 分配唯一的受控副本名")


def _existing_inbox_names(project_dir: Path) -> set[str]:
    """inbox 下所有已存在的文件名（递归）。用于跨批次的同名判定。"""

    inbox = project_dir / INBOX_DIR
    if not inbox.is_dir():
        return set()
    return {path.name for path in inbox.rglob("*") if path.is_file()}


def _copy_read_only(source: Path, target: Path) -> None:
    """复制为受控副本并置只读。先写临时文件再原子替换，避免半截文件被当成完整附件。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".part")
    shutil.copyfile(source, temp)
    os.chmod(temp, _READ_ONLY_MODE)
    os.replace(temp, target)


def _resolve_source(raw: str) -> Path:
    """解析用户给出的文件引用。**不扫描工作空间外的无关目录**（design.md §5 第 1 条）。"""

    path = Path(raw).expanduser()
    if not path.exists():
        raise IntakeError(
            "INTAKE_SOURCE_MISSING",
            f"附件不存在：{raw}",
            hint="确认路径拼写；外部位置只作定位，必须给出真实存在的文件",
        )
    if not path.is_file():
        raise IntakeError(
            "INTAKE_SOURCE_NOT_FILE",
            f"附件不是普通文件：{raw}",
            hint="目录请逐个文件登记；不递归扫描目录",
        )
    return path.resolve()


@dataclass
class IntakeRequest:
    """一次 `intake-add` 调用的输入。"""

    project_dir: Path
    files: list[str]
    batch_id: str | None = None
    roles: dict[str, str] = field(default_factory=dict)  # 原始文件引用 → 角色
    document_id: str | None = None
    doc_revision: str | None = None
    license: str | None = None
    visibility: str | None = None
    note: str | None = None


def _normalize_role(value: str | None) -> tuple[str, str]:
    if value is None:
        return DEFAULT_ROLE, "default"
    text = str(value).strip()
    if text not in ROLES:
        raise IntakeError(
            "INTAKE_ROLE_INVALID",
            f"role={value!r} 不在允许集合 {ROLES} 中",
            hint="未确定类型时省略 --role（记为 unknown），不要随便挑一个",
        )
    return text, "declared"


def _normalize_visibility(value: str | None) -> str:
    if value is None:
        return UNKNOWN
    text = str(value).strip().lower()
    if text not in ("internal", "shared", "public", UNKNOWN.lower()):
        raise IntakeError(
            "INTAKE_VISIBILITY_INVALID",
            f"visibility={value!r} 不在允许集合 ('internal', 'shared', 'public', 'UNKNOWN') 中",
        )
    return UNKNOWN if text == UNKNOWN.lower() else text


def add_batch(request: IntakeRequest) -> dict[str, Any]:
    """登记一个附件批次。返回可直接输出的结果对象。

    失败时抛 `IntakeError`（稳定 `code`），**不做部分登记**：先在内存里算完所有条目，
    再统一落盘，避免"复制了 3 个文件、第 4 个缺文件"留下半套状态。
    """

    project_dir = Path(request.project_dir).resolve()
    if not project_dir.is_dir():
        raise IntakeError(
            "INTAKE_PROJECT_MISSING",
            f"项目目录不存在：{project_dir}",
            hint="先用 project-init 建立项目骨架",
        )
    if not (project_dir / "hardbuddy.yaml").exists():
        raise IntakeError(
            "INTAKE_PROJECT_MISSING",
            f"{project_dir} 下没有 hardbuddy.yaml，不是 Hardbuddy 项目",
            hint="先用 project-init 建立项目骨架",
        )
    if not request.files:
        raise IntakeError("INTAKE_NO_FILES", "至少要给出一个 --file", hint="intake-add --dir <项目> --file <附件>")

    # 1) 先解析全部来源：任何一个缺失都在落盘前失败（不留半套状态）
    resolved: list[tuple[str, Path]] = []
    for raw in request.files:
        resolved.append((raw, _resolve_source(raw)))

    index = load_intake(project_dir)
    # 显式给出（哪怕空串）就必须校验：静默退回自动生成会让"我指定了批次"变成假话
    if request.batch_id is not None:
        batch_id = _check_batch_id(request.batch_id)
    else:
        batch_id = _unique_batch_id(index, default_batch_id())
    if index.has_batch(batch_id):
        raise IntakeError(
            "INTAKE_BATCH_EXISTS",
            f"批次 {batch_id} 已存在；批次索引不可覆盖",
            hint="换一个 --batch-id，或省略以自动生成新批次",
        )

    visibility = _normalize_visibility(request.visibility)
    documents = _load_registry_documents(project_dir)
    inbox = project_dir / INBOX_DIR / batch_id
    received_at = _now()

    taken: set[str] = _existing_inbox_names(project_dir)
    planned: list[dict[str, Any]] = []
    diagnostics: list[str] = []

    for raw, source in resolved:
        digest = sha256_bytes(source.read_bytes())
        size = source.stat().st_size
        role, role_source = _normalize_role(request.roles.get(raw))

        # 先查既有索引，再查**本批次内**已规划的条目：同一批次里给了两份相同内容，
        # 也只能保留一份受控副本（否则 inbox 里出现两份同哈希文件，与"同哈希可复用"矛盾）。
        reused = index.find_by_hash(digest) or next(
            (
                item
                for item in planned
                if item["kind"] == "copied" and item["sha256"] == digest
            ),
            None,
        )
        if reused is not None:
            # 同哈希复用：不复制、不新建条目，只把本次引用记到 diagnostics
            diagnostics.append(
                f"{raw} 与已登记副本 {reused['stored_relative_path']} 内容相同（sha256 前缀 "
                f"{digest[:_HASH_SLICE]}），复用既有副本，未再复制"
            )
            planned.append(
                {
                    "kind": "reused",
                    "source": raw,
                    "sha256": digest,
                    "bytes": size,
                    "role": role,
                    "role_source": role_source,
                    "stored_relative_path": reused["stored_relative_path"],
                    "document_id": reused.get("document_id", UNKNOWN),
                    "revision": reused.get("revision", UNKNOWN),
                }
            )
            continue

        stored_name, renamed = _stored_name(source.name, digest, taken)
        taken.add(stored_name)
        stored_relative = f"{INBOX_DIR}/{batch_id}/{stored_name}"
        planned.append(
            {
                "kind": "copied",
                "source": raw,
                "source_path": source,
                "sha256": digest,
                "bytes": size,
                "role": role,
                "role_source": role_source,
                "stored_name": stored_name,
                "stored_relative_path": stored_relative,
                "renamed": renamed,
                "original_name": source.name,
                "candidate_type": candidate_type(source),
                "document_id": request.document_id,
                "revision": request.doc_revision,
                "license": request.license,
                "visibility": visibility,
            }
        )

    copied = [item for item in planned if item["kind"] == "copied"]
    if not copied:
        # 全部复用：仍要记录批次，否则"这次登记了什么"无从追溯
        diagnostics.append("本批次全部文件与既有副本同哈希，未复制任何新文件")

    # 2) 落盘：复制 → 登记表 → 批次索引
    for item in copied:
        target = project_dir / item["stored_relative_path"]
        _copy_read_only(item["source_path"], target)

    for item in copied:
        key = item["stored_relative_path"]
        # document_id / revision 未声明时写 **null** 而不是字符串 "UNKNOWN"：
        # `DocumentRegistration.is_registered` 只判"非空"，写 "UNKNOWN" 会让未登记的资料
        # 被显示成 REGISTERED——正是 documents.py 开头警告的"猜错比留空更危险"。
        # 展示层由 `DocumentRegistration.to_json()` 统一把空值渲染成 UNKNOWN。
        documents[key] = DocumentRegistration(
            relative_path=key,
            document_id=item["document_id"],
            revision=item["revision"],
            license=item["license"],
            visibility=item["visibility"],
            supersedes=None,
            source=item["source"],
            note=request.note,
        )
    if copied:
        save_registry(project_dir, documents)

    # 登记状态以**落盘后的登记表**为准，而不是以本次请求参数为准：
    # 复用条目可能早先已登记过 document_id/revision，本次只给路径也必须如实反映。
    persisted = load_registry(documents_path(project_dir))
    entries: list[dict[str, Any]] = []
    for item in planned:
        registration = persisted.lookup(item["stored_relative_path"])
        payload = registration.to_json()
        entries.append(
            {
                "stored_relative_path": item["stored_relative_path"],
                "original_name": item.get("original_name") or Path(item["source"]).name,
                "sha256": item["sha256"],
                "bytes": item["bytes"],
                "role": item["role"],
                "role_source": item["role_source"],
                "candidate_type": item.get("candidate_type"),
                # 来源位置只作定位（architecture.md §5：本机绝对路径只是定位配置，
                # 不作工程内容身份）。这里**额外**给出 `source_kind`，让"来源在项目外"
                # 这件事显式可见——否则隔离评测项目里会残留开发机绝对路径，
                # 让"项目内不可达评测目录"的审计结论看起来不成立（H4 准备阶段发现）。
                "source_location": item["source"],
                "source_kind": _source_kind(project_dir, item["source"]),
                "batch_id": batch_id,
                "received_at": received_at,
                "document_id": payload["document_id"],
                "revision": payload["revision"],
                "license": payload["license"],
                "visibility": payload["visibility"],
                "registration_status": (
                    "REGISTERED" if registration.is_registered else "UNREGISTERED"
                ),
                "deduplicated": item["kind"] == "reused",
                "renamed_from": item["original_name"] if item.get("renamed") else None,
                "read_only": item["kind"] == "copied",
            }
        )

    index.batches.append(
        {
            "batch_id": batch_id,
            "received_at": received_at,
            "file_count": len(entries),
            "note": request.note,
        }
    )
    index.entries.extend(entries)
    index.diagnostics.extend(diagnostics)
    index.project_dir = str(project_dir)
    index_path = save_intake(index)

    return {
        "schema_version": INTAKE_SCHEMA,
        "project_dir": str(project_dir),
        "batch_id": batch_id,
        "inbox_dir": str(inbox),
        "index_path": str(index_path),
        "documents_path": str(documents_path(project_dir)),
        "received_at": received_at,
        "copied": len(copied),
        "reused": len(entries) - len(copied),
        "entries": entries,
        "diagnostics": diagnostics,
    }


def iter_intake_entries(project_dir: Path | str) -> Iterable[dict[str, Any]]:
    """按登记顺序遍历全部附件条目（供 context.py 组装快照/摘要）。"""

    return iter(load_intake(project_dir).entries)


def read_yaml_file(path: Path) -> Any:
    """读取项目内的 YAML（requirements 等）；失败时抛 `IntakeError` 而不是静默返回空。"""

    try:
        return yaml_load(path)
    except MiniYamlError as exc:
        raise IntakeError("PROJECT_YAML_INVALID", f"{path} 解析失败：{exc}") from exc
