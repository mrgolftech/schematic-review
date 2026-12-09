"""项目清单、锁定与模板（architecture.md §3.3、§7.1–§7.2；里程碑 A 的 A2/A5）。

三件事：

* `hardbuddy.yaml` **表达声明与选择**（读入并用 schema 校验）；
* `lock.yaml` **保存精确版本与哈希**（由清单 + 输入快照生成，不手改）；
* `templates/project/` 提供项目骨架，初始化时**只补缺失项、不覆盖已有文件**。

版本锁定的意义在于"同一 lock 必须复现同一结果"：因此 lock 里写的是内容哈希与精确版本，
而不是"最新版"。生成 lock 后不改旧文件；需要升级就再生成一份新 lock。

**YAML 输出策略**：lock 由本模块序列化为 YAML 块样式（我们自己产生的值类型受控：
dict/list/str/int/bool/None），不引入第三方 YAML 库。字符串一律加双引号并转义，
避免 `yes/no/on/null` 这类 YAML 隐式类型把"版本号字符串"读成布尔值。

**已知取舍（待人工确认，见 docs/open_questions.md）**：`hardbuddy.yaml` 不写 `snapshot_id`——
快照随输入内容变化，写进"声明文件"会让人误以为它也是手工维护的字段；它只出现在 lock 里。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config.miniyaml import MiniYamlError, load as yaml_load
from .identity import IdentityError, ProjectIdentity, snapshot_id

PROJECT_SCHEMA = "hardbuddy/project@1"
LOCK_SCHEMA = "hardbuddy/lock@1"
PROJECT_FILE = "hardbuddy.yaml"
LOCK_FILE = ".hardbuddy/lock.yaml"

#: 项目骨架：目录 -> 说明。只创建目录与 .gitkeep 之外的占位说明，不预置业务内容。
TEMPLATE_DIRS: tuple[tuple[str, str], ...] = (
    ("requirements/sources", "原始需求文档；登记后不可原地改写"),
    ("design/modules", "模块设计说明"),
    ("design/interfaces", "接口契约"),
    ("design/constraints", "项目约束，绑定需求/模块/工况/版本"),
    ("design/decisions", "方案与基线变更理由"),
    ("inputs", "按 <revision>/ 组织的只读输入快照"),
    ("knowledge/documents", "客户规范、定制器件手册等专有资料"),
    ("knowledge/notes", "项目内知识笔记"),
    ("knowledge/components", "项目内器件包"),
    ("rules", "项目规则与评审要素"),
    ("skills", "少量项目专用流程（不复制全部共享 Skills）"),
    ("reports", "指定 run 的发布副本，不作检查真源"),
    (".hardbuddy/manifests", "不可变输入与资料快照"),
    (".hardbuddy/cache", "唯一可无损丢弃的区域"),
    (".hardbuddy/runs", "运行记录"),
    (".hardbuddy/findings", "发现事件、豁免与当前状态投影"),
)


class ProjectError(ValueError):
    """清单不合规。必须显式报错——清单错会导致后续检查作用域错。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class YamlEmitError(ProjectError):
    """要写出的值超出"本仓库 YAML 子集"的可读范围。

    原则：**写入器不得生成自己读不回来的数据**。宁可在这里明确拒绝，
    也不要写出一个"看起来成功、回读却变形"的文件（quota #60）。
    """


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ProjectManifest:
    """`hardbuddy.yaml` 的内存表示。"""

    project_id: str
    board_id: str
    revision: str
    variant: str | None = None
    toolchain: dict[str, Any] = field(default_factory=dict)
    packages: list[dict[str, Any]] = field(default_factory=list)
    requirements: str | None = None
    rules: str | None = None
    review_profile: str | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    schema_version: str = PROJECT_SCHEMA
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def identity(self) -> ProjectIdentity:
        try:
            return ProjectIdentity(self.project_id, self.board_id, self.revision, self.variant)
        except IdentityError as exc:
            raise ProjectError(exc.code, exc.message) from exc

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "board_id": self.board_id,
            "revision": self.revision,
            "variant": self.variant,
            "toolchain": dict(self.toolchain),
            "packages": [dict(item) for item in self.packages],
            "inputs": dict(self.inputs),
        }
        if self.requirements:
            payload["requirements"] = self.requirements
        if self.rules:
            payload["rules"] = self.rules
        if self.review_profile:
            payload["review_profile"] = self.review_profile
        payload.update(self.extra)
        return payload

    @staticmethod
    def from_mapping(data: dict[str, Any], *, source: str = PROJECT_FILE) -> "ProjectManifest":
        if not isinstance(data, dict):
            raise ProjectError("PROJECT_NOT_MAPPING", f"{source} 顶层必须是映射，实际是 {type(data).__name__}")
        version = data.get("schema_version")
        if version != PROJECT_SCHEMA:
            raise ProjectError(
                "PROJECT_SCHEMA_MISMATCH",
                f"{source} 的 schema_version 必须是 {PROJECT_SCHEMA!r}，实际是 {version!r}",
            )
        missing = [key for key in ("project_id", "board_id", "revision") if not data.get(key)]
        if missing:
            raise ProjectError(
                "PROJECT_MISSING_FIELDS",
                f"{source} 缺少必填字段：" + "、".join(missing),
            )
        known = {
            "schema_version", "project_id", "board_id", "revision", "variant",
            "toolchain", "packages", "requirements", "rules", "review_profile", "inputs",
        }
        manifest = ProjectManifest(
            project_id=str(data["project_id"]),
            board_id=str(data["board_id"]),
            revision=str(data["revision"]),
            variant=str(data["variant"]) if data.get("variant") else None,
            toolchain=dict(data.get("toolchain") or {}),
            packages=[dict(item) for item in (data.get("packages") or [])],
            requirements=data.get("requirements"),
            rules=data.get("rules"),
            review_profile=data.get("review_profile"),
            inputs=dict(data.get("inputs") or {}),
            extra={key: value for key, value in data.items() if key not in known},
        )
        manifest.identity  # 触发身份合法性校验（非法片段在此报错）
        if not isinstance(manifest.packages, list):
            raise ProjectError("PROJECT_INVALID", "packages 必须是列表")
        for item in manifest.packages:
            if not item.get("id") or not item.get("version"):
                raise ProjectError("PROJECT_INVALID", f"packages 每项必须含 id 与 version：{item!r}")
        return manifest


