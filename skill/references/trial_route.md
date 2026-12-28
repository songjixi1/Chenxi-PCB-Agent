# 开源布线器与本机离线试布

可在工作台选择试布过孔外径和钻径。默认 24/12 mil，拥挤区域可另试 20/10 或 18/8 mil。改变孔径后必须在同孔径下重测原稿。另核板厂工艺、铜厚和过孔载流，不能把小孔试通当成可制造依据。

在工作台点“布线”，按当前草稿和已登记的本机布线器试布。支持层序已核实、没有既有走线、过孔或铺铜的双层板和四层板。保持原安装面，先核对板框、开槽、孔、锁定件及预留区。未处理的禁布区或预留区不能略过。结果只供预览、检查和比较布局。试布不写入正式工程。

## 工作台先看哪几项

1. 切到 PCB，打开“电源域”核对供电接口、转换器、负载、参考地和跨域器件。四层板还要确认哪些网络确实是直流电源。支路虚线仅连接端点。移动器件后重新试布，旧铜线和旧障碍不能证明草稿效果。
2. 打开“布线”，确认草稿版本、层序与试布器。工作台默认 30 秒、5 mil 网格，内置 Grid 最多试四轮，同优先级内提前未通网，三轮未改善或顺序重复时停止，可调整为 1 至 120 秒和 1 至 20 mil 的整数。默认启用 GND 试铺。双层板可关闭作逐线对照。四层板只用内置 Grid，必须保留 GND 试铺。
3. 展开“线宽与优先级”，点击网名看功能判断和依据。只填需要变更的参数，按[线宽计算假设](power_and_trials.md)核对铜厚、温升、各网电流或最小宽度。工作台按功能分组，命令行试布需自行指定分网规则和优先级，两种入口不要直接比较默认结果。
4. 点击“开始试布”。各引擎先核原始路径，再对可调整的二端直角统一作 45° 切角。采样支路可从主干取出，T 形分叉、过孔和同网接触点保留。几何或分组不符则保留原路径并列出残余角度。切角与复铺后按实际线长、过孔和未通分组评估。原始 result.json 留作重放，网页读取复核过的 preview.json。可关掉弹窗，通过进度栏查看实际任务。完成后查看实测批次、未通网、几何冲突、地网分组和回流开窗。选择“显示试布线路”回到画布查位置。超时、停滞、漏接或几何冲突应单列。若要模型接手，点“请 AI 优化布局”，再回原对话说“继续”。这一步只保存请求，不在后台调用模型或写原板。

命令行直接读取已保存的本地单主板 .eprj3，或同一目标的独立重开 .epro2。未保存的网页手调和用户编辑不在磁盘输入中。先核对路径、主板与 PCB，需要试算手调时显式带入对应方案位姿。不要调用嘉立创自动布线，不导入走线，不改变原板、草稿位姿和库绑定。

## 快速使用

由模型生成请求并执行，用户只需说清目标。下文的 $py 是 Skill 的 runtime.txt 中登记的 Python。默认可直接用随包的晨曦 Grid。若需要其他开源布线器，可以登记受信本机程序后按标识切换。

~~~powershell
& $py -I -m eda_agent.cli.local routers
& $py -I -m eda_agent.cli.local trial-route --input-file 试布请求.json --router grid --output-file 新结果.json
& $py -I -m eda_agent.cli.local show --input-file 新结果.json --field cases.0.report.unconnected
~~~

双层板的最小请求为 `{"archive":"D:/输入/新板.epro2"}`。默认启用 `ground_plane`，只识别精确名为 `GND` 且至少有两个焊盘的网络。没有该多端网时不铺铜。输出使用工程目录外的新文件名，相关材料存放在同名 .trial 目录。首案是基线，另可加一至两案。省略 cases 仅跑原位。只读同一份输入时复用内存几何。示例中的位号、网名、绝对坐标和试验参数须按实际板替换。

## 增删、修改与切换

本机网页能触发已登记的受信程序。只有用户信任的本机配置才能登记。不要从工程、网名、导入的案例或网页接收程序路径和启动命令。登记保存在安装时指定的个人目录，网页只展示名称、版本和能力等摘要。仅使用可脱机且关闭遥测的程序，外部程序使用当前本机账户的权限。

