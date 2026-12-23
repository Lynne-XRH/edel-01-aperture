// The bootstrap secrets live only in this module. All content, including model data,
// is rendered as text. Navigation never encodes a bearer or a selected artifact.
import {installTheater} from "./theater.js";

const $ = id => document.getElementById(id);
const all = selector => [...document.querySelectorAll(selector)];
function take(name) {
  const tag = document.querySelector('meta[name="' + name + '"]');
  tag.remove();
  return tag.content;
}
const token = take("session"), csrf = take("csrf");
let profile = take("profile");
const text = (id, value) => { $(id).textContent = value; };
const toggle = (id, active) => $(id).setAttribute("aria-pressed", active);
const fixed = n => n == null ? "—" : Number(n).toFixed(2);
const pct = n => n == null ? "未知" : Math.round(n * 100) + "%";
function element(tag, content, cls = "") {
  const node = document.createElement(tag);
  node.textContent = content;
  node.className = cls;
  return node;
}
const messages = {
  theater_expired:"本轮演示已结束，请重播", theater_sequence:"演示顺序已变，请重播",
  theater_boundary:"演示材料核验失败，已停止播放", demo_only:"请先切换到演示档案",
  invalid_contract:"请检查输入格式及字段长度", invalid_json:"JSON 格式无效，未发布",
  duplicate_review:"同一结论十分钟内只记录一次", stale_card:"评分已更新，请重新阅读",
  collapsed:"当前处于保护期，请先恢复并等待负荷稳定", policy_changed:"档位已变，请重试",
  disconnected:"负荷已断流，请点击恢复", invalid_grant:"授权已失效，请重新申请",
  profile_changed:"另一窗口已切换档案，请刷新页面", invalid_endpoint:"请填写不含凭据、查询和片段的 HTTPS 地址",
  invalid_credential:"密钥格式不正确", approval_required:"授权无效或已使用，请重新预览",
  confirmed_view_required:"需有一份完整、已确认且无争议的可见成稿",
  missing_conditions:"关键条件不完整，已暂停远端预览。请先核对前提和适用范围。",
  stale_preview:"内容或保护状态已变，请重新预览", expired:"闲置已达 15 分钟，凭据已清除",
  invalid_response:"响应结构不合规", unsupported_claim:"引文无法逐字核对", unsupported_term:"术语无法核对",
  unsupported_reference:"引用无效", unsupported_edge:"依赖关系无效", response_limit:"响应超过 64 KiB",
  remote_status:"服务状态或编码不受支持", transport_error:"HTTPS 连接失败", timeout:"超过请求时限",
  stale:"响应已过期", offline:"离线引擎", ready:"已配置，尚未外发", sending:"已授权，正在等待远端",
  verified:"候选已通过本地复核", remote_busy:"已有请求正在处理", unavailable:"原文已过期或清除",
  invalid_cursor:"翻页凭据已过期，请从本层重新打开", invalid_location:"请填写有效的领域和主题",
  no_selection:"请先选择主题", invalid_exposure:"此页面已失效，请重新阅读", busy:"正在生成，请稍候"
};
let toastTimer, sliceTimer;
function toast(message) {
  const open = document.querySelector("dialog[open]");
  if (open) {
    open.querySelector(".error")?.remove();
    open.append(element("p", message, "error"));
    return;
  }
  text("toast", message);
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3400);
}
function fail(err) {
  if (err.message === "profile_changed") {
    revoke();
    text("status", messages.profile_changed);
    $("status").hidden = false;
  }
  toast(messages[err.message] || "操作未完成，请检查本机连接或输入格式。");
}
function bind(node, action, event = "click") {
  if (typeof node === "string") node = $(node);
  node.addEventListener(event, async e => {
    try { await action(e); }
    catch (err) { fail(err); }
  });
}
async function api(path, body, extra = {}) {
  const method = extra.method || (body === undefined ? "GET" : "POST");
  const headers = {"X-Session-Token":token, "X-Lab-Profile":profile, ...extra.headers};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = csrf;
    headers["Content-Type"] ||= "application/json";
  }
  const response = await fetch("/v1/" + path, {
    method, headers, body: typeof body === "string" ? body : JSON.stringify(body),
    mode:"same-origin", cache:"no-store", credentials:"omit", redirect:"error",
    keepalive: Boolean(extra.keepalive), signal:extra.signal
  });
  if (!response.ok) throw new Error((await response.json()).error);
  return extra.raw ? response : response.json();
}

