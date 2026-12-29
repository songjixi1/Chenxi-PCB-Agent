"""面向弱视觉/DeepSeek 类大模型的轻量文本空间视图、结构化摘要与自愈纠错提示。"""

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
    """为失败结果生成直接可执行的中文自愈提示与最小 JSON 模板，避免弱模型陷入重复重试。"""
    msg = str(error_msg or "")
    low = msg.lower()
    if "工程锁已存在" in msg or (
        "/locks/" in low.replace("\\", "/") and ("winerror 183" in low or "errno 17" in low)
    ):
        return dict(
            reason="工程锁已存在，工程正在写入、恢复或已冻结。",
            next_step="请勿删锁或重复写入。先核实原操作是否结束，若已冻结，凭原操作号运行 reconcile 只读对账。",
        )
    if "重名" in msg or "多个" in msg and "历史" in msg:
        return dict(
            reason="本机存在多个同名历史模块库，无法猜测绑定哪一个。",
            next_step="先运行 init --list-libraries 查看完整路径，再用 init --switch-library --source <准确路径> 绑定。",
            example_cmd="init --list-libraries",
        )
    if "缺少目标工程" in msg or "未指定" in msg and "source" in low:
        return dict(
            reason="当前尚未指定或记住目标工程路径。",
            next_step="在命令中加上 --source <工程.eprj3完整路径>，或在输入 JSON 中提供 source 字段。",
            example_json=dict(source=r"C:\路径\工程名\工程名.eprj3"),
        )
    if "json" in low or "decode" in low or "请求须为" in msg:
        return dict(
            reason="输入文件不是合法的 JSON 对象（PowerShell 5.1 的 Out-File/Set-Content 默认编码常导致乱码或引号损坏）。",
            next_step="改用 Python Path('req.json').write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8') 写文件后再传 --input-file。",
        )
    if action == "schematic":
        return dict(
            reason=f"原理图操作参数或前置条件不满足：{msg}",
            next_step="先跑 inspect_only=true 获取 page_name 与器件坐标，再用 mode='rewire' + placements 或 sections 执行。",
            example_json=dict(
                source="<工程.eprj3>",
                page_name="电机驱动",
                mode="rewire",
                placements={"U1": {"x": 1150, "y": 620, "rotation": 0}},
                execute=False,
            ),
        )
    if action == "synthesize":
        return dict(
            reason=f"新增电路蓝图校验或执行未通过：{msg}",
            next_step="确认 blueprint 内包含 name、allowed_host_nets、components（含合法 LCSC supplier_part 与 pins），并先传 execute=false 预检。",
            example_json=dict(
                scan="<inspect返回的scan编号>",
                page_name="主控",
                blueprint=dict(
                    name="电池电压检测",
                    allowed_host_nets=["12v", "VBAT_ADC", "GND"],
                    components=[
                        dict(
                            designator="R901",
                            value="33k",
                            supplier_part="C25890",
                            pins={"1": "12v", "2": "VBAT_ADC"},
                        )
                    ],
                ),
                execute=False,
            ),
        )
    if action == "reuse":
        return dict(
            reason=f"历史模块派生参数不完整：{msg}",
            next_step="若从历史库原生图页派生，请提供 library_board（可先用 index 查到）和 channels（每路含 prefix、origin_x/y、port_map）。",
            example_json=dict(
                scan="<宿主scan>",
                library_board="<历史库中的电路名>",
                channels=[
                    dict(prefix="CH1", origin_x=1000, origin_y=200, port_map={"IN1": "CH1_IN1"})
                ],
            ),
        )
    if action == "eco":
        return dict(
            reason=f"工程改版规划或核验未通过：{msg}",
            next_step="确认传了 scan（或 archive）与 intent，以及 remove_components / value_edits / add_subcircuit 至少一项。",
            example_json=dict(
                source="<工程.eprj3>",
                scan="<宿主scan>",
                intent="删除多余通道并新增模块",
                remove_components=["U3"],
                keep_components=["U1", "U2"],
                execute=False,
            ),
        )
    return dict(
        reason=msg or "命令执行失败",
        next_step="请根据 error 与 references/deepseek_playbook.md 修正参数后重试，不要原样重复同一失败命令。",
    )


