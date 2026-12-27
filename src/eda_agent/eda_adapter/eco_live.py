"""M10 嘉立创 Pro 4.1.128 真实 ECO 改版（原理图裁剪/参数修改 + 同步 PCB + 独立重开验收）适配器。

架构边界：
- 仅由 `safe_executor/eco_executor.py` 调度；
- 严格遵循安全红线 1、4、6、10：
  1. 原工程 100% 只读零触碰：直接从本地只读源 `.epro2` 导入独立新副本；
  2. 副本逐件核验身份（`Unique ID` + `Designator`），绝不假设 `primitiveId` 在副本中自动保留；
  3. 仅对计划白名单内的器件执行裁剪或业务属性更新，严格过滤 9 个内部保留键保护 `Unique ID` 与 PCB 绑定；
  4. 写后强制关闭 CLI 会话，并在全新独立会话重开验证原理图、宿主主 PCB 位姿/网表与完整归档。
"""

from __future__ import annotations

import base64
import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import _live_scope as live
from .capture import _read
from .client import Client, _blank_session, _mode, _scratch
from .offline import read_live_board
from .write_permit import require_write


@dataclass(frozen=True, slots=True)
class EcoCopyRef:
    """独立 ECO 改版副本的身份句柄（绑定宿主主原理图、全部图页与宿主主 PCB）。"""

    project_uuid: str
    friendly_name: str
    board_name: str
    schematic_uuid: str
    schematic_name: str
    page_names: tuple[str, ...]
    page_uuid_by_name: dict[str, str]
    pcb_doc_uuid: str
    board_uuid: str = ""
    account_uuid: str = ""


@dataclass(frozen=True, slots=True)
class LiveEcoPcbComponent:
    """宿主主 PCB 上单个实测器件的位姿与全引脚网表。"""

    unique_id: str
    primitive_id: str
    designator: str
    name: str
    value: str
    x_mil: float
    y_mil: float
    layer_id: int
    angle_deg: float
    pin_nets: dict[str, str]


@dataclass(frozen=True, slots=True)
class LiveEcoSchComponent:
    """原理图 Source 中实时回读的单个器件身份与业务属性。"""

    designator: str
    found: bool
    page_name: str
    primitive_id: str
    unique_id: str
    properties: dict[str, str]


@dataclass(frozen=True, slots=True)
class LiveEcoSnapshot:
    """独立会话重开后的完整 ECO 验收快照（原理图关键件 + 宿主主 PCB 全量 + 归档）。"""

    copy_ref: EcoCopyRef
    pcb_components: tuple[LiveEcoPcbComponent, ...]
    sch_components: dict[str, LiveEcoSchComponent]
    pcb_netlist: dict[str, Any]
    drc_summary: dict[str, Any]
    archive_bytes: bytes | None = None
    schematic_netlist: dict[str, Any] | None = None


_IMPORT_COPY_JS = live.IMPORT_SOURCE
_INSPECT_COPY_JS = live.BIND

