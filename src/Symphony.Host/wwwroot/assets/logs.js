import { el, html, empty, clock, shortDate, dateTime, request } from "./ui.js";

const maxRows = 200, preference = "symphony.followLiveLogs";
let following = false, drawerOpen = false, fullPage = false, surface = null;
let source, snapshotRequest, ready = false, cursor = 0, issue = "", timer, frame, pending = [];
try { following = localStorage.getItem(preference) === "true"; } catch { /* Storage is optional. */ }
el("log-follow").checked = following;

function scopeParams() {
  const params = new URLSearchParams();
  if (issue) params.set("issue", issue);
  if (el("log-detail").value === "all") params.set("detail", "all");
  return params;
}

function filters() {
  const params = scopeParams();
  const query = el("log-query").value.trim(), level = el("log-level").value;
  if (query) params.set("q", query);
  if (level) params.set("level", level);
  return params;
}

function state(label, tone = "") {
  const badge = el("stream-state");
  if (badge.textContent === label) return;
  badge.className = "stream-badge " + tone;
  badge.innerHTML = '<span class="dot"></span>' + html(label);
}

function row(e, fresh = false) {
  const level = e.level.toLowerCase();
  const at = new Date(e.at);
  return `<tr${fresh ? ' class="log-new"' : ""}><td><time datetime="${html(e.at)}" title="${html(dateTime(at))}">${html(clock(at))} <small>${html(shortDate(at))}</small></time></td>
    <td><span class="log-level level-${["warning","error","critical"].includes(level) ? level : "info"}">${html(e.level)}</span></td>
    <td><code>${html(e.event)}</code>${e.issue ? `<a href="#issue/${encodeURIComponent(e.issue)}">${html(e.issue)}</a>` : ""}</td>
    <td>${html(e.message)}${e.session || e.run ? `<small>${html([e.run && "Run " + e.run, e.session && "Session " + e.session].filter(Boolean).join(" · "))}</small>` : ""}</td></tr>`;
}

function counts(loading = false) {
  const count = el("log-body").childElementCount;
  el("log-count").textContent = count === 1 ? "1 recent record" : count + " recent records";
  el("log-table").hidden = !count;
  el("log-empty").hidden = !!count;
  if (!count) {
    const filtered = !!(issue || el("log-level").value || el("log-query").value.trim());
    const significant = el("log-detail").value === "significant";
    el("log-empty").innerHTML = loading ? '<p class="loading">Loading records…</p>' :
      empty("terminal-2", filtered ? "No matching records" : significant ? "No significant events yet" : "No log records yet",
        filtered ? "Change the filters to see other events." :
          significant ? "Choose All events to include progress updates." : "Refresh the snapshot or turn on Follow live.");
  }
}

function flushRows() {
  frame = undefined;
  if (!pending.length) return;
  const body = el("log-body"), scroller = el("log-rows"), atTop = scroller.scrollTop <= 1;
  body.insertAdjacentHTML("afterbegin", pending.reverse().map(e => row(e, true)).join(""));
  pending = [];
  while (body.childElementCount > maxRows) {
    if (body.lastElementChild.contains(document.activeElement)) scroller.focus({ preventScroll: true });
    body.lastElementChild.remove();
  }
  if (atTop) scroller.scrollTop = 0;
  counts();
}

function disconnect() {
  source?.close();
  source = null;
  if (frame !== undefined) { cancelAnimationFrame(frame); flushRows(); }
}

function stop() {
  clearTimeout(timer); timer = undefined;
  snapshotRequest?.abort(); snapshotRequest = null;
  disconnect();
}

function follow() {
  if (!ready || !surface || document.hidden) return;
  if (!following) { state("Snapshot"); return; }
  if (source) return;
  el("log-error").textContent = "";
  const params = filters(); params.set("after", cursor);
  const stream = new EventSource("/api/v1/logs/stream?" + params);
  source = stream; state("Connecting");
  stream.onopen = () => { if (source === stream) state("Live", "good"); };
  stream.onerror = () => {
    if (source !== stream) return;
    if (stream.readyState === EventSource.CLOSED) {
      disconnect(); state("Disconnected", "bad");
      el("log-error").innerHTML = '<p class="notice error">The live connection closed. <button class="text-link" id="log-retry">Reconnect</button></p>';
    } else state("Reconnecting", "warn");
  };
  stream.addEventListener("cursor", event => {
    if (source === stream) cursor = Math.max(cursor, Number(event.lastEventId));
  });
  stream.onmessage = event => {
    if (source !== stream) return;
    const entry = JSON.parse(event.data);
    if (entry.id <= cursor) return;
    cursor = entry.id;
    pending.push(entry); if (pending.length > maxRows) pending.shift();
    if (frame === undefined) frame = requestAnimationFrame(flushRows);
  };
}

