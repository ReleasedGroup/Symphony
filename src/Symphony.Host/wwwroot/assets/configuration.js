import { el, html, icon, request, send } from "./ui.js";
import { addMcpServer } from "./codex-mcp.js";
import { mountCodexAccount } from "./codex-account.js";
import { chooseCodexModel } from "./codex-models.js";

const files = {
  workflow: ["WORKFLOW.md", "YAML + Markdown", "file-text"],
  codex: ["config.toml", "Codex", "file-code"],
  host: ["appsettings.json", "Symphony host", "brackets"],
  tools: ["tool-catalog.json", "Marketplace tools", "plug"]
};
const entries = new Map();
let active = "workflow", available = ["workflow", "codex", "host"], workflowPart = "frontMatterText";
const endpoint = key => key === "workflow" ? "/api/v1/workflow" : "/api/v1/config/" + key;
export function invalidateToolCatalog() {
  const entry = entries.get("tools");
  if (!entry?.dirty && !entry?.busy) entries.delete("tools");
}
export const hasDraft = () => [...entries.values()].some(entry => entry.dirty);

export async function openConfig(key) {
  active = Object.hasOwn(files, key) ? key : "workflow";
  draw();
  const selected = active;
  try {
    const result = await request("/api/v1/config");
    available = ["workflow", ...result.data.filter(k => Object.hasOwn(files, k))];
  } catch { /* The workflow endpoint also supports older installs. Each file reports its own errors. */ }
  if (selected !== active) return;
  if (!available.includes(active) && active !== "codex") active = "workflow";
  if (!entries.has(active)) await read(active);
  draw();
}

function fromDocument(key, data, access) {
  return { original: data, draft: structuredClone(data), readOnly: access === "read-only",
    managed: access === "scoped" || data.managed, dirty: false, busy: false, message: "", error: false,
    masked: key === "workflow" ? data.hasMaskedTrackerApiKey : data.hasMaskedValues };
}

async function read(key) {
  const prior = entries.get(key);
  if (prior?.busy) return;
  entries.set(key, { ...prior, busy: true });
  draw();
  try {
    const { data, headers } = await request(endpoint(key));
    entries.set(key, fromDocument(key, data, headers.get("X-Symphony-Workflow-Access")));
  } catch (error) { entries.set(key, { ...prior, busy: false, error: true, message: error.message }); }
  if (key === active) draw();
}

function guidance(key, entry) {
  if (key === "codex") return entry?.managed ?
    "Choose a model and reasoning level, edit the instance TOML or add an MCP from the tool catalog. The deployment supplies the provider and sandbox." :
    "Choose a model and reasoning level, edit the service account’s TOML or add an HTTPS MCP server.";
  if (key === "tools") return "Choose the MCP tools and web hosts workers can use, and the GitHub Actions workflows they can publish.";
  if (key === "host") return entry?.managed ?
    "Set logging levels, coordination lease TTL and runtime defaults. Restart Symphony to apply startup settings. Azure supplies identity, storage and HTTP binding." :
    "Set host options, logging, storage and coordination. Environment overrides take precedence. Restart Symphony to apply startup settings.";
  return entry?.managed ?
    "Edit worker instructions, tracker filters, polling, capacity, retries, cleanup and timeouts. Azure supplies the repository, worktree paths, hooks and sandbox." :
    "Symphony reloads workflow settings and worker instructions on its next workflow access.";
}

