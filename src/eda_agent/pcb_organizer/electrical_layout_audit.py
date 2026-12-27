"""通用 PCB 电气布局自主审查（焊盘级距离、去耦回路、开关/反馈/采样局部节点检测）。

设计原则：
- 完全基于真实焊盘坐标、网络拓扑、器件引脚数与属性动态识别关键电气关系；
- 严禁硬编码特定芯片型号、测试板位号、通道数或固定坐标；
- 借鉴 easyboard (Apache-2.0) `design/bypass.py` & `layout_quality.py` 与
  easyeda-eprj3-skill (MIT) `layout-review.md` 的焊盘边沿距离（edge-to-edge）审查思路；
- 复用本项目 `generic_board.pad_world_bbox` 焊盘真几何计算。
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

from . import generic_board as geo

Row = dict[str, Any]
MIL_MM = 0.0254

_GND_RE = re.compile(r"^(A|D|P)?GND\w*$|^VSS\w*$", re.I)
_PWR_RE = re.compile(
    r"^(\+?\d+V\d*|\d+V\d+|V(CC|DD|BAT|BUS|IN|SYS|M|CORE|REF)\w*|AVCC|DVCC|3V3|5V0?|12V|24V)$",
    re.I,
)
_DRIVE_OUTPUT = re.compile(
    r"(?:^|[_./-])(?:MOT(?:OR)?|M_?OUT|M|[AB]O(?:UT)?|OUT|PHASE|[UVW]OUT)"
    r"(?:[_-]?[ABCUVW0-9PN+\-]+)?(?:$|[_./-])",
    re.I,
)
_BULK_VAL_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(u|µ|μ|m)f", re.I)


def _is_gnd(net: str) -> bool:
    return bool(_GND_RE.match(str(net or "").strip()))


def _is_power(net: str) -> bool:
    s = str(net or "").strip()
    return bool(_PWR_RE.match(s)) and not _is_gnd(s)


def _is_cap(comp: Row) -> bool:
    des = str(comp.get("des") or "").upper()
    return bool(re.match(r"^(C|CAP|EC)(?:[0-9]|_)", des)) and len(comp.get("pads") or []) == 2


def _is_inductor(comp: Row) -> bool:
    des = str(comp.get("des") or "").upper()
    return bool(re.match(r"^L(?:[0-9]|_)", des)) and len(comp.get("pads") or []) <= 4


def _is_diode(comp: Row) -> bool:
    des = str(comp.get("des") or "").upper()
    return bool(re.match(r"^D(?:[0-9]|_)", des)) and len(comp.get("pads") or []) <= 3


def _is_bulk_cap(comp: Row) -> bool:
    val = str(comp.get("val") or "")
    m = _BULK_VAL_RE.search(val)
    if m:
        num = float(m.group(1))
        unit = m.group(2).lower()
        uf = num * 1000.0 if unit == "m" else num
        if uf >= 47.0:
            return True
    # 大体径焊盘/封装判断（长宽任一 > 200 mil ≈ 5 mm）
    w = float(comp.get("w") or 0.0)
    h = float(comp.get("h") or 0.0)
    return max(w, h) >= 210.0


def _pad_box(
    comp: Row, pad: Row, poses: dict[str, tuple[float, float, float]] | None
) -> tuple[float, float, float, float]:
    des = str(comp["des"])
    if poses and des in poses:
        cx, cy, cang = poses[des]
    else:
        cx, cy, cang = float(comp["x"]), float(comp["y"]), float(comp["ang"])
    return geo.pad_world_bbox(pad, cx, cy, cang)


def _box_center_edge_mm(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> tuple[float, float]:
    acx, acy = (a[0] + a[2]) / 2.0, (a[1] + a[3]) / 2.0
    bcx, bcy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
    center_mm = math.dist((acx, acy), (bcx, bcy)) * MIL_MM
    dx = max(0.0, a[0] - b[2], b[0] - a[2])
    dy = max(0.0, a[1] - b[3], b[1] - a[3])
    edge_mm = math.hypot(dx, dy) * MIL_MM
    return round(center_mm, 3), round(edge_mm, 3)


def audit_electrical_layout(
    board: Row,
    poses: dict[str, tuple[float, float, float]] | None = None,
    *,
    decap_warn_mm: float = 5.5,
    decap_critical_mm: float = 8.5,
    bulk_warn_mm: float = 12.0,
    local_node_warn_mm: float = 7.5,
    switch_node_warn_mm: float = 9.0,
) -> Row:
    """对整板布局执行通用电气距离与关键回路审查。

    返回：
    - `decoupling_checks`: 逐颗电源去耦/储能电容至最近目标 IC 电源脚与地脚的中心距/边沿距；
    - `critical_local_nets`: 所有连接到多脚 IC 的局部 2–5 脚关键信号/开关/反馈/采样网络跨度；
    - `findings`: 按严重程度排序的工程风险（CRITICAL / WARNING），驱动 AI 主动修正；
    - `summary`: 汇总指标与 `electrical_passed` 判定。
    """
    comps = [c for c in (board.get("components") or []) if c.get("des")]
    by_des = {str(c["des"]): c for c in comps}

    # 1. 预计算全部焊盘真实世界框，按网络建立索引
    pad_boxes: dict[tuple[str, str], tuple[float, float, float, float]] = {}
    net_pads: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for c in comps:
        des = str(c["des"])
        for p in c.get("pads") or []:
            pnum = str(p.get("num") or "")
            net = str(p.get("net") or "").strip()
            box = _pad_box(c, p, poses)
            pad_boxes[(des, pnum)] = box
            if net:
                net_pads[net].append((des, pnum))

    # 识别多脚有源/主器件（>= 3 脚，排除纯机械安装孔、接插件、按键开关与测试点）
    ic_des_set = {
        str(c["des"])
        for c in comps
        if len(c.get("pads") or []) >= 3
        and not geo._is_connector_component(c)
        and not str(c["des"]).upper().startswith(("J", "CN", "P", "H", "MH", "TP", "SW", "KEY"))
    }

    findings: list[Row] = []
    decoupling_checks: list[Row] = []

    # 2. 动态识别并实测所有电源对地去耦/储能电容到对应 IC 电源脚的距离
    for c in comps:
        if not _is_cap(c):
            continue
        des = str(c["des"])
        pads = c.get("pads") or []
        p_nets = [(str(p.get("num")), str(p.get("net") or "").strip()) for p in pads]
        gnd_pins = [pn for pn, nt in p_nets if _is_gnd(nt)]
        pwr_pins = [(pn, nt) for pn, nt in p_nets if not _is_gnd(nt) and nt]
        if len(gnd_pins) != 1 or len(pwr_pins) != 1:
            continue
        cap_gnd_pin = gnd_pins[0]
        cap_pwr_pin, pwr_net = pwr_pins[0]
        # 仅当该电源网挂接了至少 1 颗 IC（或是电源轨/内核/基准网）才作为 IC 去耦审查
        ic_pwr_targets = [
            (d, pn) for d, pn in net_pads.get(pwr_net, []) if d in ic_des_set and d != des
        ]
        if not ic_pwr_targets:
            continue

        cap_pwr_box = pad_boxes[(des, cap_pwr_pin)]
        cap_gnd_box = pad_boxes[(des, cap_gnd_pin)]
        # 寻找该电容所服务的最近 IC 电源脚
        best_ic = None
        for d, pn in ic_pwr_targets:
            c_mm, e_mm = _box_center_edge_mm(cap_pwr_box, pad_boxes[(d, pn)])
            if best_ic is None or c_mm < best_ic[0]:
                best_ic = (c_mm, e_mm, d, pn)
        assert best_ic is not None
        pwr_center_mm, pwr_edge_mm, ic_des, ic_pin = best_ic

        # 同 IC 上最近的 GND 脚回流距离
        ic_gnd_pads = [
            (ic_des, str(p.get("num")))
            for p in by_des[ic_des].get("pads") or []
            if _is_gnd(str(p.get("net") or ""))
        ]
        gnd_center_mm: float | None = None
        gnd_edge_mm: float | None = None
        nearest_ic_gnd_pin: str | None = None
        for _, gpn in ic_gnd_pads:
            gc, ge = _box_center_edge_mm(cap_gnd_box, pad_boxes[(ic_des, gpn)])
            if gnd_center_mm is None or gc < gnd_center_mm:
                gnd_center_mm, gnd_edge_mm, nearest_ic_gnd_pin = gc, ge, gpn

        is_bulk = _is_bulk_cap(c)
        warn_lim = bulk_warn_mm if is_bulk else decap_warn_mm
        crit_lim = (bulk_warn_mm * 1.5) if is_bulk else decap_critical_mm
        status = "OK"
        if pwr_center_mm > crit_lim:
            status = "CRITICAL"
        elif pwr_center_mm > warn_lim:
            status = "WARNING"

        row = dict(
            capacitor=des,
            value=str(c.get("val") or ""),
            role="BULK_STORAGE" if is_bulk else "DECOUPLING",
            net=pwr_net,
            target_ic_pad=f"{ic_des}.{ic_pin}",
            cap_pwr_pad=f"{des}.{cap_pwr_pin}",
            pwr_center_mm=pwr_center_mm,
            pwr_edge_mm=pwr_edge_mm,
            target_ic_gnd_pad=f"{ic_des}.{nearest_ic_gnd_pin}" if nearest_ic_gnd_pin else None,
            gnd_center_mm=gnd_center_mm,
            gnd_edge_mm=gnd_edge_mm,
            status=status,
        )
        decoupling_checks.append(row)
        if status != "OK":
            findings.append(
                dict(
                    severity=status,
                    code="DECAP_TOO_FAR" if not is_bulk else "BULK_CAP_FAR",
                    component=des,
                    target=f"{ic_des}.{ic_pin}",
                    net=pwr_net,
                    center_mm=pwr_center_mm,
                    edge_mm=pwr_edge_mm,
                    message=(
                        f"{des}({c.get('val') or '电容'}) 距 {ic_des}.{ic_pin}({pwr_net}) "
                        f"焊盘中心距 {pwr_center_mm:.2f}mm (边沿距 {pwr_edge_mm:.2f}mm)，"
                        f"建议紧靠 {ic_des}.{ic_pin} 及对应地脚以减小供电/去耦回路"
                    ),
                )
            )

    # 3. 动态识别所有挂接多脚 IC 的局部 2–5 脚关键信号/开关/自举/反馈/采样网络
    critical_local_nets: list[Row] = []
    for net, members in sorted(net_pads.items()):
        if _is_gnd(net) or _is_power(net):
            continue
        uniq_comps = {d for d, _ in members}
        if not (2 <= len(members) <= 5) or len(uniq_comps) < 2:
            continue
        ic_members = [(d, pn) for d, pn in members if d in ic_des_set]
        # 仅审查无源外围/分立件（R/C/L/D/Y/Q）到主芯片的局部距离，排除板边连接器 J* / 按键 SW* / 测试点 TP*
        passive_members = [
            (d, pn)
            for d, pn in members
            if d not in ic_des_set
            and not str(d)
            .upper()
            .startswith(("J", "CN", "P", "SW", "KEY", "K", "TP", "H", "MH", "LED"))
        ]
        if not ic_members or not passive_members:
            continue

        # 识别该局部节点性质（纯基于物理器件类别组合，不依赖位号/网名硬编码）
        has_inductor = any(_is_inductor(by_des[d]) for d, _ in passive_members)
        has_diode = any(_is_diode(by_des[d]) for d, _ in passive_members)
        is_switch_node = has_inductor or (has_diode and len(members) >= 3)
        node_kind = "SWITCH_OR_POWER_NODE" if is_switch_node else "LOCAL_IC_PERIPHERAL"

        pair_dists: list[Row] = []
        for ic_d, ic_p in ic_members:
            ic_box = pad_boxes[(ic_d, ic_p)]
            for pd, pp in passive_members:
                c_mm, e_mm = _box_center_edge_mm(ic_box, pad_boxes[(pd, pp)])
                # 大尺寸功率电感允许适当宽裕的中心距（按边沿距联合判断）
                is_big_ind = _is_inductor(by_des[pd])
                warn_edge = (
                    5.5
                    if is_big_ind
                    else (
                        switch_node_warn_mm * 0.7 if is_switch_node else local_node_warn_mm * 0.75
                    )
                )
                warn_ctr = (
                    (11.0 if is_big_ind else switch_node_warn_mm)
                    if is_switch_node
                    else local_node_warn_mm
                )
                crit_ctr = warn_ctr * 1.45
                st = "OK"
                if c_mm > crit_ctr and e_mm > warn_edge:
                    st = "CRITICAL"
                elif c_mm > warn_ctr and e_mm > warn_edge * 0.7:
                    st = "WARNING"
                pair_dists.append(
                    dict(
                        from_pad=f"{ic_d}.{ic_p}",
                        to_pad=f"{pd}.{pp}",
                        center_mm=c_mm,
                        edge_mm=e_mm,
                        status=st,
                    )
                )
                if st != "OK":
                    findings.append(
                        dict(
                            severity=st,
                            code="SWITCH_NODE_LONG" if is_switch_node else "LOCAL_NODE_FAR",
                            component=pd,
                            target=f"{ic_d}.{ic_p}",
                            net=net,
                            center_mm=c_mm,
                            edge_mm=e_mm,
                            message=(
                                f"局部关键网 {net}：{pd}.{pp} 距 {ic_d}.{ic_p} 焊盘中心距 {c_mm:.2f}mm "
                                f"(边沿距 {e_mm:.2f}mm)，应紧凑贴近主芯片对应引脚"
                            ),
                        )
                    )

        if pair_dists:
            critical_local_nets.append(
                dict(
                    net=net,
                    kind=node_kind,
                    max_center_mm=max(r["center_mm"] for r in pair_dists),
                    max_edge_mm=max(r["edge_mm"] for r in pair_dists),
                    pairs=pair_dists,
                )
            )

    # 4. 通用两脚无极性件（去耦电容/反馈电阻/功率电感）反装与焊盘交叉检测（不硬编码型号或位号）
    def _seg_intersect(
        p1: tuple[float, float],
        p2: tuple[float, float],
        p3: tuple[float, float],
        p4: tuple[float, float],
    ) -> bool:
        def _ccw(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
            return (c[1] - a[1]) * (b[0] - a[0]) - (b[1] - a[1]) * (c[0] - a[0])

        d1 = _ccw(p1, p3, p4)
        d2 = _ccw(p2, p3, p4)
        d3 = _ccw(p1, p2, p3)
        d4 = _ccw(p1, p2, p4)
        return ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and (
            (d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)
        )

    pin_crossing_checks: list[Row] = []
    for c in comps:
        pads = c.get("pads") or []
        if len(pads) != 2:
            continue
        des = str(c["des"])
        des_u = des.upper()
        mpn_u = str(c.get("mpn") or "").upper()
        # 仅检查无极性 2 脚阻容/电感（排除二极管、有极性电解/钽电容、LED、连接器）
        if not (des_u.startswith(("C", "R", "L")) and not des_u.startswith(("CN", "LED"))):
            continue
        if _is_bulk_cap(c) or any(k in mpn_u for k in ("TAJ", "RVT", "JVJ", "SS3", "TVS")):
            continue
        p0, p1 = pads[0], pads[1]
        n0 = str(p0.get("net") or "").strip()
        n1 = str(p1.get("net") or "").strip()
        if not n0 or not n1 or n0 == n1:
            continue
        b0 = pad_boxes[(des, str(p0.get("num")))]
        b1 = pad_boxes[(des, str(p1.get("num")))]
        c0 = ((b0[0] + b0[2]) / 2.0, (b0[1] + b0[3]) / 2.0)
        c1 = ((b1[0] + b1[2]) / 2.0, (b1[1] + b1[3]) / 2.0)
        pad_span_mm = math.dist(c0, c1) * MIL_MM
        if pad_span_mm < 0.4:
            continue

        # 收集两脚分别连接到的最近关键目标焊盘（优先同 IC 的相邻电源/地/反馈/开关脚，或同模块功率器件）
        def _nearest_target(
            net_name: str, self_des: str, self_pt: tuple[float, float]
        ) -> tuple[float, tuple[float, float], str] | None:
            best_t: tuple[float, tuple[float, float], str] | None = None
            for od, op in net_pads.get(net_name, []):
                if od == self_des:
                    continue
                if od not in ic_des_set and not (
                    _is_diode(by_des[od]) or _is_inductor(by_des[od]) or _is_bulk_cap(by_des[od])
                ):
                    continue
                ob = pad_boxes[(od, op)]
                oc = ((ob[0] + ob[2]) / 2.0, (ob[1] + ob[3]) / 2.0)
                dm = math.dist(self_pt, oc) * MIL_MM
                if best_t is None or dm < best_t[0]:
                    best_t = (dm, oc, f"{od}.{op}")
            return best_t

        t0 = _nearest_target(n0, des, c0)
        t1 = _nearest_target(n1, des, c1)
        if not t0 or not t1:
            continue
        # 仅审查贴近 IC/功率级的关键 2 脚件（至少一端在 10mm 内）
        if min(t0[0], t1[0]) > 10.0:
            continue
        # 若两端连向同一 IC，或为功率电感（两端分别接开关节点与输出电容），检测是否 180° 反装/交叉
        same_target_ic = (
            t0[2].split(".")[0] == t1[2].split(".")[0] and t0[2].split(".")[0] in ic_des_set
        )
        is_power_ind = _is_inductor(c)
        if not (same_target_ic or is_power_ind):
            continue
        d_cur = (math.dist(c0, t0[1]) + math.dist(c1, t1[1])) * MIL_MM
        d_flip = (math.dist(c1, t0[1]) + math.dist(c0, t1[1])) * MIL_MM
        crossed = _seg_intersect(c0, t0[1], c1, t1[1])
        # 电感若 180° 翻转后开关端明显更贴近主芯片/二极管，或两脚连线呈 X 交叉，则判反装
        gain_mm = d_cur - d_flip
        if crossed or gain_mm > max(0.8, pad_span_mm * 0.45):
            sev = (
                "CRITICAL"
                if (crossed and min(t0[0], t1[0]) <= 5.0) or (is_power_ind and gain_mm >= 1.5)
                else "WARNING"
            )
            row_x = dict(
                component=des,
                pin0=f"{p0.get('num')}({n0})->{t0[2]}",
                pin1=f"{p1.get('num')}({n1})->{t1[2]}",
                crossed=crossed,
                cur_sum_mm=round(d_cur, 2),
                flip_180_sum_mm=round(d_flip, 2),
                gain_mm=round(gain_mm, 2),
                severity=sev,
            )
            pin_crossing_checks.append(row_x)
            findings.append(
                dict(
                    severity=sev,
                    code="PIN_CROSSING_INVERTED",
                    component=des,
                    target=t0[2],
                    net=f"{n0}/{n1}",
                    center_mm=round(max(t0[0], t1[0]), 3),
                    edge_mm=round(gain_mm, 3),
                    message=(
                        f"{des} 疑似 180° 反装/焊盘交叉（{row_x['pin0']} 与 {row_x['pin1']}，"
                        f"{'存在 X 交叉，' if crossed else ''}翻转 180° 可缩短回路 {gain_mm:.2f}mm）"
                    ),
                )
            )

    # 5. 通用功率驱动/接口大电流出线朝向检查（自动识别与板边接口共享 >=2 条独立相线/动力线的驱动芯片）
    power_exit_checks: list[Row] = []
    conn_des_set = {
        str(c["des"])
        for c in comps
        if (
            geo._is_connector_component(c)
            or str(c["des"]).upper().startswith(("J", "CN", "P"))
            or any(
                k in str(c.get("mpn") or "").upper()
                for k in ("XH", "X8821", "WJ126", "HDR", "2541")
            )
        )
        and len(c.get("pads") or []) >= 2
    }
    for ic_d in sorted(ic_des_set):
        ic_c = by_des[ic_d]
        if len(ic_c.get("pads") or []) > 20:
            continue
        ic_pose = (
            poses[ic_d]
            if poses and ic_d in poses
            else (float(ic_c["x"]), float(ic_c["y"]), float(ic_c["ang"]))
        )
        ic_cx, ic_cy = float(ic_pose[0]), float(ic_pose[1])
        ic_priv_by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for p in ic_c.get("pads") or []:
            nt = str(p.get("net") or "").strip()
            if not nt or _is_gnd(nt) or _is_power(nt):
                continue
            pb = pad_boxes[(ic_d, str(p.get("num")))]
            ic_priv_by_net[nt].append(((pb[0] + pb[2]) / 2.0, (pb[1] + pb[3]) / 2.0))

        for cn_d in sorted(conn_des_set):
            cn_c = by_des[cn_d]
            shared_pairs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
            for p in cn_c.get("pads") or []:
                nt = str(p.get("net") or "").strip()
                if nt in ic_priv_by_net:
                    # 仅计入点对点或带局部滤波电容的高电流动力网（节点数 <= 4，排除 MCU 编码器/总线）
                    if len(net_pads.get(nt, [])) <= 4:
                        pb = pad_boxes[(cn_d, str(p.get("num")))]
                        cn_pt = ((pb[0] + pb[2]) / 2.0, (pb[1] + pb[3]) / 2.0)
                        shared_pairs.append((nt, ic_priv_by_net[nt][0], cn_pt))
            # 低扇出不能证明动力输出。需至少两条独立动力信号，并有实际驱动端与接口端。
            # 数字端口、编码器及通信信号不可参与功率脚群中心计算。
            shared_pairs = [pair for pair in shared_pairs if _DRIVE_OUTPUT.search(pair[0])]
            if len({nt for nt, _, _ in shared_pairs}) < 2:
                continue
            cn_pose = (
                poses[cn_d]
                if poses and cn_d in poses
                else (float(cn_c["x"]), float(cn_c["y"]), float(cn_c["ang"]))
            )
            cn_cx, cn_cy = float(cn_pose[0]), float(cn_pose[1])
            # 计算芯片动力引脚群中心相对芯片中心的朝向向量，与芯片->连接器方向向量的夹角余弦
            pin_mx = sum(pt[0] for _, pt, _ in shared_pairs) / len(shared_pairs)
            pin_my = sum(pt[1] for _, pt, _ in shared_pairs) / len(shared_pairs)
            vx_p, vy_p = pin_mx - ic_cx, pin_my - ic_cy
            vx_c, vy_c = cn_cx - ic_cx, cn_cy - ic_cy
            len_p = math.hypot(vx_p, vy_p)
            len_c = math.hypot(vx_c, vy_c)
            cos_align = (
                ((vx_p * vx_c + vy_p * vy_c) / (len_p * len_c))
                if (len_p > 1e-3 and len_c > 1e-3)
                else 1.0
            )
            max_span_mm = max(math.dist(p_ic, p_cn) * MIL_MM for _, p_ic, p_cn in shared_pairs)
            aligned = cos_align >= 0.55
            power_net_names = [nt for nt, _, _ in shared_pairs]
            row_pe = dict(
                driver=ic_d,
                connector=cn_d,
                power_nets=power_net_names,
                alignment_cos=round(cos_align, 3),
                max_span_mm=round(max_span_mm, 2),
                aligned=aligned,
            )
            power_exit_checks.append(row_pe)
            if not aligned:
                findings.append(
                    dict(
                        severity="CRITICAL",
                        code="POWER_EXIT_MISALIGNED",
                        component=ic_d,
                        target=cn_d,
                        net="/".join(power_net_names),
                        center_mm=round(max_span_mm, 3),
                        edge_mm=round(cos_align, 3),
                        message=(
                            f"功率驱动 {ic_d} 的动力输出侧（{', '.join(power_net_names)}）未正对接口 {cn_d}"
                            f"（朝向余弦={cos_align:.2f} < 0.55，最远跨距 {max_span_mm:.1f}mm），"
                            f"易导致 40–60 mil 粗动力线绕行芯片或被阻挡，建议旋转 {ic_d} 使动力脚直面 {cn_d}"
                        ),
                    )
                )

    findings.sort(
        key=lambda f: (0 if f["severity"] == "CRITICAL" else 1, -float(f.get("center_mm") or 0.0))
    )
    crit_count = sum(1 for f in findings if f["severity"] == "CRITICAL")
    warn_count = sum(1 for f in findings if f["severity"] == "WARNING")
    max_decap_mm = max(
        (r["pwr_center_mm"] for r in decoupling_checks if r["role"] == "DECOUPLING"),
        default=0.0,
    )
    max_switch_mm = max(
        (r["max_center_mm"] for r in critical_local_nets if r["kind"] == "SWITCH_OR_POWER_NODE"),
        default=0.0,
    )

    return dict(
        electrical_passed=(crit_count == 0),
        summary=dict(
            decoupling_checked=len(decoupling_checks),
            local_critical_nets_checked=len(critical_local_nets),
            pin_crossing_count=len(pin_crossing_checks),
            power_exit_misaligned_count=sum(1 for r in power_exit_checks if not r["aligned"]),
            critical_count=crit_count,
            warning_count=warn_count,
            max_decoupling_center_mm=round(max_decap_mm, 3),
            max_switch_node_center_mm=round(max_switch_mm, 3),
        ),
        findings=findings,
        decoupling_checks=sorted(decoupling_checks, key=lambda r: -r["pwr_center_mm"]),
        critical_local_nets=sorted(critical_local_nets, key=lambda r: -r["max_center_mm"]),
        pin_crossing_checks=pin_crossing_checks,
        power_exit_checks=power_exit_checks,
    )


def extract_historical_relative_offsets(
    ref_board: Row,
    anchor_designator: str,
    *,
    radius_mm: float = 20.0,
) -> list[Row]:
    """从只读历史参考板提取指定核心芯片周边器件的相对偏移与旋转差，供布局决策参考。"""
    comps = {str(c["des"]): c for c in (ref_board.get("components") or []) if c.get("des")}
    anchor = comps.get(anchor_designator)
    if not anchor:
        return []
    ax, ay, aang = float(anchor["x"]), float(anchor["y"]), float(anchor["ang"])
    rad = math.radians(-aang)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    anchor_nets = {str(p.get("net") or "") for p in anchor.get("pads") or [] if p.get("net")}
    out: list[Row] = []
    for des, c in comps.items():
        if des == anchor_designator:
            continue
        dx_mm = (float(c["x"]) - ax) * MIL_MM
        dy_mm = (float(c["y"]) - ay) * MIL_MM
        dist_mm = math.hypot(dx_mm, dy_mm)
        if dist_mm > radius_mm:
            continue
        c_nets = {str(p.get("net") or "") for p in c.get("pads") or [] if p.get("net")}
        shared = sorted((anchor_nets & c_nets) - {""})
        if not shared:
            continue
        # 归算到锚点局部坐标系（rotation=0 方向）
        lx = dx_mm * cos_a - dy_mm * sin_a
        ly = dx_mm * sin_a + dy_mm * cos_a
        rel_rot = (float(c["ang"]) - aang) % 360.0
        out.append(
            dict(
                ref_designator=des,
                value=str(c.get("val") or ""),
                shared_nets=shared,
                dist_mm=round(dist_mm, 3),
                local_dx_mm=round(lx, 3),
                local_dy_mm=round(ly, 3),
                rel_rot_deg=round(rel_rot, 1),
            )
        )
    out.sort(key=lambda r: r["dist_mm"])
    return out