async function loadSnapshot() {
  if (!surface) return;
  stop(); ready = false;
  const controller = new AbortController();
  snapshotRequest = controller;
  state("Loading"); counts(true); el("log-error").textContent = "";
  try {
    const { data } = await request("/api/v1/logs?" + filters(), { signal: controller.signal });
    if (snapshotRequest !== controller) return;
    el("log-body").innerHTML = data.entries.map(e => row(e)).join("");
    cursor = data.cursor; ready = true; counts(); follow();
  } catch (error) {
    if (snapshotRequest !== controller) return;
    state("Unavailable", "bad"); counts();
    el("log-error").innerHTML = `<p class="notice error">${html(error.message)} <button class="text-link" id="log-retry">Retry</button></p>`;
  } finally { if (snapshotRequest === controller) snapshotRequest = null; }
}

function logLink() {
  const params = scopeParams();
  return params.size ? "#logs?" + params : "#logs";
}

function issueIdentifier(value) {
  const id = value.trim();
  return /^\d+$/.test(id) ? "#" + id : id;
}

function updateFilters(delay = 0) {
  stop(); ready = false; cursor = 0;
  const params = filters();
  el("log-export").href = "/api/v1/logs/export?" + params;
  el("drawer-filters").textContent = [params.get("level"), params.get("q")].filter(Boolean).join(" · ");
  el("drawer-filters").title = el("drawer-filters").textContent;
  el("log-expand").href = logLink();
  el("log-body").replaceChildren(); counts(true); state("Loading");
  if (delay) timer = setTimeout(loadSnapshot, delay); else void loadSnapshot();
}

export function showLogs(page, pageIssue = "", pageDetail = "significant") {
  fullPage = page;
  const target = page ? "view-logs" : drawerOpen ? "drawer-content" : null;
  const nextDetail = pageDetail === "all" ? "all" : "significant";
  const nextIssue = issueIdentifier(pageIssue);
  const changedFilter = page && (issue !== nextIssue || el("log-detail").value !== nextDetail);
  if (page) {
    issue = nextIssue;
    el("log-issue").value = issue;
    el("log-detail").value = nextDetail;
  }
  const toggle = el("log-drawer-toggle"), docked = target === "drawer-content";
  toggle.hidden = page; toggle.setAttribute("aria-expanded", String(docked));
  const main = el("main"), shell = document.querySelector(".dashboard-shell");
  const wasSplit = getComputedStyle(main).overflowY === "auto";
  const scroll = wasSplit ? main.scrollTop : window.scrollY;
  el("log-drawer").hidden = !docked;
  shell.classList.toggle("with-drawer", docked);
  const split = getComputedStyle(main).overflowY === "auto";
  if (split !== wasSplit) {
    if (split) main.scrollTop = scroll;
    else window.scrollTo(0, scroll);
  }
  const previous = surface;
  surface = target;
  if (!target) {
    if (previous) { stop(); ready = false; }
    return;
  }
  if (el("log-panel").parentElement.id !== target) el(target).append(el("log-panel"));
  if (!previous || changedFilter) updateFilters();
}

function toggleDrawer(open) {
  drawerOpen = open;
  showLogs(fullPage, issue, el("log-detail").value);
  (open ? el("log-follow") : el("log-drawer-toggle")).focus({ preventScroll: true });
}

el("log-drawer-toggle").addEventListener("click", () => toggleDrawer(!drawerOpen));
el("log-drawer-close").addEventListener("click", () => toggleDrawer(false));
el("log-drawer").addEventListener("keydown", event => {
  if (event.key === "Escape") { event.preventDefault(); toggleDrawer(false); }
});
el("log-query").addEventListener("input", () => updateFilters(220));
el("log-level").addEventListener("change", () => updateFilters());
el("log-detail").addEventListener("change", () => {
  if (fullPage) history.replaceState(history.state, "", logLink());
  updateFilters();
});
el("log-issue").addEventListener("input", event => {
  const next = issueIdentifier(event.target.value);
  if (next === issue) return;
  issue = next;
  if (fullPage) history.replaceState(history.state, "", logLink());
  updateFilters(220);
});
el("log-issue").addEventListener("blur", () => { el("log-issue").value = issue; });
el("log-refresh").addEventListener("click", loadSnapshot);
el("log-error").addEventListener("click", event => {
  if (event.target.closest("#log-retry")) { if (ready) follow(); else void loadSnapshot(); }
});
el("log-follow").addEventListener("change", event => {
  following = event.target.checked;
  try { localStorage.setItem(preference, String(following)); } catch { /* The choice still applies to this tab. */ }
  disconnect(); el("log-error").textContent = "";
  if (ready) follow(); else if (!snapshotRequest && timer === undefined) void loadSnapshot();
});

function resume() {
  if (!surface || document.hidden) return;
  if (ready) follow(); else if (!snapshotRequest && timer === undefined) void loadSnapshot();
}
document.addEventListener("visibilitychange", () => { if (document.hidden) disconnect(); else resume(); });
window.addEventListener("pagehide", stop);
window.addEventListener("pageshow", event => { if (event.persisted) resume(); });
