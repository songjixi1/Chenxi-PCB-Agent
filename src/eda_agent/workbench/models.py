"""工作台只读三维模型。复用机械检查的板厚、唯一归属和压缩包验证。"""

from __future__ import annotations

from io import BytesIO
from math import isfinite
from pathlib import Path
from zipfile import ZipFile

from eda_agent.pcb_organizer._obj_mesh import OBJ_MAX_BYTES, Box, _tokens, parse_obj_mesh

from .geometry import Row


def _mm(box: list[float]) -> Box:
    lft, low, right, high = (round(v * 0.0254, 8) for v in box)
    return lft, low, right, high


def _materials(archive: ZipFile) -> dict[str, int]:
    """读取嘉立创 MTL 的漫反射颜色，缺失时以中性灰色显示。"""
    colors: dict[str, int] = {}
    name = ""
    for row in _tokens(archive, "components.mtl"):
        if row[0] == "newmtl":
            name = " ".join(row[1:])
        elif name and row[0] == "Kd" and len(row) == 4:
            values = [float(v) for v in row[1:]]
            if all(isfinite(v) for v in values):
                r, g, b = (round(255 * min(1, max(0, v))) for v in values)
                colors[name] = (r << 16) | (g << 8) | b
    return colors


def load_scene(path: Path, project: Row) -> Row:
    """渲染采用毫米世界坐标，顶面为零。只交付明确归属的器件，不显示旧板铜层。"""
    pcb = next(v for v in project["views"] if v["id"] == "pcb")
    parts = {c["ref"]: c for c in pcb["components"]}
    if not parts or len(parts) != len(pcb["components"]) or pcb["unit"] != "mil":
        raise ValueError("板上器件标识或坐标单位无法核实")
    xy = {k: _mm(c.get("fp_box") or c["box"]) for k, c in parts.items()}
    sides = {k: str(c["base"]["side"]).lower() for k, c in parts.items()}
    planar = frozenset(
        k for k, c in parts.items() if c["pads"] and not any(p["through"] for p in c["pads"])
    )
    with path.open("rb") as f:
        raw = f.read(OBJ_MAX_BYTES + 1)
    (bottom, top), boxes, lost = parse_obj_mesh(raw, _mm(pcb["bbox"]), xy, sides, planar=planar)
    if not boxes:
        raise ValueError("OBJ 与本工程无可核实的器件对应")
    # 原始压缩包已经按连通片和封装投影分配过器件。再按唯一实体范围还原面，
    # 不将相交区的歧义面猜给邻件，避免拖动后把另一器件的实体一起带走。
    meshes: dict[str, Row] = {}
    indices: dict[str, dict[int, int]] = {}
    vertices: list[tuple[float, float, float]] = []
    ambiguous: set[str] = set()
    owners: dict[int, set[str]] = {}

    def candidates(i: int) -> set[str]:
        if i not in owners:
            x, y, z = vertices[i]
            owners[i] = {
                k
                for k, (left, b, a, r, t, h) in boxes.items()
                if left <= x <= r and b <= y <= t and a <= z <= h
            }
        return owners[i]

    with ZipFile(BytesIO(raw)) as archive:
        colors = _materials(archive)
        color = 0xADBCCD
        faces = 0
        for fields in _tokens(archive, "components.obj"):
            kind = fields[0]
            if kind == "usemtl":
                color = colors.get(" ".join(fields[1:]), 0xADBCCD)
            elif kind == "v":
                if len(vertices) >= 500_000:
                    raise ValueError("原生三维预览顶点超过 50 万")
                vertices.append((float(fields[1]), float(fields[2]), float(fields[3])))
            elif kind == "f":
                faces += 1
                if faces > 1_000_000:
                    raise ValueError("原生三维预览三角面超过 100 万")
                a, b, c = (int(t.partition("/")[0]) - 1 for t in fields[1:])
                if all(bottom <= vertices[i][2] <= top for i in (a, b, c)):
                    continue
                keys = candidates(a) & candidates(b) & candidates(c)
                if len(keys) != 1:
                    ambiguous.update(keys)
                    continue
                key = next(iter(keys))
                if key not in meshes:
                    left, y, z, r, t, h = boxes[key]
                    meshes[key] = dict(xyz=[], faces=[], bounds=[left, y, z - top, r, t, h - top])
                    indices[key] = {}
                mesh = meshes[key]
                local = indices[key]
                for i in (a, b, c):
                    if i not in local:
                        x, y, z = vertices[i]
                        local[i] = len(local)
                        mesh["xyz"].extend((round(x, 5), round(y, 5), round(z - top, 5)))
                    mesh["faces"].append(local[i])
                mesh["faces"].append(color)
    valid = {parts[k]["id"]: m for k, m in meshes.items() if k not in ambiguous}
    if not valid:
        raise ValueError("无法唯一分配三角面，请核对模型与工程版本")
    return dict(
        ok=True,
        scope=project["scope"],
        thickness=round(top - bottom, 6),
        meshes=valid,
        missing=[k for k, c in parts.items() if c["id"] not in valid],
        unassigned=lost,
    )
