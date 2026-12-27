"""工程判断仅解释设计取舍。实读连接、资料来源与距离均由执行器核对。"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from .local_design import has_model
from .local_skill import Row
from .stage1_ledger import digest


def package_dimensions(part: Row, spec: Row, documents: Row, cache: Row) -> Row:
    """区分方形四边引脚封装本体与含脚跨度，不改本板封装。"""
    outlines = []
    pads = part["pads"]
    count = len(pads)
    for name in spec["packages"]:
        m = re.fullmatch(r"(LQFP|TQFP)-(\d+)\(([\d.]+)[x×]\3\)", name, re.I)
        if not m or int(m[2]) != count or count % 4:
            raise ValueError("多重封装标注的系列或脚数不一致")
        outlines.append((m[1].upper(), float(m[3])))
    if len(outlines) != 2 or len(set(outlines)) != 2 or outlines[0][0] != outlines[1][0]:
        raise ValueError("无法区分本体和含脚跨度")
    family = outlines[0][0]
    bounds = sorted(v for _, v in outlines)
    key = spec["outline_manual"]
    if documents[key]["origin"] != "原厂域名":
        raise ValueError("封装歧义需原厂订货表和机械外形图")
    pages = cache[key]["text"]
    identity = pages[spec["order_page"]]
    drawing = pages[spec["outline_page"]]
    order = re.search(
        rf"(?m)^{re.escape(part['mpn'])}\s+[^\n]*?{family}\s+\((\w+)\)\s*\|\s*{count}\b", identity
    )
    pitch = re.search(rf"\b{count - 4}X\s+(\d+(?:\.\d+)?)\b", drawing)
    if (
        not order
        or not pitch
        or "PACKAGE OUTLINE" not in drawing
        or family not in drawing
        or f"{order[1]}{count:04d}" not in drawing
        or "millimeters" not in drawing
    ):
        raise ValueError("订货变体与封装图未对应")
    spans = {
        round((float(a) + float(b)) / 2, 4)
        for a, b in re.findall(r"(?m)^(\d+\.\d+)\n(\d+\.\d+)$", drawing)
        if float(a) > float(b)
    }
    if not set(bounds) <= spans:
        raise ValueError("尺寸与原厂标注公差不符")
    step = float(pitch[1])
    for axis, other in (("x", "y"), ("y", "x")):
        for bound in (min, max):
            edge = bound(p[axis] for p in pads)
            row = sorted(p[other] for p in pads if p[axis] == edge)
            if len(row) != count // 4 or any(
                abs((y - x) * 0.0254 - step) > 0.002 for x, y in zip(row, row[1:], strict=False)
            ):
                raise ValueError("本板焊盘排布与原厂脚距不符")
    return dict(
        body_mm=bounds[0],
        span_mm=bounds[1],
        pitch_mm=step,
        interpretation="两种标注与本体和含脚跨度相符，实际焊盘长度和排距仍需制板复核",
    )


def mounting_hole(part: Row) -> bool:
    pads = part["pads"]
    return bool(
        len(pads) == 1
        and pads[0].get("through_hole")
        and pads[0].get("hole_w", 0) > 0
        and not pads[0]["net"]
        and re.search(r"螺丝|螺钉|安装孔|mounting[ _-]?hole", str(part.get("mpn")), re.I)
    )


def mapped_pins(part: Row, actual: Row) -> Row:
    pads = {str(p["num"]): p for p in part["pads"]}
    if (
        not part["fp_verified"]
        or part["fp_reference_conflict"]
        or not actual
        or set(actual) != set(pads)
        or len(pads) != len(part["pads"])
    ):
        raise ValueError("封装或逐脚映射不唯一")
    mapped = {}
    for k, p in actual.items():
        (pad,) = p["pads"]
        net = p["resolved_net"] or ""
        if (
            not p["name"]
            or p["status"] == "CONFLICT"
            or pad["id"] != pads[k]["id"]
            or pad["number"] != k
            or pad["state"] == "CONFLICT"
            or net
            and pad["state"] != "MATCHED"
            or any((v or "") != net for v in (p["schematic_net"], pad["pcb_net"], pads[k]["net"]))
        ):
            raise ValueError(f"{k} 脚图板实接或焊盘身份不符")
        mapped[k] = dict(name=p["name"], net=net, pad=pad["id"])
    return mapped


def source_evidence(home: Path, cache: Row, part: Row, spec: Row) -> tuple[Row, list[str]]:
    from .local_audit import SOURCES, original

    proof: Row = {}
    floating = []
    for ref in spec["references"]:
        key = ref["manual"]
        source = original(home, key, cache)
        raw = " ".join(source["text"].values())
        model = ref.get("family", part["mpn"])
        page = ref["page"]
        quote = ref["quote"]
        url = urlsplit(source["proof"]["url"])
        host = url.hostname or ""
        if (
            url.scheme != "https"
            or not isinstance(page, int)
            or len(quote.strip()) < 8
            or quote not in source["text"][page]
            or not source["proof"]["images"].get(f"page-{page}.png")
            or not has_model(raw, model)
            or not part["mpn"].casefold().startswith(model.casefold())
            or model != part["mpn"]
            and (len(model) < 5 or not re.search(r"\d", model))
        ):
            raise ValueError("参考型号、图页或引文未核实")
        official = any(
            (host == domain or host.endswith("." + domain))
            and spec["manufacturer"].casefold() in brands
            for domain, brands in SOURCES.items()
        )
        if model != part["mpn"] and not official:
            raise ValueError("非原厂资料缺完整型号，无法确认系列适用性")
        proof.setdefault(
            key, dict(**source["proof"], origin="原厂域名" if official else "镜像，未经原厂核实")
        )
        if re.search(r"(?:center.to.center|中心距).{0,64}(?:mm|毫米)", quote, re.I):
            raise ValueError("有明确中心距要求，请用逐件 rules 核验，不能以工程判断替代")
        if (
            spec["basis"] in ("布局图参考", "跨封装参考")
            and re.search(r"布局|layout|placement", quote, re.I)
            and official
            and re.search(r"(?:figure|图)\s*[\d.-]+", quote, re.I)
        ):
            proof[key]["layout_page"] = page
        # 仅识别同一原厂脚表行中明确许可的正向表述，保留原始引文。
        if official and has_model(source["text"][page], model):
            for m in re.finditer(
                r"(?m)^([A-Za-z]\w*)\s+(\d+)\s+[IO]\b[^\n]*(?:\n[^\n]*){0,2}?"
                r"\b\1\s+(?:can|may) be left floating\.",
                quote,
            ):
                floating.append(f"{m[2]}:{m[1]}")
    if not proof:
        raise ValueError("缺少实读资料，需补充关键依据")
    if spec["basis"] in ("布局图参考", "跨封装参考") and not any(
        "layout_page" in v for v in proof.values()
    ):
        raise ValueError("图示参考缺原厂布局页")
    return proof, floating


def evaluate(
    home: Path,
    d: str,
    spec: Row,
    parts: Row,
    pins: Row,
    cache: Row,
    before: Row,
    at: Row,
    data: Row,
    mechanical: Row,
) -> Row:
    from .local_audit import CRITICAL, check_pair

    part = parts[d]
    attrs = part["part_identity"]
    if (
        not part["mpn"]
        or not spec["manufacturer"]
        or not spec["packages"]
        or attrs.get("Manufacturer Part") != [part["mpn"]]
        or attrs.get("Manufacturer") != [spec["manufacturer"]]
        or attrs.get("Supplier Footprint") != spec["packages"]
        or attrs.get("Variant", []) != spec.get("variants", [])
        or any(
            not isinstance(spec[k], str) or len(spec[k].strip()) < 8
            for k in ("search", "decision", "limitation")
        )
    ):
        raise ValueError("工程判断缺厂商、型号、封装、变体、查找记录或具体取舍")
    actual = pins[d]
    mapped = mapped_pins(part, actual)
    basis = spec["basis"]
    review = dict(
        mode="工程判断",
        basis=basis,
        identity=part["mpn"],
        mapped=mapped,
        evidence=digest(spec),
        decision=spec["decision"],
        limitation=spec["limitation"],
    )
    if basis in ("接口机械核对", "开关触点核对"):
        if not all(p["name"] == k for k, p in actual.items()) or len(spec["packages"]) != 1:
            raise ValueError("无法按纯编号触点核对，需检查实际功能")
        aperture = [x for x in mechanical.get("connector_access", []) if x["designator"] == d]
        if basis == "接口机械核对":
            if (
                len(aperture) != 1
                or d in data.get("poses", {})
                and (d not in data.get("interface_moves", []) or not aperture[0]["corridor_clear"])
            ):
                raise ValueError("接口插拔方向、空间或移动授权不完整")
        elif (
            aperture
            or len(actual) not in (2, 4)
            or len({p["net"] for p in mapped.values() if p["net"]}) != 2
            or (
                (d in data.get("poses", {}) or list(before[d]) != list(at[d]))
                and (
                    not data.get("board_sections")
                    or len(spec.get("access", "").strip()) < 8
                    or not mechanical
                    or mechanical.get("collisions_3d")
                    or mechanical.get("keepout_violations")
                )
            )
        ):
            raise ValueError("双网络开关移动需整板机械检查和操作空间说明")
        return dict(
            **review,
            documents={},
            measurements=[],
            access=aperture,
            pose=at[d],
            size_mil=[part["w"], part["h"]],
            side=part["side"],
        )
    if basis not in ("布局图参考", "跨封装参考", "文字或应用电路"):
        raise ValueError("必须区分图示、文字与跨封装参考")
    docs, floating = source_evidence(home, cache, part, spec)
    if len(spec["packages"]) > 1 and (d in data.get("poses", {}) or list(before[d]) != list(at[d])):
        review["dimensions"] = package_dimensions(part, spec, docs, cache)
    rows = []
    for pair in data.get("pairs", []):
        left, right = pair.split(":")
        anchor, k = left.rsplit(".", 1)
        if anchor != d:
            continue
        rule = dict(
            pin=k,
            to=right,
            net=mapped[k]["net"],
            level="建议",
            quote="工程比较，无原厂限值",
            condition="实读同网焊盘",
            decision=spec["decision"],
            tradeoff=spec["limitation"],
        )
        rows.append(check_pair(parts, pins, d, rule, before, at))
    if not rows or not any(actual[r["rule"]["pin"]]["name"].upper() in CRITICAL for r in rows):
        raise ValueError("本实例未测关键引脚到外围的实际距离")
    measured = {r["rule"]["pin"] for r in rows}
    unmeasured = {
        k for k, p in mapped.items() if p["net"] and p["name"].upper() in CRITICAL
    } - measured
    reasons = spec.get("unmeasured", {})
    if any(not isinstance(reasons.get(k), str) or len(reasons[k].strip()) < 8 for k in unmeasured):
        raise ValueError(f"关键脚 {sorted(unmeasured)} 缺测量或未说明无对应外围的原因")
    return dict(
        **review,
        documents=docs,
        measurements=rows,
        allowed_open=floating,
        unmeasured={k: reasons[k] for k in sorted(unmeasured)},
    )
