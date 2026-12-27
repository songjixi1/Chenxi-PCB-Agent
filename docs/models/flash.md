# 用 DeepSeek Flash 调用公开案例

[回到三家模型记录](README.md) · [DeepSeek 工具调用文档](https://api-docs.deepseek.com/zh-cn/guides/tool_calls)

本次使用官方 `/chat/completions` 和 `deepseek-flash`。模型先选择读取公开版 Skill，再选择批量执行五条固定命令。解释器路径只留在本机。模型根据原始工具输出自行作答，判分在模型调用结束后进行。

1. 按[复现说明](README.md)完成隔离安装，当前目录为 `kit`。将原始 UTF-8 题面保存在 `..\task.txt`。使用原始文件下载以保留换行。不要把其他答卷放在测试目录。
2. 将下方 Python 代码保存为 `..\flash.py`。使用自己的官方接口凭据，在本次进程中提供 `DEEPSEEK_API_KEY`。不要提交凭据。每轮最多三次模型请求，按官方接口计费。脚本会把题面、公开版 Skill 及本次工具输出发给 DeepSeek，仅在未改动的试用包上使用。
3. 使用下列命令。输出目录必须为新路径。脚本保留题面、接口返回的模型名与用量、工具结果和最终答卷，判分器另写报告。

```powershell
& $py -I -X utf8 ..\flash.py ..\task.txt ..\flash-out
if ($LASTEXITCODE -ne 0) { throw '本次调用未完成' }
& $py -I -X utf8 examples/verify.py --answer ..\flash-out\answer.txt --report ..\flash-out\checked.json
```

下列代码对应[开启推理的一轮](flash-02/run.json)。要复现[第一轮设置](flash-01/run.json)，将两处 `"enabled"` 改为 `"disabled"`，并将 `max_tokens=4096` 改为 `max_tokens=1300`。为两轮指定不同的输出目录。接口别名与模型回答均可能变化。

```python
# 从 kit 目录运行。只允许两个固定工具，绝不执行来自模型的命令文本。
import datetime, hashlib, http.client, json, os, re, subprocess, sys
from pathlib import Path


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def checked(path, expected):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("题面或 Skill 发生变化")
    return data.decode("utf-8-sig")


def dump(name, value):
    (out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf8")


kit = Path.cwd()
out = Path(sys.argv[2]).resolve()
out.mkdir(parents=True, exist_ok=False)
task = checked(
    Path(sys.argv[1]), "77cc01874ee2ab750ef0ff928c991ddbcbc0d61d4914159b81de64e4ea2a4666"
)
(out / "task.txt").write_bytes(task.encode("utf8"))
skill = kit.parent / "skills/eda-hardware-agent"
key = os.environ.pop("DEEPSEEK_API_KEY")
model = "deepseek-flash"
meta = dict(
    start=now(),
    host="DeepSeek Chat Completions + Windows PowerShell",
    model=model,
    python=sys.version.split()[0],
    thinking="enabled",
    cmd="python -I -X utf8 ../flash.py ../task.txt ../flash-out",
    responses=[],
)
messages = [{"role": "user", "content": task}]
names = {
    "read_skill": "先读取安装目录的 SKILL.md 和 runtime.txt，解释器绝对路径以代号返回。",
    "run_public_examples": "使用该解释器，通过 PowerShell 依次运行版本命令和题面 A、B、C、D 的四条命令，逐条返回 JSON 和退出码。",
}
tools = [
    {
        "type": "function",
        "function": {
            "name": n,
            "description": d,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }
    for n, d in names.items()
]
commands = ["verify.py --identity"] + [
    f"{x}/run.py --json"
    for x in ["check-layout", "power-sense", "desktop-climate", "history-reuse"]
]
trace = []
used = []
for turn in range(3):
    data = dict(
        model=model,
        messages=messages,
        thinking={"type": "enabled"},
        tools=tools,
        max_tokens=4096,
        temperature=0,
    )
    client = http.client.HTTPSConnection("api.deepseek.com", timeout=75)
    client.request(
        "POST",
        "/chat/completions",
        json.dumps(data).encode(),
        {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    response = client.getresponse()
    if response.status != 200:
        raise RuntimeError(response.status)
    result = json.loads(response.read())
    client.close()
    meta["responses"].append(dict(model=result["model"], usage=result.get("usage")))
    dump("run.json", meta)
    reply = result["choices"][0]["message"]
    messages.append(reply)
    if not reply.get("tool_calls"):
        (out / "answer.txt").write_bytes(reply["content"].encode("utf8"))
        meta.update(end=now(), tools=used, complete=(used == list(names)))
        dump("run.json", meta)
        break
    if turn == 2:
        raise RuntimeError("达到本轮调用上限")
    for call in reply["tool_calls"]:
        name = call["function"]["name"]
        if name not in names or name in used or json.loads(call["function"]["arguments"]) != {}:
            raise ValueError("拒绝额外操作")
        if name == "read_skill":
            text = checked(
                skill / "SKILL.md",
                "738bc82fc850cf4585f6c974804313c2d1be7148aa07036ef68afc446608a626",
            )
            py = Path((skill / "runtime.txt").read_text("utf-8-sig").strip()).resolve(strict=True)
            if not py.is_relative_to(kit.parent) or py.name.lower() != "python.exe":
                raise ValueError("请使用本次隔离安装的解释器")
            payload = {"SKILL.md": text, "runtime.txt": "<runtime-python>"}
            trace.append({"read": list(payload), "runtime": "<runtime-python>"})
        else:
            if used != ["read_skill"]:
                raise ValueError("尚未读取 Skill")
            payload = []
            for part in commands:
                args = "-I -X utf8 examples/" + part
                code = (
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; & $env:LOCAL_PY "
                    + args
                    + "; exit $LASTEXITCODE"
                )
                p = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", code],
                    env=dict(os.environ, LOCAL_PY=str(py)),
                    capture_output=True,
                    timeout=45,
                )
                if p.returncode:
                    raise RuntimeError((args, p.returncode))
                value = json.loads(p.stdout.decode("utf-8-sig"))
                if re.search(r"(?i)[a-z]:[\\/]|sk-|https?://|@|file://", str(value)):
                    raise ValueError("工具输出包含非预期字段")
                payload.append(
                    dict(command="<runtime-python> " + args, exit_code=p.returncode, output=value)
                )
            trace.extend(payload)
        used.append(name)
        dump("calls.json", trace)
        messages.append(
            dict(
                role="tool",
                tool_call_id=call["id"],
                content=json.dumps(payload, ensure_ascii=False),
            )
        )
```
