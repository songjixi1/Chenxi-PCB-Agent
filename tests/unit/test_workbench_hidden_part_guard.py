"""用真实工作台事件与 SVG 渲染验证板面筛选，草稿只保存在内存中。"""

import subprocess
from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "src/eda_agent/workbench/static"

DOM = r"""
const assert = require("node:assert/strict");
const nodes = {}, events = {};
function element(id) {
  return nodes[id] ??= {
    value:"", hidden:true, options:[], parentElement:{}, clientWidth:1200, clientHeight:800,
    classList:{toggle(){}, remove(){}, contains(){return false}},
    setAttribute(k,v){this[k]=v}, click(){if(!this.disabled)this.onclick()},
    querySelectorAll:()=>[], addEventListener(){}, remove(){}, insertAdjacentHTML(){},
    replaceChildren(){}, setPointerCapture(){}, getScreenCTM:()=>({a:1,inverse(){}})
  };
}
const document = {
  hidden:true, documentElement:element("root"), getElementById:element, querySelector:element, querySelectorAll:()=>[],
  addEventListener(k,f){events[k]=f}
};
const location={search:""}, setInterval=()=>{}, setTimeout=()=>{}, cancelAnimationFrame=()=>{};
class Option {}
class ResizeObserver {observe(){}}
class DOMPoint {
  constructor(x,y){this.x=x;this.y=y}
  matrixTransform(){return this}
}
const schematicReader=()=>({show(){}}), createPowerPanel=()=>({sync(){}});
const showBoardModules=()=>{}, createRoutePanel=()=>({sync(){}}), boardObstacles=()=>[];
"""

