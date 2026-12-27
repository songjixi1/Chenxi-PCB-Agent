"""真人终端或 Windows 弹窗签发与本机公钥验签。仅在确认后加载签名模块。"""

from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Any

from ._lab_rsa import public_blob, verify_signature
from .approval import Decision
from .lab_approval import _PROJECT, _directory, _read_config
from .stage1_authority import TTL, _canonical, _decoded, _encode, _parse

DOMAIN = "eda-agent/v2-human-local-approval/v1"
CHANNEL = "HUMAN_LOCAL_SIGNER"
MAX_APPROVAL_BYTES = 16 << 20
_TRUST_DOMAIN = "eda-agent/v2-human-trust/v1"
_TRUST_FIELDS = {"domain", "approver_label", "spki_b64", "key_sha256", "created_at"}
_SHA = re.compile("[0-9a-f]{64}")


def _trust_path() -> Path:
    return _PROJECT / ".work" / "v2-human-trust.json"


def _trust() -> tuple[dict[str, str], bytes]:
    """固定信任根，不接受票据自带公钥、命令行路径或环境变量指定公钥。"""
    path = _trust_path()
    try:
        _directory(path.parent)
        data = _parse(_read_config(path))
        if (
            set(data) != _TRUST_FIELDS
            or not all(isinstance(v, str) and v.strip() and v.isprintable() for v in data.values())
            or data["domain"] != _TRUST_DOMAIN
            or datetime.fromisoformat(data["created_at"]).tzinfo is None
        ):
            raise ValueError("公钥登记字段无效")
        return data, public_blob(_decoded(data["spki_b64"]), data["key_sha256"])
    except (OSError, ValueError) as exc:
        raise ValueError("真人信任文件 v2-human-trust.json 未初始化、已撤销或无效") from exc


def authority() -> dict[str, str]:
    data, _ = _trust()
    return {"key_sha256": data["key_sha256"], "approver": data["approver_label"]}


def _require_terminal() -> None:
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        raise ValueError("仅限真人交互终端（TTY），禁止管道或重定向")


def _private_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    path = base / "eda_agent" / "v2_human_signer" / "private_key.blob"
    if (
        not base.is_absolute()
        or len(base.drive) != 2
        or path.resolve() != path
        or path.is_relative_to(_PROJECT.resolve())
    ):
        raise ValueError("私钥只能保存在仓库外的本机个人目录")
    return path


def _new_file(path: Path) -> None:
    if path.absolute() != path.resolve() or os.path.lexists(path):
        raise ValueError("拒绝覆盖或重定向已有文件")


def _publish(path: Path, payload: bytes) -> None:
    """同卷落盘后再发布。Windows 的 rename 对已占用的目标必定失败。"""
    _new_file(path)
    if len(payload) > MAX_APPROVAL_BYTES:
        raise ValueError("审批包超出执行器大小上限")
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            temp.rename(path)
        else:
            os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_approval_file(path: Path) -> bytes:
    """待签清单与最终审批包都受执行器的读取上限约束。"""
    with path.open("rb") as stream:
        raw = stream.read(MAX_APPROVAL_BYTES + 1)
    if len(raw) > MAX_APPROVAL_BYTES:
        raise ValueError("审批材料超出执行器大小上限")
    return raw


def init_human_signer() -> dict[str, str]:
    """首次登记专用公钥。已有任一文件均拒绝重新建钥。"""
    _require_terminal()
    from ._human_key import generate_key

    private, path = _private_path(), _trust_path()
    _new_file(private)
    _new_file(path)
    path.parent.mkdir(exist_ok=True)
    _directory(path.parent)
    label = os.getlogin()
    if not label.strip() or not label.isprintable():
        raise ValueError("无法确认当前 Windows 登录用户")
    der = generate_key(private)
    trust = dict(
        domain=_TRUST_DOMAIN,
        approver_label=label,
        spki_b64=_encode(der),
        key_sha256=sha256(der).hexdigest(),
        created_at=datetime.now(UTC).isoformat(),
    )
    try:
        public_blob(der, trust["key_sha256"])
        _publish(path, _canonical(trust))
    except Exception:
        private.unlink()
        raise
    return trust


