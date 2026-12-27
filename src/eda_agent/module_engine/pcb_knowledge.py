"""八篇 PCB 工程知识的按需轻量加载器。

设计边界：
- 仅按客观电路特征（模块功能证据、引脚电气语义、机械接口/安装孔、器件规模）动态选择相关知识文档；
- 严禁靠位号前缀或测试工程名硬编码；
- 所有输出均明确标示为「通用工程经验参考」，严禁冒充原厂数据手册硬性要求；
- 单次输出摘要严格控制在 2 KB（<= 1950 字符）以内，避免上下文膨胀。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

Row = dict[str, Any]

_MAX_SUMMARY_CHARS = 1950

_KNOWLEDGE_FILES: tuple[tuple[str, str], ...] = (
    ("01", "01-通用布局原则.md"),
    ("02", "02-机械结构与接口布局.md"),
    ("03", "03-电源电路布局.md"),
    ("04", "04-数字电路与MCU布局.md"),
    ("05", "05-模拟电路与采样布局.md"),
    ("06", "06-电机驱动与大电流布局.md"),
    ("07", "07-丝印与可维护性.md"),
    ("08", "08-布局完成检查清单.md"),
)

_POWER_HINT_RE = re.compile(
    r"(?i)(?:开关|功率|稳压|电源|buck|boost|ldo|dc-?dc|converter|regulator)"
)
_MOTOR_PIN_RE = re.compile(r"(?i)^(?:VM|VMOT|OUT[12]|ISEN|ISENSE|PHASE|DRV|AIN[12]|BIN[12])$")
_MCU_PIN_RE = re.compile(
    r"(?i)^(?:SWDIO|SWCLK|NRST|RESET|VCORE|ROSC|XTAL|OSC_IN|OSC_OUT|BOOT[01])$"
)
_ANALOG_PIN_RE = re.compile(
    r"(?i)^(?:IN\d*[+-]|[1-4]IN[+-]|VREF|AREF|ADC_IN\d*|VSENSE|SENSE|SHUNT|AIN\d*)$"
)
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")


def _knowledge_dir() -> Path:
    root = Path(__file__).resolve().parents[3]
    return root / "knowledge" / "pcb"


def _extract_doc_digest(path: Path, max_points: int = 2) -> tuple[str, list[str]]:
    """从真实知识 Markdown 文件动态提取标题与精炼核心条目（绝不硬编码副本）。"""
    if not path.is_file():
        return path.stem, []
    title = path.stem
    points: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# "):
            title = line[2:].strip()
            continue
        if line.startswith(("- ", "* ")) or re.match(r"^\d+\.\s+", line):
            body = re.sub(r"^(?:[-*]|\d+\.)\s+", "", line).strip()
            # 去掉冗长 Markdown 强调星号与括号备注，保留高密度核心句
            clean = _BOLD_RE.sub(r"\1", body).replace("`", "")
            # 截取第一句，保证单条极度精炼
            first_sentence = re.split(r"[。；]", clean)[0].strip()
            if len(first_sentence) > 54:
                first_sentence = first_sentence[:53].rstrip("，、, ") + "…"
            if first_sentence:
                points.append(first_sentence)
            if len(points) >= max_points:
                break
    return title, points


def _as_dict(val: object) -> Row:
    return val if isinstance(val, dict) else {}


def _as_list(val: object) -> list[Any]:
    return val if isinstance(val, list) else []


def _collect_signals(ctx: Row, *, focused: bool) -> dict[str, str]:
    """根据 project_context 中的客观结构化证据推导应触发哪些工程知识条目。"""
    reasons: dict[str, str] = {}
    board_brief = _as_dict(ctx.get("board_brief"))
    modules = _as_list(ctx.get("modules"))
    components = _as_list(ctx.get("components"))
    manual_review = _as_dict(ctx.get("manual_review"))

    # 1. 机械结构与接口特征（02）
    conns = _as_list(board_brief.get("connectors"))
    mounts = _as_list(board_brief.get("mounting_parts"))
    outline = _as_dict(board_brief.get("outline_mm"))
    if conns or mounts or (outline.get("kind") and outline.get("kind") != "RECTANGLE"):
        reasons["02"] = "存在接插件/安装孔或异形板框"

    # 2. 收集客观引脚名、引脚数与模块功能证据
    pin_names: set[str] = set()
    max_pin_count = 0
    for comp in components:
        if not isinstance(comp, dict):
            continue
        pins = _as_list(comp.get("pins"))
        max_pin_count = max(max_pin_count, len(pins))
        for p in pins:
            if isinstance(p, dict) and p.get("name"):
                pin_names.add(str(p["name"]).strip())

    # 也从 manual_review.groups 中读取已核实引脚名（仅限已匹配实例）
    for grp in _as_list(manual_review.get("groups")):
        if not isinstance(grp, dict):
            continue
        if focused and components:
            member_des = {str(c.get("des") or "") for c in components if isinstance(c, dict)}
            if not member_des.intersection(_as_list(grp.get("designators"))):
                continue
        for cit in _as_list(grp.get("citations")):
            if isinstance(cit, dict):
                cit_pins = _as_dict(cit.get("pins"))
                pin_names.update(str(v).strip() for v in cit_pins.values() if v)

    # 3. 电源开关/稳压特征（03）
    has_power = False
    for mod in modules:
        if not isinstance(mod, dict):
            continue
        fe = _as_dict(mod.get("function_evidence"))
        hint = str(fe.get("hint") or "")
        roles = _as_dict(fe.get("roles"))
        if _POWER_HINT_RE.search(hint) or bool(roles.get("power_loop")):
            has_power = True
            break
    ch_plan = _as_dict(board_brief.get("channel_plan"))
    ch_rails = _as_list(ch_plan.get("rails"))
    if not has_power and ch_rails:
        if any(r.get("direction") == "CANDIDATE" for r in ch_rails if isinstance(r, dict)):
            has_power = True
    if not has_power and {"VIN", "VOUT", "PH", "SW", "BOOT", "VSENSE"}.intersection(
        {p.upper() for p in pin_names}
    ):
        has_power = True
    if has_power:
        reasons["03"] = "识别到功率转换/稳压回路特征"

    # 4. 电机驱动与大电流特征（06）
    motor_hits = [p for p in pin_names if _MOTOR_PIN_RE.match(p)]
    if len(motor_hits) >= 2 or ({"VM", "ISEN"}.issubset({p.upper() for p in pin_names})):
        reasons["06"] = "存在桥臂/电流采样等大电流驱动引脚"

    # 5. 数字主控/MCU 特征（04）
    mcu_hits = [p for p in pin_names if _MCU_PIN_RE.match(p)]
    if mcu_hits or max_pin_count >= 24:
        reasons["04"] = "存在高引脚数数字器件或调试/时钟/复位引脚"

    # 6. 模拟采样/运放/光电阵列特征（05）
    analog_hits = [p for p in pin_names if _ANALOG_PIN_RE.match(p)]
    rep_groups = _as_list(board_brief.get("repeated_groups"))
    has_opto_or_amp = any(
        re.search(
            r"(?i)(?:opto|itr|lm324|amp|comp|adc|sensor|光|运放|比较器)", str(g.get("device") or "")
        )
        for g in rep_groups
        if isinstance(g, dict)
    )
    if (
        len(analog_hits) >= 2
        or has_opto_or_amp
        or {"IN1-", "IN1+"}.issubset({p.upper() for p in pin_names})
    ):
        reasons["05"] = "存在模拟差分输入/参考采样或传感器阵列"

    # 7. 整板通用原则（01）、丝印可维护性（07）与完成自审清单（08）
    comp_count = int(board_brief.get("component_count") or len(components) or 0)
    if not focused:
        reasons["01"] = "整板初始规划先后次序参考"
        if comp_count >= 20:
            reasons["07"] = f"器件数 {comp_count}，需关注丝印防倒置与防压焊盘"
        reasons["08"] = "规划收尾自审核对项"
    elif not reasons:
        reasons["01"] = "局部规划通用次序参考"

    return reasons


def select_engineering_knowledge(ctx: Row, *, focused: bool = False) -> Row:
    """按当前工程上下文动态选择相关 PCB 工程知识摘要，严格控制在 2 KB 以内。"""
    kdir = _knowledge_dir()
    reasons = _collect_signals(ctx, focused=focused)

    # 排序优先级：领域专项 (03/06/05/04/02) -> 通用/丝印/检查清单 (01/07/08)
    order = ("03", "06", "05", "04", "02", "01", "07", "08")
    file_map = dict(_KNOWLEDGE_FILES)
    selected_ids = [doc_id for doc_id in order if doc_id in reasons]
    # 聚焦模式最多保留 3 篇，整板最多保留 5 篇（其余仍可按 path 按需读取）
    cap = 3 if focused else 5
    chosen_ids = selected_ids[:cap]
    omitted_ids = selected_ids[cap:]

    docs: list[Row] = []
    for doc_id in chosen_ids:
        fname = file_map[doc_id]
        fpath = kdir / fname
        title, points = _extract_doc_digest(fpath, max_points=2 if len(chosen_ids) <= 4 else 1)
        docs.append(
            {
                "id": doc_id,
                "title": title,
                "path": f"knowledge/pcb/{fname}",
                "reason": reasons[doc_id],
                "key_points": points,
            }
        )

    payload: Row = {
        "guidance_level": "ENGINEERING_EXPERIENCE_ONLY",
        "disclaimer": "以下为通用工程经验参考，不构成原厂数据手册硬性要求；冲突时以原厂原文为准。",
        "available_count": len(_KNOWLEDGE_FILES),
        "selected_docs": docs,
    }
    if omitted_ids:
        payload["more_paths"] = [f"knowledge/pcb/{file_map[i]}" for i in omitted_ids]

    # 硬预算守卫：确保序列化后严格 <= _MAX_SUMMARY_CHARS（< 2 KB）
    while len(json.dumps(payload, ensure_ascii=False)) > _MAX_SUMMARY_CHARS:
        trimmed = False
        for item in reversed(payload["selected_docs"]):
            pts = item.get("key_points") or []
            if len(pts) > 1:
                pts.pop()
                trimmed = True
                break
        if trimmed:
            continue
        if len(payload["selected_docs"]) > 1:
            dropped = payload["selected_docs"].pop()
            payload.setdefault("more_paths", []).insert(0, dropped["path"])
        else:
            break

    return payload
