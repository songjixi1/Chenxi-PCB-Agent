# 工作台与多人草稿接续

仅在用户要查看、手调、批注或接续已有草稿时使用。普通对话说“继续”沿用当前任务，不自动查最近草稿、不打开网页、不触发试布。收到交接后先只读核实目标。草稿编辑、向原板提交、恢复备份是三种不同操作。

一个项目可同时在本机浏览器和多个模型会话里处理。安装版使用 runtime.txt 登记的 Python 和安装时选定的个人目录。不同安装目标指定同一个 PersonalHome。开发版在启动进程前设同一个 EDA_AGENT_HOME。浏览器端口只绑定回环地址，不提供远程编辑或写板接口。

## 从旧板收藏模块

1. 打开来源工程，点“整板识别”。只分析已保存的图板，选区和草稿中的移动不参与提取。按用途、位号、网名或型号搜索。点一行看原理图、相对布局、接口和物料。分组是候选，关键连接需核实。
2. 勾选需要保留的组，点“命名与保存”。可一次给多组起名。只缺具体料号时可以保存为待补料个人卡片，复用时交给 AI 核对。若缺接线、图板或器件身份等证据，先移出或核实后重新识别。个人卡片保存在绑定库对应的个人目录，供检索并引用原件，需保留来源。追加到嘉立创历史库会实际写入显示的目标库，逐项备份、保存并重开核查，来源工程保持原样。中断时先看已完成项和写入回执，不能整批重试。
3. 复用时只要说明需求，例如“这块板的复位电路沿用四驱板那套”。AI 会检索并核对，不需要到历史模块面板手动选卡。多工程并行时使用该工程的接续指令，避免把来源板或旧窗口当成修改目标。

### 管理历史模块

- 选中模块，有多个来源时先看“切换来源”。点“移入回收站”并核对名称与来源后确认。当前来源从工作台和 AI 默认检索中移出，不删除嘉立创工程、母版、原始卡片或已使用的电路。相同模块的其他来源仍然可见。要找回时打开“回收站”，选中原条目再点“恢复”。识别页的“移出”只会取消本次勾选。
- “待补料”表示原图缺具体料号。“已补选”表示该来源另存有可供核实的方案，原来 BOM 仍保留。补选不等同于已经验证实物，也不解除原生库追加的物料检查。

## 对用户

- 点选、框选和清空选区会更新共享版本，便于另一轮对话读到选区。不要据版本号增加推断有待写入器件。先看写入状态和未决结果，再看 `pending_design_changes`、批注和预留区。纯选区变化保留原板核对状态，撤销回实读位置后也按剩余实际差异显示。

- 每个工程都应有功能分区边框、标题与说明。小图默认以整页接网图展示，点击下沿的分区名或左上菜单看局部。原图编辑沿用原生图纸坐标，缩小后说明在空白区换行。右侧“原图说明”可看完整文字及没有器件的装配说明。缺少原生文字时，整理视图只根据器件实参和脚网提供阅读提示，直到模型按授权保存、独立重开并核对，才能称为原图已整理。

- 在目标工作台右上角点“复制接续指令”，粘贴到同一台电脑上能运行本地命令的新对话。剪贴板被拒时手动复制弹窗内的文字。多个窗口或同名工程要从目标页复制。指令内有本机路径，只交给能访问该工程的可信对话。
- 接续会校验草稿目录、工程路径、scope、主板、PCB 和原板基线。版本号标识复制时的草稿，会读取同一基线的最新手调和批注。网页关闭后仍能读取。网页地址只用于看图，端口可能已被复用。接续不会改变当前修改工程或历史库。
- “在工作台打开这个工程。” 在后台启动下方命令，将实际输出的本机地址返回给用户。新工程尚无图板时先建图同步。
- 在原理图的“整理视图”按模块查看实际接网。点击网名追踪各页的引脚，实心点表示导线相连，叉号表示无连接记录。框选、点选和批注沿用原图器件身份。整理后的坐标仅供阅读，不写入工程。
- 要移动原理图器件或圈定原图区域，请切到“原图编辑”。PCB 和原图编辑都能在空白处拖框或用区域工具圈定位置。点批注或按 N 写要求，L 锁定，拖动手调。PCB 预留区可指定毫米尺寸。浏览器只更新草稿，移位后原图的导线仍在基线位置，需重连并复核。
- 回原聊天说“继续”。模型核对选区、手调、约束与待办，处理后在历史记录和批注里说明修改与剩余风险。可以换到同一安装目录或使用同一份个人数据的另一个模型接续。
- 旧候选遇到新版本失效。历史可回看，同一工程基线内可撤销草稿。已保存的工程不随撤销改变。
- 在二维 PCB 左下角点“正视”切到“背视”，再点一次切回。想从板背检查底层插座时，同时选择“底层”和“背视”。只看图无须按 F。

