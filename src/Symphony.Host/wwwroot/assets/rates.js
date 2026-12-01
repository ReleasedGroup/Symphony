import { html, icon, head, facts, empty, number, numberMarkup, duration, dateTime, timeUntil } from "./ui.js";

const tokenFields = [["Total", "total_tokens"], ["Input", "input_tokens"], ["Output", "output_tokens"]];
const decimal = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const rateMarkup = rate => !Number.isFinite(rate) ? "—" : rate > 0 && rate < 0.1 ? "&lt;0.1" : numberMarkup(rate, decimal);

export function intervalRates(previous, current) {
  if (!previous?.codex_totals || !current?.codex_totals) return null;
  const seconds = (Date.parse(current.generated_at) - Date.parse(previous.generated_at)) / 1000;
  if (!Number.isFinite(seconds) || seconds <= 0) return null;
  const rates = { seconds };
  for (const [, field] of tokenFields) {
    const before = previous.codex_totals[field], after = current.codex_totals[field];
    if (!Number.isFinite(before) || !Number.isFinite(after) || before < 0 || after < before) return null;
    rates[field] = (after - before) * 60 / seconds;
  }
  return rates;
}

const fieldLabel = key => {
  const words = String(key).replace(/([a-z])([A-Z])/g, "$1 $2").replaceAll("_", " ").toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
};

function reportedFacts(value, label, rows, usedKeys = []) {
  if (value != null && typeof value === "object") {
    for (const [key, child] of Object.entries(value)) {
      if (!usedKeys.includes(key)) reportedFacts(child, [label, fieldLabel(key)].filter(Boolean).join(" · "), rows);
    }
  } else if (value != null) rows.push([label || "Reported limit", value]);
}

function windowDuration(minutes) {
  if (!Number.isFinite(minutes) || minutes <= 0) return "";
  if (minutes % 1440 === 0) return number(minutes / 1440) + "-day window";
  if (minutes % 60 === 0) return number(minutes / 60) + "-hour window";
  return number(minutes) + "-minute window";
}

function quotaWindow(label, window, asOf) {
  const name = windowDuration(window.windowDurationMins ?? window.window_duration_mins ?? window.window_minutes);
  const used = window.usedPercent ?? window.used_percent;
  const hasUsage = Number.isFinite(used) && used >= 0;
  const reset = window.resetsAt ?? window.resets_at;
  // Codex emits Unix seconds. Some providers supply ISO dates instead.
  const resetMs = typeof reset === "number" ? reset * 1000 : typeof reset === "string" ? Date.parse(reset) : NaN;
  const resetsAt = new Date(resetMs);
  let timing = "";
  if (Number.isFinite(resetsAt.getTime())) {
    const iso = resetsAt.toISOString();
    const caption = resetMs > Date.parse(asOf) ? "Resets " + timeUntil(iso, asOf) : "Reported reset time has passed";
    timing = `<p class="quota-reset">${html(caption)} · <time datetime="${html(iso)}">${html(dateTime(iso))}</time></p>`;
  }
  const value = hasUsage ? decimal.format(used) + "% used" : "Usage not reported";
  const percent = hasUsage ? Math.min(100, used) : 0;
  const meter = hasUsage ? `<div class="quota-meter${used >= 100 ? " exhausted" : ""}" role="meter" aria-label="${label} quota used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-valuetext="${html(value)}"><span style="width:${percent}%"></span></div>` : "";
  const other = [];
  reportedFacts(window, "", other, ["windowDurationMins", "window_duration_mins", "window_minutes",
    "usedPercent", "used_percent", "resetsAt", "resets_at"]);
  return `<article class="quota-window"><div><h3>${html(label)}${name ? " · " + html(name) : ""}</h3><strong>${html(value)}</strong></div>${meter}${timing}${other.length ? facts(other) : ""}</article>`;
}

