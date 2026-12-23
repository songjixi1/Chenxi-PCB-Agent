"""文件级回归检查。只操作 pytest 临时目录，不作为客户端验收。"""

from pathlib import Path
from typing import Any

import pytest

from eda_agent.eda_adapter.online_project import folder_files, ids
from eda_agent.safe_executor.local_design import record
from eda_agent.safe_executor.local_skill import get, put
from eda_agent.safe_executor.local_write import backup, exclusive, require_disk


def test_record_cannot_escape_data_directory(tmp_path: Path) -> None:
    (tmp_path / "runs" / "test").mkdir(parents=True)
    assert record(tmp_path, "test").name == "test"
    for key in ("..", "../runs/test", str(tmp_path / "runs" / "test")):
        with pytest.raises(ValueError):
            record(tmp_path, key)


def test_disk_drift_and_backup(tmp_path: Path) -> None:
    index = tmp_path / "board" / "test.eprj3"
    index.parent.mkdir()
    index.write_bytes(b"header")
    run = tmp_path / "run"
    run.mkdir()
    files = folder_files(index.parent)
    index.write_bytes(b"edited")
    with pytest.raises(ValueError):
        backup(tmp_path, index, run, files)
    assert not (run / "backup.json").exists()
    files = folder_files(index.parent)
    dest = backup(tmp_path, index, run, files)
    assert folder_files(dest) == files
    (index.parent / "extra").write_bytes(b"more")
    with pytest.raises(ValueError):
        require_disk(index, files)
    assert get(run / "backup.json")["files"] == files


def test_freeze_cannot_be_cleared_by_unrelated_run(tmp_path: Path) -> None:
    index = tmp_path / "board" / "test.eprj3"
    first, other, recovery = (tmp_path / name for name in ("first", "other", "recovery"))
    for p in (first, other, recovery):
        p.mkdir()
    with exclusive(tmp_path, index, first):
        (first / "writing").touch()
    lock = tmp_path / "locks" / (ids(index)[1] + ".json")
    assert get(lock)["run"] == "first"
    with pytest.raises(FileExistsError), exclusive(tmp_path, index, other):
        pytest.fail("unexpected second writer")
    with pytest.raises(ValueError), exclusive(tmp_path, index, recovery, other):
        pytest.fail("unrelated recovery")
    assert lock.exists()
    with exclusive(tmp_path, index, recovery, first):
        assert lock.exists()
    assert lock.exists()
    with exclusive(tmp_path, index, recovery, first):
        (recovery / "writing").touch()
        put(recovery / "verified.json", {"unit_test_only": True}, new=True)
    assert not lock.exists()


def test_manual_variant_boundary() -> None:
    from eda_agent.safe_executor.local_design import has_model

    assert has_model("厂商示例 EX100 电机", "EX100")
    assert has_model("系列ex100及典型应用", "EX100")
    assert not has_model("读到 EX100B 或 EX1000", "EX100")
    assert not has_model("OTHEREX100", "EX100")


def test_manual_page_and_excerpt_drift(tmp_path: Path) -> None:
    from hashlib import sha256

    from eda_agent.safe_executor.local_design import manual_proof
    from eda_agent.safe_executor.local_write import check_manual
    from eda_agent.safe_executor.stage1_ledger import digest

    d = tmp_path / "runs" / "doc"
    d.mkdir(parents=True)
    pdf = d / "manual.pdf"
    image = d / "page-1.png"
    pdf.write_bytes(b"file integrity test")
    image.write_bytes(b"page")
    sha = sha256(pdf.read_bytes()).hexdigest()
    meta = dict(
        file=str(pdf),
        images=[str(image)],
        url="https://example.org/d.pdf",
        excerpt=dict(sha256=sha, pages=[dict(page=1, text="a")]),
    )
    put(d / "result.json", meta)
    proof = dict(primary=manual_proof(tmp_path, "doc"), supplements={})
    put(tmp_path / "manual-proof.json", proof)
    args = (tmp_path, tmp_path, dict(manual="doc"), dict(proof=digest(proof), manual=sha))
    check_manual(*args)
    image.write_bytes(b"edited")
    with pytest.raises(ValueError):
        check_manual(*args)
    image.write_bytes(b"page")
    put(d / "result.json", dict(meta, url="https://example.org/b.pdf"))
    with pytest.raises(ValueError):
        check_manual(*args)
    put(d / "result.json", meta)
    pdf.write_bytes(b"changed")
    with pytest.raises(ValueError):
        check_manual(*args)


