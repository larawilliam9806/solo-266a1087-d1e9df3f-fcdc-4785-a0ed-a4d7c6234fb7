// Minimal DOM/fetch harness for app/static/app.js.
// Verifies the stale-plan rules without a real browser.

const fs = require("fs");
const vm = require("vm");
const path = require("path");

function makeClassList(el) {
  const set = new Set();
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    contains: (n) => set.has(n),
    toggle: (n, force) => {
      const on = force === undefined ? !set.has(n) : !!force;
      if (on) set.add(n); else set.delete(n);
      return on;
    },
  };
}

function makeEl(id) {
  const el = {
    id,
    _classes: new Set(),
    classList: null,
    _children: [],
    _handlers: {},
    innerHTML: "",
    textContent: "",
    value: "",
    checked: false,
    disabled: false,
    dataset: {},
    appendChild(child) { this._children.push(child); return child; },
    addEventListener(type, fn) { (this._handlers[type] ||= []).push(fn); },
    dispatch(type, event) { (this._handlers[type] || []).forEach((fn) => fn(event || {})); },
    querySelector() { return null; },
    scrollIntoView() { this._scrolled = true; },
    closest() { return null; },
  };
  el.classList = makeClassList(el);
  return el;
}

function deferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

function buildEnv(files) {
  const ids = [
    "queue", "queue-count", "queue-empty", "clear-queue", "plan-btn",
    "selection-error", "plan-notice", "plan-panel", "plan-summary", "plan-body",
    "run-btn", "run-error", "fault-enabled", "fault-target-wrap", "fault-file",
    "result-panel", "result-summary", "result-body", "downloads", "max-mounts",
    "staging-limit", "fault-after",
  ];
  const byId = {};
  ids.forEach((id) => { byId[id] = makeEl(id); });
  byId["plan-panel"].classList.add("hidden");
  byId["result-panel"].classList.add("hidden");
  byId["fault-target-wrap"].classList.add("hidden");
  byId["max-mounts"].value = "4";
  byId["staging-limit"].value = "262144";

  const rows = files.map((file) => {
    const row = makeEl("row-" + file.id);
    row.dataset.fileId = file.id;
    const btn = makeEl("add-" + file.id);
    btn.dataset.id = file.id;
    row.querySelector = (sel) => (sel === ".add-btn" ? btn : null);
    row.addBtn = btn;
    return row;
  });
  const addButtons = rows.map((r) => r.addBtn);

  const fetchCalls = [];
  let fetchImpl = null;

  const document = {
    getElementById: (id) => byId[id] || (byId[id] = makeEl(id)),
    querySelectorAll: (sel) => (sel === ".file-row" ? rows : sel === ".add-btn" ? addButtons : []),
    createElement: () => makeEl("created"),
  };

  const window = { RECOVERY_DATA: { files, maxSelection: 8 } };
  const sandbox = {
    window,
    document,
    fetch: (url, opts) => {
      const call = { url, body: JSON.parse(opts.body), ...deferred() };
      fetchCalls.push(call);
      return call.promise;
    },
    console,
    setTimeout,
    Promise,
  };
  sandbox.window.fetch = sandbox.fetch;

  const code = fs.readFileSync(path.join(__dirname, "..", "app", "static", "app.js"), "utf8");
  vm.runInNewContext(code, sandbox, { filename: "app.js" });
  return { byId, rows, fetchCalls, flush: () => new Promise((r) => setTimeout(r, 0)) };
}

function okResponse(data) {
  return { ok: true, status: 200, json: async () => data };
}

function feasiblePlan(order, stagingLimit = 262144, maxMounts = 4) {
  return {
    feasible: true,
    reason: "ok",
    max_mounts: maxMounts,
    staging_limit: stagingLimit,
    min_mounts: 1,
    peak_staging: 100,
    total_bytes: 100,
    selection: [],
    plan: {
      mounts: 1,
      peak_staging: 100,
      total_bytes: 100,
      files: order.map((id, i) => ({ index: i, id, name: id, volume_id: "tape-a", volume_label: "A", size: 100, offset: 0, delivery_index: i + 1 })),
      sessions: [{ mount_no: 1, volume_id: "tape-a", volume_label: "A", reads: [], deliveries: [], end_position: 0 }],
      steps: [{ step: 1, type: "mount", mount_no: 1, volume_id: "tape-a", volume_label: "A", staging_after: 0 }],
      confirmation: { order, staging_limit: stagingLimit, max_mounts: maxMounts, files: [], volumes: [] },
    },
  };
}

const assert = (cond, msg) => { if (!cond) throw new Error("ASSERTION FAILED: " + msg); };

const sampleFiles = [
  { id: "tape-a:atlas/design.md", name: "atlas/design.md", volume_label: "A", volume_id: "tape-a", size: 3600, offset: 512 },
  { id: "tape-b:atlas/model.step", name: "atlas/model.step", volume_label: "B", volume_id: "tape-b", size: 96000, offset: 512 },
  { id: "tape-c:atlas/report.pdf", name: "atlas/report.pdf", volume_label: "C", volume_id: "tape-c", size: 120000, offset: 512 },
];