let lab, live, view, layer = 0, page, preview = 0, epoch = 0, start = 0, ticket, approveAction;
let loading = false, changing = 0, selected = 0, lastCurveKey = "", feedbackFor = "";
const roles = {conclusion:"核心结论", premise:"决定性前提", uncertainty:"最大不确定点",
  evidence:"关键依据", status:"阅读提示", supports:"支持依据", limits:"适用条件", counterexample:"反例"};
const risks = {green:"✓ 展示检查通过", amber:"△ 待核验", red:"⚠ 风险"};
const states = {draft:"未收敛草稿", disputed:"分歧", withdrawn:"已撤回", provisional:"待确认"};
const names = ["","保护降压","精简阅读","稳态阅读","结构展开","高流直通"];
const reasons = {
  assumed:"未接入负荷源，最高 L3", stale:"断流超过 2 秒，暂停升档", no_result:"没有可发布结论",
  spike:"尖峰保护，低于 0.65 持续 5 秒后解锁", manual_hold:"主动收拢 60 秒",
  high_load:"负荷偏高，最高 L2", high_entropy:"内容复杂，最高 L2",
  dispute_or_risk:"存在分歧或风险，最高 L2", provisional:"成稿或范围待核验，最高 L3",
  pressure:"综合压力降档", slow_recovery:"稳定恢复中，每 10 秒最多升一级"
};
function source() { return live?.sources?.[0]; }
function argument(n, s = source()) {
  return {artifact_id:s.artifact_id, expected_revision:s.revision, node_id:n};
}
function mark(m) {
  text("source", "来源  " + (m?.source_ids.join(" / ") || "—"));
  $("source").title = m ? "来源标识 · "+m.source_ids.join(" / ") : "";
  text("confidence", "置信度  " + (m ? pct(m.confidence) : "—"));
  $("risk").className = m?.risk || "";
  text("risk", m ? risks[m.risk] + (states[m.status] ? " · " + states[m.status] : "") : "未导入");
}
function blankSlice() {
  clearTimeout(sliceTimer);
  text("slice", "");
  $("slice").hidden = true;
}
function hideReading() {
  ++epoch;
  blankSlice();
  $("consent").close();
  $("approval").close();
  $("raw").hidden = $("ack").hidden = $("branch").hidden = true;
  $("advisory").hidden = true;
  text("advisory","");
  $("items").replaceChildren();
  $("metrics").hidden = true;
  $("reader").removeAttribute("data-level");
  for (const button of all("[data-rating],[data-layer],.levels button")) button.disabled = true;
  mark(null);
}
function revoke() {
  hideReading();
  live = view = page = null;
  preview = layer = selected = 0;
}
function renderStats(m) {
  const box = $("metrics");
  box.hidden = !m || layer !== 0 || lab.policy.locked;
  box.replaceChildren();
  if (box.hidden) return;
  const mib = n => (n / 1048576).toFixed(2) + " MiB";
  for (const [label, value] of [
    ["逻辑总量",m.logical / 2 ** 40 + " TiB"],["CAS 对象 · 单份",mib(m.physical)],
    ["局部校验读取",mib(m.read)],["折叠次数",m.folded.toLocaleString("en-US")]
  ]) {
    const cell = element("span",label);
    cell.append(element("strong",value));
    box.append(cell);
  }
  box.append(element("small","实际分配 " + mib(m.allocated) + "（含 " + m.index + " B 索引） · " +
    m.references.toLocaleString("en-US") + " 次引用 · " + m.slice/1024 + " KiB 跨块切片 · 证明 " +
    m.proof + " B"),element("small","SHA-256  " + m.sha256));
}
function showRaw() {
  blankSlice();
  const end = Math.min(start + 4096, page.size_bytes);
  text("warning", page.warning + "。每片单独授权，返回或收拢后清空。");
  text("range", start + "–" + end + " / " + page.size_bytes + " B");
  $("prevRaw").disabled = !start;
  $("nextRaw").disabled = end >= page.size_bytes;
  $("reveal").disabled = end === start;
  mark(page.mark);
}
function render(keepPosition = false) {
  const list = $("items");
  const scroll = keepPosition ? $("reader").scrollTop : 0;
  const active = document.activeElement;
  const ref = keepPosition && list.contains(active) ? active.dataset.ref : null;
  const keepRaw = keepPosition && layer === 4;
  list.replaceChildren();
  if (!keepRaw) blankSlice();
  const entries = page?.items || view?.items || [];
  const policy = view?.policy || lab.policy;
  const s = source();
  const disabled = !s || !!preview || policy.locked;
  text("version", view ? "v" + view.revision : "—");
  text("where", preview ? "预览 L" + preview + " · 显示 L" + policy.level :
    (page || layer ? "LOD " + layer : "自动 · LOD " + policy.lod));
  $("back").hidden = !layer && !preview;
  $("branch").hidden = disabled || view.branch_count < 2;
  $("ack").hidden = !view?.warnings || !!preview || policy.locked;
  $("ack").title = "确认已读本版本的风险提醒，不改变风险标记";
  const watermark = page?.mark || entries[0]?.mark;
  if (!keepRaw || $("slice").hidden) mark(watermark);
  const advisory = page?.advisory || view?.advisory;
  $("advisory").hidden = !advisory || entries[0]?.text === advisory;
  $("advisory").className = watermark?.risk === "red" ? "red" : "amber";
  if ($("advisory").textContent !== (advisory || "")) text("advisory",advisory || "");
  for (const btn of all("[data-layer]")) {
    const i = Number(btn.dataset.layer);
    btn.disabled = disabled || (i > 0 && !s?.nodes[i]);
    if (i === 4) {
      btn.title = s?.nodes[4] ? "原文需逐片授权" : "原文未保留、已过期或已清除";
      btn.textContent = s && !s.nodes[4] ? "原文已失效" : "原文";
    }
    btn.setAttribute("aria-current", i === layer ? "step" : "false");
  }
  if (!entries.length && layer !== 4) {
    list.append(element("p",view ? "本层暂无可读内容。" : "导入一段 AI 输出，开始本地阅读。"));
  }
  const indexed = new Map(entries.map((v,i) => [v.node_id, i+1]));
  for (const [index,item] of entries.entries()) {
    const article = element("article","",item.role);
    const title = (layer === 2 ? "节点 " + (index+1) + " · " : "") +
      (roles[item.relation] || roles[item.role] || "依据");
    article.append(element("b",title),element("p",item.text));
    if (view.branch_count > 1 || item.mark?.risk !== entries[0].mark?.risk) {
      const m = item.mark;
      article.append(element("small",m.source_ids.join(" / ") + " · " + pct(m.confidence) + " · " + risks[m.risk]));
    }
    if (layer === 0 && policy.lod >= 2 && item.depends_on?.length) {
      const edges = item.depends_on.map(ref => indexed.get(ref)).filter(Boolean);
      article.append(element("small","依赖 → "+(edges.length ? edges.map(n => "第 "+n+" 单元").join("、") : "前提节点")+
        "  ·  关联依据 "+item.evidence_ids.length+" 条"));
    }
    if (!disabled && layer === 2) {
      for (const [ref, depth] of [...(item.depends_on || []).map(x => [x,2]),
        ...(item.evidence_ids || []).map(x => [x,3])]) {
        const btn = element("button",depth === 2 ? "依赖 → 节点 " + (indexed.get(ref) || "详情") : "查看依据 →");
        btn.dataset.ref = item.node_id + "/" + ref;
        bind(btn,() => expand(depth,ref));
        article.append(btn);
      }
    }
    list.append(article);
  }
  $("more").hidden = !page?.cursor;
  $("raw").hidden = layer !== 4;
  if (layer === 4 && !keepRaw) showRaw();
  renderStats(lab.metrics);
  $("reader").scrollTop = scroll;
  if (ref) {
    const target = all("#items button").find(button => button.dataset.ref === ref);
    (target || $("reader")).focus({preventScroll:true});
  }
  $("reader").dataset.level = policy.level;
  $("reader").dataset.revision = view?.revision || "";
  text("previewInfo",preview ? (policy.level < preview ? "保护上限 L" + policy.level : "只读 · 评分暂停") : "只读 · 单元 / 分支上限");
  $("reset").hidden = !preview;
  for (const button of all(".levels button")) {
    button.disabled = !view;
    const n = Number(button.dataset.level);
    button.setAttribute("aria-pressed",n === (preview || policy.level));
    button.title = "只读预览 L" + n + (n > policy.ceiling ? " · 受保护上限限制" : "");
  }
  const exposure = page ? page.exposure_id : s?.exposure_id;
  const key = reviewKey();
  for (const button of all("[data-rating]")) {
    button.disabled = !!preview || !exposure || key === feedbackFor;
    button.title = preview ? "退出预览后可评分" : !exposure ? "仅对已确认的结论评分" :
      key === feedbackFor ? "已记录反馈" : "记录长期复述评分";
  }
}
function reviewKey() {
  return profile + "/" + source()?.artifact_id + "/" + live?.revision;
}
for (const n of [1,2,3,4,5]) {
  const b = element("button","");
  b.dataset.level = n;
  b.append(element("b","L" + n),element("small", n + " / " + Math.max(1,n-2)));
  bind(b, async () => {
    const id = ++epoch;
    const next = await api("lab/preview",{level:n,branch_offset:selected});
    if (epoch !== id) return;
    view = next;
    preview = n;
    page = null;
    layer = 0;
    render();
  });
  document.querySelector(".levels").append(b);
}
function reset() {
  ++epoch;
  preview = layer = 0;
  page = null;
  view = live;
  render();
}
async function expand(depth, node, cursor) {
  if (!depth || !source() || preview) return reset();
  const ref = node || source().nodes[depth];
  if (!ref) return toast(depth === 4 ? messages.unavailable : "本层没有内容");
  const id = ++epoch;
  blankSlice();
  const next = await api("expand",{...argument(ref),cursor});
  if (id !== epoch) return;
  layer = depth;
  start = 0;
  page = next;
  render();
}
for (const btn of all("[data-layer]")) bind(btn,() => expand(Number(btn.dataset.layer)));
bind("back",() => preview ? reset() : expand(layer-1));
bind("more",() => expand(layer,undefined,page.cursor));
bind("reset",reset);
bind("ack",() => change(() => api("ack",{revision:live.revision})));
bind("branch", async () => {
  const id = ++epoch;
  const branch_offset = (selected+1)%live.branch_count;
  const next = await api("branch",{branch_offset,revision:live.revision});
  if (id !== epoch) return;
  live = next;
  selected = branch_offset;
  reset();
  if (source()?.nodes[1]) await expand(1);
});
function confirmAction(title, warning, action, label) {
  text("confirmTitle",title);
  text("notice",warning);
  text("agree",label);
  approveAction = action;
  $("consent").showModal();
}
bind("agree", async () => {
  $("consent").close();
  const action = approveAction;
  approveAction = null;
  if (action) await action();
});
bind("prevRaw",() => { start -= 4096; showRaw(); });
bind("nextRaw",() => { start += 4096; showRaw(); });
bind("reveal",() => {
  const end = Math.min(start + 4096, page.size_bytes);
  const args = {...argument(source().nodes[4]),start,end};
  const id = epoch;
  confirmAction("读取隔离原文？", "可能含未收敛的草稿。仅授权区间 [" + start + ", " + end +
    ") 字节，30 秒有效，只可用一次。", async () => {
    if (id !== epoch) return;
    const grant = await api("reveal-grants",{...args,confirmed:true});
    if (id !== epoch) return;
    const res = await api("slices",args,{headers:{"X-Reveal-Token":grant.token},raw:true});
    const bytes = new Uint8Array(await res.arrayBuffer());
    if (id !== epoch || layer !== 4 || args.start !== start) return;
    mark(JSON.parse(res.headers.get("X-Watermark")));
    text("slice",page.mime_type === "application/octet-stream" ?
      Array.from(bytes,x => x.toString(16).padStart(2,"0")).join(" ") : new TextDecoder().decode(bytes));
    $("slice").hidden = false;
    clearTimeout(sliceTimer);
    sliceTimer = setTimeout(blankSlice,30000);
  }, "确认并读取一次");
});