def load_project(path: Path | str) -> ProjectManifest:
    """读取并**先用 schema 校验原始 mapping**，再构造对象。

    为什么顺序不能颠倒：`from_mapping` 会做类型转换（`dict(...)`、`str(...)`），
    非法类型要么被悄悄"纠正"，要么在转换时抛出未封装异常。实测曾出现
    `inputs.schematic: 123` 被 `project-check` 判为通过、而同一文件交给
    `schema-check` 却失败——两条校验路径给出矛盾结论（quota #58）。

    现在：schema 是唯一判据，构造阶段只做"已确认合法"的转换，且任何异常都包装成 ProjectError。
    """

    path = Path(path)
    if not path.exists():
        raise ProjectError("PROJECT_FILE_MISSING", f"找不到项目入口清单：{path}")
    try:
        data = yaml_load(path)
    except MiniYamlError as exc:
        raise ProjectError("PROJECT_YAML_INVALID", f"{path} 解析失败：{exc}") from exc
    if data is None:
        raise ProjectError("PROJECT_EMPTY", f"{path} 是空文件；项目入口清单不能为空")
    if not isinstance(data, dict):
        raise ProjectError(
            "PROJECT_NOT_MAPPING", f"{path} 顶层必须是映射，实际是 {type(data).__name__}"
        )

    from .schema_registry import SchemaRegistryError, validate_document

    try:
        errors = validate_document(data, PROJECT_SCHEMA)
    except SchemaRegistryError as exc:  # pragma: no cover - schema 缺失属构建问题
        raise ProjectError(exc.code, exc.message) from exc
    if errors:
        detail = "；".join(
            f"{error.path or '<root>'}: {error.code} {error.message}" for error in errors[:10]
        )
        raise ProjectError("PROJECT_SCHEMA_INVALID", f"{path} 未通过 schema 校验：{detail}")

    try:
        return ProjectManifest.from_mapping(data, source=str(path))
    except ProjectError:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        raise ProjectError("PROJECT_INVALID", f"{path} 字段类型不合法：{exc}") from exc


# ---------------------------------------------------------------- YAML 输出


