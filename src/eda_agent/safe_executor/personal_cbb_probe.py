"""个人库只读预检。结果只作诊断，不能作为写许可或完整库快照。"""

from pathlib import Path

from eda_agent.eda_adapter import personal_cbb

from .library import _name


def probe_personal_cbb(
    root: Path, *, category: str = "历史模块复用库", name: str = ""
) -> dict[str, object]:
    """检查当前半离线账号的个人库入口。检索仅报告已观察到的同名项。"""
    if not _name(category) or (name and not _name(name)):
        raise ValueError("个人库分类或查询名称为空")
    row = personal_cbb.probe(root, name=name)
    personal = row.get("personal")
    if type(personal) is not bool or row.get("ready") != "ready":
        raise ValueError("个人库状态未核实")

    def matches(field: str, target: str) -> int | None:
        items = row[field]
        if items is None:
            return None
        if (
            not personal
            or not target
            or not isinstance(items, list)
            or not all(isinstance(item, str) and _name(item) for item in items)
        ):
            raise ValueError("个人库检索结果范围不符")
        return sum(_name(item) == _name(target) for item in items)

    return {
        "mode": "HALF_OFFLINE",
        "version": row["version"],
        "editor_version": row["editor"],
        "libraries_ready": True,
        "personal_library_identified": personal,
        "other_library_count": row["other_count"],
        "methods_available": row["available"],
        "category_matches": matches("categories", category),
        "first_page_name_matches": matches("candidates", name),
        "write_permission": "UNKNOWN",
        "export_permission": "UNKNOWN",
        "status": "PERSONAL_LIBRARY_IDENTIFIED" if personal else "PERSONAL_LIBRARY_UNAVAILABLE",
    }
