'use strict';

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { execFileSync, spawn } = require('node:child_process');

function copyWorkspace() {
  process.umask(0o077);
  fs.mkdirSync(process.env.TMPDIR, { recursive: true });
  execFileSync('cp', ['-RP', '/work/.', '.'], { stdio: 'inherit' });
}

function physicalPath(relative, directory = false) {
  const root = process.cwd();
  const file = path.resolve(root, relative);
  if ((file !== root && !file.startsWith(root + path.sep)) || fs.realpathSync(file) !== file ||
      !(directory ? fs.statSync(file).isDirectory() : fs.statSync(file).isFile())) {
    throw new Error('Expected a physical ' + (directory ? 'directory' : 'file') + ' in the assigned worktree.');
  }
  return file;
}

async function packageRelay(address, socket) {
  // The client authenticates the registry with TLS. Each VM socket has one fixed destination.
  const relay = net.createServer(client => {
    const upstream = net.connect(socket);
    client.on('error', () => upstream.destroy());
    upstream.on('error', () => client.destroy());
    client.on('close', () => upstream.destroy());
    upstream.on('close', () => client.destroy());
    client.pipe(upstream).pipe(client);
  });
  await new Promise((resolve, reject) => relay.once('error', reject).listen(443, address, resolve));
  return relay;
}

async function run(program, args) {
  const child = spawn(program, args, { stdio: 'inherit' });
  return new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('exit', (code, signal) => resolve(signal ? 1 : code));
  });
}

module.exports = { copyWorkspace, physicalPath, packageRelay, run };
