'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  DEFAULT_PREFS,
  PREFS_FILE,
  loadPrefs,
  savePrefs,
  shouldStartHidden,
} = require('../src/prefs');

function tempDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'cymatix-desktop-prefs-'));
}

test('loadPrefs returns defaults when file is missing or corrupt', () => {
  const dir = tempDir();
  assert.deepEqual(loadPrefs(dir), DEFAULT_PREFS);
  fs.writeFileSync(path.join(dir, PREFS_FILE), '{not-valid-json', 'utf8');
  assert.deepEqual(loadPrefs(dir), DEFAULT_PREFS);
});

test('savePrefs merges patches, strips unknown keys, and persists atomically', () => {
  const dir = tempDir();
  const s1 = savePrefs(dir, { minimizeToTray: false, bogus: 123 });
  assert.deepEqual(s1, { minimizeToTray: false, startMinimized: false });
  assert.deepEqual(loadPrefs(dir), s1);

  const s2 = savePrefs(dir, { startMinimized: true });
  assert.deepEqual(s2, { minimizeToTray: false, startMinimized: true });
  assert.deepEqual(loadPrefs(dir), s2);
});

test('shouldStartHidden honors CLI flags and startMinimized preference', () => {
  assert.equal(shouldStartHidden(['electron', '.'], { startMinimized: false }), false);
  assert.equal(shouldStartHidden(['electron', '.', '--hidden'], { startMinimized: false }), true);
  assert.equal(shouldStartHidden(['electron', '.', '--minimized'], { startMinimized: false }), true);
  assert.equal(shouldStartHidden(['electron', '.'], { startMinimized: true }), true);
});
