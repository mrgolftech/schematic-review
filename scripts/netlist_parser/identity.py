"""工程身份与输入快照（architecture.md §5、§12 里程碑 A 的 A4/A6/A8）。

设计要点：

* **工程身份四元组**（`project_id` / `board_id` / `revision` / `variant`）是硬隔离维度：
  `design_id` 由它派生，因此不同 revision/variant 天然落在不同工作空间目录，
  "两个版本混算"在结构上不可能发生（A8）。
* **`snapshot_id` 由内容决定，路径不参与**：对完整输入清单的角色 + 内容哈希 + 身份计算，
  与 `workspace.content_digest` 同一哲学（路径只作定位，不作工程内容身份，architecture.md §5）。
* **身份是可选的**：不提供时沿用旧行为（design_id 取 `ROOT_DRAWING`），保证旧 CLI 回归（§11 兼容要求）。
  但**不允许只给一半**——部分提供视为配置错误，必须报错而不是猜。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

IDENTITY_SCHEMA = "hardbuddy/identity@1"
SNAPSHOT_SCHEMA = "hardbuddy/snapshot@1"

# 身份片段允许的字符。刻意收窄：它会被拼进目录名，必须同时满足
# 文件系统安全（无分隔符）与跨平台一致（大小写/Unicode 归一带来的歧义）。
_SLICE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SLICE_MAX = 48
_SANITIZE = re.compile(r"[^A-Za-z0-9._-]+")
#: Windows 会静默剥掉文件名末尾的点和空格，目录名必须预先剥掉才能跨平台同名
_SLUG_STRIP = re.compile(r"[. ]+$")


def _sanitize(text: str) -> str:
    """把任意字符串压成文件系统安全片段（保留可读性，不做语义映射）。"""

    return _SANITIZE.sub("_", text).strip("._-") or ""


class IdentityError(ValueError):
    """身份不合法或不完整。必须由调用方显式报错，不得回退成"猜一个"。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _check_slice(field: str, value: str) -> str:
    text = str(value).strip()
    if not text:
        raise IdentityError("IDENTITY_EMPTY", f"{field} 不能为空")
    if len(text) > _SLICE_MAX:
        raise IdentityError("IDENTITY_TOO_LONG", f"{field} 超过 {_SLICE_MAX} 字符：{text[:60]}…")
    if not _SLICE_PATTERN.match(text):
        raise IdentityError(
            "IDENTITY_INVALID_CHARS",
            f"{field} 含非法字符（只允许字母数字与 . _ -，且首字符为字母数字）：{text!r}",
        )
    return text


