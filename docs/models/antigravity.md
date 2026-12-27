# 用 Antigravity 复核四例

[返回实测](README.md) · [本次命令和输出](google-02/calls.json) · [模型答卷](google-02/answer.json)

本次用 Antigravity CLI 1.6.1 通过 Agent Client Protocol（ACP）逐条处理终端请求。已有 ACP 客户端可以直接按[实测说明](README.md)启动。下面给出一个可独立运行的参考客户端，将测试时的逐次确认改成在终端输入。它不会修改账号、客户端设置或默认权限。

完成隔离安装，将原始 `task.txt` 与下方的 `gemini.py` 放在 `kit` 的上一级。确认 `agy models` 中有 `gemini-4-neon-medium`，并使用已登录账号。运行会消耗模型额度。在 `kit` 执行以下命令。若已有同名答卷，请换用空目录。

```powershell
& $py -I -X utf8 ..\gemini.py
if ($LASTEXITCODE -ne 0) { throw '请检查本轮执行记录' }
& $py -I -X utf8 examples/verify.py --answer ..\answer.json --report ..\checked-google.json
```

每次出现请求时，核对解释器、参数和目标文件。参考客户端只接受题面指定的五条命令及本次安装的解释器，每条仅允许确认一次。模型若改用其他等价写法，参考客户端也会拒绝。`google-local.jsonl` 可能包含本机目录，仅供本地核对。

```python
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

kit = Path.cwd()
base = kit.parent
model = "gemini-4-neon-medium"
skill = base / "skills/eda-hardware-agent"
task = (base / "task.txt").read_bytes()
if (
    hashlib.sha256(task).hexdigest()
    != "77cc01874ee2ab750ef0ff928c991ddbcbc0d61d4914159b81de64e4ea2a4666"
):
    raise ValueError("请下载未经编辑的原题")
py = Path((skill / "runtime.txt").read_text("utf-8-sig").strip()).resolve(strict=True)
if not py.is_relative_to(base) or py.name.lower() != "python.exe":
    raise ValueError("请使用本次隔离安装的解释器")
cases = ("check-layout", "power-sense", "desktop-climate", "history-reuse")
parts = ["verify.py --identity"] + [f"{x}/run.py --json" for x in cases]
pending = {f"& '{py}' -I -X utf8 examples/{x}" for x in parts}
answer = []
if (base / "answer.json").exists():
    raise FileExistsError("请先保留上轮答卷")
log = (base / "google-local.jsonl").open("x", encoding="utf8")
p = subprocess.Popen(
    [shutil.which("agy"), "acp", "--sandbox", "--add-dir", str(skill)],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
)


def send(**data):
    data["jsonrpc"] = "2.0"
    p.stdin.write((json.dumps(data, ensure_ascii=False) + "\n").encode())
    p.stdin.flush()


def ask(params):
    command = params["toolCall"].get("rawInput", {}).get("CommandLine", "")
    once = [v for v in params["options"] if v["kind"] == "allow_once"]
    print(command)
    if (
        command in pending
        and len(once) == 1
        and input("本次执行该命令？输入 y 同意 ").strip() == "y"
    ):
        pending.remove(command)
        return {"outcome": "selected", "optionId": once[0]["optionId"]}
    return {"outcome": "cancelled"}


def invoke(number, method, **params):
    send(id=number, method=method, params=params)
    for line in p.stdout:
        msg = json.loads(line)
        kind = msg.get("method")
        if kind == "session/request_permission":
            send(id=msg["id"], result={"outcome": ask(msg["params"])})
        elif kind == "session/update":
            event = msg["params"]["update"]
            if event["sessionUpdate"] == "agent_message_chunk":
                answer.append(event["content"]["text"])
            elif event["sessionUpdate"] == "tool_call_update":
                log.write(json.dumps(event, ensure_ascii=False) + "\n")
        elif kind and "id" in msg:
            send(id=msg["id"], error={"code": -32601, "message": "不支持该操作"})
        elif msg.get("id") == number:
            if "error" in msg:
                raise RuntimeError(msg["error"]["code"])
            return msg["result"]
    raise RuntimeError("ACP 已断开")


try:
    invoke(1, "initialize", protocolVersion=1, clientCapabilities={})
    session = invoke(2, "session/new", cwd=str(kit), mcpServers=[])
    sid = session["sessionId"]
    if session["models"]["currentModelId"] != model:
        invoke(3, "session/set_model", sessionId=sid, modelId=model)
    response = invoke(
        4, "session/prompt", sessionId=sid, prompt=[{"type": "text", "text": task.decode("utf8")}]
    )
    with (base / "answer.json").open("xb") as out:
        out.write("".join(answer).encode())
    if pending or response.get("stopReason") != "end_turn":
        raise RuntimeError("请查看未完成的命令和答卷")
finally:
    log.close()
    p.stdin.close()
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.terminate()
```