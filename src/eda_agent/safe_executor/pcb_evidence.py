"""按实例核验工程库焊盘与原生 DRC 明细。缺测与检查通过严格区分。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import cos, hypot, isfinite, radians, sin
from typing import Any

import contracts as c
from eda_agent.eda_adapter.pcb import read_host_pcb
from eda_agent.eda_adapter.routing import prohibited_boxes
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.pcb_organizer.constraints import LayoutEvidence


@dataclass(frozen=True)
class PcbEvidence:
    library_footprints: int
    placed_instances: int
    violations: dict[str, int]
    disconnected_pads: tuple[str, ...]
    courtyard_count: int


def _box(raw: object) -> None:
    if not isinstance(raw, dict) or any(
        type(raw.get(k)) not in (int, float) or not isfinite(raw[k])
        for k in ("minX", "minY", "maxX", "maxY")
    ):
        raise ValueError("封装包围盒缺证")
    if raw["minX"] >= raw["maxX"] or raw["minY"] >= raw["maxY"]:
        raise ValueError("封装包围盒范围无效")


def _library(rows: object) -> tuple[dict[str, set[tuple[str, str]]], int]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("缺少工程库几何")
    result: dict[str, set[tuple[str, str]]] = {}
    courtyards = 0
    for row in rows:
        data = row.get("result") if isinstance(row, dict) else None
        if (
            not isinstance(data, dict)
            or not isinstance(uid := data.get("uuid"), str)
            or not uid.strip()
            or uid != row.get("uuid")
            or uid in result
        ):
            raise ValueError("工程库封装身份不一致")
        _box(data.get("fullBBox"))
        if data.get("courtyardBBox") is not None:
            _box(data["courtyardBBox"])
            courtyards += 1
        pads = data.get("pads")
        if not isinstance(pads, list):
            raise ValueError("工程库缺少焊盘明细")
        numbers: dict[str, str] = {}
        for p in pads:
            if (
                not isinstance(p, dict)
                or not isinstance(key := p.get("padId"), str)
                or not key.strip()
                or key in numbers
                or not isinstance(num := p.get("padNumber"), str)
                or not num.strip()
            ):
                raise ValueError("工程库焊盘身份无效")
            numbers[key] = num
        result[uid] = set(numbers.items())
    return result, courtyards


def _violations(result: Any) -> list[dict[str, Any]]:
    if (
        not isinstance(result, dict)
        or result.get("state") not in ("passed", "failed")
        or type(result.get("failedItems")) is not int
        or result["failedItems"] != 0
    ):
        raise ValueError("原生 DRC 未完成")
    rows = result.get("violations")
    if (
        not isinstance(rows, list)
        or type(result.get("totalCount")) is not int
        or result["totalCount"] != len(rows)
        or (result["state"] == "passed") != (len(rows) == 0)
        or any(
            not isinstance(v, dict)
            or not isinstance(v.get("errorType"), str)
            or not v["errorType"].strip()
            for v in rows
        )
    ):
        raise ValueError("原生 DRC 总数与明细不一致")
    return rows


def pcb_evidence(graph: c.UnifiedCircuitGraph, raw: object) -> PcbEvidence:
    if not isinstance(raw, dict) or raw.get("ok") is not True:
        raise ValueError("缺少原生 PCB 检查")
    library, courtyards = _library(raw.get("footprints"))
    pad_ids: dict[str, str] = {}
    instances: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for key, pad in graph.pads.items():
        uid = pad.component_unique_id
        placement = graph.pcb_placements.get(uid)
        if (
            not placement
            or not pad.pad_number
            or placement.doc_uuid != pad.doc_uuid
            or pad.doc_uuid != graph.project.primary_pcb_doc_uuid
        ):
            raise ValueError("焊盘不在主板作用域")
        # 客户端 DRC 使用实例图元 ID 与封装内焊盘 ID 的拼接。只做完整匹配，禁止猜测拆分。
        token = placement.primitive_id + pad.pad_id
        if token in pad_ids:
            raise ValueError("原生焊盘作用域多解")
        pad_ids[token] = key
        instances[uid].add((pad.pad_id, pad.pad_number))
    if (
        not instances
        or instances.keys() != graph.components.keys()
        or instances.keys() != graph.pcb_placements.keys()
        or any(
            library.get(graph.components[uid].footprint_uuid or "") != pads
            for uid, pads in instances.items()
        )
    ):
        raise ValueError("实例与工程库焊盘不一致")
    violations = _violations(raw.get("drc"))
    disconnected = []
    for item in violations:
        if item["errorType"] == "No Connection":
            obj = item.get("obj1")
            if not isinstance(obj, str) or obj not in pad_ids or item.get("obj2"):
                raise ValueError("连接错误无法唯一定位到焊盘")
            disconnected.append(pad_ids[obj])
    return PcbEvidence(
        len(library),
        len(instances),
        dict(Counter(v["errorType"] for v in violations)),
        tuple(sorted(disconnected)),
        courtyards,
    )


@dataclass(frozen=True)
class PhysicalGeometry:
    body: c.BBoxMil
    full: c.BBoxMil
    courtyard: c.BBoxMil | None
    pads: dict[str, tuple[float, float, float, float, float]]
    through_hole: bool
    pad_bounds: dict[str, c.BBoxMil] = field(default_factory=dict)


def project_shape(
    shape: dict[str, Any],
    place: c.PcbPlacement,
    *,
    bottom_pad_centers: dict[str, tuple[float, float]] | None = None,
) -> PhysicalGeometry:
    """正交旋转投影；底层必须在独立实测焊盘中心逐点核验后才启用 Y 轴镜像。"""
    if place.angle_deg % 90:
        raise ValueError("任意角度尚无独立几何核验")
    if place.side == c.BoardSide.BOTTOM and not bottom_pad_centers:
        raise ValueError("Bottom 镜像尚无独立实测核验")
    if place.side not in (c.BoardSide.TOP, c.BoardSide.BOTTOM):
        raise ValueError("未知板面")

    def point(x: float, y: float) -> tuple[float, float]:
        # 嘉立创底层采用 Y 轴镜像后再按器件角度旋转。只有独立实测焊盘中心逐点
        # 一致时才允许走这条路径，禁止仅凭角度猜测镜像方向。
        if place.side == c.BoardSide.BOTTOM:
            y = -y
        for _ in range(int(place.angle_deg % 360 / 90)):
            x, y = -y, x
        return round(place.x_mil + x, 10), round(place.y_mil + y, 10)

    def _project_box(raw: object, source: str) -> c.BBoxMil:
        _box(raw)
        assert isinstance(raw, dict)
        a, b = point(raw["minX"], raw["minY"])
        x, y = point(raw["maxX"], raw["maxY"])
        return c.BBoxMil(
            min_x_mil=min(a, x),
            min_y_mil=min(b, y),
            max_x_mil=max(a, x),
            max_y_mil=max(b, y),
            source=source,
            verified=True,
        )

    def box(key: str) -> c.BBoxMil:
        return _project_box(shape.get(key), "LIB_Footprint.getGeometry." + key)

    pads = {}
    pad_bounds: dict[str, c.BBoxMil] = {}
    drilled = False
    if not isinstance(shape.get("pads"), list) or not shape["pads"]:
        raise ValueError("焊盘几何缺失")
    for pad in shape["pads"]:
        if not isinstance(pad, dict) or any(
            type(pad.get(k)) not in (int, float) or not isfinite(pad[k])
            for k in ("x", "y", "width", "height", "rotation")
        ):
            raise ValueError("焊盘坐标或尺寸无效")
        key = pad.get("padId")
        layers = pad.get("layerIds")
        if (
            not isinstance(key, str)
            or not key
            or key in pads
            or min(pad["width"], pad["height"]) <= 0
            or not isinstance(layers, list)
            or not layers
            or any(type(i) is not int for i in layers)
        ):
            raise ValueError("焊盘身份或层缺失")
        if any(k in pad for k in ("holeType", "holeDiameter", "slotSize")):
            drilled = True
        elif place.side == c.BoardSide.TOP and layers != [1]:
            raise ValueError("焊盘跨层证据不足")
        elif place.side == c.BoardSide.BOTTOM and layers != [2]:
            raise ValueError("焊盘跨层证据不足")
        center = point(pad["x"], pad["y"])
        if place.side == c.BoardSide.BOTTOM:
            assert bottom_pad_centers is not None
            measured = bottom_pad_centers.get(key)
            if measured is None:
                raise ValueError("Bottom 焊盘缺少独立实测中心")
            if hypot(center[0] - measured[0], center[1] - measured[1]) > 1.0:
                raise ValueError("Bottom 焊盘独立实测中心不一致")
        pad_box = _project_box(pad.get("bbox"), "LIB_Footprint.getGeometry.pad.bbox")
        pad_angle = (
            (place.angle_deg - pad["rotation"]) % 360
            if place.side == c.BoardSide.BOTTOM
            else (place.angle_deg + pad["rotation"]) % 360
        )
        pads[key] = (*center, pad["width"], pad["height"], pad_angle)
        pad_bounds[key] = pad_box
    if place.side == c.BoardSide.BOTTOM:
        assert bottom_pad_centers is not None
        extra = set(bottom_pad_centers) - {str(pad.get("padId")) for pad in shape["pads"]}
        if extra:
            raise ValueError("Bottom 实测焊盘中心含未知焊盘")
        if len(bottom_pad_centers) != len(shape["pads"]):
            raise ValueError("Bottom 实测焊盘中心覆盖不完整")
    return PhysicalGeometry(
        box("bodyBBox"),
        box("fullBBox"),
        box("courtyardBBox") if shape.get("courtyardBBox") is not None else None,
        pads,
        drilled,
        pad_bounds,
    )


def physical_geometry(graph: c.UnifiedCircuitGraph, raw: object) -> dict[str, PhysicalGeometry]:
    pcb_evidence(graph, raw)
    assert isinstance(raw, dict)
    shapes = {r["uuid"]: r["result"] for r in raw["footprints"]}
    result = {}
    for uid, place in graph.pcb_placements.items():
        try:
            result[uid] = project_shape(shapes[graph.components[uid].footprint_uuid], place)
        except ValueError:
            # 缺证的实例不发布包围盒，由预检拒绝。
            continue
    return result


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if isfinite(val) else None


def archive_pad_geometry(
    snapshot: SchematicSnapshot, graph: c.UnifiedCircuitGraph
) -> tuple[dict[str, c.BBoxMil], dict[str, bool], dict[str, str]]:
    """仅从同归档 FOOTPRINT 记录离线提取顶层正交焊盘绝对包围盒与全板通孔标志。"""
    if snapshot.archive_sha256 != graph.provenance.archive_sha256:
        raise ValueError("归档摘要与统一图不匹配")
    footprints = {d.uuid: d for d in snapshot.documents if d.kind == "FOOTPRINT"}
    pad_keys: dict[tuple[str, str], str] = {
        (pad.component_unique_id, pad.pad_id): key for key, pad in graph.pads.items()
    }
    pad_bounds: dict[str, c.BBoxMil] = {}
    through_hole: dict[str, bool] = {}
    projection_failures: dict[str, str] = {}
    for uid, comp in sorted(graph.components.items()):
        place = graph.pcb_placements.get(uid)
        doc = footprints.get(comp.footprint_uuid or "")
        if place is None or doc is None:
            continue
        drilled = False
        doc_pads = [r for r in doc.records if r.kind == "PAD"]
        for row in doc_pads:
            hole = row.data.get("hole")
            if isinstance(hole, dict):
                hw_val = _finite_float(hole.get("width"))
                hh_val = _finite_float(hole.get("height"))
                if (hw_val is not None and hw_val > 0) or (hh_val is not None and hh_val > 0):
                    drilled = True
            elif row.data.get("layerId") == 12:
                drilled = True
        if doc_pads:
            through_hole[uid] = drilled
        if place.side != c.BoardSide.TOP or place.angle_deg % 90:
            projection_failures[uid] = (
                f"{place.side.value} 层镜像或非正交角({place.angle_deg}°)尚无独立几何核验"
            )
            continue
        turns = int(place.angle_deg % 360 / 90)
        for row in doc_pads:
            key = pad_keys.get((uid, row.local_id))
            default_pad = row.data.get("defaultPad")
            if key is None or not isinstance(default_pad, dict):
                continue
            cx = _finite_float(row.data.get("centerX"))
            cy = _finite_float(row.data.get("centerY"))
            w = _finite_float(default_pad.get("width"))
            h = _finite_float(default_pad.get("height"))
            rot = _finite_float(row.data.get("padAngle", 0))
            if cx is None or cy is None or w is None or h is None or rot is None or min(w, h) <= 0:
                continue
            lx, ly = cx, cy
            for _ in range(turns):
                lx, ly = -ly, lx
            gx = round(place.x_mil + lx, 10)
            gy = round(place.y_mil + ly, 10)
            rad = radians((place.angle_deg + rot) % 360)
            ca, sa = abs(cos(rad)), abs(sin(rad))
            hw = (w * ca + h * sa) / 2.0
            hh = (w * sa + h * ca) / 2.0
            pad_bounds[key] = c.BBoxMil(
                min_x_mil=round(gx - hw, 10),
                min_y_mil=round(gy - hh, 10),
                max_x_mil=round(gx + hw, 10),
                max_y_mil=round(gy + hh, 10),
                source="ARCHIVE_FOOTPRINT.PAD",
                verified=True,
            )
    return pad_bounds, through_hole, projection_failures


def build_layout_evidence(
    graph: c.UnifiedCircuitGraph,
    *,
    snapshot: SchematicSnapshot | None = None,
    pcb_check: object | None = None,
    bottom_pad_centers: dict[str, dict[str, tuple[float, float]]] | None = None,
) -> LayoutEvidence:
    """将已核实的归档与原生封装几何桥接为 LayoutEvidence，绝不伪造缺失硬约束。"""
    body_bounds: dict[str, c.BBoxMil] = {}
    full_bounds: dict[str, c.BBoxMil] = {}
    courtyard_bounds: dict[str, c.BBoxMil] = {}
    pad_bounds: dict[str, c.BBoxMil] = {}
    through_hole: dict[str, bool] = {}
    projection_failures: dict[str, str] = {}
    parsed_regions: list[c.BBoxMil] = []
    footprint_verified: dict[str, bool] = {}

    if pcb_check is not None:
        pcb_evidence(graph, pcb_check)
        assert isinstance(pcb_check, dict)
        shapes = {r["uuid"]: r["result"] for r in pcb_check["footprints"]}
        pad_keys = {(pad.component_unique_id, pad.pad_id): key for key, pad in graph.pads.items()}
        for uid, place in sorted(graph.pcb_placements.items()):
            fp_uuid = graph.components[uid].footprint_uuid
            assert fp_uuid is not None
            shape = shapes[fp_uuid]
            # pcb_evidence 已逐实例核对工程库焊盘与封装身份，因此这里可独立确认封装已核实。
            footprint_verified[uid] = True
            # 即使底层镜像尚不能投影包围盒，库封装焊盘的钻孔/通孔属性仍是确定的。
            through_hole[uid] = any(
                any(k in p for k in ("holeType", "holeDiameter", "slotSize")) for p in shape["pads"]
            )
            try:
                geom = project_shape(
                    shape,
                    place,
                    bottom_pad_centers=(
                        bottom_pad_centers.get(uid) if bottom_pad_centers is not None else None
                    ),
                )
            except ValueError as exc:
                projection_failures[uid] = str(exc)
                continue
            body_bounds[uid] = geom.body
            full_bounds[uid] = geom.full
            if geom.courtyard is not None:
                courtyard_bounds[uid] = geom.courtyard
            for pad_id, bbox in geom.pad_bounds.items():
                pad_bounds[pad_keys[uid, pad_id]] = bbox
    elif snapshot is not None:
        pad_bounds, through_hole, projection_failures = archive_pad_geometry(snapshot, graph)

    if snapshot is not None and graph.project.board_uuid and graph.project.primary_pcb_doc_uuid:
        if snapshot.archive_sha256 != graph.provenance.archive_sha256:
            raise ValueError("归档摘要与统一图不匹配")
        versions = {d.uuid: d.version or "" for d in snapshot.documents}
        host_version = versions.get(graph.project.primary_pcb_doc_uuid, "")
        if host_version:
            host = read_host_pcb(
                snapshot,
                board=graph.project.board_uuid,
                primary_pcb=graph.project.primary_pcb_doc_uuid,
                expected_version=host_version,
            )
            try:
                for left, bottom, right, top in prohibited_boxes(host):
                    parsed_regions.append(
                        c.BBoxMil(
                            min_x_mil=left,
                            min_y_mil=bottom,
                            max_x_mil=right,
                            max_y_mil=top,
                            source="ARCHIVE_REGION.PROHIBIT",
                            verified=True,
                        )
                    )
            except ValueError:
                pass

    copper_present: bool | None = None
    routing_evidence_seen = False
    for warning in graph.coverage.warnings:
        if warning.code == "ROUTING_EVIDENCE":
            routing_evidence_seen = True
            for row in warning.details.get("records", []):
                if (
                    isinstance(row, list)
                    and len(row) >= 2
                    and str(row[1])
                    in {
                        "POUR",
                        "POURED",
                        "LAYER_FILL",
                        "FILL",
                        "COPPER",
                    }
                ):
                    copper_present = True
                    break
    if (
        copper_present is None
        and routing_evidence_seen
        and graph.pcb_routing_primitives is not None
        and not graph.pcb_routing_primitives
    ):
        # 归档逐图元核验已完成、无任何图元，且记录清单无铺铜类条目，方可判为“无铜皮”。
        copper_present = False

    return LayoutEvidence(
        graph_digest=graph.graph_digest,
        clearance_mil=None,
        pad_bounds=pad_bounds,
        through_hole=through_hole,
        interface={},
        keepouts=None,
        obstacles=None,
        copper_present=copper_present,
        body_bounds=body_bounds,
        full_bounds=full_bounds,
        courtyard_bounds=courtyard_bounds,
        projection_failures=projection_failures,
        parsed_regions=tuple(parsed_regions),
        footprint_verified=footprint_verified,
    )
