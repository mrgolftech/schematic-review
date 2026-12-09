"""统一响应信封（architecture.md §7.3）。

要求原文：统一响应必须包含 `schema_version`、`request_id`、`context`、`status`、`data`、
`diagnostics`、`evidence_refs`、`truncated`、`totals`；非正常响应提供稳定 `error_code`；
**禁止空输出伪装成功**。

迁移策略（architecture.md §11「保留现有 CLI 兼容」）：
信封通过 `--envelope` **显式开启**，默认仍输出旧结构，避免一次性破坏既有消费者与 180 项回归。
默认翻转应在适配层（DSH）接入并验证后再做，此处只保证契约本身可用且被测试覆盖。
"""

from __future__ import annotations

import uuid
from typing import Any, Iterable, Literal

RESPONSE_SCHEMA = "hardbuddy/response@1"

ResponseStatus = Literal["ok", "error", "blocked", "partial"]


def new_request_id(prefix: str = "req") -> str:
    """请求 ID：默认随机，允许调用方传入固定值以便复现。"""

    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _normalize_context(context: Any) -> dict[str, Any] | None:
    if context is None:
        return None
    if hasattr(context, "to_json"):
        return context.to_json()
    if isinstance(context, dict):
        return dict(context)
    raise TypeError(f"context 必须是 dict 或可序列化对象，收到 {type(context).__name__}")


def success(
    data: Any,
    *,
    request_id: str | None = None,
    context: Any = None,
    diagnostics: Iterable[Any] | None = None,
    evidence_refs: Iterable[Any] | None = None,
    truncated: bool = False,
    totals: dict[str, Any] | None = None,
    status: ResponseStatus = "ok",
) -> dict[str, Any]:
    """构造成功响应。

    `status` 允许 `partial`：部分完成但结果有效（例如查询被截断、部分对象未覆盖）。
    真正失败必须走 `failure()`，不得用 `success({})` 表示失败（禁止空输出伪装成功）。
    """

    if status not in ("ok", "partial"):
        raise ValueError(f"success 不接受 status={status!r}；失败请用 failure()")
    return {
        "schema_version": RESPONSE_SCHEMA,
        "request_id": request_id or new_request_id(),
        "status": status,
        "context": _normalize_context(context),
        "data": data,
        "diagnostics": list(diagnostics or []),
        "evidence_refs": list(evidence_refs or []),
        "truncated": bool(truncated),
        "totals": totals,
    }


def failure(
    error_code: str,
    message: str,
    *,
    request_id: str | None = None,
    context: Any = None,
    hint: str | None = None,
    diagnostics: Iterable[Any] | None = None,
    status: ResponseStatus = "error",
) -> dict[str, Any]:
    """构造失败响应。`error_code` 必填且必须是稳定标识（不要拼接自由文本）。"""

    if not error_code or not error_code.strip():
        raise ValueError("failure 必须给出稳定的 error_code")
    if status not in ("error", "blocked"):
        raise ValueError(f"failure 只接受 status=error/blocked，收到 {status!r}")
    return {
        "schema_version": RESPONSE_SCHEMA,
        "request_id": request_id or new_request_id(),
        "status": status,
        "context": _normalize_context(context),
        "data": None,
        "diagnostics": list(diagnostics or []),
        "evidence_refs": [],
        "truncated": False,
        "totals": None,
        "error_code": error_code,
        "error_message": message,
        "hint": hint,
    }


def is_envelope(payload: Any) -> bool:
    """判断一个对象是否已是信封（避免重复包裹）。"""

    return (
        isinstance(payload, dict)
        and payload.get("schema_version") == RESPONSE_SCHEMA
        and "status" in payload
        and "request_id" in payload
    )


def build_context(
    *,
    design_id: str | None = None,
    identity: Any = None,
    snapshot: str | None = None,
    data_dir: Any = None,
    workspace: Any = None,
) -> dict[str, Any]:
    """按 architecture.md §5 组装工程上下文。

    未提供身份时**明确写 null**，而不是省略字段——省略会让下游无法区分
    "这个版本的协议还没有该字段"与"这次调用没有绑定身份"。
    """

    context: dict[str, Any] = {
        "design_id": design_id,
        "project_id": None,
        "board_id": None,
        "revision": None,
        "variant": None,
        "snapshot_id": snapshot,
    }
    if identity is not None:
        context.update(
            {
                "project_id": identity.project_id,
                "board_id": identity.board_id,
                "revision": identity.revision,
                "variant": identity.variant,
                "design_id": design_id or identity.design_id,
            }
        )
    if data_dir is not None:
        context["data_dir"] = str(data_dir)
    if workspace is not None:
        context["workspace"] = str(workspace)
    return context
