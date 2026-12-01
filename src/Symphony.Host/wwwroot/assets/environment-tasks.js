import { html, dateTime, request, send } from "./ui.js";

function taskLink(url, title) {
  return typeof url === "string" && /^https:\/\/chatgpt\.com\/codex\/tasks\/[A-Za-z0-9_-]+$/.test(url)
    ? `<a class="text-link" href="${html(url)}" target="_blank" rel="noopener">${html(title)}</a>` : html(title);
}

export function openCloudTasks(target, openDialog) {
  const endpoint = "/api/v1/config/cloud/" + encodeURIComponent(target.id) + "/tasks";
  const dialog = openDialog(target.name + " tasks", `<p class="env-task-target">${html(target.environmentId)} · ${html(target.branch)}</p>
    <div class="env-task-head"><h3>Recent tasks</h3><button type="button" class="button" data-refresh>Refresh</button></div>
    <div class="env-task-list" aria-live="polite" data-tasks></div>
    <form><div class="mcp-fields"><label for="env-prompt">New task</label>
    <textarea id="env-prompt" required maxlength="16384" rows="4" placeholder="Describe the work to run on this branch."></textarea>
    <small>Codex uses the remote branch and the connected ChatGPT account’s usage allowance.</small></div>
    <p class="env-feedback" data-result role="status"></p><button type="button" class="text-link" data-new hidden>Start a different request</button>
    <div class="editor-actions"><button class="button" type="button" data-cancel>Close</button>
    <button class="button primary" type="submit">Send task</button></div></form>`);
  const list = dialog.querySelector("[data-tasks]"), result = dialog.querySelector("[data-result]");
  const refresh = dialog.querySelector("[data-refresh]"), clear = dialog.querySelector("[data-new]");
  const form = dialog.querySelector("form"), submit = form.querySelector("[type=submit]"), prompt = form.querySelector("textarea");
  const storageKey = "symphony.cloud.request." + target.id;
  // Only the opaque receipt key survives a reload. The prompt stays in the dialog.
  let key = sessionStorage.getItem(storageKey);
  clear.hidden = !key;
  if (key) result.textContent = "An earlier request may have been sent. Refresh recent tasks, or retry with the same instructions.";
  async function loadTasks() {
    if (refresh.disabled) return;
    refresh.disabled = true; list.textContent = "Loading tasks…";
    try {
      const { data } = await request(endpoint);
      if (!dialog.open) return;
      list.innerHTML = data.tasks.length ? `<ul>${data.tasks.map(row => `<li><div>${taskLink(row.url, row.title)}
        <small>${html(row.updatedAt ? dateTime(row.updatedAt) : "")}</small></div><span class="badge">${html(row.status)}</span></li>`).join("")}</ul>`
        : "No recent tasks in this environment.";
    } catch (error) {
      list.innerHTML = html(error.message) + ' <a class="text-link" href="#config/codex">Codex settings</a>';
    } finally { refresh.disabled = false; }
  }
  refresh.onclick = loadTasks;
  clear.onclick = () => {
    key = null; sessionStorage.removeItem(storageKey); result.textContent = ""; clear.hidden = true; prompt.focus();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (!prompt.value.trim() || submit.disabled) return;
    if (!key) {
      key = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
      sessionStorage.setItem(storageKey, key);
    }
    submit.disabled = true; clear.hidden = true; result.textContent = "Submitting task…"; prompt.readOnly = true;
    try {
      const data = await send(endpoint, "POST", { prompt: prompt.value, requestKey: key });
      key = null; sessionStorage.removeItem(storageKey); prompt.value = "";
      if (dialog.open) { result.innerHTML = "Task submitted. " + taskLink(data.url, "Open in Codex"); void loadTasks(); }
    } catch (error) {
      result.textContent = error.message; clear.hidden = false;
    } finally { submit.disabled = false; prompt.readOnly = false; }
  };
  void loadTasks();
}
