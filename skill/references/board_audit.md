# 多层板、改线与交付核对

## 先分清四件事

1. **原板是谁。** 用已安装运行时执行 `-I -m eda_agent.cli.local --version`，再核对工作台接续指令中的版本、文件、板号和基线。工程包可能不带账号或项目 UUID。此时只能证明文件与板文档关联，不能据此改绑工程。
2. **编辑实现了什么。** 写前保留预期路径和可恢复的基线。编辑器可能在直线相交处自动合段或拆段。按同网、同层、同线宽的几何和覆盖次数比较，另核弧线、泪滴、孔和禁铺区。重编号本身不等于改线。同网旧支路同样可能通过 DRC。记录不同精度的取整与几何表示差异，检查其量级和位置。
3. **重开与制造是否一致。** 核实独立重开读数、落盘文件和从对应状态导出的完整制造包。实铺后再取样，未重建的边框不能作为实铜。换版本时整包换，保留旧包和摘要。导出可能改写客户端元数据，结束时重新读取工程身份和摘要。变化时先核对差异，不把另一次出图当成本次的证据。
4. **哪些结论还有效。** 几何核对、规则检查、仿真和上电测量分别列出。新旧数据只复用未改变的输入及边界条件。可解释且几何等效的导出差异也要留档。没有同版依据的报告只作参考。

## 离线命令

以下用已安装 Skill 的 Python。仅需归档时可省略输入配置，命令不连接编辑器。相对证据路径以配置文件所在目录为准，内联 JSON 以当前目录为准。

```powershell
$py = (Get-Content -Raw -LiteralPath (Join-Path $skill 'runtime.txt')).Trim()
& $py -I -m eda_agent.cli.local board-audit --source .\工程.epro2 --input-file .\核查.json --output-file .\本次结果.json --brief
```

配置可逐项删除。下面的文件名和摘要是占位符。不要为了匹配当前文件而回填本来没有记录的旧证据。

```json
{
  "gerber": "完整制造包.zip",
  "expected": "已确认的预期路径.epcb2",
  "previous": "上次结果.json",
  "evidence": [
    {"kind":"drc","path":"原生检查.json","sha256":"原生检查文件摘要","archive_sha256":"对应归档摘要"},
    {"kind":"thermal","path":"热模型结果.csv","sha256":"结果文件摘要","archive_sha256":"对应归档摘要","gerber_sha256":"制版输入摘要"}
  ]
}
```

- `--source` 支持单一主板的 epro2 和本地 eprj3。目录工程使用相关文件集合摘要。预期路径用独立的 epcb2、原生图元流或已确认的 epro2。不要把实际结果当成预期。缺预期时不判断改线意图。
- 首先读短摘要。按需取完整回执的 `routes.differences`、`copper.issues`、`copper.kelvin`、`risks` 和 `delta`。工作台按物理层、位号或网名定位。并行线、相邻参考面缺口和换层回流孔均为候选，按实接和开关边沿排序。整板大数组只在本机计算。
- `ARCHIVE_ONLY` 表示未提供制造包，归档及所选附加检查未报异常。`CHECKED` 表示所提供范围的制造几何筛查与文件关联未报异常，两者退出码 0。摘要漂移 `STALE` 或疑点 `REVIEW` 退出 1，保留完整回执。输入错误退出 2。报告用新文件，避免覆盖。变更对照标旧件过期后，需确认新基线再交付。
- 外部证据的 `MATCHED` 只说明采集时记录的摘要吻合。DRC 还检查分组、执行失败及违规明细，清洁程度另见 `summary.clean`。缺项 `UNBOUND`。未传 DRC 时结果为空。仿真记录输入、材料、网格、边界、求解器和输出，保留整套散列。
- 制造检查支持嘉立创普通正片、原坐标毫米制 GTL／G1…／GBL 及合并钻孔表。保留空网实体铜盘，机械孔单列。用接点、孔环及铜岛判断连通，核对中心线与内收 5 µm 的线宽和铺铜轮廓。弧线离散，亚纳米平方碎片计数。只识别有充分几何证据的同层矩形分流端测量支路。异形取样、盲埋孔、特殊内电层、异坐标、供电能力和未提供的制造层另核。不能凭筛查结果判定可投板。

## 单独核对物料

