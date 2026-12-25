'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');

const { Updates } = require('../src/updates');

function harness({ answer = false, check = async () => {}, verify = async () => {} } = {}) {
  const updater = Object.assign(new EventEmitter(), {
    checkForUpdates: check,
    quitAndInstall: (...args) => calls.push(['install', ...args]),
  });
  const calls = [];
  const updates = new Updates({
    updater,
    verify,
    ask: async (version) => { calls.push(['ask', version]); return answer; },
    beforeInstall: async () => calls.push(['stop']),
    changed: () => calls.push(['changed', updates.state]),
    log: () => {},
  });
  return { updater, updates, calls };
}

const settle = () => new Promise((resolve) => { setImmediate(resolve); });

test('an update is downloaded, and installed only on a yes', async () => {
  const { updater, updates, calls } = harness();
  await updates.check();
  assert.equal(updater.autoDownload, true);
  assert.equal(updater.autoInstallOnAppQuit, false, 'quitting is not agreeing');
  updater.emit('update-available', { version: '2.0.0' });
  assert.equal(updates.state, 'downloading');
  updater.emit('update-downloaded', { version: '2.0.0' });
  await settle();
  assert.deepEqual(calls.filter(([what]) => what !== 'changed'), [['ask', '2.0.0']]);
  assert.equal(updates.ready, '2.0.0');

  // Later, from the menu of the tray.
  await updates.install();
  assert.deepEqual(calls.filter(([what]) => what !== 'changed').slice(1), [['stop'], ['install', true, true]]);
});

test('a yes stops the engine first, then installs, once', async () => {
  const { updater, updates, calls } = harness({ answer: true });
  await updates.check();
  updater.emit('update-downloaded', { version: '2.0.0' });
  updater.emit('update-downloaded', { version: '2.0.0' });
  await settle();
  await updates.install();
  const steps = calls.filter(([what]) => what !== 'changed').map(([what]) => what);
  assert.deepEqual(steps, ['ask', 'stop', 'install']);
});

test('an update without our signature is neither offered nor installed', async () => {
  const seen = [];
  const { updater, updates, calls } = harness({ answer: true, verify: async (info) => { seen.push(info); throw new Error('no good signature'); } });
  const info = { version: '2.0.0', downloadedFile: '/x' };
  updater.emit('update-downloaded', info);
  await settle();
  await updates.install();
  assert.deepEqual(calls.filter(([what]) => what !== 'changed'), []);
  assert.deepEqual(seen, [info]);
  assert.deepEqual([updates.state, updates.error, updates.ready], ['failed', 'no good signature', null]);
});

// Checks by the file, as the real one does.
const onlyGood = async ({ downloadedFile }) => { if (downloadedFile !== '/good') throw new Error('no good signature'); };
const steps = (calls) => calls.filter(([what]) => what !== 'changed').map(([what]) => what);

test('another file under the same version is checked too', async () => {
  const { updater, updates, calls } = harness({ verify: onlyGood });
  updater.emit('update-downloaded', { version: '2.0.0', downloadedFile: '/good' });
  await settle();
  assert.equal(updates.ready, '2.0.0');
  updater.emit('update-downloaded', { version: '2.0.0', downloadedFile: '/bad' });
  await settle();
  assert.deepEqual([updates.ready, updates.state], [null, 'failed']);
  await updates.install();
  assert.deepEqual(steps(calls), ['ask']);

  updater.emit('update-downloaded', { version: '2.0.0', downloadedFile: '/good' });
  await settle();
  assert.equal(updates.ready, '2.0.0');
  assert.deepEqual(steps(calls), ['ask'], 'asked once for a version');
});

test('a file that changed since it was checked is not installed, and the engine goes on', async () => {
  let isGood = true;
  const { updater, updates, calls } = harness({ verify: async () => { if (!isGood) throw new Error('no good signature'); } });
  updater.emit('update-downloaded', { version: '2.0.0', downloadedFile: '/x' });
  await settle();
  isGood = false;
  await updates.install();
  assert.deepEqual(steps(calls), ['ask']);
  assert.deepEqual([updates.ready, updates.state, updates.installing], [null, 'failed', false]);
});

test('what arrives while the engine stops is not installed', async () => {
  const { updater, updates, calls } = harness({ verify: onlyGood });
  updater.emit('update-downloaded', { version: '2.0.0', downloadedFile: '/good' });
  await settle();
  updates.beforeInstall = async () => { updater.emit('update-downloaded', { version: '3.0.0', downloadedFile: '/bad' }); };
  await updates.install();
  assert.ok(!steps(calls).includes('install'));
});

test('nothing new is looked for while one is installed', async () => {
  let checks = 0;
  const { updates } = harness({ check: async () => { checks += 1; } });
  updates.installing = true;
  await updates.check();
  assert.equal(checks, 0);
});

test('an updater needs a check of signatures', () => {
  assert.throws(() => new Updates({ updater: new EventEmitter(), ask: async () => true }), /verify/);
});

test('nothing is installed before it was downloaded', async () => {
  const { updates, calls } = harness();
  await updates.install();
  assert.deepEqual(calls, []);
});

test('a check that fails is kept for the diagnostics', async () => {
  const { updater, updates } = harness({ check: async () => { throw new Error('no network\n  at x'); } });
  await updates.check();
  const { state, error, checked_at: at } = updates.report();
  assert.deepEqual([state, error], ['failed', 'no network']);
  assert.ok(!Number.isNaN(Date.parse(at)));
  updater.emit('update-not-available');
  assert.equal(updates.report().state, 'current');
  assert.equal(updates.report().error, undefined);
});

test('without an updater it says why', async () => {
  const updates = new Updates({ why: 'macOS updates need a signed app' });
  await updates.check();
  assert.deepEqual(updates.report(), { state: 'off', error: 'macOS updates need a signed app' });
});
