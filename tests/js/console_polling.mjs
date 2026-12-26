// Runs the console's real <script> against a fake DOM, fake API and a manual timer, and checks that
// the timeline keeps updating after an approval decision until the incident is terminal.
// Usage: node tests/js/console_polling.mjs <path to console.html>
import { readFileSync } from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const html = readFileSync(process.argv[2], "utf8");
const script = html.slice(html.lastIndexOf("<script>") + 8, html.lastIndexOf("</script>"));

// ---- fake server: awaiting_approval -> (decision) running x2 polls -> resolved
const ID = "inc-1";
let stage = "awaiting", runningPolls = 0, posted = null;
const req = { approval_id: 7, plan_hash: "a".repeat(64), diagnosis: { root_cause_category: "lock_contention", root_cause: "blocker" },
              assessment: { sufficient: true }, plan: [{ action: "kill_db_session", params: { pid: "1" }, risk: "medium", requires_approval: true }] };
const events = () => {
  const ev = [{ ts: "2026-12-26T10:00:00Z", node: "approval_gate", event_type: "interrupt", payload: {} }];
  if (stage !== "awaiting") ev.push({ ts: "2026-12-26T10:00:04Z", node: "execution_policy", event_type: "executed", payload: { action: "kill_db_session", params: { pid: "1" }, status: "succeeded", execution_id: "x1" } });
  if (stage !== "awaiting") ev.push({ ts: "2026-12-26T10:00:05Z", node: "execute_remediation", event_type: "executed", payload: { action: "kill_db_session", status: "succeeded" } });
  if (stage === "resolved") ev.push({ ts: "2026-12-26T10:00:09Z", node: "verify", event_type: "verified", payload: { state: "recovered", healthy: true, next: "report" } });
  return ev;
};
function route(path, opts) {
  if (path === "/scenarios") return [];
  if (path.startsWith("/incidents?")) return [];
  if (path === `/incidents/${ID}`) {
    if (stage === "running" && ++runningPolls > 2) stage = "resolved";
    return { id: ID, environment_id: "lock@x", status: stage === "awaiting" ? "awaiting_approval" : stage === "running" ? "remediating" : "resolved",
             running: stage === "running", title: "t", report_md: stage === "resolved" ? "REPORT-DONE" : null };
  }
  if (path === `/incidents/${ID}/events`) return events();
  if (path === `/incidents/${ID}/approval` && opts?.method === "POST") { posted = JSON.parse(opts.body); stage = "running"; return { status: "remediating" }; }
  if (path === `/incidents/${ID}/approval`) { if (stage !== "awaiting") throw new Error("404"); return req; }
  throw new Error("unexpected " + path);
}
const fetch = async (path, opts) => {
  try { const data = route(path, opts); return { ok: true, headers: { get: () => "application/json" }, json: async () => data, text: async () => "" }; }
  catch (e) { return { ok: false, status: 404, headers: { get: () => "text/plain" }, text: async () => e.message }; }
};

// ---- fake DOM and timers
const els = {};
const el = (id) => (els[id] ??= { id, innerHTML: "", value: id === "approver" ? "alice" : "", disabled: false, onclick: null,
                                   classList: { add() {}, remove() {} }, querySelectorAll: () => [] });
let buttons = [];
const document = {
  getElementById: el,
  querySelectorAll: (sel) => sel === "[data-d]" ? (buttons = ["approve", "partial", "reject"].map(d => ({ dataset: { d }, onclick: null }))) : [],
};
const intervals = new Map(); let nextId = 1;
const ctx = vm.createContext({ document, fetch, alert: (m) => { throw new Error("alert: " + m); }, console,
  setInterval: (fn) => { intervals.set(nextId, fn); return nextId++; }, clearInterval: (id) => intervals.delete(id),
  Date, JSON, Promise, Object, String, Math, Error, URLSearchParams, location: { search: "" } });
vm.runInContext(script, ctx);
const flush = () => new Promise((r) => setImmediate(r));
const tick = async () => { for (const fn of [...intervals.values()]) await fn(); for (let i = 0; i < 5; i++) await flush(); };

// ---- scenario
await vm.runInContext(`open("${ID}")`, ctx);
await flush();
assert.match(el("detail").innerHTML, /Approval required/, "approval form is shown");
assert.equal(intervals.size, 0, "polling pauses while the approval form is on screen");

const approve = buttons.find((b) => b.dataset.d === "approve");
await approve.onclick();
for (let i = 0; i < 5; i++) await flush();
assert.deepEqual([posted.approval_id, posted.plan_hash], [7, "a".repeat(64)], "decision is bound to the pending plan");
assert.equal(intervals.size, 1, "polling resumes after the decision");

for (let i = 0; i < 6 && intervals.size; i++) await tick();
assert.match(el("detail").innerHTML, /REPORT-DONE/, "the report appears without a manual refresh");
assert.match(el("detail").innerHTML, /recovered/, "the verification step appears without a manual refresh");
assert.equal(intervals.size, 0, "polling stops once the incident is terminal");
assert.doesNotMatch(el("detail").innerHTML, /execution refused/, "a successful execution is not shown as refused");
console.log("console polling ok");