用 `material-audit` 检查单一宿主板的 `.epro2` 归档。先核对原理图、PCB 和 Device 库中的身份、值、料号和封装，再按立创 C 号汇总可归并的实装件。采购组保留各封装 UUID 对应的位号。明确不装和机械项不计入采购数量。有冲突的组先复核，不能直接按分组数量下单。

```powershell
& $py -I -m eda_agent.cli.local material-audit --source .\工程.epro2 --input-file .\物料核查.json --output-file .\物料结果.json --brief
```

不传 `--input-file` 可只查归档。下例的 `物料核查.json` 同时核对完整 BOM、封装差异表和两只电阻的备料记录。按实际资料删减选项，示例料号仅适用于对应器件。

```json
{
  "bom": "物料清单.csv",
  "variants": "封装差异.csv",
  "expected": [
    {"designator": "R1", "value": "10kΩ", "supplier_part": "C25804"},
    {"designator": "R2", "value": "10kΩ", "supplier_part": "C25804"}
  ],
  "expected_scope": ["R1", "R2"]
}
```

- `bom` 需覆盖全部实装位号。嘉立创原生 BOM 可用 UTF-8（可带 BOM 标记），支持逗号或制表符分隔。首行应为列名。用 `位号` 或 `Designator` 标识器件，同一格可写 `R1 R2`。提供 `数量` 或 `Qty` 时须与位号个数相符。`状态` 可填装配、不装、机械，缺省为装配。
- 每行实装件至少提供立创号（`Supplier Part`、`LCSC Part #`）、制造商料号（`Manufacturer Part`、`MPN`）或独立 `Value` 列中的一项。含义不明的料号列先核实，再明确标成 `supplier_part` 或 `mpn`。看摘要 `bom_compared_parts` 确认每个字段实际比对了多少个位号。只提供参数时无法核对外部料号，自由文本规格也不会自动拆解。
- `variants` 每行需有「位号、立创号、当前封装、公库封装、保留依据」。程序核对本地封装与料号，按表中依据归组。公库信息需另行查证，封装是否可互换还需核对引脚和焊盘。
- `expected` 用于局部清单。每项包含唯一 `designator` 和至少一个 `value`、`supplier_part`、`mpn`、`device_uuid` 或 `footprint_uuid`。仅在提供 `expected` 时可用 `expected_scope`，列出本次应覆盖的全部位号，以区分漏列、范围外位号和字段不一致。省略范围时只核对所列位号。

`CHECKED` 表示本次范围内未发现差异。遇到 `REVIEW`，从完整报告的 `issues`、`parts` 和 `comparison` 定位旧料号、错值、缺件等问题。核对 `purchase_groups` 和 `catalog_variants` 后再确定采购与生产清单。

## 同版交付核对

在前述 `board-audit` 的 `核查.json` 内加入 `materials` 即可同时审查同一份 `.epro2`。它接受完整的物料核查配置对象。`materials.expected` 是逐件清单，顶层 `expected` 仍是预期路径文件。以下示例要求制造包、BOM、封装差异表、原生 DRC、贴装坐标和计算依据齐全。占位摘要须换成采集时记录的 SHA-256。

```json
{
  "gerber": "完整制造包.zip",
  "materials": {"bom": "物料清单.csv", "variants": "封装差异.csv"},
  "required_evidence": ["gerber", "bom", "variants", "drc", "placement", "calculation"],
  "evidence": [
    {"kind":"drc","path":"原生检查.json","sha256":"检查文件摘要","archive_sha256":"归档摘要"},
    {"kind":"placement","path":"贴装坐标.csv","sha256":"坐标文件摘要","archive_sha256":"归档摘要","gerber_sha256":"制造包摘要"},
    {"kind":"calculation","path":"计算依据.pdf","sha256":"计算文件摘要","archive_sha256":"归档摘要","gerber_sha256":"制造包摘要"}
  ]
}
```

- `required_evidence` 为可选、不重复的类别列表。`gerber`、`bom`、`variants` 取自实际读取的制造包和两张表。同名附件无法替代它们。其余类别逐项匹配 `evidence[].kind`。原生 `drc` 需检查文件和归档摘要，其他附件还需制造包摘要。贴装和计算附件只校验文件关联，内容仍需复核。
- 缺少必需类别会列入 `missing_evidence`。漏件、未绑定或物料疑点触发 `REVIEW`，摘要错版优先标为 `STALE`。已指定路径但文件不存在属于输入错误。报告的 `materials.sources` 保留文件名及摘要。传入上次完整报告 `previous` 时，查看 `delta.changed_materials` 了解对照表或备料记录的变化。
- 未提供 `kind: "quote"` 时，`quote_status` 为 `NOT_PROVIDED`，仅当要求 `quote` 时才因缺报价阻断。提供报价附件后看 `MATCHED`、`UNBOUND` 或 `STALE`。程序不推算价格，也不验证库存、报价明细或有效期。