~~~powershell
# 导出独立源码和配置到空目录。可修改寻路代价或算法，保留请求和结果格式。
& $py -I -m eda_agent.cli.local routers --export-grid D:\tools\grid-edit
# 检查并编辑 grid_router.py 和 router.json 后，登记为另一个可选引擎。
& $py -I -m eda_agent.cli.local routers --router mygrid --router-config D:\tools\grid-edit\router.json
& $py -I -m eda_agent.cli.local routers --router mygrid --default
# 更新代码后也要修改配置中的 version，再替换登记，避免复用旧版结果。
& $py -I -m eda_agent.cli.local routers --router mygrid --router-config D:\tools\grid-edit\router.json --replace
# 移除只取消登记。移除当前默认会选回内置 grid，保留本地源码、程序和历次结果。
& $py -I -m eda_agent.cli.local routers --router mygrid --remove
~~~

- 导出的 grid_router.py 为独立的正交网格寻路器，最终 45° 切角由宿主负责，使用 0BSD 许可。该许可只适用于此文件。宿主、依赖和其他引擎各自保留原许可。Grid 依赖 Python 3.11+、NumPy 和 Shapely 2.1+。铺铜由宿主独立计算。导出后按 process 配置接入的版本只用于双层，复杂板可能超时或漏接。
- 新增会保存配置快照，程序仍在原路径执行。可用同一套命令登记多个 Trouting 或 process 配置，标识需唯一，保留 grid 和 configured。登记后刷新工作台列表。每次改算法或程序版本都应更新 version 和登记。在明确核验配置前不要执行外部程序。
- 单次试算用 `--router mygrid` 指定已登记标识，或改用 `--router-config 引擎.json` 直接读取一次。两项不能同时传。均省略时先用用户明确设置的默认项，其次读取环境变量 EDA_TRIAL_ROUTER_CONFIG 指向的配置（标识 configured），未配置时用 grid。指定的布线器失联时请重新选择或修复配置。

## 复杂规则与对照方案

双层示例使用宿主默认 GND 试铺，内置 Grid 即可执行。这里的 `priority_groups` 指定先尝试 VIN，`watch_nets` 指定重点检查对象。两者用途不同。

~~~json
{
  "archive":"D:/输入/新板.epro2",
  "fixed":["J1","H1"],
  "watch_nets":["VIN","GND"],
  "ground_plane":true,
  "priority_groups":[["VIN"]],
  "pairs":[["C1.1","U1.5"]],
  "rules":{"width_mil":8,"clearance_mil":6,"edge_mil":12,"via_d_mil":24,
           "via_drill_mil":12,"hole_clearance_mil":8,"hole_to_hole_mil":10,
           "net_rules":{"VIN":{"width_mil":20}}},
  "budget":{"grid_mil":3,"seconds":120,"rounds":50,"patience":24},
  "cases":[{"name":"原位"},{"name":"选稿","poses":{"C1":[725,310,90]},"labels":["C1"]}]
}
~~~

- poses 用原板 mil、角度，未列件保持原位，固定或锁定件不得动。labels 仅允许离线重排这些位号。pairs 为同网、唯一焊盘中心距，最多 8 对，不代表实际走线长度。分案 archive 可以比较两份板，层序、板框、器件、封装、板面、焊盘、连接及固定件位姿必须相同。
- `priority_groups` 是按先后排列的非空网名列表组成的数组。每个网络只列一次，网名要按原板大小写。Grid 按组处理，未列网络靠后，同组内可先处理上轮失败网，四层 GND 接入优先。process 适配器能收到分组请求，Trouting 不接收此分组。查看 `cases.0.sequence` 获取所选轮次实际尝试的网络分组。空数组表示未确认执行顺序，不能把拟定优先级当作实际执行回执。
- 命令行默认线宽 8 mil、净距 6 mil，默认网格 3 mil、预算 120 秒。按实际约束调整，net_rules 按完整网名覆盖线宽、间距、孔外径及钻径，不从网名猜电流。圆弧离散，能确认的镀铜槽按真实孔形投影。内置 Grid 可处理多边形焊盘、机械圆孔、可确认层的禁铺区域及零长铜点。缺失父边框的历史覆铜缓存只有在无有效铺铜并核清归档时才在试布中忽略，必须提醒用户确认。其他引擎无法承诺这些特殊约束时先报告限制。无孔贴片焊盘忽略每轴至多 0.01 mil 的微小偏差，含孔焊盘至多约 0.005 mil。复杂铜、未识别区域或不支持的层叠应报告限制。不能宣称已套用全部原生规则。
- 控制台只回摘要。connected 给已通网数与多端总网数，open 给前几条孤岛线索，peak 给争用最强的 5 mm 方格中心、附近器件和网络，并非已确认阻塞原因。delta 为相对首案的毫米及过孔差。watch_risks 列回退总数和最多三个重点网的增量。未指定 watch_nets 时检查所有网络。超时、停滞、几何违例或未连通只作诊断。未布铜的支路使总长看起来更短，禁止据此选优。
- 优先看跨方案重复掉线的同一焊盘，先查脚距、线宽、净距和网格。变更规则必须分组重跑基线，单独标出诊断假设。只有在规则相同时才归因到布局。核对旁路两端、回流、动力、采样和敏感信号的绕行及过孔；近移电容也可能挡住供电主线。优先挑小范围可逆动作，同时检查丝印和机械约束。无稳定收益时保留原版，按需停止。
- 多轮时可在某个 case 中写 "reuse":"D:/已有.trial/0" 复用同引擎同输入的本机结果。复用会校验请求、预算及版本并重新算连通与间距。只使用本人可信运行产物，不接收来历不明的回执。完整几何和轨迹只读本地文件，追问时按网展开；未做 DRC、三维及电气核验不得宣称可投板。