function draw() {
  const panel = el("view-config"), oldSource = el("config-source");
  const sameFile = panel.dataset.file === active;
  const focused = sameFile && document.activeElement && panel.contains(document.activeElement) ? document.activeElement : null;
  const entry = entries.get(active);
  const [name, type, glyph] = files[active];
  const choice = available.map(k => `<a href="#config/${k}" class="file-choice" ${active === k ? 'aria-current="page"' : ""}>
    ${icon(files[k][2])}<span><strong>${files[k][0]}</strong><small>${files[k][1]}</small></span>${entries.get(k)?.dirty ? '<b title="Unsaved changes">●</b>' : ""}</a>`).join("");
  const field = active === "workflow" ? workflowPart : "text";
  const label = active === "codex" ? "TOML source" : active !== "workflow" ? name : field === "frontMatterText" ? "Workflow YAML" : "Worker instructions";
  const revision = entry?.original?.contentRevision || entry?.original?.revision;
  panel.dataset.file = active;
  panel.innerHTML = `<div class="config-grid"><nav class="panel file-list" aria-label="Configuration"><h2>Files</h2>${choice}
    <button type="button" class="project-setting" data-open-project-colour aria-haspopup="dialog"><span class="colour-dot" aria-hidden="true"></span>Project colour</button></nav>
    <section class="panel editor" id="workflow-editor"><div class="editor-head"><span class="file-icon">${icon(glyph)}</span>
      <div><h2>${name}</h2><small>${type}</small></div><span class="editor-state" id="edit-state"></span></div>
    <p class="editor-guidance">${html(guidance(active, entry))}</p>
    ${active === "codex" && entry?.original && !entry.readOnly ? '<section class="codex-account" aria-label="Codex account"><h3>Codex account</h3><span>Reading account…</span></section>' : ""}
    ${active === "workflow" && entry?.original ? `<div class="segment" aria-label="Workflow sections">
      <button data-part="frontMatterText" aria-pressed="${field === "frontMatterText"}">Workflow YAML</button>
      <button data-part="promptTemplate" aria-pressed="${field === "promptTemplate"}">Worker instructions</button></div>` : ""}
    ${entry?.original ? `<div class="${["codex", "tools"].includes(active) ? "source-toolbar" : "sr-only"}"><label for="config-source">${label}</label>
      ${active === "codex" && !entry.readOnly ? `<div class="source-actions"><button class="button" data-edit="model" ${entry.busy ? "disabled" : ""}>${icon("adjustments-horizontal")} Model and reasoning</button>
        <button class="button" data-edit="mcp" ${entry.busy ? "disabled" : ""}>${icon("plug")} Add MCP server</button></div>` : ""}
      ${active === "tools" && !entry.readOnly ? `<button class="button" data-edit="trust-workflows" aria-haspopup="dialog" ${entry.busy ? "disabled" : ""}>${icon("git-branch")} Trusted workflows</button><a class="button" href="#environments">${icon("stack-2")} Environments</a>` : ""}</div>
      <textarea id="config-source" class="source" spellcheck="false" autocapitalize="off" autocomplete="off" ${entry.busy || entry.readOnly ? "readonly" : ""}>
${html(entry.draft[field])}</textarea>
      <div class="editor-meta"><span>${icon("git-branch")} Revision <code>${html(revision?.slice(0, 9).toLowerCase() || "unknown")}</code></span>
      <span id="line-count"></span></div>` : entry?.message ? "" : '<p class="loading">Reading file…</p>'}
    ${entry?.masked ? '<p class="notice">Credentials are masked. Leave their placeholders at the same keys to preserve them.</p>' : ""}
    ${entry?.readOnly ? '<p class="notice">This installation exposes a read-only workflow.</p>' : ""}
    <div class="editor-feedback" id="edit-feedback" role="status"></div>
    <div class="editor-actions"><button class="button" data-edit="reload" ${entry?.busy ? "disabled" : ""}>${icon("refresh")} Reload</button>
    ${active === "workflow" && (entry?.managed || entry?.readOnly) ? '<button class="button" data-edit="report">Reporting options</button>' : ""}
    <span class="spacer"></span>
    ${entry?.original && !entry?.readOnly ? '<button class="button" data-edit="validate">Validate</button><button class="button primary" data-edit="save">Save changes</button>' : ""}
    </div></section></div>`;
  const account = panel.querySelector(".codex-account");
  if (account) void mountCodexAccount(account);
  chrome();
  const source = el("config-source");
  if (sameFile && oldSource && source) {
    source.setSelectionRange(oldSource.selectionStart, oldSource.selectionEnd);
    source.scrollTop = oldSource.scrollTop;
  }
  if (focused && focused === oldSource && source) source.focus({ preventScroll: true });
  else if (focused?.dataset.edit) {
    const action = panel.querySelector(`[data-edit="${focused.dataset.edit}"]`);
    (action && !action.disabled ? action : source)?.focus({ preventScroll: true });
  }
}

