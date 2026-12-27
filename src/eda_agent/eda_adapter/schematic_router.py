"""原理图模块内真实正交避障连线与网络分类规划器。

借鉴与整合：
- easyboard (Apache-2.0) `design/sch_draw.py`：S1–S5 专业画法原则（电源/地用朝外 NetFlag
  且不叠加冗余文字；模块内短信号网走真实正交导线；跨页/高扇出信号用清晰短线+网络标签；
  同侧相邻电源/地脚阶梯避让）。
- easyeda-agent (MIT) `lint.py`：避免 flag-every-pin（标识密度过高）和短信号网分散标签。

坐标约定：嘉立创原理图逻辑单位（约 10 mil），Y 轴向上（与 `SCH_SourcePin.getGeometry` 一致）。
"""

from __future__ import annotations

import heapq
import math
import re
from collections import defaultdict
from typing import Any

Row = dict[str, Any]
Point = tuple[float, float]
Box = tuple[float, float, float, float]

_GROUND_RE = re.compile(r"^(A|D|P)?GND\w*$|^VSS\w*$", re.I)
_POWER_RE = re.compile(
    r"^(\+?\d+V\d*|\d+V\d+|V(CC|DD|BAT|BUS|IN|SYS|M|CORE|REF)\w*|AVCC|DVCC|3V3|5V0?|12V|24V)$",
    re.I,
)

SIDE_VEC: dict[str, tuple[float, float]] = {
    "left": (-1.0, 0.0),
    "right": (1.0, 0.0),
    "top": (0.0, 1.0),
    "bottom": (0.0, -1.0),
}


def is_ground_net(net: str) -> bool:
    return bool(_GROUND_RE.match(str(net or "").strip()))


def is_power_net(net: str) -> bool:
    s = str(net or "").strip()
    # 测量、使能、指示信号常沿用电源名前缀。不要把采样点和控制线并入电源母线。
    if re.search(r"_(ADC|SENSE|MON|MEAS|FB|EN|OK|PG|GOOD|DET|DETECT)\d*$", s, re.I):
        return False
    return bool(_POWER_RE.match(s)) and not is_ground_net(s)


def classify_page_nets(
    pin_nets_by_comp: dict[str, dict[str, str]],
    pin_coords: dict[tuple[str, str], tuple[float, float, str]],
    *,
    cross_page_nets: set[str] | None = None,
    section_of_comp: dict[str, str] | None = None,
    max_direct_pins: int = 5,
    max_direct_span: float = 520.0,
    force_direct_nets: set[str] | None = None,
    force_label_nets: set[str] | None = None,
) -> Row:
    """将本页所有已连接引脚网络自动划分为三类：
    - `power_ground`: 电源/地网（短引出线 + 规范朝向 NetFlag，无冗余网标文字）
    - `direct_wire`: 同页局部 2~5 脚信号网（绘制真实正交避障导线直连）
    - `label_stub`: 跨页网 / 高扇出总线 / 超大跨度网（短引出线 + 网络标签）
    """
    cross_page = {n.upper() for n in (cross_page_nets or set())}
    force_direct = {n.upper() for n in (force_direct_nets or set())}
    force_label = {n.upper() for n in (force_label_nets or set())}
    sec_map = section_of_comp or {}

    net_members: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for des, pmap in pin_nets_by_comp.items():
        for pnum, net in pmap.items():
            if net:
                net_members[str(net)].append((des, str(pnum)))

    power_ground: dict[str, list[tuple[str, str]]] = {}
    direct_wire: dict[str, list[tuple[str, str]]] = {}
    label_stub: dict[str, list[tuple[str, str]]] = {}

    for net, pins in sorted(net_members.items()):
        up = net.upper()
        if up in force_label:
            label_stub[net] = sorted(pins)
            continue
        if up in force_direct and len(pins) >= 2:
            direct_wire[net] = sorted(pins)
            continue

        if is_ground_net(net) or is_power_net(net):
            power_ground[net] = sorted(pins)
            continue

        # 跨页网络、单脚网络或引脚过多的总线，走清晰标签
        if len(pins) < 2 or len(pins) > max_direct_pins:
            label_stub[net] = sorted(pins)
            continue

        # 若为跨页网，同页内如果有 2~3 脚紧邻（如上拉电阻+传感器引脚），仍可同页直连并挂一个网名；
        # 超过 3 脚跨页网则用标签避免跨区穿线
        if up in cross_page and len(pins) > 3:
            label_stub[net] = sorted(pins)
            continue

        # 检查是否跨不同功能分区：专业工程图惯例——模块内部用真实导线直连，跨黑框分区边界一律截断改用网络标签！
        by_sec: dict[str, list[tuple[str, str]]] = {}
        for d, p in pins:
            by_sec.setdefault(sec_map.get(d, ""), []).append((d, p))
        named_secs = [s for s in by_sec if s]
        if len(named_secs) > 1:
            kept_direct: list[tuple[str, str]] = []
            kept_stubs: list[tuple[str, str]] = []
            for sub_pins in by_sec.values():
                if len(sub_pins) >= 2:
                    s_pts = [pin_coords[p][:2] for p in sub_pins if p in pin_coords]
                    s_span = (
                        (max(pt[0] for pt in s_pts) - min(pt[0] for pt in s_pts))
                        + (max(pt[1] for pt in s_pts) - min(pt[1] for pt in s_pts))
                        if len(s_pts) >= 2
                        else 0.0
                    )
                    if s_span <= max_direct_span:
                        kept_direct.extend(sub_pins)
                    else:
                        kept_stubs.extend(sub_pins)
                else:
                    kept_stubs.extend(sub_pins)
            if kept_direct:
                direct_wire[net] = sorted(kept_direct)
            if kept_stubs:
                label_stub[net] = sorted(kept_stubs)
            continue

        pts = [pin_coords[p][:2] for p in pins if p in pin_coords]
        if len(pts) >= 2:
            xs = [pt[0] for pt in pts]
            ys = [pt[1] for pt in pts]
            span = (max(xs) - min(xs)) + (max(ys) - min(ys))
        else:
            span = 0.0

        if span <= max_direct_span:
            direct_wire[net] = sorted(pins)
        else:
            label_stub[net] = sorted(pins)

    return dict(
        power_ground=power_ground,
        direct_wire=direct_wire,
        label_stub=label_stub,
        summary=dict(
            power_ground_nets=len(power_ground),
            direct_wire_nets=len(direct_wire),
            label_stub_nets=len(label_stub),
        ),
    )


