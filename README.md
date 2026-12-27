<div align="center">

# 星罗引 · Xingluoyin

**嘉立创 EDA 专业版的 AI 硬件设计助手**

从原理图找出一组电路，在 PCB 上标出你的要求，再回到嘉立创核对改动。

[![Windows 试用版 0.4.15](https://img.shields.io/badge/Windows-0.4.15-1156a4?style=flat-square)](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.15)
[![Python 3.11 和 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-256676?style=flat-square)](docs/quickstart.md)
[![随包离线案例 4 项](https://img.shields.io/badge/Examples-4%20offline-087869?style=flat-square)](docs/evidence.md)
[![GPLv3](https://img.shields.io/badge/License-GPLv3-334c72?style=flat-square)](LICENSE)

**[▶ 在线看演示](https://songjixi1.github.io/Chenxi-PCB-Agent/)**　·　**[下载 Windows 试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.15/eda-hardware-agent-0.4.15-windows.zip)**　·　[快速上手](docs/quickstart.md)　·　[实测与局限](docs/evidence.md)　·　[更新记录](CHANGELOG.md)

[<img src="docs/images/cover.jpg" alt="星罗引 · 点击播放晨曦解说的项目预览" width="840">](https://songjixi1.github.io/Chenxi-PCB-Agent/#preview)

[70 秒快速预览](https://songjixi1.github.io/Chenxi-PCB-Agent/#preview)　·　[6 分 55 秒完整演示](https://songjixi1.github.io/Chenxi-PCB-Agent/#full)　·　[57 秒回到嘉立创](https://songjixi1.github.io/Chenxi-PCB-Agent/#eda)　·　[视频与字幕下载](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.15/xingluoyin-0.4.15-media.zip)

</div>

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

1. **只看效果**　打开[在线演示](https://songjixi1.github.io/Chenxi-PCB-Agent/)，或解压[试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.15/eda-hardware-agent-0.4.15-windows.zip)后双击 `先看效果.html`。不需要模型密钥。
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

**#嘉立创EDA AI生态热身赛** · Agent 赛道 · [目标验收表](docs/evidence.md)

仓库沿用 `Chenxi-PCB-Agent` 地址，项目名为星罗引，工作台与演示解说沿用晨曦。
