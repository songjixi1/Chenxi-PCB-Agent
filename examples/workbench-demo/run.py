"""用温湿度板的脱敏归档回放一次草稿协作。"""

import argparse
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from eda_agent.workbench import store  # noqa: E402
from eda_agent.workbench.server import create_server  # noqa: E402

Row = dict[str, Any]
SAMPLE = ROOT / "examples/desktop-climate/before.epro2"


def seed(home: Path) -> str:
    source = shutil.copyfile(SAMPLE, home / SAMPLE.name)
    scope = store.start(home, source)
    with store.transaction(home) as con:
        project = store.resolve(con, dict(scope=scope))
        part = next(c for c in project["views"][0]["components"] if c["ref"] == "R2")
        revision, _ = store.latest(con, scope)
        request = dict(
            scope=scope,
            base_revision=revision,
            actor="AI 样例回放",
            propose=True,
            text="将 R2 向左移 80 mil，观察与 U1 的相对位置。仅演示对比操作。",
            changes=[dict(id=part["id"], x=part["x"] - 80)],
        )
        store.edit(con, project, request)
        if not store.pending(con, scope):
            raise RuntimeError("候选未建立")
    return scope


def smoke_test(url: str, home: Path, scope: str) -> None:
    with httpx.Client(base_url=url, trust_env=False) as client:
        client.get("/").raise_for_status()
        state: Row = client.get("/api/state").raise_for_status().json()
        if state["scope"] != scope or Path(state["source"]).parent != home:
            raise RuntimeError("未使用隔离样例")
        proposal = state["proposal"]
        change = proposal["changes"][0]
        uid = change["id"]
        original = store.components(state)[uid]
        if original["ref"] != "R2" or change["x"] != original["x"] - 80:
            raise RuntimeError("预览与原稿不符")

        def edit(current: Row, **action: Any) -> Row:
            response = client.post(
                "/api/edit",
                headers={"Origin": url, "X-Workbench": "edit"},
                json=dict(scope=scope, base_revision=current["revision"], **action),
            )
            result: Row = response.raise_for_status().json()
            if not result["ok"]:
                raise RuntimeError(result)
            return result

        accepted = edit(state, accept=proposal["id"])
        if accepted["proposal"] or store.components(accepted)[uid]["x"] != change["x"]:
            raise RuntimeError("接受候选失败")
        restored = edit(accepted, restore=state["revision"])
        if store.components(restored)[uid]["x"] != original["x"]:
            raise RuntimeError("撤销失败")
        selected = edit(restored, selection=dict(view="pcb", ids=[uid]))
        note = "请核对 R2 的间距"
        annotated = edit(selected, note=note)
        last = annotated["notes"][-1]
        if last["ids"] != [uid] or last["text"] != note:
            raise RuntimeError("选区或批注不符")
        if (home / SAMPLE.name).read_bytes() != SAMPLE.read_bytes():
            raise RuntimeError("样例副本发生变化")
        print("工作台接口验证通过：候选预览数据、接受、撤销、选择和批注。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--no-serve", action="store_true", help="仅初始化，不监听端口")
    modes.add_argument("--smoke-test", action="store_true", help="短暂启动并自测本机接口")
    args = parser.parse_args()
    print("离线样例演示回放，仅操作临时草稿，不连接真实工程", flush=True)
    with TemporaryDirectory(prefix="chenxi-demo-") as folder:
        home = Path(folder).resolve()
        scope = seed(home)
        if args.no_serve:
            print("临时草稿与 R2 候选已建立。")
            return
        with create_server(home, scope) as server:
            url = f"http://127.0.0.1:{server.server_port}"
            if args.smoke_test:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    smoke_test(url, home, scope)
                finally:
                    server.shutdown()
                    thread.join()
                return
            print(f"{url}/  先点“预览调整”，按 Ctrl+C 退出并清理草稿。", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
