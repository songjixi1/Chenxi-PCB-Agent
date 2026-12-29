---
name: eda-hardware-agent
description: 嘉立创 EDA 专业版硬件助手。用于 .eprj3/.epro2 电路分析、原理图整理与多页格式统一、PCB 布局、可布线性检查、走线干扰与载流风险评估、历史模块提取复用、图板联动 ECO 改版。用户在本地工作台框选、批注、手调后说“继续”也使用本 Skill。
license: GPL-3.0-only
metadata:
  version: 0.4.18
  whenToUse: 已关联的嘉立创工程或工作台草稿接续，以及本地电路设计与改版。
---

# 嘉立创 EDA AI 硬件工程助手

## 核心原则

- **AI 负责工程理解、设计与判断。** 电路方案、选型计算、模块划分、历史取舍、图页分区、PCB 布局、旋转朝向、约束取舍与主动排错均由模型自主决定。
- **官方 CLI/API 始终可用。** 模型可直接查询 `lceda-pro --help`、`doc api`、`doc format`，使用 `open`/`invoke` 执行编辑器 API 或自写脚本；本 Skill 不拦截、不替代官方程序。以下均为可选增强命令，不是使用官方 CLI 的前置条件。
- **本 Skill 提供专业工程增强。** 覆盖首次引导与历史库管理、一次实读建立按需电路索引、手册原页查证、历史多路派生接网、缺失电路最坏工况计算与蓝图预检、原理图分区与组内整理及等价校验、PCB 可布线性同条件选稿、动态预留区避让、自然语言 ECO 影响分析与三方端点重开核验。
- **用户只用自然语言提需求和验收。** 用户不需要编辑 JSON、坐标、网表、命令或审批票据。仅查看、分析或预览时绝不修改工程或库。
- **所有工程都要有可读的原理图。** 涉及原理图绘制、格式统一、整理、复用落图或 ECO 时，先读[原理图版式](references/schematic_style.md)。新图默认嘉立创 A3 横向原生图框、深蓝页题、蓝灰细分区框和左下技术说明。已有工程沿用原图框与用户指定模板。 整理、新建设计和改版新增电路时，在嘉立创原生图页画可编辑的功能分区框、中文标题和简短说明。注明已核实的脚序、关键参数或信号去向，保留用户图形与标题栏。网页同步展示，独立重开逐项核对文字、框线和网络，跳过或未验的分区单列。浏览、批注和仅 PCB 任务不写原理图。
- **工程检查不可省略。** 查原厂手册、核工况与最坏边界、检原理图网络等价、查 PCB 通道阻挡与旁路代价、核固定件/丝印/3D、写后独立重开核实。已验证、未检查、失败、资料缺失必须如实分开报告。本工具提供布局、丝印和可布线性试算。查看、仅布局或试布不改走线。已布线板可只读核查实铜，**禁止调用官方自动布局或自动布线**。

## 使用历史模块

用户说“用以前的电路”或提出功能需求时，由 AI 查绑定库、比选、核对工况和端口，再按工程范围复用。无需用户手动打开库、找卡片或复制编号。先核实当前工程身份与已有电路，已具备的部分不重复落图。整理旧板可用工作台“整板识别”，按已保存图板的连接提取，不从选区切割。

仅缺料号的候选可以先存成待补料个人卡。AI 复用前先看 missing_materials 和 material_proposals，分位号核对封装、额定值、实际连接和工况，补齐后再派生。回收站按来源生效，不能借旧检索结果绕过。

提取、整理、复用时先读 [图板复用操作](references/cbb_and_eco.md) 末节。工作台左下角“历史模块”可看同一条目的原理图、PCB、端口与来源。用户要求整理归档时为每个功能块给出用途和名称，reuse 加 save_card=true；向原生库追加独立授权。弱模型优先用 index_run 选候选、reuse_run 传递蓝图与整组布局，保留各供电域与接口，按 routing_advice 识别退化，禁止把第一个候选当最优。仅保存草稿和真正写入分别说明。

## 快速入口

- 安装版：读取本目录 `runtime.txt`，用其中 Python 执行 `-I -m eda_agent.cli.local <动作>`。
- 从源码运行：在仓库根目录用当前虚拟环境执行 `python -m pip install -e .`，确认 `eda_agent` 与 `contracts` 均从本仓库导入，再执行 `python -m eda_agent.cli.local <动作>`。
- 用 `--help` 查动作名，`<动作> --help` 查单项示例和边界。详见 [本机工具与参数](references/local.md)。
- 输入支持 `--input-file`（自动兼容 UTF-8/UTF-16/GBK）、`--output-file` 与轻量 `--json`、`--page`、`--inspect-only`、`--execute`、`--dry-run`；输出自带 `pcb_ascii_map` / `page_maps[*].ascii_map`（无视觉可读空间图）、`llm_guidance` 与失败 `fix_hint`。

```powershell
$python = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
& $python -I -m eda_agent.cli.local init --list-libraries
& $python -I -m eda_agent.cli.local inspect --source $project
& $python -I -m eda_agent.cli.local review --source $project --input-file $request
```

## 先读摘要，再展开证据