def sheet_only(doc: dict[str, Any]) -> bool:
    """图页整理限定为一次全新副本导入，禁止 PCB 移动或另一次写入。"""
    base = doc.get("baseline", {})
    if "sheet_review" not in base:
        return False
    report = base["sheet_review"]
    if (
        doc["kind"] != "batch"
        or doc["domain"] != DOMAIN
        or doc["operations"] != ["create_local_copy"]
        or doc["moves"] != []
        or doc["silk_moves"] != []
        or doc["move_count"] != 0
        or doc["silk_count"] != 0
        or not base["preexisting_components"]
        or not base["local_project_path"]
        or not report["groups"]
        or not _SHA.fullmatch(report["output_sha256"])
        or base["sheet_request"] != doc["options"]["sheet_request"]
    ):
        raise ValueError("原理图整理审批必须只创建独立副本并绑定完整处理范围")
    return True


def _fields(manifest: dict[str, Any], trust: dict[str, str]) -> dict[str, str]:
    """从同一份待签清单提取摘要与目标。执行端还会按实际计划重建整份清单。"""
    issuer = dict(key_sha256=trust["key_sha256"], approver=trust["approver_label"])
    try:
        baseline = manifest["baseline"]
        mode = manifest["mode"]
        local = baseline.get("local_project_path", "")
        if manifest["kind"] == "catalog_registration":
            if (
                manifest["domain"] != DOMAIN
                or manifest["approval_channel"] != CHANNEL
                or manifest["authority"] != issuer
                or mode != "HALF_OFFLINE"
                or manifest["operations"] != ["register_project_root"]
                or not local
                or manifest["plan_hash"] != sha256(_canonical(baseline)).hexdigest()
                or baseline["add_root"] != str(Path(local).parent.parent)
                or manifest["plan_id"] != "register-" + manifest["plan_hash"]
            ):
                raise ValueError("独立工程目录登记范围不符")
            return dict(
                domain=DOMAIN,
                approval_channel=CHANNEL,
                **issuer,
                plan_digest=manifest["plan_hash"],
                manifest_sha256=sha256(_canonical(manifest)).hexdigest(),
                local_project_path=local,
                receiver_friendly_name=manifest["receiver_friendly_name"],
                parent_sha256=baseline["parent_sha256"],
                mode=mode,
                account_uuid=baseline["account_uuid"],
                version=manifest["version"],
            )
        batch = manifest["kind"] == "batch"
        if batch and "pin_sync" in baseline:
            from .layout_pin_sync import check_scope

            check_scope(manifest)
        sheet = sheet_only(manifest)
        from .catalog_sheet import scope

        catalog = scope(manifest)
        if (
            manifest["domain"] != DOMAIN
            or manifest["approval_channel"] != CHANNEL
            or manifest["authority"] != issuer
            or manifest["kind"] not in ("cbb", "batch")
            or not _SHA.fullmatch(manifest["plan_hash"])
            or type(manifest["instance_count"]) is not int
            or not isinstance(manifest["instances"], list)
            or manifest["instance_count"] != len(manifest["instances"])
            or (
                not batch and (manifest["standalone"] is not True or not manifest["instance_count"])
            )
            or (
                batch
                and (
                    not local
                    or manifest["instance_count"]
                    or manifest.get("standalone")
                    or (
                        not sheet
                        and not catalog
                        and manifest["operations"]
                        != [
                            "bind_local_project"
                            if "writeback" in baseline
                            else "create_local_copy",
                            "apply_batch_moves_and_save",
                        ]
                    )
                    or not _SHA.fullmatch(baseline["host_archive_sha256"])
                    or not (sheet or catalog or manifest["moves"] or manifest["silk_moves"])
                    or not all(
                        isinstance(manifest[key], list)
                        and type(manifest[count]) is int
                        and manifest[count] == len(manifest[key])
                        for key, count in (("moves", "move_count"), ("silk_moves", "silk_count"))
                    )
                )
            )
            or mode not in ("HALF_OFFLINE", "OFFLINE", "ONLINE")
            or mode != baseline.get("mode", "ONLINE")
            or bool(local) != (mode != "ONLINE")
            or (local and not _SHA.fullmatch(baseline["parent_sha256"]))
        ):
            raise ValueError("仅允许签署本机预检通过的真人实例化或本地布局清单")
        return dict(
            domain=DOMAIN,
            approval_channel=CHANNEL,
            **issuer,
            plan_digest=manifest["plan_hash"],
            manifest_sha256=sha256(_canonical(manifest)).hexdigest(),
            local_project_path=local,
            receiver_friendly_name=manifest["receiver_friendly_name"],
            parent_sha256=baseline.get("parent_sha256", ""),
            mode=mode,
            account_uuid=baseline["account_uuid"],
            version=manifest["version"],
        )
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError("真人待签清单结构无效") from exc


