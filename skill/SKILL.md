---
name: eda-hardware-agent
description: 嘉立创 EDA 专业版电路设计、原理图与 PCB 编辑、选料与图板物料核对、历史复用、ECO、工作台手调接续及交付验证。
license: GPL-3.0-only
metadata:
  version: 0.4.18
  whenToUse: 用户希望查看、设计、复用或修改嘉立创工程，核实制造资料，或接续指定工作台。
---

# 星罗引 · 嘉立创 EDA 硬件助手

理解用户目标，核实当前工程，完成授权范围内的设计和验证。普通查询直接回答。模型负责方案、器件取舍和操作，不要求用户填写 JSON、坐标、阈值表或逐稿确认。

## 沿用已有电路

- 已知图页卡号就用 `reuse` 的 `card_id`。否则 `index --brief` 传 `query` 和 `preview_limit=1`，用返回的 `run`、`candidate_number` 作为 `index_run`、`candidate_number`。点名旧工程只读该来源。核实关键件、接口和工况，避免重复放置。[图页用 channels，独立母版用 instances](references/cbb_and_eco.md)。
- 缺料或原料不可用时，自行用嘉立创 CLI 查库、按 C 号反查。对照厂商、完整型号、封装、脚位和手册工况。核对原生 `otherProperty["LCSC Part Name"]`，有停产标记优先另选。用 `material_bindings` 按**来源位号**填对象，写入 `supplier_part,mpn,manufacturer,part_name,value,package,evidence,note`，记录原料、理由和未验条件。补改只需再用 `reuse` 传 `reuse_run` 和变更位号的完整材料行。
- 外部信号看 `source_check.endpoints` 和 `ports`。单接点可能是接口。按任务自行选择引到宿主还是新增接头，核对脚序和回流。用目标 `scan` 派生，明确 `shared_nets` 和每路 `port_map`。用 `synthesize` 引用 `reuse_run`，可直接追加 `components` 或 `host_pin_links`。先预检，再按授权落图，核对重开后是否真有外接端点。
- 复用布局可直接 `place` 传 `{"reopened_run":"落图实写号","auto_fit":true}` 试排模块和追加件。看保留组、坐标、冲突和板边。用 `place_run` 引用预演，可只改 `poses` 里的单件，或按[子组和锚点](references/layout_and_3d.md)摆放。选好后 `place` 传 `{"place_run":"预演号","verify_gerber_silk":true,"execute":true}`。只预览时不写。重开按目标位号复核底层 Device、BOM、脚网、位姿和原板保护，说明变料与未验项。

## 从当前问题开始

- **查一件事就直接查。** 用嘉立创官方 CLI `lceda-pro --help`、`doc api` 查本机能力，通过 `open`、`invoke` 或自写脚本读网表、查器件、导出。环境异常再用 `doctor`、`mode query`、`session list`。无需初始化星罗引、建历史库、获取扫描号或打开工作台。
- **选型和设计。** 方案阶段先核关键件与工况。按 C 号找同库全部候选时，用原生 `lib_Device.getByLcscIds` 并指定 `allowMultiMatch=true`。原理图稳定时逐位核对完整 MPN、立创 C 号、引脚、封装和[原厂条件](references/manuals.md)。仅有原理图也能用原生 BOM 定料。改值后核底层 Device，只授权改值时保留旧料号并报告不匹配，另获换料授权才替换。
- **少量编辑。** 可直接用原生 API 调整图元、器件位姿或导出制造层。跨页或批量落图看[设计与换料](references/design_workflow.md)、[原理图版式](references/schematic_style.md)。批量布局看[整理流程](references/layout_workflow.md)与[双面几何和装配](references/layout_and_3d.md)。
- **用户说“继续”。** 接着当前任务和同版证据推进。仅有明确工作台交接、批注或手调时才读[工作台](references/workbench.md)待办。先核工程、主板、草稿版本和锁定，身份不符不得退回默认工程。无关任务不触发试布、切换或写入。

## 需要独立核对时再用星罗引

以下是可选增强，按问题选一项即可。

安装版用当前 Skill 的 `runtime.txt` 所指 Python 运行 `-I -m eda_agent.cli.local <动作> --help`。以实际安装版帮助为准。详见[参数和原生示例](references/local.md)。

| 需要解决的问题 | 选用的入口 |
|---|---|
| 只读检查另一工程或归档 | `review --source` 不切换修改目标。`inspect` 用于记住当前工程并建立索引，明确换板才用 `--switch-project` |
| 评估或执行改版 | `eco` 对照改前、预期及独立重开后的端点、共享件和保留件。预演不代表已写入 |
| 对照图板、Device、采购及生产变体 | [`material-audit`](references/board_audit.md) 按位号查漏件和错料。采购按 C 号合计，生产保留本地封装差异 |
| 核实同一版交付 | [`board-audit`](references/board_audit.md) 比对归档、实铜、制造包与选定附件。单查逐盘差异、参数或路径可用 `drive-review`。退出 0 仍可能是 `REVIEW`，按分项证据判断 |
| 管理历史模块 | 需要绑定库或长期偏好时再[设置](references/first_use.md)。入库须另获授权 |

- 电源与敏感信号按[实际回路](references/power_and_trials.md)和[邻近实铜](references/switching_noise.md)评估。只在比较可布线性时选用[离线试布](references/trial_route.md)。试算不写铜，不调用官方自动布局或自动布线。
- 复杂请求可用 `--input-file`。支持摘要的动作可用 `--brief --output-file 新报告.json`，先读 `status`、差异、未验项与写入状态。缺输入、证据冲突或看不到图时，展开[对应防错示例](references/deepseek_playbook.md)。勿为取详情重复写入。

## 写入与验收

1. 仅查看、预览或比较时，不改工程、库、设置或修改目标。写前核对授权范围、工程身份、主板、当前窗口、磁盘版本、并发修改和锁定，保留可恢复基线。仅操作自己创建且登记的 `origin: cli` 会话，不接管或关闭 `origin: user` 窗口。
2. 仅布局不改原理图、物料、网络、走线或固定件。保存后核实落盘。交付、图板同步和 ONLINE 模式要求复验时独立重开。授权布局目标的 XY 平面误差 ≤ 2 mil，角度与板面另核。未授权移动的对象不套用此容差。
3. 按影响范围核对端点、非目标对象、固定项、丝印、装配、原生 DRC 和制造层。区分已验证、失败、未验及缺资料。证据不足的结论暂缓，继续独立工作。报告实际效果、差异与风险。退出码、保存成功或试算结果都不能单独证明可投板。
4. 保存超时、结果不明或意外变化时，暂停该目标写入，先[只读对账](references/safety_and_interop.md)。受管操作有原操作号可用 `reconcile`，原生操作核对实际文件与差异。不盲重试、不删锁、不覆盖后续编辑。仅获明确恢复授权才用 `restore`，恢复后复验。
