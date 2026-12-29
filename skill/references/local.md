# 按任务查工具与参数

## 优先使用嘉立创原生能力

已有同版资料可以直接复用。接口不确定时查本机帮助。只读查询不用记忆修改目标或打开历史库。直接使用原生功能和自写脚本也遵守[写入与恢复边界](safety_and_interop.md)。

| 任务 | 可直接调用的能力 | 需要额外校验时 |
|---|---|---|
| 查环境、模式、会话 | `lceda-pro doctor`、`mode query`、`session list` | 星罗引本机绑定异常才查本机 `doctor` |
| 查某个器件或网络 | 原生库检索、器件详情、图板网表 | 多页、同名对象及同脚多盘用 `review` 核对，建立修改目标索引再用 `inspect` |
| 少量改图或调整位置 | 核实本版 `SCH_SourcePrimitiveComponent.update` 或 `PCB_PrimitiveComponent.modify` 的对象、单位与参数 | [批量整理](layout_workflow.md)选 `schematic` 或 `place`，受影响网络和非目标对象逐一复核 |
| 查层序、导出制造包 | 核实 `PCB_Layer.getStackup`、`PCB_ManufactureData.getGerberFile` 的可用性和返回内容 | 可用 `layers` 读层，实际导出后用 [`board-audit`](board_audit.md) 比对同版资料 |

Windows 下可用 Python 采集原生命令输出。下面只查环境，无写入。

```python
import subprocess

result = subprocess.run(["lceda-pro", "doctor"], capture_output=True)
print(result.returncode, result.stdout.decode("utf-8", errors="replace"))
if result.stderr:
    print(result.stderr.decode("utf-8", errors="replace"))
```

按 `lceda-pro --help` 与 `doc api` 核实本机版本，脚本优先用 `invoke` 的 `--code-file`，留意 1 MiB 请求上限。不要把命令成功、拿到 UUID 或创建会话当成已写入或已验收。

## 需要星罗引增强时再选入口

- 看现状用 `review`。记忆或切换目标见下文 `inspect`。用同一工程、同一主板、同一文件版本的记录，实际变更后刷新对应数据。
- [设计与改版](design_workflow.md)按需选 `create` 建空工程、`synthesize` 批量落图、`eco` 受管改版。[历史复用](cbb_and_eco.md)用 `reuse`。仅需找旧件才用 `index`，`init`、`remember`、`append`、`legacy`、`note` 属于历史库与个人记录管理。
- [设计测量](layout_and_3d.md)按需选 `mechanical` 看装配、`explore` 比布局、[`drive-review`](board_audit.md) 查器件、参数或实铜。[物料与交付](board_audit.md)分别用 `material-audit`、`board-audit`。
- [工作台](workbench.md)用 `workbench` 查看，`continue` 接续，`collaborate` 处理批注。草稿的 `draft`、`compare`、`undo`、`cancel` 与提交原板的 `apply` 要分清。仅做[离线试布](trial_route.md)时才涉及 `trial-route` 和 `routers`。
- 保存异常才涉及 `reconcile`，明确授权恢复时再考虑 `restore`。查[原厂资料](manuals.md)可选 `manual` 缓存原页。普通字段读 JSON 即可，精确定位见下文 `show`。

## 按需查动作

安装版用当前 Skill 的 `runtime.txt` 指定的解释器，避免混用另一安装目录的运行时或说明。在源码工作树中确认当前环境实际导入本树的 `eda_agent` 与 `contracts`，按当前环境运行 `python -m eda_agent.cli.local`。下方安装版示例中 `$skill` 为实际 Skill 目录。先按需查当前动作帮助。旧版缺少某动作时可用原生能力和独立脚本处理可核实部分，单列未覆盖范围。查询帮助不启动嘉立创、不读取目标工程或库绑定。

```powershell
$python = (Get-Content -Raw -LiteralPath (Join-Path $skill 'runtime.txt')).Trim()
& $python -I -m eda_agent.cli.local review --help
& $python -I -m eda_agent.cli.local --help
```

