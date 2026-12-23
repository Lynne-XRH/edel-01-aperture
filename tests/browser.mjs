// Optional browser gate. All data and simulated requests remain on loopback.
import assert from "node:assert/strict";
import {spawn, execFileSync} from "node:child_process";
import {once} from "node:events";
import {randomUUID} from "node:crypto";
import {createInterface} from "node:readline";
const {chromium} = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const bench = process.argv.includes("--bench");
const total = Number(process.env.SAMPLES || 1000);
const service = spawn(process.env.PYTHON || "python", ["tests/serve_lab.py", ...(bench ? ["--bench"] : [])],
  {stdio:["ignore","pipe","pipe"]});
let transcript = "", root;
service.stderr.on("data",v => {transcript+=v; process.stderr.write(v);});
const lines = createInterface({input:service.stdout});
const ready = new Promise((resolve,reject) => {
  lines.on("line",v => {
    transcript+=v;
    if (v.startsWith("Cognitive Regulator")) resolve(v.split(" ").at(-1));
    else console.log(v);
  });
  service.on("exit",() => reject(Error("Server exited")));
});
const key = "sentinel-" + randomUUID();
let browser, peak = 0, timer;
const issues = [], outside = [];
// Sum the RSS of the launched Chromium tree, excluding the Python service and Node.
function sampleRSS() {
  const rows = execFileSync("ps",["-axo","pid=,ppid=,rss="],{encoding:"utf8"})
    .trim().split("\n").map(line => line.trim().split(/\s+/).map(Number));
  const descendants = new Set([process.pid]);
  for (let i = 0; i < 6; i++) {
    for (const [pid,parent] of rows) {
      if (pid !== service.pid && descendants.has(parent)) descendants.add(pid);
    }
  }
  const rss = rows.filter(([p]) => descendants.has(p) && p !== process.pid)
    .reduce((s,r) => s+r[2],0);
  peak = Math.max(peak,rss);
}
try {
  root = await ready;
  browser = await chromium.launch({executablePath:process.env.CHROMIUM_BIN || undefined,headless:true,
    args:["--disable-background-networking","--no-proxy-server"]});
  const page = await browser.newPage({viewport:{width:1350,height:850},reducedMotion:"reduce"});
  page.setDefaultTimeout(8000);
  page.on("pageerror",err => issues.push(err.message));
  page.on("console",e => { if(e.type()==="error" || e.text().includes(key)) issues.push(e.type()); });
  page.on("request",r => { if (!r.url().startsWith(root)) outside.push(r.url().split("/")[0]); });
  const counts = {};
  page.on("response",r => {
    const path = new URL(r.url()).pathname;
    counts[path] = (counts[path]||0)+1;
    if (r.status()>=400) issues.push(path+" "+r.status());
  });
  timer=setInterval(sampleRSS,950);
  const response = await page.goto(root);
  assert.equal(response.headers()["cache-control"],"no-store");
  assert(!response.headers()["content-security-policy"].includes("unsafe-inline"));
  await page.waitForSelector('#reader[data-level="3"]');
  console.log("Chromium",browser.version(),"visible",await page.evaluate(()=>document.visibilityState));
  assert.equal(await page.evaluate(()=>document.visibilityState),"visible");
  if (bench) await measure(page);
  else await checks(page,counts);
  assert.deepEqual(issues,[]);
  assert.deepEqual(outside,[]);
  assert.equal(await page.evaluate(()=>localStorage.length + sessionStorage.length + document.cookie.length),0);
  assert.deepEqual(await page.evaluate(()=>indexedDB.databases()),[]);
  assert.deepEqual(await page.evaluate(()=>caches.keys()),[]);
  console.log("external page requests",outside.length,"errors",issues.length);
} finally {
  clearInterval(timer);
  if (browser) await browser.close();
  console.log("sampled browser tree MiB",(peak/1024).toFixed(2));
  if (service.exitCode == null && service.signalCode == null) {
    const closed = once(service,"close");
    service.kill("SIGINT");
    await closed;
  }
  assert(!transcript.includes(key) && !transcript.includes("EXTERNAL_ATTEMPT"));
  assert(!transcript.includes("Traceback"));
}

