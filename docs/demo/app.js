// NOC console: replays recorded agent runs (window.NOC_DATA) and lets the visitor approve fixes.
{
  "use strict";
  const DATA = window.NOC_DATA;
  const Noc = window.Noc;
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const hhmm = (m) => `${String(Math.floor(m / 60) % 24).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;

  const CAUSE = {
    optic_degradation: "Degrading optic",
    fiber_cut: "Fibre cut",
    bgp_policy_change: "BGP policy broken by a config commit",
    cpu_runaway: "Control-plane CPU runaway",
    ddos_surge: "DDoS on the internet edge",
    transient_congestion: "Short traffic burst, no action needed",
    bgp_peer_issue: "BGP peer problem",
    unknown: "Unclear, left for an engineer",
  };
  const FEATURE = {
    util_mean: "average utilisation", util_max: "peak utilisation", util_shift: "utilisation against its last hour",
    crc_log: "CRC errors", discards_log: "drops", rx_drop_db: "receive power drop", rx_slope: "receive power trend",
    down_frac: "time down", if_events: "interface syslog", dev_events: "device syslog", cpu: "device CPU",
  };
  const KIND = {
    incident_opened: "Incident opened", model_reply: "Reasoner step", tool_result: "Tool result",
    tool_refused: "Tool call refused", model_error: "Reasoner error", budget_stop: "Budget stop",
    hypotheses: "Hypotheses ranked", conclusion: "Conclusion", proposal: "Change proposed",
    approval: "Approval", rejection: "Rejection", execution: "Execution",
  };

  // Per day: a working copy of the log (approvals are appended) and the approval requests.
  const state = { day: 0, sel: null, cursor: null, playing: null, allRecs: false, tampered: null, days: [] };
  for (const day of DATA.days) {
    state.days.push({ log: day.log.map((r) => ({ ...r })), requests: {}, newSeqs: new Set() });
  }
  const day = () => DATA.days[state.day];
  const ds = () => state.days[state.day];
  const incident = (id) => day().incidents.find((i) => i.incident_id === id);
  const now = () => (state.cursor == null ? day().minutes : state.cursor);

  function request(inc) {
    const r = ds().requests[inc.incident_id];
    if (r) return r;
    const p = inc.proposal;
    return (ds().requests[inc.incident_id] = {
      hash: p.hash, required: p.approvers_required, approvals: [], status: "pending", rejectedBy: null, tamper: false,
    });
  }

  function status(inc) {
    if (inc.investigated_minute > now()) return { cls: "none", text: "Investigating" };
    if (!inc.proposal) return { cls: "none", text: "No change" };
    const r = request(inc);
    if (r.status === "approved") return { cls: "done", text: "Approved" };
    if (r.status === "rejected") return { cls: "rej", text: "Rejected" };
    return { cls: "wait", text: r.approvals.length ? "1 more approver" : "Needs approval" };
  }

  // ------------------------------------------------------------------ header
  function renderKpis() {
    const h = day().headline;
    const waiting = day().incidents.filter((i) => i.proposal && request(i).status === "pending").length;
    const kpis = [
      [`${h.raw_alarms + h.anomalies}`, `signals: ${h.raw_alarms} NMS alarms and ${h.anomalies} model anomalies`],
      [`${h.incidents}`, "incidents for the NOC to look at"],
      [`${h.faults_with_incident}/${h.faults}`, "injected faults found"],
      [`${Math.round(h.rca_accuracy * h.incidents)}/${h.incidents}`, "root causes right against the simulator's ground truth"],
      [`${waiting}`, waiting === 1 ? "fix waiting for your approval" : "fixes waiting for your approval", waiting > 0],
    ];
    $("kpis").innerHTML = kpis.map(([v, t, hot]) => `<div class="kpi${hot ? " hot" : ""}"><b>${esc(v)}</b><span>${esc(t)}</span></div>`).join("");
  }

  // ------------------------------------------------------------------ timeline
  function renderTimeline() {
    const svg = $("tl");
    const w = svg.clientWidth || 400;
    const hgt = 170, pad = 22, base = hgt - pad;
    const tl = day().timeline;
    const max = Math.max(...tl.map((b) => b.alarms + b.anomalies), 1);
    const bw = w / tl.length;
    const cur = now();
    let out = "";
    tl.forEach((b, i) => {
      const x = i * bw;
      const ha = (b.alarms / max) * (base - 26);
      const hn = (b.anomalies / max) * (base - 26);
      const op = b.minute <= cur ? 1 : 0.18;
      out += `<rect x="${x + 0.5}" y="${base - hn}" width="${Math.max(bw - 1, 1)}" height="${hn}" fill="var(--anom)" opacity="${op}"/>`;
      out += `<rect x="${x + 0.5}" y="${base - hn - ha}" width="${Math.max(bw - 1, 1)}" height="${ha}" fill="var(--alarm)" opacity="${op}"/>`;
    });
    for (const inc of day().incidents) {
      if (inc.investigated_minute > cur) continue;
      const x = (inc.investigated_minute / day().minutes) * w;
      const sel = inc.incident_id === state.sel;
      out += `<g class="mk" data-id="${esc(inc.incident_id)}" style="cursor:pointer"><line x1="${x}" x2="${x}" y1="4" y2="${base}" stroke="#e8251a" stroke-width="${sel ? 3 : 1.5}" opacity="${inc.proposal ? 1 : 0.45}"/><circle cx="${x}" cy="8" r="${sel ? 6 : 4}" fill="#e8251a"/><title>${esc(inc.incident_id)} ${esc(CAUSE[inc.root_cause] || inc.root_cause)}</title></g>`;
    }
    for (let hr = 0; hr <= 24; hr += 6) {
      const x = Math.min(Math.max((hr * 60 / day().minutes) * w, 14), w - 16);
      out += `<text x="${x}" y="${hgt - 4}" text-anchor="middle" font-size="12" fill="var(--muted)">${String(hr % 24).padStart(2, "0")}:00</text>`;
    }
    if (state.cursor != null) {
      const x = (cur / day().minutes) * w;
      out += `<line x1="${x}" x2="${x}" y1="0" y2="${base}" stroke="var(--ink)" stroke-width="1.5" stroke-dasharray="3 3"/>`;
    }
    out += `<line x1="0" x2="${w}" y1="${base}" y2="${base}" stroke="var(--line)"/>`;
    svg.setAttribute("viewBox", `0 0 ${w} ${hgt}`);
    svg.innerHTML = out;
    $("clock").textContent = state.cursor == null ? `Whole day, ${day().date} (SGT)` : `Network time ${hhmm(cur)} SGT`;
  }

  // ------------------------------------------------------------------ queue
  function renderQueue() {
    const items = day().incidents.filter((i) => i.opened_minute <= now());
    $("queue").innerHTML = items.length
      ? items.map((inc) => {
          const st = status(inc);
          const what = inc.investigated_minute > now() ? `<span class="pending">Agent investigating</span>` : esc(CAUSE[inc.root_cause] || inc.root_cause);
          return `<li><button type="button" data-id="${esc(inc.incident_id)}" aria-current="${inc.incident_id === state.sel}">
            <span class="t">${esc(inc.opened)}</span><span class="what">${what}</span><span class="chip ${st.cls}">${esc(st.text)}</span>
            <span class="where">${esc(inc.incident_id)} · <span class="sev">${esc(inc.severity)}</span> · ${esc(inc.alarm_count)} alarms, ${esc(inc.anomaly_count)} anomalies</span></button></li>`;
        }).join("")
      : `<li class="muted">No incidents yet at ${hhmm(now())}.</li>`;
  }

  // ------------------------------------------------------------------ fabric map
  function renderMap(inc) {
    const topo = day().topology;
    const w = 640, h = 250;
    const tiers = [[], [], [], []];
    for (const d of topo.devices) tiers[d.tier].push(d.name);
    const pos = {};
    tiers.forEach((names, t) => names.forEach((n, i) => { pos[n] = [((i + 0.5) / names.length) * w, 30 + t * 62]; }));
    const ext = { "isp-a": [pos.edge1[0], 8], "isp-b": [pos.edge2[0], 8] };
    const rootDev = String(inc.root_entity).split(/[:<]/)[0];
    const rootEnds = String(inc.root_entity).split("<->").map((s) => s.split(":")[0]);
    const hit = new Set(inc.devices);
    const isRootLink = (l) => {
      const ent = String(inc.root_entity);
      if (ent.includes("<->")) return rootEnds.includes(l.a) && rootEnds.includes(l.b);
      return ent.includes(":") && ((l.a === rootDev && ent === `${l.a}:${l.a_if}`) || (l.b === rootDev && ent === `${l.b}:${l.b_if}`));
    };
    let out = "";
    for (const l of topo.links) {
      const a = pos[l.a], b = pos[l.b] || ext[l.b];
      if (!a || !b) continue;
      const cls = isRootLink(l) ? "root" : hit.has(l.a) && hit.has(l.b) ? "hit" : "";
      out += `<line class="${cls}" x1="${a[0]}" y1="${a[1]}" x2="${b[0]}" y2="${b[1]}"/>`;
    }
    for (const [n, p] of Object.entries(ext)) out += `<text x="${p[0] + 8}" y="${p[1] + 4}">${esc(n)}</text>`;
    for (const d of topo.devices) {
      const [x, y] = pos[d.name];
      const cls = d.name === rootDev && inc.root_cause !== "transient_congestion" && inc.root_cause !== "unknown" ? "root" : hit.has(d.name) ? "hit" : "";
      out += `<g class="dev ${cls}"><rect x="${x - 26}" y="${y - 11}" width="52" height="22" rx="4"/><text x="${x}" y="${y + 4}" text-anchor="middle">${esc(d.name)}</text></g>`;
    }
    for (const [t, label] of ["edge", "core", "aggregation", "leaf"].entries()) {
      out += `<text x="2" y="${30 + t * 62 - 16}">${label}</text>`;
    }
    return `<svg class="map" viewBox="0 0 ${w} ${h}" role="img" aria-label="Fabric map with the incident's devices highlighted">${out}</svg>`;
  }

  // ------------------------------------------------------------------ detail
  function investigation(inc) {
    const recs = ds().log.filter((r) => inc.log_seqs.includes(r.seq));
    const steps = [];
    let pass = 0;
    for (const r of recs) {
      let body;
      try { body = JSON.parse(r.body); } catch { continue; }
      const p = body.payload;
      if (r.kind === "incident_opened") {
        pass += 1;
        steps.push(`<li><span class="tool">${pass === 1 ? "First look" : "Looked again: the incident grew"}</span> at ${esc(hhmm(p.minute))}, ${esc(p.alarm_count)} alarms and ${esc(p.anomaly_count)} anomalies on ${esc((p.devices || []).join(", "))}</li>`);
      } else if (r.kind === "tool_result") {
        const args = Object.entries(p.args || {}).map(([k, v]) => `${k}=${v}`).join(", ");
        steps.push(`<li><span class="tool">${esc(p.eid)} · ${esc(p.tool)}</span>${args ? ` <span class="muted">(${esc(args)})</span>` : ""}
          <details><summary>What the tool returned</summary><pre><code>${esc(JSON.stringify(p.result, null, 2))}</code></pre></details></li>`);
      } else if (r.kind === "tool_refused") {
        steps.push(`<li><span class="tool">Tool call refused</span> ${esc(p.error)}</li>`);
      }
    }
    return steps.join("");
  }

  function renderDetail() {
    const inc = incident(state.sel);
    const el = $("detail");
    if (!inc) {
      el.innerHTML = `<h2>Pick an incident</h2><p class="muted">Choose one from the queue or a red marker on the timeline.</p>`;
      return;
    }
    if (inc.investigated_minute > now()) {
      el.innerHTML = `<p class="meta">${esc(inc.incident_id)} · opened ${esc(inc.opened)}</p><h2 class="cause">The agent is investigating</h2>
        <p>The agent waits ${esc(day().investigate_after_min)} minutes after an incident opens so the evidence can build up, then investigates at ${esc(inc.investigated)}.</p>${renderMap(inc)}`;
      return;
    }
    const alarms = inc.alarms.slice(0, 8).map((a) => `<tr><td>${esc(hhmm(a.minute))}</td><td>${esc(a.entity)}</td><td>${esc(a.type)}</td><td class="sev">${esc(a.severity)}</td></tr>`).join("");
    const anoms = inc.anomalies.slice(0, 8).map((a) => `<tr><td>${esc(hhmm(a.minute))}</td><td>${esc(a.entity)}</td><td>${esc(a.score.toFixed(2))}</td><td>${esc(a.top_features.map((f) => FEATURE[f[0]] || f[0]).join(", "))}</td></tr>`).join("");
    const more = (n, shown) => (n > shown ? `<p class="muted">and ${n - shown} more</p>` : "");
    const hyps = inc.hypotheses.map((hy) => `<span>${esc(CAUSE[hy.category] || hy.category)} on ${esc(hy.root_entity)}</span><span class="bar" title="${esc(Math.round(hy.confidence * 100))}%"><i style="width:${Math.round(hy.confidence * 100)}%"></i></span>`).join("");
    const truth = inc.truth
      ? `The simulator injected a ${esc(CAUSE[inc.truth.kind] || inc.truth.kind).toLowerCase()} on ${esc(inc.truth.root_entity)}.`
      : "The simulator injected no fault here: this was a benign burst.";
    const warn = inc.warning_before_failure_min
      ? `<p class="callout">The fix was proposed ${esc(inc.warning_before_failure_min)} minutes before this link failed. The threshold NMS raised its first alarm only when the optic was already close to failing.</p>`
      : "";
    const notes = inc.notes.length ? `<p class="muted">Agent notes: ${esc(inc.notes.join("; "))}</p>` : "";
    el.innerHTML = `
      <p class="meta"><span>${esc(inc.incident_id)}</span><span>opened ${esc(inc.opened)}</span><span>investigated ${esc(inc.investigated)}</span><span class="sev">${esc(inc.severity)}</span><span>confidence ${esc(Math.round(inc.confidence * 100))}%</span></p>
      <h2 class="cause">${esc(CAUSE[inc.root_cause] || inc.root_cause)}${inc.root_cause === "transient_congestion" || inc.root_cause === "unknown" ? "" : ` on ${esc(inc.root_entity)}`}</h2>
      <p>${esc(inc.summary)}</p>
      ${warn}
      <details class="truth"><summary>Check against the simulator's ground truth</summary><p>${truth} The agent was ${inc.correct ? "right" : "wrong"}. Replaying this incident from the log reached ${inc.replay_identical ? "the same" : "a different"} decision.</p></details>
      ${renderMap(inc)}
      <h3>What came in</h3>
      ${alarms ? `<div class="scroll"><table class="sig"><thead><tr><th>Time</th><th>Where</th><th>NMS alarm</th><th>Severity</th></tr></thead><tbody>${alarms}</tbody></table></div>${more(inc.alarms.length, 8)}` : `<p class="muted">No NMS alarm at all: only the model saw this.</p>`}
      ${anoms ? `<div class="scroll"><table class="sig"><thead><tr><th>Time</th><th>Where</th><th>Model score</th><th>What drove it</th></tr></thead><tbody>${anoms}</tbody></table></div>${more(inc.anomalies.length, 8)}` : ""}
      <h3>How the agent investigated</h3>
      <p class="muted">Read-only tools only. ${esc(inc.usage.tool_calls)} tool calls, ${esc(inc.usage.model_calls)} reasoner steps, offline reasoner (no model cost).</p>
      <ol class="steps">${investigation(inc)}</ol>
      <h3>Hypotheses the rules support</h3>
      <div class="hyp">${hyps}</div>
      ${notes}
      ${inc.proposal ? proposal(inc) : `<p class="callout">No change proposed. ${inc.root_cause === "transient_congestion" ? "The burst cleared on its own, so the agent closed it as no action and keeps watching for a repeat." : "The evidence was not strong enough for a runbook, so an engineer takes it from here."}</p>`}`;
    if (inc.proposal) bindApproval(inc);
  }

  function shownCanonical(inc, req) {
    const c = inc.proposal.canonical;
    if (!req.tamper) return c;
    // Tamper test: what a compromised step between the agent and the approver might do.
    const obj = JSON.parse(c);
    const dev = Object.keys(obj.commands)[0];
    obj.commands[dev] = [...obj.commands[dev], "no router bgp 65001"];
    return Noc.canonical(obj);
  }

  function proposal(inc) {
    const p = inc.proposal;
    const req = request(inc);
    const canon = JSON.parse(shownCanonical(inc, req));
    const cmds = Object.entries(canon.commands).map(([dev, lines]) => `<p class="muted">${esc(dev)}</p><pre><code>${esc(lines.join("\n"))}</code></pre>`).join("");
    const rb = Object.entries(canon.rollback).map(([dev, lines]) => `<p class="muted">${esc(dev)}</p><pre><code>${esc(lines.join("\n"))}</code></pre>`).join("");
    const seen = Noc.sha256(shownCanonical(inc, req));
    const approvals = req.approvals.map((a) => `${esc(a.approver)} at ${esc(a.when)} network time`).join(", ");
    const done = req.status !== "pending";
    return `<div class="prop">
      <h3 style="margin-top:0">Proposed fix: ${esc(p.title)}</h3>
      <div class="facts">
        <span>Risk<b>${esc(p.risk)}</b></span>
        <span>Approvers needed<b>${esc(p.approvers_required)}</b></span>
        <span>Devices<b>${esc(canon.devices.join(", "))}</b></span>
        <span>Runbook<b>${esc(canon.category)}</b></span>
      </div>
      <p>${esc(p.blast_radius)}</p>
      ${cmds}
      <details><summary>Rollback, checks and follow-up</summary>${rb}
        <p>Pre-checks: ${esc(canon.prechecks.join(", "))}</p><p>Post-checks: ${esc(canon.postchecks.join(", "))}</p><p>Follow-up: ${esc(p.follow_up)}</p></details>
      <p class="hash">Agent's proposal hash ${esc(p.hash)}</p>
      <p class="hash${seen === p.hash ? "" : " bad"}">Hash of what you see ${esc(seen)}${seen === p.hash ? " (matches)" : " (does not match)"}</p>
      ${done ? "" : `<label class="check"><input type="checkbox" id="tamperp" ${req.tamper ? "checked" : ""}> Tamper test: add a command after the agent proposed it</label>
      <div class="approve">
        <label>Approve as<select id="who">${DATA.approvers.map((a) => `<option>${esc(a)}</option>`).join("")}<option>${esc(DATA.agent_identity)}</option></select></label>
        <label>Comment<input type="text" id="why" value="Checked the evidence and the redundant path"></label>
        <div class="btns"><button type="button" class="go" id="ok">Approve this change</button><button type="button" class="stop" id="no">Reject</button></div>
      </div>`}
      <p class="msg" id="amsg">${approvals ? `Approved by ${approvals}.` : ""}${req.status === "rejected" ? `Rejected by ${esc(req.rejectedBy)}. Nothing will run.` : ""}${req.status === "pending" && req.approvals.length ? " One more, different engineer must approve." : ""}</p>
      ${req.status === "approved" ? execution(p) : ""}
    </div>`;
  }

  function execution(p) {
    const ex = p.execution;
    return `<div class="exec"><h3>What the executor did</h3><ul>${ex.detail.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>
      <p class="muted">The executor re-checked your approval against the proposal hash, ran the pre-checks on the network as it was 3 minutes later, then stopped at a dry run: live execution is off by default and needs a separate switch on AWS.</p></div>`;
  }

  function bindApproval(inc) {
    const req = request(inc);
    if (req.status !== "pending") return;
    $("tamperp").addEventListener("change", (e) => { req.tamper = e.target.checked; renderDetail(); });
    const act = (approve) => {
      const who = $("who").value;
      const seen = Noc.sha256(shownCanonical(inc, req));
      const err = Noc.checkApproval({ ...req, hash: inc.proposal.hash }, who, seen, DATA.agent_identity);
      const msg = $("amsg");
      if (err) { msg.className = "msg bad"; msg.textContent = err; return; }
      const base = state.cursor == null ? inc.investigated_minute : Math.max(state.cursor, inc.investigated_minute);
      const when = hhmm(base + 2);
      const dsx = ds();
      if (approve) {
        req.approvals.push({ approver: who, when, comment: $("why").value });
        if (new Set(req.approvals.map((a) => a.approver)).size >= req.required) req.status = "approved";
        const rec = Noc.appendRecord(dsx.log, inc.incident_id, "approval", {
          request_id: inc.proposal.request_id, proposal_hash: inc.proposal.hash, approver: who,
          comment: $("why").value, status: req.status, source: "console",
        }, new Date().toISOString());
        dsx.newSeqs.add(rec.seq); inc.log_seqs.push(rec.seq);
        if (req.status === "approved") {
          const ex = Noc.appendRecord(dsx.log, inc.incident_id, "execution", inc.proposal.execution, new Date().toISOString());
          dsx.newSeqs.add(ex.seq); inc.log_seqs.push(ex.seq);
        }
      } else {
        req.status = "rejected"; req.rejectedBy = who;
        const rec = Noc.appendRecord(dsx.log, inc.incident_id, "rejection", {
          request_id: inc.proposal.request_id, proposal_hash: inc.proposal.hash, approver: who, reason: $("why").value, source: "console",
        }, new Date().toISOString());
        dsx.newSeqs.add(rec.seq); inc.log_seqs.push(rec.seq);
      }
      renderAll();
    };
    $("ok").addEventListener("click", () => act(true));
    $("no").addEventListener("click", () => act(false));
  }

  // ------------------------------------------------------------------ decision log
  function renderLog() {
    const inc = incident(state.sel);
    const seqs = new Set(inc ? inc.log_seqs : []);
    const rows = ds().log.filter((r) => state.allRecs || !inc || seqs.has(r.seq));
    $("logrows").innerHTML = rows.map((r) => {
      const cls = state.tampered === r.seq ? "bad" : ds().newSeqs.has(r.seq) ? "new" : "";
      return `<tr class="${cls}"><td>${esc(r.seq)}</td><td>${esc(r.incident_id)}</td><td>${esc(KIND[r.kind] || r.kind)}${ds().newSeqs.has(r.seq) ? " (you)" : ""}</td><td class="h">${esc(r.hash.slice(0, 16))}…</td><td class="h">${esc(r.prev_hash.slice(0, 16))}…</td></tr>`;
    }).join("");
  }

  function verify() {
    const res = Noc.verifyChain(ds().log);
    const m = $("chainmsg");
    m.className = "chainmsg " + (res.ok ? "good" : "bad");
    m.textContent = res.ok
      ? `Verified in your browser: ${res.reason}. Every hash recomputed with SHA-256.`
      : `Verification failed: ${res.reason}. The log no longer proves what the agent did.`;
  }

  function tamper() {
    const log = ds().log;
    if (state.tampered != null) {
      const r = log.find((x) => x.seq === state.tampered);
      r.body = r.original; delete r.original; state.tampered = null;
      $("tamper").textContent = "Tamper with a record";
    } else {
      const inc = incident(state.sel);
      const pick = log.find((r) => r.kind === "conclusion" && (!inc || inc.log_seqs.includes(r.seq))) || log[0];
      pick.original = pick.body;
      pick.body = pick.body.replace(/"root_cause":"[a-z_]+"/, '"root_cause":"unknown"');
      state.tampered = pick.seq;
      $("tamper").textContent = "Undo the tampering";
    }
    renderLog();
    verify();
  }

  // ------------------------------------------------------------------ playback and wiring
  function renderAll() {
    renderKpis(); renderTimeline(); renderQueue(); renderDetail(); renderLog();
  }

  function select(id) {
    state.sel = id;
    renderTimeline(); renderQueue(); renderDetail(); renderLog();
  }

  function stop() {
    if (state.playing) clearInterval(state.playing);
    state.playing = null;
    $("play").textContent = "Replay the day";
  }

  function play() {
    if (state.playing) { stop(); return; }
    state.cursor = 0; state.sel = null;
    $("play").textContent = "Pause";
    const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    state.playing = setInterval(() => {
      state.cursor = Math.min(state.cursor + (reduce ? 120 : 10), day().minutes);
      const newest = day().incidents.filter((i) => i.investigated_minute <= state.cursor).pop();
      if (newest && newest.incident_id !== state.sel) state.sel = newest.incident_id;
      renderAll();
      if (state.cursor >= day().minutes) { stop(); state.cursor = null; renderAll(); }
    }, reduce ? 600 : 140);
  }

  function loadDay(i) {
    stop();
    if (state.tampered != null) tamper();
    state.day = i; state.cursor = null;
    const first = day().incidents.find((x) => x.proposal);
    state.sel = first ? first.incident_id : null;
    $("chainmsg").textContent = "";
    renderAll();
  }

  $("day").innerHTML = DATA.days.map((d, i) => `<option value="${i}">${esc(d.label)}</option>`).join("");
  $("day").addEventListener("change", (e) => loadDay(Number(e.target.value)));
  $("play").addEventListener("click", play);
  $("verify").addEventListener("click", verify);
  $("tamper").addEventListener("click", tamper);
  $("allrecs").addEventListener("change", (e) => { state.allRecs = e.target.checked; renderLog(); });
  $("queue").addEventListener("click", (e) => { const b = e.target.closest("button[data-id]"); if (b) select(b.dataset.id); });
  $("tl").addEventListener("click", (e) => { const g = e.target.closest(".mk"); if (g) select(g.dataset.id); });
  const ro = new ResizeObserver(() => renderTimeline());
  ro.observe($("tl"));
  loadDay(0);
}
