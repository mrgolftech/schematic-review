"""设计工作空间与设计注册表（design.md §4）。

一个设计 = 一个隔离目录。所有读写都必须经 `Workspace.design_dir()`，
不允许调用方自己拼路径——这样"换设计读到别人的缓存"在结构上不可能发生。

缓存失效采用两级指纹（design.md §4.4）：

1. **快指纹**：文件 `相对路径 + 大小 + mtime_ns`，实测约 0.15 ms，用于命中最常见路径；
2. **内容指纹**：排序后 `(相对路径, sha256)` 的聚合 sha256，实测约 50 ms，
   用于溯源、跨路径同内容识别与同 id 碰撞检测。

判定方向永远是"宁可多算一次，绝不返回陈旧缓存"。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

WORKSPACE_SCHEMA = "netlist_parser/workspace@1"
MANIFEST_SCHEMA = "netlist_parser/design-manifest@1"
MANIFEST_NAME = "design.json"
WORKSPACE_MARKER = "workspace.json"
CACHE_ARTIFACT = "circuit.json"


class WorkspaceError(Exception):
    """工作空间级错误（碰撞、清单损坏等），调用方必须显式处理而非静默回退。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _rel(path: Path, root: Path) -> str:
    """相对路径统一为 POSIX 风格，保证跨平台指纹一致（quota #43 的同类问题）。"""

    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


@dataclass(frozen=True)
class SourceFile:
    """参与设计身份的源文件（只读的原始数据）。"""

    role: str  # netlist / parts / chip / xml / bom
    path: Path


def fast_signature(sources: Iterable[SourceFile], root: Path) -> list[list[Any]]:
    """快指纹：`[role, 相对路径, 大小, mtime_ns]`，稳定排序。

    刻意用 `mtime_ns` 而非 `mtime`：某些文件系统秒级精度会让"同秒内两次不同内容"误判为未变。
    """

    entries: list[list[Any]] = []
    for source in sources:
        try:
            stat = source.path.stat()
        except OSError:
            entries.append([source.role, _rel(source.path, root), None, None])
            continue
        entries.append([source.role, _rel(source.path, root), stat.st_size, stat.st_mtime_ns])
    entries.sort(key=lambda item: (item[0], str(item[1])))
    return entries


