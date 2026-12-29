"""历史派生的连续调整与接网复核。保留操作来源，绝不沿用上一次的写入开关。"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from eda_agent.circuit_composer.circuit_synthesis import allowed_host_names
from eda_agent.eda_adapter import online_project as projects
from eda_agent.historical_assets.project_parser import parse_layout_board

from .local_design import record
from .local_skill import Row, get, put


def revision(home: Path, data: Row) -> Row:
    """从原始派生参数重算，允许分次补料，不把已算出的蓝图当作可信输入。"""
    key = data.get("reuse_run")
    if not key:
        return data
    previous = record(home, str(key))
    request = get(previous / "request.json")
    if request.get("action") != "reuse":
        raise ValueError("继续派生请给出原 reuse 的 run")
    result = get(previous / "result.json")
    if not all(result.get(k) for k in ("synthesize_blueprint", "source_library", "source_sha256")):
        raise ValueError("此记录没有可继续核对的历史图页")
    from .historical_source import source_fingerprint

    if source_fingerprint(Path(result["source_library"])) != result["source_sha256"]:
        raise ValueError("历史来源已变化，请重新检索并核对模块")
    args = (
        get(previous / "derivation.json")
        if (previous / "derivation.json").is_file()
        else request.get("arguments") or {}
    )
    # 来源、图页与候选绑定。移除上次的全部副作用与临时工作台上下文。
    names = {
        "card_id",
        "index_run",
        "candidate_number",
        "candidate_id",
        "candidate",
        "source",
        "source_project",
        "library_source",
        "archive",
        "library_board",
        "library_page",
        "module_name",
        "module_id",
        "library_root",
        "instances",
    }
    if any(k in data and data[k] != args.get(k) for k in names):
        raise ValueError("继续派生不能更换来源，请按新来源单独复用")
    if not any(
        args.get(k)
        for k in ("card_id", "index_run", "candidate", "source", "library_source", "archive")
    ):
        from .local_bindings import bound_library

        if Path(bound_library(home)["index"]).resolve() != Path(result["source_library"]).resolve():
            raise ValueError("绑定库已切换，请重新检索图页")
        if result.get("source_page_uuid"):
            args.setdefault("library_page", result["source_page_uuid"])
    args = {
        k: v
        for k, v in args.items()
        if not k.startswith(("_", "save_"))
        and k not in {"reuse_run", "execute", "scope", "switch_project", "switch_library"}
    }
    if data.get("scan"):
        args.pop("host_archive", None)
    if data.get("host_archive"):
        args.pop("scan", None)
    if not (data.get("scan") or data.get("host_archive")):
        if digest := (result.get("host_context") or {}).get("archive_sha256"):
            args["_expected_host"] = digest
    update = dict(data)
    if data.get("use_material_proposals"):
        args.pop("material_bindings", None)
    elif args.pop("use_material_proposals", False):
        # 原卡片的建议可能已编辑。默认延续上一次实际选中的料，按位号整项替换。
        args["material_bindings"] = {
            ref: {k: v for k, v in part.items() if k not in {"targets", "previous"}}
            for ref, part in result.get("applied_materials", {}).items()
        }
    if isinstance(data.get("material_bindings"), dict):
        update["material_bindings"] = {
            **(args.get("material_bindings") or {}),
            **data["material_bindings"],
        }
    return {**args, **update}


def _parents(home: Path, data: Row) -> list[Row]:
    from .reuse_flow import _keys

    parents = []
    for key in _keys(data):
        folder = record(home, key)
        result = get(folder / "result.json")
        # 旧回执没有单独的 host_context，宿主仍可由当时的明确请求还原。
        if not result.get("host_context"):
            args = get(folder / "request.json").get("arguments") or {}
            result["host_context"] = {k: args[k] for k in ("scan", "host_archive") if args.get(k)}
        parents.append(result)
    return parents


def _host_context(data: Row, parents: list[Row]) -> Row:
    if data.get("scan") or data.get("host_archive"):
        return data
    inherited = {(p.get("host_context") or {}).get("scan") for p in parents} - {None, ""}
    archives = {(p.get("host_context") or {}).get("host_archive") for p in parents} - {None, ""}
    digests = {(p.get("host_context") or {}).get("archive_sha256") for p in parents} - {None, ""}
    if len(inherited) + len(archives) > 1 or len(digests) > 1:
        raise ValueError("各派生记录的宿主基线不同，请提供同一个目标 scan")
    if digests:
        data = dict(data, _expected_host=next(iter(digests)))
    if inherited:
        return dict(data, scan=next(iter(inherited)))
    if archives:
        return dict(data, host_archive=next(iter(archives)))
    return data


def _check_page(target: Path, data: Row) -> None:
    """用已选工程的现有图页提前指出误填的页名，原生写入仍再次检查。"""
    name, key = data.get("page_name"), data.get("page_uuid")
    if not name and not key:
        return
    profile = get(target).get("profile") or {}
    sheets = profile.get("sheets") or {}
    if not sheets or not all(isinstance(s, dict) and s.get("title") for s in sheets.values()):
        return
    pages = [(s["title"], s.get("uuid") or uid) for uid, s in sheets.items()]
    if not any((not name or name == t) and (not key or key == u) for t, u in pages):
        raise ValueError(
            f"目标图页不存在。page_name 是已有图页名，可选 {pages[:12]}。单图页可省略。"
        )


def _board(home: Path, data: Row, *, live: bool) -> tuple[Row, Row]:
    """预演和实写使用同一宿主来源；无目标时只做配方检查。"""
    from .local_bindings import _verify_write_inputs, resolve_source

    if data.get("host_archive") and data.get("scan"):
        raise ValueError("请只选一个宿主基线，传 scan 或 host_archive")
    target: Path | None = None
    if live and (data.get("source") or (home / "current-project.json").exists()):
        target = resolve_source(home, "synthesize", data)
        _check_page(target, data)
        if not data.get("execute"):
            _verify_write_inputs(home, target, data, None)
    disk_checked = False
    if data.get("scan"):
        folder = record(home, str(data["scan"]))
        if target and (folder / "disk.json").is_file():
            if get(folder / "disk.json") != projects.folder_files(target.parent):
                raise ValueError("扫描后宿主已变化，请重新实读再预演")
            disk_checked = True
        path = folder / "before/board.epro2"
        board = parse_layout_board(path) if path.is_file() else get(folder / "geometry.json")
        context = dict(scan=data["scan"], kind="SCAN")
    elif data.get("host_archive"):
        path = Path(data["host_archive"]).resolve(strict=True)
        board = parse_layout_board(path)
        context = dict(host_archive=str(path), kind="ARCHIVE")
    elif not target:
        return {}, dict(kind="RECIPE_ONLY")
    else:
        board, context = {}, dict(kind="PROJECT")
    if target and not disk_checked:
        baseline = projects.folder_files(target.parent)
        current = parse_layout_board(target)
        if projects.folder_files(target.parent) != baseline:
            raise ValueError("读取宿主期间工程已变化，请重新实读")
        if data.get("_scope_disk") is not None and data["_scope_disk"] != baseline:
            raise ValueError("工作台扫描后宿主已变化，请重新实读")
        data["_scope_disk"] = baseline
        if context["kind"] == "PROJECT":
            return current, context

        # 同工程较早导出的归档仍有相同 UUID。没有扫描磁盘基线时，只核对接网所需的宿主事实。
        def wiring(snapshot: Row) -> tuple[Row, set[str]]:
            parts, nets = host_parts(snapshot)
            return {ref: part.get("pin_nets") or {} for ref, part in parts.items()}, set(nets)

        if wiring(board) != wiring(current):
            raise ValueError("宿主归档与目标工程的器件或逐脚网络已不同，请重新实读")
    if data.get("_expected_host") and board.get("archive_sha256") != data["_expected_host"]:
        raise ValueError("派生后宿主归档已变化，请指定新基线重新核对")
    if board.get("archive_sha256"):
        context["archive_sha256"] = board["archive_sha256"]
    return board, context


def host_parts(board: Row) -> tuple[dict[str, Row], dict[str, list[str]]]:
    parts: dict[str, Row] = {}
    nets: dict[str, list[str]] = {}
    for pad in board.get("standalone_pads", []):
        if pad.get("net"):
            nets.setdefault(str(pad["net"]), [])
    for comp in board.get("components", []):
        ref = str(comp["des"])
        parts[ref] = comp
        for pin, net in (comp.get("pin_nets") or {}).items():
            if net:
                nets.setdefault(str(net), []).append(f"{ref}.{pin}")
    return parts, nets


def _source_ports(parents: list[Row]) -> list[Row]:
    """只携带来源图板已核实的跨界网；共享声明与 external_ports 不构成历史接线证据。"""
    ports = []
    for parent in parents:
        evidence = parent.get("port_evidence") or {}
        for group in parent.get("channels", []):
            for source, net in group.get("net_map", {}).items():
                proof = evidence.get(source.upper(), {})
                if proof.get("kind") == "EXTERNAL" and proof.get("graph_board_verified"):
                    ports.append(
                        dict(
                            reuse_run=parent.get("run", ""),
                            channel=group["prefix"],
                            net=net,
                        )
                    )
    return ports


def compose_for_host(
    home: Path,
    data: Row,
) -> tuple[Row, dict[str, Row], dict[str, list[str]], Row]:
    """附加新器件或宿主脚时沿用原模块。只传递逐路明确指定的共享关系。"""
    from .reuse_flow import compose

    spec = compose(home, data)
    parents = _parents(home, data)
    data = _host_context(dict(data), parents)
    board, context = _board(home, data, live=True)
    parts, nets = host_parts(board)
    host = {n.casefold(): n for n in nets}
    allow = allowed_host_names(data)
    for parent in parents:
        plan = parent["synthesize_blueprint"]
        # 一条派生中的无关网名，不能代替另一模块授权。
        used = {n.casefold() for part in plan["components"] for n in part["pins"].values()}
        allow.update(
            n for n in allowed_host_names(plan) if len(parents) == 1 or n.casefold() in used
        )
        review = parent.get("shared_net_review") or {}
        shared = (
            {n.casefold() for n in review.get("shared_nets", [])}
            if review.get("explicit")
            else set()
        )
        for group in parent.get("channels", []):
            mapped_ports = {n.casefold() for n in group.get("port_map", {})}
            for origin, mapped in group.get("net_map", {}).items():
                if origin.casefold() in (shared | mapped_ports) and mapped.casefold() in host:
                    allow.add(host[mapped.casefold()])
    spec = dict(spec, allowed_host_nets=sorted(allow), source_ports=_source_ports(parents))
    for field in ("components", "host_pin_links"):
        if field not in data:
            continue
        extra = data[field]
        if not isinstance(extra, list) or any(not isinstance(c, dict) for c in extra):
            raise ValueError(f"{field} 请按蓝图格式传对象列表")
        if any("reuse_run" in c or "shared_ports" in c for c in extra):
            raise ValueError("追加器件不能替换已有模块的归属或端口声明")
        spec[field] = [*spec.get(field, []), *extra]
    if context["kind"] != "RECIPE_ONLY" and not parts and spec.get("host_pin_links"):
        raise ValueError("宿主中没有可接入的器件，请核对 host_pin_links 或用 components 追加器件")
    return dict(data, blueprint=spec), parts, nets, context


def derive_context(run: Path, data: Row, result: Row) -> None:
    if not result.get("synthesize_blueprint"):
        return
    if data.get("reuse_run"):
        result["based_on"] = data["reuse_run"]
        put(run / "derivation.json", data)
    context = result.setdefault("host_context", dict(kind="RECIPE_ONLY"))
    if result.get("blueprint"):
        result["ports"] = port_report(
            dict(result["synthesize_blueprint"], source_ports=_source_ports([result])),
            result["blueprint"],
            host_checked=context["kind"] != "RECIPE_ONLY",
        )


def port_report(
    spec: Row,
    blueprint: Row,
    *,
    host_checked: bool,
    schematic: dict[tuple[str, str], Row] | None = None,
    pcb: dict[tuple[str, str], str] | None = None,
) -> Row:
    """逐路提示单接点和来源已核实的外接网。只读端点，绝不据此新增连接或阻止落图。"""
    if not spec.get("components") or not blueprint.get("expected_pin_nets"):
        return dict(
            stage="REOPENED" if schematic is not None else "PREVIEW",
            host_checked=host_checked,
            pcb_checked=False,
            count=0,
            endpoints=[],
            unconnected=[],
            status="NOT_CHECKED",
            note="暂无可核对的器件及逐脚网络，请看蓝图预检结果。",
        )
    ends: dict[str, set[tuple[str, str]]] = defaultdict(set)
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    members: set[str] = set()
    names: dict[str, str] = {}
    boundaries = {
        (row["reuse_run"], row["channel"], row["net"].casefold())
        for row in spec.get("source_ports", [])
    }
    for part in spec["components"]:
        if not isinstance(part, dict) or not part.get("designator"):
            continue
        owner = str(part.get("reuse_run") or "")
        groups[owner, str(part.get("channel") or "")].add(str(part["designator"]).strip())
        if owner:
            members.add(str(part["designator"]))
    for ref, pins in blueprint["expected_pin_nets"].items():
        for pin, name in pins.items():
            if name:
                names.setdefault(name.casefold(), name)
                ends[name.casefold()].add((ref, str(pin)))
    checked = schematic is not None
    actual: dict[str, set[tuple[str, str]]] = defaultdict(set)
    observed: dict[str, set[tuple[str, str]]] = defaultdict(set)
    if schematic is not None:
        for key, info in schematic.items():
            values = {str(n).casefold() for n in info.get("nets") or [] if n}
            for net in values:
                observed[net].add(key)
            if not info.get("touched") or len(values) != 1:
                continue
            net = next(iter(values))
            if pcb is None or pcb.get(key, "").casefold() == net:
                actual[net].add(key)
        for key, net in (pcb or {}).items():
            if net:
                observed[net.casefold()].add(key)
    rows: list[Row] = []
    for (owner, channel), refs in groups.items():
        if members and not owner:
            continue
        for net, pins in sorted(ends.items()):
            inside = sorted(f"{r}.{n}" for r, n in pins if r in refs)
            proven = (owner, channel, net) in boundaries
            if not inside or (len(inside) != 1 and not proven):
                continue
            seen = actual[net] if checked else pins
            external = sorted(f"{r}.{n}" for r, n in seen if r not in refs)
            row = dict(
                channel=channel,
                net=names[net],
                pins=inside,
                outside=external,
                kind="EXTERNAL" if proven else "SINGLE_PIN",
                status="CONNECTED"
                if external
                else "SINGLE_PIN"
                if len(inside) == 1
                else "NO_EXTERNAL",
            )
            if len(inside) == 1:
                row["pin"] = inside[0]
            if absent := pins - seen:
                row.update(status="MISMATCH", missing=sorted(f"{r}.{n}" for r, n in absent))
            if checked and (unexpected := observed[net] - pins):
                row.update(status="MISMATCH", unexpected=sorted(f"{r}.{n}" for r, n in unexpected))
            rows.append(row)
    pending = list(dict.fromkeys(r["net"] for r in rows if r["status"] != "CONNECTED"))
    return dict(
        stage="REOPENED" if checked else "PREVIEW",
        host_checked=host_checked,
        pcb_checked=pcb is not None,
        count=len(rows),
        unconnected=pending,
        endpoints=rows,
        status="CHECK_PORTS" if pending else "CONNECTED" if rows else "NO_SINGLE_PINS",
        note=(
            "请核对外接用途和端点差异。需要引出时可在 synthesize 用 components 追加接口，或用 host_pin_links 接宿主。"
            if pending
            else "仅核对每组与组外的逻辑端点，未验证实铜、实际供电或外接电平。"
        ),
    )


def inherit_layout(home: Path, data: Row) -> Row:
    """只在请求沿用布局时，从已核验落图记录恢复派生号。普通微调不扩大范围。"""
    key = data.get("reopened_run")
    if not key or data.get("reuse_run") or data.get("reuse_runs"):
        return data
    if (
        data.get("poses")
        and not data.get("auto_fit")
        and not any(
            k in data
            for k in (
                "members",
                "channels",
                "source_anchor",
                "pcb_anchor_x_mil",
                "pcb_anchor_y_mil",
                "group_rotation_deg",
            )
        )
    ):
        return data
    folder = record(home, str(key))
    result = get(folder / "result.json")
    request = get(folder / "request.json")
    if request.get("action") != "synthesize" or not result.get("ok"):
        return data
    prior = request.get("arguments") or {}
    info = {k: prior[k] for k in ("reuse_run", "reuse_runs") if prior.get(k)}
    return {**info, **data}
