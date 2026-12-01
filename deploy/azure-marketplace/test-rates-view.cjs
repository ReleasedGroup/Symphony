const assert = require("node:assert/strict");
const fs = require("node:fs");
const { resolve } = require("node:path");
const assets = resolve(__dirname, "../../src/Symphony.Host/wwwroot/assets");
const moduleUrl = source => "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const uiUrl = moduleUrl(fs.readFileSync(resolve(assets, "ui.js"), "utf8"));
const ratesUrl = moduleUrl(fs.readFileSync(resolve(assets, "rates.js"), "utf8").replace('"./ui.js"', JSON.stringify(uiUrl)));

(async () => {
  const { intervalRates, renderRates } = await import(ratesUrl);
  const { compactNumber, number, numberMarkup, eventAge, timeUntil } = await import(uiUrl);
  for (const value of [0, 999_999]) assert.equal(compactNumber(value), number(value));
  const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  for (const value of [1_000_000, 18_450_002]) assert.equal(compactNumber(value), compact.format(value));
  for (const locale of ["en-US", "en-IN", "fr-FR"]) {
    const formatter = new Intl.NumberFormat(locale);
    const parts = formatter.formatToParts(123_456_789.5);
    const groups = parts.filter(part => part.type === "group");
    const markup = numberMarkup(123_456_789.5, formatter);
    assert.equal(markup.split("<wbr>").length - 1, groups.length);
    assert.ok(markup.includes(groups[0].value + "<wbr>"));
    assert.equal(markup.replaceAll("<wbr>", ""), formatter.format(123_456_789.5));
  }
  const snapshot = (stamp, input, output) => ({
    generated_at: stamp, codex_totals: { input_tokens: input, output_tokens: output, total_tokens: input + output, seconds_running: 120 }
  });
  const before = snapshot("2026-11-30T10:00:00Z", 100, 0);
  const after = snapshot("2026-11-30T10:00:30Z", 130, 15);
  const interval = intervalRates(before, after);
  assert.deepEqual(interval, { seconds: 30, input_tokens: 60, output_tokens: 30, total_tokens: 90 });
  assert.equal(intervalRates(null, after), null);
  assert.equal(intervalRates(after, after), null);
  assert.equal(intervalRates(after, before), null);
  assert.equal(intervalRates(before, snapshot(after.generated_at, 99, 40)), null);
  assert.equal(intervalRates(before, snapshot(after.generated_at, 100, 0)).total_tokens, 0);

  const future = "2026-11-30T10:00:36Z", past = "2026-11-30T10:00:24Z";
  const format = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  assert.equal(eventAge(future, after.generated_at), "Just now");
  assert.equal(eventAge(past, after.generated_at), format.format(-6, "second"));
  assert.equal(eventAge(null, after.generated_at), "—");
  assert.equal(timeUntil(future, after.generated_at), format.format(6, "second"));
  assert.equal(timeUntil(past, after.generated_at), format.format(0, "second"));

  function panels(report, sample = interval, totals = after.codex_totals) {
    const output = {};
    renderRates({ ...after, codex_totals: totals, rate_limits: report }, sample,
      (id, markup) => { output[id] = markup; });
    return output;
  }
  const full = panels({ limitId: "codex", planType: "plus", credits: { hasCredits: true, balance: "0" },
    primary: { usedPercent: 0, windowDurationMins: 300, resetsAt: Date.parse(future) / 1000 },
    secondary: { used_percent: 100, window_duration_mins: 10080, resets_at: past } });
  assert.match(full["recent-throughput"], /90<\/strong>/);
  assert.match(full["lifetime-throughput"], /72.5<\/td>/);
  assert.match(panels(null, { ...interval, total_tokens: 0.01 })["recent-throughput"], /&lt;0\.1<\/strong>/);
  const limits = full["rate-limits"];
  for (const expected of ["5-hour window", "7-day window", 'aria-valuenow="0"', 'aria-valuenow="100"',
    "Reported reset time has passed", "Credit balance", ">0</dd>", "Plus"])
    assert.ok(limits.includes(expected), expected);
  const unavailable = panels({ limitId: "codex", primary: null, secondary: null, credits: null });
  assert.match(unavailable["rate-limits"], /no quota windows/);
  assert.doesNotMatch(unavailable["rate-limits"], /role="meter"|0%|Unlimited/);
  const legacy = panels({ remaining: 42, custom: { message: "<tag>" } })["rate-limits"];
  assert.match(legacy, /Remaining<\/dt><dd>42/);
  assert.match(legacy, /&lt;tag&gt;/);
  const requestWindow = panels({ primary: { remainingRequests: 37, window_minutes: 60 } })["rate-limits"];
  assert.match(requestWindow, /Remaining requests<\/dt><dd>37/);
  assert.match(requestWindow, /1-hour window/);
  assert.doesNotMatch(requestWindow, /role="meter"/);
  const empty = panels(null, null, { ...before.codex_totals, seconds_running: 0 });
  assert.match(empty["rate-limits"], /No rate-limit report yet/);
  assert.match(empty["recent-throughput"], /second sample/);
  assert.match(empty["lifetime-throughput"], /—<\/td>/);
})().catch(error => { console.error(error); process.exitCode = 1; });
