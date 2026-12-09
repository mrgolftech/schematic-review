---
name: schematic-review
description: >-
  硬件原理图专项与全面评审总入口。内置 OrCAD/Allegro 确定性网表解析工具（netlist-parser）、
  《原理图评审要素.xlsx》（11大类160项）、PDF 原理图视觉裁切取证工具与排版 PDF 导出工具。
  适用于用户提供原理图 PDF、OrCAD/Allegro 网表（pstxnet.dat/pstxprt.dat/pstchip.dat）、
  BOM、设计报告与数据手册，要求“原理图评审 / 审查原理图 / 检查电路设计 / 核对网表与BOM /
  生成评审意见”时触发。采用“建立资料索引 → 制定评审计划 → 人工确认 → 多子Agent并行核查
  （视觉看PDF + 程序查网表 + 手册依据） → 人工确认 → 汇总与图文PDF交付”闭环流程。
---

# 原理图评审（Schematic Review）

本 Skill 将**视觉检查 PDF 原理图**与**程序确定性解析 OrCAD/Allegro 网表**（内置 `netlist-parser`）深度融合，并结合《原理图评审要素.xlsx》、BOM、设计文档与数据手册，完成可追溯、低误报、分域并行的硬件原理图评审。

> **便携说明**：本 Skill 自包含 `scripts/netlist_parser/` 与 `assets/原理图评审要素.xlsx`，复制到其他机器后只需安装 `requirements.txt` 依赖即可直接运行，无需外部仓库。

## 核心铁律：PDF 原理图 vs 网表解析（netlist-parser）分工与真值边界

由于硬件工程师绘制 OrCAD 原理图时普遍习惯**复制已有器件符号/封装后再改 Value**，同时**视觉读 PDF 原理图存在看错细线/跨页网络/隐蔽打点的误差风险**，本 Skill 强制执行以下**双源互补真值矩阵**（主 Agent 与全体子 Agent 必须无条件遵守）：

| 核查维度 | 权威真值来源 | 禁止行为与交叉核对要求 |
|---|---|---|
| **器件实际型号 / 阻容值** | **PDF 原理图标注（及最新 BOM）** | **严禁**以网表 `pstxprt.dat`/`pstchip.dat` 里的库名 `[part_name]` 或 `primitive`（复制改型常残留旧料号，如 `[SM4F28CA]` 实标 `SMBJ60CA`）覆盖 PDF 型号；手册查找必须按 PDF 标注型号。 |
| **电气连接 / 断路 / 短接 / 悬空 / 跨页网络** | **网表解析工具（`netlist-parser`）** | **严禁**仅凭视觉看 PDF 原理图直接判定“相连/未连/短接/断路”；凡视觉疑似连通或错接，**必须**用 `netlist-parser.py component/net/pin/paths` 拿到确定性网表事实才能定案。 |
| **物理封装兼容性（PCB 焊盘风险）** | **PDF 标注型号 × 网表 `JEDEC_TYPE` 交叉比对** | 网表 `封装=<JEDEC_TYPE>` 决定导到 Allegro PCB 的真实焊盘；若 PDF 型号与 `JEDEC_TYPE` 物理不兼容（如 `SMBJ60CA` 配 `sod-123fl`、`330nH` 库名 `5030` 配 `XFL4020`），直接定性为**封装错配风险**。 |
| **视觉意图与图纸细节（极性/打点/注释/框图）** | **PDF 原理图高清局部视觉检查（`pdf_cropper.py`）** | 用于核查网表无法体现的信息：符号极性/方向、导线交叉误打点原因、红字手写注释（`DNP`/`Td≈1ms`/`限流5A`）、框图与电路页冲突、文字重叠与图框规范；发现视觉异常后仍须回查网表印证电气后果。 |
| **器件电气极限与公式参数** | **原厂 PDF 数据手册（页码实证）+ 程序计算** | 用 `netlist-parser.py pdf-search --word` 查页码与原文，用 `dynamiccalc`/`design-calc` 算分压、限流、RC/时序；缺手册时一律归入`资料不足项`，严禁凭经验臆测。 |

## 路径约定与首次环境自检（`<SKILL_DIR>` 为本 Skill 所在目录）

