# 更新记录

## 0.4.18（本地候选版 · Unreleased）

**尚未发布远端新版本，当前公开发行下载仍为 v0.4.17**（[发行页](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.17)）。

- 原理图版式（`be4c00a`）：统一新建、复用和改版的排版规范，逐页核验图框、文字和连线。
- 工程可靠性（P0-01 ~ P0-08）：
  - 严格校验 `execute`、`sync_pcb`、`allow_hard_warnings` 等具副作用的开关类型，拒绝字符串 `"false"` 等误转换。
  - 显式切换工程时强制核实目标并更新绑定，禁止命中只读缓存后仍写入旧工程。
  - 统一模块编号与 `module_uid` 解析，未知、歧义或无效保护条件直接报错。
  - 所有支持 `--output-file` 的入口写前排他占位，冻结锁改用跨平台原子创建防止覆写。
  - 跨工程复用解耦 `keep_identity` 与 `allowed_host_nets`，显式 `shared_nets=[]` 不得按同名自动共享网络。
  - ECO 改值区分等值标注（如 `10k` → `10kΩ`）与真实阻值变化；改值未换料返回 `ECO_VERIFIED_PENDING_MATERIAL`，保留用户物料属性但不冒充完全验收通过，同时在写盘与图板一致时正常释放工程锁（`VERIFIED_PENDING_MATERIAL`）以便继续选料或修改。
  - 修复真机 4.1.128 删除孤立 `Netport-BI` 时 `removeNetFlag` 返回 `PRIMITIVE_TYPE_MISMATCH` 的问题（仅针对该错误码回退 `remove(..., withWires: false)`），并修正冻结锁冲突时的错误提示避免误导为输入 JSON 格式错误。
  - 统一双面 PCB 换面镜像（局部 X 轴镜像、旋转、SMD 铜层翻转）与预览/布局/3D/写后几何口径。
  - 统一写前预检与重开验收的五类分级（原有、新增、恶化、显式允许、阻断项）。
- 工作台体验与请求防护（P1-09 ~ P1-11、P1-17）：
  - 单纯选中或查看器件不再递增草稿 `revision` 或清除已有 AI 候选。
  - 翻面后自动跟随目标层并清理不可见选区，阻止键盘微调/拖拽误改隐藏器件。
  - 批注保存观察视角、镜像状态、筛选层和坐标方向，完善 6 种处理状态并校验修改类批注的真实前后差异。
  - 统一 `/api/edit` 与 `/api/history`、`/api/routing` 的 `Origin`、`Sec-Fetch-Site`、`X-Workbench` 同源防护。
- 大模型调用效率（P1-12）：优化 `--brief` 首轮摘要，固定呈现硬性结论、阻断计数、最严重冲突、未验证项与接插件插拔风险，并修复 `expand=["mounting"]` 映射。
- 安装器、演示与 CI（P1-13 ~ P1-16）：
  - 统一 `install.ps1` 与 `try_examples.ps1` 的 64 位 Python 3.11/3.12 探测、`runtime.txt` 无 BOM UTF-8 编码、多宿主安装前预检与 `managed-files.json` 受管清理。
  - 新增[离线工作台演示](examples/workbench-demo/README.md)，无需模型密钥或嘉立创客户端即可体验选件、批注、预览与撤销。
  - 补充 Windows GitHub Actions 离线 CI（待推送后由远端实际运行验证）。

## [0.4.17 · 多层板复核和双轴板复刻](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.17)

- 写入后区分待验、已核对与可再次写入。对照预期、实际回读和重开后的走线、孔与铜面，检查执行失败、漏检与同网旧线。
- 工作台显示版本、真实铜层、单独焊盘和多铜盘逻辑脚。可按网名与引脚定位邻近走线、参考面开窗和换层回流候选。
- 识别分立功率桥与成对测量端，保护容易接入同网覆铜的测量线。复用卡片可附电源、回流、保护和采样约束，缺料建议可标注额定值和证据。
- 新增 [board-audit](skill/references/board_audit.md) 只读交付检查。六层支持查看和实铜复核，试布仍限双层和四层。

[双轴板样本、两段复刻指令和限制](docs/pm6010-r9.md)

## [0.4.16 · 历史模块复用](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.16)

- 从整板识别中同时查看原理图完整分区与局部电路。同页多组分别检索，保留各自的器件范围。原生库按所选图页定位定义板，避免用空白首页检查子板。
- 工作台与 Agent 支持按方位、位号、型号前缀和网络缩小范围。检索可附带来源预检，简报按编号列出缺料、连接冲突和对外端口。
- 修正底面封装坐标差异导致的历史模板漏配，保留对实际镜像、脚号和槽孔差异的检查。
- 按独立记录的工况筛查冲突。仅有拓扑、网名、型号或用途说明时，不宣称额定能力已经验证。

[使用方法、三个归档的对照数据与已知限制](docs/history-reuse.md)

## [0.4.15 · 星罗引 Windows 试用版](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.15)

相对上一份公开 Alpha，当前试用版新增以下工作方式。

- 在工程结构中选择电路，或让助手扫描整板。核对引脚和连接边界后保存个人卡片或追加到历史库，支持新工程检索复用。
- 在本机工作台翻到背面拖动器件、锁定接口、写区域批注，切换三维视图后继续检查装配空间。
- 从目标工作台复制接续指令，换对话核对工程身份和草稿版本。
- 从电源改版和本地试布结果回看布局。试布用于评估候选，不写入正式铜线。
- 补充 Agent 和模型要求、四项可运行案例、实机视频与分章字幕。代码与 Skill 按 [GPLv3](LICENSE) 发布，详见[范围说明](NOTICE.md)。

[快速上手](docs/quickstart.md) · [目标验收表](docs/evidence.md)

## [0.1.0-alpha.1 · 晨曦 PCB Agent](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.1.0-alpha.1)

提供未布线 PCB 的本地布局 Skill 和早期四驱板布局对照。旧版源码、安装包和说明仍可从对应标签查看。
