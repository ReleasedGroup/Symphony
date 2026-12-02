import { el, html, icon, number, compactNumber, numberMarkup, eventAge, timeUntil, dateTime, duration, clock, badge, empty, head, link, facts, request } from "./ui.js";
import { refreshProjectColour } from "./project-colour.js";
import { openConfig, hasDraft } from "./configuration.js";
import { showEnvironments } from "./environments.js";
import { showLogs } from "./logs.js";
import { intervalRates, renderRates } from "./rates.js";
import { refreshDispatchStatus } from "./dispatch.js";
import { renderLeases } from "./leases.js";
import { showIssueAttachments } from "./issue-attachments.js";
import { showCredentials } from "./credentials.js";
import { showUpdates, refreshUpdates } from "./updates.js";

const pages = {
  overview: ["Overview", "Current workload and agent activity."],
  issues: ["Issues", "Tracked GitHub issues and their execution history."],
  logs: ["Live logs", "Browse recent host and worker events, or follow them as they arrive."],
  environments: ["Environments", "Choose where your project’s development checks and Codex Cloud tasks run."],
  config: ["Configuration", "Edit the files that configure this instance."],
  instance: ["Instance", "Host health and coordination leases."],
  rates: ["Rates & limits", "Codex token throughput and the latest provider quotas."],
  credentials: ["Credentials", "Rotate the credentials used by this Marketplace instance."],
  updates: ["Updates", "Symphony releases and the maintenance window for this instance."]
};
const refreshableViews = ["overview", "issues", "instance", "rates"];
let view, activeNav, snapshot, recentRates, runtime, health, detail, issueError, selected, syncing = false, automatic = true;
let loadGeneration = 0, issueGeneration = 0;
const rendered = new WeakMap();
const issueTones = new Map([["running", "good"], ["retrying", "warn"], ["failed", "bad"]]);
const phoneIssues = matchMedia("(max-width: 780px)");
const listSelection = () => selected || (!phoneIssues.matches && snapshot?.tracked.recently_updated[0]?.issue_identifier);

function renderPanel(id, content) {
  const panel = el(id);
  if (rendered.get(panel) === content) return;
  const href = panel.contains(document.activeElement) ? document.activeElement.getAttribute("href") : null;
  panel.innerHTML = content;
  rendered.set(panel, content);
  if (href) [...panel.querySelectorAll("a")].find(a => a.getAttribute("href") === href)?.focus({ preventScroll: true });
}

function route() {
  const [path, search] = location.hash.slice(1).split("?");
  const [page, identifier] = path.split("/");
  if (page === "main" && view) return;
  const next = page === "instance" && ["rates", "updates", "credentials"].includes(identifier) ? identifier :
    page === "issue" ? "issues" : Object.hasOwn(pages, page) ? page : "overview";
  const issuePage = page === "issue" && !!identifier;
  const listWasHidden = el("view-issues").classList.contains("show-detail");
  el("view-issues").classList.toggle("show-detail", issuePage);
  const nav = ["rates", "updates", "credentials"].includes(next) ? "instance" : next === "config" && identifier === "codex" ? "codex" : next;
  const moved = nav !== activeNav || next !== view;
  activeNav = nav;
  view = next;
  document.querySelectorAll("[data-view]").forEach(section => { section.hidden = section.dataset.view !== view; });
  document.querySelectorAll("[data-nav]").forEach(anchor => {
    if (anchor.dataset.nav === nav) anchor.setAttribute("aria-current", "page");
    else anchor.removeAttribute("aria-current");
  });
  el("instance-navigation").hidden = nav !== "instance";
  document.querySelectorAll("[data-instance-view]").forEach(anchor => {
    if (anchor.dataset.instanceView === next) anchor.setAttribute("aria-current", "page");
    else anchor.removeAttribute("aria-current");
  });
  const [title, subtitle] = nav === "codex" ? ["Codex settings", "Account, model, reasoning and tools for new Codex sessions."] : pages[view];
  el("page-title").textContent = title;
  el("page-subtitle").textContent = subtitle;
  document.title = title + " · Symphony Control Room";
  actions();
  const logParams = new URLSearchParams(search);
  showLogs(view === "logs", logParams.get("issue") || "", logParams.get("detail"));
  showUpdates(view === "updates");
  showCredentials(view === "credentials");
  if (view !== "issues") showIssueAttachments(null);
  void showEnvironments(view === "environments");
  if (view === "config") void openConfig(identifier);
  if (view === "issues") {
    let id;
    try { id = issuePage ? decodeURIComponent(identifier) : listSelection(); } catch { /* Invalid deep link */ }
    if (id) void selectIssue(id);
  }
  if (moved) {
    window.scrollTo(0, 0);
    el("main").scrollTop = 0;
    if (loadGeneration > 0) el("main").focus({ preventScroll: true });
  }
  paint();
  if (view === "issues" && phoneIssues.matches) {
    if (issuePage) el("issue-detail").focus();
    else if (listWasHidden) el("tracked-issues").querySelector(".selected")?.focus();
  }
}

