'use strict';

// "Remove Cymatix from this computer": macOS and Linux have no uninstaller
// that could do it. On Windows the uninstaller does (installer.nsh).

const { spawn } = require('node:child_process');
const path = require('node:path');

// What the browser in the app keeps in the data folder. The settings and the
// stores are in the same folder, so these go by name.
const BROWSER_FILES = [
  '.updaterId', 'blob_storage', 'Cache', 'Code Cache', 'Cookies', 'Cookies-journal', 'Crashpad', 'DawnCache',
  'DawnGraphiteCache', 'DawnWebGPUCache', 'declarative_performance_observer.db',
  'declarative_performance_observer.db-journal', 'DevToolsActivePort', 'Dictionaries', 'DIPS', 'DIPS-shm', 'DIPS-wal',
  'GPUCache', 'GPUPersistentCache', 'GrShaderCache', 'IndexedDB', 'Local State', 'Local Storage', 'lockfile',
  'Network', 'Network Persistent State', 'Partitions', 'Preferences', 'Service Worker', 'Session Storage',
  'Shared Dictionary', 'shared_proto_db', 'ShaderCache', 'SharedStorage', 'TransportSecurity', 'Trust Tokens',
  'Trust Tokens-journal', 'VideoDecodeStats', 'WebStorage',
];

const WAIT_AND_DELETE = 'p=$1; shift; while kill -0 "$p" 2>/dev/null; do sleep 0.2; done; rm -rf -- "$@"';

// The browser writes to them until its process has ended, so another one
// waits for that.
function clearBrowserFilesAfter(pid, userData) {
  const folders = BROWSER_FILES.map((name) => path.join(userData, name));
  const child = spawn('/bin/sh', ['-c', WAIT_AND_DELETE, 'sh', String(pid), ...folders], { detached: true, stdio: 'ignore' });
  child.unref();
  return child;
}

const HEADINGS = [['stop', 'Stop'], ['remove', 'Remove'], ['keep', 'Keep'], ['unchecked', 'Could not check']];

function describe(plan, isShown = () => true) {
  const lines = [];
  for (const [action, heading] of HEADINGS) {
    const items = plan.items.filter((item) => item.action === action && isShown(item));
    if (items.length) lines.push(heading, ...items.map((i) => `  ${i.label}${i.reason ? `  (${i.reason})` : ''}`));
  }
  return lines.join('\n');
}

// `run` starts the engine with these arguments and returns its JSON; `ask`
// shows a question and returns `{yes, checked}`. Returns the engine's report,
// or null when the user changed their mind.
async function removeCymatix({ run, ask, before, after }) {
  const plan = await run(['uninstall', '--dry-run', '--json']);
  const answer = await ask({
    message: 'Remove Cymatix from this computer?',
    detail: describe(plan),
    checkbox: 'Also delete my knowledge stores',
    button: 'Remove',
  });
  if (!answer.yes) return null;
  const more = [];
  if (answer.checked) {
    const all = await run(['uninstall', '--dry-run', '--json', '--delete-data']);
    const stayed = new Set(plan.items.filter((i) => i.action === 'keep').map((i) => i.label));
    const sure = await ask({
      message: 'Delete these for good?',
      detail: describe(all, (item) => item.action === 'remove' && stayed.has(item.label)),
      button: 'Delete',
    });
    if (!sure.yes) return null;
    more.push('--delete-data');
  }
  await before();
  const report = await run(['uninstall', '--yes', '--json', ...more]);
  if (!report.failed.length) await after();
  return report;
}

module.exports = { BROWSER_FILES, clearBrowserFilesAfter, removeCymatix };
