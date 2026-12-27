"""以文档归属和复用引用识别主板，不按元件数量猜测。"""

from typing import Any

from .records import Document


def _meta(document: Document) -> dict[str, Any]:
    rows = [row for row in document.records if row.kind == "META"]
    if len(rows) == 1:
        return dict(rows[0].data)
    return {}


def host_pcbs(
    documents: tuple[Document, ...], *, titles: dict[str, Any] | None = None
) -> list[Document]:
    """本地实例化后定义板的 parent 也为空。要求同一宿主的图页显式引用其余全部定义。"""
    pcbs = [d for d in documents if d.kind == "PCB"]
    if len(pcbs) <= 1 or any(_meta(d).get("parent") != "" for d in pcbs):
        return pcbs
    titles = titles or {d.uuid: _meta(d).get("title") for d in documents if d.kind == "BOARD"}
    boards = {str(_meta(d).get("board") or "") for d in pcbs}
    if len(boards) != len(pcbs) or any(not titles.get(b) for b in boards):
        return pcbs
    if len({titles[b] for b in boards}) != len(pcbs):
        return pcbs
    owners = {d.uuid: str(_meta(d).get("board") or "") for d in documents if d.kind == "SCH"}
    references: dict[str, set[str]] = {}
    for page in documents:
        if page.kind != "SCH_PAGE":
            continue
        owner = owners.get(str(_meta(page).get("schematic")))
        if owner and owner in boards:
            parts = {r.local_id for r in page.records if r.kind == "COMPONENT"}
            for row in page.records:
                if row.kind != "ATTR" or row.data.get("key") != "Reuse Block":
                    continue
                name, parent = row.data.get("value"), row.data.get("parentId")
                if name in (None, ""):
                    continue
                # 只有本页器件的复用属性能证明板卡归属。悬空或跨页引用保留多板歧义。
                if not isinstance(name, str) or not isinstance(parent, str) or parent not in parts:
                    return pcbs
                references.setdefault(owner, set()).add(name)
    candidates = [
        b
        for b in boards
        if references.get(b) == {titles[k] for k in boards - {b}}
        and all(
            _meta(d).get("title") == titles[_meta(d)["board"]]
            for d in pcbs
            if _meta(d)["board"] != b
        )
    ]
    return [d for d in pcbs if _meta(d)["board"] in candidates] if candidates else pcbs