## 按需测量器件、参数与实铜路径

`drive-review` 可按问题单独使用 `compatibility`、`parameters`、`paths` 或组合检查。同板、跨板的逐盘对照及实铜路径也可用于其他板型。参数算例只适用于所述拓扑。AI 可直接用嘉立创原生 CLI 查库、导出、修改或写脚本，不要求先运行星罗引命令。模型根据资料和任务选择约束，勿要求用户填表。缺证仅标出本项未验，其他项目继续。

`python -m eda_agent.cli.local drive-review --source 当前.epro2 --json '{"paths":{"source":"R34.1","target":"R29.1","kind":"sense"}}' --brief`

可直接读取原生单板导出，只向标准输出返回结果。可选 `--output-file 新报告.json` 保存完整结果，`--input-file 文件.json` 可替代 `--json`。相对路径以配置文件所在目录为准。以下是三种可独立使用的请求，示例位号和电压仅适用于相应样板。

```json
{"compatibility":{"reference":"Q1","candidate":"Q1","candidate_archive":"候选.epro2"}}
```

同板给两个位号即可。查 pin、焊盘几何、同号多盘和未证实项。需要映射时传 `pin_map`，例如 `{"1":"2","2":"1"}`。对比额定参数可传 `ratings` 列表，每项提供 `name`、`unit`、`value`、`source`、适用的 `minimum` 或 `maximum`，并记录 `conditions`。只按同一单位、同一工况的输入做比较。缺资料时看 `rating_summary.unknown`。同脚号、同网名、同 UUID 均不能单独证明可换。检查散热片、钢网、栅极驱动和机械包络等具体条件后，模型自行决定保留、重画或替换。

```json
{"parameters":{"basis":"R9 过流仿真与供电说明","supply_v":3.2,"channels":[{"amp":"U9:D","buffer":"U9:A","shunt":"R34.2","adc":"U1.14","window":["U11:1","U11:2"]}]}}
```

适用于分流器、差分运放和缓冲基准的静态模型。用实际单元名称和分流器热端定位，可省略 `adc`、`window`。若提供上下限比较器，按高窗、低窗顺序排列。可选 `peak_a`、`limits` 和 `corners`。角点供电上下界放在 `corners.supply_v`，失调幅度用 `amp_offset_v`、`comparator_offset_v`，开环增益 `open_loop_gain` 用线性倍数。缺少角点资料时只解释可计算的标称读数。核对非标拓扑时，可直接用原生网表及独立脚本。

```json
{"paths":{"links":[{"source":"R34.1","target":"R29.1","kind":"sense"},{"source":"R34.1","target":"J1.2","kind":"return"},{"source":"U16.5","target":"U13.2","kind":"protection","net":"RUN_Q"}]}}
```

单段只需 `source`、`target`。按问题选填 `kind`、`net`、`max_length_mm`、`max_vias`、`max_detour`。极性标签仅记录设计意图。对照实铜、独立取样支路与共享走线。仅有铺铜连通证据的段不能用直线距离代替电流路径。未测指标不填零。保护行为仍需核实逻辑、手册和实测。

`drive-review` 的退出码 0 表示完成测量并返回数据，包含需要复核的结果。退出码 2 表示请求、文件或全部测量不可用。按 `sections` 读取各项 `status`、`issues`、`unverified` 和 `scope`，不要把退出码或 `CHECKED` 当成设计批准。若选择在交付时纳入这些检查，把上述对象放进 `board-audit` 配置的 `drive` 键。该模式下，选中的检查有疑点会在交付报告中提示 `REVIEW`。省略 `drive` 不会触发这些计算。

## 模型怎样安排复核

先用 [开关回路与干扰复核](switching_noise.md) 从实接管脚识别功能，保留待核项。六层可以逐层查看和复核。现有试布仍限两层和四层，不折叠层序。可把几何筛查当作候选生成器，先查变化网及近邻。光加铜未必有效，敏感线与开关节点的平行长度、边距和参考连续性要逐项对照。固定其他变量后，再给有价值的方案做局部计算。
