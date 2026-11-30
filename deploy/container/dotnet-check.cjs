'use strict';

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { spawn, execFileSync } = require('node:child_process');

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
    fs.mkdirSync(process.env.TMPDIR, { recursive: true });
    execFileSync('cp', ['-RP', '/work/.', '.'], { stdio: 'inherit' });
    // NuGet authenticates the HTTPS peer itself. The VM socket has a single fixed destination.
    relay = net.createServer(client => {
      const upstream = net.connect('/run/symphony-nuget.sock');
      client.on('error', () => upstream.destroy());
      upstream.on('error', () => client.destroy());
      client.on('close', () => upstream.destroy());
      upstream.on('close', () => client.destroy());
      client.pipe(upstream).pipe(client);
    });
    await new Promise((resolve, reject) => relay.once('error', reject).listen(443, '127.0.0.1', resolve));
  }
  try {
    const args = [phase, selectTarget(requested), '--nologo'];
    if (phase === 'restore') args.push('-p:Configuration=Release');
    else args.push('--no-restore', '--configuration', 'Release');
    const child = spawn('dotnet', args, { stdio: 'inherit' });
    const code = await new Promise((resolve, reject) => {
      child.once('error', reject);
      child.once('exit', (code, signal) => resolve(signal ? 1 : code));
    });
    process.exitCode = code;
  } finally {
    if (relay) relay.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
