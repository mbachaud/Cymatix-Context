'use strict';

// Persisted desktop shell preferences (tray / background startup behavior).
// Stored in Electron's userData directory as desktop-prefs.json.

const fs = require('node:fs');
const path = require('node:path');

const PREFS_FILE = 'desktop-prefs.json';

const DEFAULT_PREFS = Object.freeze({
  minimizeToTray: true,
  startMinimized: false,
});

function sanitizePrefs(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  return {
    minimizeToTray: typeof src.minimizeToTray === 'boolean'
      ? src.minimizeToTray
      : DEFAULT_PREFS.minimizeToTray,
    startMinimized: typeof src.startMinimized === 'boolean'
      ? src.startMinimized
      : DEFAULT_PREFS.startMinimized,
  };
}

function prefsPath(userData) {
  return path.join(userData, PREFS_FILE);
}

function loadPrefs(userData) {
  try {
    const text = fs.readFileSync(prefsPath(userData), 'utf8');
    return sanitizePrefs(JSON.parse(text));
  } catch {
    return { ...DEFAULT_PREFS };
  }
}

function savePrefs(userData, patch) {
  const current = loadPrefs(userData);
  const next = sanitizePrefs({ ...current, ...(patch && typeof patch === 'object' ? patch : {}) });
  fs.mkdirSync(userData, { recursive: true });
  const target = prefsPath(userData);
  const tmp = `${target}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, `${JSON.stringify(next, null, 2)}\n`, 'utf8');
  fs.renameSync(tmp, target);
  return next;
}

function shouldStartHidden(argv, prefs) {
  const args = Array.isArray(argv) ? argv : [];
  if (args.includes('--hidden') || args.includes('--minimized')) return true;
  return Boolean(prefs && prefs.startMinimized);
}

module.exports = {
  DEFAULT_PREFS,
  PREFS_FILE,
  loadPrefs,
  savePrefs,
  sanitizePrefs,
  shouldStartHidden,
};
