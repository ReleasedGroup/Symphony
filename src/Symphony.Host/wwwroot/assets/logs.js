import { el, html, icon, empty, clock, request } from "./ui.js";

const maxRows = 200;
let source, entries = [], cursor = 0, session = 0, active = false, paused = false, timer, query = "", level = "";
const filters = () => new URLSearchParams({ q: query, level });

export async function openLogs() {
  active = true;
  el("view-logs").innerHTML = `<section class="panel log-panel" aria-label="Log stream"><div class="log-toolbar">
    <label class="search">${icon("search")}<span class="sr-only">Search logs</span><input id="log-query" maxlength="160" type="search" placeholder="Search events, issues or messages" value="${html(query)}"></label>
    <label class="level"><span class="sr-only">Log level</span><select id="log-level">${["", "Trace", "Debug", "Information", "Warning", "Error", "Critical"].map(v => `<option value="${v}" ${v === level ? "selected" : ""}>${v || "All levels"}</option>`).join("")}</select></label>
    <div class="log-controls"><button class="button" id="log-pause"></button><a class="button primary" id="log-export" download>${icon("download")} Export NDJSON</a></div></div>
    <div class="log-status"><span class="stream-badge" id="stream-state" role="status"></span><span id="log-count"></span></div>
    <div id="log-error" role="alert"></div><div id="log-rows" class="log-scroll" role="region" aria-label="Log records" tabindex="0"></div></section>`;
  await reset();
}

export function closeLogs() {
  active = false; session++; clearTimeout(timer); source?.close(); source = null;
}

function state(label, tone) {
  if (!active) return;
  el("stream-state").className = "stream-badge " + tone;
  el("stream-state").innerHTML = '<span class="dot"></span>' + html(label);
  el("log-pause").innerHTML = paused ? icon("player-play") + " Resume" : icon("player-pause") + " Pause";
}

async function reset() {
  const generation = ++session;
  source?.close(); source = null;
  entries = []; cursor = 0; rows(); state("Loading", "");
  el("log-error").textContent = "";
  el("log-export").href = "/api/v1/logs/export?" + filters();
  try {
    const { data } = await request("/api/v1/logs?" + filters());
    if (generation !== session || !active) return;
    entries = data.entries; cursor = data.cursor; rows();
    if (paused) state("Paused", "warn"); else connect();
  } catch (error) {
    if (generation !== session || !active) return;
    state("Unavailable", "bad");
    el("log-error").innerHTML = `<p class="notice error">${html(error.message)} <button class="text-link" id="log-retry">Retry</button></p>`;
  }
}

function connect() {
  source?.close();
  const generation = session;
  const params = filters(); params.set("after", cursor);
  state("Connecting", "");
  source = new EventSource("/api/v1/logs/stream?" + params);
  source.onopen = () => { if (generation === session) state("Live", "good"); };
  source.onerror = () => {
    if (generation !== session || paused) return;
    if (source.readyState === EventSource.CLOSED) {
      state("Disconnected", "bad"); el("log-error").innerHTML = '<button class="text-link" id="log-retry">Reconnect</button>';
    } else state("Reconnecting", "warn");
  };
  source.addEventListener("cursor", event => {
    if (generation === session && !paused) cursor = Math.max(cursor, Number(event.lastEventId));
  });
  source.onmessage = event => {
    if (generation !== session || paused) return;
    const entry = JSON.parse(event.data);
    if (entry.id <= cursor) return;
    cursor = entry.id;
    entries.unshift(entry); if (entries.length > maxRows) entries.pop();
    scheduleRows();
  };
}

let frame;
function scheduleRows() {
  if (!frame) frame = requestAnimationFrame(() => { frame = null; if (active) rows(); });
}
function rows() {
  el("log-count").textContent = entries.length === 1 ? "1 recent record" : entries.length + " recent records";
  if (!entries.length) {
    el("log-rows").innerHTML = empty("terminal-2", query || level ? "No matching records" : "No log records yet",
      query || level ? "Change the search or log level to see other events." : "New host and worker events will appear here.");
    return;
  }
  el("log-rows").innerHTML = `<table class="log-table"><thead><tr><th scope="col">Time</th><th scope="col">Level</th><th scope="col">Event / issue</th><th scope="col">Message</th></tr></thead><tbody>${entries.map(e =>
    `<tr><td><time title="${html(e.at)}">${clock(e.at)}</time></td><td><span class="log-level level-${["warning","error","critical"].includes(e.level.toLowerCase()) ? e.level.toLowerCase() : "info"}">${html(e.level)}</span></td>
    <td><code>${html(e.event)}</code>${e.issue ? `<a href="#issue/${encodeURIComponent(e.issue)}">${html(e.issue)}</a>` : ""}</td><td>${html(e.message)}${e.session || e.run ? `<small>${html([e.run && "Run " + e.run, e.session && "Session " + e.session].filter(Boolean).join(" · "))}</small>` : ""}</td></tr>`).join("")}</tbody></table>`;
}

document.addEventListener("input", event => {
  if (event.target.id !== "log-query") return;
  query = event.target.value.trim();
  clearTimeout(timer); timer = setTimeout(() => { if (active) void reset(); }, 220);
});
document.addEventListener("change", event => {
  if (event.target.id === "log-level") { level = event.target.value; clearTimeout(timer); void reset(); }
});
document.addEventListener("click", event => {
  if (event.target.closest("#log-retry")) void reset();
  if (event.target.closest("#log-pause")) {
    paused = !paused;
    if (paused) { source?.close(); source = null; state("Paused", "warn"); }
    else if (entries.length || cursor) connect(); else void reset();
  }
});
