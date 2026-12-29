# 常见误用与按需示例

只读当前卡住的一项。先核对目标、证据版本与已完成的工作，能直接用嘉立创原生能力完成时无需运行下方示例。模型自行组织请求，位号、料号、脚号、坐标、线宽和工况都以本次实读为准。

| 当前问题 | 优先采取的一步 |
|---|---|
| 只有原理图或要查一个 C 号 | 用原生库详情和原理图 BOM，保留未核实的封装、库存和资料。不建库、不要求 PCB |
| 改值后仍是旧料 | 核对实例、Device 和料号。`VERIFIED_PENDING_MATERIAL` 仍待核料，不能签采购结论 |
| 不确定“继续”指什么 | 先读对话中当前任务。确认有工作台交接才读对应草稿，不能用全局最近工程猜目标 |
| 只缺某项工况或模型 | 先核实可读事实。标称、容差、实际工作范围和实测分开。缺项未验，其他项目可继续 |
| 保存超时、锁冲突或意外改网 | 暂停该目标写入，保留原证据并[只读核实](safety_and_interop.md)，不要重发或绕锁 |

---

## 先看回执摘要

支持摘要的动作可用 `--brief --output-file 本次结果.json`。先看状态、核查范围、未验项和副作用。普通字段直接读现有 JSON，精确定位可用 `show --input-file 本次结果.json --field candidates.0`。不为查看详情重开会话或重发修改。初筛看来源与适用性，选定后展开逐脚、封装、供回路径和空间影响。换版后刷新相关证据。

- 历史模块按用途命名。同组不同来源分别引用，选择来源的 candidate_number，不把组顺序当编号。原图和复用后的图都要查。查看和追加按 [历史模块](cbb_and_eco.md)。
- 局部试排先看 routing_advice，优先支路、回流与旁路一起比较，未测换层不当成零。按 [电源与试布](power_and_trials.md) 参数执行。

## 一、四条防错规则

1. **用 Python 或 PowerShell 的 ConvertTo-Json 生成请求文件，避免内联引号和编码问题**
   - 中文或嵌套数据出现转义问题时，可先生成 UTF-8 请求文件，再传 `--input-file`。下例仅诊断原理图。
     ```powershell
     $py = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
     & $py -c "import json, pathlib; pathlib.Path('req.json').write_text(json.dumps({'page_name':'电机驱动','inspect_only':True}, ensure_ascii=False), encoding='utf-8')"
     & $py -I -m eda_agent.cli.local schematic --source "$project" --input-file req.json
     ```
   - 简单请求可直接用 `--json`，图页诊断可选 `--page` 和 `--inspect-only`。先确认动作支持预演，`--dry-run` 不能把任意动作变成只读。`--execute` 仅用于已授权写入。
2. **看不见 SVG 时，直接读文本空间图和导引**
   - `inspect` 返回结果自带 `circuit.summary.pcb_ascii_map`（PCB 字符空间图，标出板框、芯片、接口与空区）与 `summary.schematic_pages` / `summary.ic_unused_pins`；
   - `schematic --inspect-only` 返回 `page_maps[*].ascii_map`（每页原理图字符空间图 + `@OPEN` 推荐空白落点 + 每个器件的精确 `(x, y, rotation, locked)`）；
   - 完整回执可查看 `llm_guidance`（一句话结论 + `next_steps`）。
3. **报错绝不原样重试两次**
   - 若写入后出现错误、超时、reconcile=true 或结果未知，停止该目标写入并只读对账。仅在写前失败且确认原因后修改输入预检。
4. **绝不凭记忆编造立创料号（`Cxxxxx`）或引脚号**
   - 通过嘉立创官方检索和详情核料号，按实际器件、引脚与原厂资料核对。已有 `inspect` 或 `reuse` 的同版证据可复用。预演不能代替资料核实。

---

## 六个独立示例

以下各段按任务选读，不能顺次整篇执行。`$py` 指当前安装的 `runtime.txt` 所列解释器。先查本版动作帮助。示例中的写入选项须有明确目标、授权和可恢复基线才能使用。

### 设置历史库时任选一个操作
```powershell
# 1. 先列出本机可选历史库（绝不抢建空白库）
& $py -I -m eda_agent.cli.local init --list-libraries

# 2. 用户说“用默认设置”时，自动绑定唯一库或首次创建空白库
& $py -I -m eda_agent.cli.local init --json '{"mode":"auto","preferences":"使用默认设置"}'

# 3. 用户指定自定义历史库路径时
& $py -I -m eda_agent.cli.local init --switch-library --source "D:\路径\我的历史库.eprj3"
```

