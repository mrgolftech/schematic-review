#!/usr/bin/env python3
"""PyMuPDF schematic & datasheet locator / high-DPI cropper (rotation-aware).

Subcommands:
  search --pdf FILE --terms T1 T2 ... [--page N]
  crop   --pdf FILE --page N --rect X0,Y0,X1,Y1 --out PNG [--dpi 240]
  around --pdf FILE --page N --term KEYWORD --pad L,T,R,B --out PNG [--dpi 240]
  concat --mode h|v --inputs A.png B.png ... --out OUT.png
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pymupdf
from PIL import Image


def cmd_search(args: argparse.Namespace) -> int:
    doc = pymupdf.open(args.pdf)
    pages = [args.page] if args.page else list(range(1, len(doc) + 1))
    out = {}
    for pno in pages:
        page = doc[pno - 1]
        mat = page.rotation_matrix
        page_hits = {}
        for term in args.terms:
            rects = [r * mat for r in page.search_for(term)]
            if rects:
                page_hits[term] = [[round(r.x0), round(r.y0), round(r.x1), round(r.y1)] for r in rects[:6]]
        if page_hits:
            out[f"P{pno}"] = {
                "size": [round(page.rect.width), round(page.rect.height)],
                "rotation": page.rotation,
                "hits": page_hits,
            }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_crop(args: argparse.Namespace) -> int:
    doc = pymupdf.open(args.pdf)
    page = doc[args.page - 1]
    x0, y0, x1, y1 = [float(v) for v in args.rect.split(",")]
    clip = pymupdf.Rect(x0, y0, x1, y1) & page.rect
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    page.get_pixmap(dpi=args.dpi, clip=clip, alpha=False).save(args.out)
    print(f"SAVED {args.out} ({round(clip.width)}x{round(clip.height)}pt @ {args.dpi}dpi)")
    return 0


def cmd_around(args: argparse.Namespace) -> int:
    doc = pymupdf.open(args.pdf)
    page = doc[args.page - 1]
    rects = [r * page.rotation_matrix for r in page.search_for(args.term)]
    if not rects:
        raise SystemExit(f"Term {args.term!r} not found on P{args.page} of {args.pdf}")
    r = rects[args.occurrence]
    pl, pt, pr, pb = [float(v) for v in args.pad.split(",")]
    clip = pymupdf.Rect(r.x0 - pl, r.y0 - pt, r.x1 + pr, r.y1 + pb) & page.rect
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    page.get_pixmap(dpi=args.dpi, clip=clip, alpha=False).save(args.out)
    print(f"SAVED {args.out} rect=({round(clip.x0)},{round(clip.y0)},{round(clip.x1)},{round(clip.y1)})")
    return 0


def cmd_concat(args: argparse.Namespace) -> int:
    imgs = [Image.open(p) for p in args.inputs]
    pad, bg = args.pad, (242, 242, 242)
    if args.mode == "h":
        w = sum(i.width for i in imgs) + pad * (len(imgs) - 1)
        h = max(i.height for i in imgs)
        canvas = Image.new("RGB", (w, h), bg)
        x = 0
        for im in imgs:
            canvas.paste(im, (x, 0))
            x += im.width + pad
    else:
        w = max(i.width for i in imgs)
        h = sum(i.height for i in imgs) + pad * (len(imgs) - 1)
        canvas = Image.new("RGB", (w, h), bg)
        y = 0
        for im in imgs:
            canvas.paste(im, (0, y))
            y += im.height + pad
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    canvas.save(args.out)
    print(f"SAVED {args.out} ({canvas.width}x{canvas.height}px)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PDF schematic/datasheet locator and cropper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("search")
    p1.add_argument("--pdf", required=True)
    p1.add_argument("--terms", nargs="+", required=True)
    p1.add_argument("--page", type=int, default=None)
    p1.set_defaults(func=cmd_search)

    p2 = sub.add_parser("crop")
    p2.add_argument("--pdf", required=True)
    p2.add_argument("--page", type=int, required=True)
    p2.add_argument("--rect", required=True, help="x0,y0,x1,y1 in display pt")
    p2.add_argument("--out", required=True)
    p2.add_argument("--dpi", type=int, default=240)
    p2.set_defaults(func=cmd_crop)

    p3 = sub.add_parser("around")
    p3.add_argument("--pdf", required=True)
    p3.add_argument("--page", type=int, required=True)
    p3.add_argument("--term", required=True)
    p3.add_argument("--pad", default="100,60,120,60", help="left,top,right,bottom pt")
    p3.add_argument("--occurrence", type=int, default=0)
    p3.add_argument("--out", required=True)
    p3.add_argument("--dpi", type=int, default=240)
    p3.set_defaults(func=cmd_around)

    p4 = sub.add_parser("concat")
    p4.add_argument("--mode", choices=["h", "v"], default="h")
    p4.add_argument("--inputs", nargs="+", required=True)
    p4.add_argument("--out", required=True)
    p4.add_argument("--pad", type=int, default=14)
    p4.set_defaults(func=cmd_concat)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
