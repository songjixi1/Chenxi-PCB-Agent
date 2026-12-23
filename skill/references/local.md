# 本机整板和局部布局

Windows 版嘉立创专业版 4.1.128，当前账号半离线，CLI 在 PATH。仅支持单主板、已保存并关闭的未布线 .eprj3 文件夹工程。工作工程位于客户端登记根目录之下一级，目录名与工程名相同。初次运行会在已登记目录关联或建立一个空白的“历史模块复用库”。发现同名歧义时先核实。不可自动换账号、改设置或接管窗口。

PowerShell 示例，令 $skill 为本 SKILL.md 所在目录。

```powershell
$python = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
& $python -I -m eda_agent.cli.local doctor
& $python -I -m eda_agent.cli.local init
& $python -I -m eda_agent.cli.local inspect --source $project
& $python -I -m eda_agent.cli.local draft --input-file $json
```

JSON 由助手生成，UTF-8。所有编号是返回的 run 目录末段。沙箱工程在更换个人数据目录后需要显式设置 EDA_AGENT_SANDBOX_RECEIPT 为原 sandbox 导入编号，工具将复核最初的导入记录、路径、账号和工程身份，并继续使用原目录的互斥锁。普通客户端登记根下的工作工程不设置此变量。个人数据默认位于用户 Documents/EDA-Assistant，可设置 EDA_AGENT_HOME 指向独立目录。每个动作在 runs 下保留记录，优先读 result.json。出错检查该次 request.json、cli.jsonl 及具名检查结果。仅使用受控动作，不运行用户提供的脚本。

- `init` 检查工程列表和独立打开。可指定已核实的本地 scope 路径限定作用域，不能以此跳过同名冲突。再次启动使用原数据目录。发现模块时用 `index` 刷新，每页一组。询问 question，有答复用 `note` 传 revision 和 description，只记用户说过的内容，明确跳过时传空字符串。图页不会自动变成 PCB 模板。
- `inspect` 输出板身份、原生检查、归档与图层。geometry.json 的 components 有 des、mpn、part_identity、x、y、ang、side、pads、locked。context.json 核实功能树。search.json 的 pages 是手绘参考，matches 是已保存布局，只有 MATCHED 可自动映射。查看 ink.json 的文字及封装图形问题，GTO.svg 是实际顶层图。图板不符或区域不支持时停写。
- `mechanical` 传 record，即最近一次 inspect 或成功 apply 的编号。在工程关闭且磁盘未变时用独立会话获取原生 OBJ，不自动补模。查看 mechanical.json 中的碰撞、高度缺失和接口通道。优先使用实测模型复核，模型缺失时注明限制。无外壳资料不可宣称装配合格。
- `manual` 接收 scan、part 位号和 pages 物理页码数组，优先使用对应器件的 PDF。无直链时用浏览检索厂家并传 url、pages。每次最多八页。读 result.json 和原图，环境有 pdftoppm 会导出 PNG，否则用宿主 PDF 查看器。切勿把原理图当作 PCB 实布图。需另核准确厂商、封装、版本、变体、布局与推荐图，关键引脚和版图建议缺证仅草案。若原厂只给版图文字建议和典型原理图，须标明推荐 PCB 图缺失，不能宣称图例核查通过。
- `draft` 传 scan、manual 两个编号、anchor 核心位号、review（版本、页码、图号、引脚、适用性和风险）、pairs（同网的“位号.脚号:位号.脚号”数组）、fixed 固定件数组、poses 位号到 [绝对 X mil,绝对 Y mil,逆时针度] 的映射。单位与 geometry.json 相同。用 figure_status 如实说明关键件原厂参考图有无、图号和适用范围。若另读关联器件参考图，supplements 数组每项传 manual 资料编号、part 位号、page 物理页、figure 图号和可选 family 器件系列。文字无法唯一确定变体时必须另核。补充资料不会取代关键件原厂图。向用户列出 manual_warnings。手册原文、回执和图页哈希绑定到当前稿，发生变化后须重读并重审。可传 references 为 eda-agent/manuals/v1 格式的实读资料引文。套用历史时必须先按当前支路确定 members 可移动位号数组，排除接口及共享件，再传 template 模块 ID 与 at 核心位姿，只用相对位置角度，保留板面。poses 只写必要覆盖。看 mapped.json 核对每个映射。续调仅传 base 上一稿编号、poses 变化项和可选 fixed。展示 before.svg、after.svg、距离、plan.json 的 after 与 mechanical.json。草案是几何预览，实际丝印以制版图层为准。任何失败先解决，不得绕过校验。
- 整板设计仍用 `draft`。逐件读取全板的器件属性、实际网络和功能树，先确定电源路径、机械边界及接口，再决定各支路、去耦、热源和敏感线的相对位置。传 board_sections 数组，每项包含 group、members、reason，覆盖全板且互不重复。所有器件必须归入 poses、历史映射或 fixed。合适的原位注明保留原因。锁定件必须保留。多路复用传 templates 数组，每项具备 template、anchor、at、members。成员不得重复或覆盖显式 poses。默认禁止移动接口。若用户指定调整某接口，将它的位号列入 interface_moves 且明确给出 poses，不能自动移出指定位置。可选 adjust_mil 指定 AI 允许的微调范围，默认 0。看 board-review.json 和 mapped.json，核对全部功能区和手册证据，展示全板图再确认。重开后读 board-actual.json、poses.json 逐件核对。每次修改后重新核对原生 3D 模型。
- `cancel` 传 draft 编号。明确写入后 `apply --input-file <文件> --confirm <该稿 confirmation>`，文件只含 draft。确认有效一小时，只消费一次。发生改变要重新扫描并展示差异。看 verified.json、reopened、netlists.json、poses.json、geometry.json、ink.json、drc.json、mechanical.json，报告原有问题、实际变化、未验证项与完整备份。不能用返回码代替核对。
- `restore` 接收 receipt（成功写入编号），另传 --confirm 为该写入结果的 restore 值。必须核对目标，已有进一步变化禁止恢复。失败时只用 `reconcile` 传 receipt 读取现场，冻结后不重试，不手工解锁。若有明确保存记录、备份完整且现场未再变化，对账可能返回 restore 摘要。只有再次明确要求恢复才用原 receipt、reconciliation 对账编号和此摘要执行 restore。未知现场保持冻结。
- 用户明确要求把成功验证过的布局存为个人历史模板时，`remember` 传 receipt、members、anchor、name、summary、conditions 数组与可选 revision，先只读检查，授权后用同输入加 --confirm 返回摘要。不会自动传播到其他板。
- 仅对明确指定的隔离验证使用 `sandbox --source <本地 .epro2>` 导入独立工程。仅限本次新建且未使用的演练库，`example` 传 init 建库编号、module 和 revision。先查看范围，获授权后加 --confirm 对应摘要，用原生 CBB 模拟用户添加小电路。不得用于已有库。

