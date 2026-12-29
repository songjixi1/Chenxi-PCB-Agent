"""未布线板本地试布。方案和引擎配置分离，完整几何只保存在本机。"""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .trial_board import build_board
from .trial_corners import bevel_paths, corner_stats
from .trial_engine import SCHEMA, compact, run_engine, save_json
from .trial_map import render_trials
from .trial_pour import plane_board, pour_routes, protect_pads, signal_board
from .trial_source import audit_pose, comparison_id, read_trial_board
from .trial_stitch import stitch_ground
from .trial_verify import verify_routes

Row = dict[str, Any]
DEFAULT_RULES = {
    "width_mil": 8,
    "clearance_mil": 6,
    "edge_mil": 12,
    "via_d_mil": 24,
    "via_drill_mil": 12,
    "hole_clearance_mil": 8,
    "hole_to_hole_mil": 10,
    "net_rules": {},
}
DEFAULT_BUDGET = {"grid_mil": 3, "seconds": 120, "rounds": 50, "patience": 24}


def _keys(obj: Row, allowed: set[str]) -> None:
    if not isinstance(obj, dict) or obj.keys() - allowed:
        raise ValueError(f"试布参数无效或含未支持的字段，只接受 {sorted(allowed)}")


def _names(value: Any) -> set[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError("固定项、重点网和可调位号须分别指定字符串数组")
    return set(value)


def _check_size(board: Row, budget: Row) -> None:
    points = board["outline"][0]
    xs, ys = zip(*points, strict=True)
    grid = budget["grid_mil"] * 0.0254
    cells = (1 + (max(xs) - min(xs)) / grid) * (1 + (max(ys) - min(ys)) / grid)
    if cells > 4000000 or len(board["pads"]) > 4000:
        raise ValueError("网格或焊盘超出本地试布预算，改粗网格或缩小范围")


def _hotspots(data: Row, board: Row) -> list[Row]:
    """争用是协商过程记录，不作为最终违规。"""
    zones: dict[tuple[str, float, float], Row] = {}
    for layer, x, y, net, hits in data["meta"].get("hot", []):
        if (
            layer not in board["layers"]
            or net not in board["nets"]
            or not math.isfinite(x)
            or not math.isfinite(y)
            or int(hits) < 0
        ):
            raise ValueError("热点字段无效")
        z = zones.setdefault((layer, x, y), {"layer": layer, "mm": [x, y], "nets": [], "hits": 0})
        if net not in z["nets"]:
            z["nets"].append(net)
        z["hits"] += int(hits)
    found = sorted(zones.values(), key=lambda h: -h["hits"])[:10]
    for z in found:
        near = sorted(
            (p for p in board["pads"] if z["layer"] in p["shapes"]),
            key=lambda p: math.dist(z["mm"], p["at"]),
        )
        z["near"] = list(dict.fromkeys(p["ref"] for p in near if math.dist(z["mm"], p["at"]) <= 5))[
            :5
        ]
    return found


def _distances(board: Row, pairs: list[Any]) -> Row:
    """显式指定的同网两脚中心距，不能当成实际走线长度。"""
    distances: Row = {}
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]:
            raise ValueError("重点脚对须为两个不同的位号.脚号")
        pins = []
        for name in pair:
            matches = [p for p in board["pads"] if f"{p['ref']}.{p['num']}" == name]
            if len(matches) != 1:
                raise ValueError(f"脚号缺失或不唯一 {name}")
            pins.append(matches[0])
        if not pins[0]["net"] or pins[0]["net"] != pins[1]["net"]:
            raise ValueError("重点脚对没有明确的同网连接")
        distances["→".join(pair)] = round(math.dist(pins[0]["at"], pins[1]["at"]), 3)
    return distances