def _port_label(value: str) -> str:
    """避免名称中的分隔符被读成另一条映射。"""
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("审批摘要含无效端口或网络名")
    return value if re.fullmatch(r"[\w./+-]+", value) else json.dumps(value, ensure_ascii=False)


def _summary(doc: dict[str, Any], fields: dict[str, str]) -> str:
    base = doc["baseline"]
    if doc["kind"] == "catalog_registration":
        return "\n".join(
            [
                "将现有模块库登记到嘉立创半离线工程列表",
                "仅追加这个工程的专属扫描目录，保留现有设置。",
                "不新建、不复制、不移动工程，不修改原理图、PCB 或母版。",
                f"工程  {_port_label(fields['receiver_friendly_name'])}",
                f"目录  {base['add_root']}",
                f"设置文件  {base['configuration']['config']}",
                "如客户端缓存目录，需重启嘉立创后显示。",
                "计划 SHA-256",
                fields["plan_digest"],
                f"有效期 {TTL} 秒，仅限本次。",
            ]
        )
    try:
        kind = "本地副本" if base["preexisting_components"] else "本地独立空白工程"
        if fields["mode"] == "ONLINE":
            kind = "云端工程"
        batch = doc["kind"] == "batch"
        lines = [
            "新建本地独立副本，批量移动 PCB 器件及位号，保存并独立重开核验。"
            if batch
            else f"新建{kind}，放置模块、同步 PCB、布局、保存并独立重开核验。",
            f"目标工程  {fields['local_project_path'] or fields['receiver_friendly_name']}",
            f"模式  {fields['mode']}    客户端 {fields['version']}",
            f"审批人  {fields['approver']}    账号 {fields['account_uuid']}",
        ]
        if "writeback" in base:
            lines[0] = "在已登记工作工程中原位覆盖主板布局及位号，保存并独立重开。不新建工程。"
            previous = base["writeback"]
            if "receipt_id" in previous:
                lines.append("上次验收回执 " + previous["receipt_id"])
                if "prior_archive_sha256" in previous:
                    if "relayout" in previous:
                        changes = previous["relayout"]
                        lines.extend(
                            [
                                "按当前现场重新布局，不恢复历史坐标。",
                                f"自上次验收后，{len(changes['moved'])} 件位姿及 {len(changes['silks'])} 件位号位置发生变化。",
                                f"隐藏封装标注与位号显示顺序成对重置 {changes['display_order_resets']} 组。",
                            ]
                        )
                    lines.extend(
                        [
                            "保留当前原理图和其他器件位姿，按现场基线续写。",
                            "上次重开归档 " + previous["prior_archive_sha256"],
                            "当前工程基线 " + previous["folder_sha256"],
                            "本次位号 "
                            + "、".join(_port_label(m["designator"]) for m in doc["moves"]),
                        ]
                    )
                    if "pin_sync" in base:
                        names = {
                            r["source_uid"]: r["designator"] for r in doc["before"]["components"]
                        }
                        lines.append("先按现有原理图同步以下 PCB 接网，再移动器件和位号。")
                        for item in base["pin_sync"]:
                            lines.append(
                                f"{names[item['uid']]} 脚 {item['pin']}    {item['old']} → {item['new']}"
                            )
            else:
                lines[0] = (
                    "首次原位写回。签署即确认该目标是独立可写测试或工作工程。原件、历史或正式工程请拒绝。"
                )
                lines.extend(
                    [
                        "仅移动主板器件和位号，覆盖保存，独立重开并原生 DRC。",
                        "工程身份 " + previous["project_uuid"],
                        "板 " + base["board_uuid"] + "  主 PCB " + base["pcb_doc_uuid"],
                        "原理图 "
                        + base["schematic_uuid"]
                        + "  图页 "
                        + " ".join(base["page_uuids"]),
                        "现场文件 SHA-256 " + previous["disk"]["files_sha256"],
                        "分文件基线 SHA-256 " + previous["folder_sha256"],
                    ]
                )
        if doc.get("stage") == "sync":
            lines[0] = f"第一阶段仅新建{kind}，放置模块、同步图板、保存并独立重开。禁止布局。"
        if resume := base.get("continuation"):
            flips = [
                p["designator"]
                for p in base["preexisting_components"]
                if resume["target_layers"].get(p["unique_id"], p["layer"]) != p["layer"]
            ]
            lines.extend(
                [
                    "第二阶段仅布局，禁止重复放置模块或同步。",
                    "同步检查点 " + resume["checkpoint_sha256"],
                    "翻面器件 " + ("、".join(flips) or "无"),
                ]
            )
        if "pose_limits" in base:
            lines.append("目标平面偏差上限 2 mil，接插件及安装孔 1 mil，角差 0.1°，硬约束优先。")
            for des, rule in sorted(base.get("readback_limits", {}).items()):
                lines.append(
                    f"{_port_label(des)} 附加上限 {rule['position_mil']} mil / {rule['angle_deg']}°"
                    + (
                        f"  机械朝向 {rule['required_angle_deg']}°"
                        if rule["required_angle_deg"] is not None
                        else ""
                    )
                )
        if base["host_archive_path"]:
            lines.append(f"只读宿主  {base['host_archive_path']}  {base['host_archive_sha256']}")
        if not batch and "host_links" in base:
            old_count = len(base["preexisting_components"])
            added = len(doc["after"]["components"]) - old_count
            lines.append(f"保护旧件 {old_count} 件，新增 {added} 件，原图和旧铜箔保持不变")
            if not base["host_links"]:
                lines.append("不接入宿主已有网络")
            for net, link in sorted(base["host_links"].items()):
                lines.append(
                    f"接入 {_port_label(net)}（{_port_label(link['role'])}）"
                    f"  原有 {len(link['existing'])} 脚，新增 {len(link['added'])} 脚"
                )
        if "detach" in base.get("catalog", {}):
            catalog = base["catalog"]
            delta = catalog["detach"]
            detail = delta["plan"]
            lines[0] = "原位解除模块关联并删除此工程的定义板和项目内模块符号，独立母版不动。"
            lines.extend(
                [
                    f"保留主板  {catalog['board_name']}、原理图、PCB 和 {len(catalog['rows'])} 行说明",
                    f"删除定义板  {detail['definition']['boardName']}  {detail['definition']['boardUuid']}",
                    f"删除工程内符号  {detail['symbol']}    解除引用  原理图 {detail['references']['SCH_PAGE']}  PCB {detail['references']['PCB']}",
                    f"保留独立母版  {delta['master']['module_id']}  版本 {delta['master']['revision']}",
                    "不创建工程，原位更新文件并独立重开。",
                ]
            )
        elif "catalog" in base:
            catalog = base["catalog"]
            lines[0] = (
                "原位命名展示板，追加原理图说明，保存并重开。保留所有器件、接网、PCB 和原生模块定义。"
            )
            lines.extend(
                [
                    f"板名  {catalog['old_name']} → {catalog['board_name']}",
                    f"图页  {catalog['page']}    新增 {len(catalog['rows'])} 行，含功能、器件、端口及注意事项",
                    "说明  " + doc["options"]["documentation"]["function"],
                    "布局原样保留，已有间距问题不修改。",
                ]
            )
        elif sheet_only(doc):
            review = base["sheet_review"]
            lines[0] = "仅创建原理图整理副本并重开验证。不得移动 PCB、修改网络或覆盖源工程。"
            lines.extend(
                [
                    f"图纸  {review['paper']} 横向  {review['title']}    添加原生图框和标题栏",
                    f"保留 {len(base['preexisting_components'])} 件，替换 {len(review['replaced_annotations'])} 条框注，"
                    f"简写显示 {len(review['aliases'])} 个内部网名（实际名称不变）",
                ]
            )
            for g in review["groups"]:
                lines.append(
                    f"  {g['title']}  {g['subtitle']}  整组平移 ({g['dx']}, {g['dy']}) ×10mil"
                )
            lines.append(
                f"原板已有 {len(review['prior_layout_findings'])} 项初排提示，本次不修板。"
            )
            lines.append("图页整理结果 SHA-256  " + review["output_sha256"])
        elif batch:
            lines.append(f"移动器件数  {doc['move_count']}    丝印数  {doc['silk_count']}")
        else:
            review = base.get("reuse_review", {})
            if proof := review.get("presign"):
                lines.append(
                    f"签前核验 {proof['status']}  手册 {len(proof['cores'])} 件，"
                    f"改值选型 {proof['materials']} 件，检查 {proof['components']} 件，"
                    f"阻断 {len(proof['blockers'])} 项"
                )
            lines.append("仅核对结构，须另核接入电压、极性、载流和实际回流。")
            for net, rail in review.get("host_power", {}).items():
                lines.append(
                    f"原宿主供电 {_port_label(net)}  {rail['direction']}  {rail['missing_evidence']}"
                )
            for iid, check in review.get("instances", {}).items():
                if eco := check.get("eco"):
                    if "cbb_designator" in eco:
                        lines.append(
                            f"派生 CBB 位号 {_port_label(eco['cbb_designator'])}，"
                            f"宿主只接受 {_port_label(eco['target_designator'])}，其他位号一律阻断"
                        )
                    lines.append(
                        f"单件补入 {_port_label(eco['source_designator'])} → "
                        f"{_port_label(eco['target_designator'])}，用户声明（待实读）"
                        f" {_port_label(eco['intent'])}，角色 {_port_label(eco['role'])}"
                    )
                    for link in eco["expected_connections"]:
                        kind = "新建" if link["kind"] == "NEW" else "接入"
                        lines.append(
                            f"    脚 {_port_label(link['pin'])} {kind} {_port_label(link['net'])}"
                            f"（原有 {link['existing_endpoints']} 个焊盘）"
                        )
                for ref, (old, new) in check.get("value_overrides", {}).items():
                    material = check.get("material_bindings", {}).get(ref)
                    selection = "物料待选型"
                    if material:
                        props = material["properties"]
                        selection = " ".join(
                            _port_label(str(x))
                            for x in (
                                props["Manufacturer"],
                                props["Manufacturer Part"],
                                material["key"],
                                props["Supplier Footprint"],
                            )
                        )
                    lines.append(
                        f"母版位号 {_port_label(ref)} 改值 {_port_label(old)} → "
                        f"{_port_label(new)}，{selection}"
                    )
                issues = [*check["blocking_missing_codes"], *check["source_gaps"]]
                result = "结构完整" if check["complete_for_reuse"] else "完整性待核"
                lines.append(
                    f"{_port_label(iid)}  {result}  {check['status']}  " + "、".join(issues)
                )
            lines.extend(
                [
                    "",
                    f"实例数  {doc['instance_count']}    自动整理丝印  {'是' if doc['arrange_silkscreen'] else '否'}",
                    "外部端口映射（端口 → 网络）",
                ]
            )
        for item in doc["instances"]:
            ports = "，".join(
                f"{_port_label(k)}→{_port_label(v)}"
                for k, v in sorted(item["port_net_map"].items())
            )
            lines.append(
                f"{item['instance_id']}    旋转 {item['group_rotation_deg']:g}°"
                f"    PCB 锚点 {item['pcb_anchor']} mil"
            )
            lines.append(f"    {ports or '无'}")
        lines.extend(
            ["", "计划 SHA-256", fields["plan_digest"], f"签发后有效期 {TTL} 秒，仅限一次。"]
        )
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("审批摘要不完整") from exc
    if not all(line.isprintable() for line in lines):
        raise ValueError("审批摘要含不可见字符")
    return "\n".join(lines)