async function measure(page) {
  await page.click('[data-preset="expert"]');
  await page.waitForSelector('#reader[data-level="5"]');
  for (const kind of ["A07","A11"]) {
    const samples = await page.evaluate(async ({total,kind}) => {
      const id = s => document.getElementById(s);
      const frame = () => new Promise(r => requestAnimationFrame(r));
      const until = async condition => {
        const start = performance.now();
        while (!condition()) {
          if (performance.now()-start > 8000) throw Error("UI stalled "+kind+" "+id("where").textContent+
            " "+id("level").textContent+" "+id("toast").textContent+" "+document.querySelector(".error")?.textContent);
          await frame();
        }
      };
      const lead = "结论：建议分批开放。前提：测试通过。证据：低峰样本符合要求。";
      const tail = "数据源来自本地模拟记录。";
      const remaining = 5000 - lead.match(/\p{Script=Han}/gu).length;
      const n = tail.match(/\p{Script=Han}/gu).length;
      const article = lead+tail.repeat(Math.floor(remaining/n))+"甲".repeat(remaining%n)+"。";
      if (article.match(/\p{Script=Han}/gu).length !== 5000) throw Error("wrong size");
      const out = [];
      const reader = id("reader");
      for(let i=0;i<total+20;i++) {
        if(kind==="A07") {
          if (reader.dataset.level!=="5" || id("items").childElementCount!==5) throw Error("precondition");
          const start = performance.now();
          id("spike").click();
          await until(()=>reader.dataset.level==="1" && id("items").childElementCount===1 &&
            id("level").textContent==="L1" && document.querySelector('[data-layer="4"]').disabled);
          await frame(); // A complete paint opportunity after the server-backed projection.
          out.push(performance.now()-start);
          id("restore").click();
          await until(()=>reader.dataset.level==="5" && id("items").childElementCount===5);
          await frame();
        } else {
          id("edit").click();
          await Promise.resolve();
          id("domain").value = "systems";
          id("topic").value = "benchmark";
          id("paste").value = article;
          id("confirm").checked = true;
          const start = performance.now();
          id("submit").click();
          await until(()=>!id("editor").open && reader.dataset.revision===String(i+1) &&
            id("items").innerText.includes("建议分批开放"));
          await frame();
          out.push(performance.now()-start);
          await until(()=>!id("submit").disabled);
        }
      }
      return out.slice(20);
    },{total,kind});
    samples.sort((a,b)=>a-b);
    const idx = f => Math.ceil(f*samples.length)-1;
    const ms = [.5,.95,.99,1].map(f => +samples[idx(f)].toFixed(2));
    console.log(kind, "n",samples.length,"p50 p95 p99 max (ms)",ms);
    assert(ms[1] <= (kind==="A07"?100:1000));
  }
}

