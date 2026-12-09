#!/usr/bin/env python3
"""Parse 《原理图评审要素.xlsx》 into structured categories/items for review planning.

Uses project-local 原理图评审要素.xlsx if passed via --file, otherwise falls back to
the skill's bundled assets/原理图评审要素.xlsx.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import openpyxl

DEFAULT_XLSX = Path(__file__).resolve().parents[1] / "assets" / "原理图评审要素.xlsx"

# Items that typically exceed pure schematic review boundary (supply-chain / PCB / mechanical / EMC test)
OUT_OF_SCHEMATIC_HINT = re.compile(
    r"(成熟产品|工程样片|生命周期|采购周期|起定量|焊接工艺|军品|潮湿敏感度|备选|风道|散热器|外壳|屏蔽罩|安规|爬电|电气间隙|等长|差分阻抗|阻抗控制|回流平面|过孔|线束)",
    re.I,
)


def parse_checklist(xlsx_path: Path) -> dict:
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb.active
    categories: list[dict] = []
    current_cat: dict | None = None
    total_items = 0

    for row in range(3, ws.max_row + 1):
        idx_val = ws.cell(row, 1).value
        text_val = None
        for col in range(2, min(ws.max_column, 8) + 1):
            v = ws.cell(row, col).value
            if v is not None and str(v).strip():
                text_val = str(v).strip()
                break
        if idx_val is None and not text_val:
            continue
        idx_str = str(idx_val).strip() if idx_val is not None else ""
        c2_font = ws.cell(row, 2).font
        is_cat = bool(text_val) and (bool(c2_font and c2_font.bold) or text_val.startswith("DFx"))
        if is_cat:
            current_cat = {"id": idx_str, "title": text_val, "items": []}
            categories.append(current_cat)
        elif text_val:
            if current_cat is None:
                current_cat = {"id": "0", "title": "未分类", "items": []}
                categories.append(current_cat)
            scope = "design_confirm_out_of_sch" if OUT_OF_SCHEMATIC_HINT.search(text_val) else "schematic_reviewable"
            current_cat["items"].append({"no": idx_str, "text": text_val, "scope": scope})
            total_items += 1

    return {
        "source": str(xlsx_path),
        "sheet": ws.title,
        "category_count": len(categories),
        "item_count": total_items,
        "categories": categories,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse 原理图评审要素.xlsx for review task planning")
    ap.add_argument("--file", type=Path, default=None, help="Path to 原理图评审要素.xlsx (defaults to bundled copy)")
    ap.add_argument("--format", choices=["md", "json"], default="md")
    args = ap.parse_args()
    xlsx = args.file if args.file else DEFAULT_XLSX
    if not xlsx.exists():
        raise SystemExit(f"Checklist file not found: {xlsx}")
    data = parse_checklist(xlsx)
    if args.format == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"# 原理图评审要素结构化摘要（共 {data['category_count']} 大类 / {data['item_count']} 项）\n")
        print(f"- 来源：`{data['source']}`\n")
        for c in data["categories"]:
            sch_cnt = sum(1 for i in c["items"] if i["scope"] == "schematic_reviewable")
            ext_cnt = len(c["items"]) - sch_cnt
            nos = [i["no"] for i in c["items"] if i["no"]]
            rng = f"#{nos[0]}~#{nos[-1]}" if nos else "-"
            print(f"## {c['id']}. {c['title']}（{rng}，共 {len(c['items'])} 项：原理图可审 {sch_cnt} / 非原理图确认 {ext_cnt}）")
            for it in c["items"]:
                tag = "[非原理图待确认]" if it["scope"] != "schematic_reviewable" else "[原理图可核查]"
                print(f"- #{it['no']} {tag} {it['text']}")
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
