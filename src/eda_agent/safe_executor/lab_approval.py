"""仅供独立本地实验使用的总控审批。由阶段执行器在原台账占用事务内复核。"""

import os
import re
import secrets
import stat
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Any

from . import _layout_issuer
from ._lab_rsa import public_blob, verify_signature
from .journal import VerifiedApproval
from .stage1_authority import _canonical, _decoded, _encode, _parse


def _project_root() -> Path:
    """开发环境由环境变量或工作树位置推导，不把本机绝对路径写进发布包。"""
    configured = os.environ.get("EDA_AGENT_PROJECT_ROOT")
    if configured:
        return Path(configured)
    source = Path(__file__).resolve()
    return source.parents[5] if len(source.parents) > 5 else Path.cwd()


_PROJECT = _project_root()
_ROOT = Path(__file__).absolute().parents[3]
# 固定的是本次独立委托的公开配置摘要，不接受执行参数、旧审查公钥或自带证书。
_DELEGATION = "3c604cabbed2b4d143daba5c820b8bf4dd23d1f3baf4aa7b4fc7ea918689d861"
_KEY_PIN = "0eff794a4c7b22a5e2b2cd1974acc34652b9229c51b6e549d15b1367c1c8a855"
_DOMAIN = "eda-agent/local-experiment-write/v1"
MODEL_DOMAIN = "eda-agent/delegated-local-layout/v1"
CBB_DOMAIN = "eda-agent/v2-local-cbb-write/v1"
_BATCH = frozenset(
    f"{device}-e-{edition}" for device in ("gyro", "g474", "ble") for edition in ("v1", "reuse")
)
_HEX64 = re.compile("[a-f0-9]{64}")


def _directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or path.resolve(strict=True) != path
    ):
        raise ValueError("实验目录或路径身份不可信")
    return info


def _read_config(path: Path) -> bytes:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or path.resolve(strict=True) != path
    ):
        raise ValueError("实验委托文件身份不可信")
    with path.open("rb") as f:
        if not os.path.samestat(info, os.fstat(f.fileno())):
            raise ValueError("实验委托被替换")
        raw = f.read(4097)
    if len(raw) > 4096 or not os.path.samestat(info, path.lstat()):
        raise ValueError("实验委托读取期间被替换或超限")
    return raw


def _trust(*, signing: bool = False) -> tuple[str, str, bytes]:
    workspace = _PROJECT / ".work"
    _directory(_PROJECT)
    _directory(workspace)
    raw = _read_config(workspace / "lab-delegation.json")
    if sha256(raw).hexdigest() != _DELEGATION:
        raise ValueError("实验委托已变更或撤销")
    config = _parse(raw)
    issuer = str(config["issuer"])
    executor = config["executors"].get(_ROOT.name)
    der = _decoded(config["spki"])
    if _ROOT.name == "v2-core" and executor is None:
        # 旧委托没有新工作树的执行身份。补充委托须由原固定公钥单独验签。
        ext = _parse(_read_config(workspace / "lab-v2-delegation.json"))
        record = ext.get("record")
        if set(ext) != {"record", "signature"} or not isinstance(record, dict):
            raise ValueError("缺少独立的本地实验补充委托")
        executor = record.get("executor")
        if record != {
            "domain": "eda-agent/v2-cbb-delegation/v1",
            "delegation_sha256": _DELEGATION,
            "issuer": issuer,
            "executor": executor,
            "stage": _ROOT.name,
        }:
            raise ValueError("本地实验补充委托范围不符")
        verify_signature(public_blob(der, _KEY_PIN), _canonical(record), _decoded(ext["signature"]))
    if (
        not issuer
        or not isinstance(executor, str)
        or not executor
        or issuer == executor
        or (issuer if signing else executor) != os.environ.get("CODEX_THREAD_ID")
        or Path.cwd() != _ROOT
        or _ROOT.parent != _PROJECT / ".worktrees"
    ):
        raise ValueError("总控与执行身份未隔离或执行范围不符")
    return issuer, executor, der


def local_parent(path: Path, *, copy: bool, occupied: bool = False) -> os.stat_result:
    """只接受约定根目录下独立目标，拒绝 Windows 路径别名、链接与既有工程。"""
    folder = _ROOT / ".work" / ("copy_projects" if copy else "lab_projects")
    name, target = path.parent.name, path.parent.parent
    if (
        not path.is_absolute()
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", target.name)
        or not re.fullmatch(r"[\w-]{1,100}", name)
        or path.name != name + ".eprj3"
        or target.parent != folder
        or path.is_reserved()
        or target.is_reserved()
    ):
        raise ValueError("目标超出批准的独立本地目录或路径不规范")
    try:
        for directory in reversed(folder.parents):
            _directory(directory)
        parent = _directory(folder)
        if not occupied and os.path.lexists(target):
            raise ValueError("本地目标已存在或包含链接，禁止接管")
        return parent
    except OSError as exc:
        raise ValueError("独立本地目标父目录不存在或身份不明") from exc