## 看当前操作和原板状态

- 左侧的原板基线标注读取时对应的草稿版本，点开可查独立重开回执和历史失败。网页标注、选区和位姿变化不会修改该基线。
- “已暂存”指本机保存草稿。右上角另列是否已写入工程。若写入结果待核，先核对原板，不能凭旧回执重发。
- 当前操作只高亮一次。批注进度按已处理条数除以该版批注总数计算，冲突未计入完成。原板问题和草稿待核项单独列出。没有总量的动作不显示百分比。
- 回看旧版本时，显示当时的批注与操作，右侧仍可查看前后变化。未关联工作台的外部操作需重新实读确认。

## 给模型

### 收到接续指令时

运行复制的 `eda_agent.workbench.handoff` 命令。它使用原工作台的本机环境和已有数据库，不依赖默认工程。先核对 source、board_id、pcb_id、scope、copied_revision 与 revision。以最新返回的手调、全部图页待办、锁定和预留区为准。若无法确认身份或实读基线变化，停在该目标，请用户回目标工作台核对，禁止猜测或回退到最近工程。

原命令加 `--full` 可查逐脚、测量和证据。用户要求时用同一命令加 `--update-file 请求.json` 更新草稿。请求沿用下方的 scope、base_revision、updates 等字段，省略 actor 即沿用接续会话名。冲突时重新读取后按新稿核算。接续不传递写入工程或历史库的授权。

### 手动打开及同目录接续

```powershell
$py = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
# 独立后台进程，读标准输出首行的 url 和 scope，记录工程路径
& $py -I -m eda_agent.cli.local workbench --source $project
# 明确接续工作台时先读，已有明确路径时带上路径
$actor = '当前模型及会话名'
$context = Join-Path $env:TEMP ("eda-" + [guid]::NewGuid() + ".json")
& $py -I -m eda_agent.cli.local continue --source $project --actor $actor --brief --output-file $context
# 缺个别脚或网络时，从同一份完整回执批量查，位号与网络按实际替换
& $py -I -m eda_agent.cli.local show --input-file $context --ref U1 --net GND --field rules
# 有实际处理动作时再提交
& $py -I -m eda_agent.cli.local collaborate --input-file $request --brief --output-file "$context.result.json"
```

- 所有请求文件均为 JSON 对象。workbench 支持 port（默认自动）、serve（false 仅建草稿）、open、reopened_run（同工程的重开记录）、obj_zip（对应版本的原生模型压缩包）。已关联重开记录时自动查找其 components.zip。
- continue 可用 scope 代替 source，actor 区分会话，since 指定起始版本，ids 补充查询对象。不带目标时优先已选工程，未绑定且同路径有多次实读时自动匹配磁盘基线，存在多个工程时明确目标。先核对 source、board_id、readback_run、busy。changes 为该会话上次读取以来的位姿差异，manual 为网页操作。selection、related、notes、todo、locked、zones、constraints、rules、issues、evidence、proposal 与 recent 分别给出当前关注项和依据。需要全图时用 collaborate 带 scope 与 details=true 单独读取。写入批注或变更时去掉 details。
- 首次读取以最近实读为差异起点。pending_design_changes 是相对实读仍未写入的全部位姿和锁定变化，manual 保留网页动作，related 中每个 pin 的 xy 是本稿当前视图坐标。latest_failure 给出曾经失败、被拦截或待核的步骤，请与当前视图及后续事件核对。preferences 为个人偏好，evidence 可加 kind 区分原厂要求、建议、实测和假设，outdated 表示换型或改网后须重新核对。metrics 用同一对焊盘比较实读和草稿的中心距，主要看退化及与当前批注有关的端点。未测量的项目不能按通过处理。
- 一次“继续”覆盖 todo_by_view 列出的全部图页与 PCB。先看 route_task。复试请求与现有候选绑定当前版本，先按该版本处理复试或解释冲突。已有候选待用户决定时保留它，勿先改批注状态令其失效。普通批注可批量标为处理中，按返回的 revision 合并提交 changes 和多条 updates。对照网页手改、规则、最近一次失败和改前改后读数给出简短结论。原生回读、制造检查和预览结果分开说明。
- 使用刚刚读到的 scope、base_revision 和批注 id，写回例如下列内容。每次成功后取返回的 revision 作为新的 base_revision。已处理或冲突必须给 reason。没有证据时不能标为已处理。可附 evidence 数组，每项包含 source、finding 及可选 refs 位号列表。网页只显示实际动作。

