export const el = id => document.getElementById(id);
export function html(value) {
  return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}
export const icon = name => `<i class="icon i-${name}" aria-hidden="true"></i>`;
export const number = value => new Intl.NumberFormat().format(value ?? 0);
export function relative(value, clamp = false) {
  if (!value) return "—";
  let seconds = Math.round((new Date(value).getTime() - Date.now()) / 1000);
  if (!Number.isFinite(seconds)) return "—";
  if (clamp) seconds = Math.max(seconds, 0);
  for (const [unit, size] of [["day", 86400], ["hour", 3600], ["minute", 60], ["second", 1]])
    if (Math.abs(seconds) >= size || size === 1)
      return new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }).format(Math.round(seconds / size), unit);
}
export function duration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  if (seconds < 60) return Math.round(seconds) + "s";
  if (seconds < 3600) return Math.round(seconds / 60) + "m";
  return +(seconds / 3600).toFixed(1) + "h";
}
export const clock = value => value ? new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }) : "—";
export const badge = (label, tone = "") => `<span class="badge ${tone}"><span class="dot"></span>${html(label)}</span>`;
export const empty = (glyph, title, text = "") => `<div class="empty"><span class="empty-glyph">${icon(glyph)}</span><strong>${html(title)}</strong>${text ? `<p>${html(text)}</p>` : ""}</div>`;
export const head = (title, extra = "") => `<div class="panel-head"><h2>${html(title)}</h2>${extra}</div>`;
export const link = (label, route) => `<a class="text-link" href="#${route}">${html(label)} ${icon("chevron-right")}</a>`;
export const facts = rows => `<dl class="facts">${rows.map(([label, value]) => `<div><dt>${html(label)}</dt><dd>${html(value ?? "—")}</dd></div>`).join("")}</dl>`;
export async function request(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", ...options });
  const json = response.headers.get("content-type")?.includes("json");
  const data = json ? await response.json() : await response.text();
  if (!response.ok) throw new Error(data?.error?.message || `Request failed (HTTP ${response.status}).`);
  return { data, headers: response.headers };
}
export async function send(url, method, body) {
  return (await request(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).data;
}
