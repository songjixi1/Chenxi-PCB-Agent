<div align="center">

# 星罗引 · Xingluoyin

**嘉立创 EDA 专业版的 AI 硬件设计助手**

从原理图找出一组电路，在 PCB 上标出你的要求，再回到嘉立创核对改动。

[![Windows 试用版 0.4.18](https://img.shields.io/badge/Windows-0.4.18-1156a4?style=flat-square)](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.18)
[![Python 3.11 和 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-256676?style=flat-square)](docs/quickstart.md)
[![随包离线案例 4 项](https://img.shields.io/badge/Examples-4%20offline-087869?style=flat-square)](docs/evidence.md)
[![GPLv3](https://img.shields.io/badge/License-GPLv3-334c72?style=flat-square)](LICENSE)

**[▶ 在线看演示](https://songjixi1.github.io/Chenxi-PCB-Agent/)**　·　**[下载 Windows 试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.18/eda-hardware-agent-0.4.18-windows.zip)**　·　[快速上手](docs/quickstart.md)　·　[实测与局限](docs/evidence.md)　·　[更新记录](CHANGELOG.md)

[<img src="docs/images/cover.jpg" alt="星罗引 · 点击播放晨曦解说的项目预览" width="840">](https://songjixi1.github.io/Chenxi-PCB-Agent/#preview)

[B 站实机演示 · 7 分 47 秒](https://www.bilibili.com/video/BV1c327zQEjZ/)　·　[70 秒快速预览](https://songjixi1.github.io/Chenxi-PCB-Agent/#preview)　·　[6 分 55 秒完整演示](https://songjixi1.github.io/Chenxi-PCB-Agent/#full)　·　[57 秒回到嘉立创](https://songjixi1.github.io/Chenxi-PCB-Agent/#eda)　·　[视频与字幕下载](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.15/xingluoyin-0.4.15-media.zip)

**参赛复核**　[目标与实测](docs/evidence.md)　·　[四项离线案例](examples/README.md)　·　[三家模型答卷](docs/models/README.md)　·　[开发时间线](docs/history/development.md)

</div>

## 0.4.18 · 复用历史模块，接着调布局

> “从历史库里找出左前轮驱动，用在这个电源板副本上。原采样电阻缺货，请核对替代料并留痕。电机接口靠板边，原板其余元件和走线不动。保存后重开核对。”

Agent 可以直接用嘉立创 CLI 查料，沿用上次的派生记录补件、接线，按历史相对位置试排。拿到第一版后，可以只改某个接口或一组器件。重开时分别核对图板脚网、物料和位姿。建议先用工程副本，未布线或未做电气复核的结果不能用于生产。

[复用和接续调整](docs/history-reuse.md) · [查看实测和失败边界](docs/evidence.md#reuse-0418) · [离线试用工作台](examples/workbench-demo/README.md)

## 六层双轴板怎么复刻

[直接复制两段复刻指令](docs/pm6010-r9.md) · [下载可编辑工程和审图资料](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.17/PM6010-Dual-G474-R9-review.zip)

用一块 96 × 72 mm 的双轴板检查从历史模块到实际铜面的全过程。可在工作台逐层查看 2,363 条走线，定位独立相线焊盘，追踪六组采样支路，核对制造层。样本含 BOM、封装差异和仿真对照。尚未制作实物或上电，未附固件。

## 旧板上的电路，怎么搬到下一块板

> “沿用上次的左路电机驱动。先告诉我缺什么料，哪些线要接出去。”

星罗引会先找出对应的分区，列出命中的位号、待补的物料和对外接口。确认来源后，可以让它把一路派生成四路，逐路检查私有信号有没有串接。搜索和预检会保留原工程。

[看三句对话与实板归档对照](docs/history-reuse.md)　·　[下载 0.4.18](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.18)

## 从一条实际需求开始

> “帮我找出左路电机驱动。插座别动，给插头留出空间。先让我看一版。”

**星罗引**把对话、晨曦工作台和嘉立创 EDA 连起来。Agent 读取指定工程的器件、引脚和网络。你可以在原理图上核对连接，在 PCB 上拖动、锁定或批注，再让 Agent 接着改草稿。确定要写回的范围后，回到嘉立创检查实际结果。

| 从旧板找电路 | 在新板上改布局 |
|:---:|:---:|
| [![原理图和 PCB 对照核验模块边界](docs/images/module.jpg)](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=75) | [![工作台和嘉立创的同板框位置核对](docs/images/readback.jpg)](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=279) |
| [01:15 · 左路驱动的内部连线和外部接口](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=75) | [04:39 · 双路电源板写回后重新打开](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=279) |

| 你想做什么 | 可以怎样用 | 看演示 |
|---|---|---|
| 复用历史电路 | 从工程结构选择一组器件，或扫描整板。核对料号和连接边界，再决定是否存入历史库。新项目中直接告诉 Agent 要沿用哪一路。 | [整板识别](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=100) · [跨板复用](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=153) |
| 整理双面 PCB | 翻到背面框选、拖动或写批注，换回正面复核位置。在三维视图检查接口朝向与插拔空间。 | [双面编辑](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=198) |
| 换个对话继续 | 从目标工作台复制接续指令。新对话先核对工程、主板和草稿，多个同名工程也能区分。 | [接续与冲突](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=227) |
| 改电路并核对 | 以双路降压板为例，查看反馈电阻、器件位置和端口文字，保存后独立重开。 | [电源改版](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=256) |
| 判断布局好不好走线 | 让本地布线器试排，结合关键线路、回流和丝印问题决定是否调整布局。试布结果留在草稿中。 | [全通稿为何没采用](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=313) |

## 选择一种体验方式

**从源码试工作台**　[离线样例演示回放](examples/workbench-demo/README.md)，仅操作临时草稿，不连接真实工程。无需模型密钥或嘉立创客户端，可预览、接受和撤销候选。

1. **只看效果**　打开[在线演示](https://songjixi1.github.io/Chenxi-PCB-Agent/)，或解压[试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.18/eda-hardware-agent-0.4.18-windows.zip)后双击 `先看效果.html`。不需要模型密钥。
2. **用示例验证**　在解压目录打开 PowerShell，运行下面的命令。首次联网安装 Python 依赖，随后用随包输入完成四项离线检查。无需打开 EDA 或注册日常 Skill。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\try_examples.ps1
```

3. **接入自己的工程**　准备 Windows、64 位 Python 3.11 或 3.12、嘉立创 EDA 专业版和能执行本机命令的 Agent。以 Codex 为例，在试用包解压目录运行安装命令。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Target codex
```

重启 Codex，替换路径和主板名后发送下面的话。

```text
$eda-hardware-agent
工程 D:\项目\联调板\联调板.eprj3，主板 Board1。
打开工作台，帮我找出左路电机驱动，先别改板。
```

[Agent 和模型要求](docs/quickstart.md) · [其他安装目标与自检](skill/安装与调用.md) · [工作台操作](skill/references/workbench.md) · [随包四例](examples/README.md)

## 四个案例应该看到什么

上面的 `try_examples.ps1` 会依次执行四项检查。也可以按各行链接逐项运行，核对输入和反例。

| 案例 | 给工具的任务 | 预期结果 |
|---|---|---|
| [A · 小电源板](examples/check-layout/README.md) | 比较两套器件位置 | 焊盘重叠从 2 对降到 0 对，电源焊盘中心距从 14.173 mm 缩短到 2.159 mm。 |
| [B · 3S 电池采样](examples/power-sense/README.md) | 选择采样电阻并查漏接 | 39 kΩ 越限，47 kΩ 时最坏电压为 2.2472 V。漏接反例定位到 C_VS1.2。 |
| [C · 温湿度板改版](examples/desktop-climate/README.md) | 对照增加接口前后的归档 | 保留 6 件，增加 J2 后物理引脚从 17 个增加到 21 个。错接反例定位到 J2.3、J2.4。 |
| [D · 历史布局复用](examples/history-reuse/README.md) | 打乱位号、旋转并加入相同候选 | 正例复用 5 件，R1、R2 分别对应 R32、R31。当 R31、R99 无法区分时只保留 4 件。 |

**模型能读懂结果吗？** OpenAI、Google、DeepSeek 在 0.4.15 上各有一轮四题全部通过。Flash 首轮把未通过方案的电压填进了最终方案。可[查看全部答卷、失败原因与运行命令](docs/models/README.md)，也可直接用随包判分器复核。这组测试没有写入 EDA 工程。

## 看懂实测结果

双路降压板的 25 件器件写回后，重新打开核对了位置、角度和 10 处端口文字。越界从 22 件降到 0 件，仍有 58 条未连接，三处封装图形和露铜区需要复查。该结果只对应这块板的布局阶段。

[对照图、试布取舍与案例来源](docs/evidence.md) · [早期四驱板的两种布局](docs/four-wheel.md)

> **写板前**请确认目标工程、允许修改的范围和必须固定的对象。工作台中的“已暂存”表示本地草稿已保存。若实际保存结果不明，请先只读核对。投板前还需完成布线、原生规则检查和工程复核。

## 开发与反馈

| 入口 | 内容 |
|---|---|
| [Skill](skill/SKILL.md) · [参考资料](skill/references) | Agent 如何读取工程、处理批注和核对变更 |
| [工程接口](src/eda_agent/eda_adapter) · [本机工作台](src/eda_agent/workbench) | 嘉立创的数据读取、画布和交互 |
| [历史模块](src/eda_agent/historical_assets) · [布局检查](src/eda_agent/pcb_organizer) | 模块匹配、几何计算与布局质量 |
| [从源码构建](CONTRIBUTING.md) · [报告问题](https://github.com/songjixi1/Chenxi-PCB-Agent/issues/new/choose) | 复现步骤、提交检查和脱敏要求 |

## 许可与署名

感谢嘉立创 EDA 和开源硬件作者，以及 [easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent)、[lceda-pcb-automation](https://github.com/v0id-byte/lceda-pcb-automation)、[trouting](https://github.com/TommyHolt/trouting) 的贡献者。引用部分的许可与署名见[第三方声明](THIRD_PARTY_NOTICES.md)。

作者为 [songjixi1](https://github.com/songjixi1)。程序代码和 Skill 按 [GNU GPLv3 单一版本](LICENSE) 发布。分发受协议约束的改版时，请按 GPLv3 向接收者提供对应源码。晨曦形象、音色、视频与硬件样本单独说明，详见[授权范围](NOTICE.md)。

**#嘉立创EDA AI生态热身赛** · AI Agent 赛道 · [目标验收表](docs/evidence.md)

星罗引的参赛立项名称为“晨曦·原理图驱动的 PCB 智能模块化设计 Agent”。

仓库沿用 `Chenxi-PCB-Agent` 地址，项目名为星罗引，工作台与演示解说沿用晨曦。