function quotaReport(report, asOf) {
  if (report == null) return empty("chart-bar", "No rate-limit report yet", "Codex can report provider quotas during a session.");
  const rows = [];
  const name = report.limitName ?? report.limit_name ?? report.limitId ?? report.limit_id;
  const plan = report.planType ?? report.plan_type;
  const reached = report.rateLimitReachedType ?? report.rate_limit_reached_type;
  if (name) rows.push(["Limit", name]);
  if (plan) rows.push(["Plan", fieldLabel(plan)]);
  if (reached) rows.push(["Limit reached", fieldLabel(reached)]);
  const credits = report.credits;
  if (credits != null && typeof credits === "object") {
    const available = credits.hasCredits ?? credits.has_credits;
    if (credits.unlimited === true) rows.push(["Credits", "Unlimited"]);
    else if (typeof available === "boolean") rows.push(["Credits", available ? "Available" : "Unavailable"]);
    if (credits.balance != null) rows.push(["Credit balance", credits.balance]);
    reportedFacts(credits, "Credits", rows, ["unlimited", "hasCredits", "has_credits", "balance"]);
  } else if (credits != null) rows.push(["Credits", credits]);
  const known = ["primary", "secondary", "credits", "planType", "plan_type", "limitName", "limit_name",
    "limitId", "limit_id", "rateLimitReachedType", "rate_limit_reached_type"];
  const other = [];
  reportedFacts(report, "", other, known);
  const windows = [["Primary", report.primary], ["Secondary", report.secondary]]
    .filter(([, window]) => window != null && typeof window === "object")
    .map(([label, window]) => quotaWindow(label, window, asOf));
  const quota = windows.length ? `<div class="quota-windows">${windows.join("")}</div>` :
    other.length ? "" : '<p class="panel-note quota-note">The provider supplied no quota windows or reset times in this report.</p>';
  return quota + (rows.length || other.length ? facts([...rows, ...other]) : "");
}

export function renderRates(snapshot, interval, renderPanel, azureMarketplace) {
  const totals = snapshot.codex_totals;
  const measured = interval && (interval.seconds < 1 ? "less than one second" : duration(interval.seconds));
  renderPanel("recent-throughput", head("Recent throughput", icon("activity")) +
    `<div class="throughput-value"><strong>${rateMarkup(interval?.total_tokens)}</strong><span>tokens / min</span></div>
    <dl class="throughput-split">${tokenFields.slice(1).map(([label, field]) =>
      `<div><dt>${label} / min</dt><dd>${rateMarkup(interval?.[field])}</dd></div>`).join("")}</dl>
    <p class="throughput-caption">${interval ? "Measured over " + html(measured) + " across all agents." :
      "The next refresh supplies a second sample."}</p>`);
  const rows = tokenFields.map(([label, field]) => {
    const value = totals[field];
    const average = Number.isFinite(value) && totals.seconds_running > 0 ? value * 60 / totals.seconds_running : null;
    return `<tr><th scope="row">${label}</th><td>${Number.isFinite(value) ? numberMarkup(value) : "—"}</td><td>${rateMarkup(average)}</td></tr>`;
  });
  renderPanel("lifetime-throughput", head("Lifetime throughput") +
    `<table class="rate-table" aria-label="Lifetime token throughput"><thead><tr><th scope="col">Tokens</th><th scope="col">Recorded</th><th scope="col">Per agent minute</th></tr></thead><tbody>${rows.join("")}</tbody></table>
    <p class="panel-note rate-foot">Cumulative agent runtime · ${html(duration(totals.seconds_running))}</p>`);
  const at = snapshot.rate_limits_reported_at;
  const stamp = at ? `<small>Reported <time datetime="${html(at)}">${html(dateTime(at))}</time></small>` : "";
  const account = azureMarketplace ? `<p class="panel-note"><a class="text-link" href="https://platform.openai.com/settings/organization/limits" target="_blank" rel="noreferrer">OpenAI account limits ${icon("external-link")}</a></p>` : "";
  renderPanel("rate-limits", head("Provider rate limits", stamp) + quotaReport(snapshot.rate_limits, snapshot.generated_at) + account);
}
