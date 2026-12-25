'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { checkSignature } = require('../src/signature');

const SCRIPT = path.join(__dirname, '../scripts/sign-updates.js');

function pair() {
  const { privateKey, publicKey } = crypto.generateKeyPairSync('ed25519');
  const raw = (key, type) => key.export({ format: 'der', type }).subarray(-32).toString('hex');
  return { secret: raw(privateKey, 'pkcs8'), key: raw(publicKey, 'spki') };
}

// A folder as electron-builder leaves it.
function built(version = '2.0.0', bytes = 'the installer') {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'cymatix-sign-'));
  const file = path.join(folder, `Cymatix-${version}.AppImage`);
  fs.writeFileSync(file, bytes);
  const sha512 = crypto.createHash('sha512').update(bytes).digest('base64');
  fs.writeFileSync(path.join(folder, 'latest-linux.yml'), `version: ${version}\nfiles:\n  - url: ${path.basename(file)}\n`
    + `    sha512: ${sha512}\npath: ${path.basename(file)}\nsha512: ${sha512}\nreleaseDate: '2026-12-25T00:00:00.000Z'\n`);
  return { folder, file };
}

function sign(folder, { secret, key }) {
  return spawnSync(process.execPath, [SCRIPT, folder], {
    encoding: 'utf8',
    windowsHide: true,
    env: { ...process.env, CYMATIX_RELEASE_SIGNING_KEY: secret, CYMATIX_RELEASE_KEY: key },
  });
}

const signatureIn = (folder) => /^signature: (\S+)$/m.exec(fs.readFileSync(path.join(folder, 'latest-linux.yml'), 'utf8'))[1];

test('what the script signs is believed, and nothing else', async () => {
  const keys = pair();
  const { folder, file } = built();
  const done = sign(folder, keys);
  assert.equal(done.status, 0, done.stderr);
  const good = { version: '2.0.0', downloadedFile: file, signature: signatureIn(folder) };
  await checkSignature(keys.key, good);

  const refused = async (key, info) => assert.rejects(checkSignature(key, info), /no good signature/);
  await refused(pair().key, good);
  await refused(keys.key, { ...good, version: '3.0.0' }); // an old one under a new number
  for (const signature of [undefined, null, 5, '', 'AAAA', ['x']]) await refused(keys.key, { ...good, signature });
  fs.appendFileSync(file, '!');
  await refused(keys.key, good);
});

test('the script signs only what is there, for the key the app knows', () => {
  const keys = pair();
  const { folder, file } = built();
  assert.notEqual(sign(folder, { ...keys, secret: '' }).status, 0, 'without a key');
  assert.notEqual(sign(folder, { ...keys, key: pair().key }).status, 0, 'with the key of another');
  fs.appendFileSync(file, '!');
  assert.notEqual(sign(folder, keys).status, 0, 'a file that is not the one in the list');
  assert.doesNotMatch(fs.readFileSync(path.join(folder, 'latest-linux.yml'), 'utf8'), /^signature/m);
  assert.notEqual(sign(fs.mkdtempSync(path.join(os.tmpdir(), 'cymatix-sign-')), keys).status, 0, 'no list at all');
});
