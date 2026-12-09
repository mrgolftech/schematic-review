#!/usr/bin/env python3
"""Export a schematic review Markdown report (with images/) to a clean print-ready PDF.

Features:
- Optional --from-heading to slice from a specific chapter (e.g. "## 三、")
- Uses pandoc with `-f markdown-subscript` so ranges like ~16.5k~33k render cleanly
- Smart aspect-ratio image sizing (2-up grid, wide banners, capped tall stacks)
- Auto-discovers Microsoft Edge or Google Chrome headless for PDF printing
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from PIL import Image


def find_browser() -> str:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    for name in ("msedge", "google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("Neither Microsoft Edge nor Chrome/Chromium was found for headless PDF export.")


CSS = """
@page { size: A4; margin: 13mm 13mm 14mm 13mm; }
body { font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", sans-serif; font-size: 9.6pt; line-height: 1.52; color: #1f2328; margin: 0; }
h1 { font-size: 16pt; color: #16325c; margin: 0 0 10px 0; }
h2 { font-size: 13.5pt; color: #16325c; border-bottom: 2px solid #16325c; padding-bottom: 3px; margin: 16px 0 10px 0; break-after: avoid; }
h2:first-child { margin-top: 0; }
h3.issue-title { font-size: 10.6pt; margin: 12px 0 5px 0; padding: 4px 8px; border-radius: 3px; break-after: avoid; }
.sev-b { background: #fff5f5; border-left: 4px solid #c92a2a; color: #86181d; }
.sev-h { background: #fff9f0; border-left: 4px solid #d9480f; color: #8a2c00; }
.sev-m { background: #f3f8ff; border-left: 4px solid #1864ab; color: #0b3d70; }
.sev-d { background: #f6f8fa; border-left: 4px solid #495057; color: #2b3137; }
ul, ol { margin: 4px 0 8px 0; padding-left: 18px; }
li { margin-bottom: 3px; }
code { font-family: "Consolas", "Courier New", monospace; font-size: 8.6pt; background: #f1f3f5; padding: 1px 4px; border-radius: 3px; color: #0b3d70; }
hr { border: none; border-top: 1px solid #d0d7de; margin: 12px 0; }
.ev-li { list-style: none; margin-left: -18px; margin-top: 4px; }
.ev-label { font-weight: bold; break-after: avoid; margin-bottom: 3px; }
.ev-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 3px; align-items: start; }
.ev-fig { margin: 0; padding: 5px; border: 1px solid #d8dee4; border-radius: 4px; background: #fff; text-align: center; break-inside: avoid; }
.ev-fig.is-wide { grid-column: 1 / -1; }
.ev-fig.is-single { grid-column: 1 / -1; max-width: 84%; margin: 0 auto; }
.ev-fig img { display: block; margin: 0 auto; max-width: 100%; max-height: 54mm; width: auto; height: auto; object-fit: contain; }
.ev-fig.is-wide img { max-height: 46mm; }
.ev-fig.is-single img { max-height: 62mm; }
.ev-fig.is-tall img { max-height: 82mm; }
.ev-fig.is-single.is-tall img { max-height: 92mm; }
.ev-fig figcaption { margin-top: 3px; font-size: 7.8pt; color: #57606a; line-height: 1.3; }
"""


def export_pdf(md_path: Path, pdf_path: Path, from_heading: str | None = None) -> None:
    md_path = md_path.resolve()
    pdf_path = pdf_path.resolve()
    base_dir = md_path.parent
    raw = md_path.read_text(encoding="utf-8")
    if from_heading:
        idx = raw.find(from_heading)
        if idx == -1:
            raise SystemExit(f"Heading marker not found: {from_heading!r}")
        raw = raw[idx:].strip() + "\n"

    # Promote B-xx / H-xx / M-xx / D-xx headings to ### for clean chapter hierarchy
    raw = re.sub(r"^## ([BHMD]-\d{2}[：:])", r"### \1", raw, flags=re.MULTILINE)

    ratios: dict[str, float] = {}
    img_dir = base_dir / "images"
    if img_dir.is_dir():
        for p in img_dir.glob("*"):
            if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                with Image.open(p) as im:
                    ratios[p.name] = im.width / max(im.height, 1)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_md = Path(tmp) / "input.md"
        tmp_html = Path(tmp) / "export.html"
        tmp_md.write_text(raw, encoding="utf-8")
        res = subprocess.run(
            ["pandoc", str(tmp_md), "-f", "markdown-subscript", "-t", "html5", "--wrap=none"],
            capture_output=True, text=True, encoding="utf-8", check=True
        )
        body = res.stdout

        def style_h3(m: re.Match) -> str:
            txt = m.group(1)
            cls = "sev-b" if txt.startswith("B-") else "sev-h" if txt.startswith("H-") else "sev-m" if txt.startswith("M-") else "sev-d"
            return f'<h3 class="issue-title {cls}">{txt}</h3>'

        body = re.sub(r"<h3[^>]*>(.*?)</h3>", style_h3, body)

        ev_pat = re.compile(
            r"<li>\s*(?:<p>)?<strong>(?:对应材料截图|证据截图)</strong>[：:](?:</p>)?\s*<ul>(.*?)</ul>\s*</li>",
            re.DOTALL,
        )

        def build_grid(m: re.Match) -> str:
            imgs = re.findall(r'<img\s+src="([^"]+)"\s+alt="([^"]*)"[^>]*/?>', m.group(1))
            if not imgs:
                return m.group(0)
            figs = []
            for rel_src, alt in imgs:
                p = (base_dir / rel_src).resolve()
                r = ratios.get(p.name, 1.8)
                if len(imgs) == 1:
                    cls = "ev-fig is-single is-tall" if r <= 1.25 else "ev-fig is-single"
                elif r >= 3.6:
                    cls = "ev-fig is-wide"
                elif r <= 1.25:
                    cls = "ev-fig is-tall"
                else:
                    cls = "ev-fig"
                figs.append(f'<figure class="{cls}"><img src="{p.as_uri()}" alt="{alt}"><figcaption>{alt}</figcaption></figure>')
            return f'<li class="ev-li"><div class="ev-label">对应材料截图：</div><div class="ev-grid">{"".join(figs)}</div></li>'

        body = ev_pat.sub(build_grid, body)
        html_doc = f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><style>{CSS}</style></head><body>{body}</body></html>'
        tmp_html.write_text(html_doc, encoding="utf-8")

        browser = find_browser()
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [browser, "--headless=new", "--disable-gpu", "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}", tmp_html.as_uri()],
            check=True,
        )
    print(f"EXPORTED {pdf_path} ({pdf_path.stat().st_size} bytes)")


def main() -> int:
    ap = argparse.ArgumentParser(description="Export review Markdown to print-ready PDF")
    ap.add_argument("--md", required=True, type=Path, help="Input Markdown file")
    ap.add_argument("--pdf", required=True, type=Path, help="Output PDF file")
    ap.add_argument("--from-heading", default=None, help='Optional heading prefix to slice from, e.g. "## 三、"')
    args = ap.parse_args()
    export_pdf(args.md, args.pdf, args.from_heading)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
