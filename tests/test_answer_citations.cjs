const {JSDOM} = require("jsdom");
const assert = require("node:assert/strict");
const load = name => require("node:fs").readFileSync(require("node:path").join(__dirname,"../app/web",name),"utf8");
const dom = new JSDOM(load("index.html"), {url:"http://localhost/",runScripts:"outside-only",pretendToBeVisual:true});
const w=dom.window;
w.localStorage.setItem("kavira.lang","zh");
w.fetch = async () => ({json:async()=>({code:200,data:{}})});
w.Element.prototype.scrollIntoView = () => {};
async function run() {
  try {
    await w.eval(load("app.js") + "\n;window.renderForTest=mdToHtml; appReady;");
    const box=w.document.createElement("div");
    box.innerHTML=w.renderForTest("正文[1] 另一处[^1] 未知[7] [0]",[{id:1,path:"notes/a.md",parent_id:"p"}]);
    assert.deepEqual(Array.from(box.querySelectorAll(".cite"), x=>x.dataset.path),["notes/a.md","notes/a.md"]);
    assert.ok(box.textContent.includes("[7]"));
    box.innerHTML=w.renderForTest("用户提问中有[1]");
    assert.equal(box.querySelectorAll(".cite").length,0);
    const refs = [{id:1,path:"a.md"},{id:2,path:"b.md"}];
    box.innerHTML = w.renderForTest("来源[2, 1]、[1，2] 未知[1, 9]", refs);
    assert.deepEqual(Array.from(box.querySelectorAll(".cite"), x=>x.dataset.path), ["b.md","a.md","a.md","b.md"]);
    assert.ok(box.textContent.includes("[1, 9]"));
    box.innerHTML = w.renderForTest("资料[1-2] 未知[1–3] 反向[2-1]", refs);
    assert.deepEqual(Array.from(box.querySelectorAll(".cite"), x=>x.dataset.path), ["a.md","b.md"]);
    assert.ok(box.textContent.includes("[1–3]") && box.textContent.includes("[2-1]"));
    console.log("PASS valid, missing and user-entered source numbers");
  } finally {dom.window.close();}
}
run().catch(e => {console.error(e); process.exitCode = 1;});
