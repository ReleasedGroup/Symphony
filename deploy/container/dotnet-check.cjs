'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { copyWorkspace, packageRelay, run } = require('./check-restore.cjs');

function selectTarget(requested) {
  const root = process.cwd();
  if (!requested) {
    const files = fs.readdirSync(root, { withFileTypes: true }).filter(entry => entry.isFile()).map(entry => entry.name);
    const solutions = files.filter(file => /\.slnx?$/i.test(file));
    const candidates = solutions.length ? solutions : files.filter(file => /\.(cs|fs|vb)proj$/i.test(file));
    if (candidates.length !== 1) {
      throw new Error('Specify the relative project or solution as target for this .NET check.');
    }
    requested = candidates[0];
  }
  const file = path.resolve(root, requested);
  if (!file.startsWith(root + path.sep) || fs.realpathSync(file) !== file || !fs.statSync(file).isFile()) {
    throw new Error('The target must be a physical project or solution in the assigned worktree.');
  }
  return file;
}

async function main() {
  const [, , phase, requested] = process.argv;
  if (!['restore', 'build', 'test'].includes(phase)) throw new Error('Unknown check phase.');
  process.umask(0o077);
  let relay;
  if (phase === 'restore') {
    copyWorkspace();
    relay = await packageRelay('127.0.0.1', '/run/symphony-nuget.sock');
  }
  try {
    const args = [phase, selectTarget(requested), '--nologo'];
    if (phase === 'restore') args.push('-p:Configuration=Release');
    else args.push('--no-restore', '--configuration', 'Release');
    process.exitCode = await run('dotnet', args);
  } finally {
    if (relay) relay.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