const colors = ["#9a6700","#8250df","#0969da"];
function svg(root, tag, attrs, label = "") {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key,value] of Object.entries(attrs)) el.setAttribute(key, value);
  el.textContent = label;
  root.append(el);
}
function line(root, points, stroke, dashed=false, dots=false, steps=false) {
  if (!points.length) return;
  const d = points.map(([x,y],i) => i && steps ? "H"+x+"V"+y : (i ? "L" : "M")+x+" "+y).join("");
  const path = {d,stroke};
  if (dashed) path["stroke-dasharray"] = "4 4";
  svg(root,"path",path);
  if (dots) for (const [cx,cy] of points) svg(root,"circle",{cx,cy,r:2.8,fill:stroke});
}
function signal(data) {
  const g = $("signal");
  g.replaceChildren();
  for (const y of [9,27,45]) svg(g,"line",{x1:1,x2:172,y1:y,y2:y,stroke:"#30363d","stroke-dasharray":"3 5"});
  const dots = data.slice(-86).map((v,i) => [1+2*i,49-v*44]);
  line(g,dots,"#58a6ff");
  if (dots.length) {
    const [cx,cy] = dots.at(-1);
    svg(g,"circle",{cx,cy,r:3,fill:"#79c0ff"});
  }
}
function drawCurves(data) {
  const {history,forecast,steps,today,due} = data;
  for (const id of ["dsr","memory","steps"]) $(id).replaceChildren();
  text("today",today ? "日内同一时间步" : "");
  text("forecast","");
  text("axes","");
  if (!forecast.length) {
    text("dsr","打开一个主题以查看此领域曲线");
    return;
  }
  const m = $("memory"), now = forecast[0], h = history.slice(-14);
  const maxS = Math.max(1,...h.map(v => Math.ceil(v.s || 0)));
  text("axes","独立刻度  D 1–10  ·  S 0–"+maxS+" 天  ·  R 0–100%");
  const readings = [
    ["D 难度",fixed(now.d),"1–10",x => x.d == null ? null : (x.d-1)/9],
    ["S 稳定性",fixed(now.s)+" 天","0–"+maxS+" 天",x => x.s == null ? null : x.s/maxS],
    ["R 提取率",pct(now.r),"0–100%",x => x.r]
  ];
  for (const y of [12,43,74]) svg(m,"line",{x1:0,x2:425,y1:y,y2:y,stroke:"#e5e7eb"});
  svg(m,"rect",{x:209,y:6,width:218,height:69,rx:5,fill:"#f0f6fc"});
  for (const [i,[label,value,scale,project]] of readings.entries()) {
    const key = element("span",label+" ");
    const b = element("b",value);
    b.className = "series"+i;
    key.title = label+" · 独立刻度 "+scale;
    key.append(b);
    $("dsr").append(key);
    const points = [...h,now].map((v,j) => [h.length ? 5+188*j/h.length : 193,project(v)])
      .filter(p => p[1] != null).map(([x,f]) => [x,74-62*f]);
    line(m,points,colors[i],false,true);
  }
  const projection = forecast.map((v,i) => [193+71*i,v.r]).filter(p => p[1] != null)
    .map(([x,r]) => [x,74-62*r]);
  line(m,projection,colors[2],true,true);
  for (const [x,t] of [[3,"历史"],[181,"当前"],[249,"+1d"],[321,"+7d"],[389,"+30d"]]) svg(m,"text",{x,y:91},t);
  const f = forecast.slice(1).map(v => pct(v.r)).join(" / ");
  text("forecast", now.r == null ? "首次反馈后显示预计提取率。" :
    "预计 R  "+ f + "   ·   到期 " + due.slice(0,10));
  m.setAttribute("aria-label", "各次日结快照。D 1 至 10，S 0 至 "+maxS+" 天，R 0 至 100%。未来 1、7、30 天预计 R " + f);
  const g = $("steps"), last = steps.slice(-18);
  const pos = n => 9 + (5-n)*15;
  for (const i of [1,3,5]) {
    svg(g,"line",{x1:22,x2:426,y1:pos(i),y2:pos(i),stroke:"#e5e7eb"});
    svg(g,"text",{x:0,y:pos(i)+4},"L"+i);
  }
  for (const series of [2,1]) {
    const p = last.map((v,i) => [25+i*396/last.length,pos(v[series])+(series===1?-2:2)]);
    if (p.length) {
      p.push([423,p.at(-1)[1]]);
      line(g,p,colors[series],series===1,false,true);
    }
  }
  g.setAttribute("aria-label","按变化次序。领域基线与实际档位 " + last.map(v => v.slice(1).join("/")).join("，"));
}
function updateEngine(remote) {
  const r = remote.state;
  text("mode",r === "sending" ? "已授权远端" : r === "verified" && live?.entropy?.engine === "remote" ?
    "远端已复核" : remote.configured ? "离线 · 待批准" : "离线引擎");
  text("session",(remote.host ? remote.host+" / "+remote.model+"  ·  " : "") + (messages[r] || "已回退离线"));
  $("prepare").disabled = !remote.configured || r === "sending";
  $("offline").disabled = !remote.configured;
  const failed = !["offline","sending","ready","verified"].includes(r);
  $("status").hidden = !failed;
  text("status",failed ? "当前使用离线结果 · "+(messages[r] || "远端数据未通过复核")+" ("+r+")" : "");
}
function showPanel(data) {
  const d = data.policy;
  for (const p of ["demo","local"]) toggle(p,profile === p);
  $("openTheater").disabled = profile !== "demo";
  $("presets").hidden = $("time").hidden = profile !== "demo";
  text("clock",data.at.slice(0,16).replace("T"," "));
  text("location",data.domain ? data.domain+" / "+data.topic+"  ⌄" : "选择领域和主题 ⌄");
  text("level","L"+d.level);
  text("levelName",d.locked ? "保护锁定" : names[d.level]);
  text("budget",d.chunk_cap+" 单元 · "+d.branch_cap+" 分支 · LOD "+d.lod);
  text("connection",data.connected ? "模拟负荷" : "模拟 · 断流中");
  if (!sliding) {
    $("load").value = d.raw ?? .25;
    text("value",fixed(d.raw));
  }
  signal(data.signal);
  $("spike").disabled = $("load").disabled = $("disconnect").disabled = !data.connected;
  toggle("disconnect",!data.connected);
  toggle("focus",data.focused);
  text("focus",data.focused ? "专注中" : "专注");
  $("trial").hidden = !d.offer;
  const why = d.reasons.map(r => reasons[r]);
  text("reason",why[0] || (d.trial ? "试升中 · 查看调压依据" : "负荷平稳 · 查看调压依据"));
  const box = $("explain");
  box.replaceChildren(element("p","原始 "+fixed(d.raw)+"  /  平滑 "+fixed(d.p)+"  /  领域 L"+d.baseline+
    "  /  熵 "+fixed(d.e)+"  /  压力 "+fixed(d.q)));
  const fields = {novelty:"新概念",nesting:"嵌套",parallelism:"并行",choice_load:"选项",uncertainty:"不确定度"};
  if (live?.entropy) {
    for (const [field,name] of Object.entries(fields)) {
      const value = live.entropy[field], row = element("div",name), meter = document.createElement("meter");
      meter.value = value;
      meter.setAttribute("aria-label",name);
      row.append(meter,element("span",fixed(value)));
      box.append(row);
    }
    if (live.entropy.draft_updates_10s) box.append(element("p","10 秒内草稿更新 "+live.entropy.draft_updates_10s+" 次"));
  }
  if (why.length) box.append(element("p",why.join("。")));
  box.append(element("p","目标 L"+d.target+"，保护上限 L"+d.ceiling+"。恢复会重连并将负荷设为 0.25。"));
  updateEngine(data.remote);
}
function policyKey(data) {
  const p = data.policy;
  return [data.domain,data.topic,data.revision,data.original,p.level,p.baseline,p.ceiling,p.locked,
    p.e,data.warnings,data.remote.state].join("|");
}
function mustCollapse(next) {
  return lab && (next.profile !== lab.profile || next.domain !== lab.domain || next.topic !== lab.topic ||
    (next.policy.locked && !lab.policy.locked) || (next.warnings & ~lab.warnings) ||
    (!next.original && lab.original) || (layer === 4 && next.revision !== lab.revision));
}
// Preserve a page only while the server still authorizes that branch and budget.
// New versions can reopen the same public layer, never a raw slice or an old cursor.
async function readingPosition(state, next, id) {
  if (!state || !live || state.policy.locked || !state.sources.length) return null;
  if (selected) {
    if (selected >= state.branch_count) return null;
    state = await api("branch",{branch_offset:selected,revision:state.revision});
    if (id !== epoch || state.policy.locked) return null;
  }
  const s = state.sources[0];
  const same = s.artifact_id === source()?.artifact_id && state.revision === live.revision;
  if (!same && (state.branch_count !== 1 || live.branch_count !== 1)) return null;
  if (preview) {
    const projection = await api("lab/preview",{level:preview,branch_offset:selected});
    return {state,projection,opened:null};
  }
  let opened = page;
  if (layer) {
    const node = s.nodes[layer];
    if (!node || (layer === 4 && !same)) return null;
    if (layer < 4 && (!same || page.items.length > state.policy.chunk_cap ||
        state.state_version !== live.state_version || next.remote.state !== lab.remote.state)) {
      opened = await api("expand",argument(node,s));
    } else if (page.exposure_id && s.exposure_id) {
      // Repeated refreshes rotate the server's bounded exposure cache.
      opened = {...page,exposure_id:s.exposure_id};
    }
  }
  return {state,projection:state,opened};
}
async function refresh(force = false) {
  if (theater.active || (!force && (loading || changing))) return;
  let id = epoch;
  loading = true;
  try {
    const next = await api("lab");
    if (epoch !== id) return;
    const danger = mustCollapse(next);
    const lower = lab && (next.policy.level < lab.policy.level || next.policy.ceiling < lab.policy.ceiling);
    const load = force || !lab || danger || lower || (!next.focused && policyKey(next) !== policyKey(lab));
    if (load) {
      if (danger) {
        revoke();
        id = epoch;
      } else if (lower) {
        blankSlice();
        if (preview || $("items").childElementCount > next.policy.chunk_cap) $("items").replaceChildren();
      }
      const state = next.domain ? await api("state") : null;
      if (epoch !== id) return;
      if (state) {
        next.policy = state.policy;
        next.revision = state.revision;
        next.warnings = state.warnings;
      }
      const keep = live && !mustCollapse(next) ? await readingPosition(state,next,id) : null;
      if (epoch !== id) return;
      if (!keep && (layer || preview)) revoke();
      lab = next;
      live = keep?.state || state;
      showPanel(lab);
      if (keep) {
        view = keep.projection;
        page = keep.opened;
        render(true);
      } else {
        selected = 0;
        reset();
      }
      if (state?.warnings && !next.focused && !$("ack").hidden) $("ack").title = "已核对风险或撤回提示后，可确认已读";
    } else {
      if (!next.focused) lab = next;
      else Object.assign(lab,{focused:true,connected:next.connected,remote:next.remote});
      showPanel(next);
    }
    const curveKey = [profile,next.domain,next.at.slice(0,10),next.policy.baseline,next.policy.level,live?.state_version].join("/");
    if (force || lastCurveKey !== curveKey) {
      const seq = epoch;
      const data = await api("lab/curves");
      if (seq === epoch) {
        drawCurves(data);
        lastCurveKey = curveKey;
      }
    }
  } finally { loading = false; }
}
async function change(fn, protect = false) {
  if (protect) revoke();
  const seq = ++epoch;
  changing++;
  try {
    await fn();
  } finally {
    changing--;
    if (seq === epoch || !changing) await refresh(true);
  }
}
// SSE contains only change notices. The polling snapshot also repairs missed events.
let stopEvents;
async function events() {
  stopEvents?.abort();
  const ctrl = stopEvents = new AbortController();
  try {
    const res = await api("updates",undefined,{raw:true, signal:ctrl.signal});
    const stream = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let pending = "";
    while (!ctrl.signal.aborted) {
      const {done,value} = await stream.read();
      if (done) break;
      pending += value;
      const parts = pending.split("\n\n");
      pending = parts.pop();
      for (const part of parts) {
        if (!part.startsWith("data: ") || changing || !lab || theater.active) continue;
        const info = JSON.parse(part.slice(6));
        if ((info.locked && !live?.policy.locked) || (info.warnings & ~lab.warnings)) {
          revoke();
          await refresh(true);
        } else await refresh();
      }
    }
  } catch { /* A profile switch or a server restart closes this stream. */ }
  if (!ctrl.signal.aborted) setTimeout(() => { if (!ctrl.signal.aborted) events(); },2500);
}

