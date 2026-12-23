const { JSDOM } = require("jsdom");
const assert = require("node:assert/strict");
const load = file => require("node:fs").readFileSync(require("node:path").join(__dirname, "../app/web",file),"utf8");
async function run() {
  const dom = new JSDOM(load("index.html"), {url:"http://localhost/",runScripts:"outside-only",pretendToBeVisual:true});
  const w = dom.window, el = id => w.document.getElementById(id);
  const requests = [];
  w.localStorage.setItem("kavira.lang","zh");
  w.Element.prototype.scrollIntoView = () => {};
  w.fetch = async url => { requests.push(url); return {json:async()=>({code:200,data:{}})}; };
  try {
    await w.eval(load("app.js") + "\n;window.ui={applyStatus,handleFrame}; appReady;");
    assert.ok(el("aiGuide"));
    for (const [state, check, text] of [
      ["no_runtime","untested","未检测到"],["no_model","untested","没有对话模型"],
      ["selection_required","untested","选择"],["model_missing","untested","找不到"],
      ["model_not_chat","untested","不支持"],["ready","failed","失败"],["ready","passed","测试通过"]
    ]) {
      w.ui.applyStatus({ready:true,license:{activated:true,status:"OK"},db:{docs:2,vec_ready:true},
        ai:{state, generation_check:check, resolved:state==="ready"?"ollama":"offline"}});
      for (const word of ["已激活","检索",text]) assert.ok(el("aiGuide").textContent.includes(word),word);
    }
    el("aiSetup").click();
    await new Promise(setImmediate);
    assert.equal(el("localSetup").open, true);
    assert.equal(w.document.querySelectorAll("#localSetup a, #localSetup img").length, 0);
    assert.match(el("localSetup").textContent, /ollama.com\/download\/windows/);
    const bubble = w.document.createElement("div");
    w.ui.handleFrame({type:"meta",provider:"ollama"},bubble);
    w.ui.handleFrame({type:"delta",content:"生成内容"},bubble);
    assert.match(bubble.textContent,/本地 AI 生成/);
    const other = w.document.createElement("div");
    w.ui.handleFrame({type:"meta",provider:"ollama"},other);
    w.ui.handleFrame({type:"delta",kind:"excerpt",content:"资料"},other);
    assert.match(other.textContent,/原文摘录/);
    assert.doesNotMatch(other.textContent,/AI 生成/);
    assert.ok(requests.every(u=>u.startsWith("/api/")&&!/pull|download|ai\/test/.test(u)));
    console.log("PASS startup, local setup states and per-answer labels");
  } finally { dom.window.close(); }
}
run().catch(e=>{ console.error(e); process.exitCode=1; });
