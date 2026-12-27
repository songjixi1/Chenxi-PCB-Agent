"""对已重开验收的独立单模块陈列工程，仅追加原理图说明并命名展示板。"""

from __future__ import annotations

import math
import re
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from unicodedata import east_asian_width

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import stage1_ledger as ledger

Row = dict[str, Any]
OP = "document_module_and_save"
DETACH = "detach_catalog_definition"


def operation(catalog: Row) -> str:
    return DETACH if "detach" in catalog else OP


class Documentation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    board_name: str = Field(min_length=2, max_length=40)
    function: str
    roles: dict[str, str]
    ports: dict[str, str]
    role_order: list[str] | None = None
    port_order: list[str] | None = None
    cautions: list[str] = Field(min_length=1)
    reference: str

    @field_validator("board_name")
    @classmethod
    def title(cls, value: str) -> str:
        if not re.fullmatch(r"[\w（）() -]+", value) or value.strip() != value:
            raise ValueError("请使用明确且不含路径字符的展示板名")
        return value


def _text(value: str) -> str:
    if not value.strip() or not value.isprintable() or len(value) > 160:
        raise ValueError("说明行为空、过长或含控制字符")
    return value.strip()


def render(
    spec: Documentation,
    details: list[Row],
    ports: dict[str, str],
    frame: list[float],
    paper: tuple[float, float] | None = None,
) -> list[Row]:
    """按源位号填入现场位号，并由已重开脚网补列每个端口的落点。"""
    roles = {r["source_designator"]: r for r in details}
    if (
        not roles
        or len(roles) != len(details)
        or roles.keys() != spec.roles.keys()
        or ports.keys() != spec.ports.keys()
        or not ports
    ):
        raise ValueError("必须逐件填写作用，并覆盖全部外部端口")
    functions = []
    order = spec.role_order or sorted(spec.roles)
    port_order = spec.port_order or sorted(spec.ports)
    if sorted(order) != sorted(roles) or sorted(port_order) != sorted(ports):
        raise ValueError("说明顺序必须逐项覆盖器件和外部端口")
    for key in order:
        value = spec.roles[key]
        functions.append(f"{roles[key]['live_designator']}   {_text(value)}")
    definitions = []
    for key in port_order:
        value = spec.ports[key]
        net = ports[key]
        endpoints = [
            f"{r['live_designator']}.{pin}"
            for r in details
            for pin, n in r["reopened_pin_nets"].items()
            if n == net
        ]
        if not endpoints or not net:
            raise ValueError("缺少实读的端口落点")
        lines = [f"{net}   {_text(value)}   /"]
        for endpoint in endpoints:
            next_line = lines[-1] + "  " + endpoint
            if len(next_line) > 52:
                lines.append("    " + endpoint)
            else:
                lines[-1] = next_line
        definitions.extend(lines)
    left, top, width, height = frame
    rows: list[Row] = []

    def block(x: float, y: float, title: str, lines: list[str], span: float) -> float:
        for bold, text in [(True, title), *((False, _text(t)) for t in lines)]:
            size = 13 if bold else 10
            current = ""
            units = 0.0
            for char in text:
                measure = (1.1 if east_asian_width(char) in ("W", "F") else 0.75) * size
                if current and units + measure > span:
                    rows.append(dict(x=x, y=y, value=current, size=size, bold=bold))
                    y -= size + 5
                    current, units = "", 0.0
                current += char
                units += measure
            rows.append(dict(x=x, y=y, value=current, size=size, bold=bold))
            y -= size + 9
        return y - 10

    right = math.ceil(left + width + 26)
    if paper:
        w, h = paper
        span = left - 62
        if min(span, w - right - 36) < 160 or top > h - 36:
            raise ValueError("当前图框无法容纳两侧说明")
        y = block(36, h - 62, "01   功能说明", [spec.function], span)
        block(36, y, "02   器件作用", functions, span)
        block(right, h - 62, "03   端口与实际脚号", definitions, w - right - 36)
        y = block(
            left,
            top - height - 30,
            "04   复用注意事项",
            [f"{i}. {_text(t)}" for i, t in enumerate(spec.cautions, 1)],
            width,
        )
        block(
            36,
            min(r["y"] for r in rows if r["x"] == 36) - 35,
            "05   依据与验证边界",
            [spec.reference, "历史布局参考，未作电气签核。"],
            span,
        )
        if len(rows) > 100 or min(r["y"] for r in rows) < 205:
            raise ValueError("说明可能覆盖标题栏，请缩短文字")
        return rows
    y = block(right, top - 14, "01   功能说明", [spec.function], 500)
    y = block(right, y, "02   器件作用", functions, 500)
    block(right, y, "03   端口与实际脚号", definitions, 500)
    y = block(
        left,
        top - height - 30,
        "04   复用注意事项",
        [f"{i}. {_text(t)}" for i, t in enumerate(spec.cautions, 1)],
        width,
    )
    block(left, y, "05   依据与验证边界", [spec.reference, "历史布局参考，未作电气签核。"], width)
    if len(rows) > 100 or min(r["y"] for r in rows) < 0:
        raise ValueError("说明超出可用图面，请缩短文字")
    return rows


