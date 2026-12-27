"""工作台显式追加一个已选模块。写入和复核交给现有本机入口。"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.online_project import ids
from eda_agent.local_api import execute_local
from eda_agent.safe_executor import standalone
from eda_agent.safe_executor.local_bindings import bound_library, library_assets_root
from eda_agent.safe_executor.local_design import record
from eda_agent.safe_executor.local_skill import get
from eda_agent.safe_executor.module_catalog import list_cards

Row = dict[str, Any]


def _target(home: Path, library_id: str) -> Row:
    marker = bound_library(home)
    if not library_id or marker["library_id"] != library_id:
        raise ValueError("历史库绑定已变化，请刷新后核对入库目标")
    return marker


def _same_members(layout: list[Row], members: list[str]) -> bool:
    return sorted(p["designator"] for p in layout) == sorted(members)


def _existing_master(
    root: Path, mid: str, title: str, fingerprint: str, members: list[str]
) -> Row | None:
    """原生预检被中断时可沿用已核实的同源母版。不得覆盖或借用其他同名版本。"""
    if not (root / "standalone_modules" / mid).exists():
        return None
    card = standalone.load_package(root, mid)
    if (
        card["name"] != title
        or card["provenance"]["source_sha256"] != fingerprint
        or not _same_members(card["pcb_layout"]["members"], members)
    ):
        raise ValueError("这组器件已有不同名称或来源版本的母版，未覆盖，请先从历史模块核对")
    return {"module": mid, "revision": card["revision"], "sha256": card["master_cbb_sha256"]}


def append_native(home: Path, archive: Path, candidate: Row, title: str, library_id: str) -> Row:
    """只供用户明确指定本次原生入库后调用。调用方先检查工作台作用域和预览版本。"""
    runs: dict[str, str] = {}
    step = "检查入库范围"
    pending = False
    master: Row | None = None
    final: Row = {}

    def invoke(stage: str, action: str, data: Row, preview: Row | None = None) -> Row:
        nonlocal step, pending
        step = stage
        _target(home, library_id)
        args = dict(data)
        key = None
        if preview is not None:
            key = preview["confirmation"]
            args["preview"] = preview["run"]
            if not key:
                raise ValueError("本次预检缺少有效回执")
        pending = action == "append" and preview is not None
        result = execute_local(home, action, args, key)
        if result.get("run"):
            runs[step] = result["run"]
        if result.get("ok") is False or result.get("error"):
            pending = bool(result.get("reconcile", pending))
            raise ValueError(result.get("error") or "执行未通过")
        return result

    try:
        marker = _target(home, library_id)
        index = Path(marker["index"])
        lock = home / "locks" / (ids(index)[1] + ".json")
        if lock.exists():
            pending = True
            runs[step] = str(get(lock).get("run") or "")
            raise ValueError("原生库正在写入或有待核实的写入，请先核对原回执，勿重复追加")
        if (
            not isinstance(title, str)
            or not title.strip()
            or not title.isprintable()
            or any(ch in title for ch in '<>:"/\\|?*')
            or title.strip().endswith(".")
            or title.strip() in {".", ".."}
        ):
            raise ValueError("请填写不含文件名禁用符号的模块名称")
        title = title.strip()
        if any(
            b["title"].strip().casefold() == title.casefold()
            for b in get(index)["profile"]["boards"].values()
        ):
            raise ValueError("原生库已有同名模块，未重复入库，请在历史模块中查看")
        members = candidate.get("members")
        anchor = candidate.get("anchor")
        if (
            not isinstance(members, list)
            or not members
            or not all(isinstance(m, str) and m.strip() for m in members)
            or len(members) != len(set(members))
            or anchor not in members
        ):
            raise ValueError("模块成员或核心位号无效，请重新识别")
        archive = archive.resolve(strict=True)
        if archive.suffix.lower() != ".epro2" or archive.stat().st_size > 64 << 20:
            raise ValueError("入库需要有效的本机工程归档")
        fingerprint = sha256(archive.read_bytes()).hexdigest()
        if candidate.get("source_sha256", fingerprint) != fingerprint:
            raise ValueError("入库来源已变化，请重新识别")
        data = dict(
            archive=str(archive),
            sha256=fingerprint,
            members=members,
            anchor=anchor,
            name=title,
            summary=str(candidate.get("summary") or title),
            conditions=["来源为历史工程，使用前须复核器件规格与实际工况。"],
        )
        plan = invoke("母版预检", "remember", data)
        if (
            plan["source_sha256"] != fingerprint
            or plan["name"] != title
            or sorted(plan["members"]) != sorted(members)
        ):
            raise ValueError("预检的来源、名称或成员变化，已停止")
        check = get(record(home, plan["run"]) / "check.json")
        mid = check["module_id"]
        root = library_assets_root(home, marker)
        master = _existing_master(root, mid, title, fingerprint, members)
        if master is None:
            master = invoke("保存母版", "remember", data, plan)
        if master["module"] != mid:
            raise ValueError("母版标识不符，未写入原生库")
        params = {"module": mid, "revision": master["revision"]}
        append_plan = invoke("原生库预检", "append", params)
        target = get(record(home, append_plan["run"]) / "append.json")["target"]
        if (
            target["library_id"] != library_id
            or target["source"] != str(index)
            or target["account"] != marker["account"]
            or target["name"] != title
            or append_plan["name"] != title
            or not _same_members(append_plan["members"], members)
            or sha256(archive.read_bytes()).hexdigest() != fingerprint
        ):
            raise ValueError("预览后来源或目标已变化，未写入原生库")
        final = invoke("追加并独立重开", "append", params, append_plan)
        proof = get(record(home, final["run"]) / "verified.json")
        if (
            not proof.get("preserved")
            or proof["name"] != title
            or proof["library"] != str(index)
            or proof["poses"] != len(members)
            or not proof.get("opened")
            or not proof.get("pads")
        ):
            raise ValueError("写入后的原生复核证据不完整，请只读核查，勿重复提交")
        pending = False
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        return dict(
            ok=False,
            error=f"{step}失败，{exc}",
            stage=step,
            receipts=runs,
            run=runs.get(step),
            reconcile=pending,
            master_saved=bool(master),
        )
    result: Row = dict(
        ok=True,
        run=final["run"],
        receipts=runs,
        library_id=library_id,
        title=title,
        master_saved=True,
        preserved=True,
        poses=proof["poses"],
        pads=proof["pads"],
        reopened=True,
        card=None,
    )
    try:
        _target(home, library_id)
        pages = proof["placed"]["definition"]["pageUuids"]
        (card,) = [
            c
            for c in list_cards(home)
            if c["library_id"] == library_id
            and c["source_type"] == "NATIVE_LIBRARY_PAGE"
            and c["page"] in pages
            and sorted(c["members"]) == sorted(members)
            and c["status"] == "COMPLETE"
        ]
        result["card"] = card
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        result["warning"] = (
            "原生库已追加并重开核验，未取到唯一图板卡片。请刷新历史模块，勿重复入库。"
        )
    return result
