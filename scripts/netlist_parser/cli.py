"""netlist_parser 命令行入口。

约定：

* 所有查询命令默认输出 JSON；``--format text`` 给出精简的人类可读摘要。
* ``parse`` 会写出 ``outputs/<design_id>/`` 下的交付物；
  其余查询命令优先读取该目录中已解析的 ``circuit.json``，
  也可以用 ``--data`` 直接对原始工程目录即时解析。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, write_json, write_text
from .inventory import build_inventory
from .loader import DataFiles, discover, peek_design_id
from .model.circuit_graph import CircuitGraph
from .model.schema import Design
from .model.serde import SchemaVersionError, design_from_json
from .identity import IdentityError, ProjectIdentity, short_snapshot_id, snapshot_id
from .workspace import (
    SourceFile,
    Workspace,
    WorkspaceError,
    content_digest,
    fast_signature,
)

PACKAGE_ROOT = (
    Path(__file__).resolve().parents[2]
    if (Path(__file__).resolve().parents[2] / "pyproject.toml").exists()
    else Path.cwd()
)  # netlist_parser/
DEFAULT_OUTPUTS = PACKAGE_ROOT / "outputs"
DEFAULT_DATA_DIRS = (str(PACKAGE_ROOT.parent / "case"), str(PACKAGE_ROOT.parent / "cade"), "case", "cade")


# ---------------------------------------------------------------- 工具


def _reconfigure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - 平台差异
        pass


#: 当前请求的 args。设成模块级是为了让**所有** `_error()` 调用点都能遵守 `--envelope`，
#: 而不必在 57 个调用点上逐个补参数（漏一个就会出现"stdout 空、stderr 旧格式"）。
#: `main()` 与 `serve` 的每条请求都会设置它。
_CURRENT_ARGS: argparse.Namespace | None = None


def _emit(
    data: Any,
    args: argparse.Namespace,
    text: str | None = None,
    envelope_status: str = "ok",
) -> int:
    envelope = bool(getattr(args, "envelope", False))
    out_path = getattr(args, "out", None)
    if args.format == "json" or out_path:
        payload_data = data
        if envelope:
            from .envelope import success

            payload_data = success(
                data,
                request_id=getattr(args, "request_id", None),
                context=_context_of(args),
                truncated=bool(isinstance(data, dict) and data.get("truncated")),
                diagnostics=data.get("diagnostics") if isinstance(data, dict) else None,
                status="partial" if envelope_status == "partial" else "ok",
            )
        payload = json.dumps(payload_data, ensure_ascii=False, indent=2)
        if out_path:
            path = Path(out_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text(path, payload)
            print(f"已写出 {path}（{len(payload)} 字节）")
        else:
            print(payload)
        if out_path and args.format == "text" and text:
            print(text)
        return 0
    print(text if text else json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _context_of(args: argparse.Namespace) -> dict[str, Any] | None:
    """信封 context：由 `_get_design` 装载时挂在 args 上，未装载则为 None。"""

    return getattr(args, "_context", None)


def _error(
    message: str,
    hint: str | None = None,
    code: int = 2,
    error_code: str | None = None,
    args: argparse.Namespace | None = None,
    write_out: bool = True,
) -> int:
    """失败响应。

    `--envelope` 开启时向 **stdout** 输出带稳定 `error_code` 的结构化失败响应；
    否则保持旧行为（stderr + 纯文本 JSON），以免破坏既有脚本。

    `--out` 与成功路径**对称**：给了 `--out` 就把失败响应也写进该文件（并打印一行
    "已写出"），否则 stdout/stderr 行为不变。修复前失败路径完全忽略 `--out`，
    导致"成功有文件、失败没文件"，脚本拿不到失败原因（复核 N1）。
    """

    args = args if args is not None else _CURRENT_ARGS
    out_path = getattr(args, "out", None) if args is not None else None
    if not write_out:
        # 受保护路径（例如与锁文件同路）：绝不能把失败响应写进去覆盖原件（复核 N1 × #3）
        out_path = None
    if args is not None and getattr(args, "envelope", False):
        from .envelope import failure

        payload = failure(
            error_code or "UNSPECIFIED_ERROR",
            message,
            request_id=getattr(args, "request_id", None),
            context=_context_of(args),
            hint=hint,
        )
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if out_path:
            path = Path(out_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text(path, text)
            print(f"已写出 {path}（{len(text)} 字节）")
        else:
            print(text)
        return code
    text = json.dumps(
        {"error": message, "hint": hint, "error_code": error_code}, ensure_ascii=False, indent=2
    )
    if out_path:
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text(path, text)
        print(f"已写出 {path}（{len(text)} 字节）")
    else:
        print(text, file=sys.stderr)
    return code


# ---------------------------------------------------------------- 设计装载


def _outputs_dir(args: argparse.Namespace) -> Path:
    return Path(args.outputs).resolve() if getattr(args, "outputs", None) else DEFAULT_OUTPUTS


def _default_data_dir() -> Path | None:
    for candidate in DEFAULT_DATA_DIRS:
        path = (PACKAGE_ROOT / candidate).resolve()
        if path.exists():
            return path
    return None


def _load_files(args: argparse.Namespace) -> DataFiles | None:
    data_dir = Path(args.data).resolve() if args.data else _default_data_dir()
    if data_dir is None or not data_dir.exists():
        return None
    return discover(
        data_dir,
        netlist_dir=getattr(args, "netlist_dir", None),
        xml=getattr(args, "xml", None),
        bom=getattr(args, "bom", None),
    )


def _list_design_dirs(outputs: Path) -> list[Path]:
    if not outputs.exists():
        return []
    dirs = [d for d in outputs.iterdir() if d.is_dir() and (d / "circuit.json").exists()]
    return sorted(dirs, key=lambda d: (d / "circuit.json").stat().st_mtime, reverse=True)


def _load_cached_design(args: argparse.Namespace) -> Design | None:
    """按设计清单挑选并加载缓存。

    默认设计由**清单 `updated_at`** 派生（`Workspace.resolve_default`），
    而不是 `circuit.json` 的 mtime——文件时间戳不能代表"哪个设计是当前目标"（design.md §4.3）。
    旧布局（无 `design.json` 清单）仍按 mtime 兜底，保证向后兼容。
    """

    workspace = _workspace(args)
    design_id = getattr(args, "design_id", None) or workspace.resolve_default()
    if design_id:
        return _memory_load(workspace.cache_path(design_id))
    dirs = _list_design_dirs(_outputs_dir(args))
    if not dirs:
        return None
    return _memory_load(dirs[0] / "circuit.json")


def _parse_now(
    files: DataFiles,
    args: argparse.Namespace,
    identity: "ProjectIdentity | None" = None,
) -> Design:
    from .parsers.pst_parser import parse_design

    if identity is None:
        identity = ProjectIdentity.from_args(args)
    design = parse_design(
        files.netlist,
        files.parts,
        files.chip,
        design_id=identity.design_id if identity is not None else getattr(args, "design_id", None),
    )
    if files.xml and not getattr(args, "no_xml", False):
        from .parsers.fusion import fuse_xml
        from .parsers.xml_parser import parse_orcad_xml

        xml = parse_orcad_xml(files.xml)
        fuse_xml(design, xml)
    elif files.xml:
        design.add_issue("info", "xml_skipped", "按参数要求跳过 XML 解析（--no-xml）")
    if files.bom and not getattr(args, "no_bom", False):
        from .parsers.bom_parser import link_bom_to_design, parse_bom

        bom_result = parse_bom(files.bom)
        design.bom_lines = bom_result.lines
        link_bom_to_design(bom_result.lines, set(design.components))
        design.statistics["bom"] = bom_result.to_json()
        for diagnostic in bom_result.diagnostics:
            design.add_issue("warning", "bom_diagnostic", diagnostic)
    return design


def _workspace(args: argparse.Namespace) -> Workspace:
    return Workspace(_outputs_dir(args))


def _sources_of(files: DataFiles) -> list[SourceFile]:
    """参与设计身份的源文件（只含真实存在的）。"""

    pairs = (
        ("netlist", files.netlist),
        ("parts", files.parts),
        ("chip", files.chip),
        ("xml", files.xml),
        ("bom", files.bom),
    )
    return [SourceFile(role=role, path=path) for role, path in pairs if path is not None]


def _load_design_from(path: Path) -> Design | None:
    if not path.exists():
        return None
    try:
        return design_from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, SchemaVersionError):
        return None


# 常驻模式（`serve`）用的内存缓存。只缓存**从磁盘缓存文件**反序列化的对象，
# 绝不缓存 `_parse_now` 的结果——避免解析期副作用（statistics/issues）跨请求泄漏。
# 键为缓存文件路径，值为 (mtime_ns, size, Design)：文件一变即失效。
_MEMORY: dict[str, tuple[tuple[int, int], Design]] = {}


def _memory_load(path: Path) -> Design | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    stamp = (stat.st_mtime_ns, stat.st_size)
    hit = _MEMORY.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    design = _load_design_from(path)
    if design is not None:
        _MEMORY[key] = (stamp, design)
    return design


def _save_cache(
    workspace: Workspace,
    design: Design,
    files: DataFiles,
    sources: list[SourceFile],
    identity: ProjectIdentity | None = None,
) -> str:
    """写缓存产物 + 设计清单（幂等）。返回本次的 snapshot_id。"""

    workspace.ensure()
    snapshot = snapshot_id(identity, sources, files.data_dir)
    write_json(workspace.cache_path(design.design_id), design.to_json(), indent=1)
    workspace.write_manifest(
        design.design_id,
        data_dir=files.data_dir,
        sources=sources,
        root_drawing=design.statistics.get("root_drawing"),
        fast_sig=fast_signature(sources, files.data_dir),
        content_digest_value=content_digest(sources, files.data_dir),
        identity=identity.to_json() if identity is not None else None,
        snapshot=snapshot,
        extra={"statistics": {"components": design.statistics.get("components")}},
    )
    return snapshot


def _get_design(args: argparse.Namespace, allow_parse: bool = True) -> tuple[Design | None, int]:
    if getattr(args, "data", None):
        files = _load_files(args)
        if files is None:
            return None, _error("未能定位工程数据目录", "请用 --data 指定包含 PST 网表的目录", error_code="DATA_DIR_NOT_FOUND")
        if not files.dat_triplet_complete:
            return None, _error(
                "PST 网表不完整，缺少 pstxnet.dat 或 pstxprt.dat",
                "; ".join(files.diagnostics) or None, error_code="PST_INCOMPLETE",
            )
        if not allow_parse:
            return None, _error("该命令不支持 --data 即时解析", error_code="DATA_PARSE_UNSUPPORTED")

        # ---- 工程身份（architecture.md §5 / A6）：全给或全不给，禁止猜
        try:
            identity, explicit_id = _identity_and_explicit_id(args)
        except IdentityError as exc:
            return None, _error(exc.message, None, error_code=exc.code, args=args)
        # 大小写别名按已登记身份处理，避免同一目录出现两个"真名"（复核 N2）
        identity = _canonical_identity(args, identity)

        # ---- 缓存路径（design.md §4.4）：命中则省掉 440ms 解析
        workspace = _workspace(args)
        sources = _sources_of(files)
        if identity is not None:
            # 身份存在时 design_id **由身份派生**，从而 revision/variant 天然隔离（A8）
            design_id = identity.design_id
        else:
            design_id = (
                explicit_id
                or peek_design_id(files.parts)
                or (files.netlist.stem if files.netlist else None)
            )
        if design_id:
            try:
                decision = workspace.check_cache(
                    design_id,
                    sources,
                    files.data_dir,
                    force=getattr(args, "refresh", False),
                )
            except WorkspaceError as exc:
                return None, _error(f"[{exc.code}] {exc.message}", error_code=exc.code)
            if decision.action == "collision":
                return None, _error(
                    "[DESIGN_ID_COLLISION] 拒绝覆盖不同内容的设计",
                    decision.reason
                    + "；确认输入变化符合预期后加 --refresh 重建（--design-id 不能用于绑定身份的工程）",
                    error_code="DESIGN_ID_COLLISION",
                )
            if decision.is_hit:
                cached = _memory_load(workspace.cache_path(design_id))
                if cached is not None:
                    if getattr(args, "trace_cache", False):
                        print(f"[cache] {decision.action}: {decision.reason}", file=sys.stderr)
                    _bind_context(
                        args,
                        design_id=design_id,
                        identity=identity,
                        snapshot=(decision.manifest or {}).get("snapshot_id"),
                        data_dir=files.data_dir,
                        workspace=workspace.root,
                    )
                    return cached, 0

        design = _parse_now(files, args, identity)
        try:
            snapshot = _save_cache(workspace, design, files, sources, identity=identity)
        except WorkspaceError as exc:
            return None, _error(f"[{exc.code}] {exc.message}", error_code=exc.code, args=args)
        _bind_context(
            args,
            design_id=design.design_id,
            identity=identity,
            snapshot=snapshot,
            data_dir=files.data_dir,
            workspace=workspace.root,
        )
        return design, 0
    # ---- 缓存路径：与解析路径**同样**先解析并校验身份，禁止回退到"默认项目"。
    # 曾出现的缺陷：只给 --project-id 查询时，这里忽略了身份，返回了"最近更新"的另一个项目
    # （quota #55）。身份一旦提供，就只允许读它派生的目录；找不到即报错。
    try:
        identity, explicit_id = _identity_and_explicit_id(args)
    except IdentityError as exc:
        return None, _error(exc.message, None, error_code=exc.code, args=args)

    if identity is not None:
        workspace = _workspace(args)
        design_id = identity.design_id
        try:
            manifest = workspace.read_manifest(design_id)
        except WorkspaceError as exc:
            return None, _error(exc.message, error_code=exc.code, args=args)
        if manifest is None:
            return None, _error(
                f"工作空间中没有与身份匹配的设计：{design_id}",
                "先用同一身份执行 parse，或检查 --project-id/--board-id/--revision 是否写错",
                error_code="NO_SUCH_DESIGN",
                args=args,
            )
        stored = ProjectIdentity.from_json(manifest.get("identity") or {})
        if stored is None:
            return None, _error(
                f"设计 {design_id} 的清单没有记录工程身份，无法确认它就是目标项目",
                "该目录来自旧版本或未绑定身份的解析；请用当前身份重新 parse",
                error_code="IDENTITY_MISSING_IN_MANIFEST",
                args=args,
            )
        if stored != identity:
            return None, _error(
                "清单中的工程身份与请求不一致："
                f"清单={stored.isolation_key}，请求={identity.isolation_key}",
                "身份按 project-id/board-id/revision/variant 精确比对（Q14：仅大小写不同也算不同）；"
                "清单登记的是首次 parse 的身份，不会被别名改写",
                error_code="IDENTITY_MISMATCH",
                args=args,
            )
        design = _memory_load(workspace.cache_path(design_id))
        if design is None:
            return None, _error(
                f"设计 {design_id} 的缓存不可用（文件缺失或损坏）",
                "用同一身份重新执行 parse",
                error_code="NO_CACHED_DESIGN",
                args=args,
            )
        _bind_context(
            args,
            design_id=design_id,
            identity=identity,
            snapshot=manifest.get("snapshot_id"),
            workspace=workspace.root,
        )
        return design, 0

    # ---- 未提供身份：保持旧行为（--design-id 或"最近更新"的默认设计）
    try:
        design = _load_cached_design(args)
    except SchemaVersionError as exc:
        return None, _error(str(exc), "请重新执行 parse", error_code="SCHEMA_VERSION_MISMATCH", args=args)
    if design is None:
        return None, _error(
            "没有已解析的设计缓存",
            "先执行：python -m netlist_parser.cli parse --data ../case",
            error_code="NO_CACHED_DESIGN",
            args=args,
        )
    _bind_context_from_manifest(args, design.design_id)
    return design, 0


def _identity_and_explicit_id(
    args: argparse.Namespace,
) -> tuple[ProjectIdentity | None, str | None]:
    """校验"身份与 --design-id 不得冲突"，返回 (identity, explicit_design_id)。

    绑定身份时隔离目录由身份决定；若同时给了不一致的 `--design-id`，
    说明调用方以为在写另一个设计，继续执行会把两个版本混放，必须报错。
    """

    identity = ProjectIdentity.from_args(args)  # 可能抛 IdentityError
    explicit_id = getattr(args, "design_id", None)
    if identity is not None and explicit_id and explicit_id != identity.design_id:
        raise IdentityError(
            "IDENTITY_DESIGN_ID_CONFLICT",
            f"--design-id={explicit_id} 与工程身份派生的设计 ID {identity.design_id} 不一致；"
            "绑定身份时请不要同时指定 --design-id，隔离目录由身份决定",
        )
    return identity, explicit_id


def _canonical_identity(
    args: argparse.Namespace, identity: "ProjectIdentity | None"
) -> "ProjectIdentity | None":
    """同一设计目录只允许一个"真名"：大小写别名按**已登记身份**处理（复核 N2）。

    背景：`design_id` 对身份 casefold（Q14），所以 `P1/B1/R1` 与 `p1/b1/r1`
    落同一目录。修复前，用另一种大小写再 `parse` 会把清单里的 identity 静默改写，
    之后用原来的 `P1` 查询反而报 `IDENTITY_MISMATCH`——"清单精确比对"这道兜底
    被来回翻转。现在：保留首次登记的身份，只提示、不改写。
    """

    if identity is None:
        return None
    try:
        manifest = _workspace(args).read_manifest(identity.design_id)
    except WorkspaceError:
        return identity
    stored = ProjectIdentity.from_json((manifest or {}).get("identity") or {}) if manifest else None
    if stored is None or stored == identity or stored.design_id != identity.design_id:
        return identity
    print(
        f"提示：请求身份 {identity.isolation_key} 与已登记身份 {stored.isolation_key} 仅大小写不同；"
        "按已登记身份处理，不重写清单（quota #61）",
        file=sys.stderr,
    )
    return stored


def _bind_context(
    args: argparse.Namespace,
    *,
    design_id: str | None,
    identity: ProjectIdentity | None,
    snapshot: str | None,
    data_dir: Path | None = None,
    workspace: Path | None = None,
) -> None:
    """把工程上下文挂到 args 上，供 `--envelope` 输出（architecture.md §5）。"""

    from .envelope import build_context

    args._context = build_context(
        design_id=design_id,
        identity=identity,
        snapshot=snapshot,
        data_dir=data_dir,
        workspace=workspace,
    )


def _bind_context_from_manifest(args: argparse.Namespace, design_id: str) -> None:
    """从设计清单还原上下文；清单缺字段时按"未绑定"处理而不是编造。"""

    try:
        manifest = _workspace(args).read_manifest(design_id) or {}
    except WorkspaceError:
        manifest = {}
    try:
        identity = ProjectIdentity.from_json(manifest.get("identity") or {})
    except IdentityError:
        identity = None
    _bind_context(
        args,
        design_id=design_id,
        identity=identity,
        snapshot=manifest.get("snapshot_id"),
        workspace=_workspace(args).root,
    )


# ---------------------------------------------------------------- 子命令


def cmd_inventory(args: argparse.Namespace) -> int:
    files = _load_files(args)
    if files is None:
        return _error("未能定位工程数据目录", "请用 --data 指定", error_code="DATA_DIR_NOT_FOUND")
    design: Design | None = None
    if files.dat_triplet_complete:
        design = _parse_now(files, args)
    from .documents import DocumentError, load_registry

    try:
        registry = load_registry(getattr(args, "documents", None))
    except DocumentError as exc:
        return _error(exc.message, error_code=exc.code, args=args)
    inventory = build_inventory(files, design, registry=registry)
    payload = inventory.to_json()
    summary = payload["summary"]
    text = "\n".join(
        [
            f"数据目录：{payload['data_dir']}",
            f"文件数：{summary['file_count']}（合计 {summary['total_bytes'] / 1024 / 1024:.2f} MB）",
            "类型分布：" + ", ".join(f"{k}={v}" for k, v in summary["kinds"].items()),
            "解析文件：" + ", ".join(summary["parsed_files"]),
            f"资料登记：{payload['registration']['registered']}/{payload['registration']['total']}"
            f"（覆盖率 {payload['registration']['coverage']:.0%}）",
            "诊断：" + ("; ".join(payload["diagnostics"]) if payload["diagnostics"] else "无"),
        ]
    )
    return _emit(payload, args, text)


def cmd_parse(args: argparse.Namespace) -> int:
    files = _load_files(args)
    if files is None:
        return _error("未能定位工程数据目录", "请用 --data 指定", error_code="DATA_DIR_NOT_FOUND")
    if not files.dat_triplet_complete:
        return _error("PST 网表不完整", "; ".join(files.diagnostics) or None, error_code="PST_INCOMPLETE")
    try:
        _identity_and_explicit_id(args)  # 提前校验：身份不完整/冲突应在解析前就报错
    except IdentityError as exc:
        return _error(exc.message, None, error_code=exc.code, args=args)
    identity = _canonical_identity(args, ProjectIdentity.from_args(args))
    started = time.time()
    design = _parse_now(files, args, identity)
    elapsed = time.time() - started
    design.statistics["parse_seconds"] = round(elapsed, 3)

    outputs = _outputs_dir(args) / design.design_id
    outputs.mkdir(parents=True, exist_ok=True)
    write_json(outputs / "circuit.json", design.to_json(), indent=1)
    # 写设计清单：登记来源、两级指纹与 schema 版本（design.md §4.2 / §4.4）。
    # 碰撞在此拦截——同一 design_id 对应不同内容时拒绝写入，不静默覆盖别人的设计。
    workspace = _workspace(args)
    sources = _sources_of(files)
    snapshot = snapshot_id(identity, sources, files.data_dir)
    try:
        workspace.ensure()
        # --refresh 是"我已确认输入变化、按当前输入重建"的显式意图；不跳过这道德闸
        # 提示里的 --design-id 又会被身份契约拒绝，用户实际无路可走（复核 N7）。
        if not getattr(args, "refresh", False):
            workspace.assert_no_collision(design.design_id, content_digest(sources, files.data_dir))
        workspace.write_manifest(
            design.design_id,
            data_dir=files.data_dir,
            sources=sources,
            root_drawing=design.statistics.get("root_drawing"),
            fast_sig=fast_signature(sources, files.data_dir),
            content_digest_value=content_digest(sources, files.data_dir),
            identity=identity.to_json() if identity is not None else None,
            snapshot=snapshot,
        )
    except WorkspaceError as exc:
        return _error(f"[{exc.code}] {exc.message}", error_code=exc.code, args=args)
    _bind_context(
        args,
        design_id=design.design_id,
        identity=identity,
        snapshot=snapshot,
        data_dir=files.data_dir,
        workspace=workspace.root,
    )
    inventory = build_inventory(files, design)
    write_json(outputs / "inventory.json", inventory.to_json(), indent=1)
    report = {
        "design_id": design.design_id,
        "parse_seconds": round(elapsed, 3),
        "files": files.to_json(),
        "statistics": design.statistics,
        "issue_counts": design.issue_counts(),
        "issues": [i.to_json() for i in design.issues],
        "unresolved": design.unresolved,
        "outputs": {
            "circuit.json": str(outputs / "circuit.json"),
            "inventory.json": str(outputs / "inventory.json"),
        },
        "responsibilities": {
            "python": "本文件中的连接、引脚、网络与属性均为确定性解析结果",
            "agent": "电路功能、供电方向、电源树语义由 Agent 结合数据手册推断",
        },
    }
    write_json(outputs / "parse_report.json", report, indent=1)
    stats = design.statistics
    text = "\n".join(
        [
            f"设计：{design.design_id}（{elapsed:.2f}s）",
            f"器件 {stats['components']} / 真实网络 {stats['nets_real']} / "
            f"伪网络 {stats['nets_pseudo']} / 连接节点 {stats['pins_connected']} / 未连接引脚 {stats['pins_no_connect']}",
            f"解析告警：{design.issue_counts()}",
            f"输出目录：{outputs}",
        ]
    )
    return _emit(report, args, text)


def cmd_design_summary(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import design_summary

    data = design_summary(design, CircuitGraph.build(design))
    stats = data["statistics"]
    text = "\n".join(
        [
            f"设计：{data['design_id']}（schema {data['schema_version']}）",
            f"器件 {stats.get('components')} / 网络 {stats.get('nets_real')} 真实 + {stats.get('nets_pseudo')} 伪网 / "
            f"连接节点 {stats.get('pins_connected')} / 未连接引脚 {stats.get('pins_no_connect')}",
            f"页面 {len(data['pages'])}："
            + ", ".join(f"{p['index']}.{p['name']}" for p in data["pages"][:8])
            + (" ..." if len(data["pages"]) > 8 else ""),
            f"解析告警：{data['issue_counts']}",
            f"图统计：{json.dumps(data['graph'], ensure_ascii=False)}",
        ]
    )
    return _emit(data, args, text)


def cmd_component(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import component_query

    data = component_query(design, args.refdes, limit=args.limit)
    if not data.get("found"):
        return _error(f"位号 {args.refdes} 不存在", data.get("hint"), error_code="COMPONENT_NOT_FOUND")
    lines = [
        f"{data['refdes']} [{data['part_name']}] {data.get('value') or ''} 封装={data.get('footprint') or '未知'}",
        f"分类(启发式)={data.get('category')} 页面={','.join(data.get('pages') or []) or '未知'}",
        f"引脚 {data['pin_total']}（{'已截断' if data['truncated'] else '完整'}），真实网络 {len(data['real_nets'])}，未连接 {len(data['no_connect_pins'])}",
        "引脚 → 网络：",
    ]
    for pin in data["pins"][: args.limit]:
        lines.append(
            f"  {pin['physical_pin']:>5}  {pin['pin_name'] or '':<28} -> {pin['net'] or '(未连接)'}"
        )
    return _emit(data, args, "\n".join(lines))


def cmd_net(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import net_query

    data = net_query(design, args.name, limit=args.limit)
    if not data.get("found"):
        return _error(
            f"网络 {args.name} 不存在",
            f"相近网络：{data.get('similar')}",
            error_code="NET_NOT_FOUND",
        )
    lines = [
        f"网络 {data['name']}：{data['node_total']} 个节点"
        + ("（PSTWRITER 伪网络，未连接引脚汇集桶）" if data["is_pseudo"] else ""),
        f"页面：{','.join(data['pages']) or '未知'}",
        "节点：",
    ]
    for node in data["nodes"]:
        lines.append(
            f"  {node['refdes']:<6} {node['physical_pin']:>5}  {node['pin_name'] or '':<28} "
            f"[{node.get('part_name') or '未知器件'}]"
        )
    return _emit(data, args, "\n".join(lines))


def cmd_pin(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import pin_query

    data = pin_query(design, args.refdes, args.pin)
    if not data.get("found"):
        return _error(
            f"{args.refdes} 的引脚 {args.pin} 不存在",
            json.dumps(data, ensure_ascii=False),
            error_code="PIN_NOT_FOUND",
        )
    text = "\n".join(
        [
            f"{data['refdes']}.{data['physical_pin']} 名称={data['pin_name']}（来源 {data['pin_name_source']}）",
            f"属性：{json.dumps(data['properties'], ensure_ascii=False)}",
            f"网络：{data['net'] or '(未连接)'}",
            "对端节点：" + ", ".join(f"{p['refdes']}.{p['physical_pin']}" for p in (data.get("net_detail") or {}).get("peers", [])[:12]),
        ]
    )
    return _emit(data, args, text)


def cmd_neighbors(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import neighbors_query

    data = neighbors_query(
        design,
        CircuitGraph.build(design),
        args.refdes,
        depth=args.depth,
        limit=args.limit,
        include_ground=args.include_ground,
        max_net_nodes=args.max_net_nodes,
    )
    if not data.get("found"):
        return _error(f"位号 {args.refdes} 不存在", data.get("hint"), error_code="COMPONENT_NOT_FOUND")
    lines = [
        f"{data['refdes']} [{data['part_name']}] 直接邻居 {data['direct_edge_total']} 条"
        f"（含接地={args.include_ground}，折叠阈值={args.max_net_nodes} 节点）"
    ]
    for edge in data["direct_edges"][: args.limit]:
        lines.append(
            f"  {edge['net']:<24} -> {edge['peer_refdes']:<6} {edge['peer_pin']:>5} "
            f"{edge['peer_pin_name'] or '':<24} [{edge['peer_part'] or '?'}]"
        )
    if data["truncated"]:
        lines.append("（结果已截断）")
    return _emit(data, args, "\n".join(lines))


def cmd_search(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import search

    data = search(design, args.keyword, limit=args.limit)
    lines = [f"关键词 {args.keyword}：{json.dumps(data['totals'], ensure_ascii=False)}"]
    for category, items in data["results"].items():
        if not items:
            continue
        lines.append(f"[{category}]")
        for item in items[: args.limit]:
            lines.append("  " + json.dumps(item, ensure_ascii=False))
    return _emit(data, args, "\n".join(lines))


def cmd_paths(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import paths_query

    data = paths_query(
        design,
        CircuitGraph.build(design),
        args.start,
        args.end,
        max_depth=args.max_depth,
        max_paths=args.max_paths,
        allow_shunt=args.allow_shunt,
        max_fanout=args.max_fanout,
        include_ground=args.include_ground,
        exclude_nets=args.exclude_net,
    )
    if not data.get("found"):
        return _error(f"{args.start} 与 {args.end} 之间没有在深度 {args.max_depth} 内找到路径", data.get("hint"), error_code="PATH_NOT_FOUND")
    lines = [
        f"{args.start} → {args.end}：{data['path_count']} 条路径（深度上限 {args.max_depth}）",
        "注意：这是通用连通性搜索，可经由器件的任意引脚对穿越，不代表供电路径；"
        "供电路径请用 power-path（基于已验证的电源树有向边）。",
    ]
    for idx, path in enumerate(data["paths"], 1):
        lines.append(f"路径 {idx}：{' -> '.join(path['nodes'])}")
        for step in path["steps"]:
            lines.append(
                f"    {step['net']} 经 {step['via_component'] or '(端点)'}"
                + (f"（{step['note']}）" if step["note"] else "")
            )
    return _emit(data, args, "\n".join(lines))


def cmd_power_candidates(args: argparse.Namespace) -> int:
    design = None
    code = 0
    if args.data:
        design, code = _get_design(args)
    else:
        design, code = _get_design(args)
    if design is None:
        return code
    from .power.candidates import collect_candidates

    report = collect_candidates(CircuitGraph.build(design)).to_json()
    outputs = _outputs_dir(args) / design.design_id
    out_path = Path(args.out) if args.out else outputs / "power_candidates.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text(out_path, json.dumps(report, ensure_ascii=False, indent=1))
    stats = report["statistics"]
    lines = [
        f"候选统计：{json.dumps(stats, ensure_ascii=False)}",
        f"已写出 {out_path}",
        "候选电源轨：",
    ]
    for rail in report["rails"][: args.limit]:
        hint = f" 电压线索 {rail['voltage_hint_v']}V" if rail.get("voltage_hint_v") else ""
        lines.append(f"  {rail['label']:<20} 节点={rail['details']['node_count']:<4}{hint}")
    lines.append("候选电源器件：")
    for reg in report["regulators"][: args.limit]:
        lines.append(f"  {reg['label']} 角色={list(reg['details'].get('pin_roles', {}))}")
    return _emit(report, args, "\n".join(lines))


def cmd_power_path(args: argparse.Namespace) -> int:
    """在电源树的有向边上搜索供电路径（不使用通用连通性搜索）。"""

    design, code = _get_design(args)
    if design is None:
        return code
    outputs = _outputs_dir(args) / design.design_id
    proposal = getattr(args, "proposal", None)
    tree_path = Path(proposal) if proposal else outputs / "power_tree.json"
    if not tree_path.exists():
        fallback = outputs / "power_tree.draft.json"
        if fallback.exists() and not proposal:
            tree_path = fallback
        else:
            return _error(
                f"未找到电源树：{tree_path}",
                "先执行 power-tree --proposal <提案.json>，或用 power-draft 生成草案", error_code="POWER_TREE_NOT_FOUND",
            )
    from .power.schema import PowerTree

    tree = PowerTree.from_json(json.loads(tree_path.read_text(encoding="utf-8")))
    node_net = {s.id: s.net for s in tree.sources}
    node_net.update({r.id: r.net for r in tree.rails})
    node_net.update({n.id: n.net for n in tree.nodes})
    node_net.update({l.id: l.net for l in tree.loads})

    def resolve(token: str) -> tuple[str | None, list[str]]:
        """端点可以是节点 ID、网络名，或 ``器件`` / ``器件.引脚``。"""

        token = token.strip()
        if token in node_net:
            return token, []
        for node_id, net in node_net.items():
            if net and net.upper() == token.upper():
                return node_id, []
        wanted = token.upper()
        if "." in token:
            refdes, pin_token = token.split(".", 1)
            component = design.components.get(refdes) or design.components.get(refdes.upper())
            if component is not None:
                for physical, pin in component.pins.items():
                    names = {physical.upper(), (pin.pin_name or "").upper()}
                    if pin_token.upper() in names:
                        candidate = f"load:{component.refdes}.{physical}"
                        if candidate in node_net:
                            return candidate, []
        direct = [n for n in node_net if n.upper() == f"LOAD:{wanted}" or n.upper().endswith(f".{wanted}")]
        if len(direct) == 1:
            return direct[0], []
        refdes_matches = [
            node_id
            for node_id, net in node_net.items()
            if node_id.upper().startswith("LOAD:")
            and node_id.split(":", 1)[1].split(".", 1)[0].upper() == wanted
        ]
        if refdes_matches:
            return (refdes_matches[0], []) if len(refdes_matches) == 1 else (None, refdes_matches)
        loose = [n for n in node_net if wanted in n.upper()]
        return None, loose[:20]

    start, start_alt = resolve(args.start)
    goal, goal_alt = resolve(args.end)
    if start is None or goal is None:
        failing = args.start if start is None else args.end
        alternatives = start_alt or goal_alt
        hint = (
            ("该器件有多个供电引脚，请指定其一：" + ", ".join(alternatives))
            if alternatives
            else "可用端点示例：" + ", ".join(sorted(node_net)[:16])
        )
        return _error(f"无法解析端点：{failing}", hint, error_code="PATH_ENDPOINT_INVALID")

    adjacency: dict[str, list[tuple[str, str, str]]] = {}
    for edge in tree.edges:
        if edge.status == "REJECTED":
            continue
        adjacency.setdefault(edge.from_id, []).append((edge.to_id, edge.via or "", edge.status))

    results: list[list[tuple[str, str, str]]] = []
    queue: list[tuple[str, list[tuple[str, str, str]], set[str]]] = [(start, [], {start})]
    while queue and len(results) < args.max_paths:
        node, chain, visited = queue.pop(0)
        if node == goal and chain:
            results.append(chain)
            continue
        if len(chain) > args.max_depth:
            continue
        for nxt, via, status in adjacency.get(node, []):
            if nxt in visited:
                continue
            queue.append((nxt, chain + [(node, nxt, via)], visited | {nxt}))

    hops = [
        {
            "from": {"id": a, "net": node_net.get(a)},
            "to": {"id": b, "net": node_net.get(b)},
            "via": via,
        }
        for chain in results
        for a, b, via in chain
    ]
    payload = {
        "found": bool(results),
        "start": start,
        "goal": goal,
        "tree_source": str(tree_path),
        "path_count": len(results),
        "paths": [
            {
                "hops": [
                    {"from": node_net.get(a), "to": node_net.get(b), "via": via}
                    for a, b, via in chain
                ]
            }
            for chain in results
        ],
        "notes": [
            "本查询只沿电源树的有向边行走，因此不会经由接地网络或任意引脚对穿越。",
            "边的状态来自验证器；REJECTED 的边不参与搜索。",
        ],
    }
    if not results:
        return _error(
            f"{args.start} 与 {args.end} 之间在电源树中没有有向通路",
            "可能原因：该路径仍未确认（PROPOSED/未覆盖），或端点不属于同一供电域", error_code="POWER_PATH_NOT_FOUND",
        )
    lines = [f"{args.start} → {args.end}：{payload['path_count']} 条供电路径（来自 {tree_path.name}）"]
    for index, path in enumerate(payload["paths"], 1):
        segments = [path["hops"][0]["from"]]
        for hop in path["hops"]:
            segments.append(f"[{hop['via']}] {hop['to']}" if hop["via"] else hop["to"])
        lines.append(f"路径 {index}：" + " → ".join(segments))
    lines.append("说明：方括号内为经过的器件，箭头两端的名称是网络。")
    return _emit(payload, args, "\n".join(lines))


def cmd_interfaces(args: argparse.Namespace) -> int:
    """按名称模式识别接口/总线（线索级，非电气结论）。"""

    design, code = _get_design(args)
    if design is None:
        return code
    from .parsers.interface_patterns import PATTERNS, detect_interfaces

    payload = detect_interfaces(design, pattern_names=args.pattern or None)
    outputs = _outputs_dir(args) / design.design_id
    out_path = Path(args.out) if args.out else outputs / "interface_candidates.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=2))
    lines = [f"识别到 {payload['interface_count']} 类接口（模式库 {payload['pattern_count']} 个，可用：{', '.join(PATTERNS)}）"]
    for item in payload["interfaces"]:
        roles = ", ".join(f"{r}×{len(v)}" for r, v in item["roles_found"].items())
        lines.append(f"  {item['interface']:<7} 参与器件 {item['participant_count']:<3} 角色：{roles}")
    lines.append("说明：命名匹配只是线索，电平/方向/端接均未校验。")
    lines.append(f"已写出 {out_path}")
    return _emit(payload, args, "\n".join(lines))


def cmd_groups(args: argparse.Namespace) -> int:
    """按型号/分类/页面汇总器件（用于压缩上下文，思路参考 netlist-query 的 category_index）。"""

    design, code = _get_design(args)
    if design is None:
        return code
    groups: dict[str, dict[str, Any]] = {}
    for refdes, component in sorted(design.components.items()):
        if args.by == "part":
            key = component.part_name or component.primitive or "(未知)"
        elif args.by == "category":
            key = component.category or "(未知)"
        else:
            key = ", ".join(component.pages) or "(未归属页面)"
        bucket = groups.setdefault(key, {"key": key, "count": 0, "refdes": [], "values": set()})
        bucket["count"] += 1
        bucket["refdes"].append(refdes)
        if component.value:
            bucket["values"].add(component.value)
    items = []
    for bucket in sorted(groups.values(), key=lambda b: (-b["count"], b["key"])):
        items.append(
            {
                "key": bucket["key"],
                "count": bucket["count"],
                "refdes": bucket["refdes"][: args.limit],
                "values": sorted(bucket["values"])[:10],
            }
        )
    payload = {
        "by": args.by,
        "group_count": len(items),
        "component_count": len(design.components),
        "groups": items,
        "notes": ["分组用于快速了解设计构成；不构成功能或风险评估。"],
    }
    lines = [f"按 {args.by} 分组：{len(items)} 组 / {len(design.components)} 个器件"]
    for item in items[: args.limit]:
        lines.append(f"  {item['key'][:52]:<54} {item['count']:>4}  {','.join(item['refdes'][:6])}")
    return _emit(payload, args, "\n".join(lines))


def cmd_datasheet_lookup(args: argparse.Namespace) -> int:
    """按型号查询候选手册链接（默认不联网，需 --allow-network 显式同意）。"""

    design, code = _get_design(args)
    if design is None:
        return code
    from .parsers.part_lookup import lookup_mpn

    mpn = args.mpn
    if not mpn and args.refdes:
        component = design.components.get(args.refdes)
        if component is None:
            return _error(f"位号 {args.refdes} 不存在", error_code="COMPONENT_NOT_FOUND")
        bom = [b for b in design.bom_lines if args.refdes in b.refdes]
        mpn = (bom[0].mpn if bom and bom[0].mpn else None) or component.value or component.part_name
        if not mpn:
            return _error(f"未能从 {args.refdes} 推导出型号", "请用 --mpn 显式指定", error_code="MPN_UNDERIVABLE")
    if not mpn:
        return _error("需要 --mpn 或 --refdes 之一", error_code="MPN_ARGUMENT_MISSING")
    result = lookup_mpn(mpn, allow_network=args.allow_network, limit=args.limit).to_json()
    lines = [f"型号 {result['mpn']}：候选 {result['candidate_count']} 条（联网={result['queried']}）"]
    for item in result["candidates"]:
        lines.append(
            f"  {str(item.get('mpn'))[:28]:<30} LCSC={item.get('lcsc')} 封装={item.get('package')} 库存={item.get('stock')}"
        )
        if item.get("datasheet_url"):
            lines.append(f"      手册：{item['datasheet_url']}")
    for note in result["notes"]:
        lines.append(f"  说明：{note}")
    for err in result["errors"]:
        lines.append(f"  错误：{err}")
    return _emit(result, args, "\n".join(lines))


def cmd_bom_lookup(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import bom_lookup

    data = bom_lookup(design, args.refdes)
    if not data.get("found"):
        return _error(f"{args.refdes} 既不在网表也不在 BOM", data.get("hint"), error_code="REFDES_NOT_FOUND")
    state = data.get("assembly_state") or {}
    lines = [
        f"{args.refdes}：BOM 记录 {data['bom_line_count']} 条",
        f"装配状态：{state.get('state', '未知')}（{state.get('strength', '?')}）"
        + ("｜" + "；".join(state.get("reasons", [])) if state.get("reasons") else ""),
    ]
    for line in data["bom_lines"]:
        lines.append(
            f"  行{line['index']} MPN={line['mpn']} 描述={line['description']} 封装={line['footprint']} "
            f"厂家={line['manufacturer']} 数量={line['quantity']} 装配={line['assembly_state']}"
        )
        for diagnostic in line["diagnostics"]:
            lines.append(f"    诊断：{diagnostic}")
    for item in data["discrepancies"]:
        lines.append(f"  差异：{item['detail']}")
    return _emit(data, args, "\n".join(lines))


def cmd_project_init(args: argparse.Namespace) -> int:
    """初始化项目骨架（只补缺失项，不覆盖已有文件）。"""

    from .project import ProjectError, ProjectManifest, init_project

    try:
        identity = ProjectIdentity.from_args(args)  # 复用"全给或全不给"的统一校验
    except IdentityError as exc:
        return _error(
            exc.message,
            "用法：project-init --dir <项目目录> --project-id P --board-id B --revision R [--variant V]",
            error_code=exc.code,
            args=args,
        )
    if identity is None:
        return _error(
            "project-init 必须提供完整工程身份：--project-id / --board-id / --revision",
            "用法：project-init --dir <项目目录> --project-id P --board-id B --revision R [--variant V]",
            error_code="IDENTITY_INCOMPLETE",
            args=args,
        )
    try:
        manifest = ProjectManifest(
            project_id=identity.project_id,
            board_id=identity.board_id,
            revision=identity.revision,
            variant=identity.variant,
            toolchain={"hardbuddy": __version__},
        )
    except IdentityError as exc:
        return _error(exc.message, None, error_code=exc.code, args=args)
    try:
        result = init_project(args.dir, manifest)
    except ProjectError as exc:
        return _error(exc.message, error_code=exc.code, args=args)
    text = "\n".join(
        [
            f"项目目录：{result['project_dir']}",
            f"设计 ID：{result['identity']['design_id']}",
            f"已创建 {len(result['created'])} 项：" + ("、".join(result["created"][:6]) or "无"),
            f"已存在跳过 {len(result['skipped'])} 项：" + ("、".join(result["skipped"][:6]) or "无"),
            "提示：hardbuddy.yaml 已生成；输入资料请放入 inputs/<revision>/ 后登记。",
        ]
    )
    return _emit(result, args, text)


def cmd_project_check(args: argparse.Namespace) -> int:
    """校验项目入口清单（不解析网表）。"""

    from .project import ProjectError, load_project

    try:
        manifest = load_project(Path(args.dir) / "hardbuddy.yaml")
    except ProjectError as exc:
        return _error(exc.message, error_code=exc.code, args=args)
    payload = {
        "project_dir": str(Path(args.dir).resolve()),
        "manifest": manifest.to_json(),
        "identity": manifest.identity.to_json(),
    }
    text = "\n".join(
        [
            f"清单校验通过：{payload['project_dir']}",
            f"设计 ID：{manifest.identity.design_id}",
            f"schema：{manifest.schema_version}",
            f"packages：{len(manifest.packages)} 个",
        ]
    )
    return _emit(payload, args, text)


def cmd_lock_write(args: argparse.Namespace) -> int:
    """按项目清单 + 真实输入生成 lock.yaml。已存在时拒绝覆盖。"""

    from .project import ProjectError, build_lock, lock_path, load_project, write_lock

    project_dir = Path(args.dir)
    try:
        manifest = load_project(project_dir / "hardbuddy.yaml")
    except ProjectError as exc:
        return _error(exc.message, error_code=exc.code, args=args)

    files = _load_files(args)
    if files is None:
        return _error("未能定位工程数据目录", "请用 --data 指定输入资料目录", error_code="DATA_DIR_NOT_FOUND", args=args)
    if not files.dat_triplet_complete:
        return _error(
            "PST 网表不完整，缺少 pstxnet.dat 或 pstxprt.dat",
            "; ".join(files.diagnostics) or None,
            error_code="PST_INCOMPLETE",
            args=args,
        )
    sources = _sources_of(files)
    lock = build_lock(
        manifest,
        sources,
        files.data_dir,
        hardbuddy_version=__version__,
        tool_versions={"python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"},
        schema_versions={"project": manifest.schema_version, "lock": "hardbuddy/lock@1"},
        package_versions={item["id"]: item["version"] for item in manifest.packages},
    )
    # 锁文件目标与"响应输出"（--out）必须分开：曾把两者当成同一个路径，
    # 结果写完 YAML 之后 _emit 又把同一文件覆盖成 JSON，锁文件既不合 schema 也读不回来（quota #56）。
    target = Path(args.lock_path) if getattr(args, "lock_path", None) else lock_path(project_dir)
    response_out = getattr(args, "out", None)
    if response_out and Path(response_out).resolve() == target.resolve():
        return _error(
            f"--out 与锁文件路径相同（{target}），会互相覆盖",
            "锁文件用 --lock-path 指定，--out 只用于响应输出",
            error_code="OUT_CONFLICTS_WITH_LOCK",
            args=args,
            write_out=False,
        )
    try:
        written = write_lock(target, lock)
    except ProjectError as exc:
        return _error(exc.message, error_code=exc.code, args=args)
    text = "\n".join(
        [
            f"锁定文件：{written}",
            f"snapshot_id：{lock['project']['snapshot_id']}",
            f"输入 {len(lock['inputs'])} 项",
        ]
    )
    return _emit(lock, args, text)


def cmd_schema_check(args: argparse.Namespace) -> int:
    """按 schema 校验文档或工作空间产物（architecture.md §12 里程碑 A 的 A1）。

    三种用法：

    * `--list`：列出仓库内的 schema；
    * `--schema <id> --file <path>`：校验单个文档；
    * `--workspace`：校验当前工作空间里所有设计清单，以及项目清单（若指定 --dir）。

    校验失败返回非零退出码并逐条给出 `path` + `code`，不做"尽力而为"。
    """

    from .schema_registry import SchemaRegistryError, available, validate_document

    if getattr(args, "list_schemas", False):
        ids = available()
        if not ids:
            # 0 份 schema 是打包/安装事故，不能以 exit 0 报"成功"（复核 N6）
            return _error(
                "没有可用 schema：安装包缺少 netlist_parser/schemas/*.schema.json",
                "检查 pyproject 的 package-data 与安装方式（wheel 里应随包发布 schema）",
                error_code="SCHEMA_DIR_EMPTY",
                args=args,
            )
        return _emit(
            {"schema_count": len(ids), "schemas": ids},
            args,
            "可用 schema：\n" + "\n".join(f"  {item}" for item in ids),
        )

    results: list[dict[str, Any]] = []
    failed = 0

    def check(payload: Any, schema_id: str, label: str) -> None:
        nonlocal failed
        try:
            errors = validate_document(payload, schema_id)
        except SchemaRegistryError as exc:
            results.append({"target": label, "schema": schema_id, "status": "REGISTRY_ERROR",
                            "error_code": exc.code, "message": exc.message, "errors": []})
            failed += 1
            return
        status = "PASS" if not errors else "FAIL"
        if errors:
            failed += 1
        results.append(
            {
                "target": label,
                "schema": schema_id,
                "status": status,
                "errors": [
                    {"path": error.path, "code": error.code, "message": error.message}
                    for error in errors[:20]
                ],
                "error_total": len(errors),
            }
        )

    if getattr(args, "file", None):
        if not getattr(args, "schema", None):
            return _error("--file 需要同时给出 --schema", error_code="SCHEMA_ARG_MISSING", args=args)
        path = Path(args.file)
        if not path.exists():
            return _error(f"文件不存在：{path}", error_code="FILE_NOT_FOUND", args=args)
        # 按扩展名选择解析器：JSON 用 json，YAML 用仓库自带的 miniyaml
        # （不把 JSON 解析器硬套到 YAML 上，也不让 miniyaml 去读 pretty-printed JSON）
        if path.suffix.lower() in (".yaml", ".yml"):
            from .config.miniyaml import MiniYamlError, load as yaml_load

            try:
                payload = yaml_load(path)
            except MiniYamlError as exc:
                return _error(f"{path} 不是合法 YAML：{exc}", error_code="FILE_INVALID_YAML", args=args)
        else:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                return _error(f"{path} 不是合法 JSON：{exc}", error_code="FILE_INVALID_JSON", args=args)
        check(payload, args.schema, str(path))

    if getattr(args, "workspace", False) or getattr(args, "dir", None):
        workspace = _workspace(args)
        for summary in workspace.list_designs():
            manifest = summary.manifest
            if manifest:
                check(manifest, "netlist_parser/design-manifest@1", f"{summary.design_id}/design.json")
        project_dir = getattr(args, "dir", None)
        if project_dir:
            from .project import ProjectError, load_project

            try:
                manifest_obj = load_project(Path(project_dir) / "hardbuddy.yaml")
            except ProjectError as exc:
                results.append({"target": "hardbuddy.yaml", "schema": "hardbuddy/project@1",
                                "status": "FAIL", "errors": [{"path": "", "code": exc.code, "message": exc.message}],
                                "error_total": 1})
                failed += 1
            else:
                check(manifest_obj.to_json(), "hardbuddy/project@1", "hardbuddy.yaml")

    if not results:
        return _error(
            "没有要校验的目标",
            "用 --file/--schema 指定文档，或 --workspace 校验工作空间；--list 列出 schema",
            error_code="NOTHING_TO_CHECK",
            args=args,
        )

    payload = {"checked": len(results), "failed": failed, "results": results}
    lines = [f"schema 校验：{len(results)} 项，失败 {failed} 项"]
    for item in results:
        lines.append(f"  [{item['status']}] {item['target']} ← {item['schema']}")
        if item["status"] != "PASS":
            if item.get("message"):
                lines.append(f"       {item['error_code']}: {item['message']}")
            for error in item.get("errors", [])[:5]:
                lines.append(f"       {error['path'] or '<root>'}: {error['code']} {error['message']}")
    # 校验失败时信封状态必须是 partial 而不是 ok——否则"检查没过"会被读成"命令成功"
    _emit(payload, args, "\n".join(lines), envelope_status="partial" if failed else "ok")
    return 0 if failed == 0 else 2


def cmd_designs(args: argparse.Namespace) -> int:
    """列出已登记设计（注册表由各设计清单派生，不维护冗余索引）。"""

    workspace = _workspace(args)
    summaries = workspace.list_designs()
    payload = {
        "schema_version": "netlist_parser/registry@1",
        "workspace": str(workspace.root),
        "count": len(summaries),
        "default_design": workspace.resolve_default(),
        "designs": [item.to_json() for item in summaries],
    }
    lines = [f"工作空间：{workspace.root}（{len(summaries)} 个设计）"]
    if not summaries:
        lines.append("  尚无所登记设计；执行 parse 即自动登记。")
    for item in payload["designs"]:
        marker = "*" if item["design_id"] == payload["default_design"] else " "
        cache = "有缓存" if item["has_cache"] else "无缓存"
        lines.append(
            f" {marker} {item['design_id']:24} {cache}  "
            f"指纹={item['content_digest'] or '-':16}  更新={item['updated_at'] or '-'}"
        )
    lines.append("（* 为未指定 --design-id 时的默认设计，按清单 updated_at 选取）")
    return _emit(payload, args, "\n".join(lines))


def cmd_findings(args: argparse.Namespace) -> int:
    """查看/推进审查发现（P0 只提供查看、豁免与摘要）。"""

    from .model.evidence import FindingStore

    workspace = _workspace(args)
    design_id = getattr(args, "design_id", None) or workspace.resolve_default()
    if not design_id:
        return _error("没有可用的设计", "先执行 parse，或用 --design-id 指定", error_code="NO_DESIGN_AVAILABLE")
    store = FindingStore(workspace.design_dir(design_id))

    action = getattr(args, "finding_action", None)
    if action == "waive":
        if not args.reason:
            return _error("豁免必须给出理由（禁止静默关闭发现）", "加 --reason '...'", error_code="WAIVER_REASON_MISSING")
        try:
            store.waive(args.finding_id, reason=args.reason, actor=getattr(args, "actor", "user"))
        except (KeyError, ValueError) as exc:
            return _error(f"无法豁免：{exc}", error_code="FINDING_WAIVE_FAILED")
    elif action == "set":
        try:
            store.transition(
                args.finding_id,
                args.status,
                actor=getattr(args, "actor", "user"),
                reason=getattr(args, "reason", "") or "",
            )
        except (KeyError, ValueError) as exc:
            return _error(f"无法迁移状态：{exc}", error_code="FINDING_TRANSITION_FAILED")

    findings = store.findings()
    summary = store.summary()
    payload = {
        "design_id": design_id,
        "summary": summary,
        "findings": [item.to_json() for item in findings.values()],
    }
    lines = [
        f"设计 {design_id}：发现 {summary['total']} 条（事件 {summary['events']} 条）",
        f"  状态分布：{summary['by_status'] or '无'}",
        f"  严重度：{summary['by_severity'] or '无'}",
        f"  类型：{summary['by_kind'] or '无'}",
    ]
    for item in payload["findings"]:
        line = f"  [{item['status']:11}] {item['severity']:7} {item['id']} {item['title']}"
        lines.append(line)
        if item.get("waiver"):
            lines.append(f"      豁免：{item['waiver']['reason']}（{item['waiver']['actor']}）")
    return _emit(payload, args, "\n".join(lines))


def cmd_serve(args: argparse.Namespace) -> int:
    """常驻查询模式：一事一进程的开销远大于解析本身（实测空启动 116 ms）。

    从 stdin 逐行读 JSON 请求，向 stdout 逐行写 JSON 响应：

        {"id": 1, "argv": ["component", "U1", "--design-id", "41-DT-1V1"]}
        → {"id": 1, "exit": 0, "stdout": "...", "stderr": ""}

    一个进程内复用已解析的设计（`_MEMORY`），因此第 2 次起每次查询约 0 ms 解析开销。
    这也是 Agent 一次分析要发几十条查询时唯一可行的形态。
    """

    parser = build_parser()
    _reconfigure_stdout()
    out = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            request = json.loads(raw)
        except json.JSONDecodeError as exc:
            out.write(json.dumps({"id": None, "exit": 2, "error": f"坏请求：{exc}"}, ensure_ascii=False) + "\n")
            out.flush()
            continue
        argv = request.get("argv") or []
        buffer_out, buffer_err = io.StringIO(), io.StringIO()
        code = 0
        started_request = time.perf_counter()
        try:
            with contextlib.redirect_stdout(buffer_out), contextlib.redirect_stderr(buffer_err):
                if argv and argv[0] == "serve":
                    raise ValueError("serve 不可嵌套")
                parsed = parser.parse_args(argv)
                if getattr(parsed, "limit", None) is None:
                    parsed.limit = 200
                global _CURRENT_ARGS
                _CURRENT_ARGS = parsed
                code = int(parsed.func(parsed) or 0)
        except SystemExit as exc:  # argparse 报错
            code = int(exc.code or 2)
        except Exception as exc:  # 单条请求失败不得终止整个会话
            code = 1
            buffer_err.write(f"{type(exc).__name__}: {exc}\n")
        response = {
            "id": request.get("id"),
            "exit": code,
            "elapsed_ms": round((time.perf_counter() - started_request) * 1000, 1),
            "stdout": buffer_out.getvalue(),
            "stderr": buffer_err.getvalue(),
        }
        out.write(json.dumps(response, ensure_ascii=False) + "\n")
        out.flush()
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .queries.circuit_query import validate_design

    data = validate_design(design, CircuitGraph.build(design))
    lines = [f"校验结论：{data['conclusion']}（通过 {data['passed']}，失败 {data['failed']}）"]
    for check in data["checks"]:
        lines.append(f"  [{check['status']}] {check['code']}：{check['detail']}")
    return _emit(data, args, "\n".join(lines))


def cmd_datasheet_verify(args: argparse.Namespace) -> int:
    """逐条核验电源树里的手册引用：声明的页码上是否真的写着该内容。"""

    from .parsers.datasheet_index import verify_citation

    files = _load_files(args)
    data_dir = Path(args.data) if args.data else Path("..") / "case"
    if files is not None:
        data_dir = files.data_dir

    tree_path = Path(args.tree)
    if not tree_path.exists():
        raise FileNotFoundError(f"电源树不存在：{tree_path}")
    tree = json.loads(tree_path.read_text(encoding="utf-8"))

    citations: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "datasheet" and node.get("file") and node.get("page"):
                key = (node["file"], int(node["page"]), str(node.get("detail", "")))
                if key not in seen:
                    seen.add(key)
                    citations.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(tree)
    results = [
        verify_citation(c["file"], int(c["page"]), str(c.get("detail", "")), data_dir) for c in citations
    ]
    counts: dict[str, int] = {}
    for item in results:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    payload = {
        "tree": str(tree_path),
        "data_dir": str(data_dir),
        "citation_count": len(results),
        "status_counts": counts,
        "all_verified": counts.get("VERIFIED", 0) == len(results) and bool(results),
        "results": results,
    }
    lines = [f"手册引用 {len(results)} 条，状态 {counts}"]
    for item in results:
        name = item["file"].split("/")[-1]
        extra = ""
        if item["status"] == "VERIFIED":
            extra = f"  命中 {item['matched'][:4]}"
        elif item["status"] == "UNVERIFIED":
            extra = f"  期望 {item['keywords'][:4]}"
        elif item["status"] == "PAGE_OUT_OF_RANGE":
            extra = f"  该 PDF 仅 {item.get('page_count')} 页"
        lines.append(f"  [{item['status']}] {name} p{item['page']}{extra}")
    _emit(payload, args, "\n".join(lines))
    return 0 if payload["all_verified"] else 2


def cmd_datasheet_index(args: argparse.Namespace) -> int:
    files = _load_files(args)
    if files is None:
        return _error("未能定位工程数据目录", "请用 --data 指定", error_code="DATA_DIR_NOT_FOUND")
    design = _get_design(args)[0] if not files.dat_triplet_complete else _parse_now(files, args)
    if design is None:
        return _error("无法获得设计数据以建立候选型号关联", error_code="DATASHEET_INDEX_INPUT_MISSING")
    from .parsers.datasheet_index import build_index

    component_tokens: dict[str, list[str]] = {}
    for component in design.components.values():
        tokens = {component.part_name, component.value, component.primitive}
        tokens |= {component.xml_props.get("symbol.Manufacturer_Part_Number", "")}
        tokens |= {component.xml_props.get("symbol.OrderNum", "")}
        for token in tokens:
            if token:
                component_tokens.setdefault(token, []).append(component.refdes)
    index = build_index(
        files.datasheets,
        component_tokens,
        data_dir=files.data_dir,
        with_text_probe=args.probe,
    )
    payload = index.to_json()
    outputs = _outputs_dir(args) / design.design_id
    out_path = Path(args.out) if args.out else outputs / "datasheet_index.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=1))
    text = "\n".join(
        [
            f"数据手册 {payload['entry_count']} 份，PDF 文本后端={payload['pdf_backend']}",
            *[
                f"  {e['file']}：{e['bytes'] / 1024:.0f} KB，页数={e['page_count']}，候选型号="
                + ", ".join(str(m["mpn"]) for m in e["candidate_mpn_matches"][:4])
                for e in payload["entries"]
            ],
            f"已写出 {out_path}",
        ]
    )
    return _emit(payload, args, text)


def cmd_pdf_search(args: argparse.Namespace) -> int:
    from .parsers.datasheet_index import search_pdf

    # 裸文件名兜底：先 --data/datasheets，再 cwd（quota #38）。
    # `--data` 是可选的：只给绝对/相对路径时不该要求它。此前 `Path(None)` 直接抛
    # TypeError，把"没给 --data"变成 Python 栈回溯（H4 的 AD-04 场景恰好掩盖了这一点，
    # 因为那次后端不可用先返回了 PDF_BACKEND_UNAVAILABLE）。缺省时退回当前目录与 cwd。
    search_dirs = _pdf_search_dirs(args)
    data = search_pdf(
        Path(args.file),
        args.keyword,
        max_hits=args.limit,
        pages=tuple(args.pages or ()),
        search_dirs=search_dirs,
        word_boundary=bool(getattr(args, "word", False)),
    )
    if data.get("error"):
        # 出错时只报错误，不再打印"命中 0 处"，避免把失败读成"没找到"（quota #38）
        lines = [f"错误[{data.get('error_code')}]：{data['error']}"]
    else:
        mode = "整词" if data.get("word_boundary") else "子串"
        lines = [f"{data['file']} 命中 {data.get('hit_count', 0)} 处（后端 {data['backend']}，{mode}匹配）"]
        for hit in data["hits"]:
            lines.append(f"  p{hit['page']}: {hit['snippet']}")
        if data.get("truncated"):
            # 截断必须说明覆盖范围，否则"命中很多"会被读成"全文都查过"（quota #30/#40）
            lines.append(f"  ⚠ 已截断：结果只覆盖到 p{data.get('truncated_at_page')}，后续页未检索")
    _emit(data, args, "\n".join(lines))
    # 文件不存在 / 后端不可用属于失败，不能以"0 命中"结束（quota #38）
    return 0 if not data.get("error") else 2


def _pdf_search_dirs(args: argparse.Namespace) -> tuple[Path, ...]:
    """裸文件名兜底：依次查找 --data/datasheets、--data/参考资料（含子目录）及 --data。"""
    base_dir = Path(args.data) if getattr(args, "data", None) else Path.cwd()
    dirs: list[Path] = [base_dir / "datasheets", base_dir / "参考资料"]
    ref_dir = base_dir / "参考资料"
    if ref_dir.is_dir():
        dirs.extend(sorted(p for p in ref_dir.rglob("*") if p.is_dir()))
    dirs.append(base_dir)
    return tuple(dirs)


def _is_logo_like_figure(img: dict) -> bool:
    """与 datasheet_index 的 logo 判定保持一致（单一真源在 parser 里）。"""

    from .parsers.datasheet_index import is_logo_like_image

    return is_logo_like_image(int(img.get("width") or 0), int(img.get("height") or 0))


def cmd_pdf_figures(args: argparse.Namespace) -> int:
    from .parsers.datasheet_index import list_pdf_figures

    data = list_pdf_figures(
        Path(args.file),
        pages=tuple(args.pages or ()),
        search_dirs=_pdf_search_dirs(args),
        min_pixels=args.min_pixels,
        min_relevance=args.min_relevance,
    )
    if data.get("error"):
        lines = [f"错误[{data.get('error_code')}]：{data['error']}"]
    else:
        summary = data.get("summary") or {}
        counts = summary.get("priority_counts") or {}
        must_view = summary.get("must_view_pages") or []
        lines = [
            f"{data['file']}：共 {data['page_count']} 页，内嵌位图 {data['image_count']} 个；"
            f"按相关性 high={counts.get('high', 0)} / medium={counts.get('medium', 0)} / "
            f"low={counts.get('low', 0)}（阈值 --min-relevance {data.get('min_relevance')}）",
        ]
        # 先告诉 Agent "该看哪几页"，避免逐页导出把上下文灌满
        if must_view:
            lines.append(
                f"必看页（relevance >= {data.get('min_relevance')}）：p"
                + "、p".join(str(p) for p in must_view)
            )
        else:
            lines.append(
                f"没有 relevance >= {data.get('min_relevance')} 的页；"
                "可降低 --min-relevance 或按 medium/low 页按需查看。"
            )
        small = summary.get("filtered_small_images") or 0
        if small:
            lines.append(
                f"另有 {small} 张 logo/图标级小图已排除出优先级判定（原始数据仍保留在 pages[].images[]）"
            )
        for entry in data["pages"]:
            if not entry["images"] and not entry["has_vector_graphics"]:
                continue
            parts = [f"[{entry['priority']}/{entry['recommended_action']}] relevance={entry['relevance']}"]
            if entry["images"]:
                parts.append(f"位图 {entry['image_count']} 个")
            if entry["has_vector_graphics"]:
                parts.append(f"矢量绘图 {entry['drawings']} 条")
            lines.append(f"  p{entry['page']}: " + "，".join(parts))
            if entry.get("relevance_reasons"):
                lines.append("      依据：" + "；".join(entry["relevance_reasons"]))
            for img in entry["images"]:
                flags = []
                if img["likely_schematic"]:
                    flags.append("疑似原理图/参考电路")
                # 逐图标注是否被当作 logo/图标级小图排除出判定（原始数据仍在）
                if _is_logo_like_figure(img):
                    flags.append("logo/图标级小图，不参与判定")
                flag = ("  ← " + "，".join(flags)) if flags else ""
                lines.append(
                    f"      xref={img['xref']} {img['width']}x{img['height']} {img['ext']} "
                    f"{img['bytes'] // 1024}KB{flag}"
                )
        if must_view:
            lines.append(
                "⚠ 必看页含图形内容，文本检索读不到图中标注与元件值；"
                "必须用 pdf-extract-figure / pdf-render-page 导出后实际查看。"
                "其余页默认跳过，除非任务确实需要（封装图/时序图按需查看）。"
            )
    _emit(data, args, "\n".join(lines))
    return 0 if not data.get("error") else 2


def cmd_pdf_extract_figure(args: argparse.Namespace) -> int:
    from .parsers.datasheet_index import extract_pdf_figure

    data = extract_pdf_figure(
        Path(args.file),
        args.xref,
        Path(args.out_dir),
        search_dirs=_pdf_search_dirs(args),
    )
    if data.get("error"):
        lines = [f"错误[{data.get('error_code')}]：{data['error']}"]
    else:
        lines = [
            f"已导出 {data['out']}（{data['width']}x{data['height']}，{data['bytes']} 字节）",
            f"sha256={data['sha256']}",
            "下一步：实际查看该图片，读出图中元件位号、取值与连接关系。",
        ]
    _emit(data, args, "\n".join(lines))
    return 0 if not data.get("error") else 2


def cmd_pdf_render_page(args: argparse.Namespace) -> int:
    from .parsers.datasheet_index import render_pdf_page

    data = render_pdf_page(
        Path(args.file),
        args.page,
        Path(args.out_dir),
        zoom=args.zoom,
        search_dirs=_pdf_search_dirs(args),
    )
    if data.get("error"):
        lines = [f"错误[{data.get('error_code')}]：{data['error']}"]
    else:
        lines = [
            f"已渲染 {data['out']}（{data['width']}x{data['height']}，放大 {data['zoom']:g} 倍）",
            "下一步：实际查看该图片。低分辨率位图必须放大后再读，否则元件值易看错。",
        ]
    _emit(data, args, "\n".join(lines))
    return 0 if not data.get("error") else 2


def cmd_report_check(args: argparse.Namespace) -> int:
    """检查 report.md 与 design-proposal.json 的一致性（SKILL.md §6.1）。"""

    from .reportcheck import check_report

    data = check_report(
        Path(args.report),
        Path(args.proposal),
        line_target=args.line_target,
        line_hard=args.line_hard,
        strict_values=bool(getattr(args, "strict_values", False)),
    )
    if data.get("error"):
        lines = [f"错误[{data.get('error_code')}]：{data['error']}"]
    else:
        lines = [
            f"报告一致性：{'PASS' if data['ok'] else 'FAIL'}"
            f"（错误 {data['error_count']}，告警 {data['warning_count']}）",
            f"篇幅：{data['line_count']} 行（目标 {data['line_target']}，硬上限 {data['line_hard']}）",
        ]
        # 检查顺序必须显式输出：使用者要知道"哪几步工具做了、哪一步没做"，
        # 否则 Schema 门禁短路后会被误读成"后面几步也通过了"。
        steps = data.get("steps") or []
        if steps:
            done = set(data.get("steps_run") or [])
            rendered = []
            for step in steps:
                if step.get("by") == "human":
                    mark = "待人工"
                elif step.get("step") in done:
                    mark = "已执行"
                else:
                    mark = "未执行"
                rendered.append(f"{step.get('title')}({mark})")
            lines.append("检查顺序：" + " → ".join(rendered))
        if data.get("schema_checked") is False:
            lines.append(
                "  ⚠ 提案未通过 Schema 校验，检查**停在第一步**："
                "引用完整性/数值/语义复核均未执行，不能据此认为报告一致。"
            )
        for finding in data["findings"]:
            lines.append(f"  [{finding['level']}] {finding['code']}: {finding['message']}")
        if not data["findings"]:
            lines.append("  Schema、ID 集合、数值出处与单位、语义措辞、篇幅均一致。")
        lines.append(data.get("disclaimer") or "工具 PASS ≠ 设计 PASS，仍需人工复核。")
    _emit(data, args, "\n".join(lines))
    return 0 if not data.get("error") and data["ok"] else 2


def _load_tree(args: argparse.Namespace, design: Design, graph) -> tuple[Any, str]:
    """读取电源树提案；未提供时生成 PROPOSED 草案。"""

    from .power.schema import PowerTree
    from .power.topology import draft_from_candidates

    if getattr(args, "proposal", None):
        path = Path(args.proposal)
        if not path.exists():
            raise FileNotFoundError(f"提案文件不存在：{path}")
        tree = PowerTree.from_json(json.loads(path.read_text(encoding="utf-8")))
        tree.proposal_source = str(path)
        return tree, "proposal"
    tree = draft_from_candidates(design, graph)
    return tree, "draft"


def cmd_power_draft(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .power.topology import draft_from_candidates

    graph = CircuitGraph.build(design)
    tree = draft_from_candidates(design, graph)
    out_path = Path(args.out) if args.out else _outputs_dir(args) / design.design_id / "power_tree.draft.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text(out_path, json.dumps(tree.to_json(), ensure_ascii=False, indent=2))
    text = "\n".join(
        [
            f"草案已写出：{out_path}",
            f"电源输入 {len(tree.sources)} / 电源轨 {len(tree.rails)} / 变换级 {len(tree.stages)} / "
            f"边 {len(tree.edges)} / 负载 {len(tree.loads)} / 待确认 {len(tree.unresolved)}",
            "所有节点与边均为 PROPOSED：必须经数据手册或人工确认后才能升级为 VERIFIED。",
        ]
    )
    return _emit(tree.to_json(), args, text)


def cmd_power_validate(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .power.verifier import verify_power_tree

    graph = CircuitGraph.build(design)
    try:
        tree, origin = _load_tree(args, design, graph)
    except FileNotFoundError as exc:
        return _error(str(exc), error_code="PROPOSAL_NOT_FOUND")
    constraints = []
    if getattr(args, "constraints", None):
        constraints = json.loads(Path(args.constraints).read_text(encoding="utf-8"))
    report = verify_power_tree(design, graph, tree, constraints)
    outputs = _outputs_dir(args) / design.design_id
    out_path = Path(args.out) if args.out else outputs / "verification_report.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "design_id": design.design_id,
        "proposal_source": tree.proposal_source,
        "origin": origin,
        "verification": report,
        "tree_status_counts": report["trust_status_counts"],
        "unresolved_count": len(tree.unresolved),
        "warnings": tree.warnings,
    }
    write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=2))
    lines = [
        f"验证状态：{report['status']}（通过 {report['passed']}，失败 {report['failed']}，降级 {report['adjusted']}）",
        f"可信状态统计：{json.dumps(report['trust_status_counts'], ensure_ascii=False)}",
    ]
    for check in report["checks"]:
        marker = {"PASS": "✓", "FAIL": "✗", "ADJUSTED": "↓", "INFO": "·"}[check["status"]]
        lines.append(f"  {marker} [{check['code']}] {check['detail']}")
    lines.append(f"报告：{out_path}")
    return _emit(payload, args, "\n".join(lines))


def cmd_power_tree(args: argparse.Namespace) -> int:
    design, code = _get_design(args)
    if design is None:
        return code
    from .power.verifier import verify_power_tree
    from .reports.export import write_all

    graph = CircuitGraph.build(design)
    try:
        tree, origin = _load_tree(args, design, graph)
    except FileNotFoundError as exc:
        return _error(str(exc), error_code="PROPOSAL_NOT_FOUND")
    constraints = []
    if getattr(args, "constraints", None):
        constraints = json.loads(Path(args.constraints).read_text(encoding="utf-8"))
    report = verify_power_tree(design, graph, tree, constraints)
    outputs = _outputs_dir(args) / design.design_id
    written = write_all(tree, design, outputs)
    verification_path = outputs / "verification_report.json"
    write_json(
        verification_path,
        {
            "design_id": design.design_id,
            "proposal_source": tree.proposal_source,
            "origin": origin,
            "verification": report,
            "tree_status_counts": report["trust_status_counts"],
            "unresolved": tree.unresolved,
            "warnings": tree.warnings,
        },
        indent=2,
    )
    counts = report["trust_status_counts"]
    text = "\n".join(
        [
            f"电源树已导出（来源：{'Agent 提案' if origin == 'proposal' else '自动草案'}）",
            f"验证状态：{report['status']}（失败 {report['failed']}，降级 {report['adjusted']}）",
            f"可信状态：VERIFIED {counts.get('VERIFIED', 0)} / PROPOSED {counts.get('PROPOSED', 0)} / "
            f"REJECTED {counts.get('REJECTED', 0)}",
            f"电源输入 {len(tree.sources)} / 电源轨 {len(tree.rails)} / 变换级 {len(tree.stages)} / "
            f"边 {len(tree.edges)} / 负载 {len(tree.loads)} / 待确认 {len(tree.unresolved)}",
            "输出文件：",
            *[f"  {k}: {v}" for k, v in written.items()],
            f"  verification: {verification_path}",
        ]
    )
    return _emit(tree.to_json(), args, text)


# ---------------------------------------------------------------- 辅助设计（H2）：附件登记 / 快照 / 上下文
#
# 本段与 H3 段互不依赖：只 import netlist_parser.intake / netlist_parser.context，
# 不改动任何既有命令的行为，便于独立 rebase。


def _intake_roles(pairs: list[str] | None, files: list[str]) -> dict[str, str]:
    """把 `--role` 解析成"文件引用 → 角色"映射。

    两种写法：
    * `--role datasheet`：本批次所有文件同一角色；
    * `--role 路径=datasheet`：逐文件指定（路径需与 --file 完全一致）。
    """

    from .intake import ROLES

    result: dict[str, str] = {}
    shared: str | None = None
    for item in pairs or []:
        if "=" in item:
            name, _, role = item.partition("=")
            result[name.strip()] = role.strip()
        else:
            shared = item.strip()
    if shared is not None:
        for path in files:
            result.setdefault(path, shared)
    for value in result.values():
        if value not in ROLES:
            raise ValueError(f"role={value!r} 不在允许集合 {ROLES} 中")
    return result


def cmd_intake_add(args: argparse.Namespace) -> int:
    """登记一个附件批次（design.md §5）：复制到 inbox/<batch-id>/，不覆盖同名不同内容。"""

    from .intake import IntakeError, IntakeRequest, add_batch

    try:
        roles = _intake_roles(getattr(args, "role", None), list(args.file or []))
    except ValueError as exc:
        return _error(str(exc), error_code="INTAKE_ROLE_INVALID", args=args)
    request = IntakeRequest(
        project_dir=Path(args.dir),
        files=[str(item) for item in (args.file or [])],
        batch_id=getattr(args, "batch_id", None),
        roles=roles,
        document_id=getattr(args, "document_id", None),
        doc_revision=getattr(args, "doc_revision", None),
        license=getattr(args, "license", None),
        visibility=getattr(args, "visibility", None),
        note=getattr(args, "note", None),
    )
    try:
        result = add_batch(request)
    except IntakeError as exc:
        return _error(exc.message, exc.hint, error_code=exc.code, args=args)
    text = "\n".join(
        [
            f"批次：{result['batch_id']}（接收 {result['received_at']}）",
            f"受控副本目录：{result['inbox_dir']}",
            f"复制 {result['copied']} 份，复用 {result['reused']} 份",
            *[
                f"  [{entry['role']}] {entry['stored_relative_path']}"
                + (f"（原名 {entry['renamed_from']}，同名不同内容已改名保留）" if entry["renamed_from"] else "")
                + ("（同哈希复用，未再复制）" if entry["deduplicated"] else "")
                for entry in result["entries"]
            ],
            "提示：revision/许可/可见范围未声明时一律 UNKNOWN；下一步用 context-snapshot 固化快照。",
        ]
    )
    return _emit(result, args, text)


def cmd_context_snapshot(args: argparse.Namespace) -> int:
    """按当前附件清单生成无网表资料快照（design.md §5 第 7 条）。"""

    from .context import (
        ContextError,
        build_snapshot,
        compare_snapshots,
        list_snapshots,
        render_snapshot_text,
        write_snapshot,
    )

    project_dir = Path(args.dir)
    try:
        payload = build_snapshot(project_dir)
    except ContextError as exc:
        return _error(exc.message, exc.hint, error_code=exc.code, args=args)
    existing = list_snapshots(project_dir)
    previous = existing[-1] if existing else None
    try:
        path = write_snapshot(project_dir, payload)
    except ContextError as exc:
        # 同一快照重复生成不是错误：内容没变就不该产生新文件
        if exc.code == "SNAPSHOT_ALREADY_EXISTS":
            changes = compare_snapshots(previous, payload)
            result = {
                "schema_version": payload["schema_version"],
                "snapshot_id": payload["snapshot_id"],
                "created": False,
                "path": str(Path(project_dir) / ".hardbuddy" / "manifests" / f"{payload['snapshot_id']}.json"),
                "sources": payload["sources"],
                "changed": changes,
                "diagnostics": ["附件清单与既有快照完全一致，未新建快照"],
            }
            return _emit(result, args, render_snapshot_text(payload) + "\n附件清单未变，复用既有快照")
        return _error(exc.message, exc.hint, error_code=exc.code, args=args)
    result = {
        "schema_version": payload["schema_version"],
        "snapshot_id": payload["snapshot_id"],
        "created": True,
        "path": str(path),
        "sources": payload["sources"],
        "changed": compare_snapshots(previous, payload),
        "diagnostics": [],
    }
    return _emit(result, args, render_snapshot_text(payload, path=path))


def cmd_context_summary(args: argparse.Namespace) -> int:
    """输出任务上下文摘要（design.md §6）：资料/需求/缺口/冲突/查询入口/失效范围。"""

    from .context import ContextError, build_context_summary, render_text

    try:
        summary = build_context_summary(
            Path(args.dir),
            snapshot=getattr(args, "snapshot", None),
            max_documents=getattr(args, "max_documents", None) or 200,
        )
    except ContextError as exc:
        return _error(exc.message, exc.hint, error_code=exc.code, args=args)
    # 需求文件缺失/损坏、存在冲突时，摘要仍然是有效结果，但状态必须是 partial：
    # 不能让"缺口没报出来"被下游读成"资料齐全"。
    partial = summary["requirements"]["reported"] != "LOADED" or bool(summary["conflicts"])
    _emit(summary, args, render_text(summary), envelope_status="partial" if partial else "ok")
    return 0


# ---------------------------------------------------------------- 辅助设计（H3）


def _parse_kv_inputs(pairs: list[str] | None) -> dict[str, str]:
    """把 `--input name=value` 拆成映射；格式错误直接报错，不猜。"""

    result: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"--input 需要 name=value 形式，收到 {item!r}")
        name, _, value = item.partition("=")
        name = name.strip()
        if not name:
            raise ValueError(f"--input 的参数名为空：{item!r}")
        result[name] = value.strip()
    return result


def _unit_overrides(pairs: list[str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"--unit 需要 name=unit 形式，收到 {item!r}")
        name, _, unit = item.partition("=")
        result[name.strip()] = unit.strip()
    return result


def _calc_spec_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """把命令行参数组装成 designcalc 的 spec。

    数值走 `--input`，单位走 `--unit`（二者都必填，缺单位即报错），
    来源走 `--source kind:ref`（可重复，按参数名精确匹配）。
    """

    from .designcalc import SOURCE_KINDS

    values = _parse_kv_inputs(getattr(args, "input", None))
    units = _unit_overrides(getattr(args, "unit", None))
    sources: dict[str, dict[str, Any]] = {}
    positional: list[dict[str, Any]] = []
    for item in getattr(args, "source", None) or []:
        # 先识别最常见的误写 `--source vin=requirement:REQ-1`（参数名写在 kind 前）。
        # 不提前识别的话，下游会报"kind 必须是 [...] 之一，收到 'vin=requirement'"，
        # 读起来像"requirement 不在允许列表里"，把用户引向错误方向（H4 准备阶段实测踩到）。
        head, _, tail = item.partition(":")
        if "=" in head:
            wrong_name, _, wrong_kind = head.partition("=")
            raise ValueError(
                f"--source 的写法是 KIND:REF（不带参数名），收到 {item!r}；"
                f"如果你想给参数 {wrong_name!r} 指定来源，请写 --source {wrong_kind}:{tail}"
                f"（--source 按出现顺序对应 --input）"
            )
        kind, sep, rest = item.partition(":")
        if not sep or not kind or not rest:
            raise ValueError(f"--source 需要 kind:ref 形式（如 requirement:REQ-001），收到 {item!r}")
        name, sep2, ref = rest.partition("=")
        if sep2 and name in values:
            sources[name] = {"kind": kind, "ref": ref}
        else:
            # 无参数名写法：按**出现顺序**依次对应 --input（第 1 个 --source 给第 1 个参数）。
            # 早先的实现是把它们全部塞进 sources["*"]，结果"第 2 个 --source"被静默丢弃，
            # 用户以为每个输入都有自己的出处，实际全部共用第一个出处——出处错配比报错危险得多。
            positional.append({"kind": kind, "ref": rest})
    inputs: dict[str, Any] = {}
    for index, (name, raw) in enumerate(values.items()):
        source = sources.get(name)
        if source is None and index < len(positional):
            source = positional[index]
        if source is None:
            raise ValueError(
                f"参数 {name} 缺少 --source（kind:ref）；计算输入必须有出处"
                f"（--source 按出现顺序对应 --input，共 {len(values)} 个输入、{len(positional)} 个来源）"
            )
        inputs[name] = {"value": raw, "unit": units.get(name), "source": source}
    return {"calc_id": args.calc_id, "inputs": inputs}


def cmd_design_calc(args: argparse.Namespace) -> int:
    """确定性计算（design.md §7「calculation」）。

    * `--list`：列出全部计算器与参数契约；
    * `--spec FILE`：按 JSON 文件批量计算（`{"calculations": [...]}` 或单个 spec）；
    * 否则按 `--input/--unit/--source` 单次计算。

    缺参数返回 `status=BLOCKED`（退出码 0，因为这是**有效结论**：算不了），
    单位错误等输入问题返回非零退出码与稳定 error_code。
    """

    from .designcalc import CalcInputError, compute, compute_from_spec, list_calculators

    if getattr(args, "list_calculators", False):
        items = list_calculators()
        text = "\n".join(
            f"{item['calc_id']}：{item['title']}\n    {item['formula']}\n    参数："
            + "、".join(f"{p['name']}[{p['unit']}]" for p in item["params"])
            for item in items
        )
        return _emit({"calculator_count": len(items), "calculators": items}, args, text)

    try:
        if getattr(args, "spec", None):
            path = Path(args.spec)
            if not path.exists():
                return _error(f"spec 文件不存在：{path}", error_code="FILE_NOT_FOUND", args=args)
            payload = json.loads(path.read_text(encoding="utf-8"))
            specs = payload.get("calculations") if isinstance(payload, dict) else None
            if specs is None:
                specs = [payload]
            if not isinstance(specs, list):
                return _error("spec.calculations 必须是数组", error_code="CALC_ARG_INVALID", args=args)
            records = [compute_from_spec(item) for item in specs]
        else:
            if not getattr(args, "calc_id", None):
                return _error(
                    "需要给出计算器 ID（或用 --list 查看）",
                    "例：design-calc buck-duty-cycle --input vin=12 --unit vin=V --source requirement:REQ-001 ...",
                    error_code="CALC_ARG_INVALID",
                    args=args,
                )
            records = [compute_from_spec(_calc_spec_from_args(args))]
    except CalcInputError as exc:
        return _error(exc.message, None, error_code=exc.code, args=args)
    except ValueError as exc:
        return _error(str(exc), error_code="CALC_ARG_INVALID", args=args)
    except json.JSONDecodeError as exc:
        return _error(f"spec 不是合法 JSON：{exc}", error_code="CALC_ARG_INVALID", args=args)

    payload: Any = records[0].to_json() if len(records) == 1 else {
        "schema_version": "hardbuddy/calculation-batch@1",
        "count": len(records),
        "calculations": [record.to_json() for record in records],
    }
    lines: list[str] = []
    for record in records:
        lines.append(f"[{record.calc_id}] {record.status}  {record.formula}")
        if record.result is not None:
            lines.append(f"  结果：{record.result['value']:.6g} {record.result['unit']}")
        if record.status == "BLOCKED":
            lines.append("  缺参数：" + "、".join(record.missing) + "（工具不填默认值）")
        for warning in record.warnings:
            lines.append("  ⚠ " + warning)
        lines.append("  可信状态：PROPOSED（计算可复算 ≠ 工程结论已核验）")
    return _emit(payload, args, "\n".join(lines))


def cmd_design_proposal_check(args: argparse.Namespace) -> int:
    """校验 design-proposal@1：结构、引用、状态纪律、投产宣称（design.md §7）。"""

    from .proposal import ProposalError, apply_downgrades, check_proposal, load_proposal

    try:
        proposal = load_proposal(args.file)
    except ProposalError as exc:
        return _error(exc.message, error_code=exc.code, args=args)
    base_dir = Path(args.base_dir).resolve() if getattr(args, "base_dir", None) else Path(args.file).resolve().parent
    report = check_proposal(proposal, base_dir=base_dir)
    payload: dict[str, Any] = dict(report)
    if getattr(args, "write_adjusted", None):
        adjusted = apply_downgrades(proposal, report)
        out_path = Path(args.write_adjusted)
        write_json(out_path, adjusted)
        payload["adjusted_written"] = str(out_path)
    counts = report["counts"]
    lines = [
        f"提案 {report.get('proposal_id')}：{report['verdict']}"
        f"（声明 {counts['claims']}，降级 {counts['downgraded']}，错误 {counts['errors']}，告警 {counts['warnings']}）",
        "投产就绪：claimed={claimed} effective={effective}（{reason}）".format(**report["readiness"]),
    ]
    for item in report["diagnostics"]:
        lines.append(f"  [{item['severity']}] {item['code']}: {item['message']}")
    if report["not_covered"]:
        lines.append("未覆盖：" + "；".join(report["not_covered"]))
    _emit(payload, args, "\n".join(lines))
    # FAIL 必须非零退出：不能靠"报告里有 error"让人自己看
    return 0 if report["verdict"] in ("PASS", "ADJUSTED") else 2


def _discover_project_packs(project_dir: Path, kind: str) -> tuple[list[Path], list[str]]:
    """在项目工作空间里发现项目级知识/规则包（architecture.md §4）。

    为什么需要：项目 `knowledge/` 目录由 `project-init` 建好，但此前**没有任何加载路径**——
    把包放进去不会报错、也不会被检索到，属于"看起来能用、实际无效"的静默失败。
    本函数只负责**发现**，不负责合并语义：项目包与共享包各自独立，不跨包去重或覆盖。

    发现规则（显式、可预测，不做递归猜测）：
      * 知识包：`<项目>/knowledge/{notes,components}/*.yaml|yml|json`
      * 规则包：`<项目>/rules/*.yaml|yml|json`
    只收一层，不递归子目录——避免把手册附件、临时文件误当成包。

    返回 `(包路径列表, 诊断列表)`。**解析失败的文件进诊断、不进列表**：
    坏包不能被静默跳过，也不能让整次查询失败（其余包仍可用）。
    """

    from .config.miniyaml import MiniYamlError, load as yaml_load

    if kind == "rule":
        roots = [project_dir / "rules"]
        required_key = "rules"
    else:
        roots = [project_dir / "knowledge" / "notes", project_dir / "knowledge" / "components"]
        required_key = "entries"

    packs: list[Path] = []
    diagnostics: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.iterdir()):
            if not path.is_file() or path.suffix not in (".yaml", ".yml", ".json"):
                continue
            try:
                data = yaml_load(path)
            except MiniYamlError as exc:
                diagnostics.append(f"{path}：解析失败（{exc}），已跳过")
                continue
            if not isinstance(data, dict) or not isinstance(data.get(required_key), list):
                diagnostics.append(f"{path}：缺少 {required_key} 数组，已跳过")
                continue
            packs.append(path)
    return packs, diagnostics


def _find_project_root(*candidates: str | None) -> Path | None:
    """定位项目根：显式 `--dir` > 从 cwd 向上找 `hardbuddy.yaml`。

    与 `NETLIST_PARSER_PROJECT_ROOT` 保持一致
    推导规则一致：项目身份只认 `hardbuddy.yaml`，不认"当前目录碰巧像项目"。
    """

    for candidate in candidates:
        if candidate:
            path = Path(candidate)
            if (path / "hardbuddy.yaml").is_file():
                return path.resolve()
    probe = Path.cwd().resolve()
    for parent in (probe, *probe.parents):
        if (parent / "hardbuddy.yaml").is_file():
            return parent
    return None


def cmd_knowledge_query(args: argparse.Namespace) -> int:
    """最小知识检索：按 subject/tag 精确枚举 + 关键词线索（design.md §6）。

    V0.3.2 没有知识服务；本命令只读 YAML 知识包，**不做语义 top-k 冒充完整枚举**：
    精确命中（subject/tag/ID）与关键词线索分别返回，`complete=false` 表示结果被截断。

    `--pack` 可重复；`--project-dir` 或 cwd 下的 `hardbuddy.yaml` 会额外发现项目级知识包。
    多个包的结果**不合并去重**，按包分组返回，并带 `pack` 字段标明来源。
    """

    from .config.miniyaml import MiniYamlError, load as yaml_load

    explicit = [Path(item) for item in (getattr(args, "pack", None) or [])]
    project_dir = _find_project_root(
        getattr(args, "project_dir", None),
        getattr(args, "dir", None),
    )
    discovered: list[Path] = []
    diagnostics: list[str] = []
    if project_dir is not None:
        discovered, diagnostics = _discover_project_packs(project_dir, "knowledge")

    # 显式 --pack 与自动发现的包可能指向同一文件：按解析后的真实路径去重，
    # 保留"显式优先"的顺序，避免同一条知识出现两次被误读成两条独立依据。
    seen: set[Path] = set()
    paths: list[Path] = []
    for path in [*explicit, *discovered]:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)

    if not paths:
        return _error(
            "没有可检索的知识包：未给 --pack，且当前项目下没有 knowledge/{notes,components}/*.yaml",
            error_code="KNOWLEDGE_PACK_NOT_FOUND",
            args=args,
        )

    subject = getattr(args, "subject", None)
    tag = getattr(args, "tag", None)
    keywords = [item.lower() for item in (getattr(args, "keyword", None) or [])]
    limit = getattr(args, "limit", None) or 200

    packs: list[dict[str, Any]] = []
    total_exact = 0
    total_hints = 0
    lines: list[str] = []
    for path in paths:
        if not path.exists():
            return _error(f"知识包不存在：{path}", error_code="KNOWLEDGE_PACK_NOT_FOUND", args=args)
        try:
            pack = yaml_load(path)
        except MiniYamlError as exc:
            return _error(f"{path} 解析失败：{exc}", error_code="KNOWLEDGE_PACK_INVALID", args=args)
        if not isinstance(pack, dict):
            return _error(f"{path} 顶层必须是映射", error_code="KNOWLEDGE_PACK_INVALID", args=args)
        entries = pack.get("entries") or []
        if not isinstance(entries, list):
            return _error(f"{path} 的 entries 必须是数组", error_code="KNOWLEDGE_PACK_INVALID", args=args)

        exact: list[dict[str, Any]] = []
        hints: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            subjects = entry.get("subjects") or []
            tags = entry.get("tags") or []
            if subject and subject not in subjects:
                continue
            if tag and tag not in tags:
                continue
            summary = {
                "id": entry.get("id"),
                "title": entry.get("title"),
                "subjects": subjects,
                "tags": tags,
                "review_status": entry.get("review_status"),
                "source": entry.get("source"),
                "conditions": entry.get("conditions") or [],
                "limitations": entry.get("limitations") or [],
                "statement": entry.get("statement"),
            }
            if subject or tag:
                exact.append(summary)
            if keywords:
                haystack = " ".join(
                    str(entry.get(key) or "") for key in ("id", "title", "statement", "tags", "subjects")
                ).lower()
                matched = [word for word in keywords if word in haystack]
                if matched:
                    hints.append({**summary, "matched_keywords": matched})
            elif not subject and not tag:
                exact.append(summary)

        total_exact += len(exact)
        total_hints += len(hints)
        packs.append(
            {
                "pack": str(path),
                "pack_id": pack.get("pack_id"),
                "pack_version": pack.get("version"),
                "scope": "project" if path in discovered else "explicit",
                "exact_count": len(exact),
                "hint_count": len(hints),
                "exact": exact[:limit],
                "keyword_hints": hints[:limit],
            }
        )
        lines.append(
            f"知识包 {pack.get('pack_id')} v{pack.get('version')}"
            f"（{'项目' if path in discovered else '显式指定'}）："
            f"精确 {len(exact)} 条，关键词线索 {len(hints)} 条"
        )
        for item in exact[:limit]:
            lines.append(f"  [精确] {item['id']}（{item['review_status']}）{item['title']}")
        for item in hints[:limit]:
            lines.append(
                f"  [线索] {item['id']} 命中 {item['matched_keywords']}（{item['review_status']}）{item['title']}"
            )

    truncated = total_exact > limit or total_hints > limit
    payload = {
        "schema_version": "hardbuddy/knowledge-query@1",
        "project_dir": str(project_dir) if project_dir else None,
        "packs": packs,
        # 兼容单包时代的字段：只有一个包时直接平铺，多包时指向 packs。
        "pack": str(paths[0]) if len(paths) == 1 else None,
        "pack_id": packs[0]["pack_id"] if len(packs) == 1 else None,
        "pack_version": packs[0]["pack_version"] if len(packs) == 1 else None,
        "query": {"subject": subject, "tag": tag, "keywords": getattr(args, "keyword", None) or []},
        "exact_count": total_exact,
        "hint_count": total_hints,
        "complete": not truncated,
        "truncated": truncated,
        "exact": packs[0]["exact"] if len(packs) == 1 else [],
        "keyword_hints": packs[0]["keyword_hints"] if len(packs) == 1 else [],
        "diagnostics": diagnostics,
        "note": "精确枚举与关键词线索分开返回；关键词命中只算定位，不证明语义支持。"
        "多个包按包分组，不做跨包去重或覆盖。",
    }
    if diagnostics:
        lines.append("诊断：" + "；".join(diagnostics))
    return _emit(payload, args, "\n".join(lines))


def cmd_rules_check(args: argparse.Namespace) -> int:
    """按规则包评估可判定规则（rules/ 的最小执行入口）。

    规则判定分三档：PASS / FAIL（must 违反）/ WARN（should 违反）；
    `applies_when` 不匹配 → NOT_APPLICABLE（**不当作通过**）；缺观测值 → BLOCKED。
    """

    from .config.miniyaml import MiniYamlError, load as yaml_load
    from .designcalc import CalcInputError, evaluate_rules

    path = Path(args.pack)
    if not path.exists():
        return _error(f"规则包不存在：{path}", error_code="RULE_PACK_NOT_FOUND", args=args)
    try:
        pack = yaml_load(path)
    except MiniYamlError as exc:
        return _error(f"{path} 解析失败：{exc}", error_code="RULE_PACK_INVALID", args=args)
    if not isinstance(pack, dict) or not isinstance(pack.get("rules"), list):
        return _error(f"{path} 缺少 rules 数组", error_code="RULE_PACK_INVALID", args=args)
    try:
        values = _parse_kv_inputs(getattr(args, "observe", None))
        units = _unit_overrides(getattr(args, "unit", None))
        context = _parse_kv_inputs(getattr(args, "context", None))
    except ValueError as exc:
        return _error(str(exc), error_code="RULE_ARG_INVALID", args=args)
    observed = {
        name: ({"value": float(raw), "unit": units.get(name)} if _is_number(raw) else {"value": raw, "unit": units.get(name)})
        for name, raw in values.items()
    }
    try:
        report = evaluate_rules(pack["rules"], observed, context=context)
    except CalcInputError as exc:
        return _error(exc.message, error_code=exc.code, args=args)
    report["pack_id"] = pack.get("pack_id")
    report["pack_version"] = pack.get("version")
    summary = report["summary"]
    lines = [
        f"规则包 {report['pack_id']} v{report['pack_version']}：{report['verdict']}"
        f"（PASS {summary['PASS']} / FAIL {summary['FAIL']} / WARN {summary['WARN']} / "
        f"BLOCKED {summary['BLOCKED']} / N/A {summary['NOT_APPLICABLE']}）"
    ]
    for item in report["results"]:
        lines.append(f"  [{item['verdict']}] {item['rule_id']}（{item['strength']}）{item['reason']}")
    _emit(report, args, "\n".join(lines))
    return 0 if report["verdict"] != "FAIL" else 2


def _is_number(text: str) -> bool:
    try:
        float(text)
    except (TypeError, ValueError):
        return False
    return True


# ---------------------------------------------------------------- 参数


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netlist_parser",
        description="HardwareCheck：OrCAD PST 网表确定性解析、查询与电源树候选工具",
    )
    # 全局选项既可放在子命令之前，也可放在之后。
    # 子命令侧用 SUPPRESS 默认值，避免覆盖用户在全局位置给出的值。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data", default=argparse.SUPPRESS, help="真实工程数据目录（默认 ../case）")
    common.add_argument("--netlist-dir", default=argparse.SUPPRESS, help="PST 网表所在目录（多套网表时必填）")
    common.add_argument("--xml", default=argparse.SUPPRESS, help="指定 Capture XML 文件")
    common.add_argument("--bom", default=argparse.SUPPRESS, help="指定 BOM 文件")
    common.add_argument("--design-id", default=argparse.SUPPRESS, help="指定设计 ID")
    common.add_argument("--outputs", default=argparse.SUPPRESS, help="输出根目录（默认 netlist_parser/outputs）")
    common.add_argument("--out", default=argparse.SUPPRESS, help="把 JSON 结果写入指定文件")
    common.add_argument("--format", choices=["json", "text"], default=argparse.SUPPRESS, help="输出格式")
    common.add_argument("--limit", type=int, default=argparse.SUPPRESS, help="结果数量上限")
    common.add_argument("--no-xml", action="store_true", default=argparse.SUPPRESS, help="跳过 XML 解析")
    common.add_argument("--no-bom", action="store_true", default=argparse.SUPPRESS, help="跳过 BOM 解析")
    common.add_argument(
        "--refresh",
        action="store_true",
        default=argparse.SUPPRESS,
        help="忽略缓存强制重新解析（design.md §4.4）",
    )
    common.add_argument(
        "--trace-cache",
        dest="trace_cache",
        action="store_true",
        default=argparse.SUPPRESS,
        help="把缓存判定结果打印到 stderr（排查为何未命中缓存）",
    )
    common.add_argument(
        "--project-id", dest="project_id", default=argparse.SUPPRESS,
        help="工程身份：项目 ID（与 board/revision 同时提供才生效，见 architecture.md §5）",
    )
    common.add_argument("--board-id", dest="board_id", default=argparse.SUPPRESS, help="工程身份：板卡 ID")
    common.add_argument("--revision", default=argparse.SUPPRESS, help="工程身份：设计修订（如 rev-a）")
    common.add_argument("--variant", default=argparse.SUPPRESS, help="工程身份：装配变体（可省略）")
    common.add_argument(
        "--envelope", action="store_true", default=argparse.SUPPRESS,
        help="输出统一响应信封（schema_version/request_id/context/status/data/diagnostics…）",
    )
    common.add_argument("--request-id", dest="request_id", default=argparse.SUPPRESS, help="指定 request_id（便于复现）")
    common.add_argument(
        "--documents", default=argparse.SUPPRESS,
        help="资料登记表路径（默认无；格式见 netlist_parser/documents.py）",
    )

    parser.add_argument("--data", default=None, help="真实工程数据目录（默认 ../case）")
    parser.add_argument("--netlist-dir", default=None, help="PST 网表所在目录（多套网表时必填）")
    parser.add_argument("--xml", default=None, help="指定 Capture XML 文件")
    parser.add_argument("--bom", default=None, help="指定 BOM 文件")
    parser.add_argument("--design-id", default=None, help="指定设计 ID")
    parser.add_argument("--outputs", default=None, help="输出根目录（默认 netlist_parser/outputs）")
    parser.add_argument("--out", default=None, help="把 JSON 结果写入指定文件")
    parser.add_argument("--format", choices=["json", "text"], default="json", help="输出格式")
    parser.add_argument("--limit", type=int, default=200, help="结果数量上限")
    parser.add_argument("--no-xml", action="store_true", help="跳过 XML 解析")
    parser.add_argument("--no-bom", action="store_true", help="跳过 BOM 解析")
    parser.add_argument("--refresh", action="store_true", help="忽略缓存强制重新解析")
    parser.add_argument(
        "--trace-cache", dest="trace_cache", action="store_true", help="把缓存判定打印到 stderr"
    )
    parser.add_argument("--project-id", dest="project_id", default=None, help="工程身份：项目 ID")
    parser.add_argument("--board-id", dest="board_id", default=None, help="工程身份：板卡 ID")
    parser.add_argument("--revision", default=None, help="工程身份：设计修订")
    parser.add_argument("--variant", default=None, help="工程身份：装配变体（可省略）")
    parser.add_argument("--envelope", action="store_true", help="输出统一响应信封")
    parser.add_argument("--request-id", dest="request_id", default=None, help="指定 request_id")
    parser.add_argument("--documents", default=None, help="资料登记表路径")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("inventory", parents=[common], help="生成工程数据清单").set_defaults(func=cmd_inventory)
    sub.add_parser("parse", parents=[common], help="解析 PST/XML/BOM 并写出交付物").set_defaults(func=cmd_parse)
    sub.add_parser("design-summary", parents=[common], help="设计摘要").set_defaults(func=cmd_design_summary)

    p = sub.add_parser("component", parents=[common], help="查询器件、属性与全部引脚")
    p.add_argument("refdes")
    p.set_defaults(func=cmd_component)

    p = sub.add_parser("net", parents=[common], help="查询网络上的全部连接节点")
    p.add_argument("name")
    p.set_defaults(func=cmd_net)

    p = sub.add_parser("pin", parents=[common], help="查询某器件指定物理引脚")
    p.add_argument("refdes")
    p.add_argument("pin")
    p.set_defaults(func=cmd_pin)

    p = sub.add_parser("neighbors", parents=[common], help="查询器件周边连接")
    p.add_argument("refdes")
    p.add_argument("--depth", type=int, default=1)
    p.add_argument("--include-ground", action="store_true")
    p.add_argument(
        "--max-net-nodes",
        type=int,
        default=20,
        help="节点数超过该值的网络折叠为摘要（0 表示不折叠）",
    )
    p.set_defaults(func=cmd_neighbors)

    p = sub.add_parser("search", parents=[common], help="按位号/型号/属性/网络名/引脚名搜索")
    p.add_argument("--keyword", required=True)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("paths", parents=[common], help="查询两个器件之间的受限路径")
    p.add_argument("--from", dest="start", required=True)
    p.add_argument("--to", dest="end", required=True)
    p.add_argument("--max-depth", type=int, default=6)
    p.add_argument("--max-paths", type=int, default=5)
    p.add_argument("--max-fanout", type=int, default=60, help="跳过节点数超过该上限的高扇出网络")
    p.add_argument("--allow-shunt", action="store_true", help="允许从并联支路元件继续扩展")
    p.add_argument("--include-ground", action="store_true", help="允许路径穿越接地网络（默认禁止）")
    p.add_argument("--exclude-net", action="append", default=[], help="排除指定网络（可重复）")
    p.set_defaults(func=cmd_paths)

    sub.add_parser("power-candidates", parents=[common], help="列出候选电源网络与电源器件").set_defaults(
        func=cmd_power_candidates
    )

    p = sub.add_parser("power-draft", parents=[common], help="生成 PROPOSED 电源树草案")
    p.set_defaults(func=cmd_power_draft)

    p = sub.add_parser("power-validate", parents=[common], help="验证电源树提案")
    p.add_argument("--proposal", help="Agent 提出的电源树 JSON（缺省则用自动草案）")
    p.add_argument("--constraints", help="声明式电压约束 JSON（可选）")
    p.set_defaults(func=cmd_power_validate)

    p = sub.add_parser("power-tree", parents=[common], help="验证并导出电源树（JSON/MD/SVG/DOT）")
    p.add_argument("--proposal", help="Agent 提出的电源树 JSON（缺省则用自动草案）")
    p.add_argument("--constraints", help="声明式电压约束 JSON（可选）")
    p.set_defaults(func=cmd_power_tree)

    p = sub.add_parser("power-path", parents=[common], help="沿电源树有向边搜索供电路径")
    p.add_argument("--from", dest="start", required=True, help="起点：节点 ID 或网络名")
    p.add_argument("--to", dest="end", required=True, help="终点：节点 ID 或网络名")
    p.add_argument("--max-depth", type=int, default=8)
    p.add_argument("--max-paths", type=int, default=3)
    p.add_argument("--proposal", help="指定电源树 JSON（缺省用 outputs/<design_id>/power_tree.json）")
    p.set_defaults(func=cmd_power_path)

    p = sub.add_parser("interfaces", parents=[common], help="按名称模式识别接口/总线（线索级）")
    p.add_argument("--pattern", action="append", help="只检测指定模式（可重复）")
    p.set_defaults(func=cmd_interfaces)

    p = sub.add_parser("groups", parents=[common], help="按型号/分类/页面汇总器件")
    p.add_argument("--by", choices=["part", "category", "page"], default="part")
    p.set_defaults(func=cmd_groups)

    p = sub.add_parser("datasheet-lookup", parents=[common], help="按型号查询候选数据手册链接（可选联网）")
    p.add_argument("--mpn", help="型号字符串")
    p.add_argument("--refdes", help="或用位号推导型号（优先取 BOM 型号）")
    p.add_argument("--allow-network", action="store_true", help="显式同意把型号字符串发送到第三方检索服务")
    p.set_defaults(func=cmd_datasheet_lookup)

    p = sub.add_parser("bom-lookup", parents=[common], help="查询位号对应的 BOM 物料")
    p.add_argument("refdes")
    p.set_defaults(func=cmd_bom_lookup)

    sub.add_parser("designs", parents=[common], help="列出工作空间内已登记的设计").set_defaults(
        func=cmd_designs
    )

    # 工程身份沿用全局 --project-id/--board-id/--revision/--variant（避免重复定义导致 argparse 冲突），
    # 必填性由 handler 显式校验并返回稳定 error_code。
    p = sub.add_parser("schema-check", parents=[common], help="按 schema 校验文档或工作空间产物")
    p.add_argument("--list", dest="list_schemas", action="store_true", help="列出可用 schema")
    p.add_argument("--schema", default=None, help="schema id，如 hardbuddy/lock@1")
    p.add_argument("--file", default=None, help="待校验的 JSON 文件")
    p.add_argument("--workspace", action="store_true", help="校验工作空间内所有设计清单")
    p.add_argument("--dir", default=None, help="项目目录（校验其 hardbuddy.yaml）")
    p.set_defaults(func=cmd_schema_check)

    p = sub.add_parser("project-init", parents=[common], help="初始化项目骨架（只补缺失项，不覆盖）")
    p.add_argument("--dir", required=True, help="项目目录（不存在则创建）")
    p.set_defaults(func=cmd_project_init)

    p = sub.add_parser("project-check", parents=[common], help="校验 hardbuddy.yaml")
    p.add_argument("--dir", required=True, help="项目目录")
    p.set_defaults(func=cmd_project_check)

    p = sub.add_parser("lock-write", parents=[common], help="按项目清单 + 输入生成 lock.yaml（不覆盖已有）")
    p.add_argument("--dir", required=True, help="项目目录")
    p.add_argument(
        "--lock-path",
        dest="lock_path",
        default=None,
        help="锁文件路径（默认 <项目>/.hardbuddy/lock.yaml）；--out 只用于响应输出，两者不可相同",
    )
    p.set_defaults(func=cmd_lock_write)

    sub.add_parser(
        "serve",
        parents=[common],
        help="常驻查询：从 stdin 读 JSON 行请求，逐行返回 JSON（Agent 批量查询用）",
    ).set_defaults(func=cmd_serve)

    p = sub.add_parser("findings", parents=[common], help="查看/豁免/推进审查发现（L2 共享层）")
    p.add_argument(
        "finding_action",
        nargs="?",
        choices=["waive", "set"],
        default=None,
        help="waive=豁免；set=迁移状态",
    )
    p.add_argument("--id", dest="finding_id", help="发现 ID（F-xxxxxxxxxxxx）")
    p.add_argument("--status", choices=["OPEN", "CONFIRMED", "DISMISSED", "WAIVED", "UNRESOLVED"])
    p.add_argument("--reason", help="理由（豁免必填）")
    p.add_argument("--actor", default="user", help="操作者（记录在事件里）")
    p.set_defaults(func=cmd_findings)

    sub.add_parser("validate", parents=[common], help="校验解析结果的自洽性").set_defaults(func=cmd_validate)

    # ---- 辅助设计（H3）：确定性计算 / 方案提案校验 / 最小知识检索 ----
    p = sub.add_parser("design-calc", parents=[common], help="确定性电气计算（Buck 占空比/电感/电容/损耗/结温等）")
    p.add_argument("calc_id", nargs="?", help="计算器 ID（如 buck-duty-cycle）；用 --list 查看全部")
    p.add_argument("--list", dest="list_calculators", action="store_true", help="列出全部计算器与参数契约")
    p.add_argument("--spec", help="按 JSON 文件批量计算：{\"calculations\": [{\"calc_id\": ..., \"inputs\": {...}}]}")
    p.add_argument("--input", action="append", metavar="NAME=VALUE", help="参数数值（可重复）")
    p.add_argument("--unit", action="append", metavar="NAME=UNIT", help="参数单位（可重复；缺单位直接报错）")
    p.add_argument(
        "--source",
        action="append",
        metavar="KIND:REF",
        help="输入出处（可重复）：requirement:REQ-001 / datasheet:DS-001:p12 / assumption:A-1 / rule:R-1 / user:me",
    )
    p.set_defaults(func=cmd_design_calc)

    p = sub.add_parser("design-proposal-check", parents=[common], help="校验 design-proposal@1 的结构/引用/状态/投产宣称")
    p.add_argument("--file", required=True, help="提案 JSON 路径")
    p.add_argument("--base-dir", dest="base_dir", help="证据文件相对路径的基准目录（默认提案所在目录）")
    p.add_argument("--write-adjusted", dest="write_adjusted", help="把降级后的提案写到指定文件（不覆盖原文件）")
    p.set_defaults(func=cmd_design_proposal_check)

    p = sub.add_parser("knowledge-query", parents=[common], help="最小知识检索：精确枚举 + 关键词线索（只读 YAML 知识包）")
    p.add_argument("--pack", action="append", help="知识包 YAML 路径（可重复；省略时只查项目级知识包）")
    p.add_argument(
        "--project-dir",
        dest="project_dir",
        help="项目根（含 hardbuddy.yaml）；省略时从 cwd 向上查找。发现 knowledge/{notes,components}/*.yaml",
    )
    p.add_argument("--subject", help="按主题精确过滤（如 buck）")
    p.add_argument("--tag", help="按标签精确过滤（如 inductor）")
    p.add_argument("--keyword", action="append", help="关键词线索（可重复；只算定位，不算语义支持）")
    p.set_defaults(func=cmd_knowledge_query)

    p = sub.add_parser("rules-check", parents=[common], help="按规则包评估可判定规则（PASS/FAIL/WARN/BLOCKED）")
    p.add_argument("--pack", required=True, help="规则包 YAML 路径")
    p.add_argument("--observe", action="append", metavar="NAME=VALUE", help="观测值（可重复）")
    p.add_argument("--unit", action="append", metavar="NAME=UNIT", help="观测值单位（可重复，可选）")
    p.add_argument("--context", action="append", metavar="KEY=VALUE", help="评估上下文（如 topology=buck）")
    p.set_defaults(func=cmd_rules_check)

    # ---- 辅助设计（H2）：附件登记 / 无网表快照 / 上下文摘要 ----
    p = sub.add_parser(
        "intake-add",
        parents=[common],
        help="登记附件批次：复制到 inbox/<batch-id>/，同名不同内容不覆盖，未知元数据写 UNKNOWN",
    )
    p.add_argument("--dir", required=True, help="项目目录（含 hardbuddy.yaml）")
    p.add_argument("--file", action="append", required=True, help="附件路径（可重复；必须真实存在）")
    p.add_argument("--batch-id", dest="batch_id", help="批次 ID（省略则按 UTC 时间自动生成）")
    p.add_argument(
        "--role",
        action="append",
        metavar="[FILE=]ROLE",
        help="资料角色（可重复）：requirement/datasheet/reference-design/project-rule/netlist/bom/unknown；"
        "省略即 unknown（不猜）",
    )
    p.add_argument("--document-id", dest="document_id", help="文档 ID（缺省 UNKNOWN）")
    p.add_argument("--doc-revision", dest="doc_revision", help="文档修订（缺省 UNKNOWN；与设计 revision 分开）")
    p.add_argument("--license", help="许可（缺省 UNKNOWN）")
    p.add_argument(
        "--visibility", choices=["internal", "shared", "public", "UNKNOWN"], help="可见范围（缺省 UNKNOWN）"
    )
    p.add_argument("--note", help="备注（写入登记表）")
    p.set_defaults(func=cmd_intake_add)

    p = sub.add_parser(
        "context-snapshot",
        parents=[common],
        help="按当前附件清单生成无网表资料快照（.hardbuddy/manifests/<snapshot_id>.json，不覆盖旧快照）",
    )
    p.add_argument("--dir", required=True, help="项目目录")
    p.set_defaults(func=cmd_context_snapshot)

    p = sub.add_parser(
        "context-summary",
        parents=[common],
        help="输出任务上下文摘要：资料/需求三类/缺口/冲突/查询入口/相对上一快照的失效范围",
    )
    p.add_argument("--dir", required=True, help="项目目录")
    p.add_argument("--snapshot", help="指定快照 ID（省略取最新；指定但不存在会报 SNAPSHOT_NOT_FOUND）")
    p.add_argument(
        "--max-documents", dest="max_documents", type=int, help="上下文预算：最多纳入多少份附件（默认 200）"
    )
    p.set_defaults(func=cmd_context_summary)

    p = sub.add_parser("datasheet-index", parents=[common], help="建立数据手册索引与候选型号关联")
    p.add_argument("--probe", action="store_true", help="探测首页是否可提取文本（需要 PyMuPDF）")
    p.set_defaults(func=cmd_datasheet_index)

    p = sub.add_parser(
        "datasheet-verify",
        parents=[common],
        help="核验电源树中的手册引用：声明页码上是否真的写着该内容（需要 PyMuPDF）",
    )
    p.add_argument("--tree", default="outputs/41-DT-1V1/power_tree.json", help="电源树 JSON 路径")
    p.set_defaults(func=cmd_datasheet_verify)

    p = sub.add_parser("pdf-search", parents=[common], help="在指定 PDF 中检索关键词（需要 PyMuPDF）")
    p.add_argument("--file", required=True, help="PDF 路径，或裸文件名（自动在 <data>/datasheets 下查找）")
    p.add_argument("--keyword", required=True)
    p.add_argument(
        "--pages",
        type=int,
        nargs="*",
        default=None,
        help="只检索这些页（1-based；越界页码被忽略）",
    )
    p.add_argument(
        "--word",
        action="store_true",
        help="整词匹配（引脚名 EN/SW/PG 建议开启；否则会命中 Converter 等噪声，quota #40）",
    )
    p.set_defaults(func=cmd_pdf_search)

    p = sub.add_parser(
        "pdf-figures",
        parents=[common],
        help="列出手册中的图形内容（内嵌位图 + 矢量绘图），用于发现参考电路/原理图（需要 PyMuPDF）",
    )
    p.add_argument("--file", required=True, help="PDF 路径，或裸文件名（自动在 <data>/datasheets 下查找）")
    p.add_argument(
        "--pages",
        type=int,
        nargs="*",
        default=None,
        help="只检查这些页（1-based；越界页码被忽略）",
    )
    p.add_argument(
        "--min-pixels",
        type=int,
        default=48,
        help="内嵌图最小边长（像素），小于此值视为图标/项目符号并忽略（默认 48）",
    )
    p.add_argument(
        "--min-relevance",
        type=float,
        default=0.5,
        help=(
            "判定'必看页'的相关性阈值 0~1（默认 0.5 = high）。"
            "页眉 logo 等小图不参与判定，因此默认输出只列出真正有参考电路/框图/封装图的页；"
            "设为 0 可恢复'所有含图页都要看'的旧行为"
        ),
    )
    p.set_defaults(func=cmd_pdf_figures)

    p = sub.add_parser(
        "pdf-extract-figure",
        parents=[common],
        help="导出 PDF 内嵌图片对象的原始字节（需要 PyMuPDF）",
    )
    p.add_argument("--file", required=True, help="PDF 路径，或裸文件名")
    p.add_argument("--xref", type=int, required=True, help="图片对象 xref（由 pdf-figures 给出）")
    p.add_argument("--out-dir", required=True, help="导出目录（不存在则创建）")
    p.set_defaults(func=cmd_pdf_extract_figure)

    p = sub.add_parser(
        "pdf-render-page",
        parents=[common],
        help="把整页渲染为 PNG，用于查看矢量原理图或放大低分辨率位图（需要 PyMuPDF）",
    )
    p.add_argument("--file", required=True, help="PDF 路径，或裸文件名")
    p.add_argument("--page", type=int, required=True, help="页码（1-based）")
    p.add_argument("--out-dir", required=True, help="导出目录（不存在则创建）")
    p.add_argument("--zoom", type=float, default=4.0, help="放大倍数（默认 4）")
    p.set_defaults(func=cmd_pdf_render_page)

    p = sub.add_parser(
        "report-check",
        parents=[common],
        help="检查 report.md 与 design-proposal.json 的一致性（ID 集合、数值出处、篇幅）",
    )
    p.add_argument("--report", required=True, help="report.md 路径")
    p.add_argument("--proposal", required=True, help="design-proposal.json 路径")
    p.add_argument("--line-target", type=int, default=250, help="篇幅目标行数（默认 250）")
    p.add_argument("--line-hard", type=int, default=300, help="篇幅硬上限行数（默认 300）")
    p.add_argument(
        "--strict-values",
        action="store_true",
        help=(
            "把 REPORT_VALUE_NOT_SHOWN（计算结果未在报告出现）升为 error。"
            "默认是 warning：报告可以有意省略只用于方案对比的数值。"
            "交付评审前建议开启——实测过 calc 值 3.3、报告只写 13.30 的场景，"
            "默认级别下只是 warning，容易被忽略。"
        ),
    )
    p.set_defaults(func=cmd_report_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    global _CURRENT_ARGS
    _reconfigure_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "limit", None) is None:
        args.limit = 200
    _CURRENT_ARGS = args
    try:
        return args.func(args)
    finally:
        _CURRENT_ARGS = None


if __name__ == "__main__":
    raise SystemExit(main())