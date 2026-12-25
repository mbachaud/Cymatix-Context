'use strict';

// Builds the engine and puts it where electron-builder takes it from.
//
//   node scripts/build-engine.js [PROGRAM]     a program that is already built

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const desktop = path.resolve(__dirname, '..');
const name = process.platform === 'win32' ? 'cymatix-rs.exe' : 'cymatix-rs';
const rust = path.join(desktop, '..', 'rust');

let program = process.argv[2];
if (!program) {
  const env = { ...process.env };
  // Without this Windows needs a runtime that not every computer has.
  if (process.platform === 'win32' && !env.RUSTFLAGS && !/gnu/.test(execFileSync('rustc', ['-vV'], { encoding: 'utf8' }))) {
    env.RUSTFLAGS = '-C target-feature=+crt-static';
  }
  execFileSync('cargo', ['build', '--release', '--locked', '-p', 'cymatix'], { cwd: rust, env, stdio: 'inherit' });
  program = path.join(rust, 'target', 'release', name);
}
const out = path.join(desktop, 'dist-engine');
fs.rmSync(out, { recursive: true, force: true });
fs.mkdirSync(out);
fs.copyFileSync(program, path.join(out, name));
fs.chmodSync(path.join(out, name), 0o755);
console.log(`${path.join(out, name)}: ${execFileSync(path.join(out, name), ['--version'], { encoding: 'utf8' }).trim()}`);