async function checks(page,counts) {
  const click = s => page.locator(s).click();
  const wait = s => page.waitForSelector(s);
  const read = s => page.locator(s).innerText();
  const step = i => click('[data-layer="'+i+'"]');
  const level = i => wait('#reader[data-level="'+i+'"]');
  const preset = name => click('[data-preset="'+name+'"]');
  const curves = () => page.locator("#memory").innerHTML();
  const reset = () => click("#reset");
  const first = await curves();
  assert((await read(".brand")).includes("0.1.1"));
  assert.equal(await read("#ratingTitle"),"长期复述评分");
  assert.deepEqual(await page.locator("[data-rating] small").allTextContents(),
    ["要点还说不清","能复述核心条件","轻松复述，愿意试升"]);
  assert((await read("#collapse")).includes("60 秒，不评分"));
  const focusMode = async active => {
    // Trigger a normal refresh without moving keyboard focus to the control.
    await page.evaluate(() => document.getElementById("focus").click());
    await wait('#focus[aria-pressed="'+active+'"]');
  };
  assert(await page.locator("#memory path").count()>=4);
  assert.equal(await page.locator("#steps path").count(),2);
  assert.equal(await page.locator('meta[name="session"],meta[name="csrf"]').count(),0);
  for(let i=1;i<=5;i++) {
    await click('.levels [data-level="'+i+'"]');
    await level(i);
    await wait("#reset");
    assert.equal(await page.locator("#items article").count(),Math.min(i,3)+(i===5?2:0));
    assert.equal(await page.locator("[data-rating]:disabled").count(),3);
    assert.equal(await read("#level"),"L3");
  }
  await reset();
  await level(3);
  assert.equal(await curves(),first);
  assert.equal(counts["/v1/feedback"],undefined);
  for(let i=1;i<=4;i++) {
    await step(i);
    await wait('[data-layer="'+i+'"][aria-current="step"]');
    assert(!(await read("body")).includes("模拟草稿"));
    if (i===2) {
      const button = page.locator("#items button").last();
      await button.focus();
      const ref = await button.getAttribute("data-ref");
      assert(ref);
      await focusMode(true);
      assert.equal(await page.evaluate(() => document.activeElement.dataset.ref),ref);
      await focusMode(false);
      assert.equal(await page.evaluate(() => document.activeElement.dataset.ref),ref);
    }
    if (i===3) {
      await click("#more");
      await wait("#items .evidence:only-child");
      const second = await read("#items");
      await focusMode(true);
      assert.equal(await read("#items"),second);
      await focusMode(false);
      assert.equal(await read("#items"),second);
    }
  }
  await click("#reveal");
  assert((await read("#notice")).includes("30 秒"));
  await page.keyboard.press("Escape");
  assert(!counts["/v1/reveal-grants"] && !counts["/v1/slices"]);
  await click("#reveal");
  await click("#agree");
  await wait("#slice");
  assert((await read("#slice")).includes("模拟草稿"));
  assert((await read("#risk")).includes("草稿"));
  await focusMode(true);
  await focusMode(false);
  assert((await read("#risk")).includes("草稿"));
  assert.equal(counts["/v1/slices"],1);
  for(let i=3;i>=0;i--) {
    await click("#back");
    await wait('[data-layer="'+i+'"][aria-current="step"]');
    assert.equal(await page.locator("#slice").textContent(),"");
  }
  await click("#engine");
  await page.fill("#endpoint","https://engine.test/v1");
  await page.fill("#model","fixture");
  await page.fill("#key",key);
  await click("#setup");
  await wait("#prepare:enabled");
  assert.equal(await page.inputValue("#key"),"");
  await click("#prepare");
  await wait("#approval");
  assert(!(await read("#body")).includes("模拟草稿"));
  assert(!(await page.content()).includes(key));
  assert((await read("#address")).includes("engine.test"));
  await click("#approval .actions [data-close]");
  await click("#engine");
  await click("#offline");
  await wait('#mode:text("离线引擎")');
  assert(!counts["/v1/remote/approve"]);
  await click("#local");
  await wait('#local[aria-pressed="true"]');
  await wait("#items p:text('导入')");
  assert(!await page.isVisible("#presets"));
  await click("#edit");
  await page.fill("#topic","json");
  const body = JSON.stringify({reasoning_trace:"SECRET_DRAFT",final:"结论：保持离线。前提：确认无外发。证据：检查通过。",complete:true});
  await page.fill("#paste",body);
  await page.check("#confirm");
  await click("#submit");
  await wait('#items p:text("保持离线")');
  assert.equal(await page.inputValue("#paste"),"");
  assert(!(await page.content()).includes("SECRET_DRAFT"));
  await click('[data-rating="COMFORTABLE"]');
  await wait('#today:text("日内同一时间步")');
  assert.equal(counts["/v1/feedback"],1);
  await step(3);
  await wait("#items .evidence");
  await click("#edit");
  await page.fill("#paste",JSON.stringify({reasoning_trace:"SECRET_DRAFT",
    final:"结论：保持离线。前提：确认无外发。证据：兼容更新后已复核，"+"测试记录".repeat(75)+"。",complete:true}));
  await page.check("#confirm");
  await click("#submit");
  await wait('#items .evidence p:text("兼容更新后已复核")');
  assert.equal(await page.getAttribute('[data-layer="3"]',"aria-current"),"step");
  assert(!(await page.content()).includes("SECRET_DRAFT"));
  await page.setViewportSize({width:390,height:844});
  const scrolled = await page.locator("#reader").evaluate(node => {
    node.focus();
    node.scrollTop = 48;
    return node.scrollTop;
  });
  assert(scrolled > 0);
  await focusMode(true);
  assert.equal(await page.locator("#reader").evaluate(node => node.scrollTop),scrolled);
  await focusMode(false);
  assert.equal(await page.evaluate(() => document.activeElement.id),"reader");
  await page.setViewportSize({width:1350,height:850});
  await click("#demo");
  await wait('#demo[aria-pressed="true"]');
  await wait('#items p:text("5%")');
  await level(3);
  assert.equal(await curves(),first);
  await preset("oscillation");
  await wait('#items p:text("离线索引")');
  assert(!(await read("#items")).includes("未定方案"));
  await preset("dispute");
  await wait('#items p:text("存在分歧")');
  assert((await read("#risk")).includes("分歧"));
  await click("#branch");
  await wait('[data-layer="1"][aria-current="step"]');
  assert.equal(await page.locator("[data-rating]:disabled").count(),3);
  const branch = await read("#source");
  await focusMode(true);
  assert.equal(await read("#source"),branch);
  assert.equal(await page.getAttribute('[data-layer="1"]',"aria-current"),"step");
  await focusMode(false);
  await preset("pointer");
  await wait("#metrics");
  const data = await read("#metrics");
  for (const expected of ["1 TiB","64.00 MiB","2.00 MiB","16,383","16,384","4","480"]) assert(data.includes(expected));
  console.log("pointer",data.replaceAll("\n"," "));
  await preset("expert");
  await level(5);
  await click("#focus");
  await wait('#focus[aria-pressed="true"]');
  await step(4);
  await click("#reveal");
  await click("#agree");
  await wait("#slice");
  await click("#spike");
  await level(1);
  assert.equal(await page.locator("#slice").textContent(),"");
  await click('.levels [data-level="5"]');
  await wait('#previewInfo:text("保护上限 L1")');
  assert.equal(await page.locator("#items article").count(),1);
  assert.equal(await page.locator("[data-layer]:disabled").count(),5);
  await reset();
  await click("#restore");
  await wait('#focus[aria-pressed="false"]');
  await click("#disconnect");
  await wait('#connection:text("断流")');
  await wait('#disconnect:disabled');
  await click("#restore");
  await wait("#load:enabled");
  const slider = await page.locator("#load").boundingBox();
  await page.mouse.move(slider.x+slider.width/4,slider.y+slider.height/2);
  await page.mouse.down();
  await page.mouse.move(slider.x+slider.width*.70,slider.y+slider.height/2,{steps:32});
  await page.mouse.move(slider.x+slider.width*.22,slider.y+slider.height/2,{steps:32});
  await page.mouse.up();
  await wait("#reason");
  await click("#reason");
  await wait("#explain meter");
  assert.equal(await page.locator("#explain meter").count(),5);
  await click("#collapse");
  await wait('#reason:text("主动收拢")');
  assert.equal(counts["/v1/feedback"],1);
  await click('[data-days="1"]');
  await wait('[data-layer="4"]:text("失效")');
  await click("#local");
  await wait('#items p:text("保持离线")');
  await step(4);
  await click("#reveal");
  await click("#agree");
  await wait("#slice");
  await click("#purge");
  await click("#agree");
  await wait('[data-layer="4"]:text("失效")');
  assert.equal(await page.locator("#slice").textContent(),"");
  assert.equal(counts["/v1/slices"],3);
  assert.equal(counts["/v1/reveal-grants"],3);
  // Corrected decisions replace the withdrawn text even on an open detail page.
  const replaceAnswer = async text => {
    await click("#edit");
    await page.fill("#paste", text);
    await page.check("#confirm");
    await click("#submit");
    await page.waitForSelector("#editor", {state:"hidden"});
  };
  await replaceAnswer("结论：批准全部上线。更正：暂缓上线。前提：须先通过回滚演练。");
  await wait('#advisory:text("旧结论已失效")');
  assert((await read("#items")).includes("暂缓上线"));
  assert((await read("#items")).includes("回滚演练"));
  await step(1);
  await wait('[data-layer="1"][aria-current="step"]');
  assert(!(await read("#items")).includes("批准全部上线"));
  await replaceAnswer("结论：暂缓上线。撤回上述决定。");
  await wait('#items p:text("已撤回")');
  await wait('[data-layer="0"][aria-current="step"]');
  assert.equal(await page.locator("[data-rating]:disabled").count(),3);
  assert(!(await read("#items")).includes("暂缓上线"));
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=> document.documentElement.scrollWidth<=innerWidth));
  assert(!page.url().includes("?") && !page.url().includes(key));
  console.log("A09 grants/slices",counts["/v1/slices"],"previews",counts["/v1/lab/preview"],
    "load writes",counts["/v1/load"],"feedback",counts["/v1/feedback"]);
}