def scope(doc: Row) -> bool:
    base = doc["baseline"]
    if "catalog" not in base:
        return False
    from . import human_signer

    if (
        doc["domain"] != human_signer.DOMAIN
        or doc["kind"] != "batch"
        or doc["operations"] != ["bind_local_project", operation(base["catalog"])]
        or not base["writeback"]["receipt_id"]
        or base["writeback"].get("designated")
        or any(k in base for k in ("continuation", "pin_sync", "sheet_review"))
        or doc["moves"]
        or doc["silk_moves"]
        or doc["before"] != doc["after"]
        or not base["catalog"]["rows"]
        or not doc["options"]["documentation"]
    ):
        raise ValueError("模块说明仅能改已登记展示板名和新增图页文字")
    return True


def _source_info(source: Path, key: str, spec: Documentation) -> tuple[bytes, Row, Row, Path]:
    from eda_agent.eda_adapter.schematic import inspect_export

    from .cbb_executor import _standalone_plan
    from .historical_source import _meta, read_layout_board

    state = ledger.ExecutionJournal(readonly=True).inspect(key)
    if state["frozen"] or state["state"] not in ledger.VERIFIED:
        raise ValueError("仅接受已独立重开的库工程")
    history = state["history"]
    receipt = history[state["state"]]["receipt"]
    approved = history["reserved"]
    if (
        approved["kind"] != "cbb"
        or not approved["standalone"]
        or approved["instance_count"] != 1
        or approved["baseline"]["preexisting_components"]
    ):
        raise ValueError("原位标注仅用于空白接收后已验收的单模块陈列工程")
    (instance,) = approved["instances"]
    path = Path(approved["library_sources"][instance["instance_id"]]).with_name(
        "cbb_instantiation_plan.json"
    )
    if not path.is_relative_to(ledger.ROOT / ".work/evidence") or path.resolve() != path:
        raise ValueError("模块计划不在已登记位置")
    parent = _standalone_plan(path)
    (item,) = parent.instances
    if (
        parent.digest() != receipt["plan_digest"]
        or not parent.local_path
        or not item.schematic_frame_box
        or not item.schematic_title
    ):
        raise ValueError("缺少已验收的独立展示框或母版计划")
    index = Path(parent.local_path)
    data = source.read_bytes()
    if sha256(data).hexdigest() != receipt["reopened_archive_sha256"]:
        raise ValueError("归档与已验收库工程不符")
    snap = inspect_export(data, max_bytes=64 << 20)
    ref = receipt["receiver"]
    (host,) = (d for d in snap.documents if d.kind == "BOARD" and d.uuid == ref["board_uuid"])
    (page,) = (d for d in snap.documents if d.kind == "SCH_PAGE" and d.uuid == ref["page_uuid"])
    title = _meta(host)["title"]
    if any(
        _meta(d)["title"] == spec.board_name
        for d in snap.documents
        if d.kind == "BOARD" and d != host
    ):
        raise ValueError("板名与其他板冲突")
    if sorted(str(r.data.get("value")) for r in page.records if r.kind == "TEXT") != sorted(
        [item.schematic_title, item.schematic_summary]
    ):
        raise ValueError("已有其他说明，不自动覆盖")
    ports = {p: item.net_renames[p] for p in instance["port_net_map"]}
    frames = {
        d.uuid for d in snap.documents if d.kind == "SYMBOL" and _meta(d).get("docType") == 20
    }
    paper = None
    for sheet in snap.sheets:
        if sheet.document.uuid != page.uuid:
            continue
        for part in sheet.instances:
            if part.symbol in frames:
                attrs = {a.data["key"]: str(a.data["value"]) for a in part.attributes}
                paper = (float(attrs["Width"]), float(attrs["Height"]))
    notes = render(
        spec,
        receipt["verification"]["component_details"],
        ports,
        list(item.schematic_frame_box),
        paper,
    )
    board = read_layout_board(source)
    if (
        board["archive_sha256"] != snap.archive_sha256
        or board["pcb_doc_uuid"] != ref["pcb_doc_uuid"]
    ):
        raise ValueError("标注期间目标发生变化")
    catalog = dict(old_name=title, board_name=spec.board_name, page=page.uuid, rows=notes)
    return data, board, catalog, index


