import { el, html, icon, request, send } from "./ui.js";
import { invalidateToolCatalog } from "./configuration.js";
import { openCloudTasks } from "./environment-tasks.js";

const endpoint = "/api/v1/config/tools";
const presets = {
  web: { name: "Web tools", image: "builtin:web-tools", checks: [] },
  python: { name: "Python", image: "python:3.13-slim", checks: [{ name: "Unit tests", directory: ".", command: "python -m unittest discover -v" }] },
  node: { name: "Node.js", image: "node:24-bookworm-slim", checks: [{ name: "Unit tests", directory: ".", command: "node --test" }] },
  go: { name: "Go", image: "golang:1.26-bookworm", checks: [{ name: "Unit tests", directory: ".", command: "go test ./..." }] },
  custom: { name: "", image: "", checks: [{ name: "", directory: ".", command: "" }] }
};
const glyph = { images: "stack-2", cloud: "git-branch" };
let generation = 0, documentState, activeDialog, readOnly;
const root = () => el("view-environments");
const settings = doc => ({ images: [], cloud: [], default: null, ...JSON.parse(doc.text).developmentEnvironments });
const button = (action, label, id = "") => `<button type="button" class="button" data-env-action="${action}" data-id="${html(id)}">${html(label)}</button>`;

export async function showEnvironments(visible) {
  const current = ++generation;
  if (activeDialog?.open) activeDialog.close();
  if (!visible) return;
  documentState = null;
  root().innerHTML = '<p class="loading" role="status">Loading environments…</p>';
  try {
    const result = await request(endpoint);
    if (current !== generation) return;
    if (result.data.validationError) throw new Error(result.data.validationError);
    documentState = result.data;
    readOnly = result.headers.get("X-Symphony-Workflow-Access") === "read-only";
    draw();
  } catch (error) {
    if (current !== generation) return;
    const message = error.status === 404
      ? "Environment settings are available on Marketplace instances with the workspace worker installed."
      : error.message;
    root().innerHTML = `<div class="panel"><p class="panel-note" role="status">${html(message)}</p>
      <div class="env-foot env-actions">${button("reload", "Reload")}<a class="text-link" href="#config">Configuration</a></div></div>`;
  }
}

function draw(message = "") {
  const saved = settings(documentState);
  function section(kind, title, intro, add, none) {
    const rows = saved[kind].map(item => {
      const image = kind === "images";
      const detail = image ? (item.image === presets.web.image ? "Included with this Symphony release" : item.image)
        : item.environmentId + " · " + item.branch;
      const info = image ? [...(item.image === presets.web.image ? ["Built-in checks"] : []), ...item.checks.map(check => check.name)].join(" · ")
        : item.allowWorkers ? "Operators and issue workers" : "Operators only";
      return `<li><div class="env-mark">${icon(glyph[kind])}</div><div class="env-summary">
        <div><strong>${html(item.name)}</strong>${saved.default === item.id ? '<span class="badge good">Default</span>' : ""}</div>
        <code>${html(detail)}</code><small>${html(info)}</small></div><div class="env-actions">
        ${!image ? button("tasks", "View tasks", item.id) : ""}
        ${readOnly ? "" : button("edit-" + kind, "Edit", item.id) + button("remove-" + kind, "Remove", item.id)}</div></li>`;
    }).join("");
    return `<section class="panel env-panel"><div class="panel-head"><h2>${title}</h2>${readOnly ? "" : button("add-" + kind, add)}</div>
      <p class="panel-note">${intro}</p>${rows ? `<ul class="env-list">${rows}</ul>` : `<p class="env-empty">${none}</p>`}</section>`;
  }
  root().innerHTML = `<div class="env-panels">
    ${section("images", "Container images", "Run named checks on a disposable copy of the issue worktree. Choose an included toolset or bring an image from your registry.", "Add image", "No development images configured.")}
    ${section("cloud", "Codex Cloud", 'Send a task to a published environment using the ChatGPT account in <a href="#config/codex" class="text-link">Codex settings</a>.', "Connect environment", "No cloud environments connected.")}</div>
    <p class="env-feedback" role="status">${html(message)}</p>`;
}

function keyFor(name, saved) {
  const base = (name.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "")
    .replace(/^[^a-z]+/, "") || "environment").slice(0, 44);
  const ids = [...saved.images, ...saved.cloud].map(entry => entry.id);
  let key = base, count = 1;
  while (ids.includes(key)) key = base + "-" + ++count;
  return key;
}

