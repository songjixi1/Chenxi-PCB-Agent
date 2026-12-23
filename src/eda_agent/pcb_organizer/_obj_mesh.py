"""嘉立创原生 OBJ 的毫米世界包围盒。仅读取内存中的两个文件，不解包到磁盘。"""

from array import array
from collections import Counter
from collections.abc import Iterator
from functools import reduce
from io import BytesIO
from math import isfinite
from stat import S_ISLNK
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

OBJ_MAX_BYTES = 24 * 1024**2
Box = tuple[float, float, float, float]
Bounds = tuple[float, float, float, float, float, float]


def _validate(archive: ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > 1000 or sum(e.file_size for e in entries) > 100 * 1024**2:
        raise ValueError("OBJ 文件过多或解压体积过大")
    seen: set[str] = set()
    for entry in entries:
        name = entry.orig_filename
        if (
            name != entry.filename
            or "\\" in name
            or ":" in name
            or any(not p or p.endswith((".", " ")) for p in name.removesuffix("/").split("/"))
            or name.casefold() in seen
            or S_ISLNK(entry.external_attr >> 16)
            or entry.flag_bits & 1
            or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
        ):
            raise ValueError("OBJ 压缩包路径、重复条目或压缩方式不安全")
        seen.add(name.casefold())
    if not {"components.obj", "components.mtl"} <= set(archive.namelist()):
        raise ValueError("缺少 components.obj 或 components.mtl")


def _tokens(archive: ZipFile, name: str) -> Iterator[list[str]]:
    with archive.open(name) as stream:
        while line := stream.readline(65537):
            if len(line) > 65536:
                raise ValueError("OBJ/MTL 行过长")
            fields = line.decode("utf-8-sig").partition("#")[0].split()
            if fields:
                yield fields


def _union(a: Bounds, b: Bounds) -> Bounds:
    return (
        min(a[0], b[0]),
        min(a[1], b[1]),
        min(a[2], b[2]),
        max(a[3], b[3]),
        max(a[4], b[4]),
        max(a[5], b[5]),
    )


def _groups(archive: ZipFile, names: set[str]) -> Iterator[tuple[str, list[Bounds]]]:
    """同一材质可能跨器件。按共享顶点归并三角面，分段释放并查集。"""
    materials: set[str] = set()
    for fields in _tokens(archive, "components.mtl"):
        if fields[0] == "newmtl":
            name = " ".join(fields[1:])
            if not name or name in materials or len(materials) >= 65536:
                raise ValueError("OBJ 材质缺失、重复或过多")
            materials.add(name)
    vertices = array("d")
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def fragments() -> list[Bounds]:
        boxes: dict[int, Bounds] = {}
        for i in parent:
            key = find(i)
            x, y, z = vertices[3 * i : 3 * i + 3]
            point = (x, y, z, x, y, z)
            boxes[key] = _union(boxes[key], point) if key in boxes else point
        parent.clear()
        return list(boxes.values())

    obj = group = material = ""
    for fields in _tokens(archive, "components.obj"):
        kind = fields[0]
        if kind in {"o", "g", "usemtl"}:
            if parent:
                yield group or obj, fragments()
            value = " ".join(fields[1:])
            if kind == "usemtl":
                if value not in materials:
                    raise ValueError("OBJ 引用了未声明的材质")
                material = value
            elif kind == "o":
                obj, group = value if value in names else "", ""
            else:
                group = value if value in names else ""
                if group and obj and group != obj:
                    raise ValueError("OBJ 对象与分组位号冲突")
        elif kind == "v":
            x, y, z = map(float, fields[1:])
            if not all(map(isfinite, (x, y, z))) or len(vertices) >= 3 * 2_000_000:
                raise ValueError("OBJ 顶点无效或过多")
            vertices.extend((x, y, z))
        elif kind == "f":
            if not material or len(fields) != 4:
                raise ValueError("仅支持带材质的嘉立创三角面 OBJ")
            a, b, c = (int(token.partition("/")[0]) - 1 for token in fields[1:])
            if min(a, b, c) < 0 or max(a, b, c) >= len(vertices) // 3 or len({a, b, c}) < 3:
                raise ValueError("OBJ 顶点索引无效")
            root = find(a)
            parent[find(b)] = parent[find(c)] = root
    if parent:
        yield group or obj, fragments()


def _is_board(box: Bounds, outline: Box) -> bool:
    x, y, z, r, t, h = box
    return 0.05 <= h - z <= 20 and all(
        abs(a - b) <= 0.1 for a, b in zip((x, y, r, t), outline, strict=True)
    )


def _continuous(fragments: list[Bounds], axis: int) -> bool:
    """同材质碎片的投影中有间隙时，不能把整段当矩形板体。"""
    end = min(box[axis] for box in fragments)
    for box in sorted(fragments, key=lambda b: b[axis]):
        if box[axis] > end + 1e-5:
            return False
        end = max(end, box[axis + 3])
    return True


def _boards(fragments: list[Bounds], outline: Box) -> list[Bounds]:
    # 板体可与器件共用材质，也可由顶点索引不相连的上下表面组成。
    matches = [b for b in fragments if _is_board(b, outline)]
    if matches or len(fragments) == 1:
        return matches
    edges = [
        b
        for b in fragments
        if any(abs(b[i] - edge) <= 0.1 for i, edge in zip((0, 1, 3, 4), outline, strict=True))
    ]
    if len(edges) > 1:
        merged = reduce(_union, edges)
        if _is_board(merged, outline) and all(_continuous(edges, i) for i in (0, 1)):
            matches.append(merged)
    return matches


def parse_obj_mesh(
    raw: bytes,
    outline: Box,
    footprints: dict[str, Box],
    sides: dict[str, str],
    *,
    planar: frozenset[str] = frozenset(),
) -> tuple[tuple[float, float], dict[str, Bounds], int]:
    """返回板面 Z 区间、唯一归属的真实包围盒和未能归属的片段数。坐标均为毫米。"""
    if not 0 < len(raw) <= OBJ_MAX_BYTES:
        raise ValueError("OBJ 压缩包为空或过大")
    boards: list[Bounds] = []
    parts: list[tuple[str, Bounds]] = []
    try:
        with ZipFile(BytesIO(raw)) as archive:
            _validate(archive)
            for name, fragments in _groups(archive, set(sides)):
                if len(parts) + len(fragments) > 500_000:
                    raise ValueError("OBJ 片段过多")
                if not name:
                    boards.extend(_boards(fragments, outline))
                if len(boards) > 1:
                    raise ValueError("OBJ 板体不唯一")
                parts.extend((name, b) for b in fragments)
    except (BadZipFile, NotImplementedError, EOFError, ZlibError) as exc:
        raise ValueError("OBJ 压缩包损坏或格式不支持") from exc
    if len(boards) != 1:
        raise ValueError("OBJ 板体与板框不符或板厚不唯一")
    bottom, top = boards[0][2], boards[0][5]
    meshes: dict[str, Bounds] = {}
    uncertain: set[str] = set()
    counts: Counter[str] = Counter()
    lost = 0
    for name, box in parts:
        x, y, z, r, t, h = box
        if z >= bottom and h <= top:
            continue
        for gap in (1e-5, 0.35):
            candidates = [
                key
                for key, (a, b, c, d) in footprints.items()
                if (not name or key == name)
                and a - gap <= x
                and b - gap <= y
                and c + gap >= r
                and d + gap >= t
            ]
            if candidates:
                break
        # 通孔件可穿板，只有候选均为贴片时才按板面消除投影歧义。
        if len(candidates) > 1 and planar.issuperset(candidates) and (z >= bottom or h <= top):
            side = "top" if h > top else "bottom"
            candidates = [key for key in candidates if sides[key] == side]
        if len(candidates) != 1:
            lost += 1
            uncertain.update(candidates)
            if name:
                uncertain.add(name)
            continue
        key = candidates[0]
        counts[key] += 1
        meshes[key] = _union(meshes[key], box) if key in meshes else box
    for key, box in list(meshes.items()):
        visible = box[5] > top if sides[key] == "top" else box[2] < bottom
        if key in uncertain or not visible:
            del meshes[key]
            lost += counts[key]
    return (bottom, top), meshes, lost