def _segment_hits_box(a: Point, b: Point, box: Box, margin: float = 2.0) -> bool:
    """判断正交线段是否侵入扩展后的矩形障碍。"""
    x0, y0, x1, y1 = box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin
    ax, ay = a
    bx, by = b
    if abs(ay - by) < 1e-6:
        if not (y0 < ay < y1):
            return False
        return max(ax, bx) > x0 and min(ax, bx) < x1
    if abs(ax - bx) < 1e-6:
        if not (x0 < ax < x1):
            return False
        return max(ay, by) > y0 and min(ay, by) < y1
    return True


def _simplify_orthogonal(pts: list[Point]) -> list[Point]:
    """合并共线中间点，去除零长度重复点。"""
    dedup: list[Point] = []
    for p in pts:
        if not dedup or abs(p[0] - dedup[-1][0]) > 1e-4 or abs(p[1] - dedup[-1][1]) > 1e-4:
            dedup.append((round(p[0], 4), round(p[1], 4)))
    if len(dedup) <= 2:
        return dedup
    out = [dedup[0]]
    for i in range(1, len(dedup) - 1):
        a, b, c = out[-1], dedup[i], dedup[i + 1]
        collinear_x = abs(a[0] - b[0]) < 1e-4 and abs(b[0] - c[0]) < 1e-4
        collinear_y = abs(a[1] - b[1]) < 1e-4 and abs(b[1] - c[1]) < 1e-4
        if not (collinear_x or collinear_y):
            out.append(b)
    out.append(dedup[-1])
    return out


