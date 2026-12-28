# DeepSeek Harness / WorkBuddy 实战防错手册

本手册面向 **DeepSeek Harness（`.dsh`）**、**WorkBuddy（`.workbuddy-ai`）** 以及任何**无视觉或工具调用容易出错的大模型**。按任务选用下列配方。示意料号、端点、坐标、线宽与工况须换为本次实读。

---

## 先看回执摘要

先加 `--brief --output-file 本次结果.json`。大对象保留在文件中，按需用 `show --input-file 本次结果.json --field candidates.0`。只读回执无须再开客户端。不要对照图重复抄坐标，不给模型反复传整板网表。初筛看候选来源与适用性，入选后核实对应的逐脚连接、材料、封装差异、供回路径、可布线性和三维空间。最终验收检查未展开的失败、未知和截断项。切换来源要重新核对。

- 历史模块按用途命名。同组不同来源分别引用，选择来源的 candidate_number，不把组顺序当编号。原图和复用后的图都要查。查看和追加按 [历史模块](cbb_and_eco.md)。
- 局部试排先看 routing_advice，优先支路、回流与旁路一起比较，未测换层不当成零。按 [电源与试布](power_and_trials.md) 参数执行。

## 一、四条防错规则

1. **用 Python 或 PowerShell 的 ConvertTo-Json 生成请求文件，避免内联引号和编码问题**
   - 复杂请求统一先用一行 Python 写入 UTF-8 文件再传 `--input-file`（虽底层已兼容 UTF-16/GBK，但用 Python 写最稳、绝不丢中文和引号）：
     ```powershell
     $py = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
     & $py -c "import json, pathlib; pathlib.Path('req.json').write_text(json.dumps({'page_name':'电机驱动','inspect_only':True}, ensure_ascii=False), encoding='utf-8')"
     & $py -I -m eda_agent.cli.local schematic --source "$project" --input-file req.json
     ```
   - 简单单字段请求可直接用快捷参数：`--json '{"expand":["schematic_pages","ic_unused_pins"]}'`、`--page 电机驱动`、`--inspect-only`、`--execute`、`--dry-run`。
2. **看不见 SVG 时，直接读文本空间图和导引**
   - `inspect` 返回结果自带 `circuit.summary.pcb_ascii_map`（PCB 字符空间图，标出板框、芯片、接口与空区）与 `summary.schematic_pages` / `summary.ic_unused_pins`；
   - `schematic --inspect-only` 返回 `page_maps[*].ascii_map`（每页原理图字符空间图 + `@OPEN` 推荐空白落点 + 每个器件的精确 `(x, y, rotation, locked)`）；
   - 完整回执可查看 `llm_guidance`（一句话结论 + `next_steps`）。
3. **报错绝不原样重试两次**
   - 若写入后出现错误、超时、reconcile=true 或结果未知，停止该目标写入并只读对账。仅在写前失败且确认原因后修改输入预检。
4. **绝不凭记忆编造立创料号（`Cxxxxx`）或引脚号**
   - 必须从 `inspect`、`reuse` 返回的 `synthesize_blueprint`、原厂手册或嘉立创官方器件搜索获取真实料号与引脚；不确定的参数先 `execute: false` 预检。

---

## 二、六个常用配方（按任务选读）

### 配方 1：首次初始化 / 查看或切换历史库
```powershell
# 1. 先列出本机可选历史库（绝不抢建空白库）
& $py -I -m eda_agent.cli.local init --list-libraries

# 2. 用户说“用默认设置”时，自动绑定唯一库或首次创建空白库
& $py -I -m eda_agent.cli.local init --json '{"mode":"auto","preferences":"使用默认设置"}'

# 3. 用户指定自定义历史库路径时
& $py -I -m eda_agent.cli.local init --switch-library --source "D:\路径\我的历史库.eprj3"
```

### 配方 2：已有工程首次实读与缓存复用
```powershell
& $py -I -m eda_agent.cli.local inspect --source "$project"
```
记下返回的 **`scan`** 运行号（仅在目标和磁盘基线未变化时供支持 scan 的命令复用，检索派生使用 index_run，已落板后换用重开回执或刷新扫描。）。

需要查全部原理图页落点、MCU 空闲脚或 PCB 字符空间图时（直接读缓存，毫秒级返回）：
```powershell
& $py -I -m eda_agent.cli.local inspect --source "$project" --json '{"expand":["schematic_pages","ic_unused_pins","pcb_ascii_map"]}'
```

### 配方 3：原理图智能整理 / 大模型自主拆线重构（`schematic`）
**第 1 步（看图拿坐标）**：
```powershell
& $py -I -m eda_agent.cli.local schematic --source "$project" --page "电机驱动" --inspect-only
```
读 `page_maps[0].ascii_map` 和 `page_maps[0].components`，决定每个要整理器件的新 `(x, y, rotation)`（`rotation` 只能是 `0/90/180/270`）。

