import { badge, dateTime, el, eventAge, html, icon } from "./ui.js";

const labelOrder = new Intl.Collator(undefined, { numeric: true });

function leaseIdentity(name, dispatchName, runs, issues) {
  if (name === dispatchName) return { group: 0, label: "Issue dispatch", glyph: "git-branch" };
  const worker = /^worker:([^:]+):.+$/.exec(name);
  if (worker) return { group: 1, label: "Worker", reference: runs.get(worker[1]) || shortId(worker[1]), glyph: "cpu" };
  if (name.startsWith("cleanup-review:")) {
    const issue = name.slice("cleanup-review:".length);
    return { group: 2, label: "Cleanup review", reference: issues.get(issue) || shortId(issue), glyph: "files" };
  }
  return { group: 3, label: name, glyph: "server-2" };
}

function shortId(id) {
  return id.length > 10 ? id.slice(0, 8) + "…" : id;
}

function createLeaseRow(name) {
  const row = document.createElement("details");
  row.className = "lease-row";
  row.dataset.lease = name;
  row.innerHTML = `<summary></summary><dl class="lease-details">
    <div><dt>Lease name</dt><dd><code>${html(name)}</code></dd></div>
    <div><dt>Owner</dt><dd><code class="lease-full-owner"></code></dd></div>
    <div><dt>Acquired</dt><dd><time data-field="acquired_at"></time></dd></div>
    <div><dt>Last updated</dt><dd><time data-field="updated_at"></time></dd></div>
    <div><dt>Expiry</dt><dd><time data-field="expires_at"></time></dd></div>
  </dl>`;
  return row;
}

export function renderLeases(snapshot, dispatchLease, instanceId) {
  const list = el("lease-list");
  const runs = new Map(snapshot.running.map(run => [run.run_id, run.issue_identifier]));
  const issues = new Map([...snapshot.tracked.recently_updated, ...snapshot.running, ...snapshot.retrying]
    .map(issue => [issue.issue_id, issue.issue_identifier]));
  const leases = snapshot.coordination.leases.map(lease => ({
    lease, ...leaseIdentity(lease.lease_name, dispatchLease, runs, issues)
  })).sort((a, b) => a.group - b.group || labelOrder.compare(a.reference || a.label, b.reference || b.label)
    || labelOrder.compare(a.lease.lease_name, b.lease.lease_name));
  const rows = new Map([...list.children].map(row => [row.dataset.lease, row]));
  const names = new Set(leases.map(({ lease }) => lease.lease_name));
  const focused = document.activeElement?.closest("#lease-list summary");
  for (const [name, row] of rows) {
    if (!names.has(name)) row.remove();
  }

  // Keep each disclosure and its selectable lease name in the DOM as heartbeats arrive.
  let next = list.firstElementChild;
  for (const { lease, label, reference, glyph } of leases) {
    const name = lease.lease_name;
    const row = rows.get(name) || createLeaseRow(name);
    if (row !== next) list.insertBefore(row, next);
    next = row.nextElementSibling;

    const owner = lease.owner_instance_id || "Unknown owner";
    const localOwner = owner === instanceId;
    row.firstElementChild.innerHTML = `<span class="lease-symbol">${icon(glyph)}</span>
      <strong class="lease-title" title="${html(name)}">${html(label)}${reference ? ` <span class="lease-ref">${html(reference)}</span>` : ""}</strong>
      ${badge(lease.is_expired ? "Expired" : "Active", lease.is_expired ? "warn" : "good")}
      <span class="lease-meta"><span class="lease-owner" title="${html(owner)}"><span class="sr-only">Owner </span>${html(localOwner ? "This instance" : owner)}</span>
        <time datetime="${html(lease.updated_at)}" title="${html(dateTime(lease.updated_at))}">Updated ${html(eventAge(lease.updated_at, snapshot.generated_at))}</time></span>
      ${icon("chevron-right")}`;
    const fullOwner = row.querySelector(".lease-full-owner");
    if (fullOwner.textContent !== owner) fullOwner.textContent = owner;
    for (const time of row.querySelectorAll(".lease-details time")) {
      const value = lease[time.dataset.field];
      if (time.dateTime !== value) {
        time.dateTime = value;
        time.textContent = dateTime(value);
      }
    }
  }
  el("lease-empty").hidden = leases.length > 0;
  if (focused && document.activeElement !== focused) {
    (focused.isConnected ? focused : list.querySelector("summary") || el("lease-heading")).focus({ preventScroll: true });
  }
}