def _sign_manifest(
    manifest_path: Path, out_path: Path, confirm: Callable[[str], None], *, dialog: bool = False
) -> dict[str, Any]:
    """两种确认方式共用同一份摘要，确认后复核原始字节和信任根，再接触私钥。"""
    _new_file(out_path)
    trust, blob = _trust()
    raw = read_approval_file(manifest_path)
    doc = _parse(raw)
    if raw != _canonical(doc):
        raise ValueError("待签清单字节与预检规范不符")
    fields = _fields(doc, trust)
    if doc["kind"] == "cbb":
        from .cbb_presign import check_pending

        check_pending(doc["baseline"])
    from .cbb_presign import check_stages

    check_stages(doc)
    summary = _summary(doc, fields)
    if dialog and doc["kind"] != "catalog_registration":
        summary += "\n\n" + (
            "点【是】仅授权本次原位写回指定工作工程，不创建副本。"
            if "writeback" in doc["baseline"]
            else "点【是】将签名允许本次一次性写入，绝不修改任何原工程。"
        )
    confirm(summary)
    if read_approval_file(manifest_path) != raw or _trust()[0] != trust:
        raise ValueError("确认期间清单或信任文件发生变化")
    from ._human_key import sign_payload

    now = int(time())
    record = dict(**fields, issued_at=now, expires_at=now + TTL, nonce=secrets.token_hex(32))
    payload = _canonical(record)
    signature = sign_payload(_private_path(), payload)
    try:
        verify_signature(blob, payload, signature)
    except ValueError as exc:
        raise ValueError("私钥与登记公钥不匹配，未签发") from exc
    ticket = dict(record, manifest=doc, signature=_encode(signature))
    _publish(out_path, _canonical(ticket))
    return ticket