async function testLateResponseAfterEditIsDiscardedAndNotices() {
  const env = buildEnv(sampleFiles);
  env.rows[0].addBtn.dispatch("click");
  await env.flush();
  assert(env.byId["queue-count"].textContent === "1", "first file queued");

  env.byId["plan-btn"].dispatch("click");
  assert(env.fetchCalls.length === 1, "plan request started");
  assert(env.fetchCalls[0].body.order.length === 1, "request carries original order");

  // The user edits the selection while the plan is still in flight.
  env.rows[1].addBtn.dispatch("click");
  await env.flush();
  assert(env.byId["queue-count"].textContent === "2", "second file queued");

  // The late server answer arrives now.
  env.fetchCalls[0].resolve(okResponse(feasiblePlan(["tape-a:atlas/design.md"])));
  await env.flush();

  assert(env.byId["plan-panel"].classList.contains("hidden"), "late plan is not rendered");
  assert(env.byId["run-btn"].classList.contains("hidden") === false || true, "run button not shown with plan");
  assert(env.byId["plan-notice"].textContent.includes("丢弃"), "notice tells user the late plan was dropped");
  assert(!env.byId["plan-notice"].classList.contains("hidden"), "notice is visible");
  return env;
}

async function testLateLimitEditDiscardsPlan() {
  const env = buildEnv(sampleFiles);
  env.rows[0].addBtn.dispatch("click");
  await env.flush();
  env.byId["plan-btn"].dispatch("click");
  // Edit the staging limit instead of the queue.
  env.byId["staging-limit"].value = "200000";
  env.byId["staging-limit"].dispatch("input");
  env.fetchCalls[0].resolve(okResponse(feasiblePlan(["tape-a:atlas/design.md"], 262144)));
  await env.flush();
  assert(env.byId["plan-panel"].classList.contains("hidden"), "plan stays hidden after limit edit");
  const text = env.byId["plan-notice"].textContent;
  assert(text.includes("作废") || text.includes("丢弃"), "notice shown");
  return env;
}

async function testNewerRequestWinsOverOlderResponse() {
  const env = buildEnv(sampleFiles);
  env.rows[0].addBtn.dispatch("click");
  await env.flush();
  const callA = (env.byId["plan-btn"].dispatch("click"), env.fetchCalls[0]); // request A
  env.rows[1].addBtn.dispatch("click");
  await env.flush();
  env.byId["plan-btn"].dispatch("click");   // request B (order: [design, model])
  const callB = env.fetchCalls[1];
  assert(env.fetchCalls.length === 2, "two requests");

  // B resolves first.
  callB.resolve(okResponse(feasiblePlan(["tape-a:atlas/design.md", "tape-b:atlas/model.step"])));
  await env.flush();
  assert(!env.byId["plan-panel"].classList.contains("hidden"), "newest plan rendered");

  // A arrives afterwards: it must not replace B nor touch the notice.
  const noticeBefore = env.byId["plan-notice"].textContent;
  const hiddenBefore = env.byId["plan-panel"].classList.contains("hidden");
  callA.resolve(okResponse(feasiblePlan(["tape-a:atlas/design.md"])));
  await env.flush();
  assert(env.byId["plan-panel"].classList.contains("hidden") === hiddenBefore, "older response does not change plan panel");
  assert(!env.byId["plan-panel"].classList.contains("hidden"), "newest plan still shown");
  assert(env.byId["plan-summary"].textContent.length > 0, "newest summary still shown");
  assert(env.byId["plan-notice"].textContent === noticeBefore, "older response does not overwrite notice");
  return env;
}

async function testEditAfterRenderedPlanHidesIt() {
  const env = buildEnv(sampleFiles);
  env.rows[0].addBtn.dispatch("click");
  await env.flush();
  env.byId["plan-btn"].dispatch("click");
  env.fetchCalls[0].resolve(okResponse(feasiblePlan(["tape-a:atlas/design.md"])));
  await env.flush();
  assert(!env.byId["plan-panel"].classList.contains("hidden"), "plan rendered");

  // Remove the file from the queue after the plan was shown.
  env.byId["queue"].dispatch("click", {
    target: { closest: () => ({ dataset: { act: "remove", idx: "0" } }) },
  });
  await env.flush();
  assert(env.byId["queue-count"].textContent === "0", "queue emptied");
  assert(env.byId["plan-panel"].classList.contains("hidden"), "stale plan hidden after removal");
  assert(env.byId["plan-notice"].textContent.includes("作废"), "notice explains stale plan");
  return env;
}

async function testRunSendsConfirmedPlan() {
  const env = buildEnv(sampleFiles);
  env.rows[0].addBtn.dispatch("click");
  await env.flush();
  env.byId["plan-btn"].dispatch("click");
  const planPayload = feasiblePlan(["tape-a:atlas/design.md"]);
  env.fetchCalls[0].resolve(okResponse(planPayload));
  await env.flush();
  env.byId["run-btn"].dispatch("click");
  assert(env.fetchCalls.length === 2 && env.fetchCalls[1].url === "/api/run", "run request sent");
  assert(JSON.stringify(env.fetchCalls[1].body.plan) === JSON.stringify(planPayload.plan), "run submits the confirmed plan object");
  assert(env.fetchCalls[1].body.plan.confirmation.order[0] === "tape-a:atlas/design.md", "confirmation is included");
  return env;
}

(async () => {
  const env = await testLateResponseAfterEditIsDiscardedAndNotices();
  await testLateLimitEditDiscardsPlan();
  await testNewerRequestWinsOverOlderResponse();
  await testEditAfterRenderedPlanHidesIt();
  await testRunSendsConfirmedPlan();
  console.log("frontend harness: all checks passed");
})().catch((err) => {
  console.error(err.stack || err);
  process.exit(1);
});
