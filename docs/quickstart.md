# 第一次使用星罗引

[回到首页](../README.md) · [在线演示](https://songjixi1.github.io/Chenxi-PCB-Agent/) · [下载 Windows 试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.18/eda-hardware-agent-0.4.18-windows.zip)

想把旧板上一组电路带到新板，可以先看[历史模块复用的三句对话](history-reuse.md)。

## 从你手头的条件开始

| 已有条件 | 现在就能做的事 |
|---|---|
| 浏览器 | 在[演示页](https://songjixi1.github.io/Chenxi-PCB-Agent/)看操作，或解压试用包打开 `先看效果.html`。静态示例不连接工程。 |
| Windows、PowerShell、64 位 Python 3.11 或 3.12 | 跑四个随包案例，首次下载依赖时联网。无需模型、密钥或 EDA 客户端。 |
| 再加嘉立创 EDA 专业版和本机 Agent | 从对话中打开工作台，在自己的工程上读取、批注和核对。请先确认专业版可打开目标工程，官方 CLI 已配置。 |

下载发行页的 **eda-hardware-agent-0.4.18-windows.zip**，完整解压到新目录。GitHub 自动生成的 Source code 压缩包用于开发。要检查下载文件，可在下载目录运行 `Get-FileHash .\eda-hardware-agent-0.4.18-windows.zip -Algorithm SHA256`，将结果和[公布的摘要](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.18/SHA256SUMS.txt)比较。

## 不动自己的工程，先跑四例

在含 `try_examples.ps1` 的目录打开 PowerShell。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\try_examples.ps1
```

脚本在解压目录内建立独立的 `.trial` 环境，不注册日常 Skill。成功时会列出 A 至 D 四项结果并生成带时间的 JSON 报告。可用 `$LASTEXITCODE` 查看退出码。预期为 0，包含了应当拒绝或报错的反例。见[逐题输入和预期](../examples/README.md)。

### 试一下拖动、批注和撤销

四例运行成功后，在解压目录运行下方命令，使用刚才建立的临时 Python 环境。

~~~powershell
& .\.trial\Scripts\python.exe -I -X utf8 .\examples\workbench-demo\run.py
~~~

用浏览器访问终端打印的本机地址。可以预览 R2 的移动，接受为草稿，再撤销。按 Ctrl+C 退出。整个演示使用脱敏归档，不向模型发送批注，也不写回原板。

## 让 Agent 接手工程

在含 `install.ps1` 的解压目录打开 PowerShell。下面以 Codex 为例。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Target codex
```

如果提示存在多个同名历史模块复用库，请在嘉立创里核对准备使用的库。确认后将下面的示例路径换成该库的实际位置，再运行安装命令。不要把正在设计的主板路径当成历史库。

~~~powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Target codex -Library "D:\项目\历史模块复用库\历史模块复用库.eprj3"
~~~

重启 Agent，先做一次不连接工程的检查。

> 读取 eda-hardware-agent 安装目录里的 runtime.txt，用它指定的 Python 运行 `-I -m eda_agent.cli.local workbench --help`。请返回实际退出码和用法行，不打开工程。

输出应包含 `workbench --source`。如果 Agent 只给出一串步骤，请先确认它能在这台电脑上运行命令并读取结果。

### 第一轮先看图

把下面的示例路径和主板名换成自己的。

```text
$eda-hardware-agent
请读取 D:\项目\联调板\联调板.eprj3 中的 Board1。
打开工作台，找出左路电机驱动，把原理图与 PCB 对照给我看。
先别改板，也不要追加到历史库。
```

### 第二轮在图上提要求

在 PCB 上选择接口，按 `N` 写下“插座别动，给插头留出空间”。看到“已暂存”后回到原对话，发送“继续，先看我的批注，只改草稿”。如果换了对话，请从目标工作台复制接续指令，只交给有权访问同一工程的 Agent。

### 第三轮按需复用或写回

- **存为历史模块**　从工程结构选择一组电路，核对内部连线、外部接口和料号。缺料时可先保存符合条件的个人卡片。补齐资料并通过核验后，再明确要求追加到历史库。
- **在新板上复用**　告诉 Agent “沿用上次的左路电机驱动，先对照供电、封装和引脚顺序，把缺料和差异列给我”。需要切换历史库时指定有效的本地工程。
- **写回原板**　明确目标工程、修改范围和固定器件。保存后让 Agent 重新打开，核对目标位姿、非目标器件和网络。如果保存超时或状态未知，先停止写入，做只读核对。

## 其他 Agent 和大模型

Agent 需要读取本机文件、运行命令、保持工作台服务并把原始结果交给模型。它可以把网址交给你在浏览器打开。只会访问网页的聊天助手无法完成工程读写。

模型可以在本地或云端运行。它需要理解电路约束，正确传递路径、位号和参数，检查实际结果。判断手册插图或三维装配时，需要读图能力或可靠的图像分析工具。日常使用沿用 Agent 的模型配置，涉及云端模型时请先确认工程资料的共享范围。

安装器另有 DeepSeek、WorkBuddy、Claude、Antigravity 等入口。安装入口不代表相应的模型组合均已完成实机验收。详见[安装与调用](../skill/安装与调用.md)和[工作台操作](../skill/references/workbench.md)。