首次在新机器运行前先确认依赖与 PDF 后端就绪（缺失则执行 `python -m pip install -r "<SKILL_DIR>/requirements.txt"`）：
```powershell
python "<SKILL_DIR>/scripts/netlist-parser.py" datasheet-index --probe --format text
```

- 网表解析工具：`python "<SKILL_DIR>/scripts/netlist-parser.py" ...`
- 网表确定性预扫：`python "<SKILL_DIR>/scripts/netlist_lint.py" ...`
- 评审要素规划：`python "<SKILL_DIR>/scripts/checklist_planner.py" ...`
- PDF 定位与裁切：`python "<SKILL_DIR>/scripts/pdf_cropper.py" ...`
- 报告转排版 PDF：`python "<SKILL_DIR>/scripts/export_review_pdf.py" ...`
- 内置要素表：`"<SKILL_DIR>/assets/原理图评审要素.xlsx"`（若当前项目目录已存在 `原理图评审要素.xlsx`，优先使用项目版）

---

## 五阶段人机协同评审流程（必须按序执行）

### 阶段 1：资料勘察、网表解析建库与《原理图评审资料索引.md》

1. **双源盘点资料**：
   - 扫描工程目录（原理图 PDF、Allegro DAT 三件套、可选 XML、BOM、设计文档、数据手册）；
   - 用 PyMuPDF/`pdf_cropper.py` 速览原理图 PDF 各页标题与框图/电源树页，摸清 `P1~PN` 模块分布与 **PDF 标注的真实器件型号**（避免被网表旧库名或过时设计报告误导）。
2. 建立确定性网表缓存并执行自洽校验与预扫（缓存放在项目外临时目录或 `.netlist_cache/`，不要污染原始只读资料）：
   ```powershell
   python "<SKILL_DIR>/scripts/netlist-parser.py" inventory --data "<项目目录>" --format text
   python "<SKILL_DIR>/scripts/netlist-parser.py" parse --data "<项目目录>" --outputs "<缓存目录>" --format text
   python "<SKILL_DIR>/scripts/netlist-parser.py" validate --outputs "<缓存目录>" --format text
   python "<SKILL_DIR>/scripts/netlist-parser.py" design-summary --outputs "<缓存目录>" --format text
   python "<SKILL_DIR>/scripts/netlist_lint.py" --outputs "<缓存目录>" --format text
   ```
   - 若目录下存在多套网表，`parse` 会拒绝自动选择，此时显式加 `--netlist-dir "<目标allegro目录>"`。
   - 严禁绕过 `netlist-parser` 直接人工猜读大网表，尤其注意 `is_pseudo=true` 的 `'NC'` 伪网络绝不能当物理短接误报。
3. 参照 [report_templates.md](./references/report_templates.md) 在项目根目录生成 **`原理图评审资料索引.md`**，完整登记：
   - 核心资料清单与页码映射（`S-01`~`S-xx`）；
   - 网表统计与 `netlist_lint` 发现的初始异常/封装错配线索；
   - 原理图 vs 设计文档 vs BOM 的明显冲突；
   - 缺失数据手册的在用器件清单。

### 阶段 2：对照《原理图评审要素表》制定《原理图专项评审任务描述.md》

1. 运行要素表解析脚本提取 11 大类 160 项检查要素：
   ```powershell
   python "<SKILL_DIR>/scripts/checklist_planner.py" --format md
   ```
   （若当前项目目录自带 `原理图评审要素.xlsx`，加 `--file "<项目目录>/原理图评审要素.xlsx"`）
2. 结合阶段 1 识别出的本板卡实际模块，将 160 项要素规划为 **4~6 个职责清晰、无遗漏的并行评审专题**（参考典型拆分：`01_器件封装网表与文档一致性`、`02_电源系统与上下电时序`、`03_主控最小系统与核心互联`、`04_高速接口与通信子系统`、`05_协处理器对外接口与DFx规范`），并把超出纯原理图边界的采购/PCB/热风道/外壳安规项统一归入“非原理图阶段待确认项”。
3. 在项目根目录生成 **`原理图专项评审任务描述.md`**，写明：任务目标、拟定真值基准、各专题对应的图纸页码/评审要素编号/重点疑点、以及四类结论输出规范。

