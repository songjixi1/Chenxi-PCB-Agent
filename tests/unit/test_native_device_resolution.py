"""离线模拟原生器件库返回，只检验身份校验与只读降级。"""

import json
import shutil
import subprocess

import pytest

from eda_agent.eda_adapter.device_resolution import RESOLVE_DEVICES_JS

_PROGRAM = r"""
const check=(ok,msg)=>{if(!ok) throw Error(msg)};
const hit=(id,name,code="C7")=>({
    name,uuid:id,libraryUuid:"lib",otherProperty:{"Manufacturer Part":name,"Supplier Part":code}
});
const right=hit("1","TLV70032DDCR");
const miss=hit("2","TLV70032DDCT");
const calls=[];
const setTimeout = (cb,ms)=>{calls.push(ms);cb()};
const eda={
    lib_LibrariesList:{getSystemLibraryUuid:()=>"lib"},
    lib_Device:{
        getByLcscIds:()=>{
            calls.push("id");
            if(mode==="offline") throw Error("unavailable");
            if(mode==="ambiguous")return [right,{...right,uuid:"3"}];
            if(mode==="truncated")return Array(20).fill(right);
            if(mode==="missing")return [{...right,otherProperty:{}}];
            if(mode==="conflict")return [hit("1",right.name,"C8")];
            if(mode==="empty")return [];
            return [miss,hit("3","TLV70032QDDCRQ1"),right,right];
        },
        searchByProperties:()=>{
            calls.push("attributes");
            if(mode==="cold" && calls.length===1) throw {code:"DOCUMENT_NOT_READY"};
            if(mode==="offline") throw Error("unavailable");
            return [];
        },
        search:()=>{calls.push("keyword");return mode==="cold"?[miss,right]:[]}
    }
};
"""
_RUN = r"""
(async()=>{
    const spec={supplier_part:mode==="cold"?"":"C7",mpn:right.name};
    if(mode==="explicit")Object.assign(spec,{library_uuid:"lib",device_name:miss.name});
    if(mode==="local")Object.assign(spec,{library_uuid:"mine",device_name:"part",mpn:"",supplier_part:""});
    try {
        const results=await resolveDevices(["U1","U2"].map(designator=>({...spec,designator})));
        console.log(JSON.stringify({calls,parts:[...results.values()]}));
    } catch(e){console.log(JSON.stringify({calls,error:e.message}))}
})();
"""


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("order", ""),
        ("cold", ""),
        ("local", ""),
        ("empty", "未查到"),
        ("offline", "检索异常"),
        ("ambiguous", "不唯一"),
        ("conflict", "不符"),
        ("missing", "不符"),
        ("truncated", "未穷尽"),
        ("explicit", "不符"),
    ],
)
def test_native_resolution(mode: str, reason: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 Node")
    js = f"const mode={json.dumps(mode)};\n" + _PROGRAM + RESOLVE_DEVICES_JS + _RUN
    result = json.loads(subprocess.check_output([node, "-e", js], timeout=15))
    if reason:
        assert reason in result["error"] and "U1" in result["error"]
        return
    one, two = result["parts"]
    assert one == two
    if mode == "local":
        assert one == dict(libUuid="mine", devName="part", source="explicit")
        assert not result["calls"]
        return
    assert one["deviceUuid"] == "1" and one["mpn"] == "TLV70032DDCR"
    assert one["supplier_part"] == "C7"
    if mode == "cold":
        assert result["calls"] == ["attributes", 2200, "attributes", "keyword"]
        assert one["source"] == "search"
    else:
        assert result["calls"] == ["id"] and one["source"] == "getByLcscIds"