function chrome() {
  const entry = entries.get(active);
  el("edit-state").textContent = entry?.busy ? "Working…" : entry?.dirty ? "Unsaved changes" : entry?.original ? "Saved" : "";
  el("edit-state").classList.toggle("dirty", !!entry?.dirty);
  const feedback = el("edit-feedback"), msg = entry?.message || (entry?.original?.validationError?.message || entry?.original?.validationError);
  feedback.innerHTML = msg ? `<div class="notice ${entry?.error || entry?.original?.validationError ? "error" : "success"}">${html(msg)}</div>` : "";
  const source = el("config-source");
  if (source) el("line-count").textContent = source.value.split("\n").length + " lines";
  const save = document.querySelector('[data-edit="save"]'), validate = document.querySelector('[data-edit="validate"]');
  if (save) save.disabled = !entry.dirty || entry.busy;
  if (validate) validate.disabled = entry.busy;
  const model = document.querySelector('[data-edit="model"]');
  if (model) model.disabled = entry.busy || (!!entry.original.validationError && !entry.dirty);
}

function changeSource(value) {
  const entry = entries.get(active);
  if (!entry || entry.readOnly || entry.busy) return;
  entry.draft[active === "workflow" ? workflowPart : "text"] = value;
  entry.dirty = ["frontMatterText", "promptTemplate", "text"].some(k => entry.draft[k] !== entry.original[k]);
  entry.message = ""; entry.error = false;
  chrome();
}

document.addEventListener("input", event => {
  if (event.target.id === "config-source") changeSource(event.target.value);
});

async function write(key, validate) {
  const entry = entries.get(key);
  if (!entry?.draft || entry.busy || entry.readOnly) return;
  entry.busy = true; entry.message = ""; draw();
  try {
    const body = key === "workflow" ? entry.draft : { text: entry.draft.text, expectedRevision: entry.original.revision };
    const data = await send(endpoint(key) + (validate ? "/validate" : ""), validate ? "POST" : "PUT", body);
    if (data.valid === false) throw new Error(data.error.message);
    if (validate) { entry.message = "Validation passed."; entry.error = false; }
    else {
      Object.assign(entry, fromDocument(key, data, entry.managed ? "scoped" : null));
      entry.message = files[key][0] + " saved.";
    }
  } catch (error) { entry.error = true; entry.message = error.message; }
  finally { entry.busy = false; if (active === key) draw(); }
}

document.addEventListener("click", event => {
  const part = event.target.closest("[data-part]")?.dataset.part;
  if (part) { workflowPart = part; draw(); document.querySelector(`[data-part="${part}"]`)?.focus(); return; }
  const action = event.target.closest("[data-edit]")?.dataset.edit;
  if (action === "reload" && (!entries.get(active)?.dirty || window.confirm("Discard your unsaved changes and reload this file?"))) void read(active);
  if (action === "save" || action === "validate") void write(active, action === "validate");
  if (action === "mcp" || action === "model") void editCodexDraft(action);
  if (action === "report") void reporting();
  if (action === "trust-workflows") editTrustedWorkflows();
});

async function editCodexDraft(action) {
  const entry = entries.get("codex");
  if (active !== "codex" || !entry?.draft || entry.busy || entry.readOnly) return;
  const text = entry.draft.text;
  const updated = action === "model" ? await chooseCodexModel(text) : await addMcpServer(text, entry.original.revision, entry.managed);
  if (updated === undefined || active !== "codex" || entries.get("codex") !== entry || entry.draft.text !== text) return;
  const source = el("config-source");
  source.value = updated;
  changeSource(updated);
  if (action === "model") {
    entry.message = "Model settings added to the draft. Save changes to use them for new sessions.";
    chrome(); return;
  }
  source.focus();
  source.setSelectionRange(source.value.length, source.value.length);
  source.scrollTop = source.scrollHeight;
}