def cbb_authority(*, signing: bool = False) -> dict[str, str]:
    if _ROOT.name != "v2-core":
        raise ValueError("工作树不在独立实验范围内")
    try:
        issuer, executor, _ = _trust(signing=signing)
    except OSError as exc:
        raise ValueError("实验委托缺失或已撤销") from exc
    return {"issuer": issuer, "executor": executor, "delegation_sha256": _DELEGATION}


def _parent(targets: tuple[Path, ...]) -> os.stat_result:
    if not isinstance(targets, tuple) or not all(isinstance(t, Path) for t in targets):
        raise ValueError("实验目标应为本地工程目录元组")
    if _ROOT.name == "stage2-history":
        folder = _ROOT / ".work" / "stage2" / "receivers"
        if (
            len(targets) != 1
            or not re.fullmatch(r"s2-[0-9]{8}-[0-9]{6}-[a-f0-9]{12}", targets[0].name)
            or targets[0].name.startswith("s2-20261216-200511-")
        ):
            raise ValueError("仅接受新批次的单个本地空白接收目标")
    elif _ROOT.name == "stage3-design":
        folder = _ROOT / ".work" / "stage3-native"
        if len(targets) != len(_BATCH) or {t.name for t in targets} != _BATCH:
            raise ValueError("仅接受独立的六个新实验目标")
    elif _ROOT.name == "v2-core":
        if len(targets) != 1:
            raise ValueError("只接受一个本地新建实验工程")
        return local_parent(targets[0], copy=False)
    else:
        raise ValueError("本阶段未获本地实验委托")
    for directory in reversed(folder.parents):
        _directory(directory)
    parent = _directory(folder)
    for target in targets:
        if target.parent != folder or not target.is_absolute():
            raise ValueError("目标超出独立实验目录")
        # 仅供新目标的首次占用，已创建工程的后续操作必须单独核实登记身份。
        if os.path.lexists(target):
            raise ValueError("实验目标已存在或包含链接，禁止接管")
    return parent


def _request(
    plan_hash: str, baseline: dict[str, Any], targets: tuple[Path, ...], *, signing: bool = False
) -> tuple[dict[str, Any], bytes]:
    v2 = _ROOT.name == "v2-core"
    if (
        not isinstance(plan_hash, str)
        or not _HEX64.fullmatch(plan_hash)
        or not isinstance(baseline, dict)
        or baseline.get("mode") not in (("HALF_OFFLINE", "OFFLINE") if v2 else ("HALF_OFFLINE",))
        or len(baseline) < 2
    ):
        raise ValueError("独立实验计划、现场证据或本地模式无效")
    try:
        issuer, executor, der = _trust(signing=signing)
        parent = _parent(targets)
    except OSError as exc:
        raise ValueError("实验委托已撤销或本地作用域无法核实") from exc
    parent_hash = sha256(_canonical([parent.st_dev, parent.st_ino])).hexdigest()
    if v2 and (
        baseline.get("parent_sha256") != parent_hash
        or baseline.get("local_project_path") != str(targets[0])
        or baseline.get("preexisting_components") != []
        or baseline.get("host_archive_path") != ""
        or baseline.get("host_archive_sha256") != ""
        or not baseline.get("archives")
        or not baseline.get("account_uuid")
        or not baseline.get("version")
        or not isinstance(baseline.get("manifest_sha256"), str)
        or not _HEX64.fullmatch(baseline["manifest_sha256"])
    ):
        raise ValueError("实验只允许新建本地空白接收工程，缺少精确范围或基线")
    return {
        "domain": CBB_DOMAIN if v2 else _DOMAIN,
        "delegation_sha256": _DELEGATION,
        "issuer": issuer,
        "executor": executor,
        "stage": _ROOT.name,
        "plan_hash": plan_hash,
        "baseline_sha256": sha256(_canonical(baseline)).hexdigest(),
        "targets": [str(p) for p in targets],
        "parent_sha256": parent_hash,
        "human_approval": False,
    }, der


def lab_request(
    *, plan_hash: str, baseline: dict[str, Any], targets: tuple[Path, ...]
) -> dict[str, Any]:
    """阶段执行器另行提供完整计划与现场依据供总控独立复核。"""
    return _request(plan_hash, baseline, targets)[0]


