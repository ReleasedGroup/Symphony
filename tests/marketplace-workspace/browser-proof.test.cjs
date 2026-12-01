'use strict';

const assert = require('node:assert/strict');
const { before, after, test } = require('node:test');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const { chromium, firefox, webkit, devices } = require('playwright');
const isNumber = require('is-number');

let server, url;
before(async () => {
  assert.equal(isNumber(42), true);
  assert.deepEqual(Object.keys(os.networkInterfaces()), ['lo']);
  for (const file of ['/run/symphony-npm.sock', '/run/symphony-nuget.sock', '/var/run/docker.sock', '/work/proof.txt'])
    assert.equal(fs.existsSync(file), false, file);
  for (const name of ['GITHUB_TOKEN', 'OPENAI_API_KEY', 'MARKETPLACE_LEASE_KEY'])
    assert.equal(process.env[name], undefined, name);
  server = http.createServer((_req, res) => {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end('<meta name="viewport" content="width=device-width,initial-scale=1"><button onclick="this.textContent=42">Count</button>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  url = 'http://127.0.0.1:' + server.address().port;
});
after(() => server?.close());

for (const [name, engine, channel, device] of [
  ['Chromium', chromium, undefined, 'Desktop Chrome'], ['Chrome', chromium, 'chrome', 'Desktop Chrome'],
  ['Edge', chromium, 'msedge', 'Desktop Edge'], ['Firefox', firefox, undefined, 'Desktop Firefox'],
  ['WebKit', webkit, undefined, 'Desktop Safari'], ['Android emulation', chromium, 'chrome', 'Pixel 7'],
  ['iPhone emulation', webkit, undefined, 'iPhone 13'],
]) {
  test(name, async t => {
    const browser = await engine.launch({ channel });
    t.after(() => browser.close());
    const page = await browser.newPage(devices[device]);
    await page.goto(url);
    const button = page.getByRole('button', { name: 'Count' });
    if (devices[device].hasTouch) await button.tap(); else await button.click();
    assert.equal(await page.getByRole('button').textContent(), '42');
    assert.equal(await page.evaluate(() => innerWidth), devices[device].viewport.width);
  });
}
