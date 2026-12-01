import { el, facts, html, request, send } from "./ui.js";

const endpoint = "/api/v1/updates", form = el("updates-policy");
const channel = form.elements.channel, start = form.elements.startUtc, length = form.elements.durationMinutes;
const feedback = el("updates-feedback"), save = el("updates-save");
const dates = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const stamp = value => value ? dates.format(new Date(value)) : "—";
const phases = { idle: "Up to date", available: "Update available", staging: "Downloading", draining: "Draining",
  updating: "Installing", recovering: "Recovering", "restoring-dispatch": "Restoring dispatch",
  deferred: "Deferred", failed: "Upgrade failed", "pending-release": "Awaiting signed release",
  "check-failed": "Check failed", updated: "Updated" };
let opened = false, busy = false, sequence = 0, saved, lastStatus;

function message(value, kind = "") {
  feedback.hidden = !value;
  feedback.className = "notice " + kind;
  feedback.textContent = value;
}

function isDirty() {
  return saved && (channel.value !== saved.policy.channel || start.value !== saved.policy.startUtc ||
    Number(length.value) !== saved.policy.durationMinutes);
}

function selection() {
  el("updates-window-fields").hidden = channel.value === "manual";
  start.required = channel.value !== "manual";
  el("updates-channel-help").textContent = {
    manual: "Show available GitHub releases. Installation stays under operator control.",
    latest: "Follow the latest published stable Symphony release, including new major and minor versions.",
    patch: "Install stable patch releases in the installed major and minor version."
  }[channel.value];
  save.disabled = busy || !isDirty();
}

function render(data, reset) {
  el("updates-panels").hidden = false;
  el("updates-policy-panel").hidden = !data.supported;
  const status = data.status || {};
  const badge = el("updates-phase");
  badge.textContent = !data.supported ? "Self-managed" : phases[status.phase] || "Awaiting first check";
  badge.className = "badge " + (["failed", "check-failed"].includes(status.phase) ? "bad" :
    ["deferred", "recovering"].includes(status.phase) ? "warn" : ["updated", "idle"].includes(status.phase) ? "good" : "");
  const rows = [["Installed version", data.installedVersion]];
  if (data.supported) {
    rows.push(["Available version", status.availableVersion || (status.phase === "pending-release" ? "Awaiting promotion" :
      status.lastCheckedAt ? "No newer release reported" : "Awaiting check")],
      ["Last checked", stamp(status.lastCheckedAt)],
      ["Maintenance window", data.window ? stamp(data.window.start) + " – " + stamp(data.window.end) + " (your time)" : "Manual"],
      ["Last upgrade", status.lastResult ? status.lastResult.version + " · " + stamp(status.lastResult.at) : "No upgrades recorded"]);
    if (status.activeRuns != null) rows.push(["Active workers and cleanup", status.activeRuns]);
  }
  const notes = data.supported ? [status.message, status.lastResult?.message] :
    ["Automatic updates are available on enrolled Azure Marketplace VMs."];
  const content = facts(rows) + [...new Set(notes.filter(Boolean))].map(note => '<p class="panel-note">' + html(note) + "</p>").join("");
  if (content !== lastStatus) { el("updates-status").innerHTML = content; lastStatus = content; }
  if (data.supported && (reset || !isDirty())) {
    saved = data;
    channel.value = data.policy.channel;
    start.value = data.policy.startUtc;
    length.value = String(data.policy.durationMinutes);
  }
  selection();
}

export async function refreshUpdates(reset = false) {
  if (!opened || busy) return;
  const current = ++sequence;
  try {
    const { data } = await request(endpoint);
    if (current !== sequence || !opened) return;
    render(data, reset);
    if (reset || feedback.dataset.readError) { delete feedback.dataset.readError; message(""); }
  } catch (error) {
    if (current === sequence && opened) { feedback.dataset.readError = "true"; message(error.message, "error"); }
  }
}

export function showUpdates(show) {
  opened = show;
  if (show) void refreshUpdates();
  else ++sequence;
}

form.addEventListener("input", () => { selection(); message(""); });
el("updates-reload").addEventListener("click", () => void refreshUpdates(true));
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (!saved || !isDirty() || busy) return;
  ++sequence; busy = true;
  for (const input of form.elements) input.disabled = true;
  try {
    const policy = { channel: channel.value, startUtc: start.value || saved.policy.startUtc, durationMinutes: Number(length.value) };
    render(await send(endpoint, "PUT", { policy, expectedRevision: saved.revision }), true);
    message("Update settings saved.", "success");
  } catch (error) { message(error.message, "error"); }
  finally {
    busy = false;
    for (const input of form.elements) input.disabled = false;
    selection();
  }
});