_APPLY_ECO_AND_SYNC_JS = (
    live.SCOPE
    + live.SAVE_PAGE
    + live.SAVE_PCB
    + live.SYNC
    + """
    const reserved = new Set(["Symbol","SymbolName","Device","DeviceName","Devices",
        "Footprint","FootprintName","Footprints","Unique ID","Designator","__proto__"]);
    const locate = async (t, update) => {
        const page = target.pageUuidByName[t.page_name];
        check(text(page) && text(t.unique_id) && text(t.designator),"目标图页或身份不明");
        await activate(page,1);
        await consistent(page);
        const res = await eda.sch_SourcePrimitiveComponent.get({
            projectId:id, schematicName:target.schematicName,
            pageName:t.page_name, designator:t.designator
        });
        const v = res?.value, props = v?.properties;
        check(res?.ok === true && text(v?.primitiveId) &&
              props?.["Unique ID"] === t.unique_id &&
              (!("Designator" in props) || props.Designator === t.designator),
              "原理图器件身份冲突或缺失");
        const before = Object.create(null), next = Object.create(null);
        if (update) {
            const keys = Object.keys(t.property_updates);
            check(keys.length && keys.length === Object.keys(t.expected_before_values).length,
                "改值范围与旧值清单不一致");
            for (const [k,value] of Object.entries(props)) {
                if (!reserved.has(k) && value != null) next[k] = String(value);
            }
            for (const k of keys) {
                check(text(k) && !reserved.has(k) && Object.hasOwn(props,k) && props[k] != null &&
                    Object.hasOwn(t.expected_before_values,k) &&
                    String(props[k]) === t.expected_before_values[k] &&
                    typeof t.property_updates[k] === "string", "改值目标旧值不符或字段未授权");
                before[k] = String(props[k]);
                next[k] = t.property_updates[k];
            }
        }
        return {page,primitiveId:v.primitiveId,before,next};
    };
    // 在第一次删除之前预查全部目标。逐项修改前再次实读，并绑定预查图元。
    const checked = new Map();
    for (const group of [args.updateTargets,args.removeTargets]) {
        for (const t of group) {
            check(!checked.has(t.unique_id),"操作目标重复");
            const loc = await locate(t, group === args.updateTargets);
            checked.set(t.unique_id,loc.primitiveId);
        }
    }
    check(checked.size && await sha256(await (await exportFile(id)).arrayBuffer()) ===
          args.copyArchiveSha256,"副本临写基线变化");
    const removedReceipts = [], updatedReceipts = [], touched = new Set();
    for (const group of [args.removeTargets,args.updateTargets]) {
        for (const t of group) {
            const update = group === args.updateTargets;
            const loc = await locate(t,update);
            check(checked.get(t.unique_id) === loc.primitiveId,"临写前图元发生变化");
            const spec = {projectId:id,schematicName:target.schematicName,
                pageName:t.page_name,primitiveId:loc.primitiveId};
            const receipt = {designator:t.designator, unique_id:t.unique_id,
                page_name:t.page_name,primitive_id:loc.primitiveId};
            await active(loc.page,1);
            deadline();
            if (update) {
                const result = await eda.sch_SourcePrimitiveComponent.update(
                    {...spec,properties:loc.next});
                check(result?.ok === true, "修改器件属性失败");
                updatedReceipts.push({...receipt,before_values:loc.before,
                    after_values:t.property_updates});
            } else {
                check(t.with_wires === false,"禁止连带删除共享走线");
                const result = await eda.sch_SourcePrimitiveComponent.remove(
                    {...spec,withWires:false});
                check(result?.ok === true,"删除器件失败");
                removedReceipts.push({...receipt,result:result.value});
            }
            await consistent(loc.page);
            touched.add(t.page_name);
        }
    }
    for (const name of touched) await savePage(target.pageUuidByName[name]);
    await activate(args.pcbDocUuid,3);
    await sync();
    return {ok:true,removedReceipts,updatedReceipts,touchedPages:Array.from(touched)};
"""
    + live.END
)


_REOPEN_ECO_VERIFY_JS = (
    live.SCOPE
    + """
    const schNetlist = await readSchematic();
    // 1. 原理图 Source 侧逐件核查目标器件（确认已删件消失、改值件新值已持久化）
    if (!args.pageNames?.length) return { ok: false, stage: "缺少原理图查询范围" };
    const schChecked = Object.create(null);
    for (const des of args.inspectSchDesignators) {
        let foundObj = { designator: des, found: false, page_name: "", primitive_id: "", unique_id: "", properties: {} };
        for (const pName of args.pageNames) {
            const res = await eda.sch_SourcePrimitiveComponent.get({
                projectId: args.projectUuid,
                schematicName: args.schematicName,
                pageName: pName,
                designator: des
            });
            if (res?.ok !== true || res.value === undefined) {
                return { ok: false, stage: "原理图查询缺少明确结果", detail: { des, pName } };
            }
            if (res.value !== null) {
                if (typeof res.value !== "object" || foundObj.found) {
                    return { ok: false, stage: "原理图器件身份不明确", detail: { des, pName } };
                }
                const v = res.value;
                const props = {};
                for (const [k, val] of Object.entries(v.properties || {})) {
                    if (val !== undefined && val !== null) props[String(k)] = String(val);
                }
                foundObj = {
                    designator: des,
                    found: true,
                    page_name: pName,
                    primitive_id: String(v.primitiveId || ""),
                    unique_id: String(props["Unique ID"] || ""),
                    properties: props
                };
            }
        }
        schChecked[des] = foundObj;
    }

    // 2. 宿主主 PCB 全量位姿与网表读回
    await activate(args.pcbDocUuid,3);
    const comps = await eda.pcb_PrimitiveComponent.getAll();
    const rawNetlist = await eda.pcb_Net.getNetlist("JLCEDA");

    const pcbRows = (comps || []).map(c => {
        const uid = String(c.getState_UniqueId() || "");
        let other = {};
        try { other = c.getState_OtherProperty() || {}; } catch {}
        return {
            unique_id: uid,
            primitive_id: String(c.getState_PrimitiveId() || ""),
            designator: String(c.getState_Designator() || ""),
            name: String(c.getState_Name() || ""),
            value: String(other?.Value ?? other?.value ?? ""),
            x_mil: Number(c.getState_X()),
            y_mil: Number(c.getState_Y()),
            layer_id: Number(c.getState_Layer()),
            angle_deg: Number(c.getState_Rotation())
        };
    });

    await active(args.pcbDocUuid,3);
"""
    + live.DRC
    + """
    const archiveBase64 = args.includeArchive ? await archive() : "";
    await active(args.pcbDocUuid,3);
    return {ok:true,schChecked,schNetlist,pcbComponents:pcbRows,
        netlist:rawNetlist,drcSummary,archiveBase64};
"""
    + live.END
)


