# 在浏览器里试一次布局调整

**离线样例演示回放，仅操作临时草稿，不连接真实工程**。脚本复制[温湿度板脱敏归档](../desktop-climate/before.epro2)，预置一条 AI 候选。无需模型密钥或嘉立创客户端，批注不会发送给模型。

如果你使用 Windows 试用包，先运行四例。四例运行成功后，在解压目录运行下方命令，使用刚才建立的临时 Python 环境。

~~~powershell
& .\.trial\Scripts\python.exe -I -X utf8 .\examples\workbench-demo\run.py
~~~

从源码试用时，在源码仓库根目录使用 Python 3.11 或 3.12。首次在虚拟环境中运行 `python -m pip install -e .` 安装依赖，可能需要联网。准备好后只需运行一条命令。

```powershell
python examples/workbench-demo/run.py
```

1. 保持终端打开，用浏览器访问打印的 `http://127.0.0.1:端口/`。在“调整建议”点“预览调整”，对比 R2 向左移动 80 mil 前后的位置。
2. 点“接受为草稿”，再点工具栏的“撤销”，确认 R2 回到原位。
3. 在 PCB 上点选 R2，点“批注”或按 N，填写“请核对 R2 的间距”并提交。

先处理候选再批注。修改草稿会使旧候选失效，重启演示即可重新生成。按 Ctrl+C 正常退出会清理临时目录。演示不写入个人工作台或原归档，位置变化仅供体验，不代表通过设计检查、客户端重开或上电验证。

## 快速检查

- `python examples/workbench-demo/run.py --no-serve` 只建立临时草稿和候选，不监听端口。
- `python examples/workbench-demo/run.py --smoke-test` 短暂启动回环服务，检查首页、候选预览数据、接受、撤销、选择和批注，成功返回 0。此检查不执行浏览器渲染或点击。
