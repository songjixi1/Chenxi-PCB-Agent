"""把已确认的历史图页、实板位姿与后续安装版动作接起来。"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from .local_design import record
from .local_skill import Row, get


def proven_aliases(circuit: Any, partitions: dict[Any, Any], board: Row) -> dict[str, str]:
    """只接受短接符号所在连通分量，且该分量全部引脚与 PCB 唯一网严格相同。"""
    ties = {circuit.root(key) for key in circuit.short_nodes}
    endpoints: dict[str, set[tuple[str, str]]] = {}
    for part in board["components"]:
        for pin, net in part["pin_nets"].items():
            if net:
                endpoints.setdefault(net.upper(), set()).add((part["des"], pin))
    aliases: dict[str, str] = {}
    for pin, (group, _, names) in partitions.items():
        if len(names) < 2 or circuit.root(pin) not in ties:
            continue
        matches = [n for n in names if endpoints.get(n) == group]
        if len(matches) != 1 or any(n in endpoints and n not in matches for n in names):
            raise ValueError(f"短接两侧的图板端点不相等，禁止合并：{names}")
        for n in names:
            if n != matches[0]:
                aliases[n] = matches[0]
    return aliases


def register_extraction(home: Path, result: Row, data: Row) -> None:
    if not result.get("ok") or not result.get("layout_evidence") or not data.get("save_card"):
        return
    from .module_catalog import save_card

    try:
        card = save_card(home, result, data)
        if not card:
            raise ValueError("缺少可收录的来源或图板证据")
        result["card"] = {k: card[k] for k in ("id", "revision", "title", "status")}
    except (ValueError, OSError) as exc:
        result["card_error"] = f"派生成功，保存模块失败：{exc}"


def search_cards(home: Path, data: Row) -> Row | None:
    """明确指定卡片时只匹配本库，不允许同名替换。"""
    key = str(data.get("card_id", data.get("query")) or "").strip()
    if "card_id" in data and not re.fullmatch("card-[a-z0-9-]+", key):
        return dict(status="NO_MATCH", candidates=[], reason="卡片编号无效，请检查当前绑定库")
    if (
        data.get("source")
        or data.get("archive")
        or data.get("source_project")
        or not re.fullmatch("card-[a-z0-9-]+", key)
    ):
        return None
    from .module_catalog import list_cards

    choices = [card for card in list_cards(home, render=False) if card["id"] == key]
    if len(choices) != 1:
        return dict(status="NO_MATCH", candidates=[], reason="当前绑定库中没有唯一对应卡片")
    c = choices[0]
    result = card_candidate(c)
    # 通过卡号指定母版时同样核对用户传入的目标上限，不能绕开工况冲突。
    required = data.get("conditions")
    if not isinstance(required, dict):
        required = data.get("operating_conditions")
    if isinstance(required, dict) and required:
        from .reuse_conditions import evaluate_conditions

        grade, reasons, gaps = evaluate_conditions(
            "",
            [str(x) for x in c.get("applicable_conditions", [])],
            required,
            has_topology_proof=c.get("source_type") == "STANDALONE",
        )
        result.update(suitability=grade, evaluation_reasons=reasons, differences=gaps)
    status = "INCOMPATIBLE" if result["suitability"] == "INCOMPATIBLE" else "FOUND"
    return dict(status=status, source_priority="CATALOG", candidates=[result])


def card_candidate(card: Row) -> Row:
    candidate: Row = {
        k: card[k]
        for k in (
            "id",
            "title",
            "description",
            "members",
            "mpns",
            "ports",
            "source_name",
            "source_type",
            "source_project",
            "page",
            "library_id",
            "revision",
            "module_id",
            "source_sha256",
            "anchor",
            "missing_materials",
            "material_proposals",
            "reuse_constraints",
            "constraints_stale",
        )
        if k in card
    }
    candidate.update(
        candidate_id=card["id"], suitability="REFERENCE_ONLY", catalog_status=card["status"]
    )
    if candidate["source_type"] == "STANDALONE":
        candidate["source_type"] = "STANDALONE_MASTER"
    return candidate


def from_reuse(home: Path, key: str) -> Row:
    folder = record(home, key)
    request = get(folder / "request.json")
    if request.get("action") != "reuse":
        raise ValueError("reuse_run 必须指向历史模块派生结果")
    result: Row = get(folder / "result.json")
    if not result.get("ok") or not result.get("synthesize_blueprint"):
        raise ValueError("复用蓝图未通过，先补全器件、端口和未决证据")
    # 已派生的蓝图也要尊重当前库和回收站。旧回执从原检索记录还原来源，不凭标题重选。
    from .catalog_notes import require_active
    from .local_library import _indexed_reuse

    args = request.get("arguments") or {}
    selected = result.get("source_reference") or args.get("candidate")
    if not selected and args.get("index_run"):
        selected = _indexed_reuse(home, args).get("candidate")
    if not selected and args.get("card_id"):
        match = search_cards(home, {"card_id": args["card_id"]})
        if not match or len(match["candidates"]) != 1:
            raise ValueError("原复用卡已变化或移入回收站，请重新核对")
        selected = match["candidates"][0]
    if selected:
        require_active(home, selected)
    return result


def _keys(data: Row) -> list[str]:
    if "reuse_run" in data and "reuse_runs" in data:
        raise ValueError("只传 reuse_run 或 reuse_runs 之一")
    runs = data.get("reuse_runs", [data.get("reuse_run")])
    if not isinstance(runs, list) or not runs or not all(isinstance(r, str) and r for r in runs):
        raise ValueError("请指定已校验的历史模块派生记录")
    if len(set(runs)) != len(runs):
        raise ValueError("派生记录重复")
    return runs


def compose(home: Path, data: Row) -> Row:
    """复用逐脚已校验蓝图，合并多组时禁止隐式混合私有网络。"""
    if data.get("blueprint"):
        raise ValueError("手填蓝图与复用记录请分开提交")
    from .historical_source import source_fingerprint

    plans: list[Row] = []
    verified: dict[Path, str] = {}
    for key in _keys(data):
        reuse = from_reuse(home, key)
        if reuse.get("source_sha256") and reuse.get("source_library"):
            source = Path(reuse["source_library"])
            if source not in verified:
                verified[source] = source_fingerprint(source)
            if verified[source] != reuse["source_sha256"]:
                raise ValueError("历史来源已变化，请重新检索并核对派生蓝图")
        plans.append(reuse["synthesize_blueprint"])
    if len(plans) == 1:
        return plans[0]
    refs: set[str] = set()
    nets: set[str] = set()
    private: set[str] = set()
    for plan in plans:
        ids = {c["designator"] for c in plan["components"]}
        if refs & ids:
            raise ValueError(f"派生位号重复，请调整前缀：{sorted(refs & ids)}")
        refs.update(ids)
        here = {n.upper() for c in plan["components"] for n in c["pins"].values()}
        own = {n.upper() for n in plan.get("private_nets", [])}
        if (nets & own) or (private & here):
            raise ValueError("不同模块存在同名私网，请先规划端口映射")
        private.update(own)
        nets.update(here)
    return dict(
        name=" + ".join(plan["name"] for plan in plans),
        components=[c for plan in plans for c in plan["components"]],
        preserved_wires=[w for plan in plans for w in plan.get("preserved_wires", [])],
        **{
            k: sorted({n for plan in plans for n in plan.get(k, [])})
            for k in ("external_ports", "allowed_host_nets", "private_nets")
        },
    )


def merge_poses(home: Path, data: Row, components: dict[str, Row]) -> tuple[Row, list[Row]]:
    """在实板物料和逐脚连接核对通过后才能导入相对布局。"""
    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.pcb_organizer.generic_board import layout_geometry

    from .reuse_compare import footprint_review
    from .reuse_layout import placement_groups

    records = {key: from_reuse(home, key) for key in _keys(data)}
    groups = placement_groups(data, records, components)
    poses = dict(data.get("poses") or {})
    proofs: list[Row] = []
    actual_names: dict[str, set[str]] = {}
    for component in components.values():
        for name in (component.get("pin_nets") or {}).values():
            if name:
                actual_names.setdefault(name.casefold(), set()).add(name)
    expected_names: dict[str, str] = {}
    sources: dict[tuple[Path, str], Row] = {}
    for key, reuse in records.items():
        layout = reuse["layout_evidence"]
        items = {c["designator"]: c for c in reuse["synthesize_blueprint"]["components"]}
        path = Path(reuse["source_library"])
        original: Row = {}
        source_key = (path, layout["source_pcb"])
        if reuse.get("source_sha256") and not path.is_file():
            raise ValueError("历史来源不可访问，请重新检查来源路径")
        if source_key in sources:
            original = sources[source_key]
        elif path.suffix.lower() == ".epro2" and path.is_file():
            original = parse_layout_board(path)
        elif path.suffix.lower() == ".eprj3" and path.is_file():
            from .historical_source import folder_snapshot
            from .local_library import _page_source

            _, _, original = _page_source(
                folder_snapshot(path),
                reuse["source_page_uuid"],
                get(path)["profile"]["pcbs"],
                path,
            )
            if original:
                original = layout_geometry(original)
        if original and original.get("pcb_doc_uuid") != layout["source_pcb"]:
            raise ValueError("来源 PCB 已变化，请重新检索")
        if reuse.get("source_sha256") and reuse["source_sha256"] != original.get("archive_sha256"):
            raise ValueError("来源内容已变化，请重新检索并核对布局")
        sources[source_key] = original
        for ch in groups[key]:
            normalizations: list[Row] = []
            target = ch["target_poses"]
            for des, planned in target.items():
                part = components[des]
                spec = items[des]
                codes = (part.get("part_identity") or {}).get("Supplier Part", [])
                if spec.get("supplier_part") and codes:
                    equal = set(codes) == {spec["supplier_part"]}
                else:
                    equal = bool(spec.get("mpn")) and spec["mpn"] == part.get("mpn")
                if not equal or part.get("fp_reference_conflict"):
                    raise ValueError(f"{des} 目标物料不符或证据不足，请重新核对")
                actual = {str(k): n for k, n in part["pin_nets"].items() if n}
                expected = {str(k): n for k, n in spec["pins"].items() if n}
                if actual.keys() != expected.keys() or not actual:
                    raise ValueError(f"{des} 引脚网络与派生目标不符，请核对端口映射")
                for pin, name in expected.items():
                    norm = name.casefold()
                    if (
                        actual[pin].casefold() != norm
                        or len(actual_names[norm]) != 1
                        or expected_names.setdefault(norm, name) != name
                    ):
                        raise ValueError(f"{des}.{pin} 引脚网络不符或大小写有歧义，请核对端口映射")
                    if actual[pin] != name:
                        normalizations.append(
                            dict(
                                designator=des,
                                pin=pin,
                                expected_net=name,
                                actual_pcb_net=actual[pin],
                                scope="pcb",
                            )
                        )
                if des in ch["inherited_targets"] and int(part["layer"]) != planned[3]:
                    raise ValueError(f"{des} 目标板面不同，不自动翻面")
                poses[des] = planned
            review = footprint_review(original, components, ch["source_to_target"])
            if review["blockers"]:
                raise ValueError("不能直接继承布局，请核对封装：" + "、".join(review["blockers"]))
            proofs.append(
                dict(
                    **ch,
                    run=key,
                    name=(reuse.get("card") or {}).get("title") or ch["prefix"],
                    source=path.name,
                    source_board=original,
                    case_normalizations=normalizations,
                    footprint_review=review,
                    passed=False,
                )
            )
    return poses, proofs


def verify_modules(run: Path, board: Row, proofs: list[Row], verified_ok: bool) -> Row:
    from .reuse_compare import footprint_review, write_comparison

    components = {row["des"]: row for row in board["components"]}
    for group in proofs:
        # 按本组实读独立判位姿，制造层等失败只影响整体验收。
        passed = bool(group["target_poses"])
        for ref, (x, y, a, side) in group["target_poses"].items():
            part = components.get(ref)
            if not (
                part
                and math.hypot(part["x"] - x, part["y"] - y) <= 2
                and abs((part["ang"] - a + 180) % 360 - 180) <= 0.5
                and part["layer"] == side
            ):
                passed = False
        review = footprint_review(
            group.get("source_board") or {}, components, group["source_to_target"]
        )
        group["footprint_review"] = review
        group["pose_passed"] = passed
        group["footprint_passed"] = not review["blockers"]
        group["passed"] = passed and group["footprint_passed"]
    pose_ok = bool(proofs) and all(row["pose_passed"] for row in proofs)
    footprint_ok = bool(proofs) and all(row["footprint_passed"] for row in proofs)
    result: Row = dict(
        passed=verified_ok and pose_ok and footprint_ok,
        pose_passed=pose_ok,
        footprint_passed=footprint_ok,
        modules=[{k: v for k, v in row.items() if k != "source_board"} for row in proofs],
    )
    try:
        result["comparison"] = str(write_comparison(run, board, proofs))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result["render_error"] = str(exc)
    return result