使用示例时，把 `-m` 和后续参数传给同一解释器，替换为已核实的文件路径和记录号。单项帮助仅列常用参数。坐标单位默认为 mil（0.001 英寸），预留区域支持 mm 与 mil 自动换算，角度为逆时针角度。

## 通用调用

- `--input-file <文件>`：UTF-8 JSON 对象。
- `--output-file <文件>`：把完整结果写入新 UTF-8 文件，同时保留标准输出。
- `--source <路径>` 指定工程或归档路径。`inspect` 可沿用已记住的工程，`review` 请明确提供路径。
- `--dry-run` 将 `execute` 设为 `false`，只用于支持预演的动作。创建工程和提交草案等动作会直接执行，查用法时只用 `--help`。
- `--switch-project`：只在 `inspect` 中明确切换当前修改工程。
- `--switch-library`：只在 `init` 中明确手动选择或切换历史模块库（支持自定义名称）。
- `--list-libraries`：只在 `init` 中列出已登记目录中可选的本地 `.eprj3` 工程，不抢建库。
- `--install`：安装器调用 `init` 时登记个人目录并只绑定唯一已有同名库（不自动建库、不完成首次引导）。
- `--confirm`：兼容旧调用，日常布局不再要求逐稿摘要确认；原生入库与恢复保留必要确认。

失败时读取退出码、`error`、`run`、`phase`，必要时查看该次 `run` 目录中的 `request.json`、`result.json`、`cli.jsonl` 和具名证据文件。

## 环境与初始化

### doctor

查环境优先用上面的原生命令。仅在本机工具失效时排查星罗引运行时和绑定。


### init
仅在设置[历史库与长期偏好](first_use.md)时按需选一项。查料、读 BOM、查看工程或分析归档无需初始化。

```powershell
# 列出可选本地历史库（不建库）
& $python -I -m eda_agent.cli.local init --list-libraries

# 首次自动模式（沿用已有绑定 / 绑定唯一同名库 / 首次无库自动新建空白库）并保存偏好
& $python -I -m eda_agent.cli.local init --input-file init_prefs.json

# 手动选择或随时切换自定义名称的本地历史库（不改工程、不换当前设计目标）
& $python -I -m eda_agent.cli.local init --switch-library --source "D:\Projects\我的驱动库\我的驱动库.eprj3"
```

常用输入字段：
- `list_libraries`: `true` 列出候选本地 `.eprj3` 及当前引导状态。
- `switch_library` / `select_library`: `true` 配合 `source` 切换历史库。
- `mode` / `library_mode`: `"auto" | "manual" | "none"`（`"manual"` / `"none"` 不自动建库）。
- `auto_create`: 默认 `true`（仅在非 `--install`、自动模式且首次确认无同名库时触发原生空白建库）。
- `preferences`: 长期设计偏好文字或对象（拒绝混入单次任务参数如 `pcb_size`/`task_type`）。

## 电路读取、资料与历史复用

### inspect / manual
- `inspect` 建立一次电路索引并记忆当前修改工程；后续查询支持 `module`、`component`、`net`、`power`、`region`、`expand`、`refresh`。只读查看其他工程用 `review --source`，切换目标用 `inspect --source <新路径> --switch-project`。
- `manual` 按 `part`+`scan` 或 `url` 获取原厂 PDF 原件、文本及原页图（有 `pdftoppm` 时）；区分真实推荐布局图、纯文字、无图与型号不适用。