## 全部器件在板外时的两种整板草案

- 确认边框、机械位置和插拔方向。只有全部器件中心在板外、位号可读、无布线和额外禁布规则、逐件明确初始位姿的整板草案可以修复基线位号问题。板内已有部件时仍执行普通检查。展示 baseline_silk 和安装孔假设。保存后仍须全部位号清晰、无碰撞或越界，原有图形压窗逐焊盘核对，不允许增改。
- 用户要求对比时，从同一次指定工程扫描的 before/board.epro2 用 sandbox 各建一份隔离副本。先冻结独立方案，再查用户指定的历史来源。不要把两次写入串在同一块已布局的板上。
- 实际调用 draft 时可指定 layout_reference，包含 archive（已授权的本地 .epro2 绝对路径）、sha256 和 channels。每个通道写 anchor（参考核心位号）、at（新核心位姿）、mapping（参考位号到本板位号）、reason（人工识别依据）。只读提取相对位姿，不导入铜、网表或库。须核实器件用途、料号和同网焊盘，不得根据位号顺序推定归属。不同板面接口排除在映射外，按目标接口单独布置。遇到冲突，先试调整锚点。外围少量平移可传 adjustments_mil（目标位号到 [dx,dy]）和 adjustment_reason，完整记录并展示原位姿与改动。mapped.json 的 transformed 是刚体映射，planned 是明确调整后的草案。未经确认不写入。


## 追加到已登记的本地历史模块复用库

先用 remember 核对并保存成功重开的选定模块。需要把它加入原生库时，用 append 传 module 和 revision 取得计划。展示准确路径、名称、成员、原有定义和布局来源。只有用户单独同意入库时，用相同输入加 preview（该次计划的 run）和命令行 --confirm（该计划的 confirmation）。计划绑定文件清单、原生图页、落点、版本、账号与 30 分钟有效期，只能消费一次。只支持单个目录页和空宿主 PCB 的受控库，拒绝同名覆盖。独立重开并核对新增定义、焊盘与原有记录。异常保持冻结，不重试，不对库使用整板 restore。index 可在新环境读出原生定义的 native_layout，positions 按器件 UID 映射到图元 ID、X 和 Y（mil）、角度、层号。仅把通过母版完整性校验的模板用于自动映射。