### 只读查看或记忆当前目标

仅查看可直接读原生数据，或用 `review --source`。以下 `inspect` 示例会记忆当前修改工程，适用于用户明确选定目标后。
```powershell
& $py -I -m eda_agent.cli.local inspect --source "$project"
```
记下 `scan` 实读号。仅在目标和磁盘基线未变化时供支持 `scan` 的动作复用。检索派生用 `index_run`。已落板后换用同版重开证据或刷新扫描。

按需展开同一实读的图页、空闲脚或字符空间图。
```powershell
& $py -I -m eda_agent.cli.local inspect --source "$project" --json '{"expand":["schematic_pages","ic_unused_pins","pcb_ascii_map"]}'
```

### 原理图整理与拆线重构
**第 1 步（看图拿坐标）**：
```powershell
& $py -I -m eda_agent.cli.local schematic --source "$project" --page "电机驱动" --inspect-only
```
读 `page_maps[0].ascii_map` 和 `page_maps[0].components`，决定每个要整理器件的新 `(x, y, rotation)`（`rotation` 只能是 `0/90/180/270`）。

**第 2 步（预演 → 实机落盘）**：
已明确授权重排时可用下例。先预演，展开实际变更及风险。目标与基线仍一致且预演符合意图时才加 `--execute`。
```json
{
  "source": "<工程.eprj3>",
  "scan": "<inspect返回的scan>",
  "page_name": "电机驱动",
  "mode": "rewire",
  "placements": {
    "U1": {"x": 1150, "y": 620, "rotation": 0},
    "C39": {"x": 1030, "y": 660, "rotation": 270}
  },
  "sections": [
    {"id": "lf", "title": "一、左前电机驱动", "members": ["U1", "U11", "C39", "C40", "左前1"]}
  ],
  "frame_color": "#A7BCC6",
  "frame_line_width": 0.7,
  "frame_line_type": "solid",
  "frame_title_size": 12,
  "frame_title_color": "#205879",
  "frame_title_align": "left",
  "stub_len_10mil": 25,
  "place_net_flags": true
}
```
```powershell
& $py -I -m eda_agent.cli.local schematic --input-file rewire.json --execute
```
这段示例用于重排电路。仅统一格式时，按[原理图版式](schematic_style.md)处理原生文字和框线，已有规整电路先预演分区。若会移动器件或导线，改用原生接口仅编辑外观。省略说明可能触发自动注释，须核实内容和配色。保留图框、标题栏和手工标注，重开后分别核对 `equivalent: true`、`title_block_preservation.preserved: true` 和逐页版式。

### 查历史资产、派生并落图

先搜索用户点名的来源。已知图页卡号可以直接在派生请求中用 `card_id`，省去检索编号。以下使用全新的输出路径。

```powershell
& $py -I -m eda_agent.cli.local index --json '{"query":"电机驱动","preview_limit":1}' --brief --output-file ./found.json
$found = Get-Content -LiteralPath ./found.json -Raw -Encoding UTF8 | ConvertFrom-Json
```

看摘要中每组的 `sources`，用来源自己的 `candidate_number`，不按屏幕次序猜。按成员、脚网和工况选定后，把编号存入 `$number`。有 `source_check.material_inputs` 时直接按来源位号查原生库和手册。逐项核实后生成 `$bindings`，结构为 `来源位号 → {supplier_part, mpn, manufacturer, part_name, value, package, evidence, note}`，在 note 留下原料、用途、选用依据与未验项。无缺料时初始化为空表。共享网和目标端口独立核实。详见[复用补料](cbb_and_eco.md)。

```powershell
$request = @{
    index_run = $found.run
    candidate_number = $number
    scan = $scan
    source_anchor = $anchor
    shared_nets = $confirmedRails
    channels = @(@{
        prefix = 'M5'
        origin_x = $sheetX
        origin_y = $sheetY
        pcb_anchor_x_mil = $pcbX
        pcb_anchor_y_mil = $pcbY
        port_map = $signalMap
    })
}
if ($bindings.Count) { $request.material_bindings = $bindings }
$request | ConvertTo-Json -Depth 32 | Set-Content -Encoding UTF8 ./reuse.json
& $py -I -m eda_agent.cli.local reuse --input-file ./reuse.json --brief --output-file ./derived.json
$derived = Get-Content -LiteralPath ./derived.json -Raw -Encoding UTF8 | ConvertFrom-Json
```

