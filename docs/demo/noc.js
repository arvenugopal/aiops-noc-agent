// Hashing and decision-log checks for the NOC console. Same rules as decision_log.py and
// approval.py, so the browser can verify what the agent recorded without trusting the page.
// Plain script: loads in a browser (window.Noc) and in Node (module.exports) for the tests.
(function (root) {
  "use strict";

  const K = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];

  function utf8(text) {
    if (typeof TextEncoder !== "undefined") return new TextEncoder().encode(text);
    const bin = unescape(encodeURIComponent(text)); // UTF-8 bytes as a binary string
    return Uint8Array.from(bin, (ch) => ch.charCodeAt(0));
  }

  // SHA-256 in plain JavaScript, so it also works when the page is opened from disk.
  function sha256(text) {
    const msg = utf8(text);
    const len = msg.length;
    const padded = new Uint8Array(((len + 9 + 63) >> 6) << 6);
    padded.set(msg);
    padded[len] = 0x80;
    const view = new DataView(padded.buffer);
    view.setUint32(padded.length - 8, Math.floor(len / 0x20000000), false);
    view.setUint32(padded.length - 4, (len * 8) >>> 0, false);
    const h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    const w = new Uint32Array(64);
    const rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let off = 0; off < padded.length; off += 64) {
      for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4, false);
      for (let i = 16; i < 64; i++) {
        const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
        const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      let [a, b, c, d, e, f, g, hh] = h;
      for (let i = 0; i < 64; i++) {
        const t1 = (hh + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + w[i]) >>> 0;
        const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
        hh = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0; h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
      h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0; h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + hh) >>> 0;
    }
    return h.map((x) => x.toString(16).padStart(8, "0")).join("");
  }

  // json.dumps(obj, sort_keys=True, separators=(",", ":")) for the strings, integers, lists and
  // objects the console writes itself. Records recorded by Python keep Python's exact text.
  function canonical(value) {
    if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
    if (value && typeof value === "object") {
      return "{" + Object.keys(value).sort().map((k) => JSON.stringify(k) + ":" + canonical(value[k])).join(",") + "}";
    }
    return JSON.stringify(value === undefined ? null : value);
  }

  const GENESIS = "0".repeat(64);

  // Walk the chain: each record must point at the one before and hash to what it claims.
  function verifyChain(records) {
    let prev = GENESIS;
    for (const r of records) {
      if (r.prev_hash !== prev) return { ok: false, seq: r.seq, reason: `chain broken before record ${r.seq}` };
      if (sha256(r.prev_hash + r.body) !== r.hash) return { ok: false, seq: r.seq, reason: `record ${r.seq} was modified` };
      prev = r.hash;
    }
    return { ok: true, seq: null, reason: `chain intact, ${records.length} records` };
  }

  function appendRecord(records, incidentId, kind, payload, at) {
    const last = records[records.length - 1];
    const seq = last ? last.seq + 1 : 1;
    const prev = last ? last.hash : GENESIS;
    const body = canonical({ at, incident_id: incidentId, kind, payload, seq });
    const rec = { seq, incident_id: incidentId, kind, at, prev_hash: prev, hash: sha256(prev + body), body };
    records.push(rec);
    return rec;
  }

  // The approval rules from approval.py that a person can trip over in the console.
  function checkApproval(request, approver, seenHash, agentIdentity) {
    if (!approver || approver === agentIdentity || approver.startsWith("agent:")) {
      return "The agent cannot approve its own proposals.";
    }
    if (seenHash !== request.hash) {
      return "Refused: what you are approving no longer matches the proposal the agent made (hash mismatch).";
    }
    if (request.approvals.some((a) => a.approver === approver)) {
      return `${approver} already approved. A second, different approver is required.`;
    }
    if (request.status !== "pending") return `This request is already ${request.status}.`;
    return null;
  }

  const api = { sha256, canonical, verifyChain, appendRecord, checkApproval, GENESIS };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Noc = api;
})(typeof window !== "undefined" ? window : globalThis);
