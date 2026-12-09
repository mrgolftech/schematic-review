#!/usr/bin/env python3
"""Deterministic hardware pre-audit linter on netlist-parser circuit.json.

Flags high-confidence structural anomalies before LLM/subagent review:
1. Two-pin passive (R/L/FB) shorted across the same real net (e.g. R29/R30)
2. Multiple ICs sharing local switching/feedback nets (SW/FB/LX/COMP/VCAP)
3. Split power rails with confusingly similar names (e.g. VCC_IN / VCC_12 / VCC_12V)
4. Critical floating pins in pseudo-NC net (VCAP, RESREF, EN, FB, RST, BOOT)
5. Package / library-name vs value conflicts (e.g. SMBJ60CA in sod-123fl, 5030 vs 4020)
6. BOM rows mixing multiple physical JEDEC footprints or part-name voltages
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path


def load_circuit(outputs_dir: Path, design_id: str | None) -> tuple[str, dict]:
    if design_id:
        cpath = outputs_dir / design_id / "circuit.json"
    else:
        cands = sorted(outputs_dir.glob("*/circuit.json"))
        if len(cands) != 1:
            raise SystemExit(f"Need --design-id; found {len(cands)} circuit.json under {outputs_dir}")
        cpath = cands[0]
        design_id = cpath.parent.name
    return design_id, json.loads(cpath.read_text(encoding="utf-8"))


def _power_bucket(name: str) -> str | None:
    up = name.upper()
    if any(k in up for k in ("EN", "PG", "GOOD", "FB", "SW", "RST", "LED", "TX", "RX")):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*V|\b(?:VCC|VDD|VIN|VPA)_(\d+(?:\.\d+)?)\b", up)
    if m:
        return (m.group(1) or m.group(2)) + "V"
    if up in {"VCC_IN", "VIN", "VBUS", "PWR_IN", "12V_IN"}:
        return "INPUT"
    return None


def run_lint(circuit: dict) -> dict:
    comps: dict[str, dict] = circuit.get("components", {})
    nets: dict[str, dict] = circuit.get("nets", {})
    findings: dict[str, list] = {
        "shorted_two_pin_passives": [],
        "shared_local_ic_nets": [],
        "split_or_similar_power_rails": [],
        "critical_floating_pins": [],
        "package_value_mismatches": [],
        "bom_mixed_footprints": [],
    }

    # 1. Two-pin passive (R/L/FB) shorted across the same real net
    for ref, c in sorted(comps.items()):
        if not re.match(r"^(R|L|FB)\d+", ref):
            continue
        pins = list(c.get("pins", {}).values())
        real_nets = [p.get("net") for p in pins if p.get("net") and not p.get("is_no_connect")]
        if len(pins) == 2 and len(real_nets) == 2 and real_nets[0] == real_nets[1]:
            findings["shorted_two_pin_passives"].append({
                "refdes": ref, "value": c.get("value"), "net": real_nets[0], "pages": c.get("pages", [])
            })

    # 2. Multiple ICs sharing local SW/FB/LX/COMP/BST/VCAP pin nets
    local_pin_pat = re.compile(r"^(SW|FB|LX|COMP|BST|BOOT|VCAP|PH)$", re.I)
    for nname, n in sorted(nets.items()):
        if n.get("is_pseudo"):
            continue
        ic_hits = []
        for nd in n.get("nodes", []):
            ref = nd.get("refdes", "")
            pname = (nd.get("pin_name") or "").upper()
            if ref.startswith("U") and local_pin_pat.match(pname):
                ic_hits.append(f"{ref}.{nd.get('physical_pin')}({pname})")
        if len({x.split(".")[0] for x in ic_hits}) > 1:
            findings["shared_local_ic_nets"].append({
                "net": nname, "node_count": len(n.get("nodes", [])), "ic_pins": ic_hits
            })

    # 3. Similar / potentially split power rails (same nominal voltage or input rail)
    rail_buckets: dict[str, list[dict]] = defaultdict(list)
    for nname, n in sorted(nets.items()):
        if n.get("is_pseudo"):
            continue
        b = _power_bucket(nname)
        if b:
            rail_buckets[b].append({"net": nname, "nodes": len(n.get("nodes", [])), "pages": n.get("pages", [])})
    for b, items in sorted(rail_buckets.items()):
        if len(items) > 1 or b == "INPUT":
            findings["split_or_similar_power_rails"].append({"bucket": b, "rails": items})

    # 4. Critical floating pins inside pseudo-NC nets
    crit_pin_pat = re.compile(r"(VCAP|RESREF|RBIAS|ISET|COMP|FB|EN|RST|RESET|BOOT_CFG|VDD|VCC|AVDD)", re.I)
    for nname, n in sorted(nets.items()):
        if not n.get("is_pseudo"):
            continue
        for nd in n.get("nodes", []):
            pname = nd.get("pin_name") or ""
            if crit_pin_pat.search(pname):
                ref = nd.get("refdes", "")
                findings["critical_floating_pins"].append({
                    "refdes": ref, "pin": nd.get("physical_pin"), "pin_name": pname,
                    "pages": comps.get(ref, {}).get("pages", [])
                })

    # 5. Package / library-name vs value mismatch clues
    pkg_re = re.compile(r"(0201|0402|0603|0805|1206|SOD-?123|SMB|SMA|SMC|DO-?214|4020|5030|0503|QFN\d+|BGA\d+)", re.I)
    for ref, c in sorted(comps.items()):
        part = (c.get("part_name") or "")
        val = (c.get("value") or "")
        fp = (c.get("footprint") or "")
        notes = []
        if "SMBJ" in val.upper() and "SMB" not in fp.upper() and "214AA" not in fp.upper():
            notes.append(f"Value {val} expects SMB/DO-214AA, footprint={fp}")
        if re.search(r"0503|5030", part) and re.search(r"4020", fp):
            notes.append(f"Part {part} (5x5mm) vs footprint {fp} (4x4mm)")
        p_sizes = {m.upper() for m in pkg_re.findall(part)}
        f_sizes = {m.upper() for m in pkg_re.findall(fp)}
        if p_sizes and f_sizes and not (p_sizes & f_sizes):
            notes.append(f"Part tokens {sorted(p_sizes)} != footprint tokens {sorted(f_sizes)}")
        if notes:
            findings["package_value_mismatches"].append({
                "refdes": ref, "part_name": part, "value": val, "footprint": fp,
                "pages": c.get("pages", []), "notes": notes
            })

    # 6. BOM rows mixing multiple physical JEDEC footprints
    for row in circuit.get("bom_lines", []):
        refs = row.get("refdes", [])
        fps = defaultdict(list)
        for r in refs:
            if r in comps:
                fps[comps[r].get("footprint") or "UNKNOWN"].append(r)
        if len(fps) > 1:
            findings["bom_mixed_footprints"].append({
                "bom_index": row.get("index"), "mpn": row.get("mpn"), "qty": row.get("quantity"),
                "footprint_groups": {k: v[:8] + (["..."] if len(v) > 8 else []) for k, v in sorted(fps.items())}
            })
    return findings


def main() -> int:
    ap = argparse.ArgumentParser(description="Deterministic hardware pre-audit linter on netlist-parser output")
    ap.add_argument("--outputs", required=True, type=Path, help="netlist-parser outputs directory")
    ap.add_argument("--design-id", default=None, help="Design ID (optional if only one cached design)")
    ap.add_argument("--format", choices=["text", "json"], default="text")
    args = ap.parse_args()
    did, circuit = load_circuit(args.outputs, args.design_id)
    res = {"design_id": did, "lint": run_lint(circuit)}
    if args.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"=== Netlist Lint Report: {did} ===")
        for cat, items in res["lint"].items():
            print(f"\n[{cat}] ({len(items)} 项)")
            for it in items:
                print("  -", json.dumps(it, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
