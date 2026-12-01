export const el = id => document.getElementById(id);
export function html(value) {
  return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}
export const icon = name => `<i class="icon i-${name}" aria-hidden="true"></i>`;
const numbers = new Intl.NumberFormat();
const compactNumbers = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
const relativeTimes = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
const times = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const dates = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
const timestamps = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
export const number = value => numbers.format(value ?? 0);
export const compactNumber = value => Math.abs(value) >= 1_000_000 ? compactNumbers.format(value) : number(value);
export function numberMarkup(value, formatter = numbers) {
  return formatter.formatToParts(value ?? 0)
    .map(part => html(part.value) + (part.type === "group" ? "<wbr>" : "")).join("");
}
function relativeSeconds(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  for (const [unit, size] of [["day", 86400], ["hour", 3600], ["minute", 60], ["second", 1]])
    if (Math.abs(seconds) >= size || size === 1)
      return relativeTimes.format(Math.round(seconds / size), unit);
}
export function eventAge(value, asOf) {
  const age = Math.floor((Date.parse(asOf) - Date.parse(value)) / 1000);
  return age <= 0 ? "Just now" : relativeSeconds(-age);
}
export function timeUntil(value, asOf) {
  return relativeSeconds(Math.max(0, Math.ceil((Date.parse(value) - Date.parse(asOf)) / 1000)));
}
export function duration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  if (seconds < 60) return Math.round(seconds) + "s";
  if (seconds < 3600) return Math.round(seconds / 60) + "m";
  return +(seconds / 3600).toFixed(1) + "h";
}
function formatTimestamp(value, formatter) {
  if (value == null || value === "") return "—";
  const date = value instanceof Date ? value : new Date(value);
  return Number.isFinite(date.getTime()) ? formatter.format(date) : "—";
}
export const clock = value => formatTimestamp(value, times);
export const shortDate = value => formatTimestamp(value, dates);
export const dateTime = value => formatTimestamp(value, timestamps);
export const badge = (label, tone = "") => `<span class="badge ${tone}"><span class="dot"></span>${html(label)}</span>`;
export const empty = (glyph, title, text = "") => `<div class="empty"><span class="empty-glyph">${icon(glyph)}</span><strong>${html(title)}</strong>${text ? `<p>${html(text)}</p>` : ""}</div>`;
export const head = (title, extra = "") => `<div class="panel-head"><h2>${html(title)}</h2>${extra}</div>`;
export const link = (label, route) => `<a class="text-link" href="#${route}">${html(label)} ${icon("chevron-right")}</a>`;
export const facts = rows => `<dl class="facts">${rows.map(([label, value]) => `<div><dt>${html(label)}</dt><dd>${html(value ?? "—")}</dd></div>`).join("")}</dl>`;
export async function request(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", ...options });
  const json = response.headers.get("content-type")?.includes("json");
  const data = json ? await response.json() : await response.text();
  if (!response.ok) throw Object.assign(new Error(data?.error?.message || `Request failed (HTTP ${response.status}).`), { status: response.status });
  return { data, headers: response.headers };
}
export async function send(url, method, body, signal) {
  return (await request(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal })).data;
}