def route_orthogonal_path(
    start: Point,
    start_side: str,
    end: Point,
    end_side: str,
    obstacles: list[Box],
    *,
    escape: float = 15.0,
    grid: float = 10.0,
    max_nodes: int = 8000,
) -> list[Point]:
    """规划两个引脚之间的正交避障路径（优先直线 → L 形 → Z 形 → 栅格正交 A*）。"""
    sx, sy = start
    ex, ey = end
    svx, svy = SIDE_VEC.get(start_side, (1.0, 0.0))
    evx, evy = SIDE_VEC.get(end_side, (-1.0, 0.0))
    p1 = (round(sx + svx * escape, 4), round(sy + svy * escape, 4))
    p2 = (round(ex + evx * escape, 4), round(ey + evy * escape, 4))

    def path_clear(poly: list[Point]) -> bool:
        for i in range(len(poly) - 1):
            for box in obstacles:
                if _segment_hits_box(poly[i], poly[i + 1], box, margin=2.0):
                    return False
        return True

    # 0. 同轴正对且完全无阻挡时直接直线连接
    if (abs(sx - ex) < 1e-3 or abs(sy - ey) < 1e-3) and path_clear([start, end]):
        return _simplify_orthogonal([start, end])

    # 1. 尝试 L 形与 Z 形候选（先引出 escape 保证不插进器件本体）
    mx = round(((p1[0] + p2[0]) / 2.0) / grid) * grid
    my = round(((p1[1] + p2[1]) / 2.0) / grid) * grid
    candidates = [
        [start, p1, (p2[0], p1[1]), p2, end],
        [start, p1, (p1[0], p2[1]), p2, end],
        [start, p1, (mx, p1[1]), (mx, p2[1]), p2, end],
        [start, p1, (p1[0], my), (p2[0], my), p2, end],
    ]
    best_cand: list[Point] | None = None
    best_cost = math.inf
    for cand in candidates:
        simp = _simplify_orthogonal(cand)
        if path_clear(simp):
            length = sum(
                abs(simp[i + 1][0] - simp[i][0]) + abs(simp[i + 1][1] - simp[i][1])
                for i in range(len(simp) - 1)
            )
            cost = length + 12.0 * max(0, len(simp) - 2)
            if cost < best_cost:
                best_cost = cost
                best_cand = simp
    if best_cand is not None:
        return best_cand

    # 2. 栅格正交 A* 避障寻路（从 p1 到 p2）
    g1 = (round(p1[0] / grid), round(p1[1] / grid))
    g2 = (round(p2[0] / grid), round(p2[1] / grid))
    pad_cells = 14
    min_gx = min(g1[0], g2[0]) - pad_cells
    max_gx = max(g1[0], g2[0]) + pad_cells
    min_gy = min(g1[1], g2[1]) - pad_cells
    max_gy = max(g1[1], g2[1]) + pad_cells

    def blocked_cell(gx: int, gy: int) -> bool:
        if (gx, gy) == g1 or (gx, gy) == g2:
            return False
        wx, wy = gx * grid, gy * grid
        for x0, y0, x1, y1 in obstacles:
            if x0 - 3.0 <= wx <= x1 + 3.0 and y0 - 3.0 <= wy <= y1 + 3.0:
                return True
        return False

    # (f, g, gx, gy, dir_idx)
    pq: list[tuple[float, float, int, int, int]] = []
    heapq.heappush(pq, (abs(g1[0] - g2[0]) + abs(g1[1] - g2[1]), 0.0, g1[0], g1[1], -1))
    best_g: dict[tuple[int, int, int], float] = {(g1[0], g1[1], -1): 0.0}
    parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {(g1[0], g1[1], -1): None}
    dirs = ((1, 0), (-1, 0), (0, 1), (0, -1))
    expanded = 0
    found_state: tuple[int, int, int] | None = None

    while pq and expanded < max_nodes:
        _f, gcost, cx, cy, d_prev = heapq.heappop(pq)
        state = (cx, cy, d_prev)
        if gcost > best_g.get(state, math.inf) + 1e-6:
            continue
        if (cx, cy) == g2:
            found_state = state
            break
        expanded += 1
        for d_idx, (dx, dy) in enumerate(dirs):
            nx, ny = cx + dx, cy + dy
            if nx < min_gx or nx > max_gx or ny < min_gy or ny > max_gy:
                continue
            if blocked_cell(nx, ny):
                continue
            turn_pen = 1.5 if (d_prev != -1 and d_prev != d_idx) else 0.0
            ng = gcost + 1.0 + turn_pen
            nstate = (nx, ny, d_idx)
            if ng < best_g.get(nstate, math.inf) - 1e-6:
                best_g[nstate] = ng
                parent[nstate] = state
                h = abs(nx - g2[0]) + abs(ny - g2[1])
                heapq.heappush(pq, (ng + h, ng, nx, ny, d_idx))

    if found_state is not None:
        cells: list[Point] = []
        cur: tuple[int, int, int] | None = found_state
        while cur is not None:
            cells.append((cur[0] * grid, cur[1] * grid))
            cur = parent.get(cur)
        cells.reverse()
        # 衔接半格精确引脚端点，确保严格正交
        full: list[Point] = [start, p1]
        if cells:
            c0 = cells[0]
            if abs(p1[0] - c0[0]) > 1e-4 and abs(p1[1] - c0[1]) > 1e-4:
                full.append((c0[0], p1[1]))
            full.extend(cells)
            cl = cells[-1]
            if abs(cl[0] - p2[0]) > 1e-4 and abs(cl[1] - p2[1]) > 1e-4:
                full.append((p2[0], cl[1]))
        full.extend([p2, end])
        result = _simplify_orthogonal(full)
        if path_clear(result):
            return result

    # 路径不可用时保留网标，不返回穿件或跨网的伪直连。
    return []