def verify_lab(
    envelope: bytes, *, plan_hash: str, baseline: dict[str, Any], targets: tuple[Path, ...]
) -> VerifiedApproval:
    """仅验证实验签名与范围。调用方须在原子占用中验签，只允许首次占用者写入。"""
    return _verify_record(envelope, lambda: _request(plan_hash, baseline, targets), "lab-write:")


def _verify_record(
    envelope: bytes,
    request: Callable[[], tuple[dict[str, Any], bytes]],
    prefix: str,
    *,
    pin: str | None = None,
) -> VerifiedApproval:
    if type(envelope) is not bytes or len(envelope) > 16384:
        raise ValueError("实验审批材料格式无效或超限")
    doc = _parse(envelope)
    record = doc.get("record")
    if set(doc) != {"record", "signature"} or not isinstance(record, dict):
        raise ValueError("缺少专用实验签名或混入外部身份")
    start, end = record.get("issued_at"), record.get("expires_at")
    ticket, nonce = record.get("approval_id"), record.get("nonce")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 < start <= time() < end < 2**35
        or end - start > 900
        or not isinstance(ticket, str)
        or not re.fullmatch("[0-9a-f]{32}", ticket)
        or not isinstance(nonce, str)
        or not _HEX64.fullmatch(nonce)
    ):
        raise ValueError("实验审批过期、超时限或缺失一次性标识")
    expected, der = request()
    expected.update(issued_at=start, expires_at=end, approval_id=ticket, nonce=nonce)
    data = _canonical(expected)
    if data != _canonical(record):
        raise ValueError("实验审批用途、身份、范围、计划或基线不符")
    # 公钥只来自字节摘要已固定的独立委托，禁止从票据取钥。
    verify_signature(
        public_blob(der, _KEY_PIN if pin is None else pin), data, _decoded(doc["signature"])
    )
    if not start <= time() < end:
        raise ValueError("验签期间实验审批已失效")
    return VerifiedApproval(prefix + ticket, nonce)


def cbb_arguments(manifest: dict[str, Any]) -> dict[str, Any]:
    if manifest.get("domain") != CBB_DOMAIN or manifest.get("kind") != "cbb":
        raise ValueError("非专用实验审批清单")
    baseline = manifest["baseline"]
    return dict(
        plan_hash=manifest["plan_hash"],
        baseline={**baseline, "manifest_sha256": sha256(_canonical(manifest)).hexdigest()},
        targets=(Path(baseline["local_project_path"]),),
    )


def issue_cbb_lab(manifest: dict[str, Any], *, sign: Callable[[bytes], bytes]) -> bytes:
    """仅供总控独立复核清单后调用。签名器由总控持有，执行端没有密钥或自批路径。"""
    if cbb_authority(signing=True) != manifest.get("authority"):
        raise ValueError("实验签发身份或执行身份不符")
    record, der = _request(**cbb_arguments(manifest), signing=True)
    return _issue(manifest, record, der, sign, "lab_approval")


def _issue(
    manifest: dict[str, Any],
    record: dict[str, Any],
    der: bytes,
    sign: Callable[[bytes], bytes],
    field: str,
    *,
    pin: str | None = None,
) -> bytes:
    start = int(time())
    record.update(
        issued_at=start,
        expires_at=start + 900,
        approval_id=secrets.token_hex(16),
        nonce=secrets.token_hex(32),
    )
    data = _canonical(record)
    signature = sign(data)
    verify_signature(public_blob(der, _KEY_PIN if pin is None else pin), data, signature)
    return _canonical(
        {"manifest": manifest, field: dict(record=record, signature=_encode(signature))}
    )


def _layout_pin() -> str:
    pin = _layout_issuer.MODEL_KEY_PIN
    return _KEY_PIN if pin is None else pin