### index / note / remember / append
- `index` 支持：
  - `{"source": "<指定历史 .eprj3/.epro2>", "query": "...", "conditions": {"voltage_max_v": 12.6, "current_peak_a": 1.5}}`（第一优先级：只读提取指定历史工程，不换库、不入库）
  - `{"query": "电机驱动", "conditions": {...}}`（第二优先级：刷新并检索当前绑定库，按 `EXACT_MATCH`/`PARTIAL_ADJUST`/`REFERENCE_ONLY`/`INCOMPATIBLE`/`INSUFFICIENT_EVIDENCE`/`NO_MATCH`/`EMPTY_LIBRARY`/`UNAVAILABLE` 分级，无合适项返回 `fallback: "INDEPENDENT_DESIGN"`）
  - `{"query":"左路电机驱动","preview_limit":1}` 对排名第一的来源做只读预检。`preview_limit` 接受 0 至 3 的整数，默认 0。位号和含数字的型号按完整标识匹配，用 `TPS5430*` 显式查系列。空格分隔的词须出现在同一来源。
  - 先用 `--brief` 读 `match_fields`、`source_check` 和候选编号。简报最多列 5 组、每组 4 个来源，带省略数量。用 `show` 展开完整回执。取本次 `run` 作为 `reuse` 的 `index_run`，并传原 `candidate_number`，不要按界面行号猜测。
- `note` 按 `revision` 记录 `description`（用户事实）、`conditions`、`inference`（模型推断）、`observations`（实测观察）。
- `remember` 从历史 `.epro2` 或重开回执只读提取母版（零铜皮走线），存入当前库隔离目录。
- `append` 仅在用户明确要求入库时向当前唯一绑定库追加指定模块并复验。

### reuse 与母版逐脚接网
```json
{
  "archive": "<历史 .epro2 或省略改用 library_root+module_id>",
  "members": ["U1", "R1"],
  "anchor": "U1",
  "board_width_mil": 3267.7,
  "board_height_mil": 2480.3,
  "instances": [
    {"instance_id": "ch1", "port_net_map": {"VM": "VM", "GND": "GND", "IN1": "M1_IN1", "OUT1": "M1_OUT1"}, "pcb_anchor_x_mil": 500, "pcb_anchor_y_mil": 1900, "group_rotation_deg": 0}
  ]
}
```
输出派生 `.epro2` 包、`cbb_instantiation_plan.json`、共享电源轨、通道独立信号、私网隔离与零铜皮走线核验结论。

## 自主电路设计、原理图整理与工程改版

### synthesize 与批量落图
- `origin_x` / `origin_y` 使用 10 mil，接受顶层和蓝图内输入。按轴优先使用元件的 `x_10mil` / `y_10mil`，缺省时按蓝图原点、顶层原点、默认 200 的顺序取值。缺省 X 每件递增 160，避免把已有历史坐标再次平移。
- 每个新增元件须提供 `designator`、实际 `pins` 及至少一种物料依据（`supplier_part`、`mpn` 或成对的 `library_uuid` 和 `device_name`）。`device_uuid` 本身不能用于按名称落图。离线预检不查询在线物料库存。接既有元件空脚时，提供 `host_pin_links` 并实读核对页与脚号。
- `divider` 独立计算，不替换 `blueprint.components`。实际落图前核对阻值、容差、额定电压、料号与计算结果一致。

```json
{
  "host_archive": "<当前工程 .epro2 或传 scan>",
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
    "allowed_host_nets": ["VBAT", "VBAT_ADC", "GND"],
    "components": [
      {"designator": "R_BAT_TOP", "value": "33k", "supplier_part": "C25890", "pins": {"1": "VBAT", "2": "VBAT_ADC"}},
      {"designator": "R_BAT_BOT", "value": "10k", "supplier_part": "C25804", "pins": {"1": "VBAT_ADC", "2": "GND"}}
    ],
    "host_pin_links": [{"designator": "U1", "pin": "3", "net": "VBAT_ADC"}]
  }
}
```
- 校验通过后生成嘉立创官方编辑器可执行脚本 `synthesize.js`（真实创建符号、属性、导线、网标并同步 PCB）。
- 保存重开后传 `{"verify_archive": "<重开 .epro2>", "expected_pin_nets": {...}}` 独立核对原理图接网、意外合网与 PCB 同步，明确区分“PCB 仅未布线”与“原理图漏接”。