def build_mst_edges(
    pins: list[tuple[str, str]],
    pin_coords: dict[tuple[str, str], tuple[float, float, str]],
) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """用 Prim 曼哈顿最小生成树为同网多引脚构建最短无环连线对。"""
    valid = [p for p in pins if p in pin_coords]
    if len(valid) < 2:
        return []
    in_tree = {valid[0]}
    remaining = set(valid[1:])
    edges: list[tuple[tuple[str, str], tuple[str, str]]] = []
    while remaining:
        best_pair: tuple[tuple[str, str], tuple[str, str]] | None = None
        best_dist = math.inf
        for u in sorted(in_tree):
            ux, uy, _ = pin_coords[u]
            for v in sorted(remaining):
                vx, vy, _ = pin_coords[v]
                d = abs(ux - vx) + abs(uy - vy)
                if d < best_dist:
                    best_dist = d
                    best_pair = (u, v)
        assert best_pair is not None
        edges.append(best_pair)
        in_tree.add(best_pair[1])
        remaining.remove(best_pair[1])
    return edges


def route_direct_nets(
    direct_nets: dict[str, list[tuple[str, str]]],
    pin_coords: dict[tuple[str, str], tuple[float, float, str]],
    comp_boxes: dict[str, Box],
    *,
    escape: float = 15.0,
    grid: float = 10.0,
) -> list[Row]:
    """为所有模块内直连网络生成真实正交避障导线清单。"""
    wires: list[Row] = []
    for net, pins in sorted(direct_nets.items()):
        edges = build_mst_edges(pins, pin_coords)
        for u, v in edges:
            ux, uy, uside = pin_coords[u]
            vx, vy, vside = pin_coords[v]
            # 避开除端点所在器件外的其他器件本体（自身本体靠 escape 避出）
            obs = [box for des, box in comp_boxes.items() if des not in (u[0], v[0])]
            poly = route_orthogonal_path(
                (ux, uy),
                uside,
                (vx, vy),
                vside,
                obs,
                escape=escape,
                grid=grid,
            )
            if not poly:
                continue
            flat: list[float] = []
            for px, py in poly:
                flat.extend([round(px, 4), round(py, 4)])
            wires.append(
                dict(
                    net=net,
                    from_pin=f"{u[0]}.{u[1]}",
                    to_pin=f"{v[0]}.{v[1]}",
                    points=flat,
                )
            )
    return wires