def _layout_identity(*, signing: bool = False) -> tuple[dict[str, str], bytes, dict[str, Any]]:
    """由原总控单独部署的模型布局签发端。轮换后不回退，不影响原实验或真人密钥。"""
    if _ROOT.name != "v2-core":
        raise ValueError("工作树不在独立布局范围内")
    try:
        if _layout_issuer.MODEL_KEY_PIN is None:
            old_issuer, old_executor, der = _trust(signing=signing)
            return (
                dict(issuer=old_issuer, executor=old_executor, delegation_sha256=_DELEGATION),
                der,
                {},
            )
        folder = _PROJECT / ".work"
        _directory(_PROJECT)
        _directory(folder)
        original = _read_config(folder / "lab-delegation.json")
        if sha256(original).hexdigest() != _DELEGATION:
            raise ValueError("原总控委托已更改或撤销")
        raw = _read_config(folder / "v2-layout-delegation.json")
    except OSError as exc:
        raise ValueError("模型布局委托缺失或已撤销") from exc
    cfg = _parse(raw)
    if set(cfg) != {"record", "spki", "signature"} or not isinstance(cfg["record"], dict):
        raise ValueError("模型布局委托格式无效")
    der = _decoded(cfg["spki"])
    grant = cfg["record"]
    verify_signature(public_blob(der, _layout_pin()), _canonical(grant), _decoded(cfg["signature"]))
    issuer = _parse(original)["issuer"]
    executor = grant.get("executor")
    start, end = grant.get("issued_at"), grant.get("expires_at")
    if (
        set(grant)
        != {
            "domain",
            "issuer",
            "executor",
            "stage",
            "delegation_sha256",
            "issued_at",
            "expires_at",
            "target",
            "pcb_doc_uuid",
            "folder_sha256",
            "plan_hash",
        }
        or grant["domain"] != "eda-agent/v2-layout-delegation/v1"
        or grant["stage"] != _ROOT.name
        or grant["delegation_sha256"] != _DELEGATION
        or grant["issuer"] != issuer
        or not isinstance(executor, str)
        or not executor
        or executor == issuer
        or (issuer if signing else executor) != os.environ.get("CODEX_THREAD_ID")
        or Path.cwd() != _ROOT
        or _ROOT.parent != _PROJECT / ".worktrees"
        or type(start) is not int
        or type(end) is not int
        or not 0 < start <= time() < end <= start + 3600
        or not all(isinstance(grant[k], str) and grant[k] for k in ("target", "pcb_doc_uuid"))
        or not all(
            isinstance(grant[k], str) and _HEX64.fullmatch(grant[k])
            for k in ("folder_sha256", "plan_hash")
        )
    ):
        raise ValueError("本地布局委托身份、范围或时限无效")
    return (
        dict(issuer=issuer, executor=executor, delegation_sha256=sha256(raw).hexdigest()),
        der,
        grant,
    )


def layout_authority() -> dict[str, str]:
    return _layout_identity()[0]


def execution_authority(domain: str) -> dict[str, str]:
    return layout_authority() if domain == MODEL_DOMAIN else cbb_authority()


def _layout_request(
    manifest: dict[str, Any], *, signing: bool = False
) -> tuple[dict[str, Any], bytes]:
    """总控只对本次独立本地布局签名，旧实验票不能转换成工作工程授权。"""
    from . import stage1_ledger as ledger

    authority, der, grant = _layout_identity(signing=signing)
    issuer, executor = authority["issuer"], authority["executor"]
    base = manifest["baseline"]
    if (
        _ROOT.name != "v2-core"
        or manifest["domain"] != MODEL_DOMAIN
        or manifest["approval_channel"] != "model"
        or manifest["kind"] != "batch"
        or manifest["authority"] != authority
        or manifest["mode"] not in ("OFFLINE", "HALF_OFFLINE")
        or "sheet_review" in base
        or not ledger.local_batch_target(manifest)
        or issuer == executor
    ):
        raise ValueError("受委托模型仅可批准独立本地 PCB 布局")
    ledger._sequence(manifest)
    if grant and (
        not ledger.first_writeback(manifest)
        or manifest["operations"] != list(ledger.WRITEBACK_OPERATIONS)
        or base["writeback"]["copy"] is not False
        or base["local_project_path"] != grant["target"]
        or base["pcb_doc_uuid"] != grant["pcb_doc_uuid"]
        or manifest["plan_hash"] != grant["plan_hash"]
        or base["writeback"]["folder_sha256"] != grant["folder_sha256"]
    ):
        raise ValueError("指定布局与独立总控核准的工程、主板、基线或计划不符")
    return dict(
        domain=MODEL_DOMAIN,
        **authority,
        human_approval=False,
        purpose="independent_local_layout",
        target=base["local_project_path"],
        pcb_doc_uuid=base["pcb_doc_uuid"],
        source_sha256=base["host_archive_sha256"],
        plan_hash=manifest["plan_hash"],
        manifest_sha256=ledger.digest(manifest),
    ), der


def issue_layout(manifest: dict[str, Any], *, sign: Callable[[bytes], bytes]) -> bytes:
    """总控确认指定工程性质及布局范围后签发。私钥始终由独立签名方持有。"""
    record, der = _layout_request(manifest, signing=True)
    return _issue(manifest, record, der, sign, "model_approval", pin=_layout_pin())


def verify_layout(envelope: bytes, manifest: dict[str, Any]) -> VerifiedApproval:
    return _verify_record(
        envelope, lambda: _layout_request(manifest), "model-layout:", pin=_layout_pin()
    )
