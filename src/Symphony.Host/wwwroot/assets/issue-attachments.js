import { el, html, request } from "./ui.js";

const panel = () => el("issue-attachments");
let issue = null, pull = "", open = false, listing, feedback = "", busy = false, generation = 0;
const endpoint = () => "/api/v1/config/issue-attachments/" + issue;
const scopeQuery = () => pull ? "?pullRequest=" + encodeURIComponent(pull) : "";

export function showIssueAttachments(identifier) {
  const next = /^#?([1-9][0-9]*)$/.exec(identifier || "")?.[1] || null;
  if (issue === next) return;
  issue = next; pull = ""; open = false; listing = undefined; feedback = ""; busy = false; generation++;
  paint();
}

function size(bytes) {
  return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MiB" :
    bytes >= 1024 ? Math.round(bytes / 1024) + " KiB" : bytes + " bytes";
}

function paint() {
  const root = panel();
  root.hidden = !issue;
  if (!issue) { root.replaceChildren(); return; }
  const disabled = busy ? "disabled" : "";
  const options = listing?.pullRequests || [];
  const source = options.length ? `<label class="attachment-source">Source <select data-source ${disabled}><option value="">Issue #${issue}</option>
    ${options.map(n => `<option value="${n}" ${String(n) === pull ? "selected" : ""}>Pull request #${n}</option>`).join("")}</select></label>` : "";
  const rows = listing?.attachments.map(item => {
    const saved = item.saved;
    const actions = saved ? `<button type="button" class="button" data-remove="${html(item.id)}" ${disabled}>Remove copy</button>` :
      `<button type="button" class="button" data-get="${html(item.id)}" ${disabled || (listing.closed ? "disabled" : "")}>Download</button>
       <label class="button attachment-upload">Upload original<input type="file" aria-label="Upload original for ${html(item.name)}" data-upload="${html(item.id)}" ${disabled || (listing.closed ? "disabled" : "")}></label>`;
    return `<li class="attachment-row"><div><a class="text-link" href="${html(item.openUrl || item.url)}" target="_blank" rel="noopener noreferrer">${html(saved?.name || item.name)}</a>
      <small>${html(item.source)}${saved ? " · " + size(saved.size) + " · " + (saved.origin === "operator" ? "Operator copy" : "Downloaded") : ""}</small></div>
      <div class="attachment-actions">${actions}</div></li>`;
  }).join("");
  root.innerHTML = `<div class="panel-head"><h2>GitHub attachments</h2><button class="button" type="button" data-toggle aria-expanded="${open}">${open ? "Hide" : "View attachments"}</button></div>
    ${open ? `<div class="attachment-body">${source}${rows ? `<ul>${rows}</ul>` : listing ? "<p>No uploads on this source.</p>" : ""}
      <p role="status">${html(feedback)}</p>${!busy ? '<button type="button" class="text-link" data-refresh>Refresh attachments</button>' : ""}</div>` : ""}`;
}

async function refresh(message = "") {
  const current = ++generation; busy = true; feedback = "Reading GitHub attachments…"; paint();
  try {
    const { data } = await request(endpoint() + scopeQuery());
    if (current !== generation) return;
    listing = data; feedback = message;
  } catch (error) { if (current === generation) feedback = error.message; }
  finally { if (current === generation) { busy = false; paint(); } }
}

async function save(id, action, file) {
  if (busy) return;
  const current = ++generation;
  busy = true; feedback = action === "upload" ? "Uploading the original file…" : action === "remove" ? "Removing the saved copy…" : "Downloading attachment…"; paint();
  const params = new URLSearchParams();
  if (pull) params.set("pullRequest", pull);
  if (file) params.set("filename", file.name);
  const url = endpoint() + "/" + encodeURIComponent(id) + (action === "get" ? "/download" : "") + (params.size ? "?" + params : "");
  try {
    await request(url, action === "upload" ? { method: "PUT", headers: { "Content-Type": "application/octet-stream" }, body: file } :
      { method: action === "get" ? "POST" : "DELETE" });
    if (current === generation) await refresh(action === "remove" ? "Saved copy removed." : "The file is ready for this issue’s Codex worker.");
  } catch (error) {
    if (current === generation) { busy = false; feedback = error.message; paint(); }
  }
}

document.addEventListener("click", event => {
  if (!issue || !panel().contains(event.target)) return;
  if (event.target.closest("[data-toggle]")) {
    open = !open; if (open) void refresh(); else { generation++; busy = false; paint(); } return;
  }
  if (event.target.closest("[data-refresh]")) { void refresh(); return; }
  const get = event.target.closest("[data-get]"), remove = event.target.closest("[data-remove]");
  if (get) void save(get.dataset.get, "get");
  if (remove && window.confirm("Remove this issue’s saved copy? An operator-supplied original may need to be uploaded again.")) void save(remove.dataset.remove, "remove");
});
document.addEventListener("change", event => {
  if (!issue || !panel().contains(event.target)) return;
  if (event.target.matches("[data-source]")) { pull = event.target.value; listing = { ...listing, attachments: [] }; void refresh(); }
  if (event.target.matches("[data-upload]") && event.target.files[0]) void save(event.target.dataset.upload, "upload", event.target.files[0]);
});