以上变量由模型从宿主实读和来源生成。独立母版用 `instances`。若仍有 `missing_material_bindings`，引用本次 `reuse_run` 和需改的 `material_bindings`。按原生品名 `part_name` 检查停产标记。核对 `applied_materials`、共享网、各路私网和位姿。派生只产生计划。

```powershell
if (-not $derived.ok) { throw '先处理具体缺项和接线差异' }
@{ scan=$scan; page_name=$targetPage; reuse_run=$derived.run; sync_pcb=$true } |
    ConvertTo-Json | Set-Content -Encoding UTF8 ./synth.json
& $py -I -m eda_agent.cli.local synthesize --source $project --input-file ./synth.json --dry-run --brief
```

已委托新增电路且预演通过时，沿用请求改用 `--execute --output-file ./written.json`。核实重开后的物料和逐脚连接。如需外接控制，落图前在 synthesize 的 `components` 追加已选接口或用 `host_pin_links` 接宿主，核实 `ports`。落图后用 `place` 传 `reopened_run`（written.json 的 run）和 `auto_fit=true` 试排。用 `place_run` 接续预演，只改所需的 `poses`。分组、单件和写入看[局部布局](layout_and_3d.md)。不要重复落图。只需原理图时用 `sync_pcb=$false` 并跳过布局。

### 批量落图接网
1. 先从 `inspect` 的 `ic_unused_pins` 找到真实空闲脚（如 `U6.47 / PA27`），从 `schematic_pages` 拿到目标页 `suggested_open_anchor`。
2. 先单独用 `divider` 计算所选工况，核验结果、实际物料与手册。计算不会替你修改蓝图中的阻容或料号。下例假设实读可用脚是 U6.47，需明确 `host_pin_links`，仅把网命名为 PA27 无法接通原本悬空的脚。
3. 可将下列示意值替换为当前任务核实过的参数，写入 `synth.json`。先 `--dry-run`。确认任务授权和预演结果后才执行 `--execute`，仅原理图任务不要同步 PCB。
```json
{
  "source": "<宿主.eprj3>",
  "scan": "<宿主scan>",
  "page_name": "主控",
  "origin_x": 200,
  "origin_y": 150,
  "divider": {
    "vin_max_v": 12.6,
    "r_top_ohm": 33000,
    "r_bottom_ohm": 10000,
    "adc_vref_v": 3.3,
    "resistor_tolerance_pct": 1.0,
    "resistor_series": "E24",
    "max_source_impedance_ohm": 10000,
    "rated_power_w": 0.1,
    "filter_cap_value": "100nF",
    "filter_cap_rated_v": 16.0
  },
  "blueprint": {
    "name": "电池电压检测",
    "allowed_host_nets": ["12v", "PA27", "GND"],
    "host_pin_links": [{"designator":"U6","pin":"47","net":"PA27","page_name":"主控"}],
    "components": [
      {"designator": "R901", "value": "33k", "supplier_part": "C25890", "pins": {"1": "12v", "2": "PA27"}},
      {"designator": "R902", "value": "10k", "supplier_part": "C25804", "pins": {"1": "PA27", "2": "GND"}},
      {"designator": "C901", "value": "100nF", "supplier_part": "C14663", "pins": {"1": "PA27", "2": "GND"}}
    ]
  },
  "sync_pcb": true
}
```

### 比较布局、预留区与 ECO
- **可布线性选优（`explore`）**　传 `scan`、可移动的 `targets`、固定项和预留区，设置 `"search":{"sort":"routing","step_mil":10,"rotations":[0,90,180,270]}`。省略步长时用 10 mil 搜索网格，这仅是试排参数。优先连接可传顶层 `priority_pairs`，不清楚脚号时留空由工具按真实连线提取。先读 `routing_advice` 的试探范围和未覆盖数，勿抄候选首行。仅 `DRAFT_CANDIDATE` 给出可进入草案的位姿。`REVIEW_TRADEOFF` 要先核对退化代价，其余结果保留原布局。试算不代表已经布线。
- **临时预留区（`explore`）**：叠加 `reserved_zones: [{"id":"sensor","name":"传感器区","corner":"top_right","width_mm":15,"height_mm":15,"side":"Top","purpose":"component_clearance"}]` + `relocate_for_zones: true`；若返回 `FIXED_CONFLICT_NEEDS_DECISION`，直接把冲突和选项问用户，绝不暗移固定件。
- **自然语言改版（`eco`）**：传 `source`、`scan`、`intent`、`remove_components`、`keep_components`、`value_edits` / `add_subcircuit`、`sync_pcb: true`，先 `--dry-run` 核对共享器件保护清单，再 `--execute` 实机执行并检查 `reopened_verification.passed == true`。