### schematic 与批量整理
以下示例包含内部重排。若只要求统一格式，保留原纸张与布局，按[原理图版式](schematic_style.md)预演并确认器件、导线零移动。
```json
{
  "archive": "<.epro2 或传 scan>",
  "paper": "A3",
  "arrange_internal": true,
  "sections": [
    {"id": "pwr", "title": "供电", "role": "POWER", "members": ["U_LDO", "C1"]},
    {"id": "drv", "title": "四路驱动", "role": "CHANNEL", "members": ["U1", "U2", "U3", "U4"]}
  ],
  "zoom_members": ["U1", "U2"]
}
```
- `inspect_only: true` 只做质量诊断（支持 `.eprj3` 与 `.epro2`，本体碰撞、文字遮挡、导线交叉/折返、离网格与锁定项）。
- **大模型自主拆线重构模式（`mode: "rewire"`）**：当原图导线混乱、仅整体平移无法达到专业美观度时，传入 `placements`（位号 -> `{x, y, rotation}`，可选 `explicit_wires`、`stub_len_10mil`、`place_net_flags`）：
  ```json
  {
    "source": "<.eprj3>",
    "scan": "<同基线 scan，可自动复用 before 归档提速>",
    "page_name": "电机驱动",
    "mode": "rewire",
    "placements": {
      "U1": {"x": 1150, "y": 620, "rotation": 0},
      "C39": {"x": 1030, "y": 660, "rotation": 270}
    },
    "stub_len_10mil": 25,
    "place_net_flags": true,
    "execute": false
  }
  ```
  仅在允许重构导线时执行。预演核实目标区、连带受影响的端点和引脚方向。写后独立重开检查身份、连接、重叠和短路，不能依据脚本执行成功宣称等价。
- **常规整理模式**：按物理连通岛（器件 + 绑定 NetFlag + 多跳导线）同步平移，强制执行 `verify_schematic_netlist_equivalence`，输出同视口前后对比 SVG、局部放大 SVG 与 `organize_schematic.js`。
- **功能分区与图框保护**：常规整理与 `mode: "rewire"` 均支持传入 `sections`（`[{"id":"ch1","title":"一、左前电机驱动","members":["U1",...]}]`，自动按移动后器件实测引脚包围盒外扩留白）或显式 `frames`（`[{"title":"一、电源","x1":80,"y1":460,"x2":500,"y2":780}]`）。在请求顶层显式传入[原理图版式](schematic_style.md)中的六个框线和标题参数。省略时仍可能使用工具旧配色。`draw_section_frames: false` 可关闭新增分区框。核实内框与标题栏的实际边界，保存重开后同时检查 `title_block_preservation.preserved`、分区样式和文字可读性。
- 两种模式传入 `"execute": true` 时均受写前整目录只读备份与互斥锁保护；携带同磁盘指纹 `scan` 时自动复用基线归档且跳过冗余 PCB-DRC。

### reuse（历史库原生图页直接派生多路蓝图 + 相对 PCB 布局）
- 优先传 `index_run` 和 `candidate_number`，或传已知图页的 `card_id`。缺料时由模型查原生库并按来源位号[选料留痕](cbb_and_eco.md)。派生成功后在 `synthesize`、`place` 引用 `reuse_run`。
- 兼容传法可把 `index` 输出中单个 `EXPLICIT_ARCHIVE`、`EXPLICIT_PROJECT` 或 `NATIVE_LIBRARY_PAGE` 候选对象传为 `candidate`，搭配 `channels`。沿用其来源、图页和成员，不改绑。归档候选允许用 `members` 缩小范围。已打包母版仍用 `module_id` 与 `instances`。
- 传入候选时，`port_evidence` 会按图板一致的原始端点标出跨越成员范围的 EXTERNAL 和范围内的 INTERNAL。只有单脚或缺少对应图板证据时列为 UNRESOLVED。结合真实接口核实后，用 `port_map` 显式指定所需的宿主端口。未声明的单脚网会被漏接预检拦截。
- 也可传 `library_source` 或 `source` 直接选择历史工程。多页时用 `library_page` 精确定位，.epro2 可用限定的成员名单定位唯一页。归档子集只复制接触选中脚且未触碰外部器件的导线组，.eprj3 子集按网络重新引线。多通道需设置不同前缀、位置与端口映射。要取相对布局，传两个 PCB 锚点并检查输出。

