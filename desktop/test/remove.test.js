'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { BROWSER_FILES, clearBrowserFilesAfter, removeCymatix } = require('../src/remove');

const PLAN = {
  other_install: null,
  items: [
    { kind: 'process', label: 'mcp pid 7', action: 'stop' },
    { kind: 'mcp', label: 'cymatix-context in ~/.claude.json', action: 'remove' },
    { kind: 'store', label: 'store ~/x/genome.db', action: 'keep', reason: 'your data' },
    { kind: 'package', label: 'the app', action: 'manual' },
  ],
};
const WITH_DATA = {
  ...PLAN,
  items: PLAN.items.map((i) => (i.kind === 'store' ? { ...i, action: 'remove', reason: '' } : i)),
};

function harness({ answers, done = { failed: [] }, plan = PLAN }) {
  const calls = [];
  const asked = [];
  const run = async (args) => {
    calls.push(args.join(' '));
    if (args.includes('--yes')) return done;
    return args.includes('--delete-data') ? WITH_DATA : plan;
  };
  const go = () => removeCymatix({
    run,
    ask: async (question) => { asked.push(question); return answers.shift(); },
    before: async () => calls.push('engine stopped'),
    after: async () => calls.push('cleaned up'),
  });
  return { go, calls, asked };
}

test('it shows what goes and what stays, and no means no', async () => {
  const { go, calls, asked } = harness({ answers: [{ yes: false }] });
  assert.equal(await go(), null);
  assert.deepEqual(calls, ['uninstall --dry-run --json']);
  assert.match(asked[0].detail, /Stop\n {2}mcp pid 7\nRemove\n {2}cymatix-context in ~\/.claude.json/);
  assert.match(asked[0].detail, /Keep\n {2}store ~\/x\/genome.db {2}\(your data\)/);
  assert.ok(!asked[0].detail.includes('the app'));
  assert.match(asked[0].checkbox, /knowledge stores/);
});

test('a yes stops the engine, then removes, and keeps the stores', async () => {
  const { go, calls } = harness({ answers: [{ yes: true, checked: false }] });
  assert.deepEqual(await go(), { failed: [] });
  assert.deepEqual(calls, ['uninstall --dry-run --json', 'engine stopped', 'uninstall --yes --json', 'cleaned up']);
});

test('stores go only after a second question that names them', async () => {
  const no = harness({ answers: [{ yes: true, checked: true }, { yes: false }] });
  assert.equal(await no.go(), null);
  assert.match(no.asked[1].detail, /store ~\/x\/genome.db/);
  assert.ok(!no.asked[1].detail.includes('.claude.json'));
  assert.ok(!no.calls.includes('engine stopped'));
  const yes = harness({ answers: [{ yes: true, checked: true }, { yes: true }] });
  await yes.go();
  assert.ok(yes.calls.includes('uninstall --yes --json --delete-data'));
});

test('what failed is told, and nothing is cleaned up then', async () => {
  const { go, calls } = harness({ answers: [{ yes: true }], done: { failed: ['pid 7 is still running'] } });
  assert.deepEqual((await go()).failed, ['pid 7 is still running']);
  assert.ok(!calls.includes('cleaned up'));
});

test('the Windows uninstaller clears the same files of the browser', () => {
  const text = fs.readFileSync(path.join(__dirname, '..', 'installer.nsh'), 'utf8');
  const named = [...text.matchAll(/insertmacro removeBrowserFile "(.+)"/g)].map((m) => m[1]);
  assert.deepEqual(named, BROWSER_FILES);
});

// Windows has an uninstaller, which does it.
test('only files of the browser are cleared, once the app has ended', { skip: process.platform === 'win32' }, async () => {
  const data = fs.mkdtempSync(path.join(os.tmpdir(), 'cymatix-remove-'));
  for (const name of [...BROWSER_FILES, 'genomes', 'traces']) fs.mkdirSync(path.join(data, name, 'x'), { recursive: true });
  fs.writeFileSync(path.join(data, 'cymatix.toml'), '');
  const app = spawn('sleep', ['30']);
  const cleaner = clearBrowserFilesAfter(app.pid, data);
  cleaner.ref(); // the app does not wait for it, this test does
  await new Promise((resolve) => { setTimeout(resolve, 600); });
  assert.ok(fs.existsSync(path.join(data, 'Cache')), 'it waits');
  app.kill();
  await once(cleaner, 'exit');
  assert.deepEqual(fs.readdirSync(data).sort(), ['cymatix.toml', 'genomes', 'traces']);
});