function actions() {
  const operational = refreshableViews.includes(view) || view === "updates";
  el("page-actions").hidden = !operational;
  el("dashboard-loading").hidden = !operational || !!snapshot || !syncing;
  el("refresh").setAttribute("aria-disabled", String(syncing));
  el("refresh").querySelector("span").textContent = syncing ? "Refreshing" : "Refresh";
}

async function load(refresh = false) {
  if (syncing) return;
  syncing = true; ++loadGeneration;
  actions();
  void refreshDispatchStatus();
  void refreshProjectColour();
  try {
    if (refresh) await request("/api/v1/refresh", { method: "POST" });
    const [r, s, h] = await Promise.allSettled(["runtime", "state", "health"].map(name => request("/api/v1/" + name)));
    health = h.status === "fulfilled" && h.value.data === "Healthy";
    if (r.status === "rejected") throw r.reason;
    runtime = r.value.data;
    if (s.status === "rejected") throw s.reason;
    recentRates = intervalRates(snapshot, s.value.data);
    snapshot = s.value.data;
    const knownIssues = new Map([...snapshot.tracked.recently_updated, ...snapshot.running, ...snapshot.retrying]
      .map(issue => [issue.issue_identifier, issue.title || ""]));
    renderPanel("log-issue-options", [...knownIssues].map(([id, title]) =>
      `<option value="${html(id)}">${html(title)}</option>`).join(""));
    el("dashboard-alert").textContent = "";
    if (view === "issues") {
      const id = listSelection();
      if (id) void selectIssue(id);
    }
  } catch (error) { el("dashboard-alert").textContent = error.message; }
  finally { syncing = false; actions(); paint(); }
}

function paint() {
  const tracker = runtime?.workflow?.tracker;
  const version = runtime?.application?.releaseTag || runtime?.application?.version;
  const versionBlock = el("brand-version");
  el("brand-version-value").textContent = version || "";
  versionBlock.title = version || "";
  versionBlock.hidden = !version;
  el("repository").textContent = tracker ? tracker.owner + " / " + tracker.repo : "Repository";
  el("rail-instance").textContent = runtime?.orchestration?.instanceId || runtime?.application?.name || "Connecting…";
  const status = el("health");
  status.className = "badge " + (health === true ? "good" : health === false ? "bad" : "");
  status.innerHTML = '<span class="dot"></span>' + (health === true ? "Healthy" : health === false ? "Degraded" : "Connecting");
  if (!snapshot || !runtime) return;
  if (view === "overview") overview();
  if (view === "issues") issues();
  if (view === "instance") instance(version);
  if (view === "rates") renderRates(snapshot, recentRates, renderPanel, runtime.application.azureMarketplace);
}

