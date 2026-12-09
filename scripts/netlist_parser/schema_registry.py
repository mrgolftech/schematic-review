"""schema 注册表：按 `$id` 加载 schema 文件，并把**跨文件 `$ref` 内联**后交给校验器。

为什么要这一层：`netlist_parser.validate` 按规格只支持文件内 `#/...` 引用（这样校验器可以
完全不依赖文件系统，也避免网络/路径注入）。而我们的 schema 之间有真实的复用关系
（`design-manifest` 引用 `hardbuddy/identity@1`），所以由本模块负责：

1. 按 `$id` 找到 `schemas/<a.b>@<n>.schema.json`；
2. 把形如 `{"$ref": "hardbuddy/identity@1"}` 的外部引用**递归内联**为本文件的
   `#/$defs/ref_<hash>`，并保留被引用文档的全部内容；
3. 交给 `validate(strict=True)` 校验——schema 是我们自己写的，出现未知关键字一定是笔误，
   应当在 CI 里立刻暴露，而不是静默忽略。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .validate import SchemaError, validate

def _schema_dir() -> Path:
    """schema 目录：**优先包内资源**，保证 pip 安装/wheel 后仍可用。

    早期实现按 `parents[3] / "schemas"` 定位——那是源码树布局，装成 wheel 后不存在，
    于是独立安装时 `available()` 为空、`load_schema()` 报 `SCHEMA_NOT_FOUND`（quota #59）。
    包内副本由 `scripts/sync_schemas.py` 从根目录真源生成，`test_schema_packaging` 强制两者字节一致。
    """

    try:
        from importlib.resources import files as resource_files

        packaged = Path(str(resource_files("netlist_parser") / "schemas"))
        if packaged.is_dir() and any(packaged.glob("*.schema.json")):
            return packaged
    except Exception:  # pragma: no cover - 资源接口在异常环境下退化
        pass
    # 兜底：源码树根目录（开发期若包内副本尚未同步）
    local = Path(__file__).resolve().parent / "schemas"
    return local if local.is_dir() else Path(__file__).resolve().parents[3] / "schemas"


SCHEMA_DIR = _schema_dir()
#: 仓库根目录的真源位置（仅测试与同步脚本使用）
REPO_SCHEMA_DIR = Path(__file__).resolve().parents[3] / "schemas"


class SchemaRegistryError(Exception):
    """schema 缺失或不可解析。schema 是契约，缺失必须让调用失败而不是跳过校验。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def schema_path(schema_id: str, root: Path | None = None) -> Path:
    """`hardbuddy/identity@1` → `<root>/hardbuddy.identity.schema.json`。"""

    if "@" not in schema_id:
        raise SchemaRegistryError("SCHEMA_ID_INVALID", f"schema id 缺少 @版本：{schema_id!r}")
    name, _, version = schema_id.partition("@")
    if not name or not version:
        raise SchemaRegistryError("SCHEMA_ID_INVALID", f"schema id 不合法：{schema_id!r}")
    base = (root or SCHEMA_DIR)
    return base / f"{name.replace('/', '.')}.{version}.schema.json"