**第 2 步（预演 → 实机落盘）**：
将以下 JSON 写入 `rewire.json`（先 `execute: false` 确认 `ok: true`，再加 `--execute` 实机落盘）：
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

### 配方 4：历史模块库检索 → 原生图页直接派生 → 实机落图同步 PCB
**第 1 步（查库）**：
```powershell
& $py -I -m eda_agent.cli.local index --json '{"query":"电机驱动","conditions":{"voltage_max_v":12.6}}'
```
**第 2 步，沿用刚才查到的真实候选。** 要查某份归档时在 `index` 命令加 `--source <历史.epro2>`。检查候选的实际引脚、材料和电源要求。把确认使用的单个候选对象放入 `reuse` 的 `candidate` 字段。下面示例从已核实候选变量生成请求，路径由模型指定。

```powershell
$request = @{
    candidate = $candidate
    scan = $scan
    channels = @(@{
        prefix = 'M5'
        origin_x = 200
        origin_y = 240
        pcb_anchor_x_mil = 2400
        pcb_anchor_y_mil = 1200
        port_map = @{ IN1 = 'M5_IN1'; IN2 = 'M5_IN2' }
    })
}
$request | ConvertTo-Json -Depth 32 | Set-Content -Encoding UTF8 ./reuse.json
& $py -I -m eda_agent.cli.local reuse --input-file ./reuse.json --output-file .\derived.json
```

蓝图派生支持图页、显式工程和归档候选，已打包母版走 `instances`。示例位置和端口必须按宿主及原始网名调整。若缺料，根据 `missing_material_bindings` 用历史位号作键补齐 `material_bindings`，核对封装与脚号后再派生。若出现图板差异先查明原因。

**第 3 步，把通过预检的蓝图交给合成入口。** 首先检查返回的 `source_members`、`copied_segments`、`pcb_target_poses`、共享网与通道私网。蓝图为对象。同步 PCB 不会自动应用单独给出的 PCB 位姿。

```powershell
$derived = Get-Content -LiteralPath .\derived.json -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $derived.ok) { throw '先核对蓝图的材料和逐脚连接问题' }
$request = @{
    source = $project
    scan = $scan
    page_name = $targetPage
    blueprint = $derived.synthesize_blueprint
    sync_pcb = $true  # 本例包含 PCB 同步。仅落原理图时用 $false 并跳过 PCB 布局。
}
$request | ConvertTo-Json -Depth 32 | Set-Content -Encoding UTF8 .\synth.json
& $py -I -m eda_agent.cli.local synthesize --input-file .\synth.json --dry-run
```

已委托新增电路且预演通过时，使用同一请求的 `--execute` 入口，再核对重开结果。

### 配方 5：无合适历史模块时，自主设计缺失电路并落图（`synthesize`）
1. 先从 `inspect` 的 `ic_unused_pins` 找到真实空闲脚（如 `U6.47 / PA27`），从 `schematic_pages` 拿到目标页 `suggested_open_anchor`。
2. 先单独用 `divider` 计算所选工况，核验结果、实际物料与手册。计算不会替你修改蓝图中的阻容或料号。下例假设实读可用脚是 U6.47，需明确 `host_pin_links`，仅把网命名为 PA27 无法接通原本悬空的脚。
3. 写 `synth.json`（先 `--dry-run` 预检通过，再 `--execute` 落图同步 PCB）：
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

### 配方 6：PCB 可布线性优化、动态预留区与自然语言 ECO 改版
- **可布线性选优（`explore`）**　传 `scan`、可移动的 `targets`、固定项和预留区，设置 `"search":{"sort":"routing","step_mil":10,"rotations":[0,90,180,270]}`。省略步长时用 10 mil 搜索网格，这仅是试排参数。优先连接可传顶层 `priority_pairs`，不清楚脚号时留空由工具按真实连线提取。先读 `routing_advice` 的试探范围和未覆盖数，勿抄候选首行。仅 `DRAFT_CANDIDATE` 给出可进入草案的位姿。`REVIEW_TRADEOFF` 要先核对退化代价，其余结果保留原布局。试算不代表已经布线。
- **临时预留区（`explore`）**：叠加 `reserved_zones: [{"id":"sensor","name":"传感器区","corner":"top_right","width_mm":15,"height_mm":15,"side":"Top","purpose":"component_clearance"}]` + `relocate_for_zones: true`；若返回 `FIXED_CONFLICT_NEEDS_DECISION`，直接把冲突和选项问用户，绝不暗移固定件。
- **自然语言改版（`eco`）**：传 `source`、`scan`、`intent`、`remove_components`、`keep_components`、`value_edits` / `add_subcircuit`、`sync_pcb: true`，先 `--dry-run` 核对共享器件保护清单，再 `--execute` 实机执行并检查 `reopened_verification.passed == true`。