def registered_notes(root: Path, card: Row) -> Row | None:
    """从已核验的原位图注回执读取说明，不改写独立母版卡片。"""
    import json

    from .standalone import _directory, _project_origin

    link = _directory(root, card["module_id"]) / f"origin-{card['revision']}.json"
    if not link.exists():
        return None
    if link.is_symlink() or link.resolve() != link or link.stat().st_size > 16384:
        raise ValueError("来源索引异常")
    origin = json.loads(link.read_bytes())
    key = origin["receipt_id"]
    if origin != _project_origin(card, key, origin["instance_id"]):
        raise ValueError("母版来源不匹配")
    journal = ledger.ExecutionJournal(readonly=True)
    project = journal.inspect(key)["history"]["bound"]["project_uuid"]
    latest = journal.latest_workspace(project)
    if latest["state"] not in ledger.VERIFIED:
        return None
    events = latest["history"]
    doc = events["reserved"]
    if not scope(doc):
        return None
    if "detach" in doc["baseline"]["catalog"]:
        latest = journal.inspect(doc["baseline"]["writeback"]["receipt_id"])
        if latest["state"] not in ledger.VERIFIED:
            return None
        events = latest["history"]
        doc = events["reserved"]
    if not scope(doc) or doc["baseline"]["writeback"]["receipt_id"] != key:
        return None
    receipt = events[latest["state"]]["receipt"]
    spec = Documentation.model_validate(doc["options"]["documentation"])
    expected = dict(board=spec.board_name, lines=len(doc["baseline"]["catalog"]["rows"]))
    if receipt["verification"]["endpoints"].get("catalog_verified") != expected:
        return None
    return dict(spec.model_dump(), receipt_id=latest["receipt_id"])


def export_sheet(source: Path, key: str, spec: Documentation) -> Row:
    """独立母版保持原样。派生展示归档只含主板及其原理图。"""
    from eda_agent.eda_adapter.catalog_export import single_board
    from eda_agent.eda_adapter.schematic import inspect_export

    from .batch_local_executor import _folder
    from .historical_source import historical_board, verified_outline
    from .stage1_execution import archive_file

    raw, board, catalog, _ = _source_info(source, key, spec)
    result = single_board(raw, catalog, len(spec.roles))
    snapshot = inspect_export(result, max_bytes=64 << 20)
    after = historical_board(
        snapshot, archive_sha256=board["archive_sha256"], project_name=board["project_name"]
    )
    after["outline_verified"] = verified_outline(snapshot, after)
    if after != board:
        raise ValueError("展示文件的 PCB 与已验收板不一致")
    folder = _folder()
    path = folder / "单板展示.epro2"
    archive_file(path, result)
    archive_file(folder / "说明.json", spec.model_dump_json(indent=2).encode())
    return dict(
        archive=str(path),
        sha256=snapshot.archive_sha256,
        board=spec.board_name,
        source_sha256=board["archive_sha256"],
        source_receipt=key,
        notes=len(catalog["rows"]),
        components=len(spec.roles),
        ports=len(spec.ports),
        pcb_unchanged=True,
        netlist_equivalent=True,
        definition_boards=0,
        imported=False,
    )