def sign_manifest_interactive(manifest_path: Path, out_path: Path) -> dict[str, Any]:
    """确认码不接受参数或环境变量代填。"""
    _require_terminal()

    def confirm(summary: str) -> None:
        print(summary, flush=True)
        code = f"{secrets.randbelow(1_000_000):06d}"
        if input(f"核对以上全部内容后，请手动输入 {code} 并回车确认：") != code:
            raise ValueError("确认码不符，未签发")
        _require_terminal()

    return _sign_manifest(manifest_path, out_path, confirm)


def _windows_dialog(message: str) -> int:
    if os.name != "nt":
        raise ValueError("原生确认弹窗仅支持 Windows")
    box = ctypes.WinDLL("user32.dll", winmode=0x800).MessageBoxW
    box.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
    box.restype = ctypes.c_int
    # MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2（默认否）| MB_TOPMOST | MB_SETFOREGROUND
    flags = 0x00000004 | 0x00000020 | 0x00000100 | 0x00040000 | 0x00010000
    result: int = box(None, message, "EDA Agent · 确认一次性工程写入", flags)
    return result


def sign_manifest_dialog(
    manifest_path: Path, out_path: Path, *, dialog_fn: Callable[[str], int] | None = None
) -> dict[str, Any]:
    """仅接受原生弹窗的 IDYES。测试可注入接收完整正文的回调。"""
    show = _windows_dialog if dialog_fn is None else dialog_fn

    def confirm(summary: str) -> None:
        result = show(summary)
        if type(result) is not int or result != 6:  # IDYES
            raise ValueError("未确认本次写入，已拒绝签发")

    return _sign_manifest(manifest_path, out_path, confirm, dialog=True)


