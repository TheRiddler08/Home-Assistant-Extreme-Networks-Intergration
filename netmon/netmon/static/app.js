"use strict";
// netmon dashboard. Reads /api/state every 10 s and /api/history every minute; changes nothing.
(() => {
  const SVGNS = "http://www.w3.org/2000/svg";
  const $ = (id) => document.getElementById(id);
  const tip = $("tooltip");
  let range = "24h";
  let state = null;
  let history = null;
  const KIND_LETTER = { internet: "WAN", router: "R", switch: "SW", ap: "AP", server: "S", proxmox: "PVE", ha: "HA", gatekeeper: "GK", ups: "UPS", other: "?" };

  // ---------------------------------------------------------------- small helpers
  // Inline styles go through the CSSOM: the page's CSP refuses style attributes.
  function setStyle(e, text) {
    for (const part of String(text).split(";")) {
      const i = part.indexOf(":");
      if (i > 0) e.style.setProperty(part.slice(0, i).trim(), part.slice(i + 1).trim());
    }
  }
  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") e.className = v; else if (k === "style") setStyle(e, v); else e.setAttribute(k, v);
    }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) e.append(kid instanceof Node ? kid : String(kid));
    return e;
  }
  function svg(tag, attrs, ...kids) {
    const e = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) { if (k === "style") setStyle(e, v); else e.setAttribute(k, v); }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined) e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    return e;
  }
  const cssVar = (name) => getComputedStyle(document.querySelector(".viz-root")).getPropertyValue(name).trim();
  function bits(v) {
    if (v === null || v === undefined) return "–";
    if (v >= 1e9) return (v / 1e9).toFixed(2) + " Gb/s";
    if (v >= 1e6) return (v / 1e6).toFixed(v >= 1e8 ? 0 : 1) + " Mb/s";
    if (v >= 1e3) return (v / 1e3).toFixed(0) + " kb/s";
    return Math.round(v) + " b/s";
  }
  const speed = (m) => (m ? (m >= 1000 ? m / 1000 + "G" : m + "M") : null);
  function duration(s) {
    if (s === null || s === undefined) return "–";
    if (s < 3600) return Math.round(s / 60) + " min";
    if (s < 86400) return (s / 3600).toFixed(1) + " h";
    return Math.round(s / 86400) + " days";
  }
  const pct = (v) => (v === null || v === undefined ? "–" : Math.round(v) + "%");
  const gb = (v) => (v === null || v === undefined ? "–" : (v / 1e9).toFixed(1) + " GB");
  const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  function status(kind, icon, text) {
    return el("span", { class: "status " + kind }, el("span", { class: "dot", "aria-hidden": "true" }, icon), text);
  }
  function upsStatus(u) {
    if (!u || !u.reachable) return status("unknown", "?", "Not readable");
    if (u.state === "low") return status("critical", "!", "Low battery");
    if (u.state === "battery") return status("warning", "⚡", "On battery");
    if (u.state === "problem") return status("critical", "!", u.status_text.join(", "));
    if (u.state === "ok") return status("good", "✓", "On mains");
    return status("unknown", "?", "No status yet");
  }
  function showTip(evt, title, rows) {
    tip.replaceChildren(el("div", { class: "t-title" }, title),
      ...rows.map(([key, value, color]) => el("div", { class: "t-row" },
        el("span", { class: "t-key" }, color ? el("i", { style: `background:${color}` }) : null, key), el("b", {}, value))));
    tip.hidden = false;
    const x = Math.min(evt.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
    const y = Math.min(evt.clientY + 14, window.innerHeight - tip.offsetHeight - 8);
    tip.style.left = x + "px"; tip.style.top = y + "px";
  }
  const hideTip = () => { tip.hidden = true; };

  // ---------------------------------------------------------------- tiles
  function renderTiles() {
    const tiles = $("tiles");
    const out = [];
    for (const u of state.ups) {
      const rated = u.rated_watts, plan = u.plan_watts, w = u.load_watts;
      const meter = rated && w !== null ? el("div", { class: "meter", role: "img", "aria-label": `${Math.round(w)} of ${rated} watts` },
        el("div", { class: "fill" + (plan && w > plan ? " over" : ""), style: `width:${Math.min(100, (w / rated) * 100)}%` }),
        plan ? el("div", { class: "mark", style: `left:${(plan / rated) * 100}%`, title: `planned limit ${plan} W` }) : null) : null;
      out.push(el("div", { class: "tile" },
        el("div", { class: "label" }, u.title),
        upsStatus(u),
        el("div", { class: "value" }, w !== null ? Math.round(w) : "–", el("small", {}, " W" + (plan ? ` of ${plan} W planned` : ""))),
        meter,
        el("div", { class: "detail" },
          `Battery ${pct(u.charge)}` + (u.runtime !== null ? ` · ${duration(u.runtime)} left at this load` : "") +
          (u.watts_from === "load" ? ` · watts from ${u.load_percent}% load` : "")),
        u.error ? el("div", { class: "detail" }, u.error) : null));
    }
    const s = state.summary;
    out.push(el("div", { class: "tile" }, el("div", { class: "label" }, "Machines answering"),
      s.hosts_known ? (s.hosts_up === s.hosts_known ? status("good", "✓", "All answering") : status("critical", "!", `${s.hosts_known - s.hosts_up} not answering`)) : status("unknown", "?", "Checking"),
      el("div", { class: "value" }, s.hosts_up, el("small", {}, ` of ${s.hosts_known}`)),
      el("div", { class: "detail" }, "Pinged every few seconds from this machine")));
    if (s.wan_rx_bps !== null) {
      const gw = (state.opnsense && state.opnsense.gateways || [])[0];
      out.push(el("div", { class: "tile" }, el("div", { class: "label" }, "Internet now"),
        gw ? (gw.online ? status("good", "✓", "Gateway online") : status("critical", "!", "Gateway " + (gw.status || "down"))) : status("unknown", "?", "No gateway data"),
        el("div", { class: "value" }, bits(s.wan_rx_bps).replace(" ", ""), el("small", {}, " down")),
        el("div", { class: "detail" }, `${bits(s.wan_tx_bps)} up` + (gw && gw.delay_ms !== null ? ` · ${gw.delay_ms.toFixed(1)} ms to the gateway` : ""))));
    }
    tiles.replaceChildren(...out);
    const problems = [];
    if (state.gatekeeper.configured && state.gatekeeper.error) problems.push("Gatekeeper: " + state.gatekeeper.error);
    if (state.opnsense && state.opnsense.error) problems.push("OPNsense: " + state.opnsense.error);
    for (const [id, p] of Object.entries(state.proxmox || {})) if (p.error) problems.push(`Proxmox ${id}: ${p.error}`);
    const banner = $("banner");
    banner.hidden = !problems.length;
    banner.textContent = problems.join(" · ");
  }

  // ---------------------------------------------------------------- network map
  const LAYOUT_KEY = "netmon-layout-v1";
  let saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}");
  const NODE_W = 150, NODE_H = 54;

  function autoLayout(nodes, links) {
    const adj = new Map(nodes.map((n) => [n.id, []]));
    for (const l of links) { adj.get(l.a)?.push(l.b); adj.get(l.b)?.push(l.a); }
    const rank = { internet: 0, router: 1, proxmox: 2, switch: 2 };
    const roots = nodes.filter((n) => n.kind === "internet");
    if (!roots.length) roots.push(...nodes.filter((n) => n.kind === "router").slice(0, 1));
    if (!roots.length && nodes.length) roots.push([...nodes].sort((a, b) => (adj.get(b.id).length - adj.get(a.id).length))[0]);
    const depth = new Map();
    const queue = roots.map((r) => (depth.set(r.id, 0), r.id));
    while (queue.length) {
      const id = queue.shift();
      for (const n of adj.get(id) || []) if (!depth.has(n)) { depth.set(n, depth.get(id) + 1); queue.push(n); }
    }
    let maxDepth = Math.max(0, ...depth.values());
    for (const n of nodes) if (!depth.has(n.id)) depth.set(n.id, maxDepth + 1);
    const layers = new Map();
    for (const n of nodes) { const d = depth.get(n.id); if (!layers.has(d)) layers.set(d, []); layers.get(d).push(n); }
    const pos = {};
    const widest = Math.max(...[...layers.values()].map((l) => l.length));
    const width = Math.max(720, widest * (NODE_W + 24) + 40);
    for (const [d, layer] of layers) {
      layer.sort((a, b) => (rank[a.kind] ?? 3) - (rank[b.kind] ?? 3) || a.name.localeCompare(b.name));
      const gap = width / layer.length;
      layer.forEach((n, i) => { pos[n.id] = { x: gap * i + gap / 2, y: 50 + d * 110 }; });
    }
    return pos;
  }

  function renderMap() {
    const map = $("map");
    const { nodes, links } = state.graph;
    if (!nodes.length) { map.replaceChildren(); map.setAttribute("height", 60); return; }
    const auto = autoLayout(nodes, links);
    const pos = Object.fromEntries(nodes.map((n) => [n.id, saved[n.id] || auto[n.id]]));
    const maxX = Math.max(...Object.values(pos).map((p) => p.x)) + NODE_W / 2 + 20;
    const maxY = Math.max(...Object.values(pos).map((p) => p.y)) + NODE_H / 2 + 20;
    map.setAttribute("viewBox", `0 0 ${Math.max(720, maxX)} ${maxY}`);
    map.style.height = Math.max(200, maxY) + "px";
    const gLinks = svg("g", {}), gNodes = svg("g", {});
    const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));
    for (const l of links) {
      const a = pos[l.a], b = pos[l.b];
      if (!a || !b) continue;
      const w = l.speed_mbps >= 10000 ? 5 : l.speed_mbps >= 1000 ? 3.5 : l.speed_mbps ? 2 : 2;
      const down = l.up === false;
      const busy = l.utilization;
      const color = busy === null || busy === undefined ? null : busy >= 80 ? cssVar("--critical") : busy >= 50 ? cssVar("--warning") : cssVar("--series-1");
      gLinks.append(svg("line", { class: "link" + (down ? " down" : ""), x1: a.x, y1: a.y, x2: b.x, y2: b.y, "stroke-width": w,
        style: color && !down ? `stroke:${color}` : null }));
      const parts = [speed(l.speed_mbps), busy !== null && busy !== undefined ? (busy < 1 ? "<1%" : Math.round(busy) + "%") : null, l.label].filter(Boolean);
      if (down) parts.unshift("link down");
      if (parts.length) gLinks.append(svg("text", { class: "link-label", x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 - 4, "text-anchor": "middle" }, parts.join(" · ")));
      const hit = svg("line", { class: "link-hit", x1: a.x, y1: a.y, x2: b.x, y2: b.y, tabindex: "0" });
      const rows = [["Port", l.port ? `${byId[l.a]?.name} ${l.port}` : "–"], ["Speed", speed(l.speed_mbps) || "–"],
        ["In", bits(l.rx_bps)], ["Out", bits(l.tx_bps)], ["Busy", busy !== null && busy !== undefined ? busy.toFixed(1) + "%" : "–"], ["Found by", l.found_by]];
      if (l.remote_port) rows.splice(1, 0, ["Other end", `${byId[l.b]?.name} ${l.remote_port}`]);
      hit.addEventListener("pointermove", (e) => showTip(e, `${byId[l.a]?.name} ↔ ${byId[l.b]?.name}`, rows));
      hit.addEventListener("pointerleave", hideTip);
      gLinks.append(hit);
    }
    for (const n of nodes) {
      const p = pos[n.id];
      const cls = "node" + (n.up === false ? " down" : "") + (n.found_by === "lldp" ? " lldp" : "");
      const meta = n.up === false ? "no answer" : n.ms !== null && n.ms !== undefined ? `${n.ms < 1 ? n.ms.toFixed(2) : n.ms.toFixed(1)} ms` : (n.address || "");
      const extra = n.proxmox && n.proxmox.ok ? ` · ${n.proxmox.guests_running}/${n.proxmox.guests} VMs` : n.clients !== null && n.clients !== undefined ? ` · ${n.clients} clients` : "";
      const stateColor = n.up === true ? cssVar("--good") : n.up === false ? cssVar("--critical") : cssVar("--axis");
      const g = svg("g", { class: cls, transform: `translate(${p.x - NODE_W / 2},${p.y - NODE_H / 2})`, tabindex: "0", "data-id": n.id },
        svg("rect", { width: NODE_W, height: NODE_H, rx: 10 }),
        svg("text", { class: "badge", x: 10, y: 20 }, KIND_LETTER[n.kind] || "?"),
        svg("text", { x: 10 + (KIND_LETTER[n.kind] || "?").length * 8 + 6, y: 20 }, n.name.length > 17 ? n.name.slice(0, 16) + "…" : n.name),
        svg("text", { class: "meta", x: 10, y: 40 }, (meta + extra).slice(0, 26)),
        svg("circle", { class: "state", cx: NODE_W - 12, cy: 14, r: 6, fill: stateColor }),
        n.ups ? svg("text", { class: "meta", x: NODE_W - 10, y: 44, "text-anchor": "end" }, "⚡") : null);
      const rows = [["Address", n.address || "–"], ["Answer", n.up === false ? "none" : n.ms !== null && n.ms !== undefined ? n.ms + " ms" : "–"],
        ["Lost", n.loss !== null && n.loss !== undefined ? n.loss + "%" : "–"]];
      if (n.ups) rows.push(["On UPS", n.ups]);
      if (n.clients !== null && n.clients !== undefined) rows.push(["Wi-Fi clients", n.clients]);
      if (n.proxmox) rows.push(["Proxmox", n.proxmox.ok ? `CPU ${n.proxmox.cpu_percent}%, ${n.proxmox.guests_running} of ${n.proxmox.guests} running` : n.proxmox.error]);
      if (n.read_error) rows.push(["Gatekeeper", n.read_error]);
      if (n.found_by === "lldp") rows.push(["Found by", "LLDP (not in your settings)"]);
      g.addEventListener("pointermove", (e) => { if (!drag) showTip(e, n.name, rows); });
      g.addEventListener("pointerleave", hideTip);
      g.addEventListener("pointerdown", (e) => startDrag(e, n.id, pos));
      gNodes.append(g);
    }
    map.replaceChildren(gLinks, gNodes);
    $("map-legend").replaceChildren(
      el("span", {}, el("i", { style: `border-color:${cssVar("--series-1")}` }), "under half busy"),
      el("span", {}, el("i", { style: `border-color:${cssVar("--warning")}` }), "half to 80% busy"),
      el("span", {}, el("i", { style: `border-color:${cssVar("--critical")}` }), "over 80% busy"),
      el("span", {}, el("i", { style: `border-top-style:dashed;border-color:${cssVar("--critical")}` }), "link down"),
      el("span", {}, el("i", {}), "no traffic data"),
      el("span", {}, "⚡ on a UPS"));
  }
  let drag = null;
  function startDrag(e, id, pos) {
    const map = $("map");
    const pt = map.createSVGPoint();
    const toSvg = (ev) => { pt.x = ev.clientX; pt.y = ev.clientY; return pt.matrixTransform(map.getScreenCTM().inverse()); };
    const start = toSvg(e), origin = { ...pos[id] };
    drag = id; hideTip();
    const move = (ev) => {
      const p = toSvg(ev);
      saved[id] = { x: Math.max(NODE_W / 2, origin.x + p.x - start.x), y: Math.max(NODE_H / 2, origin.y + p.y - start.y) };
      renderMap();
    };
    const up = () => {
      drag = null;
      localStorage.setItem(LAYOUT_KEY, JSON.stringify(saved));
      window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up);
    };
    window.addEventListener("pointermove", move); window.addEventListener("pointerup", up);
  }
  $("reset-layout").addEventListener("click", () => { saved = {}; localStorage.removeItem(LAYOUT_KEY); renderMap(); });

  // ---------------------------------------------------------------- power
  function renderPower() {
    const byId = Object.fromEntries(state.graph.nodes.map((n) => [n.id, n]));
    const rows = state.graph.power.map((p) => {
      const u = state.ups.find((x) => x.name === p.ups);
      return el("div", { class: "power-row" },
        el("div", { class: "power-ups" }, p.title, el("div", {}, upsStatus(u))),
        el("span", { class: "arrow", "aria-hidden": "true" }, "→"),
        p.powers.length ? p.powers.map((id) => {
          const n = byId[id] || { name: id };
          return el("span", { class: "chip " + (n.up === true ? "up" : n.up === false ? "down" : "") },
            el("span", { class: "dot", "aria-hidden": "true" }), n.name, n.up === false ? " (no answer)" : "");
        }) : el("span", { class: "muted" }, "Nothing listed: add powers = [...] to this UPS in the settings"));
    });
    $("power").replaceChildren(...(rows.length ? rows : [el("p", { class: "empty" }, "No UPS in the settings.")]));
  }

  // ---------------------------------------------------------------- charts
  function lineChart(container, series, opts) {
    const wrap = el("div", { class: "chart" });
    const live = series.filter((s) => s.points.some((p) => p[1] !== null));
    if (!live.length) { container.replaceChildren(el("p", { class: "empty" }, opts.empty || "No data yet.")); return; }
    const W = 600, H = 220, L = 46, R = 12, T = 10, B = 26;
    const now = Date.now() / 1000, span = history.range_seconds, x0 = now - span;
    let yMax = opts.yMax ?? Math.max(...live.flatMap((s) => s.points.map((p) => p[1] ?? 0)), opts.ref ?? 0) * 1.05;
    if (!(yMax > 0)) yMax = 1;
    // Round the top up so the four gridlines land on even numbers (0, 250, 500, 750, 1000).
    const raw = yMax / 4, mag = 10 ** Math.floor(Math.log10(raw));
    yMax = 4 * mag * ([1, 2, 2.5, 5, 10].find((m) => m * mag >= raw - 1e-9) || 10);
    const sx = (t) => L + ((t - x0) / span) * (W - L - R);
    const sy = (v) => T + (1 - v / yMax) * (H - T - B);
    const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": opts.label });
    const grid = svg("g", { class: "grid" }), axis = svg("g", { class: "axis" });
    for (let i = 0; i <= 4; i++) {
      const v = (yMax / 4) * i, y = sy(v);
      grid.append(svg("line", { x1: L, x2: W - R, y1: y, y2: y }));
      axis.append(svg("text", { x: L - 6, y: y + 4, "text-anchor": "end" }, opts.tick(v)));
    }
    axis.append(svg("line", { x1: L, x2: W - R, y1: sy(0), y2: sy(0) }));
    for (let i = 0; i <= 4; i++) {
      const t = x0 + (span / 4) * i;
      axis.append(svg("text", { x: sx(t), y: H - 6, "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle" }, clock(t)));
    }
    root.append(grid, axis);
    if (opts.ref) root.append(svg("line", { class: "ref", x1: L, x2: W - R, y1: sy(opts.ref), y2: sy(opts.ref) }));
    for (const s of live) {
      let d = "", pen = false, lastT = null;
      for (const [t, v] of s.points) {
        if (v === null || (lastT !== null && t - lastT > span / 60)) { pen = false; }
        if (v !== null) { d += (pen ? "L" : "M") + sx(t).toFixed(1) + "," + sy(v).toFixed(1); pen = true; }
        lastT = t;
      }
      root.append(svg("path", { class: "series", d, stroke: s.color, "vector-effect": "non-scaling-stroke" }));
    }
    const cross = svg("line", { class: "cross", y1: T, y2: H - B, x1: -10, x2: -10, "vector-effect": "non-scaling-stroke" });
    const hit = svg("rect", { class: "hit", x: L, y: T, width: W - L - R, height: H - T - B });
    root.append(cross, hit);
    hit.addEventListener("pointermove", (e) => {
      const box = root.getBoundingClientRect();
      const t = x0 + ((e.clientX - box.left) / box.width * W - L) / (W - L - R) * span;
      const x = sx(t);
      cross.setAttribute("x1", x); cross.setAttribute("x2", x);
      const rows = live.map((s) => {
        let best = null;
        for (const p of s.points) if (best === null || Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p;
        return [s.name, best && best[1] !== null && Math.abs(best[0] - t) < span / 40 ? opts.value(best[1]) : "–", s.color];
      });
      if (opts.ref) rows.push([opts.refLabel, opts.value(opts.ref)]);
      showTip(e, new Date(t * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }), rows);
    });
    hit.addEventListener("pointerleave", () => { cross.setAttribute("x1", -10); cross.setAttribute("x2", -10); hideTip(); });
    wrap.append(root);
    const legend = el("div", { class: "chart-legend" });
    if (live.length > 1 || opts.ref) for (const s of live) legend.append(el("span", {}, el("i", { style: `background:${s.color}` }), s.name));
    if (opts.ref) legend.append(el("span", {}, el("i", { class: "dash" }), opts.refLabel));
    container.replaceChildren(wrap, legend);
  }
  function spark(points) {
    const vals = points.filter((p) => p[1] !== null);
    if (vals.length < 2) return el("span", { class: "muted" }, "–");
    const max = Math.max(...vals.map((p) => p[1])) || 1, t0 = points[0][0], t1 = points[points.length - 1][0] || t0 + 1;
    let d = "", pen = false;
    for (const [t, v] of points) {
      if (v === null) { pen = false; continue; }
      d += (pen ? "L" : "M") + ((t - t0) / (t1 - t0 || 1) * 118 + 1).toFixed(1) + "," + (27 - (v / max) * 25).toFixed(1); pen = true;
    }
    return svg("svg", { class: "spark", viewBox: "0 0 120 28", "aria-hidden": "true" }, svg("path", { d }));
  }
  const SERIES = ["--series-1", "--series-2", "--series-3", "--series-4"];
  function renderCharts() {
    if (!history) return;
    const H = history.series;
    const get = (k) => H[k] || [];
    // UPS load: one chart per UPS (different sizes), each with its planned limit.
    const loadBox = $("chart-load");
    loadBox.replaceChildren();
    if (!state.ups.length) loadBox.append(el("p", { class: "empty" }, "No UPS in the settings."));
    for (const u of state.ups) {
      const part = el("div", {}, state.ups.length > 1 ? el("div", { class: "sub" }, u.title) : null);
      const c = el("div", {});
      part.append(c); loadBox.append(part);
      lineChart(c, [{ name: "Load", color: cssVar("--series-1"), points: get(`ups:${u.name}:watts`) }],
        { label: `${u.title} load in watts`, tick: (v) => Math.round(v) + " W", value: (v) => Math.round(v) + " W", ref: u.plan_watts,
          refLabel: "Planned limit", yMax: u.rated_watts || undefined });
    }
    lineChart($("chart-charge"), state.ups.map((u, i) => ({ name: u.title, color: cssVar(SERIES[i % 4]), points: get(`ups:${u.name}:charge`) })),
      { label: "Battery charge", tick: (v) => Math.round(v) + "%", value: (v) => Math.round(v) + "%", yMax: 100 });
    lineChart($("chart-wan"), [
      { name: "Download", color: cssVar("--series-1"), points: get("wan:rx").map(([t, v]) => [t, v === null ? null : v / 1e6]) },
      { name: "Upload", color: cssVar("--series-2"), points: get("wan:tx").map(([t, v]) => [t, v === null ? null : v / 1e6]) },
    ], { label: "Internet traffic", tick: (v) => (v >= 10 ? Math.round(v) : v.toFixed(1)), value: (v) => v.toFixed(1) + " Mb/s",
      empty: "Add OPNsense's read-only key in the settings to see internet traffic." });

    const byId = Object.fromEntries(state.graph.nodes.map((n) => [n.id, n]));
    const linkRows = state.graph.links.filter((l) => l.rx_bps !== null && l.rx_bps !== undefined || H[`link:${l.a}~${l.b}:rx`]).map((l) => {
      const rx = get(`link:${l.a}~${l.b}:rx`), tx = get(`link:${l.a}~${l.b}:tx`);
      const busier = rx.map(([t, v], i) => [t, v === null && (tx[i] || [])[1] == null ? null : Math.max(v || 0, (tx[i] || [])[1] || 0)]);
      return el("tr", {}, el("td", {}, `${byId[l.a]?.name || l.a} ↔ ${byId[l.b]?.name || l.b}`, l.port ? el("div", { class: "muted" }, "port " + l.port) : null),
        el("td", { class: "num" }, bits(l.rx_bps)), el("td", { class: "num" }, bits(l.tx_bps)), el("td", {}, spark(busier)));
    });
    $("links-table").replaceChildren(linkRows.length ? el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Link"), el("th", { class: "num" }, "In now"), el("th", { class: "num" }, "Out now"), el("th", {}, `Last ${range}`))),
      el("tbody", {}, linkRows))) : el("p", { class: "empty" }, "No link has traffic data yet. Links get it from a port read through the gatekeeper or OPNsense."));
  }

  // ---------------------------------------------------------------- tables
  function table(head, rows, empty) {
    if (!rows.length) return el("p", { class: "empty" }, empty);
    return el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, head.map(([t, num]) => el("th", { class: num ? "num" : null }, t)))), el("tbody", {}, rows)));
  }
  function renderTables() {
    const H = history ? history.series : {};
    const hosts = state.graph.nodes.filter((n) => n.found_by !== "lldp").map((n) => el("tr", {},
      el("td", {}, n.name), el("td", {}, n.address || "–"),
      el("td", {}, n.up === true ? status("good", "✓", "Answers") : n.up === false ? status("critical", "!", "No answer") : status("unknown", "?", "–")),
      el("td", { class: "num" }, n.ms !== null && n.ms !== undefined ? n.ms + " ms" : "–"),
      el("td", { class: "num" }, n.loss !== null && n.loss !== undefined ? n.loss + "%" : "–"),
      el("td", {}, spark(H[`ping:${n.id}`] || [])), el("td", {}, n.ups || "–")));
    $("hosts-table").replaceChildren(table([["Machine"], ["Address"], ["State"], ["Answer", 1], ["Lost", 1], [`Answer time, last ${range}`], ["UPS"]],
      hosts, "No machines in the settings."));

    const ports = [];
    for (const d of state.devices) {
      if (d.error) ports.push(el("tr", {}, el("td", {}, d.name), el("td", { colspan: 6 }, status("critical", "!", d.error))));
      for (const p of d.ports) ports.push(el("tr", {}, el("td", {}, d.name), el("td", {}, p.name + (p.label ? ` (${p.label})` : "")),
        el("td", {}, p.up === true ? status("good", "✓", "Up") : p.up === false ? el("span", { class: "muted" }, "Down") : "–"),
        el("td", { class: "num" }, speed(p.speed_mbps) || "–"), el("td", { class: "num" }, bits(p.rx_bps)), el("td", { class: "num" }, bits(p.tx_bps)),
        el("td", {}, p.neighbor || "")));
      if (!d.ports.length && d.clients !== null) ports.push(el("tr", {}, el("td", {}, d.name), el("td", { colspan: 6, class: "muted" }, `${d.clients} Wi-Fi clients`)));
    }
    $("ports-table").replaceChildren(table([["Device"], ["Port"], ["Link"], ["Speed", 1], ["In", 1], ["Out", 1], ["Neighbour"]], ports,
      state.gatekeeper.configured ? "Nothing read yet." : "Add [gatekeeper] to the settings, and this machine to the gatekeeper's readers, to see ports."));

    const pve = [];
    const byId = Object.fromEntries(state.graph.nodes.map((n) => [n.id, n]));
    for (const [id, p] of Object.entries(state.proxmox || {})) {
      const host = byId[id]?.name || id;
      if (!p.ok) { pve.push(el("tr", {}, el("td", {}, host), el("td", { colspan: 4 }, status("critical", "!", p.error || "not read")))); continue; }
      pve.push(el("tr", {}, el("td", {}, el("b", {}, host)), el("td", {}, "Host"), el("td", {}, status("good", "✓", "Up " + duration(p.uptime))),
        el("td", { class: "num" }, pct(p.cpu_percent)), el("td", { class: "num" }, `${gb(p.memory_used)} of ${gb(p.memory_total)}`)));
      for (const g of p.guests) pve.push(el("tr", {}, el("td", {}, `${g.id} ${g.name}`), el("td", {}, g.kind),
        el("td", {}, g.running ? status("good", "✓", "Running") : el("span", { class: "muted" }, "Stopped")),
        el("td", { class: "num" }, g.running ? pct(g.cpu_percent) : "–"), el("td", { class: "num" }, g.running ? `${gb(g.memory_used)} of ${gb(g.memory_total)}` : "–")));
    }
    $("proxmox-table").replaceChildren(table([["Name"], ["Kind"], ["State"], ["CPU", 1], ["Memory", 1]], pve,
      "Add [[proxmox]] with a look-only API token to see your Proxmox hosts and VMs."));

    const keys = [["Status", (u) => u.status_text.join(", ") || "–"], ["Battery", (u) => pct(u.charge)], ["Time left", (u) => duration(u.runtime)],
      ["Load", (u) => (u.load_percent !== null ? u.load_percent + "%" : "–")], ["Watts", (u) => (u.load_watts !== null ? Math.round(u.load_watts) + " W" + (u.watts_from === "load" ? " (from load %)" : "") : "–")],
      ["Rated", (u) => (u.rated_watts ? u.rated_watts + " W" : "–")], ["Planned limit", (u) => (u.plan_watts ? u.plan_watts + " W" : "–")],
      ["Mains in", (u) => (u.input_voltage !== null ? u.input_voltage + " V" : "–")], ["Output", (u) => (u.output_voltage !== null ? u.output_voltage + " V" : "–")],
      ["Battery voltage", (u) => (u.battery_voltage !== null ? u.battery_voltage + " V" : "–")], ["Model", (u) => u.model || "–"]];
    $("ups-table").replaceChildren(table([["", 0], ...state.ups.map((u) => [u.title])], keys.map(([k, f]) => el("tr", {}, el("th", {}, k),
      state.ups.map((u) => el("td", {}, u.reachable ? f(u) : (k === "Status" ? u.error : "–"))))), "No UPS in the settings."));
  }

  // ---------------------------------------------------------------- loading
  async function getJson(url) {
    const r = await fetch(url, { cache: "no-store", credentials: "same-origin" });
    if (!r.ok) throw new Error(`${url}: ${r.status}`);
    return r.json();
  }
  function render() {
    if (!state) return;
    $("updated").textContent = `Updated ${new Date(state.now * 1000).toLocaleTimeString()} · netmon ${state.version}`;
    renderTiles(); renderMap(); renderPower(); renderCharts(); renderTables();
  }
  async function refreshState() {
    try { state = await getJson("api/state"); render(); }
    catch (err) { $("updated").textContent = "Can't reach the dashboard service: " + err.message; }
  }
  async function refreshHistory() {
    try { history = await getJson("api/history?range=" + encodeURIComponent(range)); render(); } catch (err) { /* next round */ }
  }
  for (const b of document.querySelectorAll(".range button")) {
    b.addEventListener("click", () => {
      range = b.dataset.range;
      for (const o of document.querySelectorAll(".range button")) o.setAttribute("aria-pressed", String(o === b));
      refreshHistory();
    });
  }
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", render);
  refreshState().then(refreshHistory);
  setInterval(refreshState, 10000);
  setInterval(refreshHistory, 60000);
})();
