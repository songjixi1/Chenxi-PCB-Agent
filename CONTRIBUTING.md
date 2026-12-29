# 从源码构建和反馈

[回到首页](README.md) · [试用包操作](docs/quickstart.md) · [授权范围](NOTICE.md)

## 在 Windows 上验证

使用 64 位 Python 3.11 或 3.12。在仓库根目录打开 PowerShell，使用独立环境，首次安装依赖时需要联网。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe scripts\check.py
.\.venv\Scripts\eda-local.exe --help
```

检查脚本依次验证依赖、代码规范、格式、类型和文件级测试，失败时返回非零退出码。文件级测试无需启动嘉立创。只做文档修改时，请先核对链接、版本和操作路径。

## 构建含四个案例的试用目录

```powershell
.\.venv\Scripts\python.exe scripts\build_local_skill.py --with-examples .work\trial-0417
Set-Location .work\trial-0417
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\try_examples.ps1
```

请选择尚不存在的输出目录。构建结果包括 Python wheel、Skill、安装脚本、授权说明和四例。官方 ZIP 额外提供录制时制作的 `先看效果.html`，源码构建不需要该文件。正式安装和示例检查的区别见[快速上手](docs/quickstart.md)。

## 提交问题或修改

1. 先在 [Issues](https://github.com/songjixi1/Chenxi-PCB-Agent/issues) 搜索相同问题。写明星罗引、EDA、Windows、Python 及 Agent 版本，并用最小输入说明复现步骤、预期和实际结果。
2. 标明问题发生在离线示例、本机草稿、写入阶段还是保存后的重新打开阶段。保存状态不明时先停止写入，保留现场并只读核对。
3. 请勿上传未授权的工程、客户料表、聊天指令、接续链接、密钥、账号信息、完整本机路径或个人数据库。截图和日志请先脱敏。
4. 每个 PR 聚焦一个问题，说明影响范围、修改方法和实际跑过的检查。涉及电路变更时区分模拟结果、只读核对和真实写入。
5. 提交前确认有权按项目许可证贡献相应代码。引入第三方内容时，附来源和兼容的授权说明。