function overview() {
  const { counts, retrying, codex_totals: totals } = snapshot;
  const limit = runtime.workflow?.agent.maxConcurrentAgents ?? runtime.runtimeDefaults.agent.maxConcurrentAgents;
  const cards = [
    ["cpu", "Running agents", counts.running, `${number(limit)} slots configured`],
    ["clock-hour-4", "Retry queue", counts.retrying, retrying.length ? "Next retry " + timeUntil(retrying[0].due_at, snapshot.generated_at) : "No retries scheduled"],
    ["stack-2", "Tracked issues", counts.tracked, "In the tracker cache"]
  ];
  const tokenDescription = `${number(totals.total_tokens)} total tokens · ${number(totals.input_tokens)} input · ${number(totals.output_tokens)} output`;
  renderPanel("metric-grid", cards.map(([glyph, label, value, note]) =>
    `<article class="metric"><div class="metric-label"><span class="metric-icon">${icon(glyph)}</span>${html(label)}</div><strong>${numberMarkup(value)}</strong><small>${html(note)}</small></article>`).join("") +
    `<a class="metric token-metric" href="#instance/rates" title="${html(tokenDescription)}" aria-label="View rates and limits for ${html(tokenDescription)}">
      <div class="metric-label"><span class="metric-icon">${icon("coins")}</span><span>Total tokens</span></div>
      <strong>${html(compactNumber(totals.total_tokens))}</strong>
      <small>${html(compactNumber(totals.input_tokens))} in · ${html(compactNumber(totals.output_tokens))} out</small></a>`);
  const utilization = limit ? Math.min(100, Math.round(counts.running * 100 / limit)) : 0;
  renderPanel("capacity", `${head("Agent capacity", '<span class="capacity-icon">' + icon("activity") + '</span>')}
    <div class="capacity-data"><div class="capacity-value">${number(utilization)}<span>%</span></div><div class="capacity-note">of available slots in use</div></div>
    <div class="meter" role="meter" aria-label="Agent capacity in use" aria-valuenow="${utilization}" aria-valuemin="0" aria-valuemax="100"><div style="width:${utilization}%"></div></div>
    <div class="capacity-legend"><span><b></b>${number(counts.running)} running</span><span><b></b>${number(Math.max(0, limit - counts.running))} available</span></div>`);
  renderPanel("instance-summary", head("Instance snapshot", link("Details", "instance")) + facts([
    ["Repository", runtime.workflow ? runtime.workflow.tracker.owner + "/" + runtime.workflow.tracker.repo : "Unavailable"],
    ["Poll interval", duration(runtime.workflow?.polling.intervalMs / 1000)],
    ["Codex runtime", duration(totals.seconds_running)], ["Last update", clock(snapshot.generated_at)]
  ]));
  renderPanel("activity-feed", head("Recent activity", link("Live logs", "logs")) +
    (snapshot.activity.length ? `<ol class="activity-list">${snapshot.activity.slice(0, 5).map(activityRow).join("")}</ol>` :
      empty("activity", "No events yet", "Host and worker activity will appear here.")));
  const runs = [...snapshot.running.map(r => ({ ...r, label: "Running", caption: r.last_message || r.last_event || "In progress" })),
    ...retrying.map(r => ({ ...r, label: "Retrying", caption: "Next retry " + timeUntil(r.due_at, snapshot.generated_at) }))];
  renderPanel("live-runs", head("Work queue", link("Issues", "issues")) + (runs.length ?
    `<div class="rows">${runs.map(r => issueRow(r.issue_identifier, r.title || r.issue_identifier, r.caption, r.label)).join("")}</div>` :
    empty("list-details", "The queue is clear", "Active runs and scheduled retries appear here.")));
}

function activityRow(event) {
  const warn = ["warning", "error", "critical"].includes(event.level?.toLowerCase());
  return `<li><span class="activity-marker ${warn ? "alert-marker" : ""}">${icon(warn ? "alert-triangle" : "activity")}</span>
    <div><strong>${html(event.message || event.event)}</strong><small>${html(event.issue_identifier || event.event)}</small></div><time datetime="${html(event.at)}" title="${html(dateTime(event.at))}">${html(eventAge(event.at, snapshot.generated_at))}</time></li>`;
}

function issueBadge(status) {
  const label = status || "Tracked";
  return badge(label.charAt(0).toUpperCase() + label.slice(1), issueTones.get(label.toLowerCase()));
}

function issueRow(id, title, note, status) {
  const current = view === "issues" && selected === id;
  return `<a class="issue-row ${current ? "selected" : ""}" ${current ? 'aria-current="true"' : ""} href="#issue/${encodeURIComponent(id)}"><div><small>${html(id)}</small><strong>${html(title)}</strong><small>${html(note)}</small></div>${issueBadge(status)}</a>`;
}

async function selectIssue(id) {
  const generation = ++issueGeneration;
  if (selected !== id) detail = null;
  selected = id; issueError = "";
  showIssueAttachments(id);
  if (snapshot && view === "issues") issues();
  try {
    const response = await request("/api/v1/" + encodeURIComponent(id));
    if (generation === issueGeneration) detail = response.data;
  } catch (error) { if (generation === issueGeneration) issueError = error.message; }
  if (generation === issueGeneration && snapshot && view === "issues") issues();
}