def build_llm_guidance(action: str, result: Mapping[str, Any]) -> Row:
    """为成功结果生成 1-2 句关键结论与下一步建议，降低弱模型跨步决策负担。"""
    if result.get("reconcile") or result.get("phase") in ("writing", "post-save"):
        return dict(
            summary="执行结果需核对，停止该目标的新写入，不要按原请求重试。",
            next_steps=[f"保留备份与失败回执，先只读对账。原操作号 {result.get('run')}"],
        )
    if action == "eco" and result.get("status") == "VERIFIED_PENDING_MATERIAL":
        return dict(
            summary="ECO 已落盘并重开核验，物料待确认，尚未完整验收。",
            next_steps=["可继续编辑草稿。按 material_warnings 核对改值件料号，补料后再验收。"],
        )
    if result.get("ok") is False:
        return dict(
            summary=f"{action} 未通过：{result.get('error') or '请查看具体报错'}",
            fix_hint=build_error_fix_hint(action, str(result.get("error") or ""), None),
        )
    if action == "inspect":
        scan = result.get("scan")
        return dict(
            summary=("已读同版缓存。" if result.get("cached") else "已完成工程实读与索引。")
            + (
                f"同一目标未变化时复用 scan={scan}。"
                if scan
                else "缺少原扫描号，不要将查询号用作 scan。"
            ),
            next_steps=[
                '查看图页与空闲脚：inspect --json \'{"expand":["schematic_pages","ic_unused_pins"]}\'',
                "整理原理图：schematic（先 inspect_only=true，再 mode='rewire'）",
                "查历史库：index；补缺失电路：synthesize；PCB优化：explore",
            ],
        )
    if action == "index" and result.get("candidates"):
        return dict(
            summary=f"检索到 {len(result['candidates'])} 个候选。仅参考不能当成可直接替换。",
            next_steps=[
                f"先核对成员、实际脚网与工况，再用 reuse 的 index_run={result.get('run')} 和 candidate_number 选择候选。图页用 channels 指定图纸原点、PCB 锚点和端口映射，独立母版用 instances。"
            ],
        )
    if action == "reuse":
        missing = result.get("missing_material_bindings") or []
        steps: list[str] = []
        if missing:
            steps.append(
                f"有 {len(missing)} 颗无立创料号器件，先在 material_bindings 中补齐 supplier_part 再落图。"
            )
        elif result.get("synthesize_blueprint"):
            layout = result.get("layout_evidence") or {}
            key = result.get("run")
            if result.get("ok"):
                steps.append(
                    f"新电路先 synthesize 传 reuse_run={key} 预检，核实端口再按授权执行。已有对应图板跳过接网。"
                )
                if layout.get("status") == "READY":
                    steps.append(
                        f"PCB 尚未写入。place 传 reuse_run={key} 核对物料、逐脚网络和 {layout['target_count']} 个位姿，先看预览。"
                    )
                else:
                    steps.append(
                        "PCB 未派生完整，请在 channels 中同时给 pcb_anchor_x_mil 与 pcb_anchor_y_mil。"
                    )
            else:
                steps.append("蓝图校验未通过，先查 blueprint.blockers，不可直接写入。")
        return dict(
            summary=f"历史模块派生完成（校验通过={result.get('validated', result.get('ok'))}）。",
            next_steps=steps or ["核对派生引脚映射与电源轨后继续落图或布局。"],
        )
    if action == "schematic":
        mode = result.get("mode") or ("inspect" if result.get("pages") else "organize")
        live = result.get("live_execution")
        if live:
            return dict(
                summary=f"原理图实机执行完成（mode={mode}，等价核验={(result.get('reopened_netlist_equivalence') or result.get('netlist_equivalence') or {}).get('equivalent')}）。",
                next_steps=[
                    "若需继续微调局部坐标，可继续调用 schematic mode='rewire'；否则可进入 PCB explore/draft 阶段。"
                ],
            )
        return dict(
            summary=f"原理图分析/预演完成（mode={mode}，未修改磁盘工程）。",
            next_steps=["确认坐标与等价核验无误后，加 execute=true 与同基线 scan 即可实机落盘。"],
        )
    if action == "explore":
        status = result.get("status")
        if status == "FIXED_CONFLICT_NEEDS_DECISION":
            return dict(
                summary="预留区与固定接口/固定件存在硬冲突，已按规则停下，未擅自移动固定件。",
                next_steps=["将冲突对象与可选调整方案（移区/换面/允许移动该接口）呈现给用户决定。"],
            )
        if advice := result.get("routing_advice"):
            decision = advice["decision"]
            next_step = {
                "DRAFT_CANDIDATE": "用 routing_advice.poses 生成草案，复核旁路、丝印、机械与未试探连接。",
                "REVIEW_TRADEOFF": "有退化代价。先核对 costs 与模块优先级，未解决前保留原布局。",
                "INCONCLUSIVE": "查看缺失端点、规则和试探预算，不以未知结果替代可通证据。",
                "NO_FEASIBLE_PROBE": "查看淘汰原因和搜索范围，不从未试探或硬冲突稿中选取。",
            }.get(decision, "保留原布局，按实际阻挡调整目标或搜索范围。")
            return dict(
                summary=f"成组试算，未布线。{advice['summary']}",
                next_steps=[next_step],
            )
        if result.get("search"):
            return dict(
                summary="已生成几何候选，未完成成组可布线性对比。飞线短不代表可布通。",
                next_steps=["排除 conflicts 非空的候选，用 search.sort=routing 做同端点试探。"],
            )
        return dict(
            summary=status or "已处理探索请求，本次未进行成组候选选优。",
            next_steps=["按本次实际输出核对，需比较候选时指定 search.sort=routing。"],
        )
    if action == "synthesize":
        if result.get("live_execution"):
            return dict(
                summary="缺失电路已实机落图、同步 PCB 并完成独立重开双端核验。",
                next_steps=[
                    "可调用 schematic 整理图页美观度，或调用 explore/draft 安排新增器件 PCB 位置。"
                ],
            )
        return dict(
            summary="缺失电路参数计算与蓝图预检已完成（未改磁盘工程）。",
            next_steps=["核对最坏工况、料号与接网无误后，加 execute=true 实机落图同步 PCB。"],
        )
    if action == "eco":
        if result.get("live_execution"):
            return dict(
                summary="ECO 改版已实机落盘并完成三方端点重开核验。",
                next_steps=["核对被删/保留/新增器件结果并向用户交付。"],
            )
        return dict(
            summary="ECO 影响清单与原生脚本已生成（未改磁盘工程）。",
            next_steps=[
                "核对共享器件与保留通道保护无误后，加 execute=true 执行实机改版与三方核验。"
            ],
        )
    return dict(summary=f"{action} 已完成。")
