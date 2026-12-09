# Schematic Review Skill（自包含便携版）

本目录是一个**完全自包含的原理图评审 Skill**，集成了：
- **OrCAD/Allegro 确定性网表解析工具**（`scripts/netlist-parser.py` + `scripts/netlist_parser/`）
- **确定性网表/BOM 预扫工具**（`scripts/netlist_lint.py`）
- **内置《原理图评审要素.xlsx》**（`assets/原理图评审要素.xlsx`，11 大类 160 项）及解析规划器（`scripts/checklist_planner.py`）
- **PyMuPDF 原理图/手册定位裁切工具**（`scripts/pdf_cropper.py`）
- **汇总报告控图转 PDF 工具**（`scripts/export_review_pdf.py`）

## 在其他机器上部署使用

1. 将整个 `schematic-review/` 文件夹复制到目标机器的技能目录，例如：
   - Antigravity 全局技能目录：`~/.gemini/config/skills/schematic-review/`
   - 或通用 Agent 目录：`~/.agents/skills/schematic-review/`（或工作区 `.agents/skills/schematic-review/`）
2. 安装少量纯 Python 依赖（无需 `pip install` 本工具包，直接脚本运行）：
   ```powershell
   python -m pip install -r requirements.txt
   ```
   - 仅运行网表解析核心命令（`parse`/`component`/`net`/`serve` 等）只需 `openpyxl`；
   - 运行 PDF 原理图裁切与手册检索需 `pymupdf` + `pillow`；
   - 运行 `schema-check` 需 `jsonschema`；
   - 运行 `export_review_pdf.py` 导出 PDF 需本机已装 `pandoc` 与 Edge/Chrome 浏览器。
3. 在待评审原理图项目目录中对 Agent 说：“帮我评审当前目录的原理图”，即会自动触发本 Skill。
