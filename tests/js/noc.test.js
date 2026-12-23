// Checks the browser-side verifier against SHA-256 test vectors and against the decision log the
// Python agent recorded in docs/demo/data.js. Run with: node --test tests/js
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const Noc = require("../../docs/demo/noc.js");

function loadData() {
  const file = path.join(__dirname, "..", "..", "docs", "demo", "data.js");
  const sandbox = { window: {} };
  vm.runInNewContext(fs.readFileSync(file, "utf8"), sandbox);
  return sandbox.window.NOC_DATA;
}

test("sha256 matches Node's own SHA-256 across block boundaries and Unicode", () => {
  const ref = (t) => require("node:crypto").createHash("sha256").update(t, "utf8").digest("hex");
  assert.equal(Noc.sha256("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  for (let n = 0; n < 200; n++) assert.equal(Noc.sha256("x".repeat(n)), ref("x".repeat(n)), `length ${n}`);
  for (const t of ["a".repeat(1000), "Ünïcode ✓ 中文", "{\"a\":1}"]) assert.equal(Noc.sha256(t), ref(t));
});

test("canonical JSON sorts keys and drops spaces like the Python side", () => {
  assert.equal(Noc.canonical({ b: [1, "x"], a: { d: null, c: true } }), '{"a":{"c":true,"d":null},"b":[1,"x"]}');
});

test("every recorded day's decision log verifies in the browser code", () => {
  const data = loadData();
  assert.ok(data.simulated);
  for (const day of data.days) {
    const res = Noc.verifyChain(day.log);
    assert.ok(res.ok, `${day.label}: ${res.reason}`);
  }
});

test("each proposal hash is the SHA-256 of the proposal the approver sees", () => {
  for (const day of loadData().days) {
    for (const inc of day.incidents) {
      if (!inc.proposal) continue;
      assert.equal(Noc.sha256(inc.proposal.canonical), inc.proposal.hash, inc.incident_id);
    }
  }
});

test("an edited record or a removed record breaks the chain", () => {
  const log = loadData().days[0].log.map((r) => ({ ...r }));
  const edited = log.map((r) => ({ ...r }));
  edited[4].body = edited[4].body.replace('"kind":', '"kind" :');
  assert.deepEqual(Noc.verifyChain(edited).seq, log[4].seq);
  const removed = log.filter((_, i) => i !== 6);
  assert.equal(Noc.verifyChain(removed).ok, false);
});

test("records the console appends extend the chain", () => {
  const log = loadData().days[0].log.map((r) => ({ ...r }));
  Noc.appendRecord(log, "INC-0002", "approval", { approver: "ops.lead@example.com", status: "approved" }, "t1");
  Noc.appendRecord(log, "INC-0002", "execution", { status: "dry_run" }, "t2");
  assert.ok(Noc.verifyChain(log).ok);
});

test("approval rules: agent identity, hash binding and two different approvers", () => {
  const req = { hash: "h1", approvals: [], status: "pending" };
  assert.match(Noc.checkApproval(req, "agent:noc-agent", "h1", "agent:noc-agent"), /cannot approve/);
  assert.match(Noc.checkApproval(req, "ops.lead@example.com", "h2", "agent:noc-agent"), /hash mismatch/);
  assert.equal(Noc.checkApproval(req, "ops.lead@example.com", "h1", "agent:noc-agent"), null);
  req.approvals.push({ approver: "ops.lead@example.com" });
  assert.match(Noc.checkApproval(req, "ops.lead@example.com", "h1", "agent:noc-agent"), /different approver/);
});