def _scope(ref: EcoCopyRef) -> dict[str, object]:
    if set(ref.page_names) != ref.page_uuid_by_name.keys() or len(ref.page_names) != len(
        ref.page_uuid_by_name
    ):
        raise ValueError("原理图页范围不完整")
    return dict(
        accountUuid=ref.account_uuid,
        projectUuid=ref.project_uuid,
        friendlyName=ref.friendly_name,
        boardUuid=ref.board_uuid,
        boardName=ref.board_name,
        schematicUuid=ref.schematic_uuid,
        schematicName=ref.schematic_name,
        pageNames=list(ref.page_names),
        pageUuidByName=ref.page_uuid_by_name,
        pcbDocUuid=ref.pcb_doc_uuid,
    )


def _as_dict(val: object) -> dict[str, Any]:
    return dict(val) if isinstance(val, dict) else {}


def _as_list_dicts(val: object) -> list[dict[str, Any]]:
    if not isinstance(val, list):
        return []
    return [dict(x) for x in val if isinstance(x, dict)]


def _as_list_strs(val: object) -> list[str]:
    if not isinstance(val, list):
        return []
    return [str(x) for x in val]


class LiveEcoBackend:
    """面向真实嘉立创 Pro 4.1.128 的受控 ECO 改版与独立重开验收后端。"""

    def __init__(self, client: Client, root: Path) -> None:
        self._client = client
        self._root = root
        self._before: tuple[EcoCopyRef, str] | None = None

    def clone_eco_copy(
        self,
        *,
        source_project_uuid: str,
        friendly_name: str,
    ) -> EcoCopyRef:
        permit = require_write(self, "clone_eco_copy")
        if _mode(self._client) != "ONLINE":
            raise ValueError("仅允许在 ONLINE 模式创建副本")
        ts_ms = int(time.time() * 1000)
        slug = f"m10-eco-copy-{ts_ms}"
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m10-clone-") as td,
            _blank_session(self._client) as sess,
        ):
            res = _read(
                self._client,
                sess,
                Path(td) / "clone_eco.js",
                _IMPORT_COPY_JS,
                {
                    "sourceProjectUuid": source_project_uuid,
                    "friendlyName": friendly_name,
                    "slug": slug,
                    "expiresMs": permit.expires_ms,
                    "accountUuid": permit.baseline["account_uuid"],
                    "sourceArchiveSha256": permit.baseline["source_archive_sha256"],
                },
            )
            binding = live.bind_import(res, permit.register, friendly_name, slug)
            res = _read(self._client, sess, Path(td) / "bind.js", live.BIND, binding)
        return EcoCopyRef(
            project_uuid=str(res["projectUuid"]),
            friendly_name=str(res["friendlyName"]),
            board_name=str(res["boardName"]),
            schematic_uuid=str(res["schematicUuid"]),
            schematic_name=str(res["schematicName"]),
            page_names=tuple(_as_list_strs(res.get("pageNames"))),
            page_uuid_by_name={
                str(k): str(v) for k, v in _as_dict(res.get("pageUuidByName")).items()
            },
            pcb_doc_uuid=str(res["pcbDocUuid"]),
            board_uuid=str(res["boardUuid"]),
            account_uuid=str(res["accountUuid"]),
        )

    def inspect_existing_copy(self, *, project_uuid: str) -> EcoCopyRef:
        """只读核验已创建的独立 ECO 副本并返回其板卡/原理图/PCB 身份引用。"""
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m10-inspect-") as td,
            _blank_session(self._client) as sess,
        ):
            res = _read(
                self._client,
                sess,
                Path(td) / "inspect_eco_copy.js",
                _INSPECT_COPY_JS,
                {"projectUuid": project_uuid},
            )
        return EcoCopyRef(
            project_uuid=str(res["projectUuid"]),
            friendly_name=str(res["friendlyName"]),
            board_name=str(res["boardName"]),
            schematic_uuid=str(res["schematicUuid"]),
            schematic_name=str(res["schematicName"]),
            page_names=tuple(_as_list_strs(res.get("pageNames"))),
            page_uuid_by_name={
                str(k): str(v) for k, v in _as_dict(res.get("pageUuidByName")).items()
            },
            pcb_doc_uuid=str(res["pcbDocUuid"]),
            board_uuid=str(res["boardUuid"]),
            account_uuid=str(res["accountUuid"]),
        )

    def apply_eco_and_sync_pcb(
        self,
        *,
        copy_ref: EcoCopyRef,
        remove_targets: list[dict[str, Any]],
        update_targets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        permit = require_write(self, "apply_eco_and_sync_pcb")
        before, self._before = self._before, None
        if (
            before is None
            or before[0] != copy_ref
            or copy_ref.account_uuid != permit.baseline["account_uuid"]
        ):
            raise ValueError("未读取本次 ECO 副本的完整写前快照")
        if _mode(self._client) != "ONLINE":
            raise ValueError("仅允许在 ONLINE 模式修改副本")
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m10-apply-") as td,
            _blank_session(self._client) as sess,
        ):
            res = _read(
                self._client,
                sess,
                Path(td) / "apply_eco.js",
                _APPLY_ECO_AND_SYNC_JS,
                {
                    **_scope(copy_ref),
                    "expiresMs": permit.expires_ms,
                    "copyArchiveSha256": before[1],
                    "removeTargets": remove_targets,
                    "updateTargets": update_targets,
                },
            )
        return {
            "removed_receipts": _as_list_dicts(res.get("removedReceipts")),
            "updated_receipts": _as_list_dicts(res.get("updatedReceipts")),
            "touched_pages": _as_list_strs(res.get("touchedPages")),
        }

    def reopen_and_verify_snapshot(
        self,
        *,
        copy_ref: EcoCopyRef,
        inspect_sch_designators: list[str],
        include_archive: bool = True,
    ) -> LiveEcoSnapshot:
        self._before = None
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m10-reopen-") as td,
            _blank_session(self._client) as sess,
        ):
            res = _read(
                self._client,
                sess,
                Path(td) / "reopen_eco.js",
                _REOPEN_ECO_VERIFY_JS,
                {
                    **_scope(copy_ref),
                    "inspectSchDesignators": inspect_sch_designators,
                    "includeArchive": include_archive,
                },
            )
        netlist, rows = read_live_board(res.get("netlist"), res.get("pcbComponents"))
        pcb_comps = tuple(
            LiveEcoPcbComponent(
                unique_id=str(r["unique_id"]),
                primitive_id=str(r["primitive_id"]),
                designator=str(r["designator"]),
                name=str(r.get("name") or ""),
                value=str(r.get("value") or ""),
                x_mil=round(float(r["x_mil"]), 4),
                y_mil=round(float(r["y_mil"]), 4),
                layer_id=int(r["layer_id"]),
                angle_deg=round(float(r["angle_deg"]) % 360.0, 4),
                pin_nets={str(k): str(v) for k, v in _as_dict(r.get("pin_nets")).items()},
            )
            for r in rows
        )
        sch_map: dict[str, LiveEcoSchComponent] = {}
        for des, raw_obj in _as_dict(res.get("schChecked")).items():
            item = _as_dict(raw_obj)
            if not isinstance(item.get("found"), bool) or item.get("designator") != des:
                raise ValueError("原理图查询结果缺失或位号不符")
            sch_map[str(des)] = LiveEcoSchComponent(
                designator=str(item.get("designator") or des),
                found=item["found"],
                page_name=str(item.get("page_name") or ""),
                primitive_id=str(item.get("primitive_id") or ""),
                unique_id=str(item.get("unique_id") or ""),
                properties={str(k): str(v) for k, v in _as_dict(item.get("properties")).items()},
            )
        raw_b64 = str(res.get("archiveBase64") or "")
        arc_bytes = base64.b64decode(raw_b64, validate=True) if raw_b64 else None
        snapshot = LiveEcoSnapshot(
            copy_ref=copy_ref,
            pcb_components=pcb_comps,
            sch_components=sch_map,
            pcb_netlist=netlist,
            drc_summary=_as_dict(res.get("drcSummary")),
            archive_bytes=arc_bytes,
            schematic_netlist=live.sch_netlist(res.get("schNetlist")),
        )
        if arc_bytes:
            self._before = (copy_ref, hashlib.sha256(arc_bytes).hexdigest())
        return snapshot

    def open_visible_window(
        self,
        *,
        copy_ref: EcoCopyRef,
        focus_page_names: list[str] | None = None,
    ) -> None:
        pages = [copy_ref.page_uuid_by_name[p] for p in (focus_page_names or copy_ref.page_names)]
        live.open_view(self._client, self._root, {**_scope(copy_ref), "focusPages": pages})
