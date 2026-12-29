'use strict';

// Whether an update is ours. The place it comes from is not believed: the list
// of updates carries an Ed25519 signature, and the app the key to check it.
// scripts/sign-updates.js makes it, with the key that the engine's releases
// are signed with too.

const crypto = require('node:crypto');
const fs = require('node:fs');
const { pipeline } = require('node:stream/promises');

// Begins with what it is for, so that no other signature of ours fits.
const signedText = (version, sha512) => Buffer.from(`cymatix-desktop-update 1\n${version}\n${sha512}\n`);

async function hashOf(file) {
  const hash = crypto.createHash('sha512');
  await pipeline(fs.createReadStream(file), hash);
  return hash.digest('base64');
}

const SPKI = Buffer.from('302a300506032b6570032100', 'hex');

function isKey(hex) {
  return typeof hex === 'string' && /^[0-9a-f]{64}$/i.test(hex);
}

function isSigned(key, version, sha512, signature) {
  if (!isKey(key) || typeof signature !== 'string') return false;
  const publicKey = crypto.createPublicKey({ key: Buffer.concat([SPKI, Buffer.from(key, 'hex')]), format: 'der', type: 'spki' });
  return crypto.verify(null, signedText(version, sha512), publicKey, Buffer.from(signature, 'base64'));
}

// `info` is what electron-updater says about the file that it downloaded.
async function checkSignature(key, { version, downloadedFile, signature }) {
  if (!isSigned(key, version, await hashOf(downloadedFile), signature)) {
    throw new Error('the update has no good signature, so it is not used');
  }
}

module.exports = { checkSignature, hashOf, isKey, isSigned, signedText };