function openDialog(title, contents, opener) {
  const dialog = document.createElement("dialog");
  dialog.className = "mcp-dialog env-dialog";
  dialog.setAttribute("aria-labelledby", "environment-dialog-title");
  dialog.innerHTML = `<h2 id="environment-dialog-title">${html(title)}</h2>${contents}`;
  document.body.append(dialog);
  activeDialog = dialog;
  dialog.addEventListener("close", () => {
    dialog.remove();
    if (activeDialog === dialog) activeDialog = null;
    if (!root().hidden) {
      const next = [...root().querySelectorAll("[data-env-action]")].find(b =>
        b.dataset.envAction === opener.dataset.envAction && b.dataset.id === opener.dataset.id);
      (next || root().querySelector("button"))?.focus({ preventScroll: true });
    }
  });
  dialog.querySelector("[data-cancel]")?.addEventListener("click", () => dialog.close());
  dialog.showModal();
  return dialog;
}

const field = (id, label, value, limit, placeholder = "") =>
  `<label for="env-${id}">${label}</label><input id="env-${id}" name="${id}" value="${html(value)}" maxlength="${limit}"
    placeholder="${html(placeholder)}" required autocomplete="off">`;
const footer = label => `<p class="env-feedback" role="status" data-feedback></p><button type="button" class="text-link" data-reload hidden>Reload saved settings</button>
  <div class="editor-actions"><button type="button" class="button" data-cancel>Cancel</button>
  <button type="submit" class="button primary">${label}</button></div>`;

function wireSave(dialog, kind, item, build) {
  let base = documentState;
  const current = generation;
  const form = dialog.querySelector("form"), feedback = form.querySelector("[data-feedback]"), reload = form.querySelector("[data-reload]");
  const submit = form.querySelector("[type=submit]");
  reload.onclick = async () => {
    try {
      const { data } = await request(endpoint);
      if (!dialog.open) return;
      const previous = settings(base), latest = settings(data);
      if (item && JSON.stringify(item) !== JSON.stringify(latest[kind].find(e => e.id === item.id))
          || kind === "images" && previous.default !== latest.default) {
        feedback.textContent = "This environment or the default changed. Cancel and reopen it to review the saved settings.";
        documentState = data; draw(); submit.disabled = true;
      } else {
        base = data; feedback.textContent = "Latest settings loaded. Review and save your changes.";
      }
      reload.hidden = true;
    } catch (error) { feedback.textContent = error.message; }
  };
  form.onsubmit = async event => {
    event.preventDefault();
    submit.disabled = true; reload.hidden = true; feedback.textContent = "Saving…";
    try {
      const catalog = JSON.parse(base.text), next = settings(base);
      const message = build(next);
      catalog.developmentEnvironments = next;
      const data = await send(endpoint, "PUT", { text: JSON.stringify(catalog, null, 2) + "\n", expectedRevision: base.revision });
      invalidateToolCatalog();
      if (generation === current && !root().hidden) { documentState = data; draw(message); }
      if (dialog.open) dialog.close();
    } catch (error) {
      feedback.textContent = error.message;
      reload.hidden = !/changed|revision|conflict|409/i.test(error.message);
    } finally { if (dialog.open) submit.disabled = false; }
  };
}

function addCheck(container, check) {
  const row = document.createElement("div");
  row.className = "env-check";
  const input = (name, label, value, len) => `<label>${label}<input name="${name}" required maxlength="${len}" value="${html(value)}"></label>`;
  row.innerHTML = input("checkName", "Check name", check.name, 80) + input("directory", "Working directory", check.directory, 1024) +
    input("command", "Command", check.command, 4096) + '<button type="button" class="text-link">Remove check</button>';
  row.querySelector("button").onclick = () => {
    const focus = row.nextElementSibling?.querySelector("input") || container.parentElement.querySelector("[data-add-check]");
    row.remove(); focus?.focus();
  };
  container.append(row);
  return row;
}

