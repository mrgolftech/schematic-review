#!/usr/bin/env python3
"""Portable zero-install CLI entry point for the bundled OrCAD netlist-parser.

Usage:
    python scripts/netlist-parser.py <subcommand> [args...]
    python scripts/netlist-parser.py parse --data <project_dir> --outputs <cache_dir> --format text
    python scripts/netlist-parser.py serve
    python scripts/netlist-parser.py dynamiccalc --spec <spec.json> --out <out.json>
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "dynamiccalc":
        from netlist_parser.dynamiccalc import main as dyn_main

        return dyn_main(args[1:])
    from netlist_parser.cli import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
