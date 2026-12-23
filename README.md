# 晨曦 · Chenxi PCB Agent

让 AI 读懂原理图，帮你在嘉立创 EDA 专业版里摆好一块未布线的 PCB。你可以指定接口、安装孔和需要保留的区域，先看草案，再决定是否写入工作工程。

**[下载 Windows Alpha 安装包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.1.0-alpha.1/eda-hardware-agent.zip)** · [发布说明](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/tag/v0.1.0-alpha.1) · [Skill 操作说明](skill/references/local.md)

## 同一块四驱控制板，两种布局

这块 83 × 63 mm 的板子最初有 82 件器件散在板框外。AI 按 19 个功能分区设计，在两份独立工作工程上分别验证自主布局和四路驱动布局复用。点击图片可查看原尺寸。

| A · 自主布局 | B · 复用四路 AT8236 布局 |
|:---:|:---:|
| ![自主布局重开实读图](docs/images/independent.png) | ![四路复用重开实读图](docs/images/reuse.png) |
| 按当前电路安排供电、采样和接口 | 匹配 20 件器件，保留 15 件相对位姿，微调 5 件 |

<details>
<summary>查看布局前的原始状态</summary>

![起点，全部器件在板框外](docs/images/before.png)

</details>

两张结果图来自嘉立创专业版 4.1.128 通过官方 CLI 保存并独立重开后的顶层丝印和开窗图层。两份方案均未使用官方自动布局或自动布线，未带入历史走线、过孔或铺铜。

| 客户端重开核对 | A | B |
|---|---:|---:|
| 器件 / 位号与方案不符 | 0 / 0 | 0 / 0 |
| 越界 / 本体重叠 / 焊盘重叠 | 0 / 0 / 0 | 0 / 0 / 0 |
| 原理图及 PCB 网表变化 | 无 | 无 |
| 信号飞线交叉 | 192 | 189 |
| 左前驱动供电脚至 100 nF 电容焊盘中心距 | 2.259 mm | 4.681 mm |

B 的信号飞线交叉少了 3 处，A 的局部去耦距离更短。两板均未布线，原有 268 条未连接仍在。位号未检出重叠，部分封装图形仍压开窗。四个安装孔缺少 3D 模型，部分手册来源与封装适用性待确认。尚未进行打板、上电或负载验证。

## 安装

准备 Windows、PowerShell 7、Python 3.11 或 3.12、Codex 和已配置半离线模式的嘉立创 EDA 专业版。确保官方命令 `lceda-pro` 在 PATH 中。首次安装需联网下载 Python 依赖。

1. 下载上方的 **eda-hardware-agent.zip**，解压到空目录。在解压目录打开 PowerShell。
2. 运行下方命令。安装程序会创建独立 Python 环境，遇到同名 Skill 会停止。
3. 重启 Codex，试试下面的指令。

```powershell
pwsh -NoProfile -File .\install.ps1
```

## 试着这样问

- `$eda-hardware-agent 检查本机嘉立创 CLI 和运行环境，先别创建模块库或修改工程。`
- `$eda-hardware-agent 读取我指定的未布线工作工程，检索历史模块，固定接口和安装孔，查关键芯片手册，给我看整板布局草案。`
- `$eda-hardware-agent 把驱动区往电机接口靠近，比较调整前后的去耦距离和丝印冲突，只预览。`

## 使用边界

- 仅在已保存、关闭的本地单主板未布线工作工程上试用。使用独立工作副本，工程目录和同名 `.eprj3` 应位于客户端已登记根目录下一级。暂不支持已布线板、复杂规则区域和通用 ECO。
- 首次初始化会关联或创建本地「历史模块复用库」。可发现新增图页并询问用途。自动匹配仍依赖已校验的个人布局母版。添加原生 CBB 需要单独确认。
- 确认具体方案后才写入目标工程。写前备份，写后重开核对。如遇中断，先核实现场再决定是否恢复。运行记录和备份默认保存在用户文档目录的 `EDA-Assistant` 下，请勿公开上传。
- 上图记录开发版的实机实验。公开 Alpha 精简了开发工具和实验审批入口，尚未在此发行包上连续完成三轮真机写入。请复核手册、机械条件、布线和 DRC 后再决定是否制板。

## 从源码验证

在独立 Python 环境的仓库根目录运行以下命令。文件级测试不需要打开嘉立创客户端。

```powershell
python -m pip install -e ".[dev]"
python scripts/check.py
eda-local --help
```
