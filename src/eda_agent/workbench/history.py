"""从工作台的已保存基线提取候选。网页不能指定路径、成员、目标库或执行任意命令。"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
from pathlib import Path
from typing import Any

from eda_agent.safe_executor.local_bindings import bound_library

from . import module_extract
from .module_source import export_source
from .store import latest, resolve, transaction

Row = dict[str, Any]
_ACTIONS = {
    "scan": set(),
    "structure": set(),
    "preview": {"id"},
    "save": {"id", "title", "kind", "token"},
    "trash": {"id", "library_id"},
    "restore": {"id", "library_id"},
}
_FIELDS = (
    "members",
    "materials",
    "supplier_parts",
    "pad_signatures",
    "pad_sizes",
    "anchor",
    "verified_net_aliases",
    "relative_poses",
    "pin_details",
    "ports",
    "pad_count",
)


def _identity(card: Row) -> str:
    return json.dumps(
        {k: card.get(k) for k in _FIELDS}, ensure_ascii=False, sort_keys=True, allow_nan=False
    )


def _title(title: Any) -> str:
    if (
        not isinstance(title, str)
        or not 1 <= len(title.strip()) <= 48
        or not title.isprintable()
        or title.strip().endswith(".")
        or any(ch in title for ch in '<>:"/\\|?*')
    ):
        raise ValueError("请填写 1 至 48 字的单行模块名，不含路径或文件名禁用符号")
    return title.strip()


class History:
    def __init__(self, home: Path, scope: str):
        self.home = home
        self.scope = scope
        self.lock = threading.Lock()
        self.candidates: dict[str, tuple[tuple[Any, ...], Row]] = {}
        self.previews: dict[str, tuple[str, str]] = {}
        self.exported: tuple[str, Path, str] | None = None

    def _check(self, data: Row) -> tuple[Row, Row, tuple[Any, ...]]:
        with transaction(self.home) as con:
            project = resolve(con, {"scope": self.scope})
            rev, _ = latest(con, self.scope)
        if project.get("busy"):
            raise ValueError("本工程正在保存或等待复核，不能提取")
        if (
            data["scope"] != self.scope
            or data["baseline"] != project["baseline"]
            or type(data["revision"]) is not int
            or data["revision"] != rev
        ):
            raise ValueError("工作台工程或版本已变化，请重新识别")
        path = Path(project["source"]).resolve(strict=True)
        if (
            str(path) != project["source"]
            or module_extract._fingerprint(path) != project["baseline"]
        ):
            raise ValueError("原板已在工作台外变化，请重读原板后识别")
        library = bound_library(self.home)
        if path == Path(library["index"]):
            raise ValueError("不能把当前绑定库当作来源工作工程")
        signature = (
            self.scope,
            project["source"],
            project["board_id"],
            project["pcb_id"],
            project["baseline"],
            rev,
            library["library_id"],
            library["index"],
        )
        return project, library, signature

    def _native_source(self, project: Row, candidate: Row, previewed: Row) -> tuple[Path, Row]:
        src = Path(project["source"])
        if src.suffix.lower() == ".epro2":
            return src, candidate
        if self.exported and self.exported[0] == project["baseline"]:
            _, path, digest = self.exported
            if path.resolve(strict=True) != path or module_extract._fingerprint(path) != digest:
                raise ValueError("本次导出已变化，请重新识别")
        else:
            raw = export_source(self.home, project)
            digest = hashlib.sha256(raw).hexdigest()
            directory = self.home / "module_sources"
            directory.mkdir(exist_ok=True)
            path = directory / (digest + ".epro2")
            if path.resolve() != path or not path.resolve().is_relative_to(self.home.resolve()):
                raise ValueError("历史来源目录不可间接引用")
            if not path.exists():
                with path.open("xb") as f:
                    f.write(raw)
            if module_extract._fingerprint(path) != digest:
                raise ValueError("归档落盘校验失败")
            self.exported = (project["baseline"], path, digest)
        from eda_agent.safe_executor.historical_source import _archive_host, _meta, host_pcbs

        snap = _archive_host(path)
        (pcb,) = host_pcbs(snap.documents)
        if pcb.uuid != project["pcb_id"] or _meta(pcb).get("board") != project["board_id"]:
            raise ValueError("来源归档与当前主板身份不一致")
        structured = "structure_group" in candidate
        rows = module_extract.structure(path) if structured else module_extract.scan(path)
        matches = [
            i
            for i in rows
            if i["anchor"] == candidate["anchor"]
            and sorted(i["members"]) == sorted(candidate["members"])
            and (
                not structured
                or (
                    i["page"] == candidate["page"]
                    and i["structure_group"] == candidate["structure_group"]
                    and i["sheet"] == candidate["sheet"]
                )
            )
        ]
        if len(matches) != 1:
            raise ValueError("原生重读后模块边界变化，未入库")
        checked = module_extract.preview(self.home, path, matches[0], previewed["card"]["title"])
        if checked["missing"] or _identity(checked["card"]) != _identity(previewed["card"]):
            raise ValueError("原生重读后模块连接、物料或布局不一致，未入库")
        return path, matches[0]

    def handle(self, data: Row) -> Row:
        if not isinstance(data, dict) or not isinstance(data.get("action"), str):
            raise ValueError("历史模块请求不完整")
        action = data["action"]
        if action not in _ACTIONS or set(data) != _ACTIONS[action] | {
            "action",
            "scope",
            "revision",
            "baseline",
        }:
            raise ValueError("不支持的历史模块请求或额外参数")
        with self.lock:
            project, lib, signature = self._check(data)
            if action in {"trash", "restore"}:
                from eda_agent.safe_executor.catalog_notes import update_note

                if lib["library_id"] != data["library_id"]:
                    raise ValueError("历史库绑定已变化，请刷新后核对")
                return update_note(
                    self.home, lib["library_id"], data["id"], trash=action == "trash"
                )
            source = Path(project["source"])
            if action in {"scan", "structure"}:
                rows = (
                    module_extract.structure(source)
                    if action == "structure"
                    else module_extract.scan(source)
                )
                if self._check(data)[2] != signature:
                    raise ValueError("识别期间工程或绑定库发生变化")
                self.candidates.clear()
                self.previews.clear()
                self.exported = None
                listed = []
                for row in rows:
                    key = secrets.token_hex(16)
                    self.candidates[key] = (signature, row)
                    fields: tuple[str, ...] = (
                        "title",
                        "summary",
                        "anchor",
                        "members",
                        "mpns",
                        "ports",
                    )
                    if action == "structure":
                        fields += ("page", "sheet", "structure_group")
                    public: Row = {k: row[k] for k in fields if k in row}
                    listed.append(dict(public, id=key))
                return dict(ok=True, candidates=listed, source=source.stem, library=lib["name"])
            key = data["id"]
            if (
                not isinstance(key, str)
                or key not in self.candidates
                or self.candidates[key][0] != signature
            ):
                raise ValueError("候选过期或绑定库已变化，请重新识别")
            candidate = self.candidates[key][1]
            if action == "preview":
                temp = module_extract.preview(self.home, source, candidate, candidate["title"])
                token = secrets.token_hex(20)
                self.previews[key] = (token, _identity(temp["card"]))
                return dict(
                    ok=True,
                    token=token,
                    card=temp["card"],
                    ports=temp["ports"],
                    missing=temp["missing"],
                    material_missing=temp.get("material_missing", []),
                    blocking_missing=temp.get("blocking_missing", temp["missing"]),
                )
            name = _title(data["title"])
            kind = data["kind"]
            if (
                kind not in ("personal", "native")
                or key not in self.previews
                or self.previews[key][0] != data["token"]
            ):
                raise ValueError("请先核对本次预览和保存方式，勿重复提交")
            temp = module_extract.preview(self.home, source, candidate, name)
            if temp["missing"] or not temp["result"]["ok"] or temp["card"]["status"] != "COMPLETE":
                if kind != "personal" or not module_extract.eligible_for_personal(temp):
                    raise ValueError("模块仍有缺项，请先核对物料和接线")
            if _identity(temp["card"]) != self.previews[key][1]:
                raise ValueError("提取内容与预览不同，请重新识别")
            if kind == "native":
                source, candidate = self._native_source(project, candidate, temp)
            if self._check(data)[2] != signature:
                raise ValueError("工程或绑定库变化，请重新识别")
            del self.previews[key]
            if kind == "personal":
                from eda_agent.safe_executor.local_bindings import selection_lock

                with selection_lock(self.home):
                    card = module_extract.save_personal(self.home, temp)
                message = f"已收录为个人卡片「{card['title']}」"
                if temp.get("material_missing"):
                    message += "，待补料，复用时由 AI 核对"
                return dict(ok=True, card=card, message=message)
            from .module_native import append_native

            result = append_native(self.home, source, candidate, name, lib["library_id"])
            if result.get("ok"):
                result["message"] = result.get("warning") or "已追加并独立重开核对"
            else:
                problem = result.get("error", "未完成入库")
                result["error"] = str(problem) + (
                    "。请核对原写入回执，勿重复提交。" if result.get("reconcile") else ""
                )
            return result
