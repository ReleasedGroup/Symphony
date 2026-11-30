// Drive the shipped browser module through delayed snapshots, stale stream callbacks
// and tab visibility changes without a network connection or real-time sleeps.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { resolve } = require("node:path");
const assets = resolve(__dirname, "../../src/Symphony.Host/wwwroot/assets");
const url = source => "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const ui = url(fs.readFileSync(resolve(assets, "ui.js"), "utf8"));
const moduleUrl = url(fs.readFileSync(resolve(assets, "logs.js"), "utf8").replace('"./ui.js"', JSON.stringify(ui)));
const elements = new Map();
function element(id) {
  if (!elements.has(id)) {
    const node = new EventTarget();
    Object.assign(node, { id, value: "", textContent: "", innerHTML: "", childElementCount: 0,
      classList: { toggle() {} }, setAttribute() {}, replaceChildren() {}, focus() {},
      append(child) { child.parentElement = this; } });
    elements.set(id, node);
  }
  return elements.get(id);
}
global.document = Object.assign(new EventTarget(), { getElementById: element, querySelector: element, hidden: false });
global.window = Object.assign(new EventTarget(), { scrollY: 0 });
global.getComputedStyle = () => ({ overflowY: "visible" });
const prefs = new Map();
global.localStorage = { getItem: k => prefs.get(k), setItem: (k,v) => prefs.set(k,v) };
element("view-logs").append(element("log-panel"));
element("log-detail").value = "significant";
global.history = { state: null, replaceState(_state, _title, url) { this.url = url; } };
const streams = [], snapshots = [];
global.EventSource = class extends EventTarget {
  constructor(path) { super(); this.url = new URL(path, "http://localhost"); streams.push(this); }
  close() { this.closed = true; }
};
global.fetch = (path, options) => new Promise(resolveSnapshot => {
  snapshots.push({ path, signal: options.signal, finish(cursor) {
    resolveSnapshot(new Response(JSON.stringify({ cursor, entries: [] }), { headers: { "Content-Type": "application/json" } }));
  } });
});
const settle = () => new Promise(setImmediate);
function toggleFollow(value) {
  element("log-follow").checked = value;
  element("log-follow").dispatchEvent(new Event("change"));
}

(async () => {
  const { showLogs } = await import(moduleUrl);
  showLogs(false);
  assert.equal(snapshots.length, 0);
  element("log-drawer-toggle").dispatchEvent(new Event("click"));
  snapshots.at(-1).finish(5); await settle();
  assert.equal(streams.length, 0);
  toggleFollow(true);
  assert.equal(streams[0].url.searchParams.get("after"), "5");
  assert.equal(prefs.get("symphony.followLiveLogs"), "true");
  showLogs(true);
  assert.equal(snapshots.length, 1); assert.equal(streams.length, 1);
  streams[0].dispatchEvent(Object.assign(new Event("cursor"), { lastEventId: "8" }));
  toggleFollow(false); assert.ok(streams[0].closed);
  streams[0].dispatchEvent(Object.assign(new Event("cursor"), { lastEventId: "777" }));
  toggleFollow(true); assert.equal(streams.at(-1).url.searchParams.get("after"), "8");
  document.hidden = true; document.dispatchEvent(new Event("visibilitychange"));
  assert.ok(streams.at(-1).closed);
  document.hidden = false; document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(streams.at(-1).url.searchParams.get("after"), "8");
  const old = streams.at(-1);
  showLogs(true, "#32"); const outdated = snapshots.at(-1);
  showLogs(true, "#320"); assert.ok(outdated.signal.aborted && old.closed);
  snapshots.at(-1).finish(21); await settle();
  outdated.finish(100); await settle();
  assert.equal(streams.at(-1).url.searchParams.get("issue"), "#320");
  assert.equal(streams.at(-1).url.searchParams.get("after"), "21");
  assert.equal(new URL(element("log-export").href, "http://localhost").searchParams.get("issue"), "#320");
  assert.equal(element("log-issue").value, "#320");
  const significant = streams.at(-1);
  element("log-detail").value = "all";
  element("log-detail").dispatchEvent(new Event("change"));
  assert.ok(significant.closed);
  assert.equal(history.url, "#logs?issue=%23320&detail=all");
  assert.equal(new URL(snapshots.at(-1).path, "http://localhost").searchParams.get("detail"), "all");
  snapshots.at(-1).finish(23); await settle();
  assert.equal(streams.at(-1).url.searchParams.get("detail"), "all");

  element("log-issue").value = "32";
  element("log-issue").dispatchEvent(new Event("input"));
  element("log-refresh").dispatchEvent(new Event("click"));
  element("log-issue").dispatchEvent(new Event("blur"));
  assert.equal(element("log-issue").value, "#32");
  assert.equal(element("log-expand").href, "#logs?issue=%2332&detail=all");
  assert.equal(new URL(element("log-export").href, "http://localhost").searchParams.get("issue"), "#32");
  snapshots.at(-1).finish(24); await settle();
  assert.equal(streams.at(-1).url.searchParams.get("issue"), "#32");
  showLogs(true, "#32", "all");
  const current = streams.at(-1);
  showLogs(false); assert.equal(element("log-panel").parentElement.id, "drawer-content"); assert.ok(!current.closed);
  element("log-detail").value = "significant";
  element("log-detail").dispatchEvent(new Event("change"));
  assert.ok(current.closed);
  const params = new URL(element("log-export").href, "http://localhost").searchParams;
  assert.equal(params.get("issue"), "#32"); assert.equal(params.has("detail"), false);
  element("log-issue").value = "";
  element("log-issue").dispatchEvent(new Event("input")); assert.equal(element("log-expand").href, "#logs");
  element("log-drawer-close").dispatchEvent(new Event("click"));
  document.dispatchEvent(new Event("visibilitychange")); assert.ok(streams.every(s => s.closed));
})().catch(error => { console.error(error); process.exitCode = 1; });
