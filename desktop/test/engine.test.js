'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { findEngine } = require('../src/engine');

function folder() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'cymatix-engine-'));
}

function put(file, text) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text);
  return file;
}

test('packaged: the engine in the app', () => {
  const at = (platform, resourcesPath) => findEngine({ packaged: true, platform, resourcesPath, env: {} });
  assert.equal(at('win32', 'C:/App/resources'), path.join('C:/App/resources', 'engine', 'cymatix-rs.exe'));
  assert.equal(at('darwin', '/App/Resources'), path.join('/App/Resources', 'engine', 'cymatix-rs'));
});

test('development: CYMATIX_PROGRAM, else the newest build', () => {
  const repoRoot = folder();
  const find = (env) => findEngine({ packaged: false, platform: 'linux', repoRoot, env });
  assert.equal(find({ CYMATIX_PROGRAM: '/my/cymatix-rs' }), '/my/cymatix-rs');
  assert.throws(() => find({}), /cargo build/);
  const debug = put(path.join(repoRoot, 'rust/target/debug/cymatix-rs'), 'x');
  assert.equal(find({}), debug);
  const release = put(path.join(repoRoot, 'rust/target/release/cymatix-rs'), 'x');
  const later = new Date(Date.now() + 5000);
  fs.utimesSync(release, later, later);
  assert.equal(find({}), release);
});

test('AppImage: a copy that is still there when the app is closed', () => {
  // The app is a disk image that is mounted at another place every time.
  const root = folder();
  const userData = path.join(root, 'data');
  const mounted = put(path.join(root, 'mount', 'engine', 'cymatix-rs'), 'one');
  const find = () => findEngine({
    packaged: true, platform: 'linux', resourcesPath: path.join(root, 'mount'), userData, env: { APPIMAGE: '/x.AppImage' },
  });
  const copy = path.join(userData, 'resources', 'engine', 'cymatix-rs');
  assert.equal(find(), copy);
  assert.equal(fs.readFileSync(copy, 'utf8'), 'one');
  if (process.platform !== 'win32') assert.ok(fs.statSync(copy).mode & 0o100);

  const before = fs.statSync(copy).mtimeMs;
  assert.equal(find(), copy);
  assert.equal(fs.statSync(copy).mtimeMs, before, 'the same program is not copied again');
  fs.writeFileSync(mounted, 'two');
  find();
  assert.equal(fs.readFileSync(copy, 'utf8'), 'two', 'an update brings its own');
  assert.deepEqual(fs.readdirSync(path.dirname(copy)), ['cymatix-rs']);
});
