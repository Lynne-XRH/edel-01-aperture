// Run with the same local Playwright/Chromium environment as tests/browser.mjs.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {once} from "node:events";
import {createInterface} from "node:readline";
const {chromium} = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const service = spawn(process.env.PYTHON || "python", ["tests/serve_lab.py"],
  {stdio:["ignore","pipe","pipe"]});
let browser, log = "";
const failures = [], frames = [];
service.stderr.on("data",data => {log += data;});
const lines = createInterface({input:service.stdout});
try {
  const root = await new Promise((resolve,reject) => {
    service.on("exit",() => reject(Error("Fixture stopped")));
    lines.on("line",line => {
      log += line;
      if (line.startsWith("Cognitive Regulator")) resolve(line.split(" ").at(-1));
    });
  });
  browser = await chromium.launch({executablePath:process.env.CHROMIUM_BIN || undefined,
    headless:true,args:["--disable-background-networking","--no-proxy-server"]});
  const page = await browser.newPage({viewport:{width:1350,height:850}});
  page.setDefaultTimeout(12000);
  page.on("pageerror",e => failures.push(e.message));
  page.on("console",msg => {if (msg.type()==="error") failures.push(msg.text());});
  page.on("request",r => {
    if (!r.url().startsWith(root) || r.url().includes("?")) failures.push(r.url());
    if (r.url().endsWith("/lab/theater")) {
      const data = r.postDataJSON();
      if (data.action==="start" || data.action==="step") frames.push(data.tick ?? 0);
    }
  });
  page.on("response",r => {if (r.status()>=400) failures.push(r.status()+" "+r.url());});
  const click = id => page.click("#"+id);
  const read = id => page.innerText("#"+id);
  const wait = s => page.waitForSelector(s);
  const at = tick => page.waitForFunction(n => +document.getElementById("theater").dataset.tick >= n,tick);
  const shot = async name => {
    if (process.env.THEATER_SHOTS) await page.screenshot({path:process.env.THEATER_SHOTS+"/"+name+".png",fullPage:true});
  };
  await page.goto(root);
  await wait("#openTheater:enabled");
  assert(!await page.isVisible("#theater"));
  const initial = await read("items");
  await shot("entry");
  await click("openTheater");
  await at(0);
  assert(!await page.isVisible("#labMain"));
  assert.equal(await read("outLeaks"),"0 字");
  const speed = process.env.THEATER_SPEED || "2";
  await page.selectOption("#speed", speed);
  const started = performance.now();
  await at(8);
  await shot("storm");
  assert((await read("streamLog")).includes("<think>"));
  assert(!(await read("outItems")).includes("<think>"));
  await at(13);
  assert((await read("outItems")).includes("切换前必须先锁定写入接口"));
  await shot("condition");
  await at(28);
  assert((await read("outItems")).includes("互斥"));
  assert((await read("outItems")).includes("工作日") && (await read("outItems")).includes("周末"));
  assert.equal(await read("outCeiling"),"L2");
  assert.equal(await read("outConflicts"),"1");
  assert((await page.getAttribute("#outRisk","class")).includes("red"));
  await shot("conflict");
  await wait('#theater[data-locked="true"]');
  assert.equal(await read("outLevel"),"L1");
  assert.equal(await page.locator("#outItems article").count(),1);
  assert(await page.isDisabled("#showEvidence"));
  await shot("spike");
  await at(55);
  await wait('#playState:text("播放完毕")');
  console.log("Full "+speed+"x playback seconds",((performance.now()-started)/1000).toFixed(2));
  assert.deepEqual(frames,Array.from({length:56},(_,i)=>i));
  assert.equal(await read("outLevel"),"L5");
  assert.equal(await read("elapsed"),"0:28");
  assert.equal(await read("outLeaks"),"0 字");
  assert.equal(await read("outConflicts"),"1");
  assert.equal(await page.locator("#streamLog article").count(),56);
  await shot("final");
  await click("exitTheater");
  await wait('#reader[data-level="3"]');
  assert.equal(await read("items"),initial);
  await page.click('[data-layer="3"]');
  await wait('[data-layer="3"][aria-current="step"]');
  const originalEvidence = await read("items");
  await click("openTheater");
  await at(0);
  await page.keyboard.press("Escape");
  await wait('#reader[data-level="3"]');
  assert.equal(await read("items"),originalEvidence);
  assert.equal(await read("where"),"LOD 3");
  await page.click('[data-layer="4"]');
  await wait("#raw");
  await click("openTheater");
  await at(0);
  await click("exitTheater");
  await wait('#reader[data-level="3"]');
  assert(!await page.isVisible("#raw"));
  assert.equal(await read("items"),initial);
  await page.emulateMedia({reducedMotion:"reduce"});
  await click("openTheater");
  await at(12);
  await click("showEvidence");
  await wait("#outEvidence article");
  assert((await read("outEvidence")).includes("十二号座位"));
  assert((await read("outEvidence")).includes("锁定写入"));
  assert(!await page.isVisible("#outItems"));
  assert.equal(Number(await read("outUnits")),await page.locator("#outEvidence article").count());
  assert.equal(await read("playState"),"已暂停");
  const frozen = frames.length;
  await page.waitForTimeout(650);
  assert.equal(frames.length,frozen);
  await shot("evidence");
  await click("theaterSpike");
  await wait('#theater[data-locked="true"]');
  assert(!await page.isVisible("#outEvidence"));
  assert.equal(await read("outRaw"),"0.92");
  assert.equal(await read("outLevel"),"L1");
  await click("fastRecover");
  await wait('#theater[data-locked="false"]');
  assert.equal(await read("outRaw"),"0.25");
  await page.setViewportSize({width:390,height:844});
  await shot("phone");
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  await click("playPause");
  await at(15);
  await click("replayTheater");
  await wait('#theater[data-tick="0"]');
  await click("playPause");
  await wait('#playState:text("已暂停")');
  assert((await page.locator("#streamLog article").count())<=3);
  await click("local");
  await wait('#local[aria-pressed="true"]');
  assert(await page.isDisabled("#openTheater"));
  assert(!await page.isVisible("#theater"));
  assert.equal(await page.textContent("#streamLog"),"");
  await click("demo");
  await wait("#openTheater:enabled");
  assert.equal(await read("items"),initial);
  assert.equal(await page.evaluate(()=>location.search+location.hash),"");
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert.deepEqual(failures,[]);
  console.log("All four acts, evidence, pause, manual spike, recovery, replay and isolation passed.");
} catch (error) {
  console.error(failures, log);
  throw error;
} finally {
  if (browser) await browser.close();
  if (service.exitCode == null && service.signalCode == null) {
    const closed = once(service,"close");
    service.kill("SIGINT");
    await closed;
  }
  assert(!log.includes("EXTERNAL_ATTEMPT") && !log.includes("Traceback"));
}
