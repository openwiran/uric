/* uric dashboard - vanilla JS, no external dependencies. */
(function () {
  "use strict";

  const state = {
    ric: null, nodes: [], ues: [], subs: [], xapps: [], events: [],
    nodeDetail: {}, history: {}, nodeSamples: {}, ueSamples: {}, live: false, ueFilter: "", ueNode: "", evFilter: "",
    latency: null, ctl: null, rcTemplates: null,
  };
  const HIST = 60;
  const view = document.getElementById("view");

  // ------------------------------------------------------------ helpers
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtNum = (v, d = 1) => {
    if (v == null || v === "") return "–";
    if (typeof v !== "number") return esc(v);
    if (Number.isInteger(v)) return v.toLocaleString();
    return v.toLocaleString(undefined, { maximumFractionDigits: d });
  };
  const ago = (ts) => {
    if (!ts) return "–";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 2) return "now";
    if (s < 60) return Math.floor(s) + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    return Math.floor(s / 3600) + "h ago";
  };
  const dur = (s) => {
    s = Math.floor(s || 0);
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return (d ? d + "d " : "") + (h ? h + "h " : "") + m + "m " + (s % 60) + "s";
  };
  const time = (ts) => new Date(ts * 1000).toLocaleTimeString();
  const hex = (n, w) => (n == null ? "–" : Number(n).toString(16).padStart(w || 1, "0"));
  const smBadge = (sm) => `<span class="badge ${sm === "KPM" ? "b-kpm" : sm === "RC" ? "b-rc" : "b-muted"}">${esc(sm)}</span>`;
  const stateBadge = (s) => {
    const cls = { active: "b-ok", running: "b-ok", pending: "b-warn", deleting: "b-warn", stopping: "b-warn",
      loaded: "b-accent", available: "b-muted", stopped: "b-muted", deleted: "b-muted", failed: "b-err" }[s] || "b-muted";
    return `<span class="badge ${cls}">${esc(s)}</span>`;
  };
  const cellStr = (c) => (c ? `${c.type.toUpperCase()} ${esc(c.plmn)}/${hex(c.nci != null ? c.nci : c.eci)}` : "–");
  const nodeLabel = (n) => {
    const i = n.info || {};
    return `${esc(i.type || "?")} ${esc(i.plmn || "")} id ${hex(i.nb_id)}`;
  };

  async function api(path, opts) {
    const r = await fetch("api/" + path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {}));
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || r.statusText);
    return body;
  }
  function toast(msg, err) {
    const t = document.getElementById("toast");
    t.textContent = msg;
    t.className = "toast" + (err ? " err" : "");
    t.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(() => (t.hidden = true), 3500);
  }
  function pushHist(key, v) {
    if (typeof v !== "number") return;
    const h = state.history[key] || (state.history[key] = []);
    h.push(v);
    if (h.length > HIST) h.shift();
  }
  // One sample per KPM report seen by the dashboard (the dashboard polls every 2 s, so the same
  // report can be fetched several times: samples are deduplicated on the report time).
  // ``extra`` holds per-sample identification columns (e.g. the serving node of a UE).
  function recordSample(store, key, ts, metrics, extra) {
    if (!ts || !Object.keys(metrics || {}).length) return;
    const samples = store[key] || (store[key] = []);
    if (samples.length && samples[samples.length - 1].ts === ts) return;
    samples.push({ ts, metrics: Object.assign({}, metrics), extra: extra || {} });
    if (samples.length > HIST) samples.shift();
  }

  function csvField(v) {
    if (v == null) return "";
    const s = typeof v === "object" ? JSON.stringify(v) : String(v);
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  }

  // KPI samples as CSV: a header row (timestamp, unix_time, the ``idCols``, then every metric
  // seen), then one row per KPM report, oldest first. ``idCols`` maps a column name to its value
  // (a constant or a function of the sample).
  function kpisCsv(samples, idCols) {
    const metrics = [];
    for (const smp of samples) for (const k of Object.keys(smp.metrics)) if (!metrics.includes(k)) metrics.push(k);
    const ids = Object.entries(idCols);
    const rows = [["timestamp", "unix_time", ...ids.map(([name]) => name), ...metrics]];
    for (const smp of samples) {
      rows.push([new Date(smp.ts * 1000).toISOString(), smp.ts.toFixed(3),
        ...ids.map(([, v]) => (typeof v === "function" ? v(smp) : v)),
        ...metrics.map((k) => smp.metrics[k])]);
    }
    return rows.map((r) => r.map(csvField).join(",")).join("\r\n") + "\r\n";
  }

  function fileStamp() {
    return new Date().toISOString().replace(/[-:]/g, "").replace(/\..*/, "").replace("T", "-");
  }

  function exportButton(act, attr, value, samples) {
    return `<button type="button" data-act="${act}" ${attr}="${esc(value)}" ${samples.length ? "" : "disabled"}
      title="Download the metrics of this card as CSV (one row per KPM report, up to the last ${HIST})">Export CSV</button>`;
  }

  function downloadFile(name, text, type) {
    const url = URL.createObjectURL(new Blob([text], { type }));
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function spark(key) {
    const h = state.history[key];
    if (!h || h.length < 2) return '<svg class="spark"></svg>';
    const w = 120, ht = 28, min = Math.min(...h), max = Math.max(...h), rng = max - min || 1;
    const pts = h.map((v, i) => [(i / (HIST - 1)) * w, ht - 2 - ((v - min) / rng) * (ht - 4)]);
    const off = w - pts[pts.length - 1][0];
    const p = pts.map(([x, y]) => `${(x + off).toFixed(1)},${y.toFixed(1)}`).join(" ");
    const area = `${(pts[0][0] + off).toFixed(1)},${ht} ${p} ${w},${ht}`;
    return `<svg class="spark" viewBox="0 0 ${w} ${ht}" preserveAspectRatio="none"><polygon class="area" points="${area}"/><polyline points="${p}"/></svg>`;
  }

  // ------------------------------------------------------------ data
  async function refresh() {
    try {
      const [ric, nodes, ues, subs, xapps] = await Promise.all([
        api("ric"), api("nodes"), api("ues"), api("subscriptions"), api("xapps")]);
      Object.assign(state, { ric, nodes, ues, subs, xapps });
      if (ric.dashboard_control && state.rcTemplates === null) state.rcTemplates = await api("rc/templates").catch(() => ({}));
      // first load only: afterwards the RIC pushes a "latency" SSE event every 5 s
      if (state.latency === null) state.latency = await api("latency").catch(() => false);
      for (const n of nodes) for (const [k, v] of Object.entries(n.metrics || {})) pushHist(`n:${n.id}:${k}`, v);
      for (const n of nodes) recordSample(state.nodeSamples, n.id, n.metrics_ts, n.metrics);
      for (const u of ues) recordSample(state.ueSamples, u.key, u.metrics_ts, u.metrics, { node_id: u.node_id });
      for (const u of ues) for (const [k, v] of Object.entries(u.metrics || {})) pushHist(`u:${u.key}:${k}`, v);
      pushHist("ric:indications", ric.stats.indications);
      updateHeader();
      render();
    } catch (e) {
      setLive(false);
    }
  }
  function updateHeader() {
    const r = state.ric;
    if (!r) return;
    document.getElementById("c-nodes").textContent = r.nodes;
    document.getElementById("c-ues").textContent = r.ues;
    document.getElementById("c-subs").textContent = r.subscriptions;
    document.getElementById("c-xapps").textContent = r.xapps;
    const l = (r.listeners || []).map((x) => `${x.transport.toUpperCase()}:${x.port}`).join(" ");
    document.getElementById("ric-meta").textContent = `PLMN ${r.plmn} · RIC ID ${r.ric_id} · E2 ${l} · up ${dur(r.uptime)}`;
  }
  function setLive(on) {
    state.live = on;
    const el = document.getElementById("live");
    el.textContent = on ? "live" : "offline";
    el.className = "pill " + (on ? "pill-on" : "pill-off");
  }
  function connectEvents() {
    let es;
    try { es = new EventSource("api/events"); } catch (e) { return; }
    es.onopen = () => setLive(true);
    es.onerror = () => setLive(false);
    es.onmessage = (m) => {
      let ev;
      try { ev = JSON.parse(m.data); } catch (e) { return; }
      if (ev.event === "latency") {
        state.latency = ev.data;
        const pg = currentRoute()[0];
        if (pg === "overview" || pg === "xapps") render();
        return;
      }
      state.events.unshift(ev);
      if (state.events.length > 500) state.events.pop();
      if (/^(node|subscription|xapp|ue\.(added|removed))/.test(ev.event)) scheduleRefresh();
      else if (currentRoute()[0] === "events") render();
    };
  }
  let refreshTimer = null;
  function scheduleRefresh() {
    if (refreshTimer) return;
    refreshTimer = setTimeout(() => { refreshTimer = null; refresh(); }, 250);
  }

  // ------------------------------------------------------------ routing
  function currentRoute() {
    const h = location.hash.replace(/^#\/?/, "") || "overview";
    return h.split("/").map(decodeURIComponent);
  }
  window.addEventListener("hashchange", () => { render(true); });

  function render(navigated) {
    const [page, arg] = currentRoute();
    document.querySelectorAll("#tabs a").forEach((a) => a.classList.toggle("active", a.dataset.view === page));
    // do not re-render while the user types in a form
    const ae = document.activeElement;
    if (!navigated && ae && view.contains(ae) && /INPUT|TEXTAREA|SELECT/.test(ae.tagName)) return;
    const openDetails = new Set([...view.querySelectorAll("details[open][data-k]")].map((d) => d.dataset.k));
    const scroll = window.scrollY;
    let html;
    switch (page) {
      case "nodes": html = arg ? renderNode(arg) : renderNodes(); break;
      case "ues": html = arg ? renderUE(arg) : renderUEs(); break;
      case "subscriptions": html = renderSubs(); break;
      case "xapps": html = renderXApps(); break;
      case "events": html = renderEvents(); break;
      default: html = renderOverview();
    }
    view.innerHTML = html;
    view.querySelectorAll("details[data-k]").forEach((d) => { if (openDetails.has(d.dataset.k)) d.open = true; });
    // the RC control panel is never rebuilt while open: its DOM node is moved into the fresh page
    const slot = view.querySelector("[data-ctl-slot]");
    if (slot && state.ctl) { slot.replaceWith(state.ctl.el); ctlSyncUes(state.ctl); }
    if (!navigated) window.scrollTo(0, scroll); else window.scrollTo(0, 0);
    bind();
  }

  // ------------------------------------------------------------ views
  function renderOverview() {
    const r = state.ric || { stats: {} };
    const ind = state.history["ric:indications"] || [];
    const rate = ind.length > 1 ? Math.max(0, (ind[ind.length - 1] - ind[ind.length - 2]) / 2) : 0;
    const connected = state.nodes.filter((n) => n.connected);
    return `
    <div class="page-head"><div><h1>Overview</h1><div class="sub">Near-RT RIC status, E2 topology and recent activity</div></div></div>
    <div class="stats">
      ${stat("E2 nodes", connected.length, `${state.nodes.length - connected.length} disconnected`)}
      ${stat("UEs", state.ues.length, "tracked by the RIC")}
      ${stat("Subscriptions", r.subscriptions || 0, `${state.subs.length} total`)}
      ${stat("xApps running", r.xapps || 0, `${state.xapps.length} available`)}
      ${stat("Indications", fmtNum(r.stats.indications), `${fmtNum(rate)} / s`)}
      ${stat("Controls", fmtNum(r.stats.controls), `${fmtNum(r.stats.errors)} errors`)}
    </div>
    <div class="grid grid-2">
      <div class="panel"><div class="panel-head"><h2>E2 topology</h2><span class="muted">click a node or UE</span></div>
        <div class="panel-body flush">${topology()}</div></div>
      <div class="panel"><div class="panel-head"><h2>E2 nodes</h2><a href="#/nodes">all nodes →</a></div>
        <div class="panel-body flush table-wrap">${nodesTable(state.nodes)}</div></div>
    </div>
    ${latencyCard()}
    <div class="panel" style="margin-top:16px"><div class="panel-head"><h2>Recent events</h2><a href="#/events">event log →</a></div>
      <div class="events short">${eventRows(state.events.slice(0, 40))}</div></div>`;
  }
  // ------------------------------------------------------------ latency
  const STAGE_LABEL = {
    e2ap_decode: "E2AP decode", sm_decode: "E2SM decode + registry", ric_dispatch: "RIC → xApp dispatch",
    loop: "Indication → control (loop)", control_encode: "Control encode + send", e2_ack_rtt: "E2 control ack RTT",
    xapp_queue: "xApp queue", xapp_callback: "xApp callback", xapp_control_call: "xApp control call",
  };
  const ms = (v) => (v == null ? "–" : v < 1 ? v.toFixed(3) : v < 100 ? v.toFixed(2) : v.toFixed(0));
  function latBar(v, scale) {
    const w = scale > 0 ? Math.max(1, Math.min(100, (v / scale) * 100)) : 0;
    return `<span class="lat-bar"><span style="width:${w.toFixed(1)}%"></span></span>`;
  }
  function latencyTable(stages, counters) {
    const keys = Object.keys(stages || {});
    if (!keys.length) return `<div class="empty">No samples yet</div>`;
    const scale = Math.max(...keys.map((k) => stages[k].p99 || 0));
    const rows = keys.map((k) => {
      const s = stages[k];
      return `<tr><td title="${esc(k)}">${esc(STAGE_LABEL[k] || k)}</td><td class="num">${fmtNum(s.count)}</td>
        <td class="num">${ms(s.p50)}</td><td class="num">${ms(s.p95)}</td><td class="num">${ms(s.p99)}</td>
        <td class="num">${ms(s.max)}</td><td class="bar-cell">${latBar(s.p99, scale)}</td></tr>`;
    }).join("");
    const c = counters || {};
    const foot = (c.controls_triggered || c.controls_untriggered || c.controls_trace_expired)
      ? `<div class="muted lat-foot">controls linked to an indication: ${fmtNum(c.controls_triggered || 0)} · untriggered: ${fmtNum(c.controls_untriggered || 0)}${c.controls_trace_expired ? ` · trace expired: ${fmtNum(c.controls_trace_expired)}` : ""}</div>` : "";
    return `<table class="lat"><thead><tr><th>Stage</th><th class="num">Count</th><th class="num">p50 ms</th>
      <th class="num">p95 ms</th><th class="num">p99 ms</th><th class="num">max ms</th><th>p99</th></tr></thead><tbody>${rows}</tbody></table>${foot}`;
  }
  function latencyCard() {
    const L = state.latency;
    if (L === false || L === null) return "";
    const head = `<div class="panel-head"><h2>Control-loop latency</h2><div class="btns">
      <span class="muted">${L.enabled ? `since ${time(L.since)}` : "instrumentation disabled"}</span>
      ${L.enabled ? `<button data-act="latreset">Reset</button>` : ""}</div></div>`;
    if (!L.enabled) return `<div class="panel" style="margin-top:16px">${head}</div>`;
    const loop = (L.stages || {}).loop;
    let big = `<div class="empty">No control linked to an indication yet</div>`;
    if (loop && loop.count) {
      const scale = Math.max(loop.p99, 10);
      const budget = 10 / scale * 100;  // near-RT lower bound: 10 ms
      big = `<div class="lat-loop">${["p50", "p95", "p99"].map((p) => `<div class="lat-q"><div class="label">${p}</div>
        <div class="value">${ms(loop[p])}<span class="unit"> ms</span></div>
        <span class="lat-bar big"><span style="width:${Math.max(1, loop[p] / scale * 100).toFixed(1)}%"></span>
        <i class="budget" style="left:${budget.toFixed(1)}%" title="10 ms near-RT lower bound"></i></span></div>`).join("")}
        <div class="lat-q"><div class="label">samples</div><div class="value">${fmtNum(loop.count)}</div>
        <div class="hint">max ${ms(loop.max)} ms · mean ${ms(loop.mean)} ms</div></div></div>`;
    }
    return `<div class="panel" style="margin-top:16px">${head}<div class="panel-body">${big}
      <details data-k="lat-stages"><summary>All stages (all xApps)</summary><div class="table-wrap">${latencyTable(L.stages, L.counters)}</div></details>
      </div></div>`;
  }
  function xappLatency(name) {
    const L = state.latency;
    if (!L || !L.enabled) return "";
    const st = (L.by_xapp || {})[name];
    if (!st) return "";
    return `<details data-k="xl-${esc(name)}" open><summary>Latency</summary><div class="table-wrap">
      ${latencyTable(st, (L.counters_by_xapp || {})[name])}</div></details>`;
  }

  const stat = (l, v, h) => `<div class="panel stat"><div class="label">${esc(l)}</div><div class="value">${v}</div><div class="hint">${esc(h)}</div></div>`;

  function topology() {
    const W = 640, H = 420, cx = W / 2, cy = H / 2;
    const nodes = state.nodes;
    if (!nodes.length) return `<div class="empty">No E2 node connected yet.<br>Start one, e.g. <code>python -m uric.sim</code></div>`;
    const R = Math.min(W, H) / 2 - 70;
    let links = "", shapes = "";
    nodes.forEach((n, i) => {
      const a = (i / nodes.length) * Math.PI * 2 - Math.PI / 2;
      const x = cx + R * Math.cos(a), y = cy + R * Math.sin(a);
      links += `<line class="link" x1="${cx}" y1="${cy}" x2="${x}" y2="${y}"/>`;
      const ues = state.ues.filter((u) => u.node_id === n.id);
      ues.forEach((u, j) => {
        const b = a + ((j - (ues.length - 1) / 2) * 0.32);
        const r2 = 52 + (j % 2) * 10;
        const ux = x + r2 * Math.cos(b), uy = y + r2 * Math.sin(b);
        links += `<line class="link ue" x1="${x}" y1="${y}" x2="${ux}" y2="${uy}"/>`;
        shapes += `<a href="#/ues/${encodeURIComponent(u.key)}"><circle class="ue" cx="${ux}" cy="${uy}" r="5"><title>${esc(u.key)}</title></circle></a>`;
      });
      shapes += `<a href="#/nodes/${encodeURIComponent(n.id)}"><rect class="node ${n.connected ? "" : "off"}" x="${x - 22}" y="${y - 16}" width="44" height="32" rx="7"><title>${esc(n.id)}</title></rect>
        <text x="${x}" y="${y + 4}" text-anchor="middle">${esc((n.info && n.info.type) || "")}</text>
        <text class="muted" x="${x}" y="${y + 30}" text-anchor="middle">${esc(n.id)}</text></a>`;
    });
    shapes += `<circle class="ric" cx="${cx}" cy="${cy}" r="30"/><text class="inv" x="${cx}" y="${cy + 4}" text-anchor="middle">RIC</text>`;
    return `<svg class="topo" viewBox="0 0 ${W} ${H}">${links}${shapes}</svg>`;
  }

  function nodesTable(nodes) {
    if (!nodes.length) return `<div class="empty">No E2 nodes</div>`;
    return `<table><thead><tr><th>Node</th><th>Type</th><th>RAN functions</th><th class="num">UEs</th><th>Status</th></tr></thead><tbody>
      ${nodes.map((n) => `<tr class="clickable" data-href="#/nodes/${encodeURIComponent(n.id)}">
        <td class="mono">${esc(n.id)}</td><td>${nodeLabel(n)}</td>
        <td>${n.ran_functions.map((f) => smBadge(f.service_model)).join(" ")}</td>
        <td class="num">${n.ue_count}</td>
        <td>${n.connected ? '<span class="badge b-ok">connected</span>' : '<span class="badge b-err">disconnected</span>'}</td></tr>`).join("")}
      </tbody></table>`;
  }

  function renderNodes() {
    const nodes = state.nodes;
    return `<div class="page-head"><div><h1>E2 nodes</h1><div class="sub">Nodes that completed E2 Setup and the service models they expose</div></div></div>
    ${nodes.length ? `<div class="node-cards">${nodes.map(nodeCard).join("")}</div>` :
      `<div class="panel"><div class="empty">No E2 node connected. Point your gNB / simulator at this RIC's E2 endpoint.</div></div>`}`;
  }
  function nodeCard(n) {
    const kpm = n.ran_functions.find((f) => f.service_model === "KPM");
    const rc = n.ran_functions.find((f) => f.service_model === "RC");
    const nMetrics = kpm && kpm.capabilities ? new Set(kpm.capabilities.report_styles.flatMap((s) => s.metrics.map((m) => m.name))).size : 0;
    const nCtrl = rc && rc.capabilities ? rc.capabilities.control_styles.reduce((a, s) => a + s.actions.length, 0) : 0;
    return `<div class="panel node-card" data-href="#/nodes/${encodeURIComponent(n.id)}">
      <div class="title"><span class="name"><span class="dot ${n.connected ? "on" : "off"}"></span>${esc(n.id)}</span>
        <span class="muted">${esc(n.transport || "")}</span></div>
      <div class="row"><span>${nodeLabel(n)}</span><span>${esc(n.peer || "")}</span></div>
      <div class="row"><span><b>${n.ue_count}</b> UEs</span><span><b>${fmtNum(n.stats.indications)}</b> indications</span><span>up ${dur(Date.now() / 1000 - n.connected_at)}</span></div>
      <div class="fns">
        ${n.ran_functions.map((f) => `${smBadge(f.service_model)}<span class="muted">#${f.id}</span>`).join(" ")}
      </div>
      <div class="row">${kpm ? `<span>KPM: ${kpm.capabilities ? kpm.capabilities.report_styles.length : 0} report styles, ${nMetrics} metrics</span>` : ""}
        ${rc ? `<span>RC: ${rc.capabilities ? rc.capabilities.control_styles.length : 0} control styles, ${nCtrl} actions</span>` : ""}</div>
    </div>`;
  }

  function renderNode(id) {
    const n = state.nodes.find((x) => x.id === id);
    if (!n) return `<a class="back" href="#/nodes">← E2 nodes</a><div class="panel"><div class="empty">Unknown node ${esc(id)}</div></div>`;
    const i = n.info || {};
    const ues = state.ues.filter((u) => u.node_id === n.id);
    const subs = state.subs.filter((s) => s.node_id === n.id);
    const metrics = Object.entries(n.metrics || {});
    return `<a class="back" href="#/nodes">← E2 nodes</a>
    <div class="page-head"><div><h1 class="mono">${esc(n.id)}</h1>
      <div class="sub">${n.connected ? '<span class="badge b-ok">connected</span>' : '<span class="badge b-err">disconnected</span>'} ${nodeLabel(n)}</div></div>
      <div class="btns">
        <button data-act="query" data-node="${esc(n.id)}" ${n.connected ? "" : "disabled"}>RIC Service Query</button>
        <button data-act="reset" data-node="${esc(n.id)}" ${n.connected ? "" : "disabled"}>E2 Reset</button>
        <button class="danger" data-act="remove" data-node="${esc(n.id)}" ${n.connected ? "" : "disabled"}>E2 Removal</button>
      </div></div>
    <div class="grid grid-3">
      <div class="panel"><div class="panel-head"><h2>Identity</h2></div><div class="panel-body"><dl class="kv">
        <dt>Node type</dt><dd>${esc(i.type)}</dd><dt>PLMN</dt><dd>${esc(i.plmn)}</dd>
        <dt>NB ID</dt><dd class="mono">0x${hex(i.nb_id)} (${esc(i.nb_id_len)} bits)</dd>
        ${i.du_id != null ? `<dt>DU ID</dt><dd>${esc(i.du_id)}</dd>` : ""}${i.cu_up_id != null ? `<dt>CU-UP ID</dt><dd>${esc(i.cu_up_id)}</dd>` : ""}
        <dt>Peer</dt><dd class="mono">${esc(n.peer || "–")} (${esc(n.transport || "–")})</dd>
        <dt>Connected</dt><dd>${time(n.connected_at)} (${dur(Date.now() / 1000 - n.connected_at)})</dd>
        <dt>Last message</dt><dd>${ago(n.last_seen)}</dd>
      </dl></div></div>
      <div class="panel"><div class="panel-head"><h2>E2AP statistics</h2></div><div class="panel-body"><dl class="kv">
        <dt>Received</dt><dd>${fmtNum(n.stats.rx)}</dd><dt>Sent</dt><dd>${fmtNum(n.stats.tx)}</dd>
        <dt>Indications</dt><dd>${fmtNum(n.stats.indications)}</dd><dt>Errors</dt><dd>${fmtNum(n.stats.errors)}</dd>
        <dt>Subscriptions</dt><dd>${subs.length}</dd><dt>UEs</dt><dd>${ues.length}</dd></dl></div></div>
      <div class="panel"><div class="panel-head"><h2>E2 node components</h2></div><div class="panel-body flush">
        ${n.components.length ? `<table><thead><tr><th>Interface</th><th>Component ID</th></tr></thead><tbody>
          ${n.components.map((c) => `<tr><td>${esc((c.interface || "").toUpperCase())}</td><td class="mono">${esc(JSON.stringify(c.id))}</td></tr>`).join("")}</tbody></table>`
          : '<div class="empty">none</div>'}</div></div>
    </div>
    <div class="panel" style="margin-top:16px"><div class="panel-head"><h2>RAN functions &amp; service model capabilities</h2>
      <span class="muted">${n.ran_functions.length} function(s)</span></div>
      <div class="panel-body">${n.ran_functions.map((f) => ranFunction(f, n)).join("") || '<div class="empty">No RAN functions</div>'}</div></div>
    <div class="grid grid-2" style="margin-top:16px">
      <div class="panel"><div class="panel-head"><h2>Node KPIs (KPM)</h2>
        <div class="btns" style="align-items:center"><span class="muted">${n.metrics_ts ? "updated " + ago(n.metrics_ts) : "no node-level reports"}</span>
        ${exportButton("kpicsv", "data-node", n.id, state.nodeSamples[n.id] || [])}</div></div>
        <div class="panel-body flush">${metrics.length ? `<table><thead><tr><th>Metric</th><th class="num">Value</th><th>Trend</th></tr></thead><tbody>
          ${metrics.map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td class="num">${fmtNum(v, 2)}</td><td>${spark(`n:${n.id}:${k}`)}</td></tr>`).join("")}
          </tbody></table>` : '<div class="empty">No data</div>'}</div></div>
      <div class="panel"><div class="panel-head"><h2>UEs</h2></div><div class="panel-body flush table-wrap">${uesTable(ues, true)}</div></div>
    </div>
    <div class="panel" style="margin-top:16px"><div class="panel-head"><h2>Subscriptions</h2></div>
      <div class="panel-body flush table-wrap">${subsTable(subs)}</div></div>`;
  }

  function ranFunction(f, n) {
    const c = f.capabilities;
    const name = c && c.name ? c.name : {};
    let body;
    if (!c) body = `<div class="empty">Service model not recognised${f.error ? ": " + esc(f.error) : ""} (definition ${f.definition_len} bytes)</div>`;
    else if (f.service_model === "KPM") body = kpmCaps(c, f.id);
    else body = rcCaps(c, f.id, n);
    return `<div class="fn"><div class="fn-head">${smBadge(f.service_model)}
      <span class="t">RAN function ${f.id}${name.short_name ? " · " + esc(name.short_name) : ""}</span>
      <span class="muted">${esc(name.description || "")}</span>
      <span class="o">OID ${esc(f.oid)} · rev ${esc(f.revision)}${name.instance != null ? " · instance " + esc(name.instance) : ""}</span></div>
      <div class="fn-body">${body}</div></div>`;
  }

  function stylesTable(list, extraCols) {
    if (!list || !list.length) return '<div class="muted">none</div>';
    return `<table><thead><tr><th>Style</th><th>Name</th>${extraCols.map((c) => `<th>${c[0]}</th>`).join("")}</tr></thead><tbody>
      ${list.map((s) => `<tr><td>${esc(s.type)}</td><td>${esc(s.name)}</td>${extraCols.map((c) => `<td>${c[1](s)}</td>`).join("")}</tr>`).join("")}
      </tbody></table>`;
  }

  function kpmCaps(c, fid) {
    return `<h3>Event trigger styles</h3>${stylesTable(c.event_trigger_styles, [["Format", (s) => esc(s.format)]])}
      <h3>Report styles</h3>
      ${(c.report_styles || []).map((s) => `<div class="style-block"><div class="sh"><b>Style ${esc(s.type)}</b> ${esc(s.name)}
          <span class="fmt">action fmt ${esc(s.action_format)} · header fmt ${esc(s.header_format)} · message fmt ${esc(s.message_format)}</span>
          <span class="badge b-muted">${s.metrics.length} metrics</span></div>
        <div class="sb"><div class="chips">${s.metrics.map((m) => `<span class="chip" title="measID ${esc(m.id)}">${esc(m.name)}</span>`).join("")}</div></div></div>`).join("")
      || '<div class="muted">none</div>'}`;
  }

  function paramTree(params, key) {
    if (!params || !params.length) return "";
    return `<ul class="tree${key ? "" : " root"}">${params.map((p) => {
      const d = p.definition;
      return `<li><span class="pid">${esc(p.id)}</span>${esc(p.name)}${d ? ` <span class="badge b-muted">${esc(d.kind)}</span>${paramTree(d.params, true)}` : ""}</li>`;
    }).join("")}</ul>`;
  }

  function rcCaps(c, fid, n) {
    const canCtl = n && n.connected && state.ric && state.ric.dashboard_control;
    const ctlBtn = (s, a) => (canCtl ? `<div class="btns ctl-open"><button type="button" data-act="ctlopen" data-node="${esc(n.id)}"
        data-fid="${esc(fid)}" data-style="${esc(s.type)}" data-action="${esc(a.id)}"
        title="Build and send a RIC Control Request for this action">Send control…</button></div>` : "");
    const slot = (s, a) => (n && state.ctl && state.ctl.key === ctlKey(n.id, fid, s.type, a.id) ? "<div data-ctl-slot></div>" : "");
    const ctl = (c.control_styles || []).map((s) => `<div class="style-block"><div class="sh"><b>Style ${esc(s.type)}</b> ${esc(s.name)}
        <span class="fmt">header fmt ${esc(s.header_format)} · message fmt ${esc(s.message_format)} · outcome fmt ${esc(s.outcome_format)}</span>
        <span class="badge b-muted">${s.actions.length} actions</span></div>
      <div class="sb">${s.actions.map((a) => `<details class="action" data-k="rc${fid}-c${s.type}-${a.id}"><summary>Action ${esc(a.id)}: ${esc(a.name)} <span class="muted">(${a.params.length} params)</span></summary>
          ${paramTree(a.params) || '<div class="muted">no parameters</div>'}${ctlBtn(s, a)}${slot(s, a)}</details>`).join("") || '<div class="muted">no actions</div>'}
        ${s.outcome_params && s.outcome_params.length ? `<details data-k="rc${fid}-co${s.type}"><summary>Outcome parameters</summary>${paramTree(s.outcome_params)}</details>` : ""}
      </div></div>`).join("");
    const rep = (c.report_styles || []).map((s) => `<div class="style-block"><div class="sh"><b>Style ${esc(s.type)}</b> ${esc(s.name)}
        <span class="fmt">event trigger style ${esc(s.event_trigger_style)} · action fmt ${esc(s.action_format)} · header fmt ${esc(s.header_format)} · message fmt ${esc(s.message_format)}</span></div>
      <div class="sb">${paramTree(s.params) || '<span class="muted">no parameters</span>'}</div></div>`).join("");
    const ins = (c.insert_styles || []).map((s) => `<div class="style-block"><div class="sh"><b>Style ${esc(s.type)}</b> ${esc(s.name)}</div>
      <div class="sb">${s.indications.map((i) => `<details data-k="rc${fid}-i${s.type}-${i.id}"><summary>Indication ${esc(i.id)}: ${esc(i.name)}</summary>${paramTree(i.params)}</details>`).join("")}</div></div>`).join("");
    const pol = (c.policy_styles || []).map((s) => `<div class="style-block"><div class="sh"><b>Style ${esc(s.type)}</b> ${esc(s.name)}</div>
      <div class="sb">${s.actions.map((a) => `<details data-k="rc${fid}-p${s.type}-${a.id}"><summary>Action ${esc(a.id)}: ${esc(a.name)}</summary>${paramTree(a.params)}
        ${a.condition_params && a.condition_params.length ? "<h3>Conditions</h3>" + paramTree(a.condition_params) : ""}</details>`).join("")}</div></div>`).join("");
    return `<h3>Event trigger styles</h3>${stylesTable(c.event_trigger_styles, [["Format", (s) => esc(s.format)]])}
      ${c.ue_identification_parameters && c.ue_identification_parameters.length ? `<h3>UE identification parameters</h3>${paramTree(c.ue_identification_parameters)}` : ""}
      ${c.call_process_types && c.call_process_types.length ? `<h3>Call process types</h3>${c.call_process_types.map((t) => `<div>${esc(t.id)}: ${esc(t.name)} – ${t.breakpoints.map((b) => esc(b.name)).join(", ")}</div>`).join("")}` : ""}
      <h3>Control styles</h3>${ctl || '<div class="muted">none</div>'}
      <h3>Report styles</h3>${rep || '<div class="muted">none</div>'}
      <h3>Insert styles</h3>${ins || '<div class="muted">none</div>'}
      <h3>Policy styles</h3>${pol || '<div class="muted">none</div>'}`;
  }

  const UE_COLS = [["RSRP", "RSRP"], ["CQI", "CQI"], ["DRB.UEThpDl", "DL kbps"], ["DRB.UEThpUl", "UL kbps"], ["RRU.PrbUsedDl", "PRB DL"]];
  function uesTable(ues, compact) {
    if (!ues.length) return `<div class="empty">No UEs</div>`;
    return `<table><thead><tr><th>UE</th>${compact ? "" : "<th>E2 node</th>"}<th>Serving cell</th>
      ${UE_COLS.map((c) => `<th class="num">${c[1]}</th>`).join("")}<th>Last seen</th></tr></thead><tbody>
      ${ues.map((u) => `<tr class="clickable" data-href="#/ues/${encodeURIComponent(u.key)}"><td class="mono">${esc(u.key)}</td>
        ${compact ? "" : `<td class="mono"><a href="#/nodes/${encodeURIComponent(u.node_id)}">${esc(u.node_id)}</a></td>`}
        <td class="mono">${cellStr(u.cell)}</td>
        ${UE_COLS.map((c) => `<td class="num">${fmtNum(u.metrics[c[0]])}</td>`).join("")}
        <td>${ago(u.last_seen)}</td></tr>`).join("")}</tbody></table>`;
  }

  function renderUEs() {
    const f = state.ueFilter.toLowerCase();
    const ues = state.ues.filter((u) => (!state.ueNode || u.node_id === state.ueNode) &&
      (!f || u.key.toLowerCase().includes(f) || JSON.stringify(u.ue_id).toLowerCase().includes(f)));
    return `<div class="page-head"><div><h1>UEs</h1><div class="sub">UEs learned from E2SM-KPM and E2SM-RC reports</div></div>
      <div class="filters"><input id="ue-filter" placeholder="filter UEs…" value="${esc(state.ueFilter)}">
      <select id="ue-node"><option value="">all nodes</option>${state.nodes.map((n) => `<option ${n.id === state.ueNode ? "selected" : ""}>${esc(n.id)}</option>`).join("")}</select></div></div>
      <div class="panel table-wrap">${uesTable(ues)}</div>`;
  }

  function renderUE(key) {
    const u = state.ues.find((x) => x.key === key);
    if (!u) return `<a class="back" href="#/ues">← UEs</a><div class="panel"><div class="empty">UE ${esc(key)} is no longer known</div></div>`;
    const metrics = Object.entries(u.metrics || {});
    return `<a class="back" href="#/ues">← UEs</a>
      <div class="page-head"><div><h1 class="mono">${esc(u.key)}</h1><div class="sub">served by <a class="mono" href="#/nodes/${encodeURIComponent(u.node_id)}">${esc(u.node_id)}</a> · cell ${cellStr(u.cell)}</div></div></div>
      <div class="grid grid-2">
        <div class="panel"><div class="panel-head"><h2>Identity</h2></div><div class="panel-body"><dl class="kv">
          ${Object.entries(u.ue_id).map(([k, v]) => `<dt>${esc(k)}</dt><dd class="mono">${esc(typeof v === "object" ? JSON.stringify(v) : v)}</dd>`).join("")}
          <dt>First seen</dt><dd>${time(u.first_seen)}</dd><dt>Last seen</dt><dd>${ago(u.last_seen)}</dd>
          ${u.attrs.previous_node ? `<dt>Previous node</dt><dd class="mono">${esc(u.attrs.previous_node)}</dd>` : ""}</dl></div></div>
        <div class="panel"><div class="panel-head"><h2>KPM metrics</h2>
          <div class="btns" style="align-items:center"><span class="muted">${u.metrics_ts ? "updated " + ago(u.metrics_ts) : ""}</span>
          ${exportButton("uekpicsv", "data-ue", u.key, state.ueSamples[u.key] || [])}</div></div>
          <div class="panel-body flush">${metrics.length ? `<table><thead><tr><th>Metric</th><th class="num">Value</th><th>Trend</th></tr></thead><tbody>
          ${metrics.map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td class="num">${fmtNum(v, 2)}</td><td>${spark(`u:${u.key}:${k}`)}</td></tr>`).join("")}</tbody></table>`
          : '<div class="empty">No UE level KPM reports</div>'}</div></div>
      </div>
      ${Object.keys(u.rc_params || {}).length ? `<div class="panel" style="margin-top:16px"><div class="panel-head"><h2>RC reported RAN parameters</h2></div>
        <div class="panel-body"><pre class="json">${esc(JSON.stringify(u.rc_params, null, 2))}</pre></div></div>` : ""}`;
  }

  function subsTable(subs) {
    if (!subs.length) return `<div class="empty">No subscriptions</div>`;
    return `<table><thead><tr><th>Subscription</th><th>RAN function</th><th>Owner</th><th>Details</th><th>State</th>
      <th class="num">Indications</th><th>Last</th><th></th></tr></thead><tbody>
      ${subs.map((s) => {
        const d = s.description || {};
        const det = [d.style != null ? "style " + d.style : "", d.period_ms ? d.period_ms + " ms" : "",
          d.metrics ? d.metrics.length + " metrics" : ""].filter(Boolean).join(" · ");
        return `<tr><td class="mono">${esc(s.id)}</td><td>${smBadge(s.service_model)} #${esc(s.ran_function_id)}</td>
          <td>${esc(s.owner)}</td><td class="muted" title="${esc((d.metrics || []).join(", "))}">${esc(det)}</td>
          <td>${stateBadge(s.state)}</td><td class="num">${fmtNum(s.indications)}</td><td>${ago(s.last_indication)}</td>
          <td class="right"><button class="danger" data-act="unsub" data-id="${esc(s.id)}">Delete</button></td></tr>`;
      }).join("")}</tbody></table>`;
  }
  function renderSubs() {
    return `<div class="page-head"><div><h1>Subscriptions</h1><div class="sub">Active RIC subscriptions on all E2 nodes</div></div></div>
      <div class="panel table-wrap">${subsTable(state.subs)}</div>`;
  }

  function renderXApps() {
    const L = state.latency;
    return `<div class="page-head"><div><h1>xApps</h1><div class="sub">Embedded xApps (installed packages with a <code>uric.xapps</code> entry point, or given with <code>--xapp</code> / in the configuration file) and standalone xApps connected to the xApp interface</div></div>
      ${L && L.enabled ? `<div class="btns"><button data-act="latreset">Reset latency</button></div>` : ""}</div>
      <div class="grid grid-2">${state.xapps.map((x) => `<div class="panel">
        <div class="panel-head"><h2>${esc(x.name)}${x.version ? ` <span class="muted">v${esc(x.version)}</span>` : ""}</h2>${stateBadge(x.state)}</div>
        <div class="panel-body">
          <dl class="kv">
          ${x.version ? `<dt>Version</dt><dd>${esc(x.version)}</dd>` : ""}
          ${x.description ? `<dt>Description</dt><dd class="prose">${esc(x.description)}</dd>` : ""}
          <dt>Source</dt><dd>${esc(x.source)}</dd><dt>Spec</dt><dd class="mono">${esc(x.spec)}</dd>
          ${x.requestor_id != null ? `<dt>RIC requestor ID</dt><dd>${esc(x.requestor_id)}</dd>` : ""}
          ${x.started_at ? `<dt>Started</dt><dd>${time(x.started_at)}</dd>` : ""}
          <dt>Subscriptions</dt><dd>${x.subscriptions.length}</dd>
          ${x.error ? `<dt>Error</dt><dd style="color:var(--err)">${esc(x.error)}</dd>` : ""}</dl>
          ${Object.keys(x.config || {}).length ? `<details data-k="xc-${esc(x.name)}"><summary>Configuration</summary><pre class="json">${esc(JSON.stringify(x.config, null, 2))}</pre></details>` : ""}
          ${x.source !== "remote" && Object.keys(x.start_args || {}).length ? `<details data-k="xa-${esc(x.name)}"><summary>Start arguments</summary><pre class="json">${esc(JSON.stringify(x.start_args, null, 2))}</pre></details>` : ""}
          ${Object.keys(x.status || {}).length ? `<details data-k="xs-${esc(x.name)}" open><summary>Status ${x.status_ts ? `<span class="muted">(${ago(x.status_ts)})</span>` : ""}</summary><div class="copy-wrap">
            <button type="button" class="copy-btn" data-act="xcopy" data-name="${esc(x.name)}" title="Copy status to clipboard" aria-label="Copy the status of ${esc(x.name)} to the clipboard">
              <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="9" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M10.5 3.5V2.9A1.4 1.4 0 0 0 9.1 1.5H3.9A1.4 1.4 0 0 0 2.5 2.9v7.2a1.4 1.4 0 0 0 1.4 1.4h.6" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>Copy</button>
            <pre class="json">${esc(JSON.stringify(x.status, null, 2))}</pre></div></details>` : ""}
          ${xappLatency(x.name)}
          <div class="btns" style="margin-top:10px">
            ${x.source === "remote" ? (x.state === "running" ? `<button data-act="xstop" data-name="${esc(x.name)}">Disconnect</button>` : "")
              : x.state === "running" ? `<button data-act="xstop" data-name="${esc(x.name)}">Stop</button>`
              : `<button class="primary" data-act="xstart" data-name="${esc(x.name)}">Start</button>`}</div>
        </div></div>`).join("")}
      </div>`;
  }

  function eventRows(evs) {
    if (!evs.length) return `<div class="empty">No events yet</div>`;
    return evs.map((e) => `<div class="ev"><span class="ts">${time(e.ts)}</span><span>${evBadge(e.event)}</span>
      <span class="data">${esc(evSummary(e))}</span></div>`).join("");
  }
  function evBadge(e) {
    const cls = e.startsWith("node.dis") || e === "error" || e.endsWith("failed") ? "b-err"
      : e.startsWith("node") ? "b-ok" : e.startsWith("ue") ? "b-kpm" : e.startsWith("control") ? "b-rc" : "b-accent";
    return `<span class="badge ${cls}">${esc(e)}</span>`;
  }
  function evSummary(e) {
    const d = e.data || {};
    switch (e.event) {
      case "node.connected": case "node.updated": return `${d.id} (${(d.ran_functions || []).map((f) => f.id + ":" + f.service_model).join(", ")})`;
      case "node.disconnected": return d.id;
      case "ue.added": return `${d.key} on ${d.node_id}`;
      case "ue.removed": return `${d.key} from ${d.node_id} (${d.reason})`;
      case "subscription.created": case "subscription.deleted": case "subscription.failed":
        return `${d.id} owner=${d.owner} sm=${d.service_model}${d.error ? " error=" + d.error : ""}`;
      case "control": return `${d.owner} -> ${d.node_id}: ${d.success ? "ack" : "failure " + (d.cause || "")}`;
      case "xapp": return `${d.name}: ${d.state}${d.error ? " (" + d.error + ")" : ""}`;
      default: return JSON.stringify(d);
    }
  }
  function renderEvents() {
    const f = state.evFilter.toLowerCase();
    const evs = state.events.filter((e) => !f || e.event.includes(f) || evSummary(e).toLowerCase().includes(f));
    return `<div class="page-head"><div><h1>Events</h1><div class="sub">Live platform event stream</div></div>
      <div class="filters"><input id="ev-filter" placeholder="filter…" value="${esc(state.evFilter)}"></div></div>
      <div class="panel events">${eventRows(evs)}</div>`;
  }

  // ------------------------------------------------------------ ad-hoc E2SM-RC control
  // One panel at a time, for a (node, RAN function, style, action). Its DOM node lives in
  // ``state.ctl.el`` and is moved into each freshly rendered node page (see render()), so the
  // 2 s refresh never rebuilds it. The form model mirrors the action's RAN parameter tree:
  //   ELEMENT   {el: {inc, type, value, nbits, key}}
  //   STRUCTURE {st: {id: node}}
  //   LIST      {items: [{id: node}, ...]}
  // Paths are arrays of string IDs and numeric list indices, shown as "1[0].2.11" like the API.
  const CTL_TYPES = ["int", "real", "bool", "string", "octets", "bits"];
  const CTL_HINT = { int: "integer", real: "e.g. 2.5", string: "PrintableString", octets: "hex, e.g. 00f110", bits: "value" };
  const ctlKey = (node, fid, style, action) => `${node}|${fid}|${style}|${action}`;
  const ctlStoreKey = (c) => `uric.ctl.${c.node}.${c.style}.${c.action}`;
  const pathStr = (p) => p.reduce((s, x) => (typeof x === "number" ? `${s}[${x}]` : s ? `${s}.${x}` : String(x)), "");
  const parsePath = (s) => [...String(s || "").matchAll(/\[(\d+)\]|(\d+)/g)].map((m) => (m[1] != null ? Number(m[1]) : m[2]));

  function ctlModel(defs, saved) {
    const m = {};
    for (const d of defs || []) m[d.id] = ctlNode(d, saved && saved[d.id]);
    return m;
  }
  function ctlNode(d, sv) {
    const def = d.definition;
    if (!def) {
      const el = { inc: false, type: "int", value: "", nbits: "", key: false };
      if (sv && sv.el) for (const k of Object.keys(el)) if (k in sv.el) el[k] = sv.el[k];
      return { el };
    }
    if (def.kind === "list") {
      const items = sv && Array.isArray(sv.items) && sv.items.length ? sv.items : [null];
      return { items: items.map((it) => ctlModel(def.params, it)) };
    }
    return { st: ctlModel(def.params, sv && sv.st) };
  }
  // definition + model node at ``path``
  function ctlResolve(c, path) {
    let defs = c.defs, map = c.form.params, def = null, node = null;
    for (const s of path) {
      if (typeof s === "number") { map = node.items[s]; defs = def.definition.params; def = null; node = map; continue; }
      if (node && node.st) { map = node.st; defs = def.definition.params; }
      def = (defs || []).find((d) => String(d.id) === s);
      node = map[s];
    }
    return { def, node };
  }

  function ctlTreeHtml(defs, map, path) {
    if (!defs || !defs.length) return path.length ? "" : '<div class="muted">The node advertises no RAN parameters for this action.</div>';
    return defs.map((d) => ctlNodeHtml(d, map[d.id], [...path, String(d.id)])).join("");
  }
  function ctlNodeHtml(d, node, path) {
    const p = esc(JSON.stringify(path));
    const label = `<span class="pid">${esc(d.id)}</span><span class="ctl-name">${esc(d.name || "")}</span>`;
    if (node.el) {
      const e = node.el;
      const value = e.type === "bool"
        ? `<select data-f="value" data-p="${p}" aria-label="value of ${esc(d.name)}">${["true", "false"].map((v) =>
          `<option ${String(e.value) === v ? "selected" : ""}>${v}</option>`).join("")}</select>`
        : `<input data-f="value" data-p="${p}" value="${esc(e.value)}" placeholder="${esc(CTL_HINT[e.type] || "")}"
            spellcheck="false" aria-label="value of ${esc(d.name)}" ${/int|real|bits/.test(e.type) ? 'inputmode="decimal"' : ""}>`;
      return `<div class="ctl-el${e.inc ? "" : " off"}" data-pp="${p}">
        <label class="ctl-inc" title="Include this ELEMENT in the control message"><input type="checkbox" data-f="inc" data-p="${p}" ${e.inc ? "checked" : ""}>${label}</label>
        <select data-f="type" data-p="${p}" aria-label="value type of ${esc(d.name)}">${CTL_TYPES.map((t) => `<option ${t === e.type ? "selected" : ""}>${t}</option>`).join("")}</select>
        <span class="ctl-val">${value}${e.type === "bits" ? `<input class="ctl-nbits" data-f="nbits" data-p="${p}" value="${esc(e.nbits)}" placeholder="nbits" inputmode="numeric" aria-label="number of bits">` : ""}</span>
        <label class="ctl-key" title="Key flag (ranP-Choice-ElementTrue)"><input type="checkbox" data-f="key" data-p="${p}" ${e.key ? "checked" : ""}>key</label>
      </div>`;
    }
    if (node.items) {
      return `<fieldset class="ctl-list" data-pp="${p}"><legend>${label} <span class="badge b-muted">list</span></legend>
        ${node.items.map((it, i) => `<div class="ctl-item" data-pp="${esc(JSON.stringify([...path, i]))}"><div class="ctl-item-head"><span class="muted">item ${i}</span>
          <button type="button" class="ctl-mini" data-ctl="rm" data-p="${esc(JSON.stringify([...path, i]))}" ${node.items.length < 2 ? "disabled" : ""}>remove</button></div>
          ${ctlTreeHtml(d.definition.params, it, [...path, i])}</div>`).join("")}
        <button type="button" class="ctl-mini" data-ctl="add" data-p="${p}">+ add item</button></fieldset>`;
    }
    return `<fieldset class="ctl-struct" data-pp="${p}"><legend>${label} <span class="badge b-muted">structure</span></legend>
      ${ctlTreeHtml(d.definition.params, node.st, path)}</fieldset>`;
  }

  // client side validation; returns {value, nbits} or {msg}
  function ctlElement(e) {
    const raw = e.value == null ? "" : String(e.value), v = raw.trim();
    switch (e.type) {
      case "int":
        if (!/^[+-]?\d+$/.test(v)) return { msg: "expected an integer" };
        return { value: Number.isSafeInteger(Number(v)) ? Number(v) : v.replace(/^\+/, "") };  // big values as decimal strings
      case "real":
        if (v === "" || !isFinite(Number(v))) return { msg: "expected a real number" };
        return { value: Number(v) };
      case "bool":
        if (v !== "true" && v !== "false") return { msg: "expected true or false" };
        return { value: v === "true" };
      case "string":
        if (raw === "") return { msg: "empty value" };
        if (!/^[A-Za-z0-9 '()+,\-./:=?]*$/.test(raw)) return { msg: "PrintableString allows A-Z a-z 0-9 space ' ( ) + , - . / : = ?" };
        return { value: raw };
      case "octets": {
        const h = v.replace(/[\s:]/g, "").replace(/^0x/i, "");
        if (!h || h.length % 2 || !/^[0-9a-fA-F]+$/.test(h)) return { msg: "expected hex octets, e.g. 00f110" };
        return { value: h.toLowerCase() };
      }
      case "bits": {
        const nb = String(e.nbits == null ? "" : e.nbits).trim();
        if (!/^\d+$/.test(v)) return { msg: "bit string value must be a non-negative integer" };
        if (!/^\d+$/.test(nb) || Number(nb) < 1) return { msg: "nbits must be an integer >= 1" };
        if (BigInt(v) >= (1n << BigInt(nb))) return { msg: `value does not fit in ${nb} bits` };
        return { value: Number.isSafeInteger(Number(v)) ? Number(v) : v, nbits: Number(nb) };
      }
    }
    return { msg: "unknown type" };
  }
  function ctlCollect(defs, map, path, errs) {
    const out = {};
    for (const d of defs || []) {
      const v = ctlCollectNode(d, map[d.id], [...path, String(d.id)], errs);
      if (v) out[d.id] = v;
    }
    return Object.keys(out).length ? out : null;
  }
  function ctlCollectNode(d, node, path, errs) {
    if (node.el) {
      const e = node.el;
      if (!e.inc) return null;
      const r = ctlElement(e);
      if (r.msg) { errs.push({ path, msg: r.msg }); return null; }
      const o = { type: e.type, value: r.value };
      if (e.type === "bits") o.nbits = r.nbits;
      if (e.key) o.key = true;
      return o;
    }
    if (node.items) {
      const items = node.items.map((it, i) => ctlCollect(d.definition.params, it, [...path, i], errs));
      if (!items.some(Boolean)) return null;
      items.forEach((it, i) => { if (!it) errs.push({ path: [...path, i], msg: "list item has no included parameter (remove it)" }); });
      return { list: items.map((it) => it || {}) };
    }
    const st = ctlCollect(d.definition.params, node.st, path, errs);
    return st ? { structure: st } : null;
  }
  // typed tree (API format) -> form model. Nodes that do not fit the definition (unknown ID, or a
  // different STRUCTURE / LIST / ELEMENT shape) are returned as [{path, node, why}]
  const typedKind = (t) => (t.structure ? "STRUCTURE" : t.list ? "LIST" : "ELEMENT");
  const modelKind = (n) => (n.st ? "STRUCTURE" : n.items ? "LIST" : "ELEMENT");
  function ctlApply(defs, map, typed, path, missed) {
    path = path || [];
    missed = missed || [];
    for (const [id, t] of Object.entries(typed || {})) {
      const p = [...path, id];
      const d = (defs || []).find((x) => String(x.id) === id);
      const node = d && map[d.id];
      if (!node) { missed.push({ path: p, node: t, why: "not in the node's definition" }); continue; }
      if (t.structure && node.st) ctlApply(d.definition.params, node.st, t.structure, p, missed);
      else if (t.list && node.items) {
        node.items = t.list.map(() => ctlModel(d.definition.params, null));
        t.list.forEach((it, i) => ctlApply(d.definition.params, node.items[i], it, [...p, i], missed));
      } else if (node.el && "type" in t) {
        Object.assign(node.el, { inc: true, type: t.type || "int", value: t.value == null ? "" : String(t.value),
          nbits: t.nbits == null ? "" : String(t.nbits), key: !!t.key });
      } else {
        missed.push({ path: p, node: t, why: `the node advertises ${d.name || id} as ${modelKind(node)}, the example has a ${typedKind(t)}` });
      }
    }
    return missed;
  }
  // put a typed node at ``path`` (IDs and list indices) inside a typed tree, creating the parents
  function ctlPlace(tree, path, node) {
    let cur = tree;
    for (let i = 0; i < path.length; i++) {
      const s = path[i], nx = path[i + 1];
      if (i === path.length - 1) { cur[s] = node; return; }
      if (typeof nx === "number") {
        const l = cur[s] || (cur[s] = { list: [] });
        while (l.list.length <= nx) l.list.push({});
        cur = l.list[nx];
        i++;
      } else {
        cur = (cur[s] || (cur[s] = { structure: {} })).structure;
      }
    }
  }
  // merge typed tree ``extra`` into ``base`` (in place)
  function ctlMerge(base, extra, path, errs) {
    for (const [id, t] of Object.entries(extra)) {
      const p = [...path, id], b = base[id];
      if (!t || typeof t !== "object") { errs.push({ path: "extra", msg: `${pathStr(p)}: expected an object` }); continue; }
      if (b === undefined) base[id] = t;
      else if (b.structure && t.structure) ctlMerge(b.structure, t.structure, p, errs);
      else if (b.list && Array.isArray(t.list)) {
        t.list.forEach((it, i) => {
          if (!it || !Object.keys(it).length) return;
          if (b.list[i]) ctlMerge(b.list[i], it, [...p, i], errs); else b.list[i] = it;
        });
      } else errs.push({ path: "extra", msg: `${pathStr(p)} is set both in the form and in the extra parameters` });
    }
  }

  function ctlBody(c, errs) {
    const f = c.form;
    const params = ctlCollect(c.defs, f.params, [], errs) || {};
    if (String(f.extra || "").trim()) {
      let extra = null;
      try { extra = JSON.parse(f.extra); } catch (e) { errs.push({ path: "extra", msg: `invalid JSON (${e.message})` }); }
      if (extra !== null && (typeof extra !== "object" || Array.isArray(extra))) errs.push({ path: "extra", msg: "expected an object {id: node}" });
      else if (extra) ctlMerge(params, extra, [], errs);
    }
    if (!Object.keys(params).length && !errs.length) errs.push({ path: [], msg: "include at least one RAN parameter" });
    let ue = f.ue;
    if (ue === "__raw__") {
      if (!/^\d+$/.test(String(f.rawUe).trim())) errs.push({ path: "ue", msg: "the raw UE ID must be a non-negative integer" });
      ue = Number(f.rawUe);
    } else if (!ue) errs.push({ path: "ue", msg: "pick a UE" });
    const body = { ran_function_id: c.fid, ue, style: c.style, action: c.action, params, ack: !!f.ack };
    if (f.decision) body.decision = f.decision;
    if (f.strict) body.strict = true;
    return body;
  }

  function ctlUeOptions(c) {
    const ues = state.ues.filter((u) => u.node_id === c.node);
    const cur = c.form.ue;
    const opts = ues.map((u) => `<option value="${esc(u.key)}" ${u.key === cur ? "selected" : ""}>${esc(u.key)} · ${esc(u.ue_id.type || "")} · ${cellStr(u.cell)}</option>`);
    if (cur && cur !== "__raw__" && !ues.some((u) => u.key === cur)) opts.push(`<option value="${esc(cur)}" selected>${esc(cur)} (not in the registry)</option>`);
    opts.push(`<option value="__raw__" ${cur === "__raw__" ? "selected" : ""}>raw integer UE ID…</option>`);
    return opts.join("");
  }
  // keep the UE list current without rebuilding the panel
  function ctlSyncUes(c) {
    const sel = c.el.querySelector('select[data-f="ue"]');
    if (!sel || document.activeElement === sel) return;
    const html = ctlUeOptions(c);
    if (sel.dataset.sig !== html) { sel.innerHTML = html; sel.dataset.sig = html; }
  }

  function ctlOpen(nodeId, fid, style, action) {
    const n = state.nodes.find((x) => x.id === nodeId);
    const f = n && n.ran_functions.find((x) => x.id === fid);
    const s = f && f.capabilities && (f.capabilities.control_styles || []).find((x) => x.type === style);
    const a = s && s.actions.find((x) => x.id === action);
    if (!a) { toast("Unknown control action", true); return; }
    const key = ctlKey(nodeId, fid, style, action);
    if (state.ctl && state.ctl.key === key) { state.ctl.el.scrollIntoView({ block: "nearest", behavior: "smooth" }); return; }
    const c = { key, node: nodeId, fid, style, action, name: a.name, styleName: s.name, defs: a.params || [] };
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(ctlStoreKey(c)) || "null"); } catch (e) { saved = null; }
    c.form = { ue: "", rawUe: "", decision: "", ack: true, strict: false, extra: "" };
    if (saved && typeof saved === "object") for (const k of Object.keys(c.form)) if (k in saved) c.form[k] = saved[k];
    try { c.form.params = ctlModel(c.defs, saved && saved.params); } catch (e) { c.form.params = ctlModel(c.defs, null); }
    if (!c.form.ue) {
      const first = state.ues.find((u) => u.node_id === nodeId);
      c.form.ue = first ? first.key : "__raw__";
    }
    c.el = document.createElement("div");
    c.el.className = "ctl-panel";
    ctlBuild(c);
    ctlBind(c);
    if (state.ctl) state.ctl.el.remove();
    state.ctl = c;
    render();
    const d = c.el.closest("details");
    if (d) d.open = true;
    c.el.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function ctlBuild(c) {
    const f = c.form;
    const tpl = (state.rcTemplates || {})[`${c.style}/${c.action}`];
    c.el.innerHTML = `
      <div class="ctl-head"><div><b>RIC Control Request</b> · style ${esc(c.style)} / action ${esc(c.action)} · ${esc(c.name)}
          <div class="muted">${esc(c.node)} · RAN function ${esc(c.fid)} · control header / message format 1</div></div>
        <div class="btns">${tpl ? `<button type="button" data-ctl="fill" title="Fill the form with an example built by the uric codec">Fill example</button>` : ""}
          <button type="button" data-ctl="clear">Clear</button><button type="button" data-ctl="close" aria-label="Close the control panel">Close</button></div></div>
      <div class="ctl-opts">
        <label>UE <select data-f="ue">${ctlUeOptions(c)}</select></label>
        <input data-f="rawUe" value="${esc(f.rawUe)}" placeholder="raw integer UE ID" inputmode="numeric" aria-label="raw integer UE ID" ${f.ue === "__raw__" ? "" : "hidden"}>
        <label>Decision <select data-f="decision">${["", "accept", "reject"].map((v) => `<option value="${v}" ${f.decision === v ? "selected" : ""}>${v || "(none)"}</option>`).join("")}</select></label>
        <label class="ctl-check"><input type="checkbox" data-f="ack" ${f.ack ? "checked" : ""}>request ack</label>
        <label class="ctl-check" title="Reject IDs or shapes that are not in the node's action definition (otherwise: warnings)"><input type="checkbox" data-f="strict" ${f.strict ? "checked" : ""}>strict</label>
      </div>
      <div class="muted ctl-help">RAN function definitions give no value type: pick one for each included ELEMENT. Only ticked ELEMENTs are sent.</div>
      <div class="ctl-tree">${ctlTreeHtml(c.defs, f.params, [])}</div>
      <div class="ctl-warn ctl-fillnote" hidden></div>
      <details class="ctl-extra" ${String(f.extra || "").trim() ? "open" : ""}><summary>Parameters outside the node's definition
          <span class="muted">(typed JSON, merged into the request; the RIC answers with warnings)</span></summary>
        <textarea data-f="extra" rows="6" spellcheck="false" aria-label="Parameters outside the node's definition, typed JSON"
          placeholder='{"99": {"type": "int", "value": 1}}'>${esc(f.extra || "")}</textarea></details>
      <div class="ctl-errors" role="alert" hidden></div>
      <div class="btns ctl-actions">
        <button type="button" data-ctl="preview" title="Encode and decode without sending">Preview</button>
        <button type="button" class="primary" data-ctl="send">Send</button>
        <button type="button" data-ctl="json" title="Copy the REST request body">Copy as JSON</button>
        <button type="button" data-ctl="curl" title="Copy a curl command that sends this control">Copy as curl</button>
      </div>
      <div class="ctl-result" aria-live="polite"></div>`;
    const sel = c.el.querySelector('select[data-f="ue"]');
    sel.dataset.sig = sel.innerHTML;
  }

  function ctlRedrawTree(c) {
    c.el.querySelector(".ctl-tree").innerHTML = ctlTreeHtml(c.defs, c.form.params, []);
  }
  let ctlSaveTimer = null;
  function ctlSave(c) {
    clearTimeout(ctlSaveTimer);
    ctlSaveTimer = setTimeout(() => {
      try { localStorage.setItem(ctlStoreKey(c), JSON.stringify(c.form)); } catch (e) { /* storage full or disabled */ }
    }, 300);
  }

  function ctlBind(c) {
    const onField = (ev) => {
      const t = ev.target, fld = t.dataset && t.dataset.f;
      if (!fld) return;
      // selects and checkboxes are handled on "change", text inputs on "input"
      if (ev.type === "input" && (t.tagName === "SELECT" || t.type === "checkbox")) return;
      const val = t.type === "checkbox" ? t.checked : t.value;
      if (!t.dataset.p) {
        c.form[fld] = val;
        if (fld === "ue") c.el.querySelector('[data-f="rawUe"]').hidden = val !== "__raw__";
        t.classList.remove("bad");
        ctlSave(c);
        return;
      }
      const { node } = ctlResolve(c, JSON.parse(t.dataset.p));
      if (!node || !node.el) return;
      const e = node.el;
      e[fld] = val;
      if (fld !== "inc" && !e.inc) e.inc = true;  // editing an ELEMENT includes it
      if (fld === "type") {
        if (val === "bool" && e.value !== "true" && e.value !== "false") e.value = "true";
        if (val !== "bool" && (e.value === "true" || e.value === "false")) e.value = "";
        ctlRedrawTree(c);
      } else {
        const row = t.closest(".ctl-el");
        if (row) {
          row.classList.toggle("off", !e.inc);
          row.classList.remove("bad");
          row.querySelector('[data-f="inc"]').checked = e.inc;
        }
      }
      ctlSave(c);
    };
    c.el.addEventListener("input", onField);
    c.el.addEventListener("change", onField);
    c.el.addEventListener("click", (ev) => {
      const b = ev.target.closest("button[data-ctl]");
      if (b && c.el.contains(b)) ctlAction(c, b);
    });
  }

  function ctlSetExtra(c, text) {
    c.form.extra = text;
    const ta = c.el.querySelector('textarea[data-f="extra"]');
    ta.value = text;
    if (text) ta.closest("details").open = true;
  }
  function ctlFillNote(c, missed) {
    const note = c.el.querySelector(".ctl-fillnote");
    note.hidden = !missed.length;
    note.innerHTML = missed.length ? `<b>The example does not fully match this node's definition of the action.</b>
      These parts were moved to <i>Parameters outside the node's definition</i> and are sent as they are
      (the RIC answers with warnings; check "strict" to refuse them):
      ${missed.map((m) => `<div><span class="mono">${esc(pathStr(m.path))}</span>: ${esc(m.why)}</div>`).join("")}` : "";
  }

  function ctlShowErrors(c, errs) {
    c.el.querySelectorAll(".bad").forEach((x) => x.classList.remove("bad"));
    const box = c.el.querySelector(".ctl-errors");
    box.hidden = !errs.length;
    const label = (p) => (p === "ue" ? "UE" : p === "extra" ? "Parameters outside the definition" : esc(pathStr(p) || "params"));
    box.innerHTML = errs.map((e) => `<div>${label(e.path)}: ${esc(e.msg)}</div>`).join("");
    for (const e of errs) {
      let el = null;
      if (e.path === "ue") el = c.el.querySelector(c.form.ue === "__raw__" ? '[data-f="rawUe"]' : 'select[data-f="ue"]');
      else if (e.path === "extra") el = c.el.querySelector('textarea[data-f="extra"]');
      else if (e.path.length) {
        const k = JSON.stringify(e.path);
        el = [...c.el.querySelectorAll("[data-pp]")].find((x) => x.dataset.pp === k);
      }
      if (el) el.classList.add("bad");
    }
    const first = c.el.querySelector(".bad");
    if (first) first.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  async function ctlPost(path, body) {
    const r = await fetch("api/" + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await r.json().catch(() => ({ error: r.statusText }));
    return { ok: r.ok, status: r.status, data };
  }

  function ctlResultHtml(r) {
    const badge = !r.sent ? '<span class="badge b-accent">preview · not sent</span>'
      : !r.ack ? '<span class="badge b-ok">sent · no ack requested</span>'
        : r.success ? '<span class="badge b-ok">RIC Control Acknowledge</span>' : '<span class="badge b-err">RIC Control Failure</span>';
    const facts = [
      r.cause ? `cause <b>${esc(r.cause)}</b>` : "",
      r.elapsed_ms != null ? `RTT <b>${ms(r.elapsed_ms)}</b> ms` : "",
      `UE <span class="mono">${esc(r.ue_key)}</span>`,
      `header ${r.header_len} B · message ${r.message_len} B`,
    ].filter(Boolean).join(" · ");
    const warn = (r.warnings || []).length ? `<div class="ctl-warn"><b>Not in the node's action definition</b> (sent anyway, use "strict" to refuse):
      ${r.warnings.map((w) => `<div class="mono">${esc(w)}</div>`).join("")}</div>` : "";
    const outcome = r.sent && (r.outcome_params || r.outcome) ? `<div class="ctl-sub">Decoded outcome</div>
      <pre class="json">${esc(JSON.stringify(r.outcome_params || r.outcome, null, 2))}</pre>` : "";
    return `<div class="ctl-res-head">${badge}<span class="muted">${facts}</span><span class="muted ctl-time">${new Date().toLocaleTimeString()}</span></div>
      ${warn}${outcome}
      <div class="ctl-sub">On the wire (APER)</div>
      <pre class="json ctl-hex">RICcontrolHeader  ${esc(r.header_hex)}\nRICcontrolMessage ${esc(r.message_hex)}</pre>
      <div class="ctl-sub">Decoded header and message</div>
      <pre class="json">${esc(JSON.stringify({ header: r.header, message: r.message }, null, 2))}</pre>`;
  }

  function ctlCurl(c, body) {
    const base = location.origin + location.pathname.replace(/[^/]*$/, "");
    const q = (s) => `'${s.replace(/'/g, "'\\''")}'`;
    return `curl -sS -X POST -H 'Content-Type: application/json' \\\n  --data ${q(JSON.stringify(body))} \\\n  ${q(`${base}api/nodes/${encodeURIComponent(c.node)}/control`)}`;
  }

  async function ctlAction(c, b) {
    const what = b.dataset.ctl;
    if (what === "close") {
      c.el.remove();
      if (state.ctl === c) state.ctl = null;
      render();
      return;
    }
    if (what === "add" || what === "rm") {
      const path = JSON.parse(b.dataset.p);
      if (what === "add") {
        const { def, node } = ctlResolve(c, path);
        node.items.push(ctlModel(def.definition.params, null));
      } else {
        const { node } = ctlResolve(c, path.slice(0, -1));
        node.items.splice(path[path.length - 1], 1);
      }
      ctlRedrawTree(c);
      ctlSave(c);
      return;
    }
    if (what === "clear") {
      c.form.params = ctlModel(c.defs, null);
      ctlSetExtra(c, "");
      ctlFillNote(c, []);
      ctlRedrawTree(c);
      ctlShowErrors(c, []);
      c.el.querySelector(".ctl-result").innerHTML = "";
      ctlSave(c);
      return;
    }
    if (what === "fill") {
      const raw = String(c.form.rawUe).trim();
      const ue = c.form.ue === "__raw__"
        ? state.ues.find((u) => u.node_id === c.node && u.key.split(":").pop() === raw) || state.ues.find((u) => u.key.split(":").pop() === raw)
        : state.ues.find((u) => u.key === c.form.ue);
      const here = ue && ue.cell ? ue.cell.nci : null;
      // handover example: a cell of another UE (other than the current serving cell), else the serving cell
      const other = state.ues.map((u) => u.cell).find((x) => x && x.type === "nr" && x.nci !== here);
      const nci = other ? other.nci : here != null ? here : 1;
      try {
        const t = (await api(`rc/templates?plmn=${encodeURIComponent((state.ric && state.ric.plmn) || "")}&nci=${nci}`))[`${c.style}/${c.action}`];
        c.form.params = ctlModel(c.defs, null);
        const missed = ctlApply(c.defs, c.form.params, t.params);
        // parts of the example that the node's (often incomplete) definition cannot hold are kept as
        // extra typed JSON: they are still sent, and the RIC reports them as warnings
        const extra = {};
        for (const m of missed) ctlPlace(extra, m.path, m.node);
        ctlSetExtra(c, missed.length ? JSON.stringify(extra, null, 2) : "");
        ctlFillNote(c, missed);
        ctlRedrawTree(c);
        ctlShowErrors(c, []);
        ctlSave(c);
        toast(`Example filled (${Object.entries(t.inputs).map(([k, v]) => `${k}=${v}`).join(", ")})` +
          (missed.length ? ` – ${missed.length} part(s) do not match this node's definition, see the panel` : ""));
      } catch (e) { toast(e.message, true); }
      return;
    }
    const errs = [];
    const body = ctlBody(c, errs);
    ctlShowErrors(c, errs);
    if (errs.length) return;
    if (what === "json" || what === "curl") {
      try {
        await copyText(what === "json" ? JSON.stringify(body, null, 2) : ctlCurl(c, body));
        toast(what === "json" ? "Request body copied to the clipboard" : "curl command copied to the clipboard");
      } catch (e) { toast(`Copy failed: ${e.message}`, true); }
      return;
    }
    const send = what === "send";
    if (send && !confirm(`Send a RIC Control Request (style ${c.style} / action ${c.action}, ${c.name}) to UE ${body.ue} on ${c.node}?`)) return;
    const res = c.el.querySelector(".ctl-result");
    c.el.querySelectorAll(".ctl-actions button").forEach((x) => { x.disabled = true; });
    try {
      const r = await ctlPost(`nodes/${encodeURIComponent(c.node)}/control${send ? "" : "/preview"}`, body);
      if (!r.ok) {
        res.innerHTML = `<div class="ctl-res-head"><span class="badge b-err">HTTP ${r.status}</span><span>${esc(r.data.error || "request failed")}</span></div>
          ${(r.data.warnings || []).map((w) => `<div class="mono muted">${esc(w)}</div>`).join("")}`;
        if (r.data.path != null && r.data.path !== "") ctlShowErrors(c, [{ path: parsePath(r.data.path), msg: r.data.error }]);
        return;
      }
      res.innerHTML = ctlResultHtml(r.data);
      if (send) toast(r.data.success ? `Control acknowledged by ${c.node}` : `Control refused: ${r.data.cause || "failure"}`, !r.data.success);
    } catch (e) {
      res.innerHTML = `<div class="ctl-res-head"><span class="badge b-err">error</span><span>${esc(e.message)}</span></div>`;
    } finally {
      c.el.querySelectorAll(".ctl-actions button").forEach((x) => { x.disabled = false; });
      if (send) scheduleRefresh();
    }
  }

  // ------------------------------------------------------------ actions
  function bind() {
    view.querySelectorAll("[data-href]").forEach((el) => el.addEventListener("click", (ev) => {
      if (ev.target.closest("a,button")) return;
      location.hash = el.dataset.href;
    }));
    const uf = document.getElementById("ue-filter");
    if (uf) uf.addEventListener("input", () => { state.ueFilter = uf.value; render(true); const e = document.getElementById("ue-filter"); e.focus(); e.setSelectionRange(e.value.length, e.value.length); });
    const un = document.getElementById("ue-node");
    if (un) un.addEventListener("change", () => { state.ueNode = un.value; render(true); });
    const ef = document.getElementById("ev-filter");
    if (ef) ef.addEventListener("input", () => { state.evFilter = ef.value; render(true); const e = document.getElementById("ev-filter"); e.focus(); e.setSelectionRange(e.value.length, e.value.length); });
    view.querySelectorAll("button[data-act]").forEach((b) => b.addEventListener("click", () => act(b)));
  }

  async function copyText(text) {
    // The Clipboard API needs a secure context (https or localhost) and may be refused by the
    // browser (permissions, embedded webviews): fall back to execCommand("copy") in both cases.
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (e) { /* fall back below */ }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      if (!document.execCommand("copy")) throw new Error("the browser refused to copy");
    } finally {
      document.body.removeChild(ta);
    }
  }

  async function act(b) {
    const a = b.dataset.act;
    if (a === "ctlopen") {
      ctlOpen(b.dataset.node, Number(b.dataset.fid), Number(b.dataset.style), Number(b.dataset.action));
      return;
    }
    if (a === "kpicsv") {
      const node = b.dataset.node;
      const samples = state.nodeSamples[node] || [];
      if (!samples.length) { toast("No node KPIs to export yet", true); return; }
      downloadFile(`${node}-kpis-${fileStamp()}.csv`, kpisCsv(samples, { node_id: node }), "text/csv;charset=utf-8");
      toast(`Exported ${samples.length} KPM report(s) of ${node}`);
      return;
    }
    if (a === "uekpicsv") {
      const ue = b.dataset.ue;
      const samples = state.ueSamples[ue] || [];
      if (!samples.length) { toast("No UE KPM metrics to export yet", true); return; }
      // UE keys contain ":" (e.g. "gNB-UEID:7"), which is not allowed in file names on every OS
      const fname = `${ue.replace(/[^A-Za-z0-9._-]+/g, "_")}-kpis-${fileStamp()}.csv`;
      downloadFile(fname, kpisCsv(samples, { ue_key: ue, node_id: (smp) => smp.extra.node_id }),
        "text/csv;charset=utf-8");
      toast(`Exported ${samples.length} KPM report(s) of UE ${ue}`);
      return;
    }
    if (a === "xcopy") {
      const x = state.xapps.find((y) => y.name === b.dataset.name);
      try {
        await copyText(JSON.stringify((x && x.status) || {}, null, 2));
        toast(`Status of ${b.dataset.name} copied to the clipboard`);
      } catch (e) {
        toast(`Copy failed: ${e.message}`, true);
      }
      return;
    }
    b.disabled = true;
    try {
      if (a === "unsub") {
        const [node, req] = splitSub(b.dataset.id);
        await api(`subscriptions/${encodeURIComponent(node)}/${req}`, { method: "DELETE" });
        toast("Subscription deleted");
      } else if (a === "xstart") {
        const r = await api(`xapps/${encodeURIComponent(b.dataset.name)}/start`, { method: "POST", body: "{}" });
        toast(r.state === "running" ? `${r.name} started` : `${r.name}: ${r.error}`, r.state !== "running");
      } else if (a === "latreset") {
        await api("latency/reset", { method: "POST" });
        state.latency = await api("latency").catch(() => false);
        toast("Latency statistics reset");
        render();
      } else if (a === "xstop") {
        await api(`xapps/${encodeURIComponent(b.dataset.name)}/stop`, { method: "POST" });
        toast(`${b.dataset.name} stopped`);
      } else if (a === "query" || a === "reset" || a === "remove") {
        if (a !== "query" && !confirm(`${a === "reset" ? "Reset" : "Remove"} E2 node ${b.dataset.node}?`)) return;
        const r = await api(`nodes/${encodeURIComponent(b.dataset.node)}/${a}`, { method: "POST" });
        toast(a === "query" ? `Service query answered with ${r.response}` : `E2 ${a} done`);
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      b.disabled = false;
      scheduleRefresh();
    }
  }
  function splitSub(id) {
    const i = id.lastIndexOf("/");
    return [id.slice(0, i), id.slice(i + 1)];
  }

  // ------------------------------------------------------------ theme (auto / light / dark)
  const THEME_KEY = "uric.theme";
  function savedTheme() {
    try {
      const t = localStorage.getItem(THEME_KEY);
      return t === "light" || t === "dark" ? t : "auto";
    } catch (e) { return "auto"; }
  }
  function applyTheme(choice) {
    if (choice === "light" || choice === "dark") document.documentElement.setAttribute("data-theme", choice);
    else document.documentElement.removeAttribute("data-theme");   // auto: follow prefers-color-scheme
    document.querySelectorAll("#theme-toggle [data-theme-choice]").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.themeChoice === choice)));
  }
  function initTheme() {
    applyTheme(savedTheme());
    document.querySelectorAll("#theme-toggle [data-theme-choice]").forEach((b) => b.addEventListener("click", () => {
      const choice = b.dataset.themeChoice;
      try {
        if (choice === "auto") localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, choice);
      } catch (e) { /* not persisted, still applied for this page */ }
      applyTheme(choice);
    }));
  }

  // ------------------------------------------------------------ boot
  async function boot() {
    initTheme();
    try { state.events = (await api("events/history?limit=300")).reverse(); } catch (e) { /* ignore */ }
    await refresh();
    connectEvents();
    setInterval(refresh, 2000);
  }
  boot();
})();