def content_digest(sources: Iterable[SourceFile], root: Path) -> str:
    """内容指纹：只由**角色 + 文件内容**决定，与路径、时间戳无关。

    刻意把相对路径排除在外：路径已经单独记录在清单的 `sources` 里供溯源，
    若把路径算进指纹，用户把整个工程目录换个位置/重新导出就会得到不同指纹，
    从而被误判为 `DESIGN_ID_COLLISION`——而实际上设计内容一模一样。
    角色（netlist/parts/chip/xml/bom）参与计算，防止两个文件被互换却指纹不变。
    """

    digest = hashlib.sha256()
    items = sorted(
        ((source.role, source.path) for source in sources),
        key=lambda item: (item[0], _rel(item[1], root)),
    )
    for role, path in items:
        digest.update(role.encode("utf-8"))
        digest.update(b"\0")
        try:
            file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            file_hash = "MISSING"
        digest.update(file_hash.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


@dataclass
class CacheDecision:
    """缓存判定结果。`action` 决定调用方是读缓存还是重解析。"""

    action: str  # hit / hit_after_rehash / miss / stale / collision / no_manifest
    design_id: str
    manifest: dict[str, Any] | None = None
    reason: str = ""
    fast_ms: float = 0.0
    content_ms: float = 0.0

    @property
    def is_hit(self) -> bool:
        return self.action in ("hit", "hit_after_rehash")

    def to_json(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "design_id": self.design_id,
            "reason": self.reason,
            "fast_ms": round(self.fast_ms, 2),
            "content_ms": round(self.content_ms, 2),
        }


@dataclass
class DesignSummary:
    """注册表条目（派生自各设计的 design.json，不额外维护索引文件）。"""

    design_id: str
    manifest: dict[str, Any] = field(default_factory=dict)
    has_cache: bool = False

    def to_json(self) -> dict[str, Any]:
        manifest = self.manifest
        return {
            "design_id": self.design_id,
            "root_drawing": manifest.get("root_drawing"),
            "data_dir": manifest.get("data_dir"),
            "schema_version": manifest.get("schema_version"),
            "updated_at": manifest.get("updated_at"),
            "content_digest": (manifest.get("content_digest") or "")[:16],
            "has_cache": self.has_cache,
            "collision_risk": manifest.get("collision_risk", False),
        }


class Workspace:
    """一个工作空间根目录，内含若干隔离的设计目录。"""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()

    # ---------------------------------------------------------------- 目录

    def ensure(self) -> None:
        """建立根目录并写入 workspace 标记（只写一次，不改写已有内容）。"""

        self.root.mkdir(parents=True, exist_ok=True)
        marker = self.root / WORKSPACE_MARKER
        if not marker.exists():
            payload = {"schema_version": WORKSPACE_SCHEMA, "created_at": _utc_now()}
            _atomic_write_json(marker, payload)

    def design_dir(self, design_id: str) -> Path:
        """设计的隔离目录。**唯一**允许拼设计内路径的入口。"""

        if not design_id or design_id in (".", "..") or "/" in design_id or "\\" in design_id:
            raise WorkspaceError("INVALID_DESIGN_ID", f"设计 ID 非法：{design_id!r}")
        return self.root / design_id

    def manifest_path(self, design_id: str) -> Path:
        return self.design_dir(design_id) / MANIFEST_NAME

    def cache_path(self, design_id: str) -> Path:
        return self.design_dir(design_id) / CACHE_ARTIFACT

    # ---------------------------------------------------------------- 清单

    def read_manifest(self, design_id: str) -> dict[str, Any] | None:
        path = self.manifest_path(design_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkspaceError(
                "MANIFEST_CORRUPT", f"设计清单损坏：{path}（{exc}）；请用 --refresh 重建"
            ) from exc
        if not isinstance(payload, dict):
            raise WorkspaceError("MANIFEST_CORRUPT", f"设计清单格式非法：{path}")
        return payload

    def write_manifest(
        self,
        design_id: str,
        *,
        data_dir: Path,
        sources: list[SourceFile],
        root_drawing: str | None,
        fast_sig: list[list[Any]],
        content_digest_value: str,
        identity: dict[str, Any] | None = None,
        snapshot: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        previous = self.read_manifest(design_id) or {}
        payload: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA,
            "design_id": design_id,
            "root_drawing": root_drawing,
            "data_dir": str(data_dir),
            "created_at": previous.get("created_at") or _utc_now(),
            "updated_at": _utc_now(),
            "fast_signature": fast_sig,
            "content_digest": content_digest_value,
            # 工程身份与输入快照（architecture.md §5）：未绑定身份时显式写 null，
            # 让下游能区分"没有该字段的旧清单"与"本次未绑定身份"。
            "identity": identity,
            "snapshot_id": snapshot,
            "sources": [
                {"role": source.role, "relative_path": _rel(source.path, data_dir)}
                for source in sorted(sources, key=lambda item: item.role)
            ],
        }
        if extra:
            payload.update(extra)
        _atomic_write_json(self.manifest_path(design_id), payload)
        return payload

    # ------------------------------------------------------------ 缓存判定

    def check_cache(
        self,
        design_id: str,
        sources: list[SourceFile],
        data_dir: Path,
        *,
        force: bool = False,
    ) -> CacheDecision:
        """判定是否可复用缓存。

        `force=True` 时跳过一切判定直接重解析（对应 CLI 的 `--refresh`）。
        """

        import time

        if force:
            return CacheDecision(action="miss", design_id=design_id, reason="--refresh 强制重解析")

        manifest = self.read_manifest(design_id)
        cache = self.cache_path(design_id)
        if manifest is None:
            return CacheDecision(action="no_manifest", design_id=design_id, reason="尚无设计清单")
        if not cache.exists():
            return CacheDecision(action="stale", design_id=design_id, reason="清单存在但缓存缺失")

        started = time.perf_counter()
        current_fast = fast_signature(sources, data_dir)
        fast_ms = (time.perf_counter() - started) * 1000

        if current_fast == manifest.get("fast_signature"):
            return CacheDecision(
                action="hit",
                design_id=design_id,
                manifest=manifest,
                reason="快指纹一致（大小+mtime）",
                fast_ms=fast_ms,
            )

        started = time.perf_counter()
        current_digest = content_digest(sources, data_dir)
        content_ms = (time.perf_counter() - started) * 1000

        recorded = manifest.get("content_digest")
        if current_digest == recorded:
            # 内容没变，只是时间戳/路径变了：更新快指纹，仍然复用缓存
            manifest["fast_signature"] = current_fast
            manifest["updated_at"] = _utc_now()
            _atomic_write_json(self.manifest_path(design_id), manifest)
            return CacheDecision(
                action="hit_after_rehash",
                design_id=design_id,
                manifest=manifest,
                reason="内容指纹一致，仅时间戳变化",
                fast_ms=fast_ms,
                content_ms=content_ms,
            )

        if recorded and recorded != current_digest:
            # 同一 design_id 对应不同内容 → 拒绝静默覆盖（design.md §4.2 第 3 条）
            return CacheDecision(
                action="collision",
                design_id=design_id,
                manifest=manifest,
                reason=(
                    f"设计 {design_id} 已登记的内容指纹为 {str(recorded)[:16]}，"
                    f"当前源数据为 {current_digest[:16]}；请用 --design-id 指定新名称，"
                    "或删除该设计目录后重建"
                ),
                fast_ms=fast_ms,
                content_ms=content_ms,
            )

        return CacheDecision(
            action="stale",
            design_id=design_id,
            manifest=manifest,
            reason="源数据已变化",
            fast_ms=fast_ms,
            content_ms=content_ms,
        )

    def assert_no_collision(
        self,
        design_id: str,
        content_digest_value: str,
    ) -> None:
        """写缓存前的最后一道闸：同一 id 不同内容一律拒绝。"""

        manifest = self.read_manifest(design_id)
        if not manifest:
            return
        recorded = manifest.get("content_digest")
        if recorded and recorded != content_digest_value:
            raise WorkspaceError(
                "DESIGN_ID_COLLISION",
                f"设计 ID {design_id} 已存在且内容不同（已登记 {str(recorded)[:16]}，"
                f"当前 {content_digest_value[:16]}）。确认输入变化符合预期后加 --refresh 重建；"
                "若确属另一份设计，请改用对应的工程身份；也可删除该设计目录后重建。",
            )

    # ------------------------------------------------------------ 注册表

    def list_designs(self) -> list[DesignSummary]:
        """扫描各设计的清单**派生**注册表（design.md §4.3：不维护冗余索引）。"""

        if not self.root.exists():
            return []
        summaries: list[DesignSummary] = []
        for entry in sorted(self.root.iterdir()):
            if not entry.is_dir():
                continue
            if not (entry / MANIFEST_NAME).exists():
                continue
            try:
                manifest = self.read_manifest(entry.name) or {}
            except WorkspaceError:
                manifest = {"schema_version": "CORRUPT", "data_dir": None}
            summaries.append(
                DesignSummary(
                    design_id=entry.name,
                    manifest=manifest,
                    has_cache=(entry / CACHE_ARTIFACT).exists(),
                )
            )
        return summaries

    def resolve_default(self) -> str | None:
        """未指定设计时取"最近更新"的正规依据：清单 `updated_at`，而不是文件 mtime。"""

        summaries = [s for s in self.list_designs() if s.has_cache]
        if not summaries:
            return None
        summaries.sort(key=lambda s: str(s.manifest.get("updated_at") or ""), reverse=True)
        return summaries[0].design_id


def _atomic_write_json(path: Path, payload: Any) -> None:
    """原子写：先写临时文件再 `os.replace`，避免并发读到半截 JSON。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
    handle, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
