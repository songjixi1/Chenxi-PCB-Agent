# A · 小电源板旁路电容复核

先按[安装指南](../README.md)安装本包中的硬件助手，再从包根目录用 PowerShell 运行。若使用自定义安装目录，请将 `$skill` 指向含 `runtime.txt` 的目录。

```powershell
$skill = Join-Path $HOME '.codex\skills\eda-hardware-agent'
$python = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
& $python -I examples/check-layout/run.py
```

要看两张板图，给命令加 `--output ./layout-previews`。目标目录须为新目录，运行后可并排打开 `before.svg` 和 `after.svg`。加 `--json` 可查看机器可读摘要。核对失败时退出码非零。

## 看哪几处

1. 右侧电源接口 J1 与 100 nF 电容 C1 的两对焊盘分别重叠。预置调整只把 C1 的横坐标从 878 移到 405 mil，负载 U1、供电口 J1 和控制口 J2 固定。
2. `review` 对两份输入分别实算板框及焊盘冲突，重叠应从 2 对降到 0 对。再由 `audit_electrical_layout` 读取各自解析出的焊盘几何。C1.1 至 U1.1 的供电焊盘中心距和 C1.2 至 U1.2 的接地焊盘中心距均应从 14.173 mm 缩短到 2.159 mm。

本例由脚本临时生成四器件的离线 PCB 夹具，原理图页为空。调整坐标已给定，未运行自动布局。测量的是平面中心距，未核实铜线回流、丝印、三维装配、原理图等价或客户端 DRC。运行时不启动 EDA、不访问真实工程和历史库。除显式导出的预览图外，临时输入和回执随运行结束清理。