除既有 `instances`（打包母版派生）模式外，新增直接面向历史库手绘图页的派生模式（传 `library_board` / `library_page` + `channels`）：
```json
{
  "scan": "<可选宿主 scan，用于位号防重与电源轨大小写对齐>",
  "library_board": "AT8236 单路有刷电机驱动",
  "material_bindings": {"C48_1": {"supplier_part": "<核实的C号>", "mpn": "<完整型号>", "package": "0603", "value": "100nF", "note": "<原缺项、适用性依据和未验项>"}},
  "channels": [
    {
      "prefix": "M5",
      "origin_x": 1060, "origin_y": 240,
      "pcb_anchor_x_mil": 2400, "pcb_anchor_y_mil": 1200, "group_rotation_deg": 0,
      "port_map": {"IN1": "M5_IN1", "IN2": "M5_IN2", "IS": "M5_IS", "ENA": "M5_ENA", "ENB": "M5_ENB"}
    }
  ]
}
```
返回 `synthesize_blueprint`（可直接传给 `synthesize` 的 `blueprint` 字段配合 `execute: true` 实机落图并同步 PCB）与 `pcb_target_poses`（仅含相对布局位姿，零历史铜皮走线）。

### eco 与三方端点核对

下例只预演删组。用实际工程、授权范围和逐件清单替换示意值，引用 `archive` 或同版 `scan` 之一。受保护的共享件不能混入移除组。
```json
{
  "archive": "改前.epro2",
  "intent": "移除后两路，保留前两路与共享主控",
  "remove_components": ["U_DRV3", "U_DRV4"],
  "keep_components": ["U_MCU", "U_DRV1", "U_DRV2"],
  "sync_pcb": true,
  "execute": false
}
```

改值要写明 `value_edits` 的位号、改前值和目标值。换料与实例改值见[选料与换料](design_workflow.md)。
增加子电路时需按实际用途提供 `add_subcircuit` 的器件、供电、主控连接和净空条件，核准 `page_name` 及已接受的 `base_draft`。

核对输出时注意以下区别。
- 自动保护共享器件与共享电源，追踪释放的主控引脚并允许新模块复用，输出影响清单与基于官方 `SCH_Source*` 的原生执行脚本 `eco_apply.js`（`remove(withWires: true)` + `update` + `add` + `SCH_SourcePin.getGeometry` + `importChanges`）。
- 传入 `"execute": true` 时自动执行写前备份、实机写入、必要的新会话 PCB 补同步及独立重开三方端点核对（返回 `live_execution` 与 `reopened_verification`）；也可改后手动传 `{"plan_run": "<上步 run>", "verify_after_archive": "<重开 .epro2>"}` 做三方端点核对，忽略显示顺序变化、匿名网号重排、4.1.128 大小写归并及新件回收 `gge<N>` 编号，精准拦截非目标引脚意外改网或合网。

## 一次实读上下文增强与 4.1.128 原生实机要点

- **`inspect` 缓存展开新增项**：支持 `"expand": ["schematic_pages", "ic_unused_pins"]`。`schematic_pages` 返回每张原理图页的 UUID、页名、器件列表、分区标题与推荐空白落点 `suggested_open_anchor`；`ic_unused_pins` 返回全部 ≥8 脚芯片（如 MCU/驱动）的未连接脚 `unused_pins` 以及单端悬空短线脚 `single_endpoint_pins`（含已有 `stub_net`，如 `PA27`），方便新增电路直接选脚接网。
- **`synthesize` 同样支持 `"execute": true`**：自动执行写前备份、`LIB_Device.getByLcscIds` + `SCH_SourcePrimitiveComponent.add` + `SCH_SourcePin.getGeometry` + `SCH_SourcePrimitiveWire.add` + `addNetFlag` + `pcb_Document.importChanges`（若 4.1.128 同会话首轮同步出现空网焊盘则自动新会话补同步）与独立重开双端核验。
- **4.1.128 实机自写脚本建议**：启动会话后须等待 `dmt_Board.getAllBoardsInfo().length > 0` 再读板卡；写源数据后先后调用 `sch_SourceDocument.waitForPersistReady`、`sch_Document.waitForAllDocsConsistent`、`sch_Netlist.getNetlist` 与 `sch_Document.save`；移动 `NetFlag` 使用对象 `setState_X/Y` + `done()`，移动多段导线优先用 `SCH_SourcePrimitiveWire.remove/add`；完成后可用 `sch_Document.checkComponentOverlaps()` 复核零重叠。