def dump_yaml(value: Any, *, indent: int = 0) -> str:
    """把受控取值序列化成块样式 YAML。

    **所有字符串加双引号**：版本号 `1.0`、修订名 `on`、`null` 之类会被 YAML 隐式类型化，
    加引号后在任何解析器里都保持字符串，符合"锁定的精确版本不得被重新解释"。
    """

    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return "{}\n"
        lines: list[str] = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                if not item:  # 空容器必须写成字面量，不能走 _scalar 变成带引号的字符串
                    lines.append(f"{pad}{_key(key)}: {'{}' if isinstance(item, dict) else '[]'}")
                else:
                    lines.append(f"{pad}{_key(key)}:")
                    lines.append(dump_yaml(item, indent=indent + 1).rstrip("\n"))
            else:
                lines.append(f"{pad}{_key(key)}: {_scalar(item)}")
        return "\n".join(lines) + "\n"
    if isinstance(value, list):
        if not value:
            return "[]\n"
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                first, *rest = list(item.items())
                key, val = first
                lines.append(f"{pad}- {_key(key)}:{_inline(val, indent + 2)}")
                for key, val in rest:
                    lines.append(f"{pad}  {_key(key)}:{_inline(val, indent + 2)}")
            elif isinstance(item, (list, dict)):
                # 序列里再放序列/空映射：用单行流式表示（JSON 是合法 YAML flow），
                # 比缩进式 `- -` 更不容易和缩进错误混淆。
                lines.append(f"{pad}- {_flow(item)}")
            else:
                lines.append(f"{pad}- {_scalar(item)}")
        return "\n".join(lines) + "\n"
    return f"{pad}{_scalar(value)}\n"


def _flow(value: Any) -> str:
    """流式表示（单行 JSON）：合法 YAML，且本仓库 miniyaml 支持解析。

    JSON 会为控制字符生成 `\\b`/`\\f`/`\\uXXXX`，而 miniyaml 不接受这些转义。
    因此先做一次可读性检查：含控制字符或非有限数值的容器直接拒绝，
    而不是写出一份自己读不回来的文件。
    """

    _assert_flow_readable(value)
    return json.dumps(value, ensure_ascii=False)


def _assert_flow_readable(value: Any) -> None:
    if isinstance(value, str):
        _check_readable(value)
        return
    # YAML 的键只能是字符串；int/float/bool 键写出去会变成 "1"/"1.5"/"true"，
    # 读回来类型就变了——自己读不回来的数据不许写（复核 N4）。
    if isinstance(value, (bytes, bytearray)):
        raise YamlEmitError(
            "YAML_UNSUPPORTED_VALUE", f"不支持写出 bytes：{bytes(value)[:32]!r}"
        )
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        raise YamlEmitError("YAML_NONFINITE_NUMBER", f"不支持写出非有限数值：{value!r}")
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_key(key)
            _assert_flow_readable(item)
        return
    if isinstance(value, list):
        for item in value:
            _assert_flow_readable(item)


def _inline(value: Any, indent: int) -> str:
    """块内联值：空容器写字面量，非空容器换行缩进，标量加引号。"""

    if isinstance(value, (dict, list)):
        if not value:
            return " {}" if isinstance(value, dict) else " []"
        return "\n" + dump_yaml(value, indent=indent).rstrip("\n")
    return " " + _scalar(value)


#: 可以不加引号的键：与 miniyaml 的裸标量规则一致
_KEY_SAFE = re.compile(r"^[A-Za-z0-9_.-]+$")
#: 单/双引号字符串允许出现的控制字符（与 miniyaml 支持的转义集合对齐）
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _check_readable(text: str) -> None:
    """拒绝 miniyaml 读不回来的字符。

    解析器只实现 `\\"` `\\n` `\\r` `\\t` `\\\\` `\\/` 这几种转义；
    其它控制字符（`\\b`、`\\f`、`\\u0000` 等）写出去就回不来，必须在这里拦住。
    """

    for char in text:
        if char < " " and char not in ("\n", "\r", "\t"):
            raise YamlEmitError(
                "YAML_UNSUPPORTED_CHAR",
                f"字符串含无法在 YAML 子集中转义的字符 U+{ord(char):04X}；请先清洗数据",
            )


def _assert_key(key: Any) -> str:
    """键必须是字符串。

    修复前 `_key` 用 `str(key)` 兜底：`{1: "x"}` 写成 `1: "x"`、读回来变成
    `{"1": "x"}`，静默改变类型（复核 N4）。`bytes` 同理（`b"abc"` → `"b'abc'"`）。
    """

    if not isinstance(key, str):
        raise YamlEmitError(
            "YAML_UNSUPPORTED_KEY",
            f"YAML 键必须是字符串，实际是 {type(key).__name__}：{key!r}",
        )
    return key


def _key(key: Any) -> str:
    """键名：不安全时加引号（含 `:`、空格、中文等裸写会被误解析）。"""

    text = _assert_key(key)
    _check_readable(text)
    if _KEY_SAFE.match(text):
        return text
    return _quote(text)


def _quote(text: str) -> str:
    escaped = "".join(_ESCAPES.get(char, char) for char in text)
    return f'"{escaped}"'


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, (bytes, bytearray)):
        raise YamlEmitError(
            "YAML_UNSUPPORTED_VALUE", f"不支持写出 bytes：{bytes(value)[:32]!r}"
        )
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise YamlEmitError("YAML_NONFINITE_NUMBER", f"不支持写出非有限数值：{value!r}")
        return repr(value)
    if isinstance(value, int):
        return str(value)
    text = str(value)
    _check_readable(text)
    return _quote(text)


