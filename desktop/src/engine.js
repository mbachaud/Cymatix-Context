'use strict';

// Where the engine is: `cymatix-rs`, one program for the launcher, the
// servers, the tools of chats and the command line.

const fs = require('node:fs');
const path = require('node:path');

function isSame(a, b) {
  try {
    return fs.statSync(a).size === fs.statSync(b).size && fs.readFileSync(a).equals(fs.readFileSync(b));
  } catch {
    return false;
  }
}

// An AppImage is mounted at another place every time and gone when the app
// is closed. Chats start the engine by its path, so they get a copy in the
// data folder. Under `resources/engine` the engine knows whose it is.
function keepCopy(engine, userData) {
  const copy = path.join(userData, 'resources', 'engine', path.basename(engine));
  if (isSame(engine, copy)) return copy;
  fs.mkdirSync(path.dirname(copy), { recursive: true });
  // A program that runs cannot be written over, but replaced.
  const half = `${copy}.${process.pid}.tmp`;
  fs.copyFileSync(engine, half);
  fs.chmodSync(half, 0o755);
  fs.renameSync(half, copy);
  return copy;
}

function findEngine({ packaged, platform, resourcesPath, userData, repoRoot, env }) {
  const name = platform === 'win32' ? 'cymatix-rs.exe' : 'cymatix-rs';
  if (packaged) {
    const engine = path.join(resourcesPath, 'engine', name);
    return env.APPIMAGE ? keepCopy(engine, userData) : engine;
  }
  if (env.CYMATIX_PROGRAM) return env.CYMATIX_PROGRAM;
  const built = ['release', 'debug']
    .map((profile) => path.join(repoRoot, 'rust', 'target', profile, name))
    .filter((file) => fs.existsSync(file))
    .sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs);
  if (!built.length) {
    throw new Error('There is no engine yet. Run `cargo build -p cymatix` in rust/, or set CYMATIX_PROGRAM.');
  }
  return built[0];
}

module.exports = { findEngine };
