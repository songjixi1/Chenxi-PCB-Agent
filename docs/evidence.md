# 星罗引 0.4.15 · 目标验收表

[回到首页](../README.md) · [完整演示](https://songjixi1.github.io/Chenxi-PCB-Agent/#full) · [四例复现指南](../examples/README.md)

## 开发目标与可核对的成果

[项目开发记录](history/development.md) · [历史原型重开实测](history/cases.md) · [三家模型同题复核](models/README.md)

星罗引以“晨曦·原理图驱动的 PCB 智能模块化设计 Agent”参加[嘉立创 EDA AI 生态热身赛](https://oshwhub.com/activities/ai-hardware-tool-ecosystem)的 AI Agent 赛道。2026 年 12 月 12 日收到立项审核通过通知。

下表依据同日的开发前需求确认稿整理。官网当前可核实项目名、赛道和立项状态，未显示原始目标全文及权重。因此这里只报告每项任务的结果与局限，不估算官方完成度。历史原型的实机写入、公开版演示与随包离线案例分开列示。

| 开发目标 | 已有依据 | 公开复核入口与边界 |
|---|---|---|
| 从已有工程识别模块，整理 PCB 后核对非目标器件与网络 | 四驱板识别出 17 组候选。历史原型按计划移动 24 件，另 58 件未移动，287 个焊盘的网络归属保持。 | [识别与边界](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=75) · [布局案例](../examples/check-layout/README.md)。候选需复核，尚无跨板盲测精确率与召回率。 |
| 提取历史模块并在接收工程中复用原生 CBB | 演示包含复位按键入库和另一次跨板复用。历史原型对驱动和电源分别做了双实例检查，具名网络端点分别核对 46 个和 26 个。 | [跨板复用](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=153) · [歧义匹配案例](../examples/history-reuse/README.md)。离线题只测位置匹配，原型驱动样本仍有 4 对同面重叠提示。 |
| 辅助工程改版（ECO），核对删除范围、保留连接和参数 | 历史原型将四驱改为两驱，原理图和 PCB 各去除同一组 12 件，46 个受保护引脚网络均相符。公开演示另用双路电源板。 | [改版重开](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=256) · [参数选择](../examples/power-sense/README.md) · [错接反例](../examples/desktop-climate/README.md)。尚未验证实物上电和可投产性。 |

**验收边界。** 三项历史任务具备保存重开记录。历史原型原生 DRC 未通过，具体问题见[历史核对表](history/cases.md)。要验证公开版的四个固定输入，可在解压目录运行 `try_examples.ps1`。要看嘉立创窗口中的结果，可直接播放[实机节选](https://songjixi1.github.io/Chenxi-PCB-Agent/#eda)。

## 工程演示

下表区分嘉立创客户端操作、工作台草稿、归档案例与离线计算。样本来自不同板卡，不能合并为一套连续改版结果。视频中的 Codex 对话含节选重排和输入示例。

| 目标 | 如何核对 | 结果和未验证范围 |
|---|---|---|
| 找出原理图对应的器件 | [00:26 · 三页联调板](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=26)，核对器件与引脚 | 该样本有 52 个器件、229 个引脚。图板对照不代表完成电气验证。 |
| 识别并保存历史模块 | [01:15 · 左路驱动](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=75)及[01:40 · 整板识别](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=100) | 左路六件电路用于预览。四驱板 82 件器件得到 17 组候选，仍需检查。入库演示用复位按键，重开后核对原有五块板与新增条目。 |
| 跨板复用并检查位置 | [02:33 · 在新工程里调用](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=153) | 独立原生 CBB 案例包含四路驱动、两路电源，40 件位置在重开后对上。新设计的供电、料号和接口仍需逐项核对。 |
| 背面选中正确器件 | [03:18 · 镜像与拖动](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=198) | 正反面同一位置分别选中 LED101 和 C102。背面右移 40 mil，回到正面核对 X 反向变化，其他 108 件保持原位。 |
| 批注和接续不串板 | [03:47 · 批注与接续](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=227) | 手动锁定冲突用隔离草稿回放。接续展示多工作台、同名板和旧端口被占用后的工程核对。 |
| 改版后回嘉立创复核 | [04:16 · 双路电源板](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=256)及[57 秒节选](https://songjixi1.github.io/Chenxi-PCB-Agent/#eda) | 25 件布局，越界 22 → 0，核对 10 处端口文字。实机补录只读重开已保存的原板。还剩 58 条未连接，三处封装与露铜区域待查。5 V 和 6 V 是设计目标，尚未上电实测。 |
| 用试布反馈改善布局 | [05:13 · 四驱板](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=313) | 多端网络试通数为 62、63、66。全通候选仍有 19 项丝印问题待核，部分关键线路及回流退化，保留原草稿。没有写入铜线，也没有完成原生布线 DRC。 |

[![双面镜像选择](images/flip.jpg)](https://songjixi1.github.io/Chenxi-PCB-Agent/#t=198)

## 离线复现

### 当前下载 · v0.4.17

下载 [v0.4.17 Windows 试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.17/eda-hardware-agent-0.4.17-windows.zip)，完整解压后执行 `try_examples.ps1`。[安装和运行步骤](quickstart.md)包含环境要求和完整命令。每个案例都能独立查看输入与预期结果。

### 0.4.15 历史验证 · 四例

| 案例 | 应当看到的结果 | 验证方式 |
|---|---|---|
| [A · 小电源板](../examples/check-layout/README.md) | 焊盘重叠 2 对 → 0 对，中心距 14.173 → 2.159 mm | 比较两套预置位置 |
| [B · 3S 电池采样](../examples/power-sense/README.md) | 39 kΩ 上臂越限，47 kΩ 时最坏 2.2472 V，同时检出漏接 | 输入和容差计算 |
| [C · 温湿度板](../examples/desktop-climate/README.md) | 保留 6 件，新增 J2 后 17 → 21 脚，反例定位 J2.3、J2.4 | 回放两份脱敏归档 |
| [D · 历史布局](../examples/history-reuse/README.md) | 正例复用 5 件，出现歧义时保留 4 件，跳过无法唯一确定的匹配 | 更换位号、顺序、旋转和候选 |

0.4.15 的发行安装包和公开源码重建包均通过这四个案例。另有[模型答卷和调用记录](models/README.md)供复核。四例仅验证给定输入下的行为，不涉及真实工程写入或生产验证。

### 文件级测试口径

- **0.4.15** 的 92 项是当时的历史记录。
- **0.4.17** 的 206 项是此前审查基线。
- **未发布改动**以对应源码目录实际运行 `python scripts/check.py` 的最终输出为准，不能沿用旧版计数。

文件级测试和离线回放不能证明浏览器交互已实测。浏览器实测只覆盖实际操作过的界面，客户端重开只核对保存后的工程。实物制作与上电表现还需单独验证。

## 资料与致谢

[早期四驱板布局实测](four-wheel.md)保留两个布局方案的得失。[第三方声明](../THIRD_PARTY_NOTICES.md)列出采用的算法和规则。晨曦解说由 MiniMax 合成，两段原创配乐由 OpenAI Sound 生成并按章节剪辑。