# ---------------------------------------------------------------- 锁定


def build_lock(
    manifest: ProjectManifest,
    sources: list[Any],
    data_dir: Path | str,
    *,
    hardbuddy_version: str,
    tool_versions: dict[str, str] | None = None,
    schema_versions: dict[str, str] | None = None,
    skill_versions: dict[str, str] | None = None,
    package_versions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """生成 lock 内容。`snapshot_id` 由身份 + 输入内容决定（不含路径）。"""

    from hashlib import sha256

    data_dir = Path(data_dir)
    identity = manifest.identity
    entries: list[dict[str, Any]] = []
    for source in sorted(sources, key=lambda item: (item.role, str(item.path))):
        try:
            raw = source.path.read_bytes()
            digest = sha256(raw).hexdigest()
            size: int | None = len(raw)
        except OSError:
            digest, size = "MISSING", None
        try:
            relative = source.path.resolve().relative_to(data_dir.resolve()).as_posix()
        except ValueError:
            relative = source.path.resolve().as_posix()
        entries.append(
            {"role": source.role, "relative_path": relative, "bytes": size, "sha256": digest}
        )

    return {
        "schema_version": LOCK_SCHEMA,
        "locked_at": _now(),
        "project": {
            "project_id": identity.project_id,
            "board_id": identity.board_id,
            "revision": identity.revision,
            "variant": identity.variant,
            "snapshot_id": snapshot_id(identity, sources, data_dir),
        },
        "tools": {
            "hardbuddy_version": hardbuddy_version,
            "python": (tool_versions or {}).get("python", ""),
            "schemas": dict(schema_versions or {}),
            "skills": dict(skill_versions or {}),
            "packages": dict(package_versions or {}),
        },
        "inputs": entries,
    }


def write_lock(path: Path | str, lock: dict[str, Any]) -> Path:
    """写 lock 文件。锁定的意义是"不再变"：已存在时**拒绝覆盖**，要求显式换路径。"""

    path = Path(path)
    if path.exists():
        raise ProjectError(
            "LOCK_ALREADY_EXISTS",
            f"{path} 已存在；锁定文件不应被覆盖（否则旧 run 无法复现）。"
            "如需升级请生成新的 lock 文件并显式引用。",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(dump_yaml(lock))
    return path


def lock_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / LOCK_FILE


# ---------------------------------------------------------------- 模板


def init_project(
    project_dir: Path | str,
    manifest: ProjectManifest,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """初始化项目骨架：**只补缺失项，不覆盖已有文件**（architecture.md §7.1 第 4 步）。

    返回做了什么（created / skipped），让调用方能把"已存在故跳过"如实报出来，
    而不是静默成功。
    """

    project_dir = Path(project_dir)
    created: list[str] = []
    skipped: list[str] = []

    for relative, note in TEMPLATE_DIRS:
        target = project_dir / relative
        if target.exists():
            skipped.append(relative)
            continue
        target.mkdir(parents=True, exist_ok=True)
        created.append(relative)
        # 用 README 说明用途，而不是 .gitkeep 空文件：空目录会让人猜它是干什么的
        readme = target / "README.md"
        if not readme.exists():
            with readme.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(f"# {relative}\n\n{note}\n")

    manifest_path = project_dir / PROJECT_FILE
    if manifest_path.exists() and not overwrite:
        skipped.append(PROJECT_FILE)
    else:
        data = manifest.to_json()
        with manifest_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(dump_yaml(data))
        created.append(PROJECT_FILE)

    return {
        "project_dir": str(project_dir),
        "created": created,
        "skipped": skipped,
        "identity": manifest.identity.to_json(),
    }


def read_lock(path: Path | str) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        raise ProjectError("LOCK_MISSING", f"找不到锁定文件：{path}")
    try:
        data = yaml_load(path)
    except MiniYamlError as exc:
        raise ProjectError("LOCK_YAML_INVALID", f"{path} 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ProjectError("LOCK_INVALID", f"{path} 顶层必须是映射")
    if data.get("schema_version") != LOCK_SCHEMA:
        raise ProjectError(
            "LOCK_SCHEMA_MISMATCH",
            f"{path} 的 schema_version 必须是 {LOCK_SCHEMA!r}，实际是 {data.get('schema_version')!r}",
        )
    return data


def dump_json(payload: Any) -> str:
    """调试用：与 YAML 输出等价的 JSON 表示（便于在测试里断言）。"""

    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