function issues() {
  const rows = snapshot.tracked.recently_updated;
  renderPanel("tracked-issues", head("Tracked issues", `<span class="count">${number(snapshot.tracked.total)}</span>`) +
    (rows.length ? rows.map(row => issueRow(row.issue_identifier, row.title, row.state || "Unknown state", row.status)).join("") :
      empty("stack-2", "No tracked issues", "Eligible GitHub issues appear after a tracker sync.")));
  renderPanel("issue-distribution", head("Issues by state") + (snapshot.tracked.by_state.length ?
    facts(snapshot.tracked.by_state.map(s => [s.state, number(s.count)])) : '<p class="panel-note">No cached issue states.</p>'));
  const d = detail, tracked = d?.tracked, running = d?.running, retry = d?.retry;
  let issueLink = "";
  try { const u = new URL(tracked.url); if (u.protocol === "https:") issueLink = `<a class="text-link" href="${html(u.href)}" target="_blank" rel="noreferrer">Open issue ${icon("external-link")}</a>`; } catch { /* No tracker link */ }
  const detailHtml = head(selected || "Issue detail", issueLink) + (issueError ? `<p class="notice error">${html(issueError)}</p>` :
    !d ? empty("list-search", selected ? "Loading issue…" : "Select an issue", "Inspect its worktree, execution and recent events.") :
    `<div class="detail-body"><h3>${html(tracked?.title || selected)}</h3>${issueBadge(d.status || "Tracked")}</div>` + facts([
      ["Tracker state", tracked?.cache_state], ["Milestone", tracked?.milestone || "None"], ["Workspace", d.workspace?.path || "Not prepared"],
      ["Run", running?.last_event || "Idle"], ["Session", running?.session_id], ["Turns", running?.turn_count], ["Tokens", number(running?.tokens?.total_tokens)],
      ["Retry", retry ? `Attempt ${retry.attempt} · ${timeUntil(retry.due_at, snapshot.generated_at)}` : "None"], ["Updated", eventAge(tracked?.updated_at, snapshot.generated_at)]
    ]) + `<div class="subhead issue-events"><h3>Recent issue events</h3>${link("View issue logs", "logs?" + new URLSearchParams({ issue: selected }))}</div>` +
    (d.recent_events?.length ? `<ol class="activity-list">${d.recent_events.slice().reverse().slice(0, 8).map(activityRow).join("")}</ol>` :
      '<p class="panel-note">No events recorded for this issue.</p>'));
  renderPanel("issue-detail", detailHtml);
}

function instance(version) {
  const { instanceId, dispatchMode, leaseName, leaseTtlSeconds } = runtime.orchestration;
  const dispatchLease = leaseName?.trim() ? leaseName : "poll-dispatch";
  renderPanel("instance-status", head("Host and coordination", link("View logs", "logs")) + facts([
    ["Instance ID", instanceId || "Automatic"], ["Version", version],
    ["Issue dispatch", { standalone: "Standalone", managed: "Managed by a signing controller" }[dispatchMode] ?? "Unknown"],
    ["Storage", runtime.persistence.isConfigured ? "SQLite" : "Unconfigured"], ["Coordination lease", dispatchLease],
    ["Lease TTL", duration(leaseTtlSeconds)], ["HTTP port", runtime.workflow?.server.port ?? "Deployment default"],
    ["Workflow", runtime.workflow?.sourcePath]
  ]));
  renderLeases(snapshot, dispatchLease, instanceId);
}

el("refresh").addEventListener("click", () => {
  if (view === "updates") void refreshUpdates();
  else void load(view !== "rates");
});
document.querySelector(".skip").addEventListener("click", event => { event.preventDefault(); el("main").focus(); });
document.addEventListener("change", event => { if (event.target.id === "auto-refresh") automatic = event.target.checked; });
window.addEventListener("hashchange", route);
window.addEventListener("beforeunload", event => { if (hasDraft()) { event.preventDefault(); event.returnValue = ""; } });
route();
void load();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { void refreshDispatchStatus(); void refreshProjectColour(); }
});
setInterval(() => {
  if (!automatic || document.hidden) return;
  if (view === "updates") void refreshUpdates();
  if (refreshableViews.includes(view)) void load();
  else { void refreshDispatchStatus(); void refreshProjectColour(); }
}, 15000);