def probe(source: Path, key: str, spec: Documentation) -> None:
    """签批前确认独立窗口能读到完整原理图和 PCB，失败不占用写票。"""
    raw, _, _, index = _source_info(source, key, spec)
    _probe(raw, index)


def _probe(raw: bytes, index: Path) -> None:
    from eda_agent.eda_adapter.cbb_live import _copy_scope

    from .batch_local_executor import _backend

    scope = _copy_scope(raw)
    backend = _backend()
    backend.ensure_closed(index)
    current = backend.read_designated(
        index,
        backend.local_environment(),
        board=scope.host["boardUuid"],
        schematic=scope.host["schematicUuid"],
        pcb=scope.host["pcbDocUuid"],
        pages=tuple(scope.host["pageUuids"]),
        source=sha256(raw).hexdigest(),
        definition_count=len(scope.definitions),
    )
    if _copy_scope(current.archive_bytes or b"").signature != scope.signature:
        raise ValueError("现场与已验收源归档不一致")


def build(source: Path, key: str, spec: Documentation) -> Any:
    _, board, catalog, index = _source_info(source, key, spec)
    return _fixed_plan(source, key, spec, board, catalog, index)


def _fixed_plan(
    source: Path, key: str, spec: Documentation, board: Row, catalog: Row, index: Path
) -> Any:
    from .batch_local_executor import _plan

    poses = {c["des"]: [c["x"], c["y"], c["ang"]] for c in board["components"]}
    # 展示既有板，禁止改变任一位姿。既有间距在报告中单列，仍审查实际物理重叠。
    options = dict(
        documentation=spec.model_dump(),
        fixed_designators=sorted(poses),
        arrange_silkscreen=False,
        min_clearance_mil=0.0,
        board_margin_mil=0.0,
        design_policy="advisory",
    )
    return _plan(
        source,
        dict(
            options=options,
            archive_sha256=board["archive_sha256"],
            catalog=catalog,
            pcb_doc_uuid=board["pcb_doc_uuid"],
            draft_poses=poses,
            silk_moves=[],
        ),
        index.parent.parent.name,
        index.stem,
        writeback_receipt=key,
    )


def _master(key: str) -> Row:
    from .cbb_executor import _standalone_plan
    from .standalone import _project_origin, load_package

    state = ledger.ExecutionJournal(readonly=True).inspect(key)
    doc = state["history"]["reserved"]
    (instance,) = doc["instances"]
    ident = instance["instance_id"]
    path = Path(doc["library_sources"][ident]).with_name("cbb_instantiation_plan.json")
    if not path.is_relative_to(ledger.ROOT / ".work/evidence") or path.resolve() != path:
        raise ValueError("母版计划位置异常")
    (item,) = _standalone_plan(path).instances
    root = ledger.ROOT / ".work/historical_assets"
    card = load_package(root, item.module_id, item.revision)
    origin = _project_origin(card, key, ident)
    return dict(
        module_id=item.module_id,
        revision=item.revision,
        sha256=item.master_cbb_sha256,
        cbb_uuid=origin["cbb_uuid"],
        origin_receipt=key,
    )


