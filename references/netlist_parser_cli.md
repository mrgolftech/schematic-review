# 网表解析工具（netlist-parser）命令速查

所有命令均通过 Skill 内置零安装入口调用（记 `<NP> = "<SKILL_DIR>/scripts/netlist-parser.py"`，`<OUT> = "<缓存目录>"`）：

## 1. 建库与确定性体检（阶段 1 必跑）

```powershell
# 扫描工程文件（DAT/XML/BOM/PDF）
python <NP> inventory --data "<项目目录>" --format text

# 解析 OrCAD/Allegro PST DAT 三件套（多套网表时加 --netlist-dir "<allegro路径>"）
python <NP> parse --data "<项目目录>" --outputs "<OUT>" --format text

# 自洽性校验（确认 0 FAIL、自动隔离 NC 伪网）
python <NP> validate --outputs "<OUT>" --format text

# 设计摘要（器件数、真实/伪网络数、页面分布、最大网络）
python <NP> design-summary --outputs "<OUT>" --format text

# 确定性缺陷预扫（共享SW/FB、分裂电源轨、电阻两端同网、封装错配、BOM混包、高危悬空脚）
python "<SKILL_DIR>/scripts/netlist_lint.py" --outputs "<OUT>" --format text
```

## 2. 单条精确查询（子 Agent 核查常用）

| 命令 | 用途 |
|---|---|
| `python <NP> component <位号> --outputs <OUT> --format text` | 查器件库名、Value、JEDEC 封装、所在页与全部 `引脚 → 网络` |
| `python <NP> net <网络名> --outputs <OUT> --format text` | 查网络上全部连接节点（自动标记 `is_pseudo` 伪网） |
| `python <NP> pin <位号> <引脚号> --outputs <OUT> --format text` | 查单个物理引脚名称、属性与对端节点 |
| `python <NP> neighbors <位号> --outputs <OUT> --max-net-nodes 20 --format text` | 查器件周边互联（大电源/地网自动折叠） |
| `python <NP> paths --from <A> --to <B> --max-depth 6 --outputs <OUT> --format text` | 查两器件间串联路径（经过电阻/磁珠/电容/电感） |
| `python <NP> bom-lookup <位号> --outputs <OUT> --format text` | 查位号对应的 BOM 物料行与差异 |
| `python <NP> search --keyword <词> --outputs <OUT> --format text` | 按位号/型号/网络/引脚名全局检索 |
| `python <NP> power-candidates --outputs <OUT> --format text` | 提取候选电源轨、电源芯片、串联件与负载引脚 |
| `python <NP> interfaces --outputs <OUT> --format text` | 按名称模式列出 SPI/I2C/UART/RGMII/USB 等候选总线 |

## 3. 常驻模式（批量查询必用，第 2 条起 ~0.6 ms）

```powershell
@'
{"id":1,"argv":["component","U1","--outputs","<OUT>","--format","json"]}
{"id":2,"argv":["net","VCC_3.3V","--outputs","<OUT>","--format","json"]}
'@ | python <NP> serve
```

## 4. 数据手册 PDF 检索与确定性计算

```powershell
# 检查 PyMuPDF 后端并索引数据手册
python <NP> datasheet-index --data "<项目目录>" --probe --format text

# 按词检索手册页码与原文片段（短词 EN/SW/FB/PG/CS 必须加 --word 防噪声截断！）
python <NP> pdf-search --data "<项目目录>" --file "<手册名.pdf>" --keyword EN --word --format text

# 确定性计算（禁止 LLM 心算分压/限流/RC/时序常数）
python <NP> design-calc --list
python <NP> dynamiccalc --spec "<公式spec.json>" --out "<结果.json>"
```

> **红线提示**：
> - **正确解读 `component` 输出**：例如 `D21 [Diode_TVS_YJ_SM4F28CA] SMBJ60CA 封装=sod-123fl_l2_7-w1_8-ls3_8-bi` 中，`[Diode_TVS_YJ_SM4F28CA]` 是复制旧符号残留的**原库名**（不可当真实型号！），`SMBJ60CA` 对应 PDF 标注的 `Value`，`封装=sod-123fl...` 是实际导到 PCB 的 `JEDEC_TYPE`——发现两者物理不匹配即报**封装错配**；
> - **视觉与网表互补**：电气连通/断路/短接/引脚网络一律以 `component`/`net`/`pin`/`paths` 返回结果为准，不凭 PDF 视觉肉眼臆断；
> - `pdf-search` 返回 `0` 命中且 `truncated=true` 表示“未查完”，不等于手册里没有；
> - `NC` 伪网（`is_pseudo=true`）是 Cadence 网表器对未连引脚的默认集合，**不是物理短接**，但需从中筛查必须外接器件却悬空的引脚（如 `VCAP`、`RESREF`、`BOOT_CFG`）。
