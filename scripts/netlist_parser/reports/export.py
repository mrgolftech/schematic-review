"""电源树导出：JSON / Markdown / Mermaid / 自包含 SVG。

不依赖 Graphviz：SVG 由纯 Python 按分层布局生成，便于在无外部工具的
Windows 环境中直接产出可读结果。需要 Graphviz 的用户可用同目录的
``power_tree.dot``（导出时会一并写出）。
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .. import write_text
from ..model.schema import Design
from ..power.schema import PowerTree

STATUS_COLORS = {
    "VERIFIED": ("#e8f5e9", "#2e7d32"),
    "PROPOSED": ("#fff8e1", "#f9a825"),
    "REJECTED": ("#ffebee", "#c62828"),
}


def _node_label(node: Any) -> str:
    if hasattr(node, "net"):
        label = node.net
        voltage = getattr(node, "voltage", None)
        if voltage and voltage.nominal_v is not None:
            label = f"{label}\n{voltage.nominal_v} V"
        return label
    return getattr(node, "id", "?")


def export_json(tree: PowerTree, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, json.dumps(tree.to_json(), ensure_ascii=False, indent=2))
    return path


def render_markdown(tree: PowerTree, design: Design | None = None) -> str:
    lines: list[str] = []
    counts = tree.status_counts()
    lines.append(f"# 电源树 — {tree.design_id}")
    lines.append("")
    lines.append(f"- 生成时间：{tree.generated_at or '未知'}")
    lines.append(f"- 模式版本：`{tree.schema_version}`")
    lines.append(f"- 可信状态统计：VERIFIED {counts.get('VERIFIED', 0)} / "
                 f"PROPOSED {counts.get('PROPOSED', 0)} / REJECTED {counts.get('REJECTED', 0)}")
    if tree.verification:
        lines.append(f"- 验证状态：**{tree.verification.get('status')}**"
                     f"（通过 {tree.verification.get('passed')}，失败 {tree.verification.get('failed')}，"
                     f"降级 {tree.verification.get('adjusted')}）")
    lines.append("")
    lines.append("> 每个节点和边都必须能够追溯到网表/XML/手册。"
                 "VERIFIED 表示连接已由原始网表核实且方向有手册级证据；"
                 "PROPOSED 表示结构合理但证据不足；REJECTED 表示与网表或可靠资料矛盾。")
    lines.append("")

    lines.append("## 1. 电源输入")
    lines.append("")
    if tree.sources:
        lines.append("| ID | 网络 | 类型 | 电压 | 状态 | 证据 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for source in tree.sources:
            voltage = (
                f"{source.voltage.nominal_v} V（{source.voltage.source}）"
                if source.voltage and source.voltage.nominal_v is not None
                else "未知"
            )
            lines.append(
                f"| {source.id} | `{source.net}` | {source.kind} | {voltage} | {source.status} | "
                f"{len(source.evidence)} 条 |"
            )
    else:
        lines.append("_未识别到电源输入。_")
    lines.append("")

    lines.append("## 2. 电源轨")
    lines.append("")
    lines.append("| 电源轨 | 网络 | 电压 | 产出器件 | 负载引脚 | 状态 | 备注 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for rail in tree.rails:
        voltage = (
            f"{rail.voltage.nominal_v} V（{rail.voltage.source}）"
            if rail.voltage and rail.voltage.nominal_v is not None
            else "未知"
        )
        produced = ", ".join(f"{p.refdes}.{p.pin}({p.role or '?'})" for p in rail.produced_by) or "—"
        load_count = len([l for l in tree.loads if l.rail == rail.id])
        lines.append(
            f"| `{rail.net}` | `{rail.net}` | {voltage} | {produced} | {load_count} | {rail.status} | "
            f"{'; '.join(rail.notes) or '—'} |"
        )
    lines.append("")

    lines.append("## 3. 电源变换与串联元件")
    lines.append("")
    lines.append("| 器件 | 类型 | 输入轨 | 输出轨 | 控制/反馈脚 | 状态 | 备注 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for stage in tree.stages:
        control = ", ".join(f"{p.pin}={p.role}" for p in stage.control_pins) or "—"
        lines.append(
            f"| `{stage.refdes}` | {stage.kind} | {stage.input_rail or '—'} | {stage.output_rail or '—'} | "
            f"{control} | {stage.status} | {'; '.join(stage.notes) or '—'} |"
        )
    lines.append("")

    lines.append("## 4. 有向供电边")
    lines.append("")
    lines.append("| 边 | 从 | 到 | 经过器件 | 引脚引用 | 状态 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for edge in tree.edges:
        pins = ", ".join(f"{p.refdes}.{p.pin}" + (f"({p.role})" if p.role else "") for p in edge.pins) or "—"
        lines.append(
            f"| {edge.id} | `{edge.from_id}` | `{edge.to_id}` | {edge.via or '—'} | {pins} | {edge.status} |"
        )
    lines.append("")

    lines.append("## 5. 负载")
    lines.append("")
    lines.append("| 负载 | 器件 | 引脚 | 引脚名 | 网络 | 所属电源轨 | 状态 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    pin_names = {}
    if design is not None:
        for load in tree.loads:
            component = design.components.get(load.refdes)
            if component and load.pin in component.pins:
                pin_names[load.id] = component.pins[load.pin].pin_name or "—"
    for load in tree.loads:
        lines.append(
            f"| {load.id} | `{load.refdes}` | {load.pin} | {pin_names.get(load.id, '—')} | "
            f"`{load.net}` | {load.rail or '未归属'} | {load.status} |"
        )
    lines.append("")

    lines.append("## 6. 待确认问题")
    lines.append("")
    if tree.unresolved:
        for item in tree.unresolved:
            lines.append(
                f"- **{item.get('kind')}**（{item.get('subject')}）：{item.get('question')}"
                f" —— 阻塞证据：{item.get('blocking_evidence')}"
            )
    else:
        lines.append("_无。_")
    lines.append("")

    lines.append("## 7. 验证记录")
    lines.append("")
    if tree.verification:
        for check in tree.verification.get("checks", []):
            lines.append(f"- [{check['status']}] `{check['code']}`：{check['detail']}")
    else:
        lines.append("_尚未执行验证。_")
    lines.append("")

    if tree.warnings:
        lines.append("## 8. 告警")
        lines.append("")
        for warning in tree.warnings:
            lines.append(f"- {warning}")
        lines.append("")
    return "\n".join(lines)


def render_dot(tree: PowerTree) -> str:
    lines = ["digraph power_tree {", '  rankdir=LR;', '  node [shape=box, fontname="Helvetica"];']
    for source in tree.sources:
        fill, stroke = STATUS_COLORS.get(source.status, STATUS_COLORS["PROPOSED"])
        lines.append(
            f'  "{source.id}" [label="{_dot_label(source.net, source.voltage)}", style=filled, '
            f'fillcolor="{fill}", color="{stroke}"];'
        )
    for rail in tree.rails:
        fill, stroke = STATUS_COLORS.get(rail.status, STATUS_COLORS["PROPOSED"])
        lines.append(
            f'  "{rail.id}" [label="{_dot_label(rail.net, rail.voltage)}", style=filled, '
            f'fillcolor="{fill}", color="{stroke}"];'
        )
    for load in tree.loads:
        lines.append(f'  "{load.id}" [label="{load.refdes}.{load.pin}\\n{load.net}", shape=ellipse];')
    for edge in tree.edges:
        style = {"VERIFIED": "solid", "PROPOSED": "dashed", "REJECTED": "dotted"}.get(edge.status, "dashed")
        label = edge.via or ""
        lines.append(f'  "{edge.from_id}" -> "{edge.to_id}" [style={style}, label="{label}"];')
    lines.append("}")
    return "\n".join(lines)


def _dot_label(net: str, voltage: Any) -> str:
    if voltage and voltage.nominal_v is not None:
        return f"{net}\\n{voltage.nominal_v} V"
    return net


def render_mermaid(tree: PowerTree) -> str:
    lines = ["graph LR"]
    for source in tree.sources:
        lines.append(f'  {_mermaid_id(source.id)}["{source.net} (输入)"]:::source')
    for rail in tree.rails:
        label = rail.net + (f" {rail.voltage.nominal_v}V" if rail.voltage and rail.voltage.nominal_v else "")
        lines.append(f'  {_mermaid_id(rail.id)}["{label}"]:::proposed')
    for load in tree.loads:
        lines.append(f'  {_mermaid_id(load.id)}(("{load.refdes}.{load.pin}")):::load')
    for edge in tree.edges:
        lines.append(f'  {_mermaid_id(edge.from_id)} -->|"{edge.via or ""}"| {_mermaid_id(edge.to_id)}')
    lines.append("  classDef source fill:#e3f2fd,stroke:#1565c0;")
    lines.append("  classDef proposed fill:#fff8e1,stroke:#f9a825;")
    lines.append("  classDef load fill:#f3e5f5,stroke:#6a1b9a;")
    return "\n".join(lines)


def _mermaid_id(node_id: str) -> str:
    return "n_" + "".join(ch if ch.isalnum() else "_" for ch in node_id)


def render_svg(tree: PowerTree, width: int = 1180) -> str:
    """分层布局的自包含 SVG：输入在上游，变换器件居中，负载在下游。"""

    source_nodes = [
        {"id": s.id, "label": _node_label(s), "status": s.status, "kind": "source"} for s in tree.sources
    ]
    rail_nodes = [{"id": r.id, "label": _node_label(r), "status": r.status, "kind": "rail"} for r in tree.rails]
    mid_nodes = [
        {"id": n.id, "label": f"{n.net}\n({n.kind})", "status": n.status, "kind": "internal"}
        for n in tree.nodes
    ]
    load_nodes = [
        {"id": l.id, "label": f"{l.refdes}.{l.pin}\n{l.net}", "status": l.status, "kind": "load"}
        for l in tree.loads
    ]

    # 按有向边做最长路径分层：输入在上游、负载在下游。
    # 中间节点（SW 开关节点、内部 LDO 电容节点等）必须一起布局，否则相关边会被画丢。
    all_nodes = source_nodes + rail_nodes + mid_nodes + load_nodes
    node_ids = {node["id"] for node in all_nodes}
    incoming: dict[str, list[str]] = {i: [] for i in node_ids}
    for edge in tree.edges:
        if edge.from_id in node_ids and edge.to_id in node_ids and edge.from_id != edge.to_id:
            incoming[edge.to_id].append(edge.from_id)

    layer_of: dict[str, int] = {}

    def depth(node_id: str, seen: frozenset[str] = frozenset()) -> int:
        if node_id in layer_of:
            return layer_of[node_id]
        if node_id in seen:  # 环路保护；环路本身由验证器单独报告
            return 0
        parents = incoming.get(node_id, [])
        value = 0 if not parents else 1 + max(depth(p, seen | {node_id}) for p in parents)
        layer_of[node_id] = value
        return value

    for node in all_nodes:
        depth(node["id"])

    rail_layer = {r.id: layer_of.get(r.id, 0) for r in tree.rails}
    max_rail_layer = max(rail_layer.values()) if rail_layer else 0
    for load in tree.loads:
        layer_of[load.id] = rail_layer.get(load.rail or "", max_rail_layer) + 1

    layers: dict[int, list[dict[str, Any]]] = {}
    for node in all_nodes:
        layers.setdefault(layer_of.get(node["id"], 0), []).append(node)

    box_w, box_h, gap_x, gap_y = 210, 56, 26, 54
    positions: dict[str, tuple[float, float]] = {}
    margin_x, margin_y = 40, 60
    max_rows = 1
    for index, nodes in sorted(layers.items()):
        per_row = max(1, (width - 2 * margin_x) // (box_w + gap_x))
        rows = (len(nodes) + per_row - 1) // per_row
        max_rows = max(max_rows, rows)
        y = margin_y + index * (box_h + gap_y) * max(1, rows)
        for i, node in enumerate(nodes):
            row, col = divmod(i, per_row)
            x = margin_x + col * (box_w + gap_x)
            positions[node["id"]] = (x, y + row * (box_h + gap_y))

    height = int(margin_y * 2 + (len(layers) + max_rows) * (box_h + gap_y) + 120)
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="Segoe UI, Arial, sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="{margin_x}" y="30" font-size="18" font-weight="600">Power Tree — '
        f'{html.escape(tree.design_id)}（{tree.verification.get("status", "UNVERIFIED") if tree.verification else "UNVERIFIED"}）</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#607d8b"/></marker></defs>',
    ]

    def box(node: dict[str, Any]) -> None:
        x, y = positions[node["id"]]
        fill, stroke = STATUS_COLORS.get(node["status"], STATUS_COLORS["PROPOSED"])
        radius = 8 if node["kind"] != "load" else 26
        parts.append(
            f'<rect x="{x}" y="{y}" width="{box_w}" height="{box_h}" rx="{radius}" ry="{radius}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="1.6"/>'
        )
        text_lines = str(node["label"]).split("\n")
        for line_index, text in enumerate(text_lines):
            ty = y + box_h / 2 + (line_index - (len(text_lines) - 1) / 2) * 16 + 5
            parts.append(
                f'<text x="{x + box_w / 2}" y="{ty:.1f}" font-size="13" text-anchor="middle" '
                f'fill="#263238">{html.escape(text)}</text>'
            )

    for node in source_nodes + rail_nodes + load_nodes:
        box(node)

    for edge in tree.edges:
        start = positions.get(edge.from_id)
        end = positions.get(edge.to_id)
        if not start or not end:
            continue
        x1, y1 = start[0] + box_w, start[1] + box_h / 2
        x2, y2 = end[0], end[1] + box_h / 2
        if x2 < x1:
            x1, x2 = start[0] + box_w / 2, end[0] + box_w / 2
            y1, y2 = start[1] + box_h, end[1]
        dash = {"VERIFIED": "", "PROPOSED": ' stroke-dasharray="6 4"', "REJECTED": ' stroke-dasharray="2 3"'}[
            edge.status
        ]
        parts.append(
            f'<line x1="{x1:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" stroke="#607d8b" '
            f'stroke-width="1.4"{dash} marker-end="url(#arrow)"/>'
        )
        if edge.via:
            parts.append(
                f'<text x="{(x1 + x2) / 2:.0f}" y="{(y1 + y2) / 2 - 6:.0f}" font-size="11" '
                f'text-anchor="middle" fill="#455a64">{html.escape(edge.via)}</text>'
            )

    legend_y = height - 30
    parts.append(
        f'<text x="{margin_x}" y="{legend_y}" font-size="12" fill="#546e7a">'
        "绿色=VERIFIED；黄色=PROPOSED；红色=REJECTED；虚线边=PROPOSED。"
        "每个方框对应一个网络名，可据网络名回到网表逐引脚复核。</text>"
    )
    parts.append("</svg>")
    return "\n".join(parts)


def write_all(tree: PowerTree, design: Design | None, out_dir: Path, stem: str = "power_tree") -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {
        "json": export_json(tree, out_dir / f"{stem}.json"),
        "md": out_dir / f"{stem}.md",
        "svg": out_dir / f"{stem}.svg",
        "mmd": out_dir / f"{stem}.mmd",
        "dot": out_dir / f"{stem}.dot",
    }
    write_text(written["md"], render_markdown(tree, design))
    write_text(written["svg"], render_svg(tree))
    write_text(written["mmd"], render_mermaid(tree))
    write_text(written["dot"], render_dot(tree))
    return written
