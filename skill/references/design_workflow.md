## 3. 核心功能 B：智能硬件设计（新建工程 + 历史复用 + 自主设计）

新建、补画与改版均按[原理图版式](schematic_style.md)规划图页。按功能分页，重复通道保持位置和标注一致。改版只处理授权页和新增区。

0. **从零新建空白工程（`create`）**：接到从零设计新板需求时，用 `create`（指定 `name`、`width_mm`/`height_mm`、`pages` 及可选只读 `template_source` 借用空白图层和经核实的原生图框，零器件拷贝。新图默认 A3 横向，创建后回读图框和标题栏，缺失则在授权范围内用原生功能补齐）在本地工程目录真机创建真实可见、可打开编辑的 `.eprj3` 工程，同名已存在拒绝覆盖。
1. **检索历史模块（`index`）**：用户指定旧工程时第一优先级只读提取（不换库、不入库）；否则检索当前绑定库。按功能、料号、封装、工况与逐脚拓扑分级（完全适用／部分调整／仅作参考／不适用／证据不足／无匹配／空库／不可访问）；未记录耐压/电流上限时标明须核对原厂手册，绝不把网络名（如 `12V`/`5V`）误判为器件耐压上限。
2. **多路派生接网（`reuse`）**：既支持从已打包独立母版派生多路 CBB，也支持**直接从绑定历史库原生图页（`library_board` + `channels`，支持 `designator_map` / `port_map` / `material_bindings`）**提取完整 LCSC BOM、逐脚网络与相对 PCB 位姿，按已核实的端口映射合并允许共享的电源和地、隔离私网、规避宿主重号，直接输出可交由 `synthesize`（`execute: true`）实机落图的 `synthesize_blueprint` 与无铜皮 `pcb_target_poses`。
3. **缺失电路自主设计（`synthesize`）**：无合适历史模块时，结合原厂资料（`manual`）与 `ic_unused_pins` 空闲脚，用 `synthesize` 做动态参数选型与最坏工况校验（缺参数严格标 `UNKNOWN`），执行重号/漏接/同名异义合网及同蓝图器件坐标重合防串网预检，编译基于嘉立创 4.1.128 官方 `SCH_Source*` API 的脚本 `synthesize.js`；传入 `execute: true` 可自动完成写前备份、落盘、按需多页分批同步（`sync_pcb: false/true`）及独立重开双端核验（严格区分“原理图漏接/误接”与“PCB 未布线”）。
4. **整合交付**：调用 `schematic` 整理原理图。按同一版式复核各页，识别并保留已有分区，禁止为换样式全页清框。仅落原理图时指定 `sync_pcb: false`，核对目标页和其它页边界。仅在任务同时授权 PCB 布局时，才调用 `place`/`explore` 完成整板布局、可布线性优化与核查。

## 4. 核心功能 C：智能工程改版（`eco`）

- 用 `eco` 基于真实工程标出删除、保留、共享与新增清单，自动保护共享电源与保留通道（仅当显式 `force_remove_shared` 时才删专属电源退耦），追踪被删模块释放的主控引脚并通过 `release_host_pins` 清理废弃短线、`host_pin_links` 将已释放主控脚真机重绑至新模块（如蓝牙 UART），继承已有预留区并叠加天线净空区，生成基于官方 `SCH_SourcePrimitiveComponent.remove(withWires: true)` / `update` / `SCH_SourcePrimitiveWire.remove/add` / `add` 与图板同步的脚本 `eco_apply.js`。
- 传入 `execute: true` 自动在写前备份与锁保护下执行改版、图板同步及独立重开三方端点核对；精准拦截任何非目标引脚意外改网或合网，并核验新增器件在原理图与 PCB 双向可定位（自动兼容新增多引脚模块的未连 NC 空脚）。
