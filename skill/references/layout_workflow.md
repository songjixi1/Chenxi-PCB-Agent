# 原理图整理与 PCB 布局

少量改动可直接用原生 API。批量操作或需要比较候选时再选下列工具。检查与设计决策按本次目标展开，不强制创建草稿。

## 原理图整理
按[原理图版式](schematic_style.md)统一图页、分区、位号、参数、网标和页脚。仅统一格式时只处理授权的外观对象。先预演确认器件和导线零移动。若工具会平移连通岛、重排或改线，改用原生接口只更新文字与非电气图形。对有图框的旧页先按原点和纸张核算可用区，复用已满足要求的内容。

- 选用 `schematic` 时可先用 `inspect_only: true` 诊断原生分组、本体碰撞、文字遮挡、导线交叉、离网格和锁定项。`visual_lint` 提供直连率、标识密度、导线穿体与局部信号分散情况。
- 所有工程按功能预留边框、标题、说明和电路空间。原生分区使用可编辑的矩形与文字，保留原有图纸边框、标题栏、锁定项和手工标注。先按供电与信号流对齐器件，短程信号优先正交直连。跨功能区用明确的同名网标，电源与地可用已命名母线。
- 常规整理使用同工程的 scan 或 .epro2 归档平移物理连通岛。自主重排可用 `mode: "rewire"` 和 `placements`，按官方原生引脚坐标重连并复核。已有完整分区时优先沿用。旧分区缺注释且标题下方有净空时，补说明并保留原框。空间不足时调整分区或分页。内框需按真实纸张与原点计算，默认图纸右下方的标题栏约宽 700、高 180 个原理图单位，自定义模板需另核。
- 分区说明同时适用于 schematic、synthesize 及 eco 新增电路。模型应按需求写已核实的功能、参数与连接关系。可在 `sections` 中给出 members、title、note，或在 `frames` 指定 x1、y1、x2、y2、title、note。再加 `notes` 数组可写多行核对事项。未提供说明时从已知参数、引脚和网络生成，不臆测电路作用。用户明确要求省略时可用 `draw_section_frames: false`。仅检查、网页手调和纯 PCB 工作不改原图。
- 保存后检查 `reopened_drawings` 中的 frames、texts、missing_or_changed 和 skipped。verified 仅核对已画内容，complete 为假时要列出原因。若没有新增框线，还需确认已有图框和说明覆盖目标模块。检查逐脚等价、器件身份、图框位置和 visual_lint，实看原生输出，禁止用网页整理视图代替原生核验。
- 传入 `execute: true` 可在写前备份与锁保护下自动落盘并独立重开复验（传入同磁盘指纹的 `scan` 自动复用基线归档并跳过冗余 PCB-DRC，大幅提速）。

## PCB 布局与候选比较
- 复用历史模块时，先核主件物料和逐脚网络。`reuse` 读取原生图页的镜像标志和 `preserved_wires`，保留原理图内部连线。PCB 用 `history_layout.inherit_native_module_layout` 按引脚、外围连接和物料双向匹配，再继承相对位姿。通过 `excluded_targets` 排除已分配件。逐件查看 `skipped`，共享件和歧义件独立布局，不能用输入顺序或最近距离强配。源和目标均有无极性证据时才允许交换两脚方向。核对锚点的型号、封装、焊盘几何及板面，不带入历史铜线、过孔或铺铜。
- 按[原厂资料](manuals.md)和[实接回路](power_and_trials.md)规划旁路、供回路径、功率出口及敏感区。动力通道按电流、铜厚、层叠、工艺和允许温升估算所需宽度，比较绕路、交叉与换层。`POWER_EXIT_MISALIGNED` 和 `PIN_CROSSING_INVERTED` 用于定位风险。
- 按机壳、插接方向和线束行程决定接口位置。侧插检查板边开口，垂直插接检查上方净空。`connector_edge_check` 仅作几何提示，不能据此移动固定件或认定插拔通过。
- 可用多边形几何和协商拥堵试算比较出线候选。`real_routing_trial.place_and_escape_search` 搜索焊盘附近的紧凑位置，`negotiated_congestion_trial` 和 `compare_route_orders` 定位多网竞争。试算不向原板写走线、过孔或铺铜，不调用官方自动布局或自动布线。
- `inspect` 一次实读即返回各原理图页分布与空白推荐落点（`schematic_pages`）及多引脚器件空闲脚与单端悬空短线脚（`ic_unused_pins`，可直接 `expand: ["schematic_pages", "ic_unused_pins"]` 缓存读取）；已完整支持 Type-C 等含圆弧边阻焊开窗（`ArcPoly`）的原生 Gerber 丝印检查。
- `place` 支持对新建空白板或已有板直接提交全板/局部 `poses`（支持 `x_mm/y_mm` 或 `x_mil/y_mil`、`angle_deg`、`side`）、`auto_silk: true`、`allow_silk_font_shrink: true`、`verify_gerber_silk: true`（调用嘉立创原生 Gerber `GTO`/`GTS`、`GBO`/`GBS` 分别复核双面字符笔画和开窗，另列封装图形与露铜交叠）、`reserved_zones`、`trial_route_pairs`、`strict_electrical: true`、`check_3d: true` 与 `execute: true`；**写前预检与独立重开均自动运行 `audit_electrical_layout` 与 `connector_edge_check`**（动态实测全板去耦电容与开关/反馈/采样局部节点焊盘中心距与边沿距 mm，并核验外部连接器板边可达性，`strict_electrical=true` 时拦阻严重电气退化写入），并核验 XY ≤ 2 mil、非目标零漂移、网表等价、几何碰撞、丝印、3D 网格与原生 DRC。
- `explore` 支持 `search.sort: "routing"`（配合 `rotations`、`priority_pairs`、`secondary_pairs`、`reserved_zones`）：局部增量探索时仅淘汰目标件硬冲突，再在完全相同的端点、线宽、间距、层和预算下运行成组试探，展示具体阻挡件、实测改善与受损旁路代价，生成标注“试算，未布线”的 `routing-*.svg`。绝不把飞线缩短、DRC 未连接数或超时误判为可布线性改善。
- 临时留空用 `reserved_zones`，按实际旋转轮廓检查。保留固定件，对可移动件尝试最小扰动，查看 `zones-overlay.svg`。确实需要改变用户固定条件时再说明冲突和可行取舍。撤销草稿不改原板，预留区不自动变成永久禁铜。
