'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { copyWorkspace, physicalPath, packageRelay, run } = require('./check-restore.cjs');

async function restore(check, directory) {
  copyWorkspace();
  process.chdir(physicalPath(directory, true));
  if (!['npm_script', 'npm_lock'].includes(check)) return 0;
  physicalPath('package.json');
  if (check === 'npm_script') physicalPath('package-lock.json');
  const relay = await packageRelay('127.0.0.2', '/run/symphony-npm.sock');
  try {
    const operation = check === 'npm_lock' ? ['install', '--package-lock-only'] : ['ci'];
    return await run('npm', [...operation, '--ignore-scripts', '--legacy-peer-deps', '--no-audit', '--no-fund',
      '--registry=https://registry.npmjs.org', '--fetch-retries=2']);
  } finally { relay.close(); }
}

async function lint(target) {
  const files = [];
  function collect(name) {
    if (fs.lstatSync(name).isDirectory()) {
      for (const entry of fs.readdirSync(name, { withFileTypes: true })) {
        if (!entry.isSymbolicLink() && !['.git', '.codex', '.agents', 'vendor', 'node_modules'].includes(entry.name)) {
          collect(path.join(name, entry.name));
        }
      }
    } else if (name.endsWith('.php') && fs.lstatSync(name).isFile()) {
      files.push(name);
    }
  }
  collect(physicalPath(target, fs.lstatSync(target).isDirectory()));
  if (!files.length) throw new Error('The selected path contains no PHP files.');
  for (let i = 0; i < files.length; i += 100) {
    const code = await run('php', ['-l', ...files.slice(i, i + 100)]);
    if (code) return code;
  }
  console.log('Linted ' + files.length + ' PHP files.');
  return 0;
}

async function main() {
  const [, , phase, check, request] = process.argv;
  const { workingDirectory = '.', target, script, inputFiles = [], pattern = 'test*.py' } = JSON.parse(request);
  if (phase === 'restore') return restore(check, workingDirectory);
  if (phase !== 'test') throw new Error('Unknown check phase.');
  process.chdir(physicalPath(workingDirectory, true));
  switch (check) {
    case 'npm_script': {
      const manifest = JSON.parse(fs.readFileSync(physicalPath('package.json'), 'utf8'));
      if (!Object.hasOwn(manifest.scripts || {}, script)) throw new Error('Unknown package.json script.');
      const code = await run('npm', ['rebuild', '--offline', '--no-audit', '--no-fund']);
      return code || run('npm', ['--offline', 'run', script]);
    }
    case 'php_lint': return lint(target || '.');
    case 'php_test': return run('php', [physicalPath(target), ...inputFiles.map(file => physicalPath(file))]);
    case 'composer_validate': return run('composer', ['--no-plugins', '--no-scripts', 'validate', '--no-check-publish', physicalPath('composer.json')]);
    case 'python_tests':
      return run('python3', ['-B', '-c', [
        'import sys, unittest',
        'suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern=sys.argv[2])',
        'if not suite.countTestCases(): sys.exit("No Python tests matched the selected directory and pattern.")',
        'sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())',
      ].join('\n'), physicalPath(target || '.', true), pattern]);
    default: throw new Error('Unknown project check.');
  }
}

main().then(code => { process.exitCode = code; }).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
