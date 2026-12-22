// Runs the script of the management page (ui.py) against a small fake of the DOM, xterm.js and WebSocket.
// Usage: node ui_check.js <the page script>. It prints one line per check and exits with 1 if one failed.
class N { constructor(t){this.tag=t;this.children=[];this._text="";this.className="";this.style={};this.listeners={};this.value="";this.disabled=false;}
 get firstChild(){return this.children[0]||null} appendChild(c){this.children.push(c);return c} removeChild(c){this.children=this.children.filter(x=>x!==c)}
 set textContent(t){this._text=String(t);this.children=[]} get textContent(){return this._text+this.children.map(c=>c.textContent).join("")}
 addEventListener(n,f){this.listeners[n]=f} }
globalThis.Node = N; globalThis.window = globalThis;
const ids={}; for (const id of ["vcpus","mem","count","create","createStatus","vms","banner","target","term","termNote","termState"]) ids[id]=new N("x");
ids.vcpus.value="1"; ids.mem.value="128"; ids.count.value="1";
globalThis.document={getElementById:id=>ids[id],createElement:t=>new N(t),createTextNode:t=>{const n=new N("#t");n._text=t;return n}};
globalThis.location={protocol:"http:",host:"192.168.64.5:8000"};
const made=[]; 
globalThis.Terminal=class{constructor(o){this.cols=97;this.rows=31;this.written=[];this.disposed=false;this.h={};made.push(this)}
 loadAddon(){} open(){} focus(){} dispose(){this.disposed=true} write(d){this.written.push(d)}
 onData(f){this.h.data=f} onBinary(f){this.h.bin=f} onResize(f){this.h.resize=f}};
globalThis.FitAddon={FitAddon:class{fit(){}}};
globalThis.ResizeObserver=class{observe(){} disconnect(){this.off=true}};
const sockets=[];
globalThis.WebSocket=class{constructor(url){this.url=url;this.readyState=1;this.sent=[];this.closed=false;sockets.push(this)} send(d){this.sent.push(d)} close(){this.closed=true}};
Object.defineProperty(globalThis,"crypto",{value:{getRandomValues:(a)=>require("crypto").randomFillSync(a)}});
globalThis.setInterval=()=>0;
const calls=[]; let postAnswers=[503,201];
globalThis.fetch=async(url,opt={})=>{calls.push([opt.method||"GET",url,opt.headers&&opt.headers["Idempotency-Key"]]);
  if(opt.method==="POST"){const code=postAnswers.shift();return {status:code,ok:code<300,headers:{get:k=>k==="Retry-After"?"1":null},json:async()=>code<300?{id:"aaa",state:"running"}:{detail:"at capacity"}}}
  return {ok:true,json:async()=>({vms:[{id:"aaa",state:"running",vcpus:1,mem_mib:128,boot_ms:300,net:{ip:"10.20.0.10"},history:[{at:Date.now()/1000}]}]})}};
globalThis.setTimeout=(f)=>{f();return 0};
eval(require("fs").readFileSync(process.argv[2],"utf8"));
const tick=()=>new Promise(r=>setImmediate(r));
const ok=(c,m)=>{console.log((c?"ok   ":"FAIL ")+m); if(!c) process.exitCode=1};
(async()=>{
 await tick();
 ids.create.listeners.click(); for (let i=0;i<6;i++) await tick();
 const posts=calls.filter(c=>c[0]==="POST");
 ok(posts.length===2 && posts[0][2] && posts[0][2]===posts[1][2], "a retry after 503 sends the same key");
 ok(ids.createStatus.textContent.startsWith("1 running"), "the page reports the VM running: "+ids.createStatus.textContent);
 const row=ids.vms.children[0].children[1].children[0]; const termBtn=row.children[7].children[0];
 ok(termBtn.textContent==="Terminal" && !termBtn.disabled, "running VM has a Terminal button");
 ok(row.children[2].textContent==="10.20.0.10", "the table shows the address of the VM: "+row.children[2].textContent);
 termBtn.listeners.click();
 const ws=sockets[0], t=made[0];
 ok(ws.url==="ws://192.168.64.5:8000/vms/aaa/shell?cols=97&rows=31", "address carries the VM and the size: "+ws.url);
 ok(ids.target.textContent==="aaa","target shows the VM");
 t.h.data("ls\r"); ok(ws.sent[0] instanceof Uint8Array && Buffer.from(ws.sent[0]).toString()==="ls\r","typed text goes out as bytes");
 t.h.data("é"); ok(Buffer.from(ws.sent[1]).toString()==="é","non-ASCII goes out as UTF-8");
 t.h.resize({cols:120,rows:40}); ok(ws.sent[2]==='{"resize":[120,40]}',"resize goes out as text");
 ws.onmessage({data:new Uint8Array([104,105]).buffer}); ok(t.written[0] instanceof Uint8Array && t.written[0][0]===104,"bytes from the shell go to the terminal");
 ws.onmessage({data:JSON.stringify({exit:3})}); ok(String(t.written.at(-1)).includes("exited with code 3"),"exit message is shown");
 ws.onmessage({data:JSON.stringify({error:"bad\u001b[2Jthing"})}); ok(!String(t.written.at(-1)).includes("\u001b[2J"),"control characters in server text are removed");
 ws.readyState=3; t.h.data("x"); ok(ws.sent.length===3,"nothing is sent after the socket closed");
 termBtn.listeners.click();
 ok(ws.closed && t.disposed,"opening another terminal closes the first one");
 ok(sockets.length===2 && made.length===2,"a new terminal and socket exist");
 globalThis.Terminal=undefined; ids.termNote.textContent="";
 ids.vms.children[0].children[1].children[0].children[7].children[0].listeners.click();
 ok(ids.termNote.textContent.includes("terminal files are missing"),"missing xterm files give a clear note");
})();
