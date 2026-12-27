"""本地占用记录。只在可信审批已核实后使用，占用成功本身不授予执行权限。"""

import json
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path


@dataclass(frozen=True)
class Reservation:
    receipt_id: str
    plan_hash: str
    targets: frozenset[str]
    operation_keys: tuple[str, ...]


@dataclass(frozen=True)
class Claim:
    receipt_id: str
    fresh: bool
    # 仅新占用者得到本次进程内的进度登记凭据，查询和恢复均不返回。
    writer: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class VerifiedApproval:
    approval_id: str
    nonce: str = field(repr=False)
    track_moves: bool = False
    require_binding: bool = False


class Journal:
    """跨进程互斥。目标在通过完整复验或确认无副作用前保持占用。"""

    def __init__(self, path: Path) -> None:
        if not path.is_absolute():
            raise ValueError("恢复记录需要绝对路径")
        self._path = path
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                receipt TEXT PRIMARY KEY NOT NULL, digest TEXT NOT NULL,
                nonce_hash TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
                operations TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS approval_refs (
                approval_id TEXT PRIMARY KEY NOT NULL,
                receipt TEXT UNIQUE NOT NULL REFERENCES requests)""")
            db.execute("""CREATE TABLE IF NOT EXISTS move_runs (
                receipt TEXT PRIMARY KEY NOT NULL REFERENCES requests,
                writer_hash TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS move_events (
                receipt TEXT NOT NULL REFERENCES move_runs,
                ordinal INTEGER NOT NULL, effect TEXT NOT NULL,
                event TEXT NOT NULL, evidence_digest TEXT NOT NULL,
                recorded_at TEXT NOT NULL, PRIMARY KEY(receipt,ordinal))""")
            db.execute("""CREATE TABLE IF NOT EXISTS move_control (
                receipt TEXT PRIMARY KEY NOT NULL REFERENCES move_runs,
                copy_project TEXT UNIQUE, binding BLOB)""")
            db.execute("""CREATE TABLE IF NOT EXISTS move_proofs (
                receipt TEXT NOT NULL REFERENCES move_control, ordinal INTEGER NOT NULL,
                payload BLOB NOT NULL, PRIMARY KEY(receipt,ordinal),
                FOREIGN KEY(receipt,ordinal) REFERENCES move_events(receipt,ordinal))""")
            db.execute("""CREATE TABLE IF NOT EXISTS reconciliation (
                receipt TEXT PRIMARY KEY NOT NULL REFERENCES move_runs, ordinal INTEGER NOT NULL,
                residual INTEGER CHECK(residual IN (0,1)), evidence_digest TEXT NOT NULL,
                FOREIGN KEY(receipt,ordinal) REFERENCES move_events(receipt,ordinal))""")
            for table in ("targets", "operations"):
                db.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
                    id TEXT PRIMARY KEY NOT NULL, receipt TEXT NOT NULL REFERENCES requests)""")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path, timeout=5.0)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def claim(
        self, request: Reservation, *, check_approval: Callable[[], VerifiedApproval]
    ) -> Claim:
        """原子登记目标、一次性标识摘要与所有操作键。重复请求只能查询已有进度。"""
        targets, ops = sorted(request.targets), request.operation_keys
        if (
            not targets
            or not ops
            or len(set(ops)) != len(ops)
            or not all(x.strip() for x in (request.receipt_id, request.plan_hash, *targets, *ops))
        ):
            raise ValueError("占用信息缺失或操作键重复")
        with self._transaction() as db:
            # 等锁期间审批可能过期，核验须在占用事务内完成。
            approval = check_approval()
            if not approval.approval_id.strip() or not approval.nonce.strip():
                raise ValueError("APPROVAL_MISSING_OR_INVALID")
            nonce_hash = sha256(approval.nonce.encode("utf-8")).hexdigest()
            values = (
                request.plan_hash,
                nonce_hash,
                json.dumps(targets),
                json.dumps(ops),
                approval.approval_id,
            )
            row = db.execute(
                """SELECT r.receipt, r.digest, r.nonce_hash, r.scope, r.operations, a.approval_id
                   FROM requests AS r LEFT JOIN approval_refs AS a ON r.receipt=a.receipt
                   WHERE r.receipt=? OR r.nonce_hash=? OR a.approval_id=?""",
                (request.receipt_id, nonce_hash, approval.approval_id),
            ).fetchall()
            if row:
                if len(row) == 1 and row[0][1:] == values:
                    return Claim(row[0][0], False)
                raise ValueError("APPROVAL_EXPIRED_OR_CONSUMED")
            try:
                db.execute(
                    "INSERT INTO requests VALUES (?,?,?,?,?)", (request.receipt_id, *values[:4])
                )
                db.execute(
                    "INSERT INTO approval_refs VALUES (?,?)",
                    (approval.approval_id, request.receipt_id),
                )
                writer = None
                if approval.track_moves:
                    writer = secrets.token_hex(32)
                    db.execute(
                        "INSERT INTO move_runs VALUES (?,?)",
                        (request.receipt_id, sha256(writer.encode()).hexdigest()),
                    )
                if approval.require_binding:
                    db.execute(
                        "INSERT INTO move_control(receipt) VALUES (?)", (request.receipt_id,)
                    )
                for table, keys in (("targets", targets), ("operations", ops)):
                    db.executemany(
                        f"INSERT INTO {table} VALUES (?,?)",
                        [(key, request.receipt_id) for key in keys],
                    )
            except sqlite3.IntegrityError as exc:
                raise ValueError("DUPLICATE_SUBMISSION_ACTIVE") from exc
        return Claim(request.receipt_id, True, writer)

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            yield db

    def lookup(self, receipt_id: str) -> Reservation:
        """重启后只读恢复登记内容，不能据此推断操作未发出。"""
        with self._reader() as db:
            row = db.execute(
                "SELECT digest,scope,operations FROM requests WHERE receipt=?", (receipt_id,)
            ).fetchone()
        if row is None:
            raise KeyError("未找到该回执")
        return Reservation(
            receipt_id, row[0], frozenset(json.loads(row[1])), tuple(json.loads(row[2]))
        )