function clearEditor() {
  $("paste").value = "";
  $("confirm").checked = false;
  $("inputFormat").value = "auto";
}
function openEditor() {
  $("domain").value = lab?.domain || "general";
  $("topic").value = lab?.topic && !["rollout","pointer","oscillation","dispute"].includes(lab.topic) ? lab.topic : "notes";
  $("editor").showModal();
}
function locationFields() {
  const domain = $("domain").value.trim(), topic = $("topic").value.trim();
  if (![domain,topic].every(x => /^[A-Za-z0-9_.-]{1,64}$/.test(x))) throw new Error("invalid_location");
  return {domain,topic};
}
for (const b of all("[data-close]")) bind(b,() => b.closest("dialog").close());
for (const d of all("dialog")) bind(d,() => {
  d.querySelector(".error")?.remove();
  if (d.id === "settings") $("key").value = "";
  if (d.id === "editor") clearEditor();
  if (d.id === "approval") {
    text("body","");
    text("outgoing","");
    if (ticket) api("remote/discard",{}).catch(() => {});
    ticket = null;
  }
},"close");
bind("edit",openEditor);
bind("location",openEditor);
bind("select",() => change(async () => {
  await api("select",locationFields());
  $("editor").close();
}));
bind("submit",async () => {
  const {domain,topic} = locationFields(), content = $("paste").value;
  if (!content.trim()) return toast("请先粘贴要阅读的内容");
  $("submit").disabled = true;
  try {
    const confirmed = $("confirm").checked;
    const kind = $("inputFormat").value;
    const mime = kind === "auto" ? (/^\s*\{/.test(content) ? "application/json" : "text/plain") : kind;
    await change(async () => {
      await api("imports",content,{headers:{"X-Domain":domain,"X-Topic":topic,
        "X-Confirmed":String(confirmed),"Content-Type":mime}});
      clearEditor();
      $("editor").close();
    },layer === 4 || domain !== lab?.domain || topic !== lab?.topic);
  } finally { $("submit").disabled = false; }
});
for (const p of ["local","demo"]) bind(p,async () => {
  if (p === profile) return;
  if (theater.active) await theater.exit({switching:true});
  stopEvents?.abort();
  clearEditor();
  $("key").value = $("endpoint").value = $("model").value = "";
  feedbackFor = "";
  try {
    await change(async () => {
      await api("lab/profile",{profile:p});
      profile = p;
      lab = null;
    },true);
  } finally { events(); }
});
for (const b of all("[data-preset]")) bind(b,async () => {
  b.disabled = true;
  const name = b.dataset.preset;
  try {
    if (name === "pointer") toast("正在本机写入并校验 64 MiB 对象…");
    await change(() => api("lab/preset",{name}),true);
    if (name === "oscillation") toast("24 次草稿更新已折叠，保留最近可读版本");
    if (name === "pointer") toast("回放完成，已核对跨块切片");
  } finally { b.disabled = false; }
});
const control = (action,days) => change(() => api("lab/control",{action,days}),action === "jump");
for (const b of all("[data-days]")) bind(b,() => {
  feedbackFor = "";
  return control("jump",Number(b.dataset.days));
});
bind("accept",() => control("trial"));
bind("decline",() => control("decline"));
bind("disconnect",() => control("disconnect"));
bind("restore",() => control("restore"));
bind("focus",() => change(() => api("focus",{focused:!lab.focused})));
bind("collapse",() => change(() => api("collapse",{}),true));
bind("purge",() => confirmAction("清除此档案的全部原文？",
  "将撤销原文读取和远端会话，移除本档案隔离原文及完整可见副本。已提取的摘要、证据片段与领域卡仍保留。此操作无法撤销。",
  () => change(async () => {
    const result = await api("originals",undefined,{method:"DELETE"});
    toast("已清除 "+result.cleared+" 份原文");
  },true),"清除原文"));
for (const b of all("[data-rating]")) bind(b,async () => {
  const rating = b.dataset.rating;
  const data = {rating,feedback_id:crypto.randomUUID(),exposure_id:page ? page.exposure_id : source().exposure_id,
    state_version:page ? page.state_version : live.state_version};
  const identity = reviewKey();
  await change(async () => {
    await api("feedback",data);
    feedbackFor = identity;
    setTimeout(() => { if(feedbackFor===identity) { feedbackFor=""; refresh(true).catch(fail); } },600000);
    toast("反馈已记录到当前档案");
  },rating === "OVERLOADED");
});
// Coalesce consecutive slider values under backpressure, preserving a threshold crossing.
let sliding = false, peak, latest;
async function load(value) {
  text("value",fixed(value));
  $("load").value = value;
  if (value >= .85) {
    peak = value;
    revoke();
  }
  latest = value;
  if (sliding) return;
  sliding = true;
  try {
    while (latest !== undefined) {
      const v = peak ?? latest;
      peak = undefined;
      if (latest === v) latest = undefined;
      await change(async () => {
        const p = await api("load",{load:v});
        if (p.locked) blankSlice();
      });
    }
  } finally { sliding = false; }
}
bind("load",() => load(Number($("load").value)),"input");
bind("spike",() => load(.92));
bind("engine",() => $("settings").showModal());
bind("setup",async () => {
  const data = {base_url:$("endpoint").value.trim(),model:$("model").value.trim(),api_key:$("key").value};
  $("key").value = "";
  const pending = api("session/engine",data);
  data.api_key = "";
  const res = await pending;
  updateEngine(res);
  $("settings").querySelector(".error")?.remove();
  await refresh(true);
});
bind("offline",() => change(async () => {
  await api("session/offline",{});
  $("settings").close();
}));
bind("prepare",async () => {
  const out = await api("remote/preview",{});
  $("settings").close();
  ticket = out.ticket;
  text("address",out.host+" / "+out.model+" · POST "+out.endpoint);
  text("purpose",out.purpose+"。可见文本 "+out.text_bytes+" B，完整请求体 "+out.bytes+" B。");
  text("outgoing",out.text);
  text("body",out.request);
  $("approval").showModal();
});
bind("approve",async () => {
  const approved = ticket;
  ticket = null;
  $("approval").close();
  const owner = profile;
  text("mode","已授权远端");
  const res = await api("remote/approve",{ticket:approved,approved:true});
  if (owner === profile) {
    await refresh(true);
    toast(messages[res.state] || "已回退离线");
  }
});
const theater = installTheater({
  api, bind, element, roles, risks, states, reasons, pct, fail,
  enter() {
    if (profile !== "demo" || changing) return false;
    stopEvents?.abort();
    // Revalidate public layers via readingPosition on return. Never resume a raw slice.
    if (layer === 4) revoke();
    else hideReading();
    return true;
  },
  async restore() {
    try { await refresh(true); }
    finally { if (!theater.active) events(); }
  }
});
window.addEventListener("pagehide",() => {
  if (theater.active) theater.exit({keepalive:true});
  stopEvents?.abort();
  revoke();
  clearEditor();
  $("key").value = "";
  api("session/offline",{},{keepalive:true}).catch(() => {});
});
window.addEventListener("pageshow",e => { if (e.persisted) window.location.reload(); });
async function boot() {
  await refresh(true);
  events();
  setInterval(() => { if (!document.hidden) refresh().catch(fail); },500);
  window.addEventListener("focus",() => refresh().catch(fail));
}
boot().catch(fail);
