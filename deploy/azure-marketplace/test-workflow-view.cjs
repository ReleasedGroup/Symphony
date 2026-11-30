// Exercise the shipped browser module with a small DOM adapter. The HTTP fixture keeps
// access headers and revisions explicit, including legacy read-only Marketplace images.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { resolve } = require("node:path");
const assets = resolve(__dirname, "../../src/Symphony.Host/wwwroot/assets");
const url = text => "data:text/javascript;base64," + Buffer.from(text).toString("base64");
const ui = url(fs.readFileSync(resolve(assets, "ui.js"), "utf8"));
const mcp = url(fs.readFileSync(resolve(assets, "codex-mcp.js"), "utf8").replace('"./ui.js"', JSON.stringify(ui)));
const models = url(fs.readFileSync(resolve(assets, "codex-models.js"), "utf8").replace('"./ui.js"', JSON.stringify(ui)));
const account = url(fs.readFileSync(resolve(assets, "codex-account.js"), "utf8").replace('"./ui.js"', JSON.stringify(ui)));
const elements = new Map(), listeners = {};
const element = id => {
  if (!elements.has(id)) elements.set(id, { innerHTML: "", value: "", dataset: {}, classList: { toggle() {} }, setSelectionRange() {}, focus() {}, querySelector() { return null; } });
  return elements.get(id);
};
global.document = { getElementById: element, querySelector() { return null; }, addEventListener(name, fn) { listeners[name] = fn; } };
let access = "read-only", writes = 0, revision = "abcd", source = "model = \"fixture\"\n";
let available = [];
global.fetch = async (path, options) => {
  const headers = new Headers({ "Content-Type": "application/json" });
  let body;
  if (path === "/api/v1/config") body = available;
  else if (path === "/api/v1/config/codex" && !available.includes("codex"))
    return new Response(JSON.stringify({error: {message: "Upgrade to enable instance configuration."}}), {status: 403, headers});
  else if (path === "/api/v1/workflow") {
    headers.set("X-Symphony-Workflow-Access", access);
    body = { frontMatterText: "tracker: <example>", promptTemplate: "Test instructions", contentRevision: revision };
  } else {
    if (options.method === "PUT") { writes++; const data = JSON.parse(options.body); assert.equal(data.expectedRevision, revision); source = data.text; revision = "ef12"; }
    body = { name: "config.toml", text: source, revision, managed: true };
  }
  return new Response(JSON.stringify(body), { headers });
};
(async () => {
  const { appendMcp } = await import(mcp);
  const original = '\r\n# Keep this comment\r\n[profile.fixture]\r\nmodel = "custom"';
  const generated = appendMcp(original, "docs", "https://example.com/mcp", ['list', 'a"b']);
  assert.equal(generated, original + '\r\n\r\n[mcp_servers."docs"]\r\nurl = "https://example.com/mcp"\r\nenabled_tools = ["list", "a\\"b"]\r\n');
  assert.equal(appendMcp("", "docs", "https://example.com", []), '[mcp_servers."docs"]\nurl = "https://example.com"\n');
  assert.equal(appendMcp("# existing\n\n", "docs", "https://example.com", []), '# existing\n\n[mcp_servers."docs"]\nurl = "https://example.com"\n');
  const { openConfig, hasDraft } = await import(url(fs.readFileSync(resolve(assets, "configuration.js"), "utf8")
    .replace('"./ui.js"', JSON.stringify(ui)).replace('"./codex-mcp.js"', JSON.stringify(mcp))
    .replace('"./codex-models.js"', JSON.stringify(models)).replace('"./codex-account.js"', JSON.stringify(account))));
  const panel = element("view-config");
  await openConfig("workflow");
  assert.match(panel.innerHTML, /readonly/); assert.doesNotMatch(panel.innerHTML, /data-edit="save"/);
  assert.match(panel.innerHTML, /&lt;example&gt;/); assert.match(panel.innerHTML, /Reporting options/);
  const click = action => listeners.click({target: {closest(selector) { return selector === "[data-edit]" ? {dataset: {edit: action}} : null; }}});
  await openConfig("codex");
  assert.match(panel.innerHTML, /<h2>config.toml<\/h2>/);
  assert.match(element("edit-feedback").innerHTML, /Upgrade/); assert.doesNotMatch(panel.innerHTML, /data-edit="mcp"/);
  assert.doesNotMatch(panel.innerHTML, /data-edit="model"/);
  available = ["codex", "host", "tools"]; access = "scoped";
  click("reload"); await new Promise(setImmediate);
  await openConfig("workflow");
  click("reload"); await new Promise(setImmediate);
  assert.match(panel.innerHTML, /data-edit="save"/);
  await openConfig("codex");
  assert.match(panel.innerHTML, /<label for="config-source">TOML source/);
  assert.match(panel.innerHTML, /data-edit="mcp"/);
  assert.match(panel.innerHTML, /data-edit="model"/);
  const input = element("config-source"); input.id = "config-source"; input.value = "# Draft\n" + source;
  listeners.input({ target: input }); assert.equal(hasDraft(), true);
  await openConfig("host"); await openConfig("codex"); assert.match(panel.innerHTML, /# Draft/);
  click("save"); await new Promise(setImmediate); assert.equal(writes, 1); assert.equal(hasDraft(), false);
  assert.match(element("edit-feedback").innerHTML, /config.toml saved/);
})().catch(error => { console.error(error); process.exitCode = 1; });