def _brief(case: Row) -> Row:
    result = case["report"]
    islands = []
    for n in result["unconnected"][:3]:
        ends = sorted(result["per_net"][n]["isolated"], key=lambda x: x["group_size"])
        islands.append([n, [v["pin"] for v in ends[:2]]])
    value = {
        "name": case["name"],
        "connected": [result["connected_nets"], result["total_nets"]],
        "open": islands,
        "violations": result["violations"],
        "mm": round(result["length_mm"], 2),
        "vias": result["vias"],
        "corners": case["corners"],
        "stitched": case.get("stitched", 0),
        "layout_warnings": case["layout"]["hard_failure_reasons"][:3],
    }
    if "pour" in case:
        zone = case["pour"]
        counts = zone["pad_groups"]
        diagnostic: Row = {
            "net": zone["net"],
            "largest": [counts[0], sum(counts)],
            "groups": len(counts),
            "mm": round(result["per_net"][zone["net"]]["length_mm"], 2),
            "vias": zone["vias"],
            "pct": [
                round(100 * zone["areas_mm2"][layer] / zone["board_mm2"], 1)
                for layer in ("Top", "Bottom")
            ],
        }
        if zone.get("kelvin_guards"):
            diagnostic["kelvin_guards"] = len(zone["kelvin_guards"])
            diagnostic["kelvin_added"] = zone["kelvin_added"]
        value["pour"] = diagnostic
        if zone.get("reference_gaps"):
            gap = zone["reference_gaps"][0]
            diagnostic["outside_mm"] = [gap["net"], gap["outside_mm"], gap["projection_mm"]]
    if case.get("engine_open"):
        value["engine_open"] = case["engine_open"][:3]
    if case.get("pad_mm"):
        value["pad_mm"] = case["pad_mm"]
    if case["timeout"] or case["stalled"]:
        value["stop"] = "超时" if case["timeout"] else "停滞"
    if case["replayed"]:
        value["replay"] = True
    if result["violations"]:
        value["conflicts"] = result["violation_nets"][:4]
    if case["hotspots"]:
        z = case["hotspots"][0]
        value["peak"] = [z["layer"], *z["mm"], z["near"][:3], z["nets"][:3]]
    return value


def difference(base: Row, other: Row, watch: set[str]) -> Row:
    """按同网实际连通状态给出代价。缺网、超时等不能解释为总长改进。"""
    a, b = base["report"], other["report"]
    if base["timeout"] or other["timeout"] or base["engine"] != other["engine"]:
        return {"comparable": False, "reason": "超时或引擎不同"}
    if set(a["per_net"]) != set(b["per_net"]):
        raise ValueError("网络集合不同，拒绝直接比较")
    changes = []
    for n in a["per_net"]:
        before, after = a["per_net"][n], b["per_net"][n]
        dl = round(after["length_mm"] - before["length_mm"], 3)
        dv = after["vias"] - before["vias"]
        if dl or dv or before["connected"] != after["connected"]:
            changes.append(
                {"net": n, "mm": dl, "vias": dv, "both": before["connected"] and after["connected"]}
            )
    risks = [
        c for c in changes if c["net"] in watch and c["both"] and (c["vias"] > 0 or c["mm"] > 0.2)
    ]
    risks.sort(key=lambda x: (x["both"], -x["vias"], -x["mm"]))
    good = not (
        a["unconnected"]
        or b["unconnected"]
        or a["violations"]
        or b["violations"]
        or base.get("engine_open")
        or other.get("engine_open")
        or base["stalled"]
        or other["stalled"]
    )
    return {
        "comparable": good,
        "delta_mm": round(b["length_mm"] - a["length_mm"], 3) if good else None,
        "delta_vias": b["vias"] - a["vias"] if good else None,
        "watch_regressions": risks,
        "changes": changes,
    }


def _finish_angles(board: Row, paths: Row, protect: bool) -> tuple[Row, Row]:
    """先验原轨迹，再验切角输出。不能通过切角掩盖引擎违规或改变网络分组。"""
    before = verify_routes(board, paths, protect_smd=protect)
    if before["violations"]:
        return paths, corner_stats(paths)
    candidate, stats = bevel_paths(board, paths)
    if not stats["beveled"]:
        return paths, stats
    after = verify_routes(board, candidate, protect_smd=protect)

    def groups(report: Row) -> Row:
        return {n: {frozenset(g) for g in r["groups"]} for n, r in report["per_net"].items()}

    if after["violations"] or groups(before) != groups(after):
        return paths, corner_stats(paths)
    return candidate, stats