---

### 阶段 3：【人工确认关卡 #1】向用户汇报并确认真值与计划（强制暂停）

在派发任何并行子 Agent 之前，**必须向用户展示阶段 1 与阶段 2 的结果并请求确认**：
- 请用户审阅 [原理图评审资料索引.md](原理图评审资料索引.md) 与 [原理图专项评审任务描述.md](原理图专项评审任务描述.md)；
- 明确列出需人工拍板的事项：
  1. **真值基准裁决**（如设计报告与原理图冲突以谁为准、定版电源架构、特定接口的使用场景如板间短距/对外长距）；
  2. **缺失数据手册处理**（是否由用户补充，或允许联网下载官方规格书归档）；
  3. **并行分组计划确认**（是否需要增删专题或追加专项核查）。
- 收到用户回复后，将确认后的裁决更新写入 `原理图专项评审任务描述.md`，再进入阶段 4。

---

### 阶段 4：派发多子 Agent 并行核查，产出带序号的专题评审意见

1. 按确认后的专题数量，并行调用 `invoke_subagent`（`TypeName="self"`，为每个子 Agent 分配清晰的角色名如 `Power & Sequencing Reviewer`），将 [subagent_review_protocol.md](./references/subagent_review_protocol.md) 与 [netlist_parser_cli.md](./references/netlist_parser_cli.md) 的关键约束传递给每个子 Agent。
2. 每个子 Agent 必须遵守**“PDF 视觉 × 网表程序 × 数据手册 × 动态计算”四方对照**：
   - **电气连接/封装/BOM/悬空脚**：一律使用 `scripts/netlist-parser.py`（批量查询走 `serve` 常驻模式）与 `scripts/netlist_lint.py` 实证；
   - **原理图细节（极性/误打点/注释/框图）**：使用 `scripts/pdf_cropper.py` 定位并裁切高清局部 PNG 后用 `read_file` 视觉检查；
   - **手册极限参数与公式**：使用 `netlist-parser.py pdf-search --word` 查页码与原文，使用 `netlist-parser.py dynamiccalc` / `design-calc` 做分压、限流、RC/时序计算，禁止心算。
3. 每个子 Agent 独立在 `评审结果/` 目录下生成带序号的核查意见文档（`01_xxx.md`、`02_xxx.md`、…、`0N_xxx.md`），遵循 [review_rubric_and_gates.md](./references/review_rubric_and_gates.md) 的四类分级格式。

---

### 阶段 5：【人工确认关卡 #2】分报告复核、最终汇总与图文 PDF 交付

1. 全部子 Agent 完成后，**先不要直接定稿最终汇总**——先向用户呈报各序号子报告的初步问题概览、阻断/高风险摘要及待确认疑点，询问用户是否需要：
   - 对特定问题做深入追查或追加专项核查报告（如 `06_系统复位顺序与逻辑专项核查.md`）；
   - 补充业务使用前提或联网下载缺失手册进行二次复评。
2. **待用户明确确认后**，执行二次交叉复核（去重合并、逐条按 [review_rubric_and_gates.md](./references/review_rubric_and_gates.md) 剔除误报与修正细节），生成最终汇总文档 **`评审结果/00_最终汇总评审意见.md`**。
3. **可选图文归档交付**（若用户要求插图或导出 PDF）：
   - 使用 `scripts/pdf_cropper.py` 为汇总意见中引用的原理图页、数据手册页与网表证据截图，统一存入 `评审结果/images/` 并插入 `00_最终汇总评审意见.md`（每张图须视觉复查裁切清晰度）；
   - 使用 `scripts/export_review_pdf.py` 导出控图排版 PDF（可按用户需求传 `--from-heading "## 三、"` 仅保留评审问题正文）。

---

## 按需参考文档

- [网表解析工具命令速查](./references/netlist_parser_cli.md)
- [并行子 Agent 执行规程与提示词模板](./references/subagent_review_protocol.md)
- [分级标准、四类结论与防误报门控规则](./references/review_rubric_and_gates.md)
- [标准交付文档模板（索引/计划/分报告/汇总）](./references/report_templates.md)
