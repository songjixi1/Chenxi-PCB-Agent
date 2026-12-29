"""文本空间视图和面向当前操作的证据摘要、缺项提示。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

Row = dict[str, Any]


def _num(val: object, default: float = 0.0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    try:
        return float(str(val))
    except (TypeError, ValueError):
        return default


def _place_label(
    grid: list[list[str]], col: int, row: int, label: str, *, force: bool = False
) -> None:
    h = len(grid)
    w = len(grid[0]) if h else 0
    if not (0 <= row < h and 0 <= col < w):
        return
    tag = label[:6]
    start = max(0, min(w - len(tag), col - len(tag) // 2))
    if not force:
        if any(grid[row][start + k] not in (" ", ".", "#") for k in range(len(tag))):
            if grid[row][col] in (" ", "#"):
                grid[row][col] = "."
            return
    for k, ch in enumerate(tag):
        grid[row][start + k] = ch


def render_pcb_ascii_map(
    board_bbox: tuple[float, float, float, float],
    items: Sequence[Mapping[str, Any]],
    *,
    reserved_zones: Sequence[Mapping[str, Any]] | None = None,
    highlights: Iterable[str] = (),
    width: int = 48,
    height: int = 16,
) -> str:
    """将 PCB 板框、器件位姿与预留区渲染为紧凑文本空间图（供无视觉模型直观判断方位与空区）。"""
    x0, y0, x1, y1 = board_bbox
    dx = max(1.0, x1 - x0)
    dy = max(1.0, y1 - y0)
    hi = {str(h) for h in highlights}
    grid = [[" " for _ in range(width)] for _ in range(height)]

    def to_cell(x: float, y: float) -> tuple[int, int]:
        c = int(round((x - x0) / dx * (width - 1)))
        r = int(round((y1 - y) / dy * (height - 1)))
        return max(0, min(width - 1, c)), max(0, min(height - 1, r))

    # 1) 绘制预留区
    for zone in reserved_zones or ():
        zx0 = _num(zone.get("min_x", zone.get("x_min", x0)), x0)
        zy0 = _num(zone.get("min_y", zone.get("y_min", y0)), y0)
        zx1 = _num(zone.get("max_x", zone.get("x_max", zx0)), zx0)
        zy1 = _num(zone.get("max_y", zone.get("y_max", zy0)), zy0)
        c0, r1 = to_cell(zx0, zy0)
        c1, r0 = to_cell(zx1, zy1)
        for rr in range(min(r0, r1), max(r0, r1) + 1):
            for cc in range(min(c0, c1), max(c0, c1) + 1):
                grid[rr][cc] = "#"
        zname = str(zone.get("id") or zone.get("name") or "Z")
        _place_label(grid, (c0 + c1) // 2, (r0 + r1) // 2, f"[{zname[:4]}]", force=True)

    # 2) 按优先级标注器件：高亮目标件 > 芯片/接插件 > 其他件打点
    prioritized: list[tuple[int, str, float, float]] = []
    for it in items:
        des = str(it.get("designator") or it.get("ref") or "").strip()
        if not des:
            continue
        x = _num(it.get("x", it.get("x_mil")))
        y = _num(it.get("y", it.get("y_mil")))
        if des in hi:
            prio = 0
        elif des[:1].upper() in ("U", "J", "P", "H") or des.upper().startswith(
            ("CN", "CON", "KEY", "SW")
        ):
            prio = 1
        elif any(ch > "\u4e00" for ch in des):
            prio = 1
        else:
            prio = 2
        prioritized.append((prio, des, x, y))

    for prio, des, x, y in sorted(prioritized, key=lambda t: (t[0], t[1])):
        c, r = to_cell(x, y)
        if prio == 0:
            _place_label(grid, c, r, f"*{des}", force=True)
        elif prio == 1:
            _place_label(grid, c, r, des, force=False)
        elif grid[r][c] == " ":
            grid[r][c] = "."

    w_mm = round(dx * 0.0254, 1)
    h_mm = round(dy * 0.0254, 1)
    border = "+" + "-" * width + "+"
    lines = [
        f"PCB空间图 X:[{round(x0)}..{round(x1)}]mil({w_mm}mm) Y:[{round(y0)}..{round(y1)}]mil({h_mm}mm) 共{len(prioritized)}件",
        border,
    ]
    lines.extend("|" + "".join(row) + "|" for row in grid)
    lines.append(border)
    lines.append("图例: *目标件  U/J/汉字=芯片或接口  .=阻容小件  #=预留区  (上=+Y, 右=+X)")
    return "\n".join(lines)


def render_schematic_ascii_map(
    page_name: str,
    components: Sequence[Mapping[str, Any]],
    *,
    suggested_anchor: Mapping[str, Any] | None = None,
    overlap_designators: Iterable[str] = (),
    width: int = 48,
    height: int = 14,
) -> str:
    """将单页原理图器件分布与推荐空白落点渲染为紧凑文本空间图。"""
    pts: list[tuple[str, float, float]] = []
    for c in components:
        des = str(c.get("designator") or "").strip()
        if not des:
            continue
        pts.append((des, _num(c.get("x")), _num(c.get("y"))))
    if not pts:
        return f"原理图页[{page_name}]：空页（无器件）"
    xs = [p[1] for p in pts]
    ys = [p[2] for p in pts]
    if (
        suggested_anchor
        and suggested_anchor.get("x") is not None
        and suggested_anchor.get("y") is not None
    ):
        xs.append(_num(suggested_anchor["x"]))
        ys.append(_num(suggested_anchor["y"]))
    x0, x1 = min(xs) - 20.0, max(xs) + 20.0
    y0, y1 = min(ys) - 20.0, max(ys) + 20.0
    dx, dy = max(1.0, x1 - x0), max(1.0, y1 - y0)
    ov = {str(d) for d in overlap_designators}
    grid = [[" " for _ in range(width)] for _ in range(height)]

    def to_cell(x: float, y: float) -> tuple[int, int]:
        cc = int(round((x - x0) / dx * (width - 1)))
        rr = int(round((y1 - y) / dy * (height - 1)))
        return max(0, min(width - 1, cc)), max(0, min(height - 1, rr))

    for des, x, y in sorted(
        pts,
        key=lambda t: (0 if t[0] in ov else 1 if t[0][:1].upper() in ("U", "J", "P") else 2, t[0]),
    ):
        cc, rr = to_cell(x, y)
        if des in ov:
            _place_label(grid, cc, rr, f"!{des}", force=True)
        elif (
            des[:1].upper() in ("U", "J", "P") or any(ch > "\u4e00" for ch in des) or len(pts) <= 20
        ):
            _place_label(grid, cc, rr, des, force=False)
        elif grid[rr][cc] == " ":
            grid[rr][cc] = "."

    if (
        suggested_anchor
        and suggested_anchor.get("x") is not None
        and suggested_anchor.get("y") is not None
    ):
        ac, ar = to_cell(_num(suggested_anchor["x"]), _num(suggested_anchor["y"]))
        _place_label(grid, ac, ar, "@OPEN", force=True)

    border = "+" + "-" * width + "+"
    lines = [
        f"原理图[{page_name}] X:[{round(x0)}..{round(x1)}] Y:[{round(y0)}..{round(y1)}](10mil) 共{len(pts)}件",
        border,
    ]
    lines.extend("|" + "".join(row) + "|" for row in grid)
    lines.append(border)
    lines.append("图例: !重叠件  @OPEN=推荐空白落点  .=阻容小件  (单位:10mil, 上=+Y, 右=+X)")
    return "\n".join(lines)


def build_schematic_page_maps(
    source: Path | bytes,
    *,
    page_name: str | None = None,
    max_pages: int = 4,
) -> list[Row]:
    """从 .epro2 或 .eprj3 提取原理图每页紧凑文本空间图与器件位姿清单，供弱视觉模型规划重排。"""
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    snap = _load_snapshot(source)
    out: list[Row] = []
    for sheet in snap.sheets:
        meta = next((r.data for r in sheet.document.records if r.kind == "META"), {})
        title = str(meta.get("title") or sheet.document.uuid)
        if page_name and page_name not in (title, sheet.document.uuid):
            continue
        comps: list[Row] = []
        for inst in sheet.instances:
            if not inst.designator:
                continue
            d = inst.source.data
            comps.append(
                dict(
                    designator=inst.designator,
                    x=round(_num(d.get("x")), 2),
                    y=round(_num(d.get("y")), 2),
                    rotation=int(round(_num(d.get("rotation")))) % 360,
                    locked=bool(d.get("locked", False)),
                )
            )
        xs = [float(c["x"]) for c in comps] or [0.0]
        ys = [float(c["y"]) for c in comps] or [0.0]
        anchor = dict(x=round(max(xs) + 120.0, 1), y=round((min(ys) + max(ys)) / 2.0, 1))
        out.append(
            dict(
                page_uuid=sheet.document.uuid,
                page_name=title,
                component_count=len(comps),
                suggested_open_anchor=anchor,
                ascii_map=render_schematic_ascii_map(title, comps, suggested_anchor=anchor),
                components=comps[:60],
            )
        )
        if len(out) >= max_pages:
            break
    return out


def build_error_fix_hint(action: str, error_msg: str, data: Mapping[str, Any] | None = None) -> Row:
    """只解释当前失败。原文留在 error，不复制路径、请求、器件或料号到建议中。"""
    msg = str(error_msg or "")
    low = msg.lower()
    if "工程锁" in msg or (
        "/locks/" in low.replace("\\", "/") and ("winerror 183" in low or "errno 17" in low)
    ):
        return dict(
            reason="工程锁已存在，写入或恢复可能尚未结束。",
            next_step="勿删锁或重发。若已冻结，凭原操作号运行 reconcile 只读对账。",
        )
    if "回执已存在" in msg or "输出文件" in msg:
        return dict(reason="回执路径不可用。", next_step="为 --output-file 指定新的可写文件名。")
    if "历史" in msg and ("重名" in msg or "多个" in msg):
        return dict(
            reason="历史库有多个匹配。",
            next_step="用 init --list-libraries 核对路径，明确要求换库才切换。",
            example_cmd="init --list-libraries",
        )
    if "尚未绑定" in msg or "绑定库" in msg:
        return dict(
            reason="历史来源待核实。",
            next_step="仅查指定历史板可给 index 传 --source。需要绑定库时再核对原库路径。",
        )
    if "当前工程不符" in msg or "工程身份" in msg or "目标不符" in msg:
        return dict(
            reason="工程身份不一致。",
            next_step="核对原工程与请求基线。仅明确要求改换目标才用 inspect --switch-project。",
        )
    if (
        "首次使用请用 inspect" in msg
        or "缺少目标工程" in msg
        or ("未指定" in msg and "source" in low)
    ):
        return dict(
            reason="缺少目标工程。",
            next_step="用 --source 明确指定目标路径。仅查看其他工程可用 review。",
        )
    if any(
        s in low
        for s in (
            "json 对象",
            "解析为合法 json",
            "解码",
            "decode",
            "expecting value",
            "expecting property name",
            "extra data",
        )
    ):
        return dict(
            reason="输入文件编码或 JSON 结构需核实。",
            next_step="核对 --input-file 的 UTF-8 编码，顶层应是一个 JSON 对象。",
        )
    if action == "schematic" and ("页" in msg or "page" in low):
        return dict(
            reason="目标图页待核实。",
            next_step="核对原图页名称。可用 --inspect-only 读取图页和坐标。",
            example_json=dict(archive="<工程.epro2>", inspect_only=True),
        )
    if action == "eco" and ("改网" in msg or "图板冲突" in msg):
        return dict(
            reason="预检发现计划外网表差异。",
            next_step="核对 preflight.unplanned_pin_diffs 的位号、脚号和两端网名，保留非目标连接。",
        )
    if action == "eco" and ("保护" in msg or "保留" in msg):
        return dict(
            reason="改版范围与保留项冲突。",
            next_step="按 blockers 对照 remove_components 与受保护对象，勿扩大删除范围。",
        )
    if action == "eco" and ("archive" in low or "scan" in low):
        return dict(
            reason="改版基线待核实。", next_step="指定同版 archive 或 scan，仅传本次授权的变更。"
        )
    if action == "place" and "poses" in low:
        return dict(
            reason="布局输入不完整。", next_step="核对 poses 中的位号、坐标（mil）、角度和板面。"
        )
    if action == "synthesize" and ("蓝图" in msg or "blueprint" in low):
        return dict(
            reason="蓝图待核实。", next_step="核对 blueprint 各器件脚号、目的网及允许连接的宿主网。"
        )
    if action == "reuse" and ("channels" in msg or "图页" in msg):
        return dict(
            reason="图页派生输入待核实。", next_step="核对 channels 的原点、前缀和 port_map。"
        )
    if "未连接" in msg or "桥接" in msg:
        return dict(
            reason="客户端连接或版本待核实。", next_step="用 lceda-pro doctor 核对连接和桥接版本。"
        )
    if data and data.get("blockers"):
        return dict(reason="存在阻塞项。", next_step="核对 blockers 的首项和对应目标。")
    return dict(
        reason="操作未通过。", next_step=f"按 error 定位失败项。参数用 {action} --help 核对。"
    )


def _record_number(value: object) -> str:
    """建议中只带操作号，不回显路径和自由文本。"""
    if (
        isinstance(value, str)
        and len(value) <= 64
        and value.isascii()
        and value.replace("-", "").isalnum()
    ):
        return value
    return ""


def build_llm_guidance(action: str, result: Mapping[str, Any]) -> Row:
    """短提示仅引用已返回的证据。普通成功不安排后续流程。"""
    live = result.get("live_execution") or {}
    proof = result.get("reopened_verification") or {}
    status = result.get("status") or live.get("status")
    if (
        result.get("reconcile")
        or result.get("frozen")
        or result.get("phase") in ("writing", "post-save")
        or status in ("RECONCILE_REQUIRED", "PENDING_VERIFICATION", "TIMEOUT_UNKNOWN")
        or live.get("status") in ("RECONCILE_REQUIRED", "PENDING_VERIFICATION", "TIMEOUT_UNKNOWN")
    ):
        number = _record_number(result.get("run"))
        return dict(
            summary="写入状态未明。停止该目标的新写入，勿重发或自动恢复。",
            next_steps=[
                f"保留备份和回执，凭原操作号 {number} 只读对账。"
                if number
                else "保留备份和回执，只读核对磁盘差异。"
            ],
        )
    if action == "reuse" and (missing := result.get("missing_material_bindings")):
        return dict(
            summary=f"{len(missing)} 项缺少物料绑定。",
            next_steps=[
                "按 missing_material_bindings 的来源位号和引脚用途查原生库，核实型号、C 号、封装及工况，填 material_bindings 并在 note 留下选用理由，仅用于本次派生。"
            ],
        )
    if status == "FIXED_CONFLICT_NEEDS_DECISION":
        return dict(
            summary="预留区与固定对象冲突。",
            next_steps=["保持固定项不动，列出冲突位置和可选调整范围。"],
        )
    if (
        result.get("ok") is False
        or result.get("validated") is False
        or result.get("blockers")
        or (result.get("passed") is False and status != "VERIFIED_PENDING_MATERIAL")
    ):
        blockers = result.get("blockers") or []
        reason = result.get("error") or (blockers[0] if blockers else "")
        hint = build_error_fix_hint(action, str(reason), result)
        field = "blockers" if blockers else ("error" if reason else "核验明细")
        return dict(summary=f"{action} 未通过，见 {field}。", fix_hint=hint)
    if action == "eco" and status == "VERIFIED_PENDING_MATERIAL":
        return dict(
            summary="改值已重开核实，物料待确认，尚未完整验收。",
            next_steps=[
                "对照 reopened_verification.value_edits 与 material_warnings 核实旧料号。仅获换料授权才替换 Device。"
            ],
        )
    if action in ("index", "note", "manual", "reuse") and status in (
        "UNAVAILABLE",
        "NO_MATCH",
        "SEARCH_NEEDED",
    ):
        steps = {
            "UNAVAILABLE": "核对 error 中的来源状态，不要自动新建或改绑库。",
            "NO_MATCH": "核对候选条件。没有合适历史方案可独立设计。",
            "SEARCH_NEEDED": "按准确型号、后缀和封装查原厂资料，核实原页和适用条件。",
        }
        return dict(summary=f"{action} 返回 {status}。", next_steps=[steps[status]])
    if action == "inspect":
        scan = _record_number(result.get("scan"))
        origin = "同版缓存" if result.get("cached") else "工程实读"
        if result.get("target_selected") is False:
            step = "本次查看未切换修改目标。"
        else:
            step = (
                "仅同一工程和同一磁盘版本可复用 scan。" if scan else "缺少扫描号，不用查询号代替。"
            )
        return dict(summary=f"{origin}。" + (f"scan={scan}" if scan else ""), next_steps=[step])
    if action == "index" and result.get("candidates"):
        return dict(summary=f"检索到 {len(result['candidates'])} 个候选，适用性待核实。")
    if action == "reuse":
        if result.get("card_error"):
            return dict(
                summary="已派生，保存卡片失败。", next_steps=["仅核对 card_error，勿重复派生。"]
            )
        if result.get("applied_materials"):
            return dict(
                summary="本次派生已选料，未写入图板。",
                next_steps=[
                    "核对 applied_materials 和端口。按委托用 reuse_run 落图，重开后对照实际位号、Device 与 BOM。"
                ],
            )
        return dict(summary="已生成派生结果，未写入图板。")
    if action == "explore":
        if advice := result.get("routing_advice"):
            advice_step = {
                "REVIEW_TRADEOFF": "核对 costs 里的退化项和设计约束。",
                "INCONCLUSIVE": "核实缺失端点、规则和试探预算。",
                "NO_FEASIBLE_PROBE": "核对淘汰原因与搜索范围。",
            }.get(advice.get("decision"))
            return dict(
                summary="已完成成组试算，未布线。", next_steps=[advice_step] if advice_step else []
            )
        if result.get("search"):
            return dict(summary="已生成几何候选，未完成成组可布线性对比。")
    if action in ("place", "schematic", "synthesize", "eco"):
        if live:
            if (
                status != "VERIFIED"
                or live.get("ok") is not True
                or live.get("business_verified") is not True
                or proof.get("passed") is False
            ):
                return dict(
                    summary="重开验收证据不完整，不判通过。",
                    next_steps=["只读核对 live_execution 与重开证据，勿自动重发。"],
                )
            drc = live.get("drc") or result.get("drc") or {}
            if drc.get("classification") == "NOT_REQUESTED":
                return dict(summary="已核实原理图重开结果，本次未请求 PCB DRC。")
            if drc.get("passed") is False:
                return dict(summary="已完成重开业务核验，原生 DRC 未通过。")
            return dict(summary="已完成重开业务核验。")
        if action == "eco" and result.get("verdict"):
            return dict(summary="归档比对已返回，见 verdict 与 passed。")
        return dict(summary="本次未执行工程写入。")
    return dict(summary=f"{action} 已返回。")
