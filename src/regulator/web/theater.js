// The client owns playback time, never a policy, a claim, or a source of script data.
const $ = id => document.getElementById(id);
const write = (id, value) => {
  const node = $(id), next = String(value);
  if (node.textContent !== next) node.textContent = next;
};
const motion = matchMedia("(prefers-reduced-motion: reduce)");
const time = seconds => "0:" + String(Math.floor(seconds)).padStart(2, "0");
const notes = [
  "留意左侧反复推翻的草稿。右侧哪句话一直没变？",
  "渡轮订单库要切换了。动手之前，哪一步绝不能漏？",
  "两位 Agent 都同意切换。它们给出的执行窗口重合吗？",
  "观察尖峰时的档位。负荷回落后，虚拟时钟会加速演示逐级恢复。"
];

export function installTheater({api, bind, element, roles, risks, states, reasons, pct,
  enter, restore, fail}) {
  let play;

  function closeEvidence() {
    $("outItems").hidden = false;
    $("outEvidence").hidden = true;
    $("outEvidence").replaceChildren();
    $("showEvidence").setAttribute("aria-expanded", "false");
    write("showEvidence", "查看依据");
  }

  function controls(r) {
    const loading = !r.frame;
    const locked = r.frame?.view.policy.locked;
    const pending = r.command || loading || r.failed;
    $("playPause").disabled = Boolean(pending);
    $("theaterSpike").disabled = Boolean(pending);
    $("showEvidence").disabled = Boolean(pending || !r.frame?.has_evidence);
    $("fastRecover").hidden = !(locked || r.frame?.view.policy.reasons.includes("slow_recovery"));
    $("fastRecover").disabled = Boolean(pending);
    write("playPause", r.ended ? "重新开始" : r.paused ? "继续" : "暂停");
    write("playState", r.failed ? "播放已停止，请重播" : loading ? "正在准备演示…" :
      r.ended ? "播放完毕" : r.paused ? "已暂停" : "播放中");
  }

  function articles(container, items) {
    const nodes = items.map(item => {
      const node = element("article", "", item.role);
      node.append(element("b", roles[item.relation] || roles[item.role] || "依据"),
        element("p", item.text));
      return node;
    });
    container.replaceChildren(...nodes);
    container.scrollTop = 0;
  }

  function traces(r, frame) {
    if (frame.raw) {
      // Sign = the draft's own direction. Amplitude = the input length, on a log scale.
      const sign = frame.raw.includes("<think>推进｜") ? 1 : -1;
      const pulse = sign * Math.log1p(frame.raw.length);
      r.points.push([14 - pulse * 1.75, 26 - frame.stats.units * 4.8]);
      if (r.points.length > 22) r.points.shift();
    } else {
      r.points.at(-1)[1] = 26 - frame.stats.units * 4.8;
    }
    for (const [i,id] of ["stormTrace","unitTrace"].entries()) {
      const path = r.points.map((pair,n) => (n ? "L" : "M") +
        (128 - (r.points.length - 1 - n) * 6) + " " + pair[i].toFixed(2));
      $(id).setAttribute("d",path.join(" ")+"h1");
    }
  }

  function projection(r, frame) {
    const {view, stats, recovery} = frame;
    const p = view.policy, mark = view.items[0].mark;
    $("theater").dataset.tick = frame.tick;
    $("theater").dataset.locked = String(p.locked);
    for (const act of document.querySelectorAll("#theater [data-act]")) {
      if (Number(act.dataset.act) === frame.act) act.setAttribute("aria-current","step");
      else act.removeAttribute("aria-current");
    }
    write("actTitle", "第 " + frame.act + " / 4 幕");
    write("actNote", notes[frame.act - 1]);
    write("inCount1", stats.chars.toLocaleString("zh-CN"));
    write("inCount2", stats.flips);
    write("inCount3", stats.branches);
    write("inCount4", (100 * stats.noise_chars / stats.chars).toFixed(1) + "%");
    output(view, mark, stats);
    const signature = JSON.stringify(view.items);
    // A folded draft changes the revision without disturbing the reader.
    if (r.signature !== signature) {
      articles($("outItems"), view.items);
      $("outItems").parentNode.scrollTop = 0;
      r.signature = signature;
    }
    policyStrip(p, recovery);
    $("playProgress").max = frame.ticks;
    progress(r.ended ? frame.ticks : frame.tick);
    write("duration", time(frame.ticks/2));
  }

  function progress(tick) {
    $("playProgress").value = tick;
    write("elapsed", time(tick/2));
  }

  function output(view, mark, stats) {
    write("outUnits", stats.units);
    write("outLeaks", stats.leaked + " 字");
    write("outConditions", stats.condition === null ? "待出现" :
      !stats.condition ? "未保留" : stats.condition_visible ? "已保留" : "已绑定");
    $("outConditions").title = stats.condition && !stats.condition_visible ?
      "可在对应来源核对必要前提，当前优先展示冲突或保护提示" : "按成稿原文区间核对";
    write("outConflicts", stats.conflicts);
    write("outSource", "来源 " + mark.source_ids.join(" / "));
    write("outConfidence", "置信 " + pct(mark.confidence));
    write("outRisk", risks[mark.risk] + (states[mark.status] ? " · " + states[mark.status] : ""));
    $("outRisk").className = $("outAdvisory").className = mark.risk;
    write("outVersion", "v" + view.revision);
    write("outAdvisory", view.advisory === view.items[0]?.text ? "" : view.advisory);
  }

  function policyStrip(p, recovery) {
    write("outRaw", p.raw.toFixed(2));
    write("outLevel", "L" + p.level);
    write("outCeiling", "L" + p.ceiling);
    write("outLock", p.locked ? "已锁存" : recovery.peak_ms != null ? "已解锁" : "未锁存");
    $("outLock").className = p.locked ? "red" : "";
    write("outReason", p.reasons.map(key => reasons[key]).filter(Boolean).slice(0,p.locked ? 1 : 2).join(" · ")
      || "负荷平稳 · 当前预算 " + p.chunk_cap + " 个单元");
    const info = [];
    if (recovery.scale > 1) info.push("虚拟恢复 ×" + recovery.scale);
    if (recovery.unlock_in != null) info.push(recovery.unlock_in + " 秒后解锁");
    else if (p.locked && recovery.peak_ms != null) info.push("服务端锁存 " + recovery.peak_ms.toFixed(3) + " ms");
    else if (recovery.rise_in != null) info.push("稳定 " + recovery.rise_in + " 秒后再升档");
    if (recovery.levels.length > 1) info.push(recovery.levels.map(n => "L" + n).join(" → "));
    write("outRecovery", info.join(" · "));
  }

  // Reveal only text received from this frame. The largest possible log is one playbill.
  function append(r, frame, interval) {
    const log = $("streamLog");
    const entry = element("article","");
    const line = element("p","");
    entry.append(element("b", time(frame.tick/2) + "  /  " + frame.source +
      "  ·  " + String(frame.tick + 1).padStart(2,"0")), line);
    log.append(entry);
    const segments = frame.raw.split(/(<think>[\s\S]*?<\/think>)/).filter(Boolean).map(part => {
      const span = element("span", "", part.startsWith("<think>") ? "draft" : "published");
      line.append(span);
      return [span,part];
    });
    const begin = performance.now();
    function paint(done) {
      const fraction = done || motion.matches ? 1 : Math.min(1,(performance.now()-begin)/(interval*.88));
      let end = Math.ceil(frame.raw.length * fraction);
      for (const [span,part] of segments) {
        if (end > 0 && span.textContent.length < part.length) span.textContent = part.slice(0,end);
        end -= part.length;
      }
      log.scrollTop = log.scrollHeight;
      if (fraction < 1) r.raf = requestAnimationFrame(() => paint(false));
      else r.finish = null;
    }
    r.finish = () => { cancelAnimationFrame(r.raf); paint(true); };
    paint(r.paused);
  }

  function halt(r) {
    clearTimeout(r.timer);
    r.finish?.();
  }

  function schedule(r) {
    clearTimeout(r.timer);
    if (play !== r || r.paused || r.ended || r.command || r.failed || r.fetching || !r.frame) return;
    r.timer = setTimeout(() => {
      r.finish?.();
      if (r.frame.tick + 1 === r.frame.ticks) {
        r.ended = true;
        progress(r.frame.ticks);
        controls(r);
      } else {
        request(r, "step", {tick:r.frame.tick + 1});
      }
    }, Math.max(0,r.due - performance.now()));
  }

  function failure(r, error) {
    if (play !== r) return;
    halt(r);
    r.failed = true;
    closeEvidence();
    controls(r);
    fail(error);
  }

  function request(r, action, extra = {}) {
    const response = api("lab/theater", {action,run:r.id,...extra}, {signal:r.abort.signal});
    r.fetching = response;
    return response.then(frame => {
      if (r !== play) return;
      r.fetching = null;
      if (action === "evidence") {
        output(frame, frame.mark, frame.stats);
        $("outItems").hidden = true;
        articles($("outEvidence"), frame.items);
        $("outEvidence").parentNode.scrollTop = 0;
        $("outEvidence").hidden = false;
        $("showEvidence").setAttribute("aria-expanded", "true");
        write("showEvidence","收起依据");
        $("outEvidence").focus({preventScroll:true});
        return;
      }
      if (frame.run !== r.id) throw new Error("theater_expired");
      r.frame = frame;
      traces(r,frame);
      closeEvidence();
      projection(r, frame);
      controls(r);
      const now = performance.now(), interval = 500 / Number($("speed").value);
      // Compensate for local request latency without skipping a single ingest.
      r.due = action === "step" ? Math.max(now + interval/3, r.due + interval) : now + interval;
      if (frame.raw) append(r, frame, r.due - now);
      schedule(r);
    }).catch(error => failure(r, error));
  }

  function backToProjection() {
    if (document.activeElement === $("outEvidence")) $("showEvidence").focus({preventScroll:true});
    closeEvidence();
    $("outItems").parentNode.scrollTop = 0;
    if (play?.frame) projection(play, play.frame);
  }

  function pause(r) {
    r.paused = true;
    halt(r);
    controls(r);
  }

  async function command(action) {
    const r = play;
    if (!r || !r.frame || r.command || r.failed) return;
    r.command = true;
    if (action === "evidence") pause(r);
    else {
      halt(r);
      closeEvidence();
      controls(r);
    }
    try {
      // Let an accepted import finish first so a manual spike cannot be overwritten.
      if (r.fetching) await r.fetching;
      if (play === r && !r.failed) await request(r,action);
    } catch (error) {
      failure(r,error);
    } finally {
      if (play === r) {
        r.command = false;
        controls(r);
        schedule(r);
      }
    }
  }

  function stop(r, keepalive = false) {
    halt(r);
    r.abort.abort();
    return api("lab/theater", {action:"stop", run:r.id}, {keepalive})
      .catch(error => { if (!keepalive && error.message !== "theater_expired") fail(error); });
  }

  function clear() {
    closeEvidence();
    $("streamLog").replaceChildren();
    $("outItems").replaceChildren();
    for (const id of ["actTitle","actNote","outAdvisory","outConfidence","outVersion","outRisk",
      "outRecovery","outReason","outLock","outSource","elapsed","duration"]) write(id,"");
    for (const id of ["inCount1","inCount2","inCount3","inCount4","outLeaks","outUnits",
      "outConditions","outConflicts","outRaw","outLevel","outCeiling"]) write(id,"—");
    $("playProgress").value = 0;
    for (const id of ["stormTrace","unitTrace"]) $(id).removeAttribute("d");
    delete $("theater").dataset.tick;
    delete $("theater").dataset.locked;
    document.querySelector("#theater [aria-current=step]")?.removeAttribute("aria-current");
  }

  async function start() {
    const old = play;
    if (!old && !enter()) return;
    const r = play = {id:crypto.randomUUID(),abort:new AbortController(),points:[]};
    if (old) halt(old);
    $("labMain").hidden = true;
    $("theater").hidden = false;
    $("engine").disabled = true;
    write("mode","剧场 · 本机模拟");
    clear();
    controls(r);
    if (!old) $("theater").focus();
    if (old) await stop(old);
    if (play === r) await request(r,"start");
  }

  async function exit({switching = false, keepalive = false} = {}) {
    const old = play;
    if (!old) return;
    play = null;
    const stopped = stop(old,keepalive);
    clear();
    $("theater").hidden = true;
    $("labMain").hidden = false;
    $("engine").disabled = false;
    if (!switching && !keepalive) {
      $("openTheater").focus();
      await restore();
    }
    await stopped;
  }

  bind("openTheater", start);
  bind("exitTheater", () => exit());
  bind("replayTheater", start);
  bind("playPause", () => {
    const r = play;
    if (!r || !r.frame) return;
    if (r.ended) return start();
    if (!r.paused) return pause(r);
    r.paused = false;
    backToProjection();
    r.due = performance.now();
    controls(r);
    schedule(r);
  });
  bind("speed", () => {
    if (!play) return;
    play.due = performance.now() + 500 / Number($("speed").value);
    schedule(play);
  }, "change");
  bind("theaterSpike", () => command("spike"));
  bind("fastRecover", () => command("recover"));
  bind("showEvidence", () => $("outEvidence").hidden ? command("evidence") : backToProjection());
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && play && !play.ended) pause(play);
  });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && play) {
      if (!$("outEvidence").hidden) backToProjection();
      else exit().catch(fail);
    }
  });
  return {get active() {return Boolean(play);}, exit};
}