```json
{"scope":"从上下文读取","base_revision":7,"actor":"当前模型","updates":[{"id":"从 todo 读取","status":"处理中","reason":"正在核对接口引脚和供电旁路"}]}
```

- changes 数组逐项传真实 id 与要改的 x、y、angle、side。PCB 单位 mil，图页按 views[].unit。只出候选时加 propose=true 与 text 说明依据。锁定件不可由模型解锁。conflict=true 时读新版本，保留用户修改并重算影响范围。
- 授权范围内的 place、schematic、synthesize、eco 等动作也传 scope、base_revision、actor。place 可用 from_draft=true 提取实际改动，继续传预留区、电气、3D 和丝印检查要求。schematic 可传 from_draft=true 和 view 指定图页并重连。实写时保留 execute=true 及原接口必需参数，使用本工程的 scan 或已验证 reopened_run，禁止套用别的归档。先核对原始工程、锁定和用户约束。原生写入、保存与重开会追加版本，丢失的对象会让相关批注转冲突。
- 写入结果不明先只读核对，不得盲重试。网页的干涉提示基于投影外框，铜层、装配和最终丝印使用正式核验。3D 板体和焊盘为示意，原生模型缺失时不得宣称装配通过。


## 草稿转工程预检

以下 PowerShell 片段沿用前面的安装入口。`$actor` 是当前会话名。只预检时不加执行开关。图页有多项变动时逐页核对，原理图重连计划会重建该页接线，正式落图后要再次核对逐脚等价。PCB 操作优先复用同工程独立重开的归档，缺少有效实读时需先读取工程。

```powershell
$draft = Get-Content -LiteralPath $context -Encoding UTF8 -Raw | ConvertFrom-Json
$identity = @('--scope', $draft.scope, '--actor', $actor, '--base-revision', $draft.revision)
if ($draft.pending_design_changes | Where-Object { $_.id.StartsWith('pcb:') -and ($_.before.x -ne $_.after.x -or $_.before.y -ne $_.after.y -or $_.before.angle -ne $_.after.angle -or $_.before.side -ne $_.after.side) }) {
    & $py -I -m eda_agent.cli.local place @identity --from-draft --dry-run
}
$views = $draft.views | Where-Object { $_.id -like 'sch:*' }
foreach ($view in $views) {
    if ($draft.pending_design_changes | Where-Object { $_.id.StartsWith($view.id + ':') -and ($_.before.x -ne $_.after.x -or $_.before.y -ne $_.after.y -or $_.before.angle -ne $_.after.angle) }) {
        & $py -I -m eda_agent.cli.local schematic @identity --from-draft --view $view.id --dry-run
    }
}
```

有 PCB 位姿改动时才运行 place。预检工具成功返回只代表获得了结果。还要检查 planned_audit、planned_electrical_audit 和 planned_zones。查看 blocked、冲突或待核原因时，在工作台点步骤节点、问题和定位焊盘。外部工具未关联 scope 的操作不会自动记录。


## PCB 双面查看

- **切换视角**。二维 PCB 默认“正视”。点按钮切到“背视”时，整板沿板框的竖直中线左右翻转，按钮显示当前视角。坐标读数、选区和批注沿用原板坐标。切换视角不会改动器件位置、角度、安装面或工程。原理图和 3D 视图不显示这个按钮。
- **筛选器件**。“全部层 / 顶层 / 底层”只按器件安装面筛选，保持当前视角。全部层下，两面重叠处正视优先点中顶层，背视优先点中底层。若只想框选和批注一面，先选该安装面。定位同面批注时保留筛选，涉及另一面时展开全部层。
- **换面编辑**。选中未锁定器件按 F 或点“换面”会更新草稿中的板面与角度。若换面后器件被当前筛选隐藏，切回“全部层”核对。换面时需核实封装、孔型、1 脚方向、焊盘镜像、角度、插接空间与背面净空，写入后重开复查。