def detach_plan(source: Path, key: str, *, preflight: bool = False) -> Any:
    """仅限独立母版已验包、单模块已签批标注且重开成功的陈列库。"""
    from eda_agent.eda_adapter.catalog_detach import prepare

    from .historical_source import read_layout_board

    journal = ledger.ExecutionJournal(readonly=True)
    state = journal.inspect(key)
    if state["state"] not in ledger.VERIFIED:
        raise ValueError("须提供已完成标注的回执")
    history = state["history"]
    doc = history["reserved"]
    if not scope(doc) or doc["operations"][-1] != OP:
        raise ValueError("需要原位标注成功的独立模块展示库")
    receipt = history[state["state"]]["receipt"]
    index = Path(history["bound"]["local_project_path"])
    journal.require_latest(key, history["bound"]["project_uuid"])
    if (
        source != Path(receipt["receipt_file"]).with_name("reopened.epro2")
        or source.resolve() != source
        or not source.is_relative_to(ledger.ROOT / ".work/evidence")
    ):
        raise ValueError("仅接受该次独立重开归档")
    raw = source.read_bytes()
    board = read_layout_board(source)
    if sha256(raw).hexdigest() != receipt["reopened_archive_sha256"] or (
        board["archive_sha256"] != receipt["reopened_archive_sha256"]
    ):
        raise ValueError("重开归档摘要变化")
    spec = Documentation.model_validate(doc["options"]["documentation"])
    base = doc["baseline"]
    catalog = dict(base["catalog"])
    master = _master(base["writeback"]["receipt_id"])
    detail, changes = prepare(index, raw, catalog, len(spec.roles))
    if detail["symbol"] != master["cbb_uuid"] or len(board["components"]) != len(spec.roles):
        raise ValueError("定义板与关联母版不符")
    catalog["detach"] = dict(plan=detail, master=master)
    result = _fixed_plan(source, key, spec, board, catalog, index)
    if preflight:
        from eda_agent.eda_adapter.catalog_detach import validate_delta
        from eda_agent.eda_adapter.client import detect

        client = detect()
        for path, payload in changes.items():
            if payload and path != index:
                validate_delta(client, ledger.ROOT, path, payload)
        _probe(raw, index)
    return result


def rebuild(doc: Row) -> Any:
    base = doc["baseline"]
    source = Path(base["host_archive_path"])
    key = base["writeback"]["receipt_id"]
    if "detach" in base["catalog"]:
        return detach_plan(source, key)
    return build(source, key, Documentation.model_validate(doc["options"]["documentation"]))


def check_detach_projection(doc: Row) -> Row:
    """用相同的单板投影离线回放重开核验，并确认 PCB 完全一致。"""
    from eda_agent.eda_adapter.catalog_export import single_board
    from eda_agent.eda_adapter.schematic import inspect_export

    from .historical_source import historical_board

    base = doc["baseline"]
    if not scope(doc) or doc["operations"][-1] != DETACH:
        raise ValueError("必须是独立的解除关联计划")
    original = Path(base["host_archive_path"]).read_bytes()
    flat = single_board(
        original, base["catalog"], len(base["preexisting_components"]), annotated=True
    )
    proof = verify_change(base, flat)
    boards = [
        historical_board(
            inspect_export(raw, max_bytes=64 << 20),
            archive_sha256=base["host_archive_sha256"],
            project_name="展示板",
        )
        for raw in (original, flat)
    ]
    if boards[0] != boards[1] or proof["batch_invariant_sha256"] != base["invariant"]:
        raise ValueError("分离预演改变了宿主板或保留范围")
    return proof