def test_sandbox_receipt_owner_and_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eda_agent.safe_executor.local_write import sandbox_owner

    # 文件级边界测试，不生成 EDA 工程或写入许可。
    home = tmp_path / "new"
    old = tmp_path / "old"
    receipt = old / "runs" / "origin"
    receipt.mkdir(parents=True)
    board = old / "boards" / "unit" / "unit" / "unit.eprj3"
    env = dict(account_uuid="unit", roots=[])
    monkeypatch.delenv("EDA_AGENT_SANDBOX_RECEIPT", raising=False)
    assert sandbox_owner(home, board, env) == home
    monkeypatch.setenv("EDA_AGENT_SANDBOX_RECEIPT", "origin")
    put(receipt / "request.json", dict(action="sandbox", arguments={"source": "x"}))
    put(
        receipt / "intent.json",
        dict(local_project_path=str(board), host_archive_path="x", account_uuid="unit"),
    )
    with pytest.raises(ValueError):
        sandbox_owner(home, board, env)
    put(receipt / "test.event.json", dict(event=ids(board)[1]))
    assert sandbox_owner(home, board, env) == old
    with pytest.raises(ValueError):
        sandbox_owner(home, board, dict(env, account_uuid="different"))
    with pytest.raises(ValueError):
        sandbox_owner(home, board.with_name("other.eprj3"), env)


def test_empty_board_requires_complete_verified_staging() -> None:
    from eda_agent.safe_executor.local_design import initial_placement

    board: dict[str, Any] = {
        "outline_verified": True,
        "outline": dict(min_x=0, min_y=0, max_x=20, max_y=20),
        "components": [dict(des="alpha", x=4, y=-5), dict(des="beta", x=23, y=3)],
    }
    data = dict(
        board_sections=[dict(members=["alpha", "beta"])],
        poses={"alpha": [1, 2, 0], "beta": [3, 4, 0]},
    )
    layers: dict[str, Any] = dict(
        GTO=dict(visible=2, defects=dict(missing=[])), GBO=dict(visible=0, defects=dict(missing=[]))
    )
    ink = dict(sides=layers)
    assert initial_placement(board, data, ink)
    assert not initial_placement(board, dict(data, poses={"alpha": [1, 2, 0]}), ink)
    assert not initial_placement(board, dict(data, board_sections=[]), ink)
    assert not initial_placement(dict(board, outline_verified=False), data, ink)
    assert not initial_placement(board, data, {"sides": {"GTO": layers["GTO"]}})
    layers["GTO"]["defects"]["missing"] = ["alpha"]
    assert not initial_placement(board, data, ink)
    layers["GTO"]["defects"]["missing"] = []
    board["components"][0]["y"] = 0
    assert not initial_placement(board, data, ink)


def test_library_proof_separates_poses_and_rejects_copper() -> None:
    from eda_agent.eda_adapter.records import Atom, Document
    from eda_agent.safe_executor.local_library import _pcb_proof

    head = Atom(1, "DOCHEAD", "h", {}, {})
    part = Atom(
        2, "COMPONENT", "p", {}, dict(x=7, y=8, angle=90, layerId=1, attrs={"Unique ID": "u"})
    )
    pad = Atom(3, "PAD_NET", "q", {}, {"padNet": "VCC"})
    doc = Document(head, "board", "PCB", None, (part, pad))
    assert _pcb_proof(doc) == dict(poses={"u": ["p", 7, 8, 90, 1]}, pads=[["q", "VCC"]])
    for extra in [part, Atom(4, "VIA", "v", {}, {}), Atom(5, "POUR", "f", {}, {})]:
        with pytest.raises(ValueError):
            _pcb_proof(Document(head, "board", "PCB", None, (part, pad, extra)))