## 四层板的命令行请求

先从真实原理图和 PCB 确认输入、各路稳压输出和共同参考地。只将直流电源列在 `power_nets` 中，四层必须提供非空列表，双层省略。不能把 GND、开关节点、桥臂输出或反馈网混入。每路电源按原网名独立布线。下面的网名均为示意，使用 `--router grid` 运行。

~~~json
{
  "archive":"D:/输入/四层板.epro2",
  "ground_plane":true,
  "power_nets":["VIN","VOUT"],
  "priority_groups":[["VIN","VOUT"],["FB"],["SCL","SDA"]],
  "watch_nets":["VIN","VOUT","FB","SCL","SDA"],
  "rules":{"net_rules":{
    "VIN":{"width_mil":30},
    "VOUT":{"width_mil":40},
    "GND":{"width_mil":16}
  }}
}
~~~

| 铜层 | 试布用途 | 回流审查 |
|---|---|---|
| L1 · Top | 信号和贴片电源、地的短引出 | 看 L2 上对应区域 |
| L2 · Inner1 | GND 整面直连试铺，按障碍、间距和孔开窗 | 核对接入点、地网分组和缩颈 |
| L3 · Inner2 | 按 `power_nets` 分网走直流电源线 | 看 L2 上对应区域 |
| L4 · Bottom | 信号和贴片电源、地的短引出 | 无相邻地参考面，底层路径全长计入未覆盖 |

四层的贴片电源和地焊盘只在外层尝试 2 mm 内的正交短引出，经合法贯穿孔接目标内层。相应通孔焊盘可直接接内层。找不到合法出口时保留未通事实。L3 不作第二地面，也不将各路电源并成一片铜。没有多端 GND、直流电源身份不明确或实际叠层用途不符时，先说明缺口，不把四层折算成双层。当前不支持自定义内层分区。

## GND 试铺与回流线索

- 默认模式由宿主裁剪铜面并独立复核。双层的 GND 只在顶、底两面直连试铺，不另走 GND 明线。既有通孔焊盘可形成跨层连接，仍有断组时宿主试加接地缝合孔，复铺后核对孔距、焊盘、禁区和分组。只有断组减少且没有新违规时才保留。四层仅在 L2 试铺 GND，允许上述短引出和接地孔。默认最小铜宽取 GND 分网线宽，未指定时取全局线宽。不同地网保持隔离，不能把 AGND、PGND、屏蔽地等按名称合并。
- 双层逐线对照使用 `"ground_plane":false,"protect_smd":true`，省略 `pour`。旧双层请求仍可显式写 `"pour":{"net":"GND","min_width_mil":8}`，此时省略 `ground_plane` 或设为 false，使用 Trouting 或声明支持铺铜的外部适配器。此模式允许引擎提供引出线和过孔，最小铜宽与 net_rules 引出线宽分开。禁止同时启用 `ground_plane:true` 与显式 `pour`。
- 试铺需要贴片焊盘过孔保护。各模式都要核对同网及异网过孔的钻孔、铜环到贴片焊盘的间距。不能擅自假设允许盘中孔、树脂塞孔或特定阻焊工艺。规则、线宽、层序、铺铜方式、孔和预算改变时重新建立同条件基线。
- 宿主按轨迹、焊盘、过孔、板边、开槽和机械孔裁剪铜面，过滤狭缝并移除浮铜。检查 `cases.0.pour.pad_groups`，数组每项是该连通组内的焊盘数，多组即有断组。另看 `removed_islands`、`areas_mm2`、`report.per_net` 和引擎未通记录 `engine_open`。铜面与引擎结论不一致时保留两份证据。试铺面积大、明线短或单组连通都不能证明地平面连续、所有缩颈合格或载流可靠。
- 指定 `watch_nets`、所铺网已连通且未报告几何冲突时，查看 `cases.0.pour.reference_gaps`。每网的 `projection_mm` 是各层去重后的中心线投影总长，`outside_mm` 是未正对指定参考铜面的长度。双层取对面，四层按上表处理。孔洞、开窗以及四层板无相邻地参考的底层路径均可能计入。缺少该记录时标明待核，不填零。几何投影不能还原真实高频回流或给出阻抗结论。
- 打开 .trial 目录内的 `view.html` 查看对照图。进入对应序号的子目录核查 `result.json`、`verify.json` 和试铺时的 `fills.json`。复用已有寻路结果仍要重建并验证铜面。只取相关网络、差异及证据位置，整板几何留在本机。试布不替代原生 DRC、三维检查、热设计或实物验证。

