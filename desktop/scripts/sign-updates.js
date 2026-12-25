'use strict';

// Signs the lists of updates (latest*.yml) that electron-builder wrote:
//
//     node scripts/sign-updates.js FOLDER
//
// CYMATIX_RELEASE_SIGNING_KEY is the private key and CYMATIX_RELEASE_KEY the
// public one that the app was built with, both 64 hex digits.

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const { hashOf, isKey, isSigned, signedText } = require('../src/signature');

const PKCS8 = Buffer.from('302e020100300506032b657004220420', 'hex');

async function main(folder) {
  const { CYMATIX_RELEASE_SIGNING_KEY: secret, CYMATIX_RELEASE_KEY: key } = process.env;
  if (!isKey(secret) || !isKey(key)) throw new Error('CYMATIX_RELEASE_SIGNING_KEY and CYMATIX_RELEASE_KEY must be set');
  const privateKey = crypto.createPrivateKey({ key: Buffer.concat([PKCS8, Buffer.from(secret, 'hex')]), format: 'der', type: 'pkcs8' });
  const lists = fs.readdirSync(folder).filter((name) => /^latest.*\.yml$/.test(name));
  if (!lists.length) throw new Error(`${folder} has no list of updates`);
  for (const list of lists) {
    const text = fs.readFileSync(path.join(folder, list), 'utf8');
    const [version, name, sha512] = ['version', 'path', 'sha512'].map((field) => {
      const found = new RegExp(`^${field}: '?([^'\r\n]+)'?\r?$`, 'm').exec(text);
      if (!found) throw new Error(`${list} has no ${field}`);
      return found[1];
    });
    if (/^signature:/m.test(text)) throw new Error(`${list} is signed already`);
    if (await hashOf(path.join(folder, name)) !== sha512) throw new Error(`${name} is not the file that ${list} means`);
    const signature = crypto.sign(null, signedText(version, sha512), privateKey).toString('base64');
    if (!isSigned(key, version, sha512, signature)) throw new Error('the two keys do not belong together');
    fs.appendFileSync(path.join(folder, list), `signature: ${signature}\n`);
    console.log(`signed ${list}: ${name}`);
  }
}

main(process.argv[2]).catch((err) => {
  console.error(err.message);
  process.exitCode = 1;
});
