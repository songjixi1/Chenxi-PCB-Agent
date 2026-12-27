# 星罗引开发记录 · 从离线读板到 0.4.15

[项目首页](../../README.md) · [逐条提交索引](commits.csv) · [版本变化](../../CHANGELOG.md) · [实测与局限](../evidence.md)

2026 年 12 月 12 日收到立项通过通知后，当晚创建了[项目仓库](https://github.com/songjixi1/Chenxi-PCB-Agent)。首条提交记录了电路离线分析和写入前检查。12 月 23 日，项目以“晨曦 PCB Agent”发布早期布局版。12 月 27 日，星罗引 0.4.15 公开了工作台、历史电路复用、试布反馈和四个可运行案例。

**先看两次公开发布。** [早期布局版](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.1.0-alpha.1)留下了四驱板的两种布局。[0.4.15](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.15)增加了从原理图选电路、在 PCB 上改草稿和回到嘉立创核对的操作。可以[比较两版源码](https://github.com/songjixi1/Chenxi-PCB-Agent/compare/v0.1.0-alpha.1...v0.4.15)，也可以直接查看[四驱板实测](../four-wheel.md)和[随包四例](../../examples/README.md)。

## 开发节点

日期按 Git 提交者时间记录，时区为 UTC+8。带链接的提交可在线查看。标为“仅本地”的短号对应[索引](commits.csv)中的完整 SHA，描述当时的开发工作，实测结论另见验收记录。

| 2026 年 | 开发变化 | 记录 |
|---|---|---|
| 12 月 12 日 | 从读图起步，分别提取导线、符号引脚和 PCB 焊盘，区分推算坐标与读回结果。 | [首条提交](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/271ce5fa7c3e8f44a4d771aa20762b3e0d47bee2) · [坐标核对](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/3ac93c94f1ee855e9e46ea6b43876b6ba6966f64) |
| 12 月 13 日 | 先检查裁剪通道和修改参数的影响，再从归档核对跨页连接。后续把差异比较、模块识别和分区整理接入同一流程。 | [ECO 分析](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/690446c3de80e2bc6be83f2056da8ca23aa0403b) · [归档检查](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/20b4278af38319c879bc8d91b920215ab081e87f) · 仅本地 `2e256e8`、`37034f3` |
| 12 月 14 日 | 从逐件移动扩展到批量整理 PCB，加入保存后独立重开、原生 CBB 双实例复用和四驱改两驱。 | 仅本地 `e05cf38`、`5f29eca`、`6ba0b71` |
| 12 月 15–16 日 | 从历史工程中寻找可组合电路，检查外围器件归属、局部导线和重开后的接网端点。 | 仅本地 `f06e066`、`a242b1c`、`9296535` |
| 12 月 20 日 | 保存可独立使用的 CBB 母版，在已有内容的工程中派生实例，加入三维网格检查。 | 仅本地 `04de4e5`、`d4cc940`、`a5cdd4e` |
| 12 月 21 日 | 处理异形板、跨面通孔碰撞和插拔空间，逐件比对目标、保存及重开后的位置与角度。 | 仅本地 `c8df334`、`bfc90a3`、`a87b160`、`17c8f36` |
| 12 月 22 日 | 支持向已有工程追加模块、单独补入器件，区分原有位号和派生位号。 | 仅本地 `52db11f`、`abe9a62`、`cba217b` |
| 12 月 23 日 | 发布 0.1.0-alpha.1。四驱板对照中，复用方案少了 3 处信号飞线交叉，但左前驱动的局部去耦距离变长。 | [公开源码](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/976d688d68c5c63bebc300cd08614820b2aa9dd8) · [两份布局实测](../four-wheel.md) |
| 12 月 27 日 | 发布 0.4.15 源码与案例。工作台支持双面编辑和跨对话接续。试布用于比较候选布局，演示中保留了原草稿。 | [版本提交](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/844c9c14467e2dc06eb18ac51df307dd786318ed) · [演示页](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/70767378ec1d02b859da0ad9b91ee55e1f6832ff) · [试布取舍](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=313) |

## GitHub 与本地记录怎样对应

记录范围固定到 0.4.15 源码发布及当日演示页的下列提交。索引按 SHA 去重，合计 **146 条**，其中 25 条可从公开分支查到，121 条只存在于本次核对的本地开发历史中。

| 历史 | 可追溯范围 | 与其他记录的关系 |
|---|---|---|
| 公开源码 `main` | [`271ce5f`](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/271ce5fa7c3e8f44a4d771aa20762b3e0d47bee2) → [`976d688`](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/976d688d68c5c63bebc300cd08614820b2aa9dd8) → [`844c9c1`](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/844c9c14467e2dc06eb18ac51df307dd786318ed) | 三条提交，依次为共同起点和两次发布快照。 |
| 公开早期开发 `codex/core-offline` | [截至 `20b4278` 的 21 条提交](https://github.com/songjixi1/Chenxi-PCB-Agent/commits/20b4278af38319c879bc8d91b920215ab081e87f/) | 与源码主线共享首条提交，也是本地开发线的前 21 条。 |
| 本地开发 | `271ce5f` 至 `cba217b`，共 142 条 | 扣除上述 21 条后，余下 121 条含 3 条合并记录。公开主线没有逐条合并这段历史。 |
| 公开演示页 `gh-pages` | [`e886a13`](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/e886a13488d12f3f828e2840d15c5ba44ca051a8) → [`7076737`](https://github.com/songjixi1/Chenxi-PCB-Agent/commit/70767378ec1d02b859da0ad9b91ee55e1f6832ff) | 两条独立的网站提交，单独列出。 |

[CSV 索引](commits.csv)列出提交时间、完整 SHA、父提交、公开状态、所在公开分支、人工整理的主题和可用链接。合并记录的两个父提交以空格分隔。仅本地记录须在保有原始对象的仓库中核对，单凭索引无法独立验证其内容或日期。日期反映提交记录，不代表首次上传时间。未形成独立提交的开发步骤不另行推算日期。

## 如何复查源码延续性

以下四个文件在列出的本地节点、本地开发线末端和两个公开版本中具有相同的 Git 文件对象编号（blob SHA）。点击任一版本即可查看文件。公开仓库可以独立验证两次发布之间的文件内容是否一致。

| 功能 | 本地节点 | 公开源码 | 文件对象编号 |
|---|---|---|---|
| 模块归属复核 | `dcdcea3` | [Alpha](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/976d688d68c5c63bebc300cd08614820b2aa9dd8/src/eda_agent/historical_assets/ownership.py) · [0.4.15](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/844c9c14467e2dc06eb18ac51df307dd786318ed/src/eda_agent/historical_assets/ownership.py) | `59a7a12f493ada5f50189d28f51d51396025d88b` |
| 局部拓扑分析 | `d4cc940` | [Alpha](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/976d688d68c5c63bebc300cd08614820b2aa9dd8/src/eda_agent/module_engine/analysis.py) · [0.4.15](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/844c9c14467e2dc06eb18ac51df307dd786318ed/src/eda_agent/module_engine/analysis.py) | `bb24a5ae88edd094c58c65b172bfe094546df1b7` |
| 三维网格包围盒 | `a5cdd4e` | [Alpha](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/976d688d68c5c63bebc300cd08614820b2aa9dd8/src/eda_agent/pcb_organizer/_obj_mesh.py) · [0.4.15](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/844c9c14467e2dc06eb18ac51df307dd786318ed/src/eda_agent/pcb_organizer/_obj_mesh.py) | `b09ef50687f8de33c4fb57a0d641a9a15fb4f717` |
| 通道拥堵估算 | `17c8f36` | [Alpha](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/976d688d68c5c63bebc300cd08614820b2aa9dd8/src/eda_agent/pcb_organizer/congestion_compact.py) · [0.4.15](https://github.com/songjixi1/Chenxi-PCB-Agent/blob/844c9c14467e2dc06eb18ac51df307dd786318ed/src/eda_agent/pcb_organizer/congestion_compact.py) | `92a47e815c1d6105ae87d5de70f66f90b2e19e20` |

在包含两个发布标签的公开仓库中执行以下命令。前两行显示提交与父提交，最后两行分别查询两版三维网格文件，结果应与表中同一行一致。

```shell
git log --reverse --format="%h %cs %p" v0.4.15
git log --reverse --format="%h %cs %p" 20b4278af38319c879bc8d91b920215ab081e87f
git rev-parse v0.1.0-alpha.1:src/eda_agent/pcb_organizer/_obj_mesh.py
git rev-parse v0.4.15:src/eda_agent/pcb_organizer/_obj_mesh.py
```

这组对照只说明所列文件的内容相同。复核功能时，可从[四项离线案例](../../examples/README.md)开始，实机操作与尚未验证的范围见[目标验收表](../evidence.md)。