- 优先用 `--brief --output-file <新回执.json>`，完整结果落盘，终端看摘要。用 `show --input-file <回执.json> --field reopened_verification.native` 展开指定字段，绝不为取详情重发写操作。
- 同一目标、同一磁盘指纹复用 scan、reopened_run、index_run 和 reuse_runs。切换工程、库、器件版本或文件变化后刷新对应证据。不要把旧坐标或旧索引当成现状。
- 初看摘要时保留失败、未测项和副作用状态。决定写入前按需展开目标组的逐脚表、网名别名、物料及焊盘差异、相对位姿、冲突和回流路径。交付前复核所有跳过、截断和未决项。
- 指南按任务读取。能力较弱的模型先看 [防错手册](references/deepseek_playbook.md) 的相关配方。默认不把整板清单、完整网表和所有候选反复装入上下文。

## 按任务选择入口

1. **首次使用**按 [首次引导](references/first_use.md) 仅收集历史库、设计偏好。自动沿用绑定，重名让用户选择，失联不得改绑或重建。切换库不迁移旧内容或切换工作工程。
2. **“继续”或手动批注**按 [工作台](references/workbench.md) 接续。有复制指令时优先执行其中的 workbench.handoff 加 --output-file 新回执.json，身份不符停止，禁止回退默认工程。否则用 continue --brief --output-file 新回执.json。先看 route_task、全部 todo_by_view 和 todo，保留手调与锁定。route_feedback 要用原 scope、base_revision 和 route_id 先复试，勿先改批注令试布失效。结合 pcb_index、routing.handoff 的断组引脚、开窗、线宽和 routing.territory 判断。缺位号或网络时用 show --input-file 同一回执.json 搭配多个 --ref、--net 和 --field 批量查。按最新版本合并更新草稿，优先说处理结果、风险和下一步。
3. **整理原理图与 PCB**按 [整理流程](references/layout_workflow.md) 与 [布局及三维](references/layout_and_3d.md) 操作。schematic 先 inspect_only，保留原生图框和标题栏，核逐脚等价。仅统一格式时不拆线重连，不改网络、物料或 PCB。PCB 按 [电源、回流与试布](references/power_and_trials.md) 分区并比较候选。涉及功率级、精密采样、快速边沿或铜宽时，按 [开关回路与干扰复核](references/switching_noise.md) 核对实际路径。DRC 和连通检查不能替代抗扰与温升验证。
4. **新建、复用和改版**按 [设计流程](references/design_workflow.md) 及 [历史模块](references/cbb_and_eco.md) 进行。听到“沿用上次的电路”时，先用 index 按用途或标识检索，传 preview_limit=1 看最相关来源的缺料与连接边界，多个相近候选再展开比较。来源就绪仍要核实目标工况。仅在用户要求入库时 remember 和 append。ECO 核对改前、预期与重开实读三方端点。用 `--brief` 看差异，确认保留件的位姿、板面、封装与物料未变，并核新增件指定的订货号。
5. **看手册**按 [原厂资料](references/manuals.md) 核对封装、变体、引脚、额定条件和原图。没有依据时列明局限，不能根据网名推断额定值。

## 不可略过的质量检查

- 已布线的工程先读层序、实铜和采样端点。改线后、回滚后或交付前按 [多层板与交付核对](references/board_audit.md) 使用 `board-audit`，先看短摘要。分开核实目标、窗口、磁盘重开、原生 DRC 与制造层。关键检查未完成时不宣称通过，不让前次成功记录解除本次保护。
- 派生电源或功率通道时逐路核实供电范围、回流、保护、取样及独立端子。网名相同不代表允许合并。先看卡片证据，再按目标实际工况核实。保留几何差异的依据，订货汇总和封装合并分开处理。

- 同一料号也可能有不同封装。逐脚按编号核中心、孔径、焊盘和层；列表顺序无需相同。外插模块按插座、接口和实际针序处理，不臆造板载芯片。只有电源、地、动力和反馈关系均有证据时才给出相应的设计判断。
- 在工作台进度栏点「布线」试布当前草稿，或使用 [开源布线器接口](references/trial_route.md) 的 trial-route 试算指定方案。routers 可列出、增删、替换和切换本机布线器，也可导出内置 Grid 源码独立修改。只登记经用户信任的本机程序。工作台默认对精确名 GND 的多端网络试铺，双层双面，四层用 Grid 仅 L2 铺地、L3 走各路电源。核对电流、铜厚、优先级与回流，核对地网断组、回流开窗和同网过孔是否碰到贴片焊盘。用户说“继续”也要检查 routing.feedback.requested，按 [试布接续](references/workbench.md) 用 route_feedback 提交布局复试，切勿直接套用位姿。模型先读短摘要，按需查指定网。试布同端点、层、线宽、间距和预算，优先保护关键回路与机械接口。对比拥堵、换层、绕行和退化，报告失败与未知。试算不写铜，实板未布线时不得报告已通过布线 DRC。
- 核目标、锁定与固定项、板框、干涉、焊盘、丝印压窗、连接器方向和实际插拔行程、3D 高度与碰撞。区分已有和新增问题，范围内能修则修后复查。未检查的内容单列。

## 写入安全、恢复与结果边界

- 仅在用户明确授权目标上写入；写前核对目标身份与磁盘基线并保留可恢复备份，写后独立重开核对位姿（XY ≤ 2 mil）、网络、非目标对象、丝印、3D 与 DRC。
- 只操作本次建立并登记的 `origin: cli` 会话，不接管或关闭 `origin: user` 窗口。
- 保存结果不明或出现意外差异时立即停写，用 `reconcile` 只读核对；仅在明确授权下 `restore`。
- 本工具提供工程事实、几何与可布线性试算，不替代原厂签核、电磁/热仿真或实物打板验证。
