"""在 ECO 的受管写入路径上约束原生 replace。选型和器件替换均使用嘉立创原生能力。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from eda_agent.material_audit import audit_materials
from eda_agent.material_values import equivalent_value
from eda_agent.safe_executor.historical_source import _archive_host, _meta

Row = dict[str, Any]


def _pads(part: Row) -> list[str]:
    return sorted(json.dumps(pad, sort_keys=True, allow_nan=False) for pad in part["pads"])


def _footprint_sources(archive: Path, part: Row) -> list[str]:
    return [
        str(_meta(d).get("source") or "")
        for d in _archive_host(archive).documents
        if d.kind == "FOOTPRINT" and d.uuid == part["fp_uuid"]
    ]


def prepare_replacement(archive: Path, edit: Row, part: Row, spec: Row, removals: list[str]) -> Row:
    ref = edit["designator"]
    if (
        len(spec["value_edits"]) != 1
        or removals
        or spec.get("add_subcircuit")
        or spec.get("release_host_pins")
        or spec.get("sync_pcb", True) is not True
    ):
        raise ValueError("原生换料限单件独立操作，且必须同步 PCB")
    if (
        not re.fullmatch(r"[RC]\d+", ref)
        or not part.get("fp_verified")
        or part.get("fp_library_override")
        or part.get("fp_reference_conflict")
        or len(part.get("pads", [])) != 2
        or {p["num"] for p in part["pads"]} != {"1", "2"}
        or any(p.get("through_hole") or p.get("special_copper") for p in part["pads"])
    ):
        raise ValueError("仅支持已核实原封装的双脚贴片电阻、电容")
    if not re.fullmatch(r"C\d+", edit.get("supplier_part", "")) or not edit.get("mpn"):
        raise ValueError("换料须给出目标的完整型号和立创订货号")
    if equivalent_value(edit["before"], edit["after"]):
        raise ValueError("等值标注或同值换型不适用改值换料")
    item = audit_materials(archive, {})["parts"][ref]
    if (
        item["assembly"] != "fitted"
        or item["issues"]
        or not item["device_value"]
        or not equivalent_value(item["device_value"], edit["before"])
        or item["mpn"] == edit["mpn"]
        or item["supplier_part"] == edit["supplier_part"]
    ):
        raise ValueError("旧料未核实或新旧订货号、型号未同时变化")
    source = _footprint_sources(archive, part)
    if len(source) != 1 or not re.fullmatch(r"[a-fA-F0-9]{32}\|[a-fA-F0-9]{32}", source[0]):
        raise ValueError("缺少原封装可核对的库来源")
    return dict(
        footprint_source=source[0],
        device_before=item["device_uuid"],
        supplier_before=item["supplier_part"],
        pads=_pads(part),
    )


def verify_replacement(archive: Path, board: Row, edit: Row, guard: Row) -> Row:
    ref = edit["designator"]
    part: Row = next((p for p in board["components"] if p["des"] == ref), {})
    report = audit_materials(archive, {})
    item = report["parts"].get(ref, {})
    valid = bool(
        item
        and item["assembly"] == "fitted"
        and not item["issues"]
        and item["device_uuid"] != guard["device_before"]
        and item["mpn"] == edit["mpn"]
        and item["supplier_part"] == edit["supplier_part"]
        and item["device_value"] == edit["after"]
        and item["schematic_values"]
        and not part.get("fp_library_override")
        and bool(part)
        and _footprint_sources(archive, part) == [guard["footprint_source"]]
        and _pads(part) == guard["pads"]
        and any(
            group["supplier_part"] == edit["supplier_part"]
            and any(ref in refs for refs in group["variants"].values())
            for group in report["purchase_groups"]
        )
    )
    return dict(passed=valid, designator=ref, actual=item)


# 先在系统库查准唯一目标，只读核实库值与来源，再调用原生 replace。
# 部分版本替换后实例 Value 为空，显式写回从新料读到的值，不能复制旧料属性。
REPLACE_JS = """
    if (e.replace_device) {
        const chosen = (await resolveDevices([e])).get(e.designator);
        const {libUuid,devName,deviceUuid,libraryValue} = chosen;
        const item = await eda.lib_Device.get(deviceUuid,libUuid);
        const fp = item?.association?.footprint;
        check(item?.uuid===deviceUuid && item?.name===devName && item?.libraryUuid===libUuid,
            "器件库详情与选定目标不一致");
        check(fp?.uuid && fp.uuid+"|"+fp.libraryUuid===args.footprintSource,
            "换料封装来源不同或缺失，禁止自动替换");
        check(libraryValue && libraryValue===e.after, "目标值必须与原生库 Value 完全一致");
        if (e.manufacturer) check(chosen.manufacturer===e.manufacturer,"制造商与选定目标不一致");
        const key = {projectId,schematicName,pageName:hit.page.name,primitiveId:hit.detail.primitiveId};
        const rep = await eda.sch_SourcePrimitiveComponent.replace({...key,libraryUuid:libUuid,name:devName});
        check(rep?.ok && rep.value?.designator===e.designator, "原生换料未确认："+JSON.stringify(rep));
        const fresh = await findCompPage(e.designator);
        check(fresh && fresh.page.uuid===hit.page.uuid && fresh.detail.primitiveId===rep.value.primitiveId,
            "换料后位号或图元身份不符");
        const set = await eda.sch_SourcePrimitiveComponent.update({
            ...key,primitiveId:rep.value.primitiveId,properties:{Value:libraryValue}
        });
        check(set?.ok,"换料后显式标注未确认");
        edited.push({...e,pageName:hit.page.name,resolution:chosen});
        continue;
    }
"""
