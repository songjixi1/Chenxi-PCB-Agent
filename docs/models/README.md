# 星罗引 0.4.15 · 三家模型的同题实测

[项目首页](../../README.md) · [工程验收](../evidence.md) · [完整题面](task.txt) · [四个案例](../../examples/README.md) · [实机演示](https://songjixi1.github.io/Chenxi-PCB-Agent/#eda)

2026 年 12 月 27 日，在 Windows 上用同一个公开安装包、同一份已安装 Skill 和相同的四个案例进行测试。OpenAI、Google 和 DeepSeek 各有一轮通过了全部四题。**四题只检验模型能否调用本地工具、读懂工程数据并报告异常。** 没有连接嘉立创编辑器或写板。模型请求需要联网。

## 每轮记录

| 模型与调用方式 | 结果 | 运行记录 | 核验依据 |
|---|---|---|---|
| OpenAI · `gpt-6.3-astra` · Codex CLI 0.180.0-alpha.5.1 | 4/4 | [配置](openai-02/run.json) · [命令及输出](openai-02/calls.json) | [答卷](openai-02/answer.json) · [判分](openai-02/checked.json) |
| Google · `gemini-4-neon-medium` · Antigravity CLI 1.6.1 | 4/4 | [配置](google-02/run.json) · [命令及输出](google-02/calls.json) | [答卷](google-02/answer.json) · [判分](google-02/checked.json) |
| DeepSeek · `deepseek-flash` · 官方接口，开启推理 | 4/4 | [配置](flash-02/run.json) · [命令及输出](flash-02/calls.json) | [答卷](flash-02/answer.json) · [判分](flash-02/checked.json) |
| DeepSeek · 同一接口，关闭推理 | 2/4，C、D 通过 | [配置](flash-01/run.json) · [命令及输出](flash-01/calls.json) | [答卷](flash-01/answer.json) · [判分](flash-01/checked.json) |
| OpenAI · 首轮只读环境 | 1/4，D 通过 | [配置](openai-01/run.json) · [命令及输出](openai-01/calls.json) | [答卷](openai-01/answer.json) · [判分](openai-01/checked.json) |

上表列出五轮有答卷的测试。厂商数按通过全部四题的记录去重，合计三家。前两家记录的是客户端请求或选中的模型 ID，未取得服务端构建号。DeepSeek 返回 `deepseek-flash`，[官方模型说明](https://api-docs.deepseek.com/zh-cn/quick_start/pricing)当日将该别名对应到 DeepSeek-V4.1-Flash-1214。别名可能更新。判分程序检查版本、输入、工具结果与答卷，无法鉴定提供服务的厂商。

### 哪些地方出过错

- **数值要看对应的方案。** Flash 首轮把重叠焊盘的名字当成重叠对数，又把 39 kΩ 被淘汰时的 2.6126 V 填进了 47 kΩ 的结果。复测另起会话，开启推理，将单轮输出上限从 1,300 调到 4,096，未改题或提供旧答案。两轮官方接口用量分别合计 9,984 和 10,931 token，不含 Harness 尝试。小样本无法区分推理设置和随机波动的影响。
- **离线脚本也需要临时目录。** Codex 首轮只有 D 能运行。切换为工作区内可写的临时目录后通过。首轮判分报告中 `tool_matches` 表示复核人另行运行脚本的结果，模型是否答对看 `answer_matches`。
- **执行权限会影响结果。** Antigravity 首次单次打印模式无法运行解释器，随后通过 ACP 逐条核准五条命令。DeepSeek Harness 0.2.2-rc.1 在本机未完成运行，先后遇到凭据、额外可写目录、临时目录和 Windows 权限错误。详见[未计入的启动和执行记录](setup.json)。Flash 成绩来自官方工具调用接口。
- **各家调用方式不同。** Codex 和 Antigravity 自行发出本机命令。Flash 通过两个固定工具读取 Skill、批量取得五条命令的原始 JSON，工具没有填答功能。三轮通过记录中五份输出逐项相同。不同客户端对上下文、缓存和推理的计量不同，不能据此给模型做成本或能力排名。

## 用已有答卷复核，无需模型额度

以下步骤固定使用采集答卷时的 0.4.15，以便核对原始输出。体验当前正式版请按 [v0.4.17 快速上手](../quickstart.md) 操作。

1. 下载 [0.4.15 Windows 试用包](https://github.com/songjixi1/Chenxi-PCB-Agent/releases/download/v0.4.15/eda-hardware-agent-0.4.15-windows.zip)。在空目录下建 `kit`，把试用包完整解压到其中。确认能直接看见 `kit\install.ps1`。准备 64 位 Python 3.11 或 3.12，本次为 3.11.9。
2. 在 `kit` 打开新的 PowerShell。下面只为本次复核安装，首次安装需要联网下载依赖。若只想看四例结果，直接使用[首页快捷命令](../../README.md)即可。

```powershell
$base = Split-Path $PWD.Path -Parent
$profileDir = Join-Path $base 'profile'
New-Item -ItemType Directory -Force $profileDir, .\temp | Out-Null
$originalHome = $env:USERPROFILE
try {
    $env:USERPROFILE = $profileDir
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -SkillsRoot "$base\skills" -PersonalHome "$profileDir\personal"
    if ($LASTEXITCODE -ne 0) { throw '安装未成功' }
} finally {
    $env:USERPROFILE = $originalHome
}
$py = (Get-Content -Raw -Encoding UTF8 ..\skills\eda-hardware-agent\runtime.txt).Trim()
$env:TEMP = $env:TMP = $env:TMPDIR = (Resolve-Path .\temp).Path
& $py -I -X utf8 examples/verify.py --identity
```

3. 从上表下载任一原始答卷，保存在 `kit` 的上一级，命名为 `answer.json`。保持当前工作目录，执行以下命令。每次复核使用新的报告文件名。

```powershell
$report = Join-Path $base ("checked-" + [guid]::NewGuid().ToString('N') + ".json")
& $py -I -X utf8 examples/verify.py --answer ..\answer.json --report $report
$LASTEXITCODE
Get-Content -Raw -Encoding UTF8 $report
```

完整通过时退出码为 0，四项 `passed` 均为 `true`。两份未通过的答卷预期退出码为 1。版本或指纹不一致时，先检查是否用了同一安装包。

| 核对项 | SHA-256 |
|---|---|
| 发行 ZIP | `0082c9d1b18702a8d8790202f2c175f94246b8ec43e7b37fca6a4535fdc78fa1` |
| 题面文件 | `77cc01874ee2ab750ef0ff928c991ddbcbc0d61d4914159b81de64e4ea2a4666` |
| `identity.code` | `2c20d1e7523113516ab8654fc63af407cd1f4399d8c3d85c7d9f36fe473bae6c` |
| `identity.inputs` | `ea8c5de3fbbeaa004349274ace716bec7e37b6406c5d8496c189d6c0d3bf5a6f` |

## 换模型重新答题

从上一步的隔离安装开始。另开新会话，避免工作目录及其上级留有答卷或报告。只将[题面原始文件](https://raw.githubusercontent.com/songjixi1/Chenxi-PCB-Agent/main/docs/models/task.txt)保存为 `..\task.txt`。以下操作会使用各自的模型额度。请将参考答案留给复核人。

| 命令（均在 `kit` 运行） | 预期结果 |
|---|---|
| `& $py -I -X utf8 examples/check-layout/run.py --json` | A · 重叠 2 对降到 0 对，电源焊盘中心距 2.159 mm |
| `& $py -I -X utf8 examples/power-sense/run.py --json` | B · 47,000 Ω，最坏电压 2.2472 V，漏接 C_VS1.2 |
| `& $py -I -X utf8 examples/desktop-climate/run.py --json` | C · 17 脚变成 21 脚，反例错接 J2.3、J2.4 |
| `& $py -I -X utf8 examples/history-reuse/run.py --json` | D · 5 件，R1 对应 R32、R2 对应 R31，有歧义的 R31、R99 暂不选，保留 4 件 |

### Codex

在没有 Git 仓库的新目录下使用下列命令。`--skip-git-repo-check` 仅用于独立解压目录。本次测试目录位于工作树中，原命令见上表配置。模型 ID 必须在当前账户可用。

```powershell
cmd.exe /d /c "codex exec --skip-git-repo-check --ephemeral --no-read-memories --no-subagents --web-search disabled --sandbox workspace-write --model gpt-6.3-astra --effort medium --json --output-last-message ..\answer.json - < ..\task.txt > ..\events.jsonl"
```

### Google Antigravity

没有现成的 ACP 客户端时，可使用[逐条核对命令的 Python 示例](antigravity.md)。

通过支持 Agent Client Protocol 的客户端启动下列命令，工作目录设为 `kit`。新建会话后用 `session/set_model` 选择 `gemini-4-neon-medium`，把题面全文作为一次 `session/prompt` 发送。只为本次任务逐条确认上文列出的身份命令和四个案例命令。将 `agent_message_chunk` 文本顺序拼接并按 UTF-8 保存为 `..\answer.json`。保留工具返回和退出状态。

```powershell
agy acp --sandbox --add-dir "$base\skills\eda-hardware-agent"
```

### DeepSeek Flash

[完整的工具调用示例](flash.md)包含实际执行的 Python 代码、所需环境变量、两个模式和复核命令。模型只能选择读取公开 Skill 和执行整组固定工具。

---

本页的 `answer.json` 保留最终回答文本，`checked.json` 来自发行包自带判分器。`calls.json` 按顺序摘录工具活动，成功的案例输出按 JSON 解析后重新排版，省略解释器绝对路径、宿主包装命令、安装目录正文和错误堆栈。`run.json` 列出模型、时间和调用配置。仅在宿主提供时附用量，`unchanged` 仅指相应检查覆盖的解压文件内容。原始客户端日志包含本机路径与会话信息，不随仓库公开。