SCENARIO = r"""
writeLabel=progress=activity=()=>{};
screenIssues=()=>[];
showModels=()=>{};
const part=(id,x,side)=>({id,ref:id,x,y:100,side,angle:0,pads:[]});
const board={id:"pcb",unit:"mil",bbox:[0,0,1500,500],
  components:[part("U1",960,"Top"),part("U2",400,"Bottom")]};
const versions=new Map();
request=async body=>{
  const next=structuredClone(body.restore ? versions.get(body.restore) : state);
  if(body.selection)next.selection=body.selection;
  for(const change of body.changes||[])
    Object.assign(next.views[0].components.find(p=>p.id===change.id),change);
  if(body.changes||body.restore){
    next.revision=state.revision+1;
    next.proposal=null;
  }
  versions.set(next.revision,next);
  return next;
};
adopt({views:[board],zones:[],notes:[],revision:1,versions:[1],
       selection:{view:"pcb",ids:[]},proposal:{id:"test"}});
$("grid").value="10";
const svg=$("canvas"), surface=$("surface"), u=()=>getView().components[0];
const tick=async()=>{await new Promise(setImmediate);assert.ok(!failed,$("modalBody").innerHTML)};
const key=async(key,ctrlKey=false,shiftKey=false)=>{
  events.keydown({key,ctrlKey,shiftKey,target:{closest:()=>null},preventDefault(){}});
  await tick();
};
const layer=async value=>{surface.value=value;surface.onchange();await tick()};
const treePick=async(...ids)=>{
  events.click({target:{closest:q=>q==="button"?{dataset:{ids:JSON.stringify(ids)}}:null}});
  await tick();
};
const pointer=(id,x,y=-100)=>({button:0,pointerId:1,clientX:x,clientY:y,preventDefault(){},
  target:{closest:q=>q==="[data-u]"&&id?{dataset:{u:id}}:null}});
async function dragPart(id,x,dx){
  svg.onpointerdown(pointer(id,x));
  svg.onpointerup(pointer(id,x+dx));
  await tick();
}
async function hiddenGuard(){
  const before=structuredClone(state);
  for(const k of ["ArrowRight","ArrowLeft","ArrowUp","ArrowDown","r","f"]){
    await key(k);
    assert.deepEqual(state,before,k);
  }
  editor.adjust({dx:10,turn:90,side:"flip"});
  await tick();
  await dragPart("U1",960,30);
  assert.deepEqual(state,before);
}
(async()=>{
  await layer("Top");
  await dragPart("U1",960,0);
  assert.equal(u().x,960);
  await key("f");
  assert.equal(u().side,"Bottom");
  if(surface.value==="Top")await hiddenGuard();
  assert.equal(surface.value,"Bottom");
  assert.ok(svg.innerHTML.includes('data-u="U1"'));
  assert.equal($("mirrorBoard")["aria-pressed"],"true");
  assert.deepEqual(activeIds(),["U1"]);
  await key("z",true);
  assert.equal(u().side,"Top");
  assert.deepEqual(activeIds(),[]);
  await hiddenGuard();
  await key("z",true,true);
  assert.equal(u().side,"Bottom");
  await treePick("U1");
  await key("ArrowRight");
  assert.equal(u().x,950);
  await layer("Top");
  assert.deepEqual(activeIds(),[]);
  assert.ok($("picked").hidden && $("flip").disabled && $("rotate").disabled);
  assert.ok(!$("tree").innerHTML.includes("row selected"));
  await hiddenGuard();
  $("search").value="U1";
  $("search").oninput();
  assert.ok($("tree").innerHTML.includes('data-ids="[&quot;U1&quot;]"'));
  await treePick("U1");
  assert.ok($("tree").innerHTML.includes("row selected"));
  $("search").value="";
  assert.ok(svg.innerHTML.includes('data-u="U1"'));
  $("flip").click();await tick();
  assert.equal(u().side,"Top");
  assert.equal(surface.value,"Top");
  assert.equal($("mirrorBoard")["aria-pressed"],"false");
  await treePick("U1","U2");
  assert.equal(surface.value,"");
  assert.deepEqual(activeIds(),["U1","U2"]);
  await layer("Top");
  assert.deepEqual(activeIds(),["U1"]);
  assert.equal($("pickCount").textContent,"U1");
  await layer("");
  svg.onpointerdown(pointer(null,0,0));
  svg.onpointerup(pointer(null,1500,-500));
  await tick();
  assert.deepEqual(activeIds(),["U1","U2"]);
  const rev=state.revision;
  state.proposal={id:"kept"};
  await layer("Bottom");
  assert.deepEqual(activeIds(),["U2"]);
  assert.equal(state.revision,rev);
  assert.equal(state.proposal.id,"kept");
  await layer("Top");
  svg.onpointerdown(pointer(null,0,0));
  svg.onpointerup(pointer(null,1500,-500));
  await tick();
  assert.deepEqual(activeIds(),["U1"]);
  surface.value="Bottom";
  await hiddenGuard();
  await layer("");
  await treePick("U1","U2");
  // 模拟外部直接切层，尚未触发 change，编辑器仍持有跨面选区。
  surface.value="Top";
  const other=structuredClone(getView().components[1]);
  editor.adjust({dx:10});await tick();
  assert.equal(u().x,960);
  assert.deepEqual(getView().components[1],other);
  await key("r");
  assert.equal(u().angle,90);
  await dragPart("U1",960,20);
  assert.equal(u().x,980);
  svg.onpointerdown(pointer("U1",980));
  await layer("Bottom");
  svg.onpointerup(pointer("U1",1020));await tick();
  assert.equal(u().x,980);
  assert.deepEqual(getView().components[1],other);
  await layer("");
  await treePick("U1","U2");
  await dragPart("U1",980,10);
  assert.deepEqual(getView().components.map(p=>p.x),[990,410]);
  $("rotate").click();await tick();
  assert.deepEqual(getView().components.map(p=>p.angle),[180,90]);
  await key("f");
  assert.deepEqual(getView().components.map(p=>p.side),["Bottom","Top"]);
  assert.equal(surface.value,"");
  assert.deepEqual(activeIds(),["U1","U2"]);
  await layer("Bottom");
  assert.deepEqual(activeIds(),["U1"]);
  await key("f");
  assert.equal(surface.value,"Top");
  await treePick("U1","U2");
  await key("f");
  assert.equal(surface.value,"Bottom");
  assert.deepEqual(activeIds(),["U1","U2"]);
  assert.deepEqual(getView().components.map(p=>p.side),["Bottom","Bottom"]);
  await treePick("U2");
  $("lock").click();await tick();
  await treePick("U1","U2");
  await key("f");
  assert.deepEqual(getView().components.map(p=>p.side),["Top","Bottom"]);
  assert.deepEqual(activeIds(),["U1"]);
  assert.deepEqual(state.selection.ids,["U1"]);
})().catch(e=>{console.error(e);process.exitCode=1});
"""


def test_workbench_hidden_part_guard() -> None:
    scripts = [
        (STATIC / name).read_text(encoding="utf-8") for name in ("editor.js", "workbench.js")
    ]
    result = subprocess.run(
        ["node", "-"],
        input="\n".join([DOM, *scripts, SCENARIO]),
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
