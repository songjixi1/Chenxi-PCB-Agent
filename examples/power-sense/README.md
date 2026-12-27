# B · 给四驱板增加电池电压采样

先按[安装指南](../README.md)安装本包中的硬件助手，再从包根目录用 PowerShell 运行。若使用自定义安装目录，请将 `$skill` 指向含 `runtime.txt` 的目录。

```powershell
$skill = Join-Path $HOME '.codex\skills\eda-hardware-agent'
$python = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
& $python -I examples/power-sense/run.py
```

加 `--json` 可查看工况、计算结果、拒绝原因及逐脚网络。脚本同时核对正反例，任何一项不符都会以非零状态退出。

## 看哪几处

自制夹具假设电池为 9.0 至 12.6 V，ADC 上限与参考均为 2.46 V。用 `synthesize` 比较两种上臂电阻，下臂均为 10 kΩ。电阻容差 ±1%，最坏上界按上臂取负偏差、下臂取正偏差独立复算。

| 试验 | 预期结果 |
| --- | --- |
| 上臂 39 kΩ | 最坏 2.6126 V，超过 ADC 上限 |
| 上臂 47 kΩ | 最坏 2.2472 V，余量 0.2128 V |
| 滤波电容的地端留空 | 预检定位到 C_VS1.2 并拒绝生成脚本 |
| 补回 GND | 预检通过，VBAT_ADC 应连接 R_VS1.2、R_VS2.1、C_VS1.1 和 U_MCU.47 |

示例采用 100 nF 滤波电容。采样时间为给定 12 位 ADC、采样电容与开关电阻条件下的简化估算，未覆盖外部滤波器启动或电池瞬态。12V、GND 和 U_MCU.47 是接口约定，未核实实际宿主占脚、料号或原厂额定值。仅在临时目录生成预检结果和未执行的脚本，退出即清理。不启动 EDA，不访问真实工程和历史库。
