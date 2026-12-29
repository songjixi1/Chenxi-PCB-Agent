"""新增电路和 ECO 的器件校验。检索交给原生库，只接受唯一且身份相符的结果。"""

RESOLVE_DEVICES_JS = r"""
const resolveDevices = async specs => {
    const verified = new Map();
    const resolved = new Map();
    const norm = s => String(s ?? "").trim();
    const rows = r => (Array.isArray(r) ? r : [r]).filter(d => d && d.uuid && d.name);
    let sysLib;
    let warmed = false;
    const readLibrary = async lookup => {
        try { return await lookup(); }
        catch (err) {
            if (warmed || err?.code !== "DOCUMENT_NOT_READY") throw err;
            warmed = true;
            await new Promise(resolve => setTimeout(resolve, 2200));
            return await lookup();
        }
    };
    for (const spec of specs) {
        const ref = spec.designator;
        check(!resolved.has(ref), "新增位号重复：" + ref);
        const id = norm(spec.supplier_part);
        const mpn = norm(spec.mpn);
        const lib = norm(spec.library_uuid);
        const name = norm(spec.device_name);
        check(!!lib === !!name, ref + " 库和器件名须同时提供");
        // 自定义库若只给库和器件名，保留该显式引用，不推断它具有任何采购身份。
        if (!id && !mpn) {
            check(lib && name, "缺少器件库引用、型号或订货号：" + ref);
            resolved.set(ref, {libUuid:lib,devName:name,source:'explicit'});
            continue;
        }
        const key = JSON.stringify([id,mpn,lib,name]);
        if (!verified.has(key)) {
            if (!lib && !sysLib) sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
            const libUuid = lib || sysLib;
            check(libUuid, "器件库不可用，无法核对 " + ref);
            let hits = [];
            let source;
            const failures = [];
            if (id) {
                try {
                    source = "getByLcscIds";
                    hits = rows(await readLibrary(() => eda.lib_Device.getByLcscIds(id,libUuid,true)));
                } catch (e) { failures.push(String(e)); }
            }
            // 部分离线模式下属性检索可能冷启动失败或空返。只重试只读检索。
            if (!hits.length) {
                try {
                    const filter = id ? {supplierId:id} : {partNumber:mpn};
                    source = "searchByProperties";
                    hits = rows(await readLibrary(() => eda.lib_Device.searchByProperties(filter,libUuid,undefined,undefined,20,1)));
                } catch (e) { failures.push(String(e)); }
            }
            if (!hits.length) {
                try {
                    source = "search";
                    hits = rows(await readLibrary(() => eda.lib_Device.search(mpn || id,libUuid,undefined,undefined,20,1)));
                } catch (e) { failures.push(String(e)); }
            }
            check(hits.length, ref + (failures.length ? " 检索异常：" + failures.join(" / ") : " 未查到指定器件"));
            check(hits.length < 20, ref + " 候选未穷尽，请缩小检索范围");
            const exact = new Map();
            for (const hit of hits) {
                const attrs = hit.otherProperty || {};
                if (id && norm(attrs["Supplier Part"]) !== id) continue;
                if (mpn && norm(attrs["Manufacturer Part"]) !== mpn) continue;
                if (name && name !== hit.name) continue;
                if (hit.libraryUuid && hit.libraryUuid !== libUuid) continue;
                exact.set(hit.uuid,{libUuid,devName:hit.name,source,deviceUuid:hit.uuid,
                    libraryValue:norm(attrs["Value"]),manufacturer:norm(attrs["Manufacturer"]),
                    supplier_part:norm(attrs["Supplier Part"]),mpn:norm(attrs["Manufacturer Part"])});
            }
            check(exact.size, ref + " 订货号、完整型号或库引用不符：" + id + " / " + mpn);
            check(exact.size===1, ref + " 器件候选不唯一，请指定库和器件名");
            verified.set(key,exact.values().next().value);
        }
        resolved.set(ref,verified.get(key));
    }
    return resolved;
};
"""
