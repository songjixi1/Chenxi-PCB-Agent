# C · 给 SHT40 温湿度板增加 OLED 接口

先按[安装指南](../README.md)安装本包中的硬件助手，再从包根目录用 PowerShell 运行。若使用自定义安装目录，请将 `$skill` 指向含 `runtime.txt` 的目录。

```powershell
$skill = Join-Path $HOME '.codex\skills\eda-hardware-agent'
$py = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
& $py -I -X utf8 examples/desktop-climate/run.py
```

## 预期结果

- 脚本按 `plan.json` 比对改前、预期和改后归档。保留 6 件的物料、位姿和原有连接，17 脚增至 21 脚。原理图与 PCB 逐脚一致，J2 的 1 至 4 脚依次接 GND、3V3、SCL、SDA。
- 反例只在内存中对调计划里的 J2.3 和 J2.4。同一份改后归档应准确报出两处错接。正反例均符合预期时退出码为 0，加 `--json` 可看明细。全程不启动 EDA，不写工程或库。

## 归档来自哪一步

首次真机布局超时后暂停写入，独立只读对账确认磁盘与写前一致。解除冻结后，**工作树修正版**在同一工程完成下列三步，每步均保存并独立重开。当时的正式安装版 0.4.3 未包含本次修正，仅用于离线回放两份脱敏重开归档。

| 真机步骤 | 独立重开结果 | 示例输入 |
|---|---|---|
| 布局原有 6 件 | 原理图与 PCB 的 17 脚一致，目标位置最大偏差 0 mil | [before.epro2](before.epro2) |
| 新增 J2 并同步 PCB | 改前、计划和重开实读的端点核对通过，结果为 `ECO_VERIFIED`。图板 21 脚一致 | [变更计划](plan.json) |
| 放置 J2 并调整丝印 | 仅移动 J2 至顶层 (300, 150) mil、0°，原 6 件位姿未变。目标位置偏差 0 mil，图板 21 脚仍一致 | [after.epro2](after.epro2) |

## 为什么还不能投板

- **U1.5 中心焊盘仍有铜，禁止投板。** [Sensirion SHT4x V7.3 图 17、18](https://sensirion.com/media/documents/33FD6951/6A7C10A0/HT_DS_Datasheet_SHT4x_V7.3.pdf#page=16) 要求传感器下方除四脚焊盘外禁铜。中心焊盘虽未接网，仍须换用符合手册的四焊盘封装并重新检查。
- **原生 DRC 未通过。** 4 个网络有 20 项未连接（No Connection）。走线、过孔和铺铜均为零。飞线交叉由 2 处增至 4 处，其中信号飞线由 0 处增至 1 处。未验证实际布线、回流与载流。
- 最终布局无越界、器件或焊盘重叠，丝印与开窗检查未见冲突。7 件原生三维模型的同侧包围盒未见碰撞，最小间隔约 1.126 mm。外壳、线束与实际插拔空间仍待验证。
- 主机和 OLED 均外接。J1、J2 同向同针序，仍须核实外接设备针序、插接方向，并结合外部上拉及总线电容复核板上两只 10 kΩ 上拉。