def _trial_bridges(path: Path, board: Row, plan: Row | None) -> Row:
    """工作台复用已绑定的图板分析，独立 CLI 从同一归档读取管脚证据。"""
    keys = ("bridge_legs", "kelvin_pairs", "bridge_warnings", "blocked_pour_nets")
    if plan is not None and all(k in plan for k in keys):
        return {k: plan[k] for k in keys}
    from ..workbench.bridge_paths import bridge_paths
    from ..workbench.sense_taps import _shunt

    if not any(
        _shunt(str(c.get("val") or c.get("value") or "")) for c in board.get("components", [])
    ):
        return {k: [] for k in keys}
    from ..workbench.geometry import read_views

    current = read_views(path)
    if current["baseline"] != board["archive_sha256"] or current["pcb_id"] != board["pcb_doc_uuid"]:
        raise ValueError("试铺与开尔文取样检查的来源不一致，请刷新后再试")
    return bridge_paths(current["views"][0], current["power"])


def run_trials(
    request: Row,
    profile: Row,
    output: Path,
    *,
    on_stage: Callable[[str], None] | None = None,
    on_batch: Callable[[Row], None] | None = None,
    expected_source: tuple[str, str] | None = None,
    sense_taps: dict[str, list[str]] | None = None,
    bridge_plan: Row | None = None,
) -> Row:
    if output.suffix.lower() != ".json" or output.exists():
        raise ValueError("请使用尚不存在的 .json 输出文件")
    _keys(
        request,
        {
            "archive",
            "rules",
            "budget",
            "watch_nets",
            "fixed",
            "cases",
            "pairs",
            "pour",
            "ground_plane",
            "priority_groups",
            "power_nets",
            "protect_smd",
        },
    )
    _keys(request.get("budget", {}), set(DEFAULT_BUDGET))
    _keys(request.get("rules", {}), set(DEFAULT_RULES))
    rules = {**DEFAULT_RULES, **request.get("rules", {})}
    budget = {**DEFAULT_BUDGET, **request.get("budget", {})}
    for field, limit in (("grid_mil", 50), ("seconds", 600), ("rounds", 200), ("patience", 200)):
        n = budget[field]
        if type(n) is not int or not 1 <= n <= limit:
            raise ValueError(f"{field} 需要 1 至 {limit} 的整数")
    pouring = "pour" in request
    ground = request.get("ground_plane", not pouring)
    if type(ground) is not bool or (ground and pouring):
        raise ValueError("ground_plane 应为布尔值，默认地网试铺与显式 pour 不能同时启用")
    protect = request.get("protect_smd", pouring or ground)
    if not isinstance(protect, bool) or pouring and not protect:
        raise ValueError("protect_smd 必须为布尔值，双面试铺时必须开启贴片焊盘过孔保护")
    spec = request.get("pour", {})
    if pouring and profile.get("engine") == "process" and profile.get("supports_pours") is not True:
        raise ValueError("外部引擎须显式声明 supports_pours 并支持双面铺铜输入")
    pairs = request.get("pairs", [])
    if not isinstance(pairs, list) or len(pairs) > 8:
        raise ValueError("重点脚对最多八组")
    variants = request.get("cases", [{"name": "原布局"}])
    if not isinstance(variants, list) or not 1 <= len(variants) <= 3:
        raise ValueError("一次试布限 1 至 3 案")
    fixed = _names(request.get("fixed", []))
    watch = _names(request.get("watch_nets", []))
    priority = request.get("priority_groups", [])
    power_nets = _names(request.get("power_nets", []))
    if not isinstance(priority, list):
        raise ValueError("布线优先级须为按先后排列的网络分组")
    ordered = [n for group in priority for n in sorted(_names(group))]
    if len(set(ordered)) != sum(len(g) for g in priority) or any(not g for g in priority):
        raise ValueError("优先级分组不能为空或包含重复网络")
    archives: list[Path] = []
    names: set[str] = set()
    for option in variants:
        _keys(option, {"name", "archive", "poses", "labels", "reuse"})
        name = option["name"]
        if not isinstance(name, str) or not name.strip() or len(name) > 48 or name in names:
            raise ValueError("请提供简短且不同的方案名")
        path = Path(option.get("archive") or request["archive"]).resolve(strict=True)
        names.add(name)
        archives.append(path)
        if path.suffix.lower() == ".eprj3" and output.resolve().is_relative_to(path.parent):
            raise ValueError("试布输出必须放在工程目录外")
    folder = output.with_suffix(".trial")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8", newline="\n") as receipt:
        boards: dict[Path, Row] = {}
        bridges: dict[Path, Row] = {}
        planned: list[Row] = []
        identity = None
        for option, path in zip(variants, archives, strict=True):
            name = option["name"]
            if path not in boards:
                boards[path] = read_trial_board(path)
                bridges[path] = _trial_bridges(path, boards[path], bridge_plan)
            board = boards[path]
            if (
                expected_source
                and (board["archive_sha256"], board["pcb_doc_uuid"]) != expected_source
            ):
                raise ValueError("磁盘工程或主板已改变，请重新读取后再试布")
            key = comparison_id(board, fixed)
            if identity is not None and key != identity:
                raise ValueError("板框、物料、焊盘、板面、固定项或端点不一致，不能同组试布")
            identity = key
            poses = option.get("poses", {})
            if not isinstance(poses, dict):
                raise ValueError("poses 应为位号到绝对位姿的映射")
            geom = build_board(board, poses, rules)
            bridge = bridges[path]
            if bridge["kelvin_pairs"]:
                geom["kelvin_pairs"] = bridge["kelvin_pairs"]
            if bridge_plan is None and bridge["bridge_legs"]:
                # 独立 CLI 也采用功率段的试布下限，用户指定更宽时保留，不据此承诺载流。
                from ..workbench.route_rules import _DEFAULTS

                for leg in bridge["bridge_legs"]:
                    for field in ("phase_net", "shunt_net", "rail"):
                        rule = geom["nets"][leg[field]]
                        rule["width"] = max(rule["width"], _DEFAULTS["功率路径"][1] * 0.0254)
            bridge["bridge_power_width_mil"] = {
                leg[field]: round(geom["nets"][leg[field]]["width"] / 0.0254, 3)
                for leg in bridge["bridge_legs"]
                for field in ("phase_net", "shunt_net", "rail")
            }
            if profile["engine"] == "grid" and sense_taps:
                for net, pins in sense_taps.items():
                    rule = geom["nets"][net]
                    minimum = max(
                        geom["rules"].get("min_track", 0), geom["rules"].get("min_connection", 0)
                    )
                    tap_width = max(8 * 0.0254, minimum)
                    if rule["width"] > tap_width:
                        rule.update(tap_pins=pins, tap_width=tap_width)
            if profile["engine"] != "grid" and (
                geom.get("keepouts") or any(p.get("drill_shape") for p in geom["pads"])
            ):
                raise ValueError("存在原始铜禁区或异形槽孔，本次请使用兼容这些约束的内置 Grid")
            if ground and not planned and sum(p["net"] == "GND" for p in geom["pads"]) >= 2:
                if not protect:
                    raise ValueError("GND 试铺要求 protect_smd=true")
                pouring = True
                spec = dict(
                    net="GND",
                    min_width_mil=rules["net_rules"]
                    .get("GND", {})
                    .get("width_mil", rules["width_mil"]),
                )
            _check_size(geom, budget)
            if (
                pouring
                and isinstance(spec, dict)
                and spec.get("net") in bridge["blocked_pour_nets"]
            ):
                raise ValueError(f"{spec['net']} 的开尔文取样尚未核清，暂停该网试铺")
            if (watch | set(rules["net_rules"]) | set(ordered) | power_nets) - set(geom["nets"]):
                raise ValueError("重点网或线宽规则包含未知网络，请核对大小写")
            four = len(geom["layers"]) == 4
            if four:
                if not (ground and pouring and profile["engine"] == "grid"):
                    raise ValueError("四层只支持内置 Grid，需明确的多端 GND 作 L2 参考面")
                if not power_nets or "GND" in power_nets:
                    raise ValueError("请用 power_nets 指定 L3 的直流电源网，不含 GND")
            elif power_nets:
                raise ValueError("仅四层试布需要指定 L3 电源网")
            layout = audit_pose(board, poses, fixed, _names(option.get("labels", [])))
            planned.append(
                {
                    "name": name,
                    **bridge,
                    "trial_notes": geom.get("trial_notes", []),
                    "fixed_overhang": geom.get("fixed_overhang", []),
                    "board": geom,
                    "engine_board": dict(protect_pads(geom), power_nets=sorted(power_nets))
                    if four
                    else signal_board(geom, spec)
                    if pouring and ground
                    else plane_board(geom, spec)
                    if pouring
                    else protect_pads(geom)
                    if protect
                    else geom,
                    "pad_mm": _distances(geom, pairs),
                    "layout": layout,
                    "poses": poses,
                    "source_sha256": board["archive_sha256"],
                    "pcb": board["pcb_doc_uuid"],
                }
            )
        folder.mkdir(exist_ok=False, parents=True)
        show = []
        for index, case in enumerate(planned):
            target = folder / str(index)
            four = len(case["board"]["layers"]) == 4
            case["layers"] = case["board"]["layers"]
            if priority and profile["engine"] in {"grid", "process"}:
                board_input = case["engine_board"]
                active = [[n for n in group if n in board_input["nets"]] for group in priority]
                case["engine_board"] = dict(board_input, priority_groups=[g for g in active if g])
            reuse = variants[index].get("reuse")
            if on_stage:
                on_stage("调用布线器")
            data = run_engine(
                profile,
                case.pop("engine_board"),
                budget,
                target,
                Path(reuse) if reuse else None,
                on_batch=on_batch,
            )
            paths = data["paths"]
            if on_stage:
                on_stage("核验连通与间距")
            if pouring:
                if four:
                    for track in paths["tracks"]:
                        layer, net = track["layer"], track["net"]
                        if layer == "Inner1" or (layer == "Inner2" and net not in power_nets):
                            raise ValueError("四层试布内层分工有误，L2 仅地铜，L3 仅分网电源线")
                        if (
                            layer in ("Top", "Bottom")
                            and (net == "GND" or net in power_nets)
                            and math.dist(track["a"], track["b"]) > 2.00001
                        ):
                            raise ValueError("地网或电源网外层引出超过 2 mm")
                if (
                    ground
                    and not four
                    and any(obj["net"] == "GND" for obj in [*paths["tracks"], *paths["vias"]])
                ):
                    raise ValueError("仅试铺 GND 时不能返回地网走线或过孔")
            paths, case["corners"] = _finish_angles(case["board"], paths, protect)
            if pouring:
                paths, report, case["pour"] = pour_routes(case["board"], paths, spec, watch)
                if case["pour"].get("kelvin_added"):
                    case["corners"] = corner_stats(paths)
                if ground and not four:
                    initial = len(paths["vias"])
                    added = case["pour"].get("kelvin_added")
                    paths, report, case["pour"] = stitch_ground(
                        case["board"], paths, spec, watch, report, case["pour"]
                    )
                    if added:
                        case["pour"]["kelvin_added"] = added
                    case["stitched"] = len(paths["vias"]) - initial
                save_json(target / "fills.json", paths["fills"])
            else:
                report = verify_routes(case["board"], paths, protect_smd=protect)
            if pouring and paths.get("unrouted"):
                # 引擎未布出的支路与实心铺铜可能有不同结论，保留两种证据。
                missed = paths["unrouted"]
                if not isinstance(missed, list):
                    raise ValueError("外部引擎的未连通清单须为列表")
                case["engine_open"] = [
                    [str(item.get("net", "?"))[:80], [str(pin)[:64] for pin in item["pads"][:3]]]
                    if isinstance(item, dict) and isinstance(item.get("pads"), list)
                    else [str(item)[:96], []]
                    for item in missed[:8]
                ]
            if not report["total_nets"]:
                raise ValueError("无多端网络，不能评价可布通性")
            widths: dict[str, list[str]] = {}
            for n, override in rules["net_rules"].items():
                widths.setdefault(str(override.get("width_mil", rules["width_mil"])), []).append(n)
            overview = " · ".join(
                f"{w} mil {' / '.join(names[:4])}{' 等' if len(names) > 4 else ''}"
                for w, names in widths.items()
            )
            if pouring:
                area = "L2" if four else "双面"
                overview += (
                    f" · {spec['net']} {area}直连试铺 · 最小铜宽设定 {spec['min_width_mil']} mil"
                )
            if protect:
                overview += " · 过孔避开贴片焊盘"
            overview += f" · 过孔外径/钻径 {rules['via_d_mil']}/{rules['via_drill_mil']} mil"
            if case["bridge_power_width_mil"]:
                lower = min(case["bridge_power_width_mil"].values())
                overview += f" · 分立桥功率段最小试布宽度 {lower:g} mil，载流待核"
            if case.get("pour", {}).get("kelvin_guards"):
                overview += f" · 同网试铺已避让 {len(case['pour']['kelvin_guards'])} 条取样支路"
            if case.get("stitched"):
                overview += f" · 接地缝合孔 {case['stitched']}"
            if case["corners"]["remaining"] or case["corners"]["other"]:
                overview += " · 存在残余直角或其他角度，待核"
            stacking = "四层 · L1/L4 信号与短引出 · L2 地铜 · L3 电源走线" if four else "双层"
            case.update(
                conditions=f"{data['engine']['name']} · {stacking} · 网格 {budget['grid_mil']} mil · 默认线宽 {rules['width_mil']} mil · 默认净距 {rules['clearance_mil']} mil　{overview}",
                paths=paths,
                report=report,
                engine=data["engine"],
                input_id=data["id"],
                elapsed_s=data["elapsed_s"],
                timeout=data["meta"]["timeout"],
                stalled=data["meta"].get("stalled", False),
                replayed=data["replayed"],
                hotspots=_hotspots(data, case["board"]),
                sequence=data["meta"].get("sequence", []) if profile["engine"] == "grid" else [],
            )
            save_json(target / "verify.json", report)
            save_json(
                target / "preview.json",
                dict(id=data["id"], paths={k: paths[k] for k in ("tracks", "vias")}),
            )
            brief = _brief(case)
            if index:
                diff = difference(planned[0], case, watch or set(report["per_net"]))
                case["comparison"] = diff
                brief["delta"] = (
                    [diff["delta_mm"], diff["delta_vias"]]
                    if diff["comparable"]
                    else "有未完成或冲突，仅诊断"
                )
                risks = diff.get("watch_regressions", [])
                brief["watch_risks"] = [
                    len(risks),
                    *[[x["net"], x["mm"], x["vias"]] for x in risks[:3]],
                ]
            show.append(brief)
        (folder / "view.html").write_text(render_trials(planned), encoding="utf-8")
        short = {
            "mode": (
                "四层 L2 地铜、L3 分网电源试布，未写铜，非原生 DRC"
                if four
                else "双面直连试铺，未写铜，非原生 DRC"
                if pouring
                else "仅离线试布，未写铜，非原生 DRC"
            ),
            "cases": show,
            "file": str(output),
        }
        detail = []
        for i, case in enumerate(planned):
            item = {k: v for k, v in case.items() if k not in {"board", "paths"}}
            item["artifacts"] = str(folder / str(i))
            detail.append(item)
        report_data = {
            "schema": SCHEMA,
            "brief": short,
            "rules": rules,
            **({"pour": spec} if pouring else {}),
            **({"protect_smd": True} if protect else {}),
            "budget": budget,
            "ground_plane": ground,
            "priority_groups": priority,
            "power_nets": sorted(power_nets),
            "sense_taps": sense_taps if profile["engine"] == "grid" else {},
            "fixed": sorted(fixed),
            "watch_nets": sorted(watch),
            "identity": identity,
            "cases": detail,
            "view": str(folder / "view.html"),
        }
        receipt.write(compact(report_data) + "\n")
    return short