def verify_change(base: Row, raw: bytes) -> dict[str, Any]:
    """只在核实新增的每条原生文字和板名后，从对账视图去除明确批准的变化。"""
    from eda_agent.eda_adapter.schematic import inspect_export

    from .stage1_readback import _batch_digest

    source = Path(base["host_archive_path"]).read_bytes()
    if sha256(source).hexdigest() != base["host_archive_sha256"]:
        raise ValueError("原始归档变化")
    src = inspect_export(source, max_bytes=64 << 20)
    now = inspect_export(raw, max_bytes=64 << 20)
    old = {doc.uuid: doc for doc in src.documents}
    catalog = base["catalog"]
    if "detach" in catalog:
        from eda_agent.eda_adapter.catalog_export import single_board
        from eda_agent.eda_adapter.cbb_live import _copy_scope

        detail = catalog["detach"]
        master = _master(detail["master"]["origin_receipt"])
        expected = single_board(
            source, catalog, len(base["preexisting_components"]), annotated=True
        )
        result = _copy_scope(raw)
        if (
            master != detail["master"]
            or result.definitions
            or result != _copy_scope(expected)
            or result.signature != detail["plan"]["expected_signature"]
        ):
            raise ValueError("单板重开后存在超出批准范围的变化或母版发生变化")
        # 实读全量签名与精确投影一致后，按相同的变更前范围核算保留字段。
        restored_tickets: dict[str, int] = {}
        invariant = _batch_digest(
            src,
            base["pcb_doc_uuid"],
            allow_silk=False,
            local_layout=True,
            tickets=restored_tickets,
            movable=frozenset(c["primitive_id"] for c in base["preexisting_components"]),
        )
        return dict(
            batch_invariant_sha256=invariant,
            detached_signature=result.signature,
            master_sha256=master["sha256"],
            catalog_verified=dict(board=catalog["board_name"], lines=len(catalog["rows"])),
        )
    docs = []
    pending = {(r["x"], -r["y"]): r for r in catalog["rows"]}
    if len(pending) != len(catalog["rows"]):
        raise ValueError("标注位置重叠")
    renamed = False
    for doc in now.documents:
        if doc.uuid == base["board_uuid"]:
            (meta,) = (r for r in doc.records if r.kind == "META")
            (prev,) = (r for r in old[doc.uuid].records if r.kind == "META")
            if (
                dict(meta.data) != dict(prev.data, title=catalog["board_name"])
                or meta.local_id != prev.local_id
                or doc.kind != "BOARD"
            ):
                raise ValueError("展示板名或其他属性不一致")
            doc = replace(doc, records=tuple(prev if r is meta else r for r in doc.records))
            renamed = True
        if doc.uuid == catalog["page"]:
            existing = {r.local_id: r for r in old[doc.uuid].records}
            frames = {
                d.uuid
                for d in src.documents
                if d.kind == "SYMBOL"
                and any(a.kind == "META" and a.data.get("docType") == 20 for a in d.records)
            }
            frame_ids = {
                i.source.local_id
                for t in src.sheets
                if t.document.uuid == doc.uuid
                for i in t.instances
                if not i.designator and i.symbol in frames
            }
            kept = []
            for r in doc.records:
                # 原生改名可能联动更新图框的系统板名字段。
                prior = existing.get(r.local_id)
                if (
                    r.kind == "ATTR"
                    and r.data.get("key") == "@Board Name"
                    and r.data.get("parentId") in frame_ids
                    and prior
                    and prior.kind == r.kind
                    and prior.data.get("value") == catalog["old_name"]
                    and dict(r.data) == dict(prior.data, value=catalog["board_name"])
                ):
                    kept.append(replace(r, data=prior.data))
                    continue
                if r.kind != "TEXT" or r.local_id in existing:
                    kept.append(r)
                    continue
                v = r.data
                match = pending.pop((v["x"], v["y"]), None)
                if not match or (match["value"], match["size"], match["bold"], 0) != (
                    v["value"],
                    v["fontSize"],
                    v["fontWeight"],
                    v["rotation"],
                ):
                    raise ValueError("重开文字内容、位置或样式偏离审批")
            doc = replace(doc, records=tuple(kept))
        docs.append(doc)
    if pending or not renamed:
        raise ValueError("板名或标注缺失")
    tickets: dict[str, int] = {}
    invariant = _batch_digest(
        replace(now, documents=tuple(docs)),
        base["pcb_doc_uuid"],
        allow_silk=False,
        local_layout=True,
        tickets=tickets,
        movable=frozenset(c["primitive_id"] for c in base["preexisting_components"]),
    )
    if invariant != base["invariant"]:
        raise ValueError("模块说明以外的记录发生变化")
    return dict(
        batch_invariant_sha256=invariant,
        first_tickets=tickets,
        catalog_verified=dict(board=catalog["board_name"], lines=len(catalog["rows"])),
    )
