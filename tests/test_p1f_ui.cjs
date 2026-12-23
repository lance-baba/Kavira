const {JSDOM}=require("jsdom");
const assert=require("node:assert/strict");
const read=x=>require("node:fs").readFileSync(require("node:path").join(__dirname,"../app/web",x),"utf8");
async function test(){
 const dom=new JSDOM(read("index.html"),{url:"http://localhost/",runScripts:"outside-only"});
 const w=dom.window;
 try{
  w.localStorage.setItem("kavira.lang","zh");
  w.fetch=async()=>({json:async()=>({code:200,data:{}})});
  await w.eval(read("app.js")+"\n;window.apply=applyStatus;window.loadForm=loadConfig;appReady;");
  const el=n=>w.document.getElementById(n);
  for(const [phase,word] of [["starting","启动"],["loading","加载"],["ready","已就绪"],["failed","重试"]]){
   w.apply({ready:true,license:{activated:true,status:"OK"},db:{vec_ready:true,docs:1},
    ai:{builtin:{phase,elapsed:7,active:true},generation_check:phase==="ready"?"passed":"untested",
    state:phase==="ready"?"ready":"no_runtime",resolved:phase==="ready"?"ollama":"offline"}});
   assert.ok(el("aiGuide").textContent.includes(word),phase);
   assert.ok(!el("aiGuide").textContent.includes("请先安装"),phase);
   assert.equal(el("aiRetry").hidden,phase!=="failed");
  }
  w.fetch=async url=>({json:async()=>({code:200,builtin_available:true,builtin_active:true,
      data:{AI:{provider:"auto",ollama_chat_model:""}}})});
  await w.loadForm();
  assert.ok(el("cfgForm").textContent.includes("仅用内置 Qwen"));
  assert.ok(!el("cfgForm").textContent.includes("正在读取本地 Ollama"));
  assert.ok(!el("cfgForm").textContent.includes("加载中…"));
  console.log("PASS built-in starting, loading, ready, failure and retry");
 }finally{w.close();}
}
test().catch(err=>{console.error(err);process.exitCode=1;});
