const {JSDOM} = require("jsdom");
const assert = require("node:assert/strict");
const read = file => require("node:fs").readFileSync(require("node:path").join(__dirname,"../app/web",file),"utf8");
async function run() {
  const w = new JSDOM(read("index.html"), {url:"http://localhost/",runScripts:"outside-only"}).window;
  try {
    w.localStorage.setItem("kavira.lang","zh");
    w.fetch = async () => ({json:async()=>({code:200,data:{}})});
    w.Element.prototype.scrollIntoView = () => {};
    w.TextDecoder = TextDecoder;
    await w.eval(read("app.js") + "\n;window.testReady=appReady;window.hook=()=>{S.licenseOK=true;pollStatus=async()=>{};openNoteByPath=async(p,j)=>window.jumps.push([p,j.parent_id]);window.ask=send;};");
    await w.testReady;
    w.jumps = [];
    w.hook();
    const calls = [];
    w.fetch = async (url, req) => {
      const args = JSON.parse(req.body);
      calls.push(args);
      const refs = Array.from({length:args.offset?6:20}, (_,i) => ({
        id:i+1, path:args.mode+(args.offset+i)+".md", parent_id:"p"+(args.offset+i),title:"标题"}));
      const frames = [{type:"references",refs}, {type:"meta",provider:"offline",
        shown_documents:refs.length,counts:{matches:26,documents:26,offset:args.offset,more:!args.offset}},
        {type:"delta",kind:"excerpt",content:"原文 [^1]"}, {type:"done"}];
      return new Response(frames.map(f=>"data: "+JSON.stringify(f)+"\n\n").join(""));
    };
    const el = name=>w.document.querySelector(name);
    const bars = ()=>w.document.querySelectorAll(".source-index");
    el("#chatInput").value = "水鸟";
    await w.ask();
    assert.equal(calls[0].mode,"summary");
    assert.equal(bars()[0].querySelectorAll(".cite").length,20);
    el("#chatInput").value = "下一条草稿";
    await bars()[0].querySelector("button").onclick();
    await bars()[1].querySelector("button").onclick();
    assert.deepEqual(calls.map(c=>[c.query,c.mode,c.offset]),[["水鸟","summary",0],["水鸟","literal",0],["水鸟","literal",20]]);
    assert.equal(el("#chatInput").value,"下一条草稿");
    assert.equal(bars()[2].querySelector("button"),null);
    bars()[2].querySelector(".cite").click();
    bars()[0].querySelectorAll(".cite")[19].click();
    assert.equal(JSON.stringify(w.jumps),JSON.stringify([["literal20.md","p20"],["summary19.md","p19"]]));
    console.log("PASS summary, exact search, pagination, draft, cross-turn jumps");
  } finally { w.close(); }
}
run().catch(err=>{console.error(err);process.exitCode=1;});