# 嵌入到 4.1.128 原生重连脚本里的正交避障布线函数（直接消费 SCH_SourcePin.getGeometry 真值坐标）
NATIVE_SCH_ORTHO_ROUTER_JS = r"""
const _SIDE_VEC = { left: [-1, 0], right: [1, 0], top: [0, 1], bottom: [0, -1] };
const _segHitsBox = (a, b, box, m = 2) => {
    const [x0, y0, x1, y1] = [box[0] - m, box[1] - m, box[2] + m, box[3] + m];
    if (Math.abs(a[1] - b[1]) < 1e-4) {
        if (!(y0 < a[1] && a[1] < y1)) return false;
        return Math.max(a[0], b[0]) > x0 && Math.min(a[0], b[0]) < x1;
    }
    if (Math.abs(a[0] - b[0]) < 1e-4) {
        if (!(x0 < a[0] && a[0] < x1)) return false;
        return Math.max(a[1], b[1]) > y0 && Math.min(a[1], b[1]) < y1;
    }
    return true;
};
const _simpOrtho = pts => {
    const d = [];
    for (const p of pts) {
        if (!d.length || Math.abs(p[0] - d[d.length - 1][0]) > 1e-4 || Math.abs(p[1] - d[d.length - 1][1]) > 1e-4) {
            d.push([Number(p[0].toFixed(4)), Number(p[1].toFixed(4))]);
        }
    }
    if (d.length <= 2) return d;
    const out = [d[0]];
    for (let i = 1; i < d.length - 1; i++) {
        const a = out[out.length - 1], b = d[i], c = d[i + 1];
        const cx = Math.abs(a[0] - b[0]) < 1e-4 && Math.abs(b[0] - c[0]) < 1e-4;
        const cy = Math.abs(a[1] - b[1]) < 1e-4 && Math.abs(b[1] - c[1]) < 1e-4;
        if (!(cx || cy)) out.push(b);
    }
    out.push(d[d.length - 1]);
    return out;
};
const _routeOrtho = (start, sSide, end, eSide, obstacles, usedHorizY, usedVertX) => {
    const esc = 15;
    const sv = _SIDE_VEC[sSide] || [1, 0];
    const ev = _SIDE_VEC[eSide] || [-1, 0];
    const p1 = [start[0] + sv[0] * esc, start[1] + sv[1] * esc];
    const p2 = [end[0] + ev[0] * esc, end[1] + ev[1] * esc];
    const clearOfObs = poly => {
        for (let i = 0; i < poly.length - 1; i++) {
            for (const box of obstacles) {
                if (_segHitsBox(poly[i], poly[i + 1], box, 2)) return false;
            }
        }
        return true;
    };
    // 同轴直线且无障碍且引出方向相向时直连
    const sameX = Math.abs(start[0] - end[0]) < 1e-3;
    const sameY = Math.abs(start[1] - end[1]) < 1e-3;
    const facingX = sameY && ((end[0] > start[0] && sv[0] >= 0 && ev[0] <= 0) || (end[0] < start[0] && sv[0] <= 0 && ev[0] >= 0));
    const facingY = sameX && ((end[1] > start[1] && sv[1] >= 0 && ev[1] <= 0) || (end[1] < start[1] && sv[1] <= 0 && ev[1] >= 0));
    if ((facingX || facingY) && clearOfObs([start, end])) {
        return _simpOrtho([start, end]);
    }
    const grid = 10;
    const mx0 = Math.round(((p1[0] + p2[0]) / 2) / grid) * grid;
    const my0 = Math.round(((p1[1] + p2[1]) / 2) / grid) * grid;
    const cands = [
        [start, p1, [p2[0], p1[1]], p2, end],
        [start, p1, [p1[0], p2[1]], p2, end],
    ];
    for (const off of [0, 10, -10, 20, -20, 30, -30, 50, -50, 80, -80, 120, -120, 160, -160]) {
        cands.push([start, p1, [mx0 + off, p1[1]], [mx0 + off, p2[1]], p2, end]);
        cands.push([start, p1, [p1[0], my0 + off], [p2[0], my0 + off], p2, end]);
    }
    // 绕器件外围 U 形绕行候选（当两端同侧或被本体夹住时绝不穿体）
    const minY = Math.min(p1[1], p2[1]), maxY = Math.max(p1[1], p2[1]);
    const minX = Math.min(p1[0], p2[0]), maxX = Math.max(p1[0], p2[0]);
    for (const pad of [30, 60, 90, 130]) {
        cands.push([start, p1, [p1[0], maxY + pad], [p2[0], maxY + pad], p2, end]);
        cands.push([start, p1, [p1[0], minY - pad], [p2[0], minY - pad], p2, end]);
        cands.push([start, p1, [maxX + pad, p1[1]], [maxX + pad, p2[1]], p2, end]);
        cands.push([start, p1, [minX - pad, p1[1]], [minX - pad, p2[1]], p2, end]);
    }
    let best = null, bestScore = Infinity;
    for (const raw of cands) {
        const s = _simpOrtho(raw);
        if (s.length < 2 || !clearOfObs(s)) continue;
        // 合并回折共线段可能把首末段翻进引脚内侧。保留垂直 T 接，拒绝反向穿脚。
        const inward = (a,b,v) => (b[0]-a[0])*v[0] + (b[1]-a[1])*v[1] < 0;
        if (inward(start,s[1],sv) || inward(end,s[s.length-2],ev)) continue;
        let len = 0, overlapPen = 0;
        for (let i = 0; i < s.length - 1; i++) {
            const a = s[i], b = s[i + 1];
            len += Math.abs(b[0] - a[0]) + Math.abs(b[1] - a[1]);
            if (Math.abs(a[1] - b[1]) < 1e-3 && usedHorizY.has(Math.round(a[1]))) overlapPen += 35;
            if (Math.abs(a[0] - b[0]) < 1e-3 && usedVertX.has(Math.round(a[0]))) overlapPen += 35;
        }
        const score = len + 12 * Math.max(0, s.length - 2) + overlapPen;
        if (score < bestScore) { bestScore = score; best = s; }
    }
    if (!best) return null;
    for (let i = 0; i < best.length - 1; i++) {
        const a = best[i], b = best[i + 1];
        if (Math.abs(a[1] - b[1]) < 1e-3) usedHorizY.add(Math.round(a[1]));
        if (Math.abs(a[0] - b[0]) < 1e-3) usedVertX.add(Math.round(a[0]));
    }
    return best;
};
"""