@dataclass(frozen=True)
class ProjectIdentity:
    """工程身份四元组（variant 可省略）。"""

    project_id: str
    board_id: str
    revision: str
    variant: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _check_slice("project_id", self.project_id))
        object.__setattr__(self, "board_id", _check_slice("board_id", self.board_id))
        object.__setattr__(self, "revision", _check_slice("revision", self.revision))
        if self.variant is not None:
            object.__setattr__(self, "variant", _check_slice("variant", self.variant))

    # ------------------------------------------------------------ 派生

    def _four_tuple(self) -> dict[str, str | None]:
        return {
            "project_id": self.project_id,
            "board_id": self.board_id,
            "revision": self.revision,
            "variant": self.variant,
        }

    @property
    def isolation_key(self) -> str:
        """**精确**身份键（大小写敏感），用于清单比对"是否同一工程同一版本"。

        使用规范化 JSON 而不是字符串拼接：`a__b|c|d` 与 `a|b__c|d` 曾拼出同一个
        `a__b__c__d`，导致两个不同项目落进同一目录、隔离承诺失效（见 quota #55）。
        """

        return canonical_json(self._four_tuple())

    @property
    def design_id(self) -> str:
        """`outputs/<design_id>/` 的目录名：可读前缀 + 身份哈希。

        为什么不再用 `__` 拼接：拼接不是单射（`a__b|c` 与 `a|b__c` 撞车），
        而目录名是**隔离的物理保证**，必须由完整身份唯一决定。

        为什么哈希用 `casefold`：Windows/macOS 文件系统大小写不敏感、Linux 敏感；
        若按原样大小写生成目录名，`Motor` 与 `motor` 会在 Windows 上落进同一目录、
        在 Linux 上落进两个目录——同一份输入在不同平台得到不同隔离结果。
        统一按 casefold 生成后，两个平台都指向同一目录，再由清单做**精确**身份比对：
        大小写不同即报 `IDENTITY_MISMATCH`（宁可显式报错，不要静默共享）。

        前缀取小写 `project_id` 便于人眼定位；哈希取 12 位十六进制（碰撞概率可忽略）。
        前缀已剔除尾随点/空格（Windows 会静默去掉，造成同目录不同名）。
        """

        readable = f"{self.project_id}__{self.revision}{'__' + self.variant if self.variant else ''}"
        slug = _sanitize(_SLUG_STRIP.sub("", readable.lower()))[:40] or "design"
        payload = canonical_json(
            {key: (value.casefold() if isinstance(value, str) else None)
             for key, value in self._four_tuple().items()}
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
        return f"{slug}-{digest}"

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": IDENTITY_SCHEMA,
            "project_id": self.project_id,
            "board_id": self.board_id,
            "revision": self.revision,
            "variant": self.variant,
            "design_id": self.design_id,
        }

    @staticmethod
    def from_json(data: dict[str, Any]) -> "ProjectIdentity | None":
        """从清单对象还原；`data` 为空或未含身份时返回 None（旧清单兼容）。"""

        if not data:
            return None
        project = data.get("project_id")
        board = data.get("board_id")
        revision = data.get("revision")
        if project is None and board is None and revision is None:
            return None
        if not (project and board and revision):
            raise IdentityError(
                "IDENTITY_INCOMPLETE",
                "清单中的身份不完整：需要 project_id / board_id / revision 三者齐全",
            )
        return ProjectIdentity(project, board, revision, data.get("variant"))

    # ------------------------------------------------- 从命令行参数构造

    @staticmethod
    def from_args(args: Any) -> "ProjectIdentity | None":
        """按"全给或全不给"的规则从 CLI 参数构造。

        只给一部分属于**配置错误**：此时若静默回退到 `ROOT_DRAWING`，
        两次不同 version 的解析就可能悄悄落到同一个目录，正是 A8 要禁止的混算。
        """

        values = {
            "project_id": getattr(args, "project_id", None),
            "board_id": getattr(args, "board_id", None),
            "revision": getattr(args, "revision", None),
            "variant": getattr(args, "variant", None),
        }
        supplied = {key: value for key, value in values.items() if value}
        if not supplied:
            return None
        missing = [key for key in ("project_id", "board_id", "revision") if key not in supplied]
        if missing:
            raise IdentityError(
                "IDENTITY_INCOMPLETE",
                "工程身份必须完整提供，缺少：" + "、".join(missing)
                + "（variant 可省略）。不完整时不允许回退到自动推断，否则不同版本会混算。",
            )
        return ProjectIdentity(
            project_id=supplied["project_id"],
            board_id=supplied["board_id"],
            revision=supplied["revision"],
            variant=supplied.get("variant"),
        )


def snapshot_id(
    identity: ProjectIdentity | None,
    sources: Iterable[Any],
    data_dir: Any,
) -> str:
    """输入快照指纹：`sha256(身份 + 角色 + 内容哈希)`。

    * **路径不参与**（同 `workspace.content_digest`）：工程搬到别处仍是同一快照；
    * 角色参与：防止两个文件被互换后指纹不变；
    * 身份参与：同一份内容在"不同 revision 名下"必须得到不同快照，否则无法区分版本。

    返回完整 64 位十六进制；展示用短形式见 `short_snapshot_id`。
    """

    from pathlib import Path

    from .workspace import content_digest

    root = Path(data_dir)
    identity_part = identity.isolation_key if identity is not None else "(unidentified)"
    digest = hashlib.sha256()
    digest.update(SNAPSHOT_SCHEMA.encode("utf-8"))
    digest.update(b"\0")
    digest.update(identity_part.encode("utf-8"))
    digest.update(b"\0")
    digest.update(content_digest(sources, root).encode("utf-8"))
    return digest.hexdigest()


def short_snapshot_id(value: str, length: int = 16) -> str:
    return value[:length]


def canonical_json(payload: Any) -> str:
    """规范化 JSON 文本：排序键 + 紧凑分隔符，用于"同一对象必须得到同一哈希"。"""

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