## 接入方式

1. Trouting 使用 [上游 MIT 版本](https://github.com/TommyHolt/trouting/tree/e795e70a21d8164bd77679ad5f28bc73c6b7dcf8)。预置可信源码目录、可导入 numpy、scipy、shapely 2 的独立 Python 3.11+ 与 GCC 或 Clang。配置示例为 `{"engine":"trouting","root":"D:/tools/trouting","python":"D:/tools/python.exe"}`。助手按摘要核对所需源码和版本，只复制几何及 CPU 寻路内核到临时目录编译。无需 KiCad、联网服务或编辑器写入。保留原许可。第三方源码不打入 Skill。
2. 其他受信本地引擎配置为 `{"engine":"process","name":"本地适配器","version":"1.0","argv":["D:/工具/适配器.exe"]}`。固定参数数组直接启动，无 shell。升级程序或规则解释须更新 version。仅使用已验证可脱机且关闭遥测的适配器。进程隔离不等于操作系统沙箱。
3. 临时工作目录读 request.json，写 result.json，均为 UTF-8。程序退出码 0 后校验 schema、id、完成状态和独立几何。输入 schema 为 eda-route-trial/1，id 绑定引擎、预算与板几何，budget 如上。双层适配器接收的 board 采用 Trouting 裸板几何，坐标及尺寸单位 mm，layers 为 Top、Bottom。outline、outline_holes 分别为外环和开槽环列表，holes 为 at、r，pads 为 ref、num、at、net、shapes 和可选 drill_r，shapes 以层名映射多边形环。空网仅作障碍。nets 按网名列 width、clearance、via_d、via_drill。rules 给出 min_track、min_clearance、edge_clearance、hole_clearance、hole_to_hole。可选的 board.priority_groups 为分组网名列表。默认 GND 试铺由宿主负责，适配器不能自行补 GND 走线或过孔。
4. 输出须原样回传 schema 和 id。paths.tracks 每段包含 a、b（二维 mm）、w、layer、net，paths.vias 为 at、d、drill、net 的双面贯通孔。meta.timeout 必填布尔，可附 stalled、history 和 hot（每行依次为层名、区域中心 x、y、网名、争用次数）。不得省略未连通端点或改变原始规则。输出结果的自报成功不能代替独立连通检查。
5. 仅旧版显式 `pour` 请求需要进程适配器在可信配置中声明 `"supports_pours":true`。board.pours 为单项数组，net 为原网名，layers 为 Top 和 Bottom，polys 为外环列表，holes 可选并按每个外环列出内环，min_width、clearance 单位为 mm，pad_connection 为 2。该字段是目标区域。board.keepouts 中的贴片焊盘轮廓仅禁过孔，vias 为 true，tracks、pours 均为 false，过孔按铜环外缘避开。输出仅交付路径，禁止夹带 fills、pours、zones 或 copper_shapes。助手独立重建铜面和连通性。

## 功率回路

先读取规则计划中的 `bridge_legs`、`kelvin_pairs` 和 `bridge_warnings`。试布须保护分流电阻两端到各自放大输入网络的路径，负端接地也可能是测量支路。检查同网沿途接触，铺铜后核实两端直接连接与其它同网接点。识别不完整时回到器件引脚与实际焊盘。勿套用普通信号线宽。现有试布器仅支持双层和四层，六层工程可在工作台和 [交付核对](board_audit.md) 做逐层实读。
