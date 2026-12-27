"""仅将本机历史模块转为在板器件的布局草图。匹配报告不参与授权。"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.historical_assets.module_check import nonpolar_evidence
from eda_agent.local_api import layout_templates

from .generic_board import (
    compute_generic_hpwl,
    compute_ratsnest_crossings,
    pad_world_bbox,
    plan_pose,
)
from .history_match import _geometry, match_layout, place_layout
from .layout_constraints import ConstraintSolver, Poses

Row = dict[str, Any]


def _anchor_shape(part: Row) -> tuple[Any, ...] | None:
    """按实装型号、原始封装、局部焊盘和孔槽核对锚点，跨板允许网名变化。"""
    mpn, value = part.get("mpn") or "", part.get("val") or ""
    maker_part = part.get("part_identity", {}).get("Manufacturer Part")
    side = str(part.get("side") or "").lower()
    if (
        not (mpn or value)
        or (maker_part and maker_part != [mpn])
        or part.get("fp_reference_conflict")
        or part.get("fp_verified") is False
        or side not in {"top", "bottom"}
        or ("layer" in part and part["layer"] != (1 if side == "top" else 2))
    ):
        return None
    try:
        pads = part["pads"]
        nets = {p["num"]: p["net"] for p in pads}
        if not all(nets) or part.get("pin_nets", nets) != nets:
            return None
        shape = _geometry(dict(part, pin_nets=nets))
    except (KeyError, TypeError, ValueError):
        return None
    return mpn, value, part.get("fp_uuid"), side, shape


def inherit_native_module_layout(
    target_board: Row,
    ref_board: Row,
    anchor_pairs: list[tuple[str, str, tuple[float, float, float]]],
    *,
    radius_mm: float = 16.0,
    excluded_targets: set[str] | None = None,
) -> dict[str, Any]:
    """通用的历史模块刚体相对布局继承器（仅继承无铜相对位姿，严禁带入走线/过孔/铺铜）。

    anchor_pairs: [(target_anchor_des, ref_anchor_des, (target_x_mil, target_y_mil, target_ang_deg)), ...]
    算法：
    1. 在 ref_board 中以 ref_anchor_des 为原点，收集半径 radius_mm 内与其共享至少一条非地网络
       （或同模块局部私网）的周边器件，并计算其在 ref_anchor 局部坐标系中的 (local_dx, local_dy, rel_rot)；
    2. 核对物料、板面、封装及逐脚关系。双向唯一才继承，歧义列入 skipped；
    3. 将匹配器件按目标锚点新位姿 (tx, ty, tang) 做精确 2D 刚体旋转平移变换，返回 inherited_poses
       与可审计的映射来源记录（绝不硬编码任何型号或坐标）。
    """
    mil_mm = 0.0254
    t_comps = {str(c["des"]): c for c in (target_board.get("components") or []) if c.get("des")}
    r_comps = {str(c["des"]): c for c in (ref_board.get("components") or []) if c.get("des")}

    # reuse 派生可能为全组位号增加相同前缀。只用于恢复分类提示，不用位号打破歧义。
    channel_roles = {
        target.removesuffix(source) + des: des
        for target, source, _ in anchor_pairs
        if target.endswith("_" + source)
        for des in r_comps
    }

    def _role(comp: Row) -> str:
        des = str(comp["des"])
        return (des if des in r_comps else channel_roles.get(des, des)).upper()

    def _kind(comp: Row) -> str:
        des = _role(comp)
        mpn = str(comp.get("mpn") or "").upper()
        val = str(comp.get("val") or "").upper()
        pads = len(comp.get("pads") or [])
        if des.startswith(("SW", "KEY")) or "SWITCH" in mpn or "TS-1" in mpn:
            return f"SWITCH_{pads}"
        if (
            des.startswith(("J", "CN", "P", "H"))
            or any(k in mpn for k in ("XH", "HDR", "2541", "X8821", "WJ126"))
            or (des and not des[0].isascii())
        ):
            return f"CONN_{pads}"
        if des.startswith(("D", "LED")) or "TVS" in mpn:
            return "DIODE"
        if des.startswith("L") or "UH" in val:
            return "IND"
        if des.startswith("R"):
            return "RES"
        if des.startswith("C"):
            return "CAP"
        return f"OTHER_{pads}"

    def _net(pad: Row) -> str:
        # 同一板内必须按原样网名归组。跨板仅比较脚号关系。
        return str(pad.get("net") or "")

    def _can_flip(part: Row) -> bool:
        pads = part.get("pads") or []
        labels = part.get("pin_names") or []
        if isinstance(labels, dict):
            labels = labels.values()
        return (
            len(pads) == 2
            and _kind(part) in {"CAP", "IND", "RES"}
            and nonpolar_evidence(
                part.get("device_tags") or (),
                part.get("attributes") or {},
                [*labels, *(p.get("pin_name") for p in pads)],
            )
        )

    def _signature(
        comp: Row,
        anchor: Row,
        *,
        ordered: bool = False,
    ) -> tuple[Any, ...] | None:
        """逐网保留外围脚号和对应的全组锚点脚号。外部改名不改变签名。"""
        kind = _kind(comp)
        mpn, value = comp.get("mpn") or "", comp.get("val") or ""
        if (
            not (mpn or value)
            or comp.get("fp_verified") is False
            or comp.get("fp_reference_conflict")
        ):
            return None
        pins: dict[str, list[str]] = {}
        for pad in anchor.get("pads") or []:
            if _net(pad) and pad.get("num") is not None:
                pins.setdefault(_net(pad), []).append(str(pad["num"]))
        pads = comp.get("pads") or []
        connector = kind.startswith("CONN_")
        if not connector and (len(pads) >= 6 or (len(pads) >= 3 and _role(comp).startswith("U"))):
            return None
        ends: dict[str, list[str]] = {}
        for pad in pads:
            num, net = str(pad.get("num") or ""), _net(pad)
            if not num or ("pin_nets" in comp and comp["pin_nets"].get(num) != net):
                return None
            ends.setdefault(net, []).append(num)
        if len(pads) == 2 and (len(ends) != 2 or "" in ends):
            return None
        shared = pins.keys() & ends.keys()
        # 沿用保守的共享轨排除条件，过滤时可忽略大小写，但不得据此合网。
        ground = {"GND", "AGND", "DGND", "PGND", "VSS"}
        rails = ground | {"5V", "3V3", "12V", "VBAT"}
        ignore = rails if connector or kind in {"DIODE", "IND"} else ground
        hits = tuple(sorted(n for net in shared if net.upper() not in ignore for n in pins[net]))
        if not hits or (
            not connector
            and any(net and net.upper() not in rails for net in ends.keys() - pins.keys())
        ):
            return None
        # 仅两端可交换的器件允许颠倒外围脚号。连接器等必须逐脚对应，含短接组和空脚。
        flip = not ordered and _can_flip(comp)
        groups = tuple(
            sorted(
                (
                    bool(net),
                    tuple(sorted(pins.get(net, []))),
                    () if flip else tuple(sorted(numbers)),
                )
                for net, numbers in ends.items()
            )
        )
        numbers = tuple(sorted(n for group in ends.values() for n in group))
        return kind, mpn, value, str(comp.get("side") or "").lower(), numbers, groups, hits

    inherited_poses: dict[str, tuple[float, float, float]] = {}
    mappings: list[Row] = []
    skipped: list[Row] = []
    used_targets: set[str] = set(excluded_targets or ())
    anchors = Counter(d for d, _, _ in anchor_pairs)
    target_counts = Counter(p.get("des") for p in target_board.get("components") or [])
    source_counts = Counter(p.get("des") for p in ref_board.get("components") or [])

    for t_anchor_des, r_anchor_des, (tx, ty, tang) in anchor_pairs:
        t_anc = t_comps.get(t_anchor_des)
        r_anc = r_comps.get(r_anchor_des)
        if (
            not t_anc
            or not r_anc
            or anchors[t_anchor_des] != 1
            or target_counts[t_anchor_des] != 1
            or source_counts[r_anchor_des] != 1
        ):
            skipped.append(dict(anchor=t_anchor_des, ref=r_anchor_des, reason="锚点缺失或重复"))
            continue
        shape = _anchor_shape(r_anc)
        if shape is None or shape != _anchor_shape(t_anc):
            skipped.append(
                dict(
                    anchor=t_anchor_des,
                    ref=r_anchor_des,
                    reason="锚点物料、封装几何或板面缺证或不一致",
                )
            )
            continue
        if t_anchor_des in used_targets or t_anc.get("locked"):
            skipped.append(dict(anchor=t_anchor_des, ref=r_anchor_des, reason="锚点已锁定或已排除"))
            continue
        inherited_poses[t_anchor_des] = (float(tx), float(ty), float(tang) % 360.0)
        used_targets.add(t_anchor_des)

        rx, ry, rang = float(r_anc["x"]), float(r_anc["y"]), float(r_anc["ang"])
        r_rad = math.radians(-rang)
        rcos, rsin = math.cos(r_rad), math.sin(r_rad)
        t_rad = math.radians(tang)
        tcos, tsin = math.cos(t_rad), math.sin(t_rad)

        # 两侧都须唯一。不能用遍历次序、目标初始距离或锁定状态消除同轨同料歧义。
        r_neighbors = []
        for rdes, rc in r_comps.items():
            if rdes == r_anchor_des:
                continue
            dmm = math.hypot(float(rc["x"]) - rx, float(rc["y"]) - ry) * mil_mm
            if dmm <= radius_mm and (sig := _signature(rc, r_anc)):
                r_neighbors.append((dmm, rc, sig))
        r_neighbors.sort(key=lambda item: (item[0], item[1]["des"]))
        counts = Counter(s for _, _, s in r_neighbors)
        candidates: dict[tuple[Any, ...], list[str]] = {}
        for tdes, tc in t_comps.items():
            if tdes != t_anchor_des and (sig := _signature(tc, t_anc)):
                candidates.setdefault(sig, []).append(tdes)

        # 相同型号的多个锚点共享完整接法时，即便只剩一个外围也不能判定归属。
        peers = [
            other
            for d, other in t_comps.items()
            if d != t_anchor_des and t_anc.get("mpn") and other.get("mpn") == t_anc["mpn"]
        ]
        for dmm, rc, signature in r_neighbors:
            choices = sorted(candidates.get(signature, []))
            if not choices:
                skipped.append(
                    dict(
                        anchor=t_anchor_des,
                        ref=rc["des"],
                        candidates=[],
                        reason="缺少同料、同面且逐脚匹配的目标",
                    )
                )
                continue
            tdes = choices[0]
            best_tc = t_comps[tdes]
            reason = ""
            if (
                counts[signature] != 1
                or len(choices) != 1
                or target_counts[tdes] != 1
                or source_counts[rc["des"]] != 1
            ):
                reason = "同料逐脚匹配不唯一"
            elif any(_signature(best_tc, peer) == signature for peer in peers):
                reason = "多个同型号锚点共享相同接法"
            elif tdes in used_targets or tdes in anchors or best_tc.get("locked"):
                reason = "目标已锁定、排除或占用"
            elif rc.get("fp_uuid") != best_tc.get("fp_uuid"):
                reason = "封装标识不同，需另核几何"
            if reason:
                skipped.append(
                    dict(anchor=t_anchor_des, ref=rc["des"], candidates=choices, reason=reason)
                )
                continue
            dx_r = float(rc["x"]) - rx
            dy_r = float(rc["y"]) - ry
            # 转到参考锚点局部系 -> 再旋转到目标锚点新方向
            lx = dx_r * rcos - dy_r * rsin
            ly = dx_r * rsin + dy_r * rcos
            wx = tx + (lx * tcos - ly * tsin)
            wy = ty + (lx * tsin + ly * tcos)
            rel_rot = (float(rc["ang"]) - rang) % 360.0
            new_ang = (tang + rel_rot) % 360.0
            pin_flipped_180 = False
            # 对 2 脚无极性阻容/电感，按目标板实际逐脚网络核对 0° 与 +180° 朝向，
            # 防止目标原理图 1/2 脚编号与参考板相反时刚体继承产生 180° 反装交叉（如 C_BUCK_IN / R_FB1 / L_BUCK）。
            t_pads = best_tc.get("pads") or []
            if _can_flip(best_tc) and _signature(rc, r_anc, ordered=True) != _signature(
                best_tc, t_anc, ordered=True
            ):
                # 收集参考对象（目标锚点 + 已继承同模块邻件）各网络焊盘中心
                net_targets: dict[str, list[tuple[float, float]]] = {}
                for ref_des in (t_anchor_des, *(d for d in inherited_poses if d != t_anchor_des)):
                    rc_ref = t_comps.get(ref_des)
                    rp_pose = inherited_poses.get(ref_des)
                    if not rc_ref or not rp_pose:
                        continue
                    for p in rc_ref.get("pads") or []:
                        pn = _net(p)
                        if not pn:
                            continue
                        pb = pad_world_bbox(p, rp_pose[0], rp_pose[1], rp_pose[2])
                        net_targets.setdefault(pn, []).append(
                            ((pb[0] + pb[2]) / 2.0, (pb[1] + pb[3]) / 2.0)
                        )

                def _orientation_cost(
                    cand_ang: float,
                    pads_list: list[Row] = t_pads,
                    targets_map: dict[str, list[tuple[float, float]]] = net_targets,
                    cx_w: float = wx,
                    cy_w: float = wy,
                ) -> float:
                    total_d = 0.0
                    for p in pads_list:
                        pn = _net(p)
                        tpts = targets_map.get(pn)
                        if not tpts:
                            continue
                        pb = pad_world_bbox(p, cx_w, cy_w, cand_ang)
                        pcx, pcy = (pb[0] + pb[2]) / 2.0, (pb[1] + pb[3]) / 2.0
                        w_net = 1.0 if pn.upper() in ("GND", "AGND", "DGND", "PGND", "VSS") else 1.5
                        total_d += w_net * min(
                            math.hypot(pcx - ax_p, pcy - ay_p) for ax_p, ay_p in tpts
                        )
                    return total_d

                c_orig = _orientation_cost(new_ang)
                c_flip = _orientation_cost((new_ang + 180.0) % 360.0)
                if c_flip + 4.0 < c_orig:
                    new_ang = (new_ang + 180.0) % 360.0
                    pin_flipped_180 = True

            inherited_poses[tdes] = (round(wx, 2), round(wy, 2), round(new_ang, 1))
            used_targets.add(tdes)
            mappings.append(
                dict(
                    target=tdes,
                    ref=str(rc["des"]),
                    anchor=t_anchor_des,
                    ref_anchor=r_anchor_des,
                    matched_anchor_pins=list(signature[-1]),
                    ref_dist_mm=round(dmm, 2),
                    local_offset_mm=[round(lx * mil_mm, 2), round(ly * mil_mm, 2)],
                    rel_rot_deg=round(rel_rot, 1),
                    pin_flipped_180=pin_flipped_180,
                    inherited_pose=[round(wx, 2), round(wy, 2), round(new_ang, 1)],
                )
            )

    return dict(
        mode="LAYOUT_ONLY_RIGID_INHERIT",
        inherited_count=len(inherited_poses),
        inherited_poses=inherited_poses,
        mappings=mappings,
        skipped=skipped,
    )


def discover(
    root: Path,
    board: Row,
    graph: c.UnifiedCircuitGraph,
    *,
    excluded: set[tuple[str, int]] | None = None,
) -> tuple[Row, dict[str, Row]]:
    """只使用本次图板与已验包的最新母版，检索不读历史工程或缓存的匹配结论。"""
    materials = {(p.get("mpn") or "", p.get("val") or "") for p in board["components"]}
    try:
        cards, rejected = layout_templates(root, materials)
    except (OSError, ValueError):
        return {"status": "REVIEW", "reason": "本地母版库不可读取", "matches": []}, {}
    matches = []
    index = {}
    for card in cards:
        module = card["module_id"]
        if excluded and (module, card["revision"]) in excluded:
            continue
        index[module] = card
        for candidate in match_layout(card, board, graph, allow_separate=True):
            matches.append(
                dict(
                    candidate,
                    module_id=module,
                    revision=card["revision"],
                    name=card["name"],
                    card_digest=card["card_digest"],
                    project_origin=card.get("project_origin"),
                    electrically_verified=card["electrically_verified"],
                )
            )
    owners = Counter(
        d for row in matches if row["status"] == "MATCHED" for d in row["mapping"].values()
    )
    for row in matches:
        if any(owners[d] > 1 for d in row["mapping"].values()):
            row.update(status="REVIEW", reason="同一目标有多个母版或归属候选，保留独立布局")
    status = (
        "MATCHED"
        if any(r["status"] == "MATCHED" for r in matches)
        else ("REVIEW" if matches or rejected else "NO_MATCH")
    )
    return dict(
        status=status,
        source_sha256=board["archive_sha256"],
        mode="LAYOUT_ONLY",
        matches=matches,
        rejected=rejected,
    ), index


def brief(report: Row) -> Row:
    """摘要保留自动采用、局部适配与跳过原因。精确映射和来源摘要留在完整结果。"""
    items = [
        {
            k: r[k]
            for k in (
                "module_id",
                "revision",
                "anchor",
                "status",
                "members",
                "separate",
                "reason",
                "max_shift_mil",
            )
            if k in r
        }
        for r in report["matches"][:12]
    ]
    origins = {
        r["module_id"]: r["project_origin"]["project"]
        for r in report["matches"]
        if r.get("project_origin")
    }
    return dict(
        status=report["status"],
        mode="LAYOUT_ONLY",
        count=len(report["matches"]),
        matches=items,
        rejected_count=len(report.get("rejected", [])),
        **({"projects": origins} if origins else {}),
        **({"reason": report["reason"]} if "reason" in report else {}),
    )


def _fit(
    board: Row,
    options: Row,
    occupied: Poses,
    card: Row,
    match: Row,
    pose: list[float],
    current: Poses | None = None,
) -> dict[str, list[float]] | None:
    """先修复历史间距，再整组避开已确定的器件。只为未给定位姿的核心选择方向。"""
    margin = options.get("board_margin_mil", 25.0)
    gap = options.get("min_clearance_mil", 20.0)
    limit = options.get("max_draft_shift_mil", 100.0)
    advisory = options.get("design_policy") == "advisory"
    solver = ConstraintSolver(board, [], occupied, margin, gap, advisory=advisory)
    anchor = match["anchor"]
    best: Poses | None = None
    best_score = math.inf
    baseline = {**current, **occupied} if current else {}
    if baseline:
        length = max(1.0, compute_generic_hpwl(board, baseline)[0])
        crosses = max(1, compute_ratsnest_crossings(board, baseline)["total_crossings"])
    for rotation in (0, -90, 90, 180):
        group = place_layout(card, match, [pose[0], pose[1], pose[2] + rotation])
        core = group[anchor]
        # 整组平移再落到四位小数网格，接触边界留一格，最终仍按原门限复核。
        local = ConstraintSolver(
            board,
            [],
            {anchor: (core[0], core[1], core[2])},
            margin,
            gap + 0.0001,
            advisory=advisory,
        )
        if local.legalize(group, limit)["blockers"]:
            continue
        moved = (
            solver._nearest(local.placed, occupied, max_shift=limit) if occupied else local.placed
        )
        offsets = set()
        if moved:
            offsets.add((moved[anchor][0] - core[0], moved[anchor][1] - core[1]))
        # 原板局部复用可比较跨模块飞线。仅在容许半径内取样，不逐件打散。
        if baseline:
            offsets.update(
                (i * limit / 4, j * limit / 4)
                for i in range(-4, 5)
                for j in range(-4, 5)
                if i * i + j * j <= 16
            )
        count = 0
        for dx, dy in sorted(offsets, key=lambda p: (math.hypot(*p), p)):
            trial = {d: plan_pose((x + dx, y + dy, a)) for d, (x, y, a) in local.placed.items()}
            if solver._check(trial, occupied):
                continue
            if not baseline:
                best = trial
                break
            whole = {**baseline, **trial}
            score = (
                compute_generic_hpwl(board, whole)[0] / length
                + compute_ratsnest_crossings(board, whole)["total_crossings"] / crosses
            )
            if score < best_score:
                best_score, best = score, trial
            count += 1
            if count == 10:
                break
        if best and not baseline:
            break
    if best:
        match["anchor_shift_mil"] = round(math.dist(best[anchor][:2], pose[:2]), 4)
        return {d: list(at) for d, at in best.items()}
    return None


def generate(
    source: Path, root: Path, options: Row, report: Row, *, history_only: bool = False
) -> Row:
    """复用只产生草图。计划封存展开后的绝对位姿，签前重算不依赖未来的库状态。"""
    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.historical_assets.project_reader import read_layout_circuit

    from .initial_layout import generate_initial_layout

    if not (root / "standalone_modules").is_dir():
        if history_only:
            raise ValueError("没有可用母版库，未改排整板")
        return generate_initial_layout(source, **options)
    board = parse_layout_board(source)
    graph, _ = read_layout_circuit(source)
    summary, cards = discover(root, board, graph)
    report.update(summary)

    def solve(settings: Row) -> Row:
        trial = generate_initial_layout(source, **settings)
        if (
            trial["archive_sha256"] != board["archive_sha256"]
            or trial["pcb_doc_uuid"] != board["pcb_doc_uuid"]
        ):
            raise ValueError("历史布局检索期间目标工程或主板已改变")
        return trial

    drafts = dict(options.get("draft_poses") or {})
    fixed = set(options.get("fixed_designators") or ())
    parts = {p["des"]: p for p in board["components"]}
    fixed.update(d for d, p in parts.items() if p.get("locked"))
    if history_only:
        if drafts or any(
            options.get(k)
            for k in ("layout_constraints", "zone_hints", "edge_preferences", "compact_outline")
        ):
            raise ValueError("仅复用布局不接受改排整板的草图或约束")
        eligible = set()
        for match in report["matches"]:
            if match["status"] == "MATCHED":
                group_members = set(match["mapping"].values()) - set(match.get("separate", ()))
                if not group_members & fixed:
                    eligible.update(group_members)
        if not eligible:
            raise ValueError("没有可唯一匹配的可移动模块，未改排整板")
        fixed.update(parts.keys() - eligible)
        options = dict(options, fixed_designators=sorted(fixed))
    occupied: Poses = {d: (p["x"], p["y"], p["ang"]) for d, p in parts.items() if d in fixed}
    current: Poses = (
        {d: (p["x"], p["y"], p["ang"]) for d, p in parts.items()} if history_only else {}
    )
    outline = board["outline"]
    proposed: list[tuple[Row, dict[str, list[float]]]] = []
    fallback = None
    for match in report["matches"]:
        if match["status"] != "MATCHED":
            continue
        anchor = match["anchor"]
        members = set(match["mapping"].values()) - set(match.get("separate", ()))
        match["members"] = sorted(members)
        if members & fixed or (members - {anchor}) & drafts.keys():
            match.update(status="SKIPPED", reason="保留固定件、显式草图或同族展开结果")
            continue
        pose = drafts.get(anchor)
        if pose is None:
            part = parts[anchor]
            if (
                outline["min_x"] <= part["x"] <= outline["max_x"]
                and outline["min_y"] <= part["y"] <= outline["max_y"]
            ):
                pose = [part["x"], part["y"], part["ang"]]
            else:
                # 从全板规划拿落点，绝不沿用历史板的绝对坐标。
                if fallback is None:
                    fallback = solve(options)
                pose = fallback["draft_poses"].get(anchor)
        if not pose:
            match.update(status="REVIEW", reason="没有有效板内锚点，可提供核心的绝对草图")
            continue
        card = cards[match["module_id"]]
        group = place_layout(card, match, list(pose))
        if group.keys() != members or not members <= parts.keys():
            raise ValueError("历史布局位号集合与现有匹配不符")
        if anchor in drafts:
            group[anchor] = drafts[anchor]
            fitted = group
        else:
            fitted = _fit(board, options, occupied, card, match, list(pose), current) or group
            group = place_layout(card, match, fitted[anchor])
        occupied.update({d: (x, y, a) for d, (x, y, a) in fitted.items()})
        drafts.update(fitted)
        proposed.append((match, group))
    if proposed:
        trial = solve(dict(options, draft_poses=drafts, ownership_policy="bounded"))
        if trial["feasible"]:
            if history_only and any(
                list(plan_pose((parts[d]["x"], parts[d]["y"], parts[d]["ang"])))
                != trial["draft_poses"][d]
                for d in fixed
            ):
                raise ValueError("仅复用布局发生范围外移动")
            for match, group in proposed:
                shifts = [
                    math.dist(pose[:2], trial["draft_poses"][d][:2]) for d, pose in group.items()
                ]
                adjusted = max(shifts) > 0.0001 or any(
                    abs(math.remainder(trial["draft_poses"][d][2] - pose[2], 360)) > 0.0001
                    for d, pose in group.items()
                )
                match.update(
                    status="ADAPTED" if adjusted else "REUSED",
                    max_shift_mil=round(max(shifts), 4),
                    requested_poses=group,
                    reason="复用后经整板约束调整" if adjusted else "相对布局已保留",
                )
            report["status"] = "APPLIED_TO_DRAFT"
            return trial
        report["status"] = "FALLBACK"
        report["blockers"] = trial["blocking_reasons"][:6]
        if history_only:
            report["status"] = "NOT_APPLIED"
            for match, _ in proposed:
                match.update(status="SKIPPED", reason="历史草图未通过整板复核，未改排其他器件")
            return trial
        for match, _ in proposed:
            match.update(status="SKIPPED", reason="历史草图未通过整板复核，改用常规布局")
    if history_only:
        raise ValueError("没有可定位的匹配模块，未改排整板")
    return fallback if fallback is not None else solve(options)
