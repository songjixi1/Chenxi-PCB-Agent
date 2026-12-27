"""外部 Python 进程中只运行 Trouting 的几何与寻路内核，不加载 EDA 或 KiCad。"""

from __future__ import annotations

import json
import math
import sys
from collections import Counter
from importlib import import_module
from pathlib import Path
from typing import Any


def main() -> None:
    # 仅加入调用端已按固定版本校验、复制到临时目录的内核。
    sys.path.insert(0, str(Path.cwd()))
    board_api = import_module("trouting.board")
    router_api = import_module("trouting.router")
    payload = json.loads(Path("request.json").read_text("utf-8"))
    budget = payload["budget"]
    opt = router_api.Options()
    opt.res = budget["grid_mil"] * 0.0254
    opt.neck_cost = 0
    opt.fanout_neck = False
    opt.max_rounds = budget["rounds"]
    opt.max_secs = budget["seconds"]
    opt.patience = budget["patience"]
    board = board_api.Board(payload["board"], res=opt.res)
    router = router_api.Router(board, opt)
    heat: Counter[tuple[str, int, int, str]] = Counter()

    def progress(message: str) -> None:
        if message.startswith("round") and router.fights:
            for net in router.fights[-1]:
                for cell in router.conflicts(net):
                    layer, x, y = board.node_xy(int(cell))
                    heat[
                        board.layers[layer],
                        math.floor(board.cx(x) / 5),
                        math.floor(board.cy(y) / 5),
                        board.net_names[net],
                    ] += 1
        print(message, flush=True)

    opt.log = progress
    router.run()
    paths = router.result()
    summary: dict[str, Any] = {
        "timeout": bool(router.out_of_time),
        "stalled": bool(router.stalled),
        "history": router.history,
        "hot": [
            [layer, x * 5 + 2.5, y * 5 + 2.5, net, hits]
            for (layer, x, y, net), hits in heat.most_common(128)
        ],
    }
    result = {"schema": payload["schema"], "id": payload["id"], "paths": paths, "meta": summary}
    Path("result.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False, default=float), "utf-8"
    )


if __name__ == "__main__":
    main()
