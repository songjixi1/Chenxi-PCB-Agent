# 嘉立创 EDA AI 硬件助手 · 四例复现指南

#嘉立创EDA AI生态热身赛

源码读者还可从仓库根目录运行 `python examples/workbench-demo/run.py`，在浏览器预览并撤销 R2 的移动。离线样例演示回放，仅操作临时草稿，不连接真实工程。详见源码中的 `examples/workbench-demo/README.md`，此入口独立于试用包四例。

## 只想试一遍

在 Windows 完整解压四例包，在含 `try_examples.ps1` 的目录打开 PowerShell。准备 64 位 Python 3.11 或 3.12。首次联网安装依赖，再运行四项离线检查。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\try_examples.ps1
```

试用环境在解压目录的 `.trial` 中，结果为解压目录新建的“四例复测”JSON 文件。退出码 0 表示正例和预期失败的反例都符合预期。再次执行复用环境并保留旧报告。脚本不注册日常 Skill，不需要模型、密钥或嘉立创客户端。希望在对话里使用助手时，再按下节安装。

## 在 Windows 安装

需要 64 位 Python 3.11 或 3.12。将含四个案例的安装包解压到新目录，确认 `install.ps1` 与 `examples` 在同一层。在该目录用 PowerShell 执行以下命令。首次安装需要联网获取 Python 依赖。若已安装旧版，也请用本包更新，确保复核时程序与随附的 wheel 一致。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Target codex
```

从源码构建时，可先在仓库根目录运行 `python scripts/build_local_skill.py --with-examples .work/contest-install`，使用尚不存在的目标目录，再到新目录运行上述命令。实际操作工程需另装嘉立创 EDA 专业版，见 [安装与调用](../skill/安装与调用.md)。

## 运行与核对

回到含 `examples` 文件夹的目录。以下四个案例只使用本地输入，不启动嘉立创，不改个人设计和历史库。自定义安装时将第一行改成自己的 Skill 路径。

```powershell
$skill = Join-Path $HOME '.codex\skills\eda-hardware-agent'
$py = (Get-Content -LiteralPath (Join-Path $skill 'runtime.txt') -Raw).Trim()
& $py -I -X utf8 examples/verify.py --report first-check.json
```

总复核逐题启动安装解释器、检查退出码和实测值。报告包含程序内容和本次四题输入指纹。随附 wheel 的代码和实际安装不符时停止。输出须使用新路径。需要逐项排查时单独运行相应命令。

```powershell
& $py -I -X utf8 examples/check-layout/run.py
& $py -I -X utf8 examples/power-sense/run.py
& $py -I -X utf8 examples/desktop-climate/run.py
& $py -I -X utf8 examples/history-reuse/run.py
```

| 输入 | 预期观察 |
|---|---|
| [A 小电源板](check-layout/README.md) 的两套预置位置 | C1 与 J1 重叠 2 对变 0 对，电源及地焊盘中心距 14.173 → 2.159 mm。加 `--output ./preview-a` 输出 SVG 到新目录 |
| [B 四驱板 3S 电池采样](power-sense/README.md) 的输入与容差 | 39 kΩ 上臂越限，换 47 kΩ 后最坏 2.2472 V。检出 C_VS1.2 漏接并核对更正后的端点 |
| [C 温湿度板](desktop-climate/README.md) 的两份真机重开归档（已脱敏）和变更计划 | 保留 6 件，新增 OLED 接口 J2，17 → 21 脚。仅在反例计划中对调时钟线与数据线，准确指出 J2.3、J2.4 |
| [D 历史布局复用](history-reuse/README.md) 对同料上拉改位号、逆序、旋转并制造歧义 | 复用 5 件，歧义时保留 4 件。R2 不能在 R31、R99 间强配 |

要让不同模型对同一版本作答，参见 [同题复核](同题复核.md)。只运行这四例不能当作模型兼容性实测。

每条命令结束后查看 `$LASTEXITCODE`。正例及反例都符合预期时返回 0。加 `--json` 可读取结构化明细。

案例 C 的归档采集于 0.4.3 开发期间。“工作树修正版”指当时用于真机操作、尚未打包的源码修复，与当前 v0.4.17 下载指引无关。首次布局超时后先只读对账，确认磁盘与写前一致。解除冻结后，六件布局、新增 J2、放置 J2 分别保存并独立重开。**正式安装版 0.4.3 仅离线回放脱敏归档，未包含这次修正。** 温湿度板仍有 20 项未连接，传感器中心焊盘有铜，禁止投板。四例均不作生产依据。