function editImage(item, opener) {
  const current = item || presets.web;
  const options = Object.entries(presets).map(([key, preset]) => `<option value="${key}">${html(preset.name || "Custom image")}</option>`).join("");
  const contents = `<form><div class="mcp-fields">${item ? "" : `<label for="env-preset">Start with</label><select id="env-preset">${options}</select>`}
    ${field("name", "Display name", current.name, 80)}
    ${field("image", "Container image", current.image, 512, "registry.example/team/toolchain:1.0")}
    <small>Use a tagged image or SHA-256 digest. Web tools includes PHP, Composer, Node.js and Python.</small></div>
    <label class="env-toggle"><input name="default" type="checkbox" ${item ? settings(documentState).default === item.id ? "checked" : "" : settings(documentState).images.length ? "" : "checked"}>Use as the default image</label>
    <fieldset><legend>Named checks</legend><p>Run each command in its worktree directory. Use a dot for the repository root.</p>
    <div data-checks></div><button type="button" class="button" data-add-check>Add check</button></fieldset>${footer("Save image")}</form>`;
  const dialog = openDialog(item ? "Edit container image" : "Add container image", contents, opener);
  const form = dialog.querySelector("form"), checks = form.querySelector("[data-checks]");
  function fill(preset) {
    form.elements.name.value = preset.name; form.elements.image.value = preset.image;
    checks.replaceChildren(); preset.checks.forEach(check => addCheck(checks, check));
  }
  fill(current);
  form.querySelector("select")?.addEventListener("change", event => fill(presets[event.target.value]));
  form.querySelector("[data-add-check]").onclick = () => addCheck(checks, { name: "", command: "", directory: "." }).querySelector("input").focus();
  wireSave(dialog, "images", item, next => {
    const name = form.elements.name.value.trim(), id = item?.id || keyFor(name, next);
    const image = { id, name, image: form.elements.image.value.trim(), checks: [...checks.children].map(row => ({
      name: row.querySelector("[name=checkName]").value.trim(), directory: row.querySelector("[name=directory]").value.trim(),
      command: row.querySelector("[name=command]").value.trim() })) };
    if (!image.checks.length && image.image !== presets.web.image) throw new Error("Add a named check for this image.");
    if (item) next.images[next.images.findIndex(entry => entry.id === id)] = image; else next.images.push(image);
    if (form.elements.default.checked) next.default = id;
    else if (next.default === id) next.default = null;
    return name + " saved.";
  });
}

function editCloud(item, opener) {
  const contents = `<form><p>Create and publish the environment in Codex, then connect its repository branch here.
    <a class="text-link" href="https://help.openai.com/en/articles/20001545-using-codex-cloud" target="_blank" rel="noopener">Cloud setup guide</a></p>
    <div class="mcp-fields">${field("name", "Display name", item?.name || "", 80, "Development")}
    ${field("environmentId", "Published environment ID or unique name", item?.environmentId || "", 256)}
    ${field("branch", "Remote Git branch", item?.branch || "main", 200)}</div>
    <label class="env-toggle"><input name="allowWorkers" type="checkbox" ${item?.allowWorkers ? "checked" : ""}>Allow issue workers to submit tasks</label>${footer("Save connection")}</form>`;
  const dialog = openDialog(item ? "Edit cloud environment" : "Connect cloud environment", contents, opener);
  const form = dialog.querySelector("form");
  wireSave(dialog, "cloud", item, next => {
    const name = form.elements.name.value.trim(), id = item?.id || keyFor(name, next);
    const cloud = { id, name, environmentId: form.elements.environmentId.value.trim(),
      branch: form.elements.branch.value.trim(), allowWorkers: form.elements.allowWorkers.checked };
    if (item) next.cloud[next.cloud.findIndex(entry => entry.id === id)] = cloud; else next.cloud.push(cloud);
    return name + " saved.";
  });
}

function remove(kind, item, opener) {
  const dialog = openDialog("Remove " + item.name + "?", `<form><p>Symphony will stop offering this ${kind === "images" ? "image for checks" : "connection for cloud tasks"}.</p>${footer("Remove")}</form>`, opener);
  wireSave(dialog, kind, item, next => {
    next[kind] = next[kind].filter(entry => entry.id !== item.id);
    if (next.default === item.id) next.default = null;
    return item.name + " removed.";
  });
}

document.addEventListener("click", event => {
  const opener = event.target.closest("#view-environments [data-env-action]");
  if (!opener) return;
  const [action, kind] = opener.dataset.envAction.split("-");
  if (action === "reload") { void showEnvironments(true); return; }
  if (!documentState) return;
  const saved = settings(documentState);
  if (action === "tasks") {
    const item = saved.cloud.find(row => row.id === opener.dataset.id);
    if (item) openCloudTasks(item, (title, contents) => openDialog(title, contents, opener));
    return;
  }
  if (readOnly || !saved[kind]) return;
  const item = saved[kind].find(row => row.id === opener.dataset.id);
  if (action === "remove" && item) remove(kind, item, opener);
  if (action === "edit" || action === "add") (kind === "images" ? editImage : editCloud)(item, opener);
});
