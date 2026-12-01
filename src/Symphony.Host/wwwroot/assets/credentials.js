import { el, html, icon, dateTime, request, send } from "./ui.js";

const endpoint = "/api/v1/config/credentials";
const types = {
  github: { title: "GitHub token", use: "Issue tracking and repository access", icon: "git-branch", label: "New personal access token",
    link: "https://github.com/settings/personal-access-tokens", guide: "Manage GitHub tokens" },
  openai: { title: "OpenAI API key", use: "API-key-backed Codex sessions", icon: "terminal-2", label: "New OpenAI API key",
    link: "https://platform.openai.com/api-keys", guide: "Manage OpenAI API keys" },
  entra: { title: "Microsoft Entra client secret", use: "Operator sign-in to this dashboard", icon: "plug", label: "New client secret value",
    link: "https://entra.microsoft.com/", guide: "Open Entra app registrations" }
};
const phases = { preparing: "Verifying", queued: "Queued", pausing: "Pausing dispatch", draining: "Draining workers",
  switching: "Restarting", rollback: "Recovering", restoring: "Restoring dispatch", applied: "Active", failed: "Failed" };
const running = op => op && !["applied", "failed"].includes(op.phase);
const root = () => el("view-credentials");
let visible = false, saved, notice = "", timer, generation = 0, dialog, submitting = false;

export function showCredentials(open) {
  if (open === visible) return;
  visible = open; generation++; clearTimeout(timer);
  if (!open) { dialog?.close(); return; }
  saved = undefined; notice = ""; draw(); void refresh();
}

async function refresh() {
  const current = ++generation;
  clearTimeout(timer);
  try {
    const { data } = await request(endpoint);
    if (!visible || current !== generation) return;
    saved = data; notice = "";
  } catch (error) {
    if (!visible || current !== generation) return;
    notice = running(saved?.operation) ? "Waiting for Symphony to reconnect. Rotation status will refresh automatically." : error.message;
  }
  draw();
  if (notice || running(saved?.operation)) timer = setTimeout(refresh, 5000);
}

function draw() {
  if (!visible) return;
  if (!saved) {
    root().innerHTML = `<p class="loading" role="status">${html(notice || "Loading credential status…")}</p>`;
    return;
  }
  if (!saved.supported) {
    root().innerHTML = '<section class="panel"><p class="panel-note">Credential rotation is available on Azure Marketplace installations with the credential service installed.</p></section>';
    return;
  }
  const op = saved.operation;
  const rows = saved.credentials.map(slot => {
    const info = types[slot.id];
    if (!info) return "";
    const name = slot.vaultSecret?.split("/").pop();
    const version = slot.currentVersion;
    return `<li class="credential-row"><div class="env-mark">${icon(info.icon)}</div><div class="env-summary"><strong>${html(info.title)}</strong>
      <small>${html(info.use)}</small>${slot.configured ? `<small>Key Vault · ${html(name)} · ${version ? `<code title="${html(version)}">${html(version.slice(0, 8))}</code>` : "Awaiting startup"}</small>`
      : '<small>ChatGPT sign-in is configured for this installation.</small>'}</div>
      <button type="button" class="button" data-rotate="${html(slot.id)}" aria-label="Rotate ${html(info.title)}" aria-haspopup="dialog"
        ${submitting || running(op) || !version ? "disabled" : ""}>Rotate</button></li>`;
  }).join("");
  const operation = op ? `<div class="credential-outcome"><strong>${html(types[op.credential]?.title)}</strong>
    <span class="badge ${op.phase === "applied" ? "good" : op.phase === "failed" ? "bad" : ""}">${html(phases[op.phase] || op.phase)}</span></div>
    <p>${html(op.message)}</p>${op.phase === "draining" && Number.isInteger(op.activeRuns) ? `<p>Active workers · ${op.activeRuns}</p>` : ""}
    <small>${html(dateTime(op.updatedAt))}</small>` : "<p>No rotations recorded for this instance.</p>";
  const focus = root().contains(document.activeElement) ? document.activeElement.dataset.rotate || "refresh" : null;
  root().innerHTML = `<div class="issue-grid"><section class="panel"><div class="panel-head"><h2>Provider credentials</h2></div>
    <ul class="credential-list">${rows}</ul></section><section class="panel credential-status"><div class="panel-head"><h2>Latest rotation</h2>
    <button type="button" class="button" data-refresh>Refresh status</button></div><div class="credential-detail" role="status">${operation}
    ${submitting ? "<p>Verifying the replacement…</p>" : notice ? `<p>${html(notice)}</p>` : ""}</div></section></div>`;
  if (focus) root().querySelector(focus === "refresh" ? "[data-refresh]" : `[data-rotate="${focus}"]`)?.focus({ preventScroll: true });
}