## PCB 布局、可布线性选稿与动态预留区

### explore 与预留区、候选比较
- 支持 `targets` / `module` / `region` / `translate` / `rotate` / `align` / `array` / `pairs` / `measure_only` / `routing_group`。
- **T4 可布线性选稿**：在 `search` 中传 `sort: "routing"`（或 `routing_select: true`）、可选 `rotations: [0, 90, 180, 270]`、`priority_pairs` 与 `secondary_pairs`。先按硬约束（碰撞、越界、固定件、预留区）淘汰违规稿，再按完全相同的端点、线宽、间距、层和预算运行成组试探，输出改善项、移除的阻挡物、次要/旁路连接退化代价及标注“试算，未布线”的 `routing-*.svg`。
- **T5 动态预留区避让**：传 `reserved_zones: [{"id": "sensor", "name": "传感器区", "corner": "bottom_right", "width_mm": 15, "height_mm": 15, "side": "Top", "purpose": "component_clearance"}]` 及 `relocate_for_zones: true`（可选 `apply_to_draft: true`）。按实际旋转轮廓检查；与固定接口冲突时严禁暗移，返回 `FIXED_CONFLICT_NEEDS_DECISION` 与调整选项；仅移动受影响可移动件，生成 `zones-overlay.svg`，不擅自写入永久禁铜。

### 草稿与提交边界
- `draft` 支持 `reserved_zones` 并在 `base` 续改与后续改版中自动继承，输出 `reserved-zones.json` 与 `zones-overlay.svg`；`cancel` 丢弃草案且磁盘零写入。
- `compare` 同口径比对两稿的几何、焊盘、固定端点可布线性探针与切面容量。
- `apply` 提交到授权工程。先核实目标、草稿版本、原板基线和备份，写后逐项确认实际效果。`review` 不切换修改目标。`mechanical` 查看装配证据，`layers` 查看层。异常期间按[只读对账与恢复](safety_and_interop.md)处理。

## 节省上下文与保留证据

支持摘要的动作可用 `--brief --output-file 新回执.json` 保存完整数据。先读范围、状态、版本和未决项。读取普通字段无需运行新动作。例如读取已保存的物料报告。

```python
import json
from pathlib import Path

report = json.loads(Path("物料结果.json").read_text(encoding="utf-8-sig"))
print(report["status"], report["counts"], report["issues"][:3])
```

需要精确查位号、网络或嵌套字段时，可用 `show` 读取支持的已有回执。它不打开工程，不执行修改。候选编号从 1 开始，数组下标从 0 开始。遇到截断时查原始失败、风险和差异。

~~~powershell
& $python -I -m eda_agent.cli.local index --json '{"query":"电机"}' --brief --output-file "$out/index.json"
& $python -I -m eda_agent.cli.local show --input-file "$out/index.json" --field candidates.0.differences
& $python -I -m eda_agent.cli.local show --input-file "$out/place.json" --field reopened_verification.native --field history_reuse
~~~

传 index_run 和 candidate_number 或 card_id 回用已核实来源。place 可复用同一工程的 reopened_run。复核 power、供电回流与双层试探见[电源分区与试布](power_and_trials.md)。show 的退出状态仅代表字段读取，不代表原工程动作成功。