function editTrustedWorkflows() {
  const entry = entries.get("tools");
  if (active !== "tools" || !entry?.draft || entry.readOnly || entry.busy) return;
  const original = entry.draft.text;
  let catalog;
  try {
    catalog = JSON.parse(original);
    if (!catalog || Array.isArray(catalog) || typeof catalog !== "object" ||
        ("trustedWorkflowPaths" in catalog && !Array.isArray(catalog.trustedWorkflowPaths))) throw new Error();
  } catch {
    entry.error = true; entry.message = "Correct the tool catalog JSON before editing trusted workflows.";
    chrome(); return;
  }

  const dialog = document.createElement("dialog");
  dialog.className = "mcp-dialog";
  dialog.setAttribute("aria-labelledby", "trusted-workflow-title");
  dialog.innerHTML = `<form><h2 id="trusted-workflow-title">Trusted workflows</h2>
    <p>Workers can publish and merge changes to each listed GitHub Actions workflow in this repository.</p>
    <fieldset class="mcp-fields"><label for="trusted-workflow-paths">Workflow paths</label>
      <textarea id="trusted-workflow-paths" rows="4" spellcheck="false" autocapitalize="off"
        aria-describedby="trusted-workflow-hint" placeholder=".github/workflows/cd-release.yml"></textarea>
      <small id="trusted-workflow-hint">Enter one exact YAML path per line. An empty list blocks workflow changes.
        A classic GitHub token needs the workflow scope. Fine-grained tokens need Workflows write access.</small></fieldset>
    <p role="status"></p><div class="editor-actions"><button class="button" type="button">Cancel</button>
      <button class="button primary" type="submit">Apply to draft</button></div></form>`;
  const paths = dialog.querySelector("textarea"), apply = dialog.querySelector("[type=submit]");
  paths.value = (catalog.trustedWorkflowPaths || []).join("\n");
  dialog.querySelector("[type=button]").onclick = () => dialog.close();
  dialog.querySelector("form").onsubmit = async event => {
    event.preventDefault();
    if (apply.disabled) return;
    const changed = paths.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    if (JSON.stringify(changed) === JSON.stringify(catalog.trustedWorkflowPaths || [])) {
      dialog.close(); return;
    }
    apply.disabled = true; paths.readOnly = true;
    const status = dialog.querySelector("[role=status]");
    status.textContent = "Validating workflow paths…";
    const text = JSON.stringify({ ...catalog, trustedWorkflowPaths: changed }, null, 2) + "\n";
    try {
      const result = await send(endpoint("tools") + "/validate", "POST", { text, expectedRevision: entry.original.revision });
      if (result.valid === false) throw new Error(result.error.message);
      if (!dialog.open || active !== "tools" || entries.get("tools") !== entry || entry.draft.text !== original) return;
      el("config-source").value = text;
      changeSource(text);
      entry.message = "Trusted workflows updated in the draft. Save changes to apply them.";
      chrome(); dialog.close();
    } catch (error) { status.textContent = error.message; }
    finally { apply.disabled = false; paths.readOnly = false; }
  };
  document.body.append(dialog);
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  dialog.showModal();
}

async function reporting() {
  const dialog = document.createElement("dialog");
  dialog.setAttribute("aria-labelledby", "reporting-title");
  dialog.innerHTML = '<form method="dialog"><h2 id="reporting-title">Worker reporting options</h2><fieldset disabled><legend>Include in future handoffs</legend></fieldset><p role="status">Loading…</p><div class="editor-actions"><button class="button">Close</button><button type="button" class="button primary" disabled>Save options</button></div></form>';
  document.body.append(dialog); dialog.addEventListener("close", () => dialog.remove(), { once: true }); dialog.showModal();
  const status = dialog.querySelector("[role=status]"), fieldset = dialog.querySelector("fieldset"), save = dialog.querySelector(".primary");
  try {
    const { data } = await request("/api/v1/reporting-options");
    for (const [key, text] of Object.entries(data.instructions)) {
      const label = document.createElement("label"), checkbox = document.createElement("input");
      checkbox.type = "checkbox"; checkbox.value = key; checkbox.checked = data.selected.includes(key);
      label.append(checkbox, text); fieldset.append(label);
    }
    status.textContent = ""; fieldset.disabled = save.disabled = false;
    save.onclick = async () => {
      fieldset.disabled = save.disabled = true;
      try {
        const result = await send("/api/v1/reporting-options", "PUT", { revision: data.revision,
          selected: [...fieldset.querySelectorAll(":checked")].map(c => c.value) });
        data.revision = result.revision; status.textContent = "Saved for future handoffs.";
      } catch (error) { status.textContent = error.message; }
      finally { fieldset.disabled = save.disabled = false; }
    };
  } catch (error) { status.textContent = error.message; }
}