## 试布接续

在 PCB 点“电源域”核对支路。点进度栏“布线”设置功能、铜厚、电流和优先级。点网名看默认依据。四层的内层铜厚单独填写。试布后勾选“显示试布线路”，返回画布。选 L2 检查 GND 铜面和开窗，选 L3 检查各路电源。全部层或单层显示时，电源域中的玫红段是线段中心投影缺少相邻地铜的部分。供电、回流虚线只连已识别的端点。判断前核对具体地网、机械位置、换层和载流。详见 [试布与选稿](trial_route.md)。

用户点“请 AI 优化布局”后可能回原聊天说“继续”。先读 `route_task.action`。仅 `route_feedback` 且当前版本匹配时提交复试。`stale` 表示已被手调或其他更新取代，`running` 表示正在计算，`hold` 需先核对候选或待核写入。不要按全局最后一次操作跨板接手。

- routing.handoff.splits 提供异组代表焊盘、坐标和直距，missing_links 为尚缺连接数的下界。critical 记录逐层实走长度和线宽，reference_gaps 记录未覆盖投影及连续缺口位置，均以当前实际轨迹计算。at_mm 用毫米，画布位姿用 mil。ids 可映射到 related 的位姿、引脚和同网端点。
- routing.territory 为网页同一版本的双面电源占区摘要，counts 列各网供电脚种子、占格数和争用格。相邻两域各记一次争用。它只反映空间影响，不可据此认定电气连通、实际铜宽或真实回流。没有此字段时不要补造。确认手动约束和机械保留，复试时保留相同线宽、优先级和层叠。
- 对照 feedback.comparisons 中 diagnostic 的 restored、lost、watch_changes 和共同已通部分的长度、过孔差。未完成或有退化要说明。preview_only 只供诊断，不能绕开选稿，最终以 proposal 和当前草稿版本为准。
- 如有明确约束冲突，不能给出安全候选，沿用 scope、base_revision、actor，用 `"route_feedback":{"route_id":"当前编号","conflict":"具体原因和定位依据"}` 回传。工作台保留草稿并展示该原因，不重复提交已完成的请求。

同一工程用 continue --brief --output-file 或复制指令加 --output-file，首次就保存完整增量。重复调用接续会推进会话的已读版本。先看 routing.stale、routing.id、routing.feedback.requested、focus，以及手调与固定项。复试时 pcb_index 依 columns 和 pin_columns 读取当前坐标，box 只供定位。大板出现 omitted 时，缺少的位号、引脚网络及 routing.widths、routing.sequence、routing.pour 等用 show 从同一回执按需查。已过期先按当前稿重试。是否优化、移动哪些件由模型结合工程判断。没有合适动作时应明确说明原因，保留原稿。

用 collaborate --input-file 或已核对的接续命令加 --update-file 交给同一工作台复试。以下仅示请求格式，逐项替换为实读值，坐标为 PCB 视图的绝对坐标。接续命令沿用原 actor。一次最多比较两份可逆的小范围布局，重点网填参与试布的多端网。

```json
{
  "scope": "当前工作台标识",
  "base_revision": 3,
  "route_feedback": {
    "route_id": "当前试布编号",
    "text": "将上拉电阻靠近支路，检查时钟线换层和开窗",
    "watch_nets": ["SCL", "SDA"],
    "candidates": [
      {"name": "缩短上拉支路", "changes": [{"id": "pcb:真实器件标识", "x": 820, "y": 480}]}
    ]
  }
}
```

系统复核原稿，沿用同一引擎、工况、优先级和预算，比较各方案。遇到未通、冲突、重点网退化、新增布局问题、超时或无收益，保留原稿并说明原因。读取 comparisons 与 summary，报告前后差异。若有 proposal，用户可在网页预览后接受为新版草稿或拒绝。原板变化、并发手调、锁定及未写入位姿都受保护。该流程不执行写板、恢复或外发。

## 已布线的多层板

对照标题的运行版本、项目与板号、接续指令中的基线。翻面改变视图方向，物理层序、网络身份和板坐标不变。按层选择内层或外层，核对独立端子和已铺轮廓。风险列表支持按网名或位号缩小范围，展开同组选择坐标。主板铜形见 PCB 视图 `copper.tracks` 和 `copper.fills`。单看通用 `wires` 的长度无法判断已布线数量。走线、实铜与换层回流见 [交付核对](board_audit.md)。