def verify_human_approval(envelope: bytes, manifest: dict[str, Any]) -> Decision:
    """预验和台账事务内分别实读公钥并核验，拒绝跨域、超时及任何字节漂移。"""
    trust, blob = _trust()
    fields = _fields(manifest, trust)
    ticket = _parse(envelope)
    if (
        set(ticket) != fields.keys() | {"issued_at", "expires_at", "nonce", "signature", "manifest"}
        or any(ticket[k] != v for k, v in fields.items())
        or _canonical(ticket) != envelope
        or _canonical(ticket["manifest"]) != _canonical(manifest)
    ):
        raise ValueError("真人审批包与计划、目标、清单或签发身份不匹配")
    start, end, nonce = ticket["issued_at"], ticket["expires_at"], ticket["nonce"]
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 < start <= time() < end
        or end - start > TTL
        or not isinstance(nonce, str)
        or not _SHA.fullmatch(nonce)
    ):
        raise ValueError("真人审批已过期、尚未生效或时限、随机数无效")
    signature = _decoded(ticket.pop("signature"))
    del ticket["manifest"]
    try:
        verify_signature(blob, _canonical(ticket), signature)
    except ValueError as exc:
        raise ValueError("真人审批签名无效") from exc
    return Decision(
        approval_id="human-local:" + nonce[:32],
        nonce=nonce,
        purpose=DOMAIN,
        approver=fields["approver"],
        plan_id=manifest["plan_id"],
        approved_digest=fields["manifest_sha256"],
        approved_at=datetime.fromtimestamp(start, UTC),
        expires_at=datetime.fromtimestamp(end, UTC),
        consumed=False,
    )