function rotate(slot) {
  const info = types[slot.id], modal = document.createElement("dialog");
  modal.className = "mcp-dialog env-dialog credential-dialog";
  modal.setAttribute("aria-labelledby", "rotate-title");
  modal.innerHTML = `<h2 id="rotate-title">Rotate ${html(info.title)}</h2><form autocomplete="off">
    <p>Symphony verifies the replacement, drains active work and restarts the instance. Keep the previous credential valid until activation completes.</p>
    <fieldset class="credential-modes"><legend>Replacement source</legend>
    <label><input type="radio" name="mode" value="value" checked> New credential value</label>
    <label><input type="radio" name="mode" value="stored"> Existing Key Vault version</label></fieldset>
    <div class="mcp-fields" data-value><label for="rotate-value">${html(info.label)}</label>
    <input id="rotate-value" name="secret" type="password" autocomplete="new-password" spellcheck="false" maxlength="4096" required>
    <small>Use a replacement issued for this instance. Saving creates a new version of <code>${html(slot.vaultSecret.split("/").pop())}</code> in Key Vault. The VM needs write access to this secret.
    <a class="text-link" target="_blank" rel="noopener noreferrer" href="${info.link}">${html(info.guide)}</a></small></div>
    <div class="mcp-fields" data-stored hidden><label for="rotate-version">Key Vault version ID</label>
    <input id="rotate-version" name="version" autocomplete="off" spellcheck="false" placeholder="Latest version" pattern="[a-fA-F0-9]{32}" maxlength="32" disabled>
    <small>Leave blank to activate the latest version. The VM needs read access to the configured secret.</small></div>
    <p class="env-feedback" role="status" data-message></p><div class="editor-actions"><button type="button" class="button" data-cancel>Cancel</button>
    <button type="submit" class="button primary">Verify and rotate</button></div></form>`;
  document.body.append(modal); dialog = modal;
  const form = modal.querySelector("form"), feedback = form.querySelector("[data-message]"), submit = form.querySelector("[type=submit]");
  const secret = form.elements.secret, version = form.elements.version;
  let key;
  function swap() {
    const existing = form.elements.mode.value === "stored";
    form.querySelector("[data-stored]").hidden = !existing; form.querySelector("[data-value]").hidden = existing;
    secret.value = ""; secret.disabled = existing; secret.required = !existing; version.disabled = !existing;
    feedback.textContent = ""; (existing ? version : secret).focus();
  }
  form.querySelectorAll("[name=mode]").forEach(input => input.onchange = swap);
  form.querySelector("[data-cancel]").onclick = () => modal.close();
  modal.onclose = () => {
    secret.value = ""; modal.remove(); if (dialog === modal) dialog = undefined;
    if (visible) (root().querySelector(`[data-rotate="${slot.id}"]:enabled`) || root().querySelector("[data-refresh]"))?.focus();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (submitting) return;
    submitting = true; submit.disabled = true; draw();
    const mode = form.elements.mode.value;
    key ||= Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
    const body = { mode, expectedVersion: slot.currentVersion, requestId: key,
      ...(mode === "value" ? { value: secret.value } : { version: version.value.trim() }) };
    secret.value = ""; secret.disabled = true; version.disabled = true;
    feedback.textContent = "Verifying the replacement…";
    form.querySelector("fieldset").disabled = true;
    try {
      const result = await send(endpoint + "/" + slot.id + "/rotate", "POST", body);
      if (result.operation?.phase === "failed") {
        key = undefined; feedback.textContent = result.operation.message; return;
      }
      if (visible && saved?.supported) { saved.operation = result.operation; notice = ""; draw(); void refresh(); }
      if (modal.open) modal.close();
    } catch (error) {
      feedback.textContent = error.message;
      // A lost response may have queued the rotation. Keep the ID and consult the durable receipt.
      try {
        const { data } = await request(endpoint);
        if (visible) { saved = data; draw(); }
        if (data.operation?.id === key) {
          if (running(data.operation) || data.operation.phase === "applied") {
            if (modal.open) modal.close();
            if (visible) void refresh();
          } else { key = undefined; feedback.textContent = data.operation.message; }
        } else if (error.status && error.status < 500) key = undefined;
      } catch { if (visible && modal.open) feedback.textContent = "Connection interrupted. Refresh status before trying again."; }
    } finally {
      submitting = false; submit.disabled = false; form.querySelector("fieldset").disabled = false;
      secret.disabled = mode === "stored"; version.disabled = mode === "value"; draw();
    }
  };
  modal.showModal(); secret.focus();
}

document.addEventListener("click", event => {
  if (!visible) return;
  if (event.target.closest("#view-credentials [data-refresh]")) { void refresh(); return; }
  const id = event.target.closest("#view-credentials [data-rotate]")?.dataset.rotate;
  const slot = saved?.credentials?.find(s => s.id === id);
  if (slot?.currentVersion && !submitting && !running(saved.operation)) rotate(slot);
});
