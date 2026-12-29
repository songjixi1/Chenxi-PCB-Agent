"""同版接续只读一次草稿，未提交改动和跨版本差异仍可追溯。"""

from pathlib import Path

import pytest

from eda_agent.workbench import store


def test_same_revision_resume_preserves_uncommitted_changes(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
    scope = store.start(tmp_path, source)
    with store.transaction(tmp_path) as con:
        project = store.resolve(con, {"scope": scope})
        first, draft = store.latest(con, scope)
        part = next(iter(draft["state"]))
        draft["state"][part]["x"] += 1
        current = store.save_draft(con, scope, draft)
        initial = store.resume(con, project, {"since": first}, "测试")
        assert initial["changes"][0]["id"] == part
        queries: list[str] = []
        con.set_trace_callback(queries.append)
        same = store.resume(con, project, {}, "测试")
        con.set_trace_callback(None)
        assert sum("SELECT id,draft FROM drafts" in q for q in queries) == 1
        assert same["from_revision"] == same["revision"] == current
        assert same["changes"] == []
        assert same["pending_design_changes"] == initial["changes"]
        with pytest.raises(ValueError, match="无此草稿版本"):
            store.resume(con, project, {"since": current + 1}, "测试")