def load_schema(schema_id: str, root: Path | None = None) -> dict[str, Any]:
    path = schema_path(schema_id, root)
    if not path.exists():
        raise SchemaRegistryError(
            "SCHEMA_NOT_FOUND",
            f"找不到 schema：{path}（id={schema_id}）。新增契约时必须同时提交 schema 文件。",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SchemaRegistryError("SCHEMA_INVALID_JSON", f"{path} 不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise SchemaRegistryError("SCHEMA_INVALID_JSON", f"{path} 顶层必须是对象")
    declared = payload.get("$id")
    if declared != schema_id:
        raise SchemaRegistryError(
            "SCHEMA_ID_MISMATCH",
            f"{path} 的 $id 是 {declared!r}，与文件名推导的 {schema_id!r} 不一致",
        )
    return payload


def _sanitize(key: str) -> str:
    return "ref_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _namespace(target_id: str) -> str:
    """给一份被引用文档分配**独立命名空间**。

    为什么必须命名空间化：不同文档里出现同名 `$defs` 是常态（例如都叫 `evidence`）。
    早期实现把被引用文档的 `$defs` 直接平铺到根上，结果"后合并的同名定义覆盖先前定义"，
    校验语义被悄悄改掉——合法数据被判错、错误数据被判对（quota #57）。
    """

    return "ns" + hashlib.sha256(target_id.encode("utf-8")).hexdigest()[:12]


def _prefix_local_refs(node: Any, prefix: str) -> Any:
    """把文档自己的本地引用改写到它的命名空间下。

    必须在"替换外部引用"**之前**执行：否则新生成的 `#/$defs/nsXXX` 会被再套一层前缀。
    """

    if isinstance(node, dict):
        ref = node.get("$ref")
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                out[key] = _rewrite_pointer(value, prefix)
            else:
                out[key] = _prefix_local_refs(value, prefix)
        return out
    if isinstance(node, list):
        return [_prefix_local_refs(item, prefix) for item in node]
    return node


def _rewrite_pointer(ref: str, prefix: str) -> str:
    for head in ("#/$defs/", "#/definitions/"):
        if ref.startswith(head):
            tail = ref[len(head):]
            return f"#/$defs/{prefix}__{tail}"
    return ref


def resolve(schema_id: str, root: Path | None = None) -> dict[str, Any]:
    """加载并内联全部外部引用，得到自包含 schema。

    规则：

    * 每份被引用的文档获得独立命名空间 `ns<hash>`，其 `$defs`/`definitions` 全部改名为
      `ns<hash>__<原名>`，文档内部的本地引用同步改写 → **同名定义不会互相覆盖**；
    * 外部 `$ref` 节点上的**同级关键字**（如 `description`、`minLength`、`allOf`）必须保留，
      不能被替换成光秃秃的一条 `$ref`（否则约束被静默丢弃）；
    * 同一输入必须产生同一份 schema（键名由 sha256 派生，遍历顺序固定）。
    """

    base = root or SCHEMA_DIR
    resolved_bodies: dict[str, dict[str, Any]] = {}
    collected_defs: dict[str, Any] = {}

    def walk(node: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and not ref.startswith("#"):
                prefix = resolve_target(ref, stack)
                # 保留同级约束：$ref 与其它关键字并列时两者都生效（2019-09 语义）
                merged = {key: walk(value, stack) for key, value in node.items() if key != "$ref"}
                merged["$ref"] = f"#/$defs/{prefix}"
                return merged
            return {key: walk(value, stack) for key, value in node.items()}
        if isinstance(node, list):
            return [walk(item, stack) for item in node]
        return node

    def resolve_target(target_id: str, stack: tuple[str, ...]) -> str:
        if target_id in stack:
            raise SchemaRegistryError(
                "SCHEMA_REF_CYCLE", "schema 外部引用成环：" + " -> ".join((*stack, target_id))
            )
        prefix = _namespace(target_id)
        if target_id in resolved_bodies:
            return prefix

        document = load_schema(target_id, base)
        nested = (*stack, target_id)

        body = {
            key: value
            for key, value in document.items()
            if key not in ("$defs", "definitions")
        }
        # 顺序很重要：先给本地引用加前缀，再替换外部引用
        body = _prefix_local_refs(body, prefix)
        body = walk(body, nested)

        own_defs: dict[str, Any] = {}
        for holder in ("$defs", "definitions"):
            for name, value in (document.get(holder) or {}).items():
                key = f"{prefix}__{name}"
                rewritten = _prefix_local_refs(value, prefix)
                own_defs[key] = walk(rewritten, nested)

        if prefix in resolved_bodies:  # pragma: no cover - 防御自变量递归
            raise SchemaRegistryError("SCHEMA_REF_CYCLE", f"重复解析 {target_id}")
        resolved_bodies[target_id] = body
        # 文档**主体**必须自己占一个键：外部 $ref 指向 #/$defs/<ns>，缺了就是悬空指针
        collected_defs[prefix] = body
        for key, value in own_defs.items():
            if key in collected_defs and collected_defs[key] != value:
                raise SchemaRegistryError(
                    "SCHEMA_DEFS_COLLISION", f"命名空间内定义冲突：{key}"
                )
            collected_defs[key] = value
        return prefix

    document = load_schema(schema_id, base)
    root_body = {
        key: value for key, value in document.items() if key not in ("$defs", "definitions")
    }
    root_body = walk(root_body, (schema_id,))

    root_defs: dict[str, Any] = {}
    for holder in ("$defs", "definitions"):
        for name, value in (document.get(holder) or {}).items():
            # 根文档自己的定义保持原名（它的本地引用已经是这个名字）
            root_defs[name] = walk(value, (schema_id,))

    merged = dict(collected_defs)
    for name, value in root_defs.items():
        if name in merged and merged[name] != value:
            raise SchemaRegistryError(
                "SCHEMA_DEFS_COLLISION",
                f"根文档定义 {name!r} 与内联文档的定义同名且不同内容；请改名后重试",
            )
        merged[name] = value
    if merged:
        root_body["$defs"] = merged
    return root_body


def validate_document(
    payload: Any,
    schema_id: str,
    root: Path | None = None,
    *,
    strict: bool = True,
) -> list[SchemaError]:
    """按 `schema_id` 校验一份文档，返回错误列表（空表示通过）。"""

    resolved = resolve(schema_id, root)
    return validate(payload, resolved, strict=strict)


def available(root: Path | None = None) -> list[str]:
    """列出仓库内所有 schema 的 `$id`（按文件名排序，输出稳定）。"""

    base = root or SCHEMA_DIR
    if not base.exists():
        return []
    ids: list[str] = []
    for path in sorted(base.glob("*.schema.json")):
        try:
            ids.append(str(json.loads(path.read_text(encoding="utf-8")).get("$id")))
        except (OSError, json.JSONDecodeError):
            ids.append(f"<invalid>{path.name}")
    return ids
