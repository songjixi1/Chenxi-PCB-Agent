# 星罗引 0.4.15 · 目标验收表

[回到首页](../README.md) · [完整演示](https://songjixi1.github.io/Chenxi-PCB-Agent/#full) · [四例复现指南](../examples/README.md)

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

从[发行页](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.4.15)下载试用包，完整解压后执行 `try_examples.ps1`。[安装和运行步骤](quickstart.md)包含环境要求和完整命令。每个案例都能独立查看输入与预期结果。

| 案例 | 应当看到的结果 | 验证方式 |
|---|---|---|
| [A · 小电源板](../examples/check-layout/README.md) | 焊盘重叠 2 对 → 0 对，中心距 14.173 → 2.159 mm | 比较两套预置位置 |
| [B · 3S 电池采样](../examples/power-sense/README.md) | 39 kΩ 上臂越限，47 kΩ 时最坏 2.2472 V，同时检出漏接 | 输入和容差计算 |
| [C · 温湿度板](../examples/desktop-climate/README.md) | 保留 6 件，新增 J2 后 17 → 21 脚，反例定位 J2.3、J2.4 | 回放两份脱敏归档 |
| [D · 历史布局](../examples/history-reuse/README.md) | 正例复用 5 件，出现歧义时保留 4 件，跳过无法唯一确定的匹配 | 更换位号、顺序、旋转和候选 |

发行安装包和公开源码重建包均通过这四个案例。该结果仅验证随包输入和预期行为，不能代替其他厂商模型测试、真实写入验收或生产验证。公开仓库的 `python scripts/check.py` 另含 92 项文件级测试。

## 资料与致谢

[早期四驱板布局实测](four-wheel.md)保留两个布局方案的得失。[第三方声明](../THIRD_PARTY_NOTICES.md)列出采用的算法和规则。晨曦解说由 MiniMax 合成，两段原创配乐由 OpenAI Sound 生成并按章节剪辑。