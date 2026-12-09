"""无网表任务快照与上下文摘要（design.md §6、architecture.md §3.3/§4/§5/§7.3；里程碑 H2）。

三件事：

* `context-snapshot`：把**当前登记的附件清单**固化为 `.hardbuddy/manifests/<snapshot_id>.json`
  （`hardbuddy/snapshot@1`）。**不需要 DAT/XML/BOM**——辅助设计阶段本来就可能没有网表
  （design.md §2「没有网表时也能运行」）。
* `context-summary`：输出任务摘要（`hardbuddy/design-context@1`）：身份、资料、需求三类、
  缺口、资料级冲突、查询入口、以及相对上一快照的失效范围。
* `impact`：**V0.3.2 没有 impact 命令**（architecture.md §7.3 把它列为"设计契约、当前未实现"），
  因此新旧快照比对与受影响产物标记在本模块内实现（`compare_snapshots` / `collect_artifacts`），
  由 `context-summary` 的 `stale` 段与 `context-snapshot` 的返回共同呈现。

三条纪律（对应 design.md §6 与 architecture.md §10）：

1. **缺口只报告，不补值**：`gaps` 里不出现"已假定 XX"；缺负载/工况就写缺口。
2. **快照不可变**：已存在的快照文件拒绝覆盖；输入变了就产生新 snapshot_id，旧快照保留。
3. **STALE 是有效性标志，不改历史结果**：只标记受影响产物，不删除、不原地重写。

`snapshot_id` 复用 `identity.snapshot_id`：对"身份 + 角色 + 内容哈希"计算，**路径不参与**
（architecture.md §5「路径只作定位，不作工程内容身份」）。
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import write_text
from .documents import UNKNOWN, DocumentRegistration, load_registry
from .identity import ProjectIdentity, short_snapshot_id, snapshot_id
from .intake import (
    INBOX_DIR,
    IntakeError,
    documents_path,
    extraction_status_for,
    load_intake,
)
from .project import ProjectError, load_project
from .workspace import SourceFile, content_digest

DESIGN_CONTEXT_SCHEMA = "hardbuddy/design-context@1"
SNAPSHOT_SCHEMA = "hardbuddy/snapshot@1"
SNAPSHOT_DIR = ".hardbuddy/manifests"

#: 需求最小契约文件（design.md §5 目录图：requirements/requirements.json）。
REQUIREMENTS_FILE = "requirements/requirements.json"

#: 需求三类（design.md §5 第 5 条：用户的示例设计不自动成为强制规则）。
REQUIREMENT_KINDS: tuple[str, ...] = ("formal", "reference", "assumption")
REQUIREMENT_STATUSES: tuple[str, ...] = ("draft", "accepted", "superseded")

#: 默认上下文预算：进入模型的是任务摘要而不是整份资料（design.md §6）。
DEFAULT_MAX_DOCUMENTS = 200


class ContextError(ValueError):
    """快照/摘要失败。`code` 稳定，CLI 直接透出。"""

    def __init__(self, code: str, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _now() -> str:
    # 微秒精度：同一秒内连续建立的两份快照必须能区分先后。
    # 秒精度会让 `list_snapshots` 的排序退化成按 snapshot_id 字典序，
    # 从而把"上一份快照"算错（实测导致变更集合只剩 removed）。
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def snapshot_dir(project_dir: Path | str) -> Path:
    return Path(project_dir) / SNAPSHOT_DIR


# ---------------------------------------------------------------- 快照


@dataclass
class AttachmentSource:
    """一份已登记附件在快照里的表示（`hardbuddy/snapshot@1` 的 sources 元素）。"""

    relative_path: str
    role: str
    sha256: str
    bytes: int
    document_id: str
    revision: str
    registration_status: str
    batch_id: str

    def to_source_file(self, project_dir: Path) -> SourceFile:
        """转成 `workspace.SourceFile` 以复用既有 `content_digest` / `snapshot_id`。"""

        return SourceFile(self.role, Path(project_dir) / self.relative_path)

    def to_json(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "document_id": self.document_id,
            "revision": self.revision,
            "registration_status": self.registration_status,
            "batch_id": self.batch_id,
        }


def collect_attachments(project_dir: Path | str) -> list[AttachmentSource]:
    """把批次索引 + 登记表合成附件清单。

    以**批次索引**为准（它记录"实际接收了什么"），登记表只补充人声明的元数据；
    索引里有、磁盘上却没有的副本属于完整性问题，必须显式报出而不是跳过。
    """

    project_dir = Path(project_dir)
    index = load_intake(project_dir)
    registry = load_registry(documents_path(project_dir))
    sources: list[AttachmentSource] = []
    missing: list[str] = []
    seen_paths: set[str] = set()
    for entry in index.entries:
        relative = str(entry.get("stored_relative_path") or "")
        if not relative:
            continue
        # 同哈希重复登记会在索引里留下多条指向**同一受控副本**的记录。
        # 快照描述的是"有哪些资料"，不是"登记过几次"——同一路径只计一次，
        # 否则重复登记会凭空改变 snapshot_id（内容其实没变）。
        if relative in seen_paths:
            continue
        seen_paths.add(relative)
        path = project_dir / relative
        if not path.is_file():
            missing.append(relative)
            continue
        registration: DocumentRegistration = registry.lookup(relative)
        sources.append(
            AttachmentSource(
                relative_path=relative,
                role=str(entry.get("role") or UNKNOWN),
                sha256=str(entry.get("sha256") or UNKNOWN),
                bytes=int(entry.get("bytes") or 0),
                document_id=registration.document_id or UNKNOWN,
                revision=registration.revision or UNKNOWN,
                registration_status="REGISTERED" if registration.is_registered else "UNREGISTERED",
                batch_id=str(entry.get("batch_id") or UNKNOWN),
            )
        )
    if missing:
        raise ContextError(
            "INTAKE_COPY_MISSING",
            "批次索引登记了但磁盘上找不到受控副本：" + "、".join(missing[:10]),
            hint="受控副本被外部删除或移动；请重新登记该文件，不要手工改索引",
        )
    return sources


def build_snapshot(project_dir: Path | str) -> dict[str, Any]:
    """按当前附件清单生成 `hardbuddy/snapshot@1` 文档（不落盘）。

    空清单也允许：design.md §5 第 7 条与 architecture.md §5 都要求"无输入资料的设计前阶段
    也允许建立需求快照"。但 `hardbuddy/snapshot@1` 的 `sources` 有 `minItems: 1`，
    所以空清单**不写快照文件**，由调用方明确报 `NO_ATTACHMENTS`——而不是伪造一份空快照。
    """

    project_dir = Path(project_dir).resolve()
    try:
        manifest = load_project(project_dir / "hardbuddy.yaml")
    except ProjectError as exc:
        raise ContextError(exc.code, exc.message) from exc
    identity = manifest.identity
    sources = collect_attachments(project_dir)
    if not sources:
        raise ContextError(
            "NO_ATTACHMENTS",
            f"{project_dir} 还没有登记任何附件，无法建立资料快照",
            hint="先用 intake-add 登记附件；无附件阶段请直接使用 context-summary（reported=MISSING）",
        )
    source_files = [item.to_source_file(project_dir) for item in sources]
    payload = {
        "schema_version": SNAPSHOT_SCHEMA,
        "identity": identity.to_json(),
        "content_digest": content_digest(source_files, project_dir),
        "snapshot_id": snapshot_id(identity, source_files, project_dir),
        "created_at": _now(),
        "data_dir": str(project_dir),
        "sources": [item.to_json() for item in sources],
    }
    return payload


def write_snapshot(project_dir: Path | str, payload: dict[str, Any]) -> Path:
    """写出快照。**已存在时拒绝覆盖**：快照是不可变历史（architecture.md §10）。"""

    project_dir = Path(project_dir)
    target = snapshot_dir(project_dir) / f"{payload['snapshot_id']}.json"
    if target.exists():
        raise ContextError(
            "SNAPSHOT_ALREADY_EXISTS",
            f"快照已存在：{target}",
            hint="快照不可覆盖；输入变化会产生新的 snapshot_id",
        )
    write_text(target, json.dumps(payload, ensure_ascii=False, indent=2))
    return target


def list_snapshots(project_dir: Path | str) -> list[dict[str, Any]]:
    """按创建时间排序返回全部快照（旧快照保留，不清理）。"""

    directory = snapshot_dir(project_dir)
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("schema_version") != SNAPSHOT_SCHEMA:
            continue
        data["_path"] = path.as_posix()
        data["_mtime_ns"] = path.stat().st_mtime_ns
        items.append(data)
    # 主键 created_at（微秒）；同值时用文件 mtime 兜底，最后才用 snapshot_id 保证确定性。
    items.sort(
        key=lambda item: (
            str(item.get("created_at") or ""),
            int(item.get("_mtime_ns") or 0),
            str(item.get("snapshot_id") or ""),
        )
    )
    return items


def load_snapshot(project_dir: Path | str, snapshot: str | None) -> dict[str, Any] | None:
    """按 ID 或短 ID 读取快照；`snapshot=None` 取最新。找不到时返回 None（由调用方报错）。"""

    items = list_snapshots(project_dir)
    if snapshot is None:
        return items[-1] if items else None
    for item in items:
        if item.get("snapshot_id") == snapshot:
            return item
    for item in items:
        if str(item.get("snapshot_id") or "").startswith(snapshot):
            return item
    return None


# ---------------------------------------------------------------- 快照比对 / 失效


def _by_path(snapshot: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not snapshot:
        return {}
    return {str(item.get("relative_path")): item for item in (snapshot.get("sources") or [])}


def _original_stem(relative_path: str) -> str:
    """从受控副本路径还原"人眼认得的原名"。

    同名不同内容会被改名为 `<stem>__<sha8><ext>`，这里把哈希片段剥掉，
    让"替换同一份资料"能被识别成 replaced 而不是 added。
    """

    name = Path(relative_path).name
    stem, suffix = os.path.splitext(name)
    marker = stem.rfind("__")
    if marker > 0:
        tail = stem[marker + 2 :]
        if len(tail) >= 8 and all(char in "0123456789abcdef" for char in tail[:8]):
            stem = stem[:marker]
    return stem + suffix


def compare_snapshots(
    previous: dict[str, Any] | None,
    current: dict[str, Any] | None,
) -> dict[str, Any]:
    """比对两份快照的附件清单，给出新增/替换/删除/未变。

    判定顺序（先精确后模糊，避免把"替换"误报成"新增"）：

    1. 同一路径、同一 sha256 → unchanged；
    2. 同一路径、不同 sha256 → replaced（受控副本被改写，理论上不该发生，必须报出来）；
    3. 不同路径，但"原名"相同且 sha256 不同 → replaced（同名不同内容，两个版本都保留）；
    4. 不同路径，但同一 `document_id`（非 UNKNOWN）→ replaced（同一文档换修订）；
    5. 其余 → added。

    路径只作定位：判定"资料变了没有"看的是内容哈希与原名/文档 ID，不是路径。
    """

    before = _by_path(previous)
    after = _by_path(current)
    added: list[dict[str, Any]] = []
    replaced: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    unchanged = 0

    # 上一份快照里"已被本次消费"的条目，避免同一旧条目被匹配两次
    consumed: set[str] = set()

    def _find_previous(path: str, item: dict[str, Any]) -> str | None:
        if path in before:
            return path
        stem = _original_stem(path)
        document_id = str(item.get("document_id") or UNKNOWN)
        for old_path, old in before.items():
            if old_path in consumed:
                continue
            if _original_stem(old_path) != stem:
                continue
            if document_id != UNKNOWN and str(old.get("document_id") or UNKNOWN) not in (UNKNOWN, document_id):
                continue
            return old_path
        return None

    for path, item in after.items():
        old_path = _find_previous(path, item)
        old = before.get(old_path) if old_path else None
        if old is None:
            added.append(
                {
                    "path": path,
                    "sha256": item.get("sha256"),
                    "previous_sha256": None,
                    "role": item.get("role"),
                    "document_id": item.get("document_id"),
                }
            )
            continue
        consumed.add(old_path)
        if old.get("sha256") == item.get("sha256"):
            unchanged += 1
            continue
        replaced.append(
            {
                "path": path,
                "sha256": item.get("sha256"),
                "previous_sha256": old.get("sha256"),
                "role": item.get("role"),
                "document_id": item.get("document_id"),
            }
        )

    for path, item in before.items():
        if path in consumed:
            continue
        removed.append(
            {
                "path": path,
                "sha256": None,
                "previous_sha256": item.get("sha256"),
                "role": item.get("role"),
                "document_id": item.get("document_id"),
            }
        )

    return {
        "added": sorted(added, key=lambda item: item["path"]),
        "replaced": sorted(replaced, key=lambda item: item["path"]),
        "removed": sorted(removed, key=lambda item: item["path"]),
        "unchanged": unchanged,
    }


#: 受影响产物扫描根（architecture.md §3.3：runs 与 design 下的产物）。
_ARTIFACT_ROOTS: tuple[str, ...] = (".hardbuddy/runs", "design", "reports")
#: 视为"设计产物"的扩展名；README/占位说明不算产物。
_ARTIFACT_SUFFIXES = (".json", ".md", ".yaml", ".yml", ".txt", ".csv", ".svg", ".dot")


def collect_artifacts(project_dir: Path | str, *, limit: int = 500) -> list[dict[str, Any]]:
    """扫描项目内已存在的产物（不解析内容，只列清单）。

    只读：本函数**不修改任何产物**。STALE 标记由调用方按比对结果计算后随摘要输出，
    不写回产物文件——architecture.md §10「历史结果保留，不原地重写为新版本结果」。
    """

    project_dir = Path(project_dir)
    found: list[dict[str, Any]] = []
    for root_name in _ARTIFACT_ROOTS:
        root = project_dir / root_name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in _ARTIFACT_SUFFIXES:
                continue
            if path.name == "README.md":
                continue
            relative = path.relative_to(project_dir).as_posix()
            produced_under = _artifact_snapshot_id(path)
            found.append(
                {
                    "path": relative,
                    "kind": root_name,
                    "produced_under_snapshot_id": produced_under,
                }
            )
            if len(found) >= limit:
                return found
    return found


def _artifact_snapshot_id(path: Path) -> str | None:
    """尽力从产物里读出它是在哪个快照下产生的（JSON 才有；读不到就 None，不猜）。"""

    if path.suffix.lower() != ".json":
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("snapshot_id", "context_snapshot_id"):
        value = data.get(key)
        if isinstance(value, str) and len(value) == 64:
            return value
    context = data.get("context")
    if isinstance(context, dict):
        value = context.get("snapshot_id")
        if isinstance(value, str) and len(value) == 64:
            return value
    return None


def mark_affected(
    artifacts: Iterable[dict[str, Any]],
    changes: dict[str, Any],
    *,
    current_snapshot_id: str | None,
) -> list[dict[str, Any]]:
    """给产物打 STALE / CURRENT。

    规则（保守）：
    * 资料有新增/替换/删除 → 所有产物标 STALE（尚无精细依赖图时保守整体失效，
      architecture.md §10「尚无精细依赖时保守使相关检查整体失效」）；
    * 资料没变 → 产物若明确记录了当前快照则 CURRENT，否则 UNKNOWN 来源按 STALE 处理
      （不能把"不知道它基于哪版资料"的产物当作当前结论）。
    """

    changed = bool(changes["added"] or changes["replaced"] or changes["removed"])
    result: list[dict[str, Any]] = []
    for item in artifacts:
        produced = item.get("produced_under_snapshot_id")
        if changed:
            status, reason = "STALE", "附件清单相对上一快照发生变化，旧结论不得沿用"
        elif current_snapshot_id and produced == current_snapshot_id:
            status, reason = "CURRENT", "产物记录的快照与当前快照一致"
        elif produced is None:
            status, reason = "STALE", "产物未记录来源快照，无法证明对应当前资料"
        else:
            status, reason = "STALE", f"产物基于其它快照（{short_snapshot_id(produced)}）"
        result.append({**item, "status": status, "reason": reason})
    return result


# ---------------------------------------------------------------- 需求


def _load_requirements(project_dir: Path) -> dict[str, Any]:
    """读取 `requirements/requirements.json`（最小契约）。

    文件缺失 → `reported=MISSING`（**不是空成功**）；JSON 坏 → `INVALID`。
    """

    path = project_dir / REQUIREMENTS_FILE
    empty_counts = {
        "total": 0,
        "formal": 0,
        "reference": 0,
        "assumption": 0,
        "accepted": 0,
        "draft": 0,
        "superseded": 0,
    }
    if not path.is_file():
        return {
            "source": REQUIREMENTS_FILE,
            "reported": "MISSING",
            "detail": f"找不到 {REQUIREMENTS_FILE}；需求条目未知，不等于没有需求",
            "counts": empty_counts,
            "formal": [],
            "reference": [],
            "assumption": [],
            "accepted_baseline": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {
            "source": REQUIREMENTS_FILE,
            "reported": "INVALID",
            "detail": f"{REQUIREMENTS_FILE} 不是合法 JSON：{exc}",
            "counts": empty_counts,
            "formal": [],
            "reference": [],
            "assumption": [],
            "accepted_baseline": [],
        }

    raw_items = data.get("requirements") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return {
            "source": REQUIREMENTS_FILE,
            "reported": "INVALID",
            "detail": f"{REQUIREMENTS_FILE} 缺少 requirements 数组",
            "counts": empty_counts,
            "formal": [],
            "reference": [],
            "assumption": [],
            "accepted_baseline": [],
        }

    grouped: dict[str, list[dict[str, Any]]] = {kind: [] for kind in REQUIREMENT_KINDS}
    counts = dict(empty_counts)
    accepted_baseline: list[str] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "formal")
        if kind not in REQUIREMENT_KINDS:
            kind = "formal"
        status = str(raw.get("status") or "draft")
        if status not in REQUIREMENT_STATUSES:
            status = "draft"
        item = {
            "id": str(raw.get("id") or UNKNOWN),
            "statement": str(raw.get("statement") or ""),
            "status": status,
            "kind": kind,
            "source": str(raw.get("source") or UNKNOWN),
            "required": bool(raw.get("required", False)),
            "required_fields": [str(x) for x in (raw.get("required_fields") or [])],
            "missing_fields": [str(x) for x in (raw.get("missing_fields") or [])],
            "supersedes": raw.get("supersedes"),
            "note": raw.get("note"),
        }
        grouped[kind].append(item)
        counts["total"] += 1
        counts[kind] += 1
        counts[status] += 1
        if status == "accepted":
            accepted_baseline.append(item["id"])

    return {
        "source": REQUIREMENTS_FILE,
        "reported": "LOADED",
        "detail": None,
        "counts": counts,
        "formal": grouped["formal"],
        "reference": grouped["reference"],
        "assumption": grouped["assumption"],
        "accepted_baseline": accepted_baseline,
    }


# ---------------------------------------------------------------- 缺口


def derive_gaps(
    requirements: dict[str, Any],
    documents: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """由需求条目与资料角色推导缺口。**只报告缺口，不补值**（design.md §6）。

    规则（全部是"缺什么"，没有一条会替用户填数）：
    * 需求文件缺失/损坏；
    * 没有任何 formal 需求；
    * formal 需求全是 draft（草稿不自动成为 accepted 基线，design.md §5 第 5 条）；
    * 标了 `required: true` 但缺 `required_fields`（如 load/condition）；
    * 没有 datasheet / reference-design / project-rule 类资料；
    * 附件元数据大面积 UNKNOWN（revision/许可）。
    """

    gaps: list[dict[str, Any]] = []
    counter = 0

    def add(kind: str, detail: str, *, subject: str | None = None, blocks: list[str] | None = None,
            status: str = "OPEN") -> None:
        nonlocal counter
        counter += 1
        gaps.append(
            {
                "gap_id": f"GAP-{counter:03d}",
                "kind": kind,
                "detail": detail,
                "status": status,
                "subject": subject,
                "blocks": blocks or [],
            }
        )

    if requirements["reported"] == "MISSING":
        add("requirements_file_missing", f"缺少 {REQUIREMENTS_FILE}：需求条目未知，不能当作没有需求")
    elif requirements["reported"] == "INVALID":
        add("requirements_file_invalid", str(requirements.get("detail") or "需求文件不合法"))

    formal = requirements["formal"]
    if requirements["reported"] == "LOADED" and not formal:
        add("requirement_missing", "没有任何 kind=formal 的需求条目；设计目标未确定")

    accepted_formal = [item for item in formal if item["status"] == "accepted"]
    if formal and not accepted_formal:
        add(
            "requirement_draft_only",
            f"{len(formal)} 条 formal 需求全部为 draft；草稿不自动成为 accepted 基线",
            blocks=["design-baseline"],
        )

    for item in formal:
        if item["status"] == "superseded":
            continue
        missing = list(item["missing_fields"])
        if item["required"] and not item["required_fields"]:
            missing.append("required_fields")
        if missing:
            add(
                "load_condition_missing",
                f"需求 {item['id']} 缺少关键条件：{'、'.join(missing)}",
                subject=item["id"],
                blocks=["calculation"],
            )

    roles = {str(item.get("role")) for item in documents}
    if "datasheet" not in roles:
        add("datasheet_missing", "没有 role=datasheet 的附件；器件工作/极限条件无依据", blocks=["component-parameters"])
    if "reference-design" not in roles:
        add(
            "reference_design_missing",
            "没有 role=reference-design 的附件；只能依据通用知识，缺项目参考",
            status="UNKNOWN",
        )
    if "project-rule" not in roles:
        add(
            "project_rule_missing",
            "没有 role=project-rule 的附件；项目准则未知，不得把示例设计当强制规则",
            status="UNKNOWN",
        )

    unknown_meta = [
        item["stored_relative_path"]
        for item in documents
        if str(item.get("revision") or UNKNOWN) == UNKNOWN
    ]
    if unknown_meta:
        add(
            "document_metadata_unknown",
            f"{len(unknown_meta)} 份附件 revision 为 UNKNOWN；引用时必须标 UNKNOWN 而不是猜",
            blocks=["citation"],
            status="UNKNOWN",
        )
    return gaps


# ---------------------------------------------------------------- 冲突


def derive_conflicts(
    documents: list[dict[str, Any]],
    *,
    supersedes: dict[str, str | None] | None = None,
) -> list[dict[str, Any]]:
    """资料级冲突（design.md §5 第 5 条：冲突不能静默覆盖）。

    只做两类，都可由登记信息直接判定：
    * `SAME_NAME_DIFFERENT_CONTENT`：同一 `original_name`、不同 sha256 → 两个版本都在；
    * `SAME_DOCUMENT_ID_DIFFERENT_REVISION`：同一 document_id 出现多个 revision，
      且没有任何一份声明 `supersedes`。

    需求与器件条件的冲突留给 H3 工具（本层不做，也不假装做过）。
    """

    conflicts: list[dict[str, Any]] = []
    counter = 0

    by_name: dict[str, list[dict[str, Any]]] = {}
    for item in documents:
        name = str(item.get("original_name") or Path(item["stored_relative_path"]).name)
        by_name.setdefault(name, []).append(item)
    for name, items in sorted(by_name.items()):
        hashes = {str(item.get("sha256")) for item in items}
        if len(items) > 1 and len(hashes) > 1:
            counter += 1
            conflicts.append(
                {
                    "conflict_id": f"CONFLICT-{counter:03d}",
                    "kind": "SAME_NAME_DIFFERENT_CONTENT",
                    "detail": f"同名附件 {name} 有 {len(items)} 个不同内容版本；两个版本都保留，需人工确认哪份有效",
                    "paths": sorted(str(item["stored_relative_path"]) for item in items),
                    "document_id": None,
                    "revisions": [],
                    "resolution": None,
                }
            )

    by_doc_id: dict[str, list[dict[str, Any]]] = {}
    for item in documents:
        document_id = str(item.get("document_id") or UNKNOWN)
        if document_id == UNKNOWN:
            continue
        by_doc_id.setdefault(document_id, []).append(item)
    for document_id, items in sorted(by_doc_id.items()):
        revisions = sorted({str(item.get("revision") or UNKNOWN) for item in items})
        if len(revisions) < 2:
            continue
        # supersedes 只存在于登记表；文档行里没有该字段时视为"未声明"。
        # 宁可多报一处冲突，也不能因为字段缺失就默认"已经声明过替代关系"。
        mapping = supersedes or {}
        declared = any(bool(mapping.get(str(item["stored_relative_path"]))) for item in items)
        counter += 1
        conflicts.append(
            {
                "conflict_id": f"CONFLICT-{counter:03d}",
                "kind": "SAME_DOCUMENT_ID_DIFFERENT_REVISION",
                "detail": (
                    f"document_id={document_id} 出现 {len(revisions)} 个 revision（{'、'.join(revisions)}）"
                    + ("，但没有任何一份声明 supersedes" if not declared else "")
                ),
                "paths": sorted(str(item["stored_relative_path"]) for item in items),
                "document_id": document_id,
                "revisions": revisions,
                "resolution": None if not declared else "SUPERSEDES_DECLARED",
            }
        )
    return conflicts


# ---------------------------------------------------------------- 查询入口


def build_query_entrypoints(
    project_dir: Path,
    identity: ProjectIdentity,
    resolved_snapshot: str | None,
    documents: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """给出可直接执行的 CLI 命令。参数**显式绑定项目与快照**（architecture.md §7.3）。

    `available=false` 的条目是 V0.3.2 尚未实现的命令（architecture.md §7.3 的设计契约），
    必须如实标出，不能让 Agent 以为可以调用（design.md §4「不路由到空 Skill」）。
    """

    project = shlex.quote(str(project_dir))
    snapshot_arg = f" --snapshot {shlex.quote(resolved_snapshot)}" if resolved_snapshot else ""
    entries: list[dict[str, Any]] = [
        {
            "id": "context-summary",
            "command": f"python -m netlist_parser.cli context-summary --dir {project}{snapshot_arg} --format json",
            "purpose": "本摘要（任务范围、缺口、冲突、失效范围）",
            "available": True,
        },
        {
            "id": "context-snapshot",
            "command": f"python -m netlist_parser.cli context-snapshot --dir {project} --format json",
            "purpose": "资料变化后建立新快照（旧快照保留）",
            "available": True,
        },
        {
            "id": "schema-check",
            "command": f"python -m netlist_parser.cli schema-check --dir {project} --format json",
            "purpose": "校验项目清单与工作空间产物",
            "available": True,
        },
    ]
    pdfs = [item for item in documents if str(item["stored_relative_path"]).lower().endswith(".pdf")]
    for item in pdfs[:10]:
        entries.append(
            {
                "id": f"pdf-search:{item['stored_relative_path']}",
                "command": (
                    "python -m netlist_parser.cli pdf-search --file "
                    f"{shlex.quote(str(project_dir / item['stored_relative_path']))} --keyword <关键词> --format json"
                ),
                "purpose": f"在 {item['stored_relative_path']} 内定位关键词（命中只算定位，不算结论）",
                "available": True,
                "note": "需要 PyMuPDF；未安装时该命令报错而不是返回 0 命中",
            }
        )
    entries.append(
        {
            "id": "impact",
            "command": f"python -m netlist_parser.cli context-summary --dir {project} --format json",
            "purpose": "变更影响（V0.3.2 无独立 impact 命令，由本摘要的 stale 段承担）",
            "available": True,
            "note": "architecture.md §7.3 的 impact.analyze 仍是设计契约；当前实现见 context.py compare_snapshots",
        }
    )
    return entries


# ---------------------------------------------------------------- 摘要


def _document_rows(
    project_dir: Path,
    documents: list[dict[str, Any]],
    *,
    max_documents: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    deferred: list[str] = []
    for index, item in enumerate(documents):
        if index >= max_documents:
            deferred.append(str(item["stored_relative_path"]))
            continue
        path = project_dir / str(item["stored_relative_path"])
        status, detail = extraction_status_for(path)
        rows.append(
            {
                "stored_relative_path": str(item["stored_relative_path"]),
                "original_name": str(item.get("original_name") or path.name),
                "document_id": str(item.get("document_id") or UNKNOWN),
                "revision": str(item.get("revision") or UNKNOWN),
                "sha256": str(item.get("sha256")),
                "bytes": int(item.get("bytes") or 0),
                "role": str(item.get("role") or UNKNOWN),
                "license": str(item.get("license") or UNKNOWN),
                "visibility": str(item.get("visibility") or UNKNOWN),
                "registration_status": str(item.get("registration_status") or "UNREGISTERED"),
                "extraction_status": status,
                "extraction_detail": detail,
                "batch_id": str(item.get("batch_id") or UNKNOWN),
                "received_at": str(item.get("received_at") or UNKNOWN),
                "candidate_type": item.get("candidate_type"),
            }
        )
    budget = {
        "max_documents": max_documents,
        "included_documents": len(rows),
        "truncated": bool(deferred),
        "deferred": deferred,
    }
    return rows, budget


def build_context_summary(
    project_dir: Path | str,
    *,
    snapshot: str | None = None,
    max_documents: int = DEFAULT_MAX_DOCUMENTS,
) -> dict[str, Any]:
    """组装 `hardbuddy/design-context@1` 摘要。

    `snapshot` 为 None 时取最新快照；显式指定但不存在则报 `SNAPSHOT_NOT_FOUND`
    （不能静默退回最新——那会把"看错版本"变成静默错误）。
    项目尚无任何快照时仍可出摘要（`snapshot.status=NOT_CREATED`），因为设计前阶段
    可能只有需求文件、还没有附件。
    """

    project_dir = Path(project_dir).resolve()
    try:
        manifest = load_project(project_dir / "hardbuddy.yaml")
    except ProjectError as exc:
        raise ContextError(exc.code, exc.message) from exc
    identity = manifest.identity

    snapshots = list_snapshots(project_dir)
    available_ids = [str(item.get("snapshot_id")) for item in snapshots]
    if snapshot is not None:
        current = load_snapshot(project_dir, snapshot)
        if current is None:
            raise ContextError(
                "SNAPSHOT_NOT_FOUND",
                f"找不到快照 {snapshot}",
                hint="可用快照：" + ("、".join(short_snapshot_id(x) for x in available_ids) or "（无）"),
            )
        snapshot_status = "FOUND"
    elif snapshots:
        current = snapshots[-1]
        snapshot_status = "FOUND"
    else:
        current = None
        snapshot_status = "NOT_CREATED"

    current_id = str(current.get("snapshot_id")) if current else None
    # 基线 = 快照序列里**紧邻当前快照之前**的那一份。
    # 注意不能按 created_at 排序后取"最后两份"：同一秒内连续建立的快照时间戳相同，
    # 排序不稳定，会把当前快照自己当成基线（实测导致变更集合只剩 removed）。
    # 这里按快照在序列中的位置取前一份，与时间戳精度无关。
    previous = None
    if current is not None:
        for index, item in enumerate(snapshots):
            if item.get("snapshot_id") == current_id:
                previous = snapshots[index - 1] if index > 0 else None
                break

    # 附件清单：有快照就以快照为准（摘要必须描述**那一版**资料），否则用当前登记。
    # 快照只存"内容身份 + 角色 + 登记状态"，许可/可见范围等声明字段从登记表补，
    # 登记表里没有就仍是 UNKNOWN——不能因为快照里没存就当成"没有许可限制"。
    if current is not None:
        registry = load_registry(documents_path(project_dir))
        documents = []
        for source in current.get("sources") or []:
            relative = str(source.get("relative_path"))
            registration = registry.lookup(relative)
            payload = registration.to_json()
            documents.append(
                {
                    "stored_relative_path": relative,
                    "original_name": Path(relative).name,
                    "role": str(source.get("role") or UNKNOWN),
                    "sha256": str(source.get("sha256") or UNKNOWN),
                    "bytes": int(source.get("bytes") or 0),
                    "document_id": payload["document_id"],
                    "revision": payload["revision"],
                    "license": payload["license"],
                    "visibility": payload["visibility"],
                    "registration_status": (
                        "REGISTERED" if registration.is_registered else "UNREGISTERED"
                    ),
                    "batch_id": str(source.get("batch_id") or UNKNOWN),
                    "received_at": UNKNOWN,
                    "candidate_type": None,
                }
            )
    else:
        index = load_intake(project_dir)
        documents = [dict(entry) for entry in index.entries]

    rows, budget = _document_rows(project_dir, documents, max_documents=max_documents)
    requirements = _load_requirements(project_dir)
    gaps = derive_gaps(requirements, rows)
    supersedes_map = {
        key: value.supersedes
        for key, value in load_registry(documents_path(project_dir)).documents.items()
    }
    conflicts = derive_conflicts(documents, supersedes=supersedes_map)
    changes = compare_snapshots(previous, current)
    artifacts = mark_affected(
        collect_artifacts(project_dir), changes, current_snapshot_id=current_id
    )

    stale_note = None
    if previous is None and current is not None:
        stale_note = "这是第一份快照，没有可比对的上一份；既有产物来源未知，按 STALE 处理"
    elif current is None:
        stale_note = "项目尚无快照，无法比对变更"

    diagnostics: list[str] = []
    if requirements["reported"] != "LOADED":
        diagnostics.append(f"需求文件状态：{requirements['reported']}（{requirements.get('detail')}）")
    if conflicts:
        diagnostics.append(f"存在 {len(conflicts)} 处资料级冲突，未静默覆盖")

    return {
        "schema_version": DESIGN_CONTEXT_SCHEMA,
        "created_at": _now(),
        "identity": {
            "project_id": identity.project_id,
            "board_id": identity.board_id,
            "revision": identity.revision,
            "variant": identity.variant,
            "snapshot_id": current_id,
            "snapshot_short": short_snapshot_id(current_id) if current_id else None,
            "design_id": identity.design_id,
        },
        "snapshot": {
            "requested": snapshot,
            "resolved": current_id,
            "available": available_ids,
            "manifest_path": current.get("_path") if current else None,
            "status": snapshot_status,
        },
        "documents": rows,
        "requirements": requirements,
        "gaps": gaps,
        "conflicts": conflicts,
        "query_entrypoints": build_query_entrypoints(project_dir, identity, current_id, rows),
        "stale": {
            "baseline_snapshot_id": str(previous.get("snapshot_id")) if previous else None,
            "current_snapshot_id": current_id,
            "changed": changes,
            "affected_artifacts": artifacts,
            "note": stale_note,
        },
        "budget": budget,
        "diagnostics": diagnostics,
    }


def render_text(summary: dict[str, Any]) -> str:
    """人类可读摘要（`--format text`）。与 JSON 同源，不另算一套数字。"""

    identity = summary["identity"]
    requirements = summary["requirements"]
    counts = requirements["counts"]
    stale = summary["stale"]
    changed = stale["changed"]
    lines = [
        f"项目：{identity['project_id']} / {identity['board_id']} / {identity['revision']}"
        + (f" / {identity['variant']}" if identity.get("variant") else ""),
        f"快照：{identity['snapshot_short'] or '（尚未建立）'}  状态={summary['snapshot']['status']}",
        f"附件：{len(summary['documents'])} 份",
        f"需求：{requirements['reported']}（formal={counts['formal']} reference={counts['reference']} "
        f"assumption={counts['assumption']}；accepted={counts['accepted']} draft={counts['draft']}）",
        f"缺口：{len(summary['gaps'])} 项；冲突：{len(summary['conflicts'])} 项",
        f"变更：新增 {len(changed['added'])} / 替换 {len(changed['replaced'])} / 删除 {len(changed['removed'])} "
        f"/ 未变 {changed['unchanged']}",
    ]
    stale_artifacts = [item for item in stale["affected_artifacts"] if item["status"] == "STALE"]
    lines.append(f"受影响产物：{len(stale_artifacts)} 项标 STALE（旧结果保留，未删除）")
    for item in stale_artifacts[:10]:
        lines.append(f"  [STALE] {item['path']}：{item['reason']}")
    for gap in summary["gaps"][:10]:
        lines.append(f"  [缺口] {gap['gap_id']} {gap['kind']}：{gap['detail']}")
    for conflict in summary["conflicts"][:10]:
        lines.append(f"  [冲突] {conflict['conflict_id']} {conflict['kind']}：{conflict['detail']}")
    if summary["diagnostics"]:
        lines.append("诊断：" + "；".join(summary["diagnostics"]))
    return "\n".join(lines)


def render_snapshot_text(payload: dict[str, Any], *, path: Path | None = None) -> str:
    lines = [
        f"snapshot_id：{payload['snapshot_id']}",
        f"短 ID：{short_snapshot_id(payload['snapshot_id'])}",
        f"附件 {len(payload['sources'])} 份（无网表也可建立）",
        "身份：" + f"{payload['identity']['project_id']} / {payload['identity']['board_id']} / "
        f"{payload['identity']['revision']}",
    ]
    if path is not None:
        lines.append(f"已写出 {path}（旧快照保留）")
    return "\n".join(lines)


def python_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
