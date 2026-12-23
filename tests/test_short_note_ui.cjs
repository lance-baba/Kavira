// Run with Node and the existing jsdom test environment. No network or real license.
const {JSDOM} = require("jsdom");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const assert = require("node:assert/strict");
const load = file => readFileSync(join(__dirname, "..", "app/web", file), "utf8");
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function run() {
  const dom = new JSDOM(load("index.html"), {url:"http://localhost/", runScripts:"outside-only", pretendToBeVisual:true});
  const w = dom.window, $ = selector => w.document.querySelector(selector);
  const related = {title:"标签 <img src=x>", doc_id:"one", path:"notes/a.md",
    parent_id:"p", snippet:"实体书放在乌木匣里。<img src=y>", source_start_line:1, source_end_line:1};
  const notes = [{doc_id:"one", title:related.title, rel_path:related.path}];
  let trash = [], calls = [], turn = 0;
  w.localStorage.setItem("kavira.lang", "zh");
  w.Element.prototype.scrollIntoView = () => {};
  w.TextDecoder = TextDecoder;
  w.fetch = async url => {
    calls.push(url);
    if (url === "/api/chat/completions") {
      const frames = [{type:"references",refs:[]}, {type:"meta",related:turn++ ? null : related},
        {type:"delta",content:"资料不足"}, {type:"done"}];
      return new Response(frames.map(f => "data:" + JSON.stringify(f) + "\n\n").join(""));
    }
    let data = {};
    if (url.startsWith("/api/notes?")) data = notes;
    if (url.startsWith("/api/collections")) data = {trash, membership:{}, display_titles:{}, collections:[]};
    if (url.startsWith("/api/search?")) data = {references:[], related};
    if (url.startsWith("/api/notes/")) data = {content:"实体书放在乌木匣里。",path:related.path};
    return {json:async () => ({code:200,data})};
  };
  try {
    await w.eval(load("app.js") + "\n;window.testUI={loadNotes,send,applyLicenseGate}; appReady;");
    const ui = w.testUI;
    await ui.loadNotes();
    ui.applyLicenseGate({license:{activated:false}});
    $("#noteFilter").value = "放哪儿能找到";
    $("#noteFilter").oninput();
    await wait(400);
    assert(calls.some(url => url.startsWith("/api/search?local_only=1")));
    assert($("#noteList").textContent.includes("可能相关"));
    assert(!$("#noteList img"));
    await $("#noteList .list-item").onclick();
    assert($("#noteView").textContent.includes("乌木匣"));
    assert(calls.some(url => url.includes("parent_id=p")));
    trash = ["one"];
    await ui.loadNotes();
    await wait(400);
    assert(!$("#noteList .list-item"));
    trash = [];
    $("#noteFilter").value = "";
    await ui.loadNotes();
    ui.applyLicenseGate({license:{activated:true}});
    for (const q of ["实体书存哪儿了", "另一条提问"]) {
      $("#chatInput").value = q;
      await ui.send();
    }
    const buttons = w.document.querySelectorAll(".bubble .related-note");
    assert.equal(buttons.length, 1);
    assert(!$(".bubble .cite, .bubble .ref, .bubble img"));
    assert(buttons[0].textContent.includes("可能相关"));
    calls = [];
    await buttons[0].onclick();
    assert(calls.some(url => url.includes("parent_id=p")));
    assert($("#noteView").textContent.includes("乌木匣"));
    console.log("PASS local-only notes, label, escaping, trash, separate chat turns, source navigation");
  } finally { dom.window.close(); }
}
run().catch(e => {console.error(e); process.exitCode = 1;});
