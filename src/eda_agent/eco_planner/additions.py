"""单件补入只生成声明与影响面，实际接网由原生增量执行器独立核实。"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from contracts import UnifiedCircuitGraph
from eda_agent.historical_assets.extraction import load_standalone_module
from eda_agent.historical_assets.module_check import digest
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.module_engine.net_classifier import net_classes_for_preview
from eda_agent.pcb_organizer.board_channels import plan_board_channels

Text = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S(?:.*\S)?$")]
Row = dict[str, Any]


class Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Text
    evidence_level: Literal["USER_DECLARED"]
    role: Literal["power_entry", "unspecified"] = "unspecified"
    new_nets: list[Text] = Field(default_factory=list)
    cbb_designator: Text | None = Field(
        None, description="可选的派生 CBB 内位号。宿主位号始终按 target_designator 逐字验收"
    )


class AddComponent(Declaration):
    library_root: Path
    module_id: Text
    revision: int = Field(ge=1, strict=True)
    target_designator: Text
    port_bindings: dict[Text, Text]
    value_override: tuple[Text, Text] | None = Field(None, description="可选的原值、新值对")


class EcoBinding(Declaration):
    review_digest: str = Field(pattern="^[a-f0-9]{64}$")


def review_addition(
    card: Row,
    spec: Row,
    declaration: Declaration,
    host_sha: str,
    counts: Counter[str],
) -> Row:
    """分析和发布用同一份校验，声明摘要覆盖来源、旧宿主、脚网、位号和参数。"""
    ports = {p["name"]: p for p in card["ports"]}
    review = card.get("function_completeness", {})
    if (
        len(card["components"]) != 1
        or card["private_nets"]
        or review.get("topology") != "single_component"
        or review.get("complete_for_reuse") is not True
        or card.get("electrically_verified") is not False
        or not ports
        or len(ports) != len(card["ports"])
        or any(len(p["pins"]) != 1 for p in ports.values())
        or not (len(ports) == card["readback"]["pin_count"] == card["readback"]["pad_count"])
    ):
        raise ValueError("补件要求结构完整且封装、逐脚端口已核实的单件母版")
    part = card["components"][0]
    target = spec.get("target_designator")
    if not target or re.search(r"[\s/=]", target) or not target.isprintable():
        raise ValueError("单件目标位号无效")
    derived = declaration.cbb_designator
    if derived is not None and (
        not derived.isprintable()
        or re.search(r"[\s/=]", derived)
        or derived.casefold() == target.casefold()
    ):
        raise ValueError("派生 CBB 位号无效，与宿主目标位号相同时应省略")
    bindings = spec["port_net_map"]
    if (
        bindings.keys() != ports.keys()
        or any(not n or not n.isprintable() or n.strip() != n for n in bindings.values())
        or len({n.casefold() for n in bindings.values()}) != len(ports)
    ):
        raise ValueError("单件端口必须全部逐一显式绑定，禁止漏绑、多绑、错名或合并")
    new = set(declaration.new_nets)
    if len(new) != len(declaration.new_nets) or new != set(bindings.values()) - counts.keys():
        raise ValueError("目标网络不存在或新建网声明不符，请逐字核对宿主网名")
    folded = {name.casefold() for name in counts}
    links = []
    for name, net in sorted(bindings.items()):
        if (net in new and net.casefold() in folded) or re.fullmatch(
            r"\$\d+N\d+|PRIVATE_[a-f0-9]{24}", net, re.I
        ):
            raise ValueError("目标网络大小写有歧义或属于匿名网、私网")
        port = ports[name]
        links.append(
            dict(
                port=name,
                pin=port["pins"][0]["number"],
                net=net,
                role=port["net_class"],
                existing_endpoints=counts[net],
                kind="NEW" if net in new else "EXISTING",
            )
        )
    if declaration.role == "power_entry" and (
        review["category"] != "interface" or not {"POWER", "GROUND"} <= {p["role"] for p in links}
    ):
        raise ValueError("声明供电入口需要有供电及回流端口的连接器")
    edits = spec.get("value_overrides") or {}
    pair = edits.get(part["designator"])
    if edits and (
        len(edits) != 1
        or len(ports) != 2
        or not pair
        or len(pair) != 2
        or pair[0] != part["value"]
        or pair[0] == pair[1]
        or any(not v or v.strip() != v or not v.isprintable() for v in pair)
        or pair[1].startswith("=")
    ):
        raise ValueError("单件改值须核实双端件原值和有效新值")
    return dict(
        **declaration.model_dump(exclude={"review_digest"}, exclude_none=True),
        module_id=card["module_id"],
        revision=card["revision"],
        card_digest=card["card_digest"],
        master_cbb_sha256=card["master_cbb_sha256"],
        host_archive_sha256=host_sha,
        source_designator=part["designator"],
        target_designator=target,
        port_bindings=bindings,
        expected_connections=links,
        value_override=list(pair) if pair else None,
        selection_pending=bool(pair),
        electrically_verified=False,
    )


def analyze_additions(
    source: Path,
    graph: UnifiedCircuitGraph,
    additions: list[AddComponent],
) -> tuple[Row, list[Row], list[Row], Row]:
    board = parse_layout_board(source)
    sha = board["archive_sha256"]
    if not graph.components or not sha or sha != graph.provenance.archive_sha256:
        raise ValueError("单件补入需要同一非空宿主归档")
    channels = plan_board_channels(board, graph)
    roles = {graph.nets[k].net_name: v.value for k, v in net_classes_for_preview(graph).items()}
    counts = Counter(p["net"] for c in board["components"] for p in c["pads"] if p["net"])
    refs = {c.designator.casefold() for c in graph.components.values()}
    root = additions[0].library_root.resolve()
    specs, rows, parts = [], [], []
    connections: dict[str, str] = {}
    deltas: Counter[str] = Counter()
    for entry in additions:
        target = entry.target_designator
        if target.casefold() in refs:
            raise ValueError("目标位号与宿主或其他补件冲突")
        refs.add(target.casefold())
        if entry.cbb_designator is not None:
            if entry.cbb_designator.casefold() in refs:
                raise ValueError("派生 CBB 位号与宿主或其他补件冲突")
            refs.add(entry.cbb_designator.casefold())
        if entry.library_root.resolve() != root:
            raise ValueError("同批实例须使用同一母版库")
        card = load_standalone_module(root, entry.module_id, entry.revision)
        part = card["components"][0]
        edits = {part["designator"]: list(entry.value_override)} if entry.value_override else None
        spec = dict(
            instance_id=target,
            module_id=entry.module_id,
            revision=entry.revision,
            target_designator=target,
            port_net_map=entry.port_bindings,
            value_overrides=edits,
        )
        declaration = Declaration.model_validate(
            entry.model_dump(include=set(Declaration.model_fields))
        )
        row = review_addition(card, spec, declaration, sha, counts)
        for link in row["expected_connections"]:
            net, role = link["net"], link["role"]
            if net in counts and (
                connections.setdefault(net, role) != role
                or roles.get(net) in {"POWER", "GROUND"}
                and roles[net] != role
            ):
                raise ValueError("接入声明与宿主供电或参考地角色冲突")
            deltas[net] += 1
        specs.append(
            dict(
                **spec,
                eco=dict(**declaration.model_dump(exclude_none=True), review_digest=digest(row)),
            )
        )
        rows.append(row)
        parts.append(part)
    entries = [
        dict(net=p["net"], designator=r["target_designator"])
        for r in rows
        if r["role"] == "power_entry"
        for p in r["expected_connections"]
        if p["role"] == "POWER"
    ]
    gaps = [g for g in channels.supply_gaps or [] if g["net"] in deltas]
    impact = dict(
        topology_basis="USER_DECLARED",
        topology_note="规划预期，待写入并独立重开后核对图板实读。声明不消除供电缺口。",
        affected_nets=[
            dict(
                name=n,
                existing_endpoints=counts[n],
                added_endpoints=delta,
                expected_endpoints=counts[n] + delta,
                kind="EXISTING" if counts[n] else "NEW",
            )
            for n, delta in sorted(deltas.items())
        ],
        supply_gaps_before=gaps,
        expected_entry_candidates=entries,
        supply_gap_impact=[
            dict(
                net=g["net"],
                before=g["kind"],
                evidence_level="USER_DECLARED",
                expected="拟增加入口候选，重开后复核缺口与方向"
                if any(e["net"] == g["net"] for e in entries)
                else "未声明新增入口，保留缺口",
            )
            for g in gaps
        ],
        protected_component_ids=sorted(graph.components),
    )
    return (
        dict(
            library_root=str(root),
            host_baseline=str(source.absolute()),
            host_connections=connections,
            instances_spec=specs,
        ),
        rows,
        parts,
        impact,
    )
