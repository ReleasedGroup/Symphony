'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const { copyWorkspace, physicalPath, packageRelay, run } = require('./check-restore.cjs');

const bundledModules = '/opt/symphony-playwright/node_modules';

async function restore({ dotnetTarget, npmProject }) {
  copyWorkspace();
  if (dotnetTarget) {
    const target = physicalPath(dotnetTarget);
    const relay = await packageRelay('127.0.0.1', '/run/symphony-nuget.sock');
    try {
      const code = await run('dotnet', ['restore', target, '--nologo', '-p:Configuration=Release']);
      if (code) return code;
    } finally { relay.close(); }
  }
  if (npmProject) {
    const project = physicalPath(npmProject, true);
    physicalPath(path.join(project, 'package-lock.json'));
    const relay = await packageRelay('127.0.0.2', '/run/symphony-npm.sock');
    try {
      return await run('npm', ['ci', '--prefix', project, '--ignore-scripts', '--no-fund', '--no-audit',
        '--registry=https://registry.npmjs.org', '--fetch-retries=2']);
    } finally { relay.close(); }
  }
  return 0;
}

function installBundledFallbacks() {
  // ESM ignores NODE_PATH. Link missing packages in the disposable checkout so both module
  // systems resolve the bundled runner. Preserve any project-managed installations.
  for (const name of ['playwright', 'playwright-core', '@playwright/test']) {
    const link = path.join('node_modules', name);
    const parent = path.dirname(link);
    fs.mkdirSync(parent, { recursive: true });
    physicalPath(parent, true);
    if (!fs.lstatSync(link, { throwIfNoEntry: false })) fs.symlinkSync(path.join(bundledModules, name), link);
  }
}

async function test({ target }) {
  installBundledFallbacks();
  const selected = target ? physicalPath(target) : null;
  if (selected && /\.test\.(?:cjs|mjs|js)$/.test(selected)) {
    return run(process.execPath, ['--test', selected]);
  }
  const resolveFrom = createRequire(selected || path.join(process.cwd(), 'package.json'));
  const args = [resolveFrom.resolve('@playwright/test/cli'), 'test', '--workers=1'];
  if (selected) args.push('--config', selected);
  return run(process.execPath, args);
}

async function main() {
  const [, , phase, request] = process.argv;
  const options = JSON.parse(request);
  if (phase === 'restore') return restore(options);
  if (phase === 'test') return test(options);
  throw new Error('Unknown Playwright check phase.');
}

main().then(code => { process.exitCode = code; }).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
