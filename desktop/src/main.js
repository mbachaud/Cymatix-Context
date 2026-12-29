'use strict';

// Cymatix desktop: an Electron window + tray around the launcher,
// which runs as a headless sidecar (see sidecar.js). The window shows the
// launcher's own dashboard (?embedded=1) from 127.0.0.1, authenticated by a
// per-launch token set as a cookie; native actions go through preload.js.

const {
  app, BrowserWindow, Menu, Tray, clipboard, dialog, ipcMain, nativeImage, session, shell,
} = require('electron');
const { execFile } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const { buildDiagnostics } = require('./diagnostics');
const { findEngine } = require('./engine');
const { HEALTH_LABEL, laneHealth } = require('./health');
const { buildInstallCommand, validateInstall } = require('./mcp');
const { pluginTrayItems, pluginsKey } = require('./plugins');
const { releaseKey } = require('../package.json');
const { DEFAULT_PREFS, loadPrefs, savePrefs, shouldStartHidden } = require('./prefs');
const { clearBrowserFilesAfter, removeCymatix } = require('./remove');
const { checkSignature, isKey } = require('./signature');
const { LauncherSidecar, engineCommand } = require('./sidecar');
const { Updates } = require('./updates');
const { ensureUserConfig } = require('./userconfig');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const BRAND_DIR = app.isPackaged
  ? path.join(process.resourcesPath, 'brand')
  : path.join(REPO_ROOT, 'assets', 'brand');
const ICONS = path.join(BRAND_DIR, 'generated');
const LAUNCHER_LOGS = path.join(os.homedir(), '.cymatix', 'launcher');
const TOKEN_COOKIE = 'cymatix_launcher_token';
const POLL_MS = 5000;
const UPDATE_CHECK_MS = 6 * 60 * 60 * 1000;
// For the test of the packaged app (scripts/smoke_desktop.py), which nobody
// watches: questions are answered with yes, except the one about the stores,
// and `--remove` is the menu item of that name.
const SAYS_YES = process.env.CYMATIX_DESKTOP_SAYS_YES === '1';

let win = null;
let tray = null;
let sidecar = null;
let engine = null;
let updates = null;
let health = null;
let lanes = [];
let lanesKey = '';
let pluginsPayload = null;
let pollTimer = null;
let quitting = false;
let shutdownDone = false;
let prefs = { ...DEFAULT_PREFS };

function log(...args) {
  console.log('[cymatix-desktop]', ...args);
}

function brandIcon(name) {
  return nativeImage.createFromPath(path.join(ICONS, name));
}

function trayImage(state) {
  if (process.platform === 'darwin') {
    const img = brandIcon('tray-template-32.png').resize({ width: 16, height: 16 });
    img.setTemplateImage(true);
    return img;
  }
  return brandIcon(`tray-${state}-32.png`);
}

function isLauncherUrl(url) {
  if (!sidecar || !sidecar.baseUrl) return false;
  try {
    return new URL(url).origin === new URL(sidecar.baseUrl).origin;
  } catch {
    return false;
  }
}

// ── window ────────────────────────────────────────────────────────────

function showLoading(status, error = '') {
  if (!win) return;
  const hash = new URLSearchParams({
    status,
    error,
    splash: pathToFileURL(path.join(BRAND_DIR, 'cymatix-granulated.png')).href,
  }).toString();
  win.loadFile(path.join(__dirname, 'loading.html'), { hash }).catch((err) => log('loading page', err));
}

function createWindow() {
  win = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 900,
    minHeight: 600,
    show: false,
    title: 'Cymatix',
    backgroundColor: '#090c10',
    icon: path.join(ICONS, process.platform === 'win32' ? 'icon.ico' : 'icon-512.png'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  // No File/Edit/View menu bar on Windows/Linux; macOS keeps its app menu.
  if (process.platform !== 'darwin') win.removeMenu();
  win.once('ready-to-show', () => {
    if (!shouldStartHidden(process.argv, prefs)) win.show();
  });
  win.on('minimize', (event) => {
    if (prefs.minimizeToTray) {
      event.preventDefault();
      win.hide();
    }
  });
  win.on('close', (event) => {
    if (!quitting) { // close to tray
      event.preventDefault();
      win.hide();
    }
  });
  // Origin lock: the window only ever shows the launcher or the local
  // loading page; any other http(s) link opens in the user's browser.
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url) && !isLauncherUrl(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.on('will-navigate', (event, url) => {
    if (isLauncherUrl(url) || url.startsWith('file:')) return;
    event.preventDefault();
    if (/^https?:/i.test(url)) shell.openExternal(url);
  });
  showLoading('Starting Cymatix…');
}

function showWindow() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

// ── engine ────────────────────────────────────────────────────────────

// Dashboard tab to open after the next (re)start: the port changes on a
// restart, so the tab saved in the old origin's storage is not seen.
let nextTab = '';

async function onEngineReady() {
  const base = sidecar.baseUrl;
  log('launcher ready at', base);
  await session.defaultSession.cookies.set({
    url: base, name: TOKEN_COOKIE, value: sidecar.token, httpOnly: true, sameSite: 'strict',
  });
  const hash = nextTab ? `#${nextTab}` : '';
  nextTab = '';
  if (win) await win.loadURL(`${base}/?embedded=1${hash}`);
  poll();
}

// Plugins are discovered when the launcher starts: restarting it is how the
// Plugins page applies an install, uninstall, enable or disable.
function restartEngine() {
  if (!sidecar || sidecar.restarting) return;
  nextTab = 'plugins';
  setHealth('error');
  showLoading('Restarting Cymatix to apply plugin changes…');
  sidecar.restart().catch((err) => {
    log('restart failed', err.message);
    showLoading('Cymatix could not restart.', String(err.message || err));
  });
}

function openPlugins() {
  showWindow();
  if (win && sidecar && sidecar.baseUrl) {
    win.loadURL(`${sidecar.baseUrl}/?embedded=1#plugins`).catch((err) => log('open plugins', err));
  }
}

function engineFolder() {
  return app.isPackaged ? app.getPath('userData') : REPO_ROOT;
}

async function startEngine() {
  const userData = app.getPath('userData');
  try {
    if (app.isPackaged) ensureUserConfig(userData);
    engine = findEngine({
      packaged: app.isPackaged,
      platform: process.platform,
      resourcesPath: process.resourcesPath,
      userData,
      repoRoot: REPO_ROOT,
      env: process.env,
    });
  } catch (err) {
    showLoading('Cymatix could not start.', String(err.message || err));
    return;
  }
  sidecar = new LauncherSidecar(engineCommand({
    engine, cwd: engineFolder(), serverPort: process.env.CYMATIX_DESKTOP_SERVER_PORT,
  }));
  sidecar.on('ready', () => onEngineReady().catch((err) => log('ready handling failed', err)));
  sidecar.on('restarting', ({ delay }) => {
    setHealth('error');
    showLoading(`Cymatix stopped. Restarting in ${Math.round(delay / 1000)} s…`,
      sidecar.stderrTail().split('\n').slice(-12).join('\n'));
  });
  sidecar.on('error', (err) => log('sidecar error', err.message));
  sidecar.on('log', (msg) => log(msg));
  try {
    await sidecar.start();
  } catch (err) {
    showLoading('Cymatix could not start.', String(err.message || err));
  }
}

// ── health: tray icon, badge, lanes menu ──────────────────────────────

function setHealth(state) {
  if (state === health) return;
  health = state;
  if (tray) {
    tray.setImage(trayImage(state));
    tray.setToolTip(`Cymatix: ${HEALTH_LABEL[state]}`);
  }
  if (process.platform === 'win32' && win) {
    win.setOverlayIcon(state === 'ok' ? null : brandIcon(`badge-${state}.png`), HEALTH_LABEL[state]);
  } else if (process.platform === 'darwin' && app.dock) {
    app.dock.setBadge(state === 'ok' ? '' : '!');
  } else {
    app.setBadgeCount(state === 'ok' ? 0 : 1);
  }
}

async function poll() {
  if (!pollTimer) pollTimer = setInterval(poll, POLL_MS);
  try {
    const body = await sidecar.request('GET', '/api/lanes');
    lanes = Array.isArray(body.lanes) ? body.lanes : [];
  } catch {
    lanes = [];
  }
  // Plugins are optional: a failed fetch means no plugin items and no amber.
  try {
    pluginsPayload = await sidecar.request('GET', '/api/plugins');
  } catch {
    pluginsPayload = null;
  }
  const plugins = pluginsPayload && Array.isArray(pluginsPayload.plugins) ? pluginsPayload.plugins : [];
  setHealth(laneHealth(lanes, plugins));
  const key = JSON.stringify([lanes.map((l) => [l.name, l.port, l.running]), pluginsKey(pluginsPayload)]);
  if (key !== lanesKey) {
    lanesKey = key;
    buildTrayMenu();
  }
}

function pluginAction(name, id) {
  sidecar.request('POST', `/api/plugins/${encodeURIComponent(name)}/actions/${encodeURIComponent(id)}`,
    undefined, { 'X-Cymatix-Action': '1' })
    // The panel it wants to show is on the dashboard.
    .then((body) => { if (body && body.result && body.result.show) showWindow(); })
    .catch((err) => log(`plugin ${name} action ${id} failed`, err.message))
    .finally(poll);
}

function laneAction(name, action) {
  sidecar.request('POST', `/api/control/lanes/${encodeURIComponent(name)}/${action}`)
    .catch((err) => log(`lane ${name} ${action} failed`, err.message))
    .finally(poll);
}

function updateTrayPrefs(patch) {
  prefs = savePrefs(app.getPath('userData'), patch);
  if (app.getLoginItemSettings().openAtLogin) {
    app.setLoginItemSettings({
      openAtLogin: true,
      args: prefs.startMinimized ? ['--hidden'] : [],
    });
  }
  buildTrayMenu();
  return prefs;
}

function buildTrayMenu() {
  if (!tray) return;
  const laneItems = lanes.length ? lanes.map((l) => ({
    label: `${l.name} :${l.port}  (${l.running ? 'running' : 'stopped'})`,
    submenu: [
      { label: 'Start', enabled: !l.running, click: () => laneAction(l.name, 'start') },
      { label: 'Restart', enabled: l.running, click: () => laneAction(l.name, 'restart') },
      { label: 'Stop', enabled: l.running, click: () => laneAction(l.name, 'stop') },
    ],
  })) : [{ label: 'Launcher not reachable', enabled: false }];
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: 'Open Cymatix', click: showWindow },
    { label: 'Hide to tray', click: () => { if (win) win.hide(); } },
    { type: 'separator' },
    { label: 'Lanes', submenu: laneItems },
    { label: 'Plugins…', click: openPlugins },
    ...pluginTrayItems(pluginsPayload, pluginAction),
    {
      label: 'Minimize to tray',
      type: 'checkbox',
      checked: prefs.minimizeToTray,
      click: (item) => updateTrayPrefs({ minimizeToTray: item.checked }),
    },
    {
      label: 'Start minimized to tray',
      type: 'checkbox',
      checked: prefs.startMinimized,
      click: (item) => updateTrayPrefs({ startMinimized: item.checked }),
    },
    { type: 'separator' },
    { label: 'Copy diagnostics', click: () => copyDiagnostics().catch((e) => log(e)) },
    { label: 'Open logs folder', click: () => shell.openPath(LAUNCHER_LOGS) },
    ...(updates && updates.ready ? [{
      label: `Restart to update to ${updates.ready}`,
      click: () => updates.install().catch((e) => log(e)),
    }] : []),
    { type: 'separator' },
    // Windows has its own place for that, and an uninstaller.
    ...(app.isPackaged && process.platform !== 'win32' ? [{
      label: 'Remove Cymatix from this computer…',
      click: () => remove().catch((e) => log('remove failed', e.message)),
    }] : []),
    { label: 'Quit Cymatix', click: () => { quitting = true; app.quit(); } },
  ]));
}

function createTray() {
  tray = new Tray(trayImage('error'));
  tray.setToolTip('Cymatix');
  tray.on('click', showWindow);
  buildTrayMenu();
}

// ── native actions (preload bridge) ───────────────────────────────────

async function copyDiagnostics() {
  if (!sidecar) throw new Error('the engine did not start');
  const [state, lanesBody] = await Promise.all([
    sidecar.request('GET', '/api/state').catch((err) => ({ error: err.message })),
    sidecar.request('GET', '/api/lanes').catch((err) => ({ error: err.message })),
  ]);
  clipboard.writeText(buildDiagnostics({
    versions: {
      app: app.getVersion(),
      electron: process.versions.electron,
      chrome: process.versions.chrome,
      platform: `${process.platform}-${process.arch}`,
      packaged: app.isPackaged,
    },
    updates: updates ? updates.report() : undefined,
    state,
    lanes: lanesBody.lanes || lanesBody,
    stderrTail: sidecar.stderrTail(),
    token: sidecar.token,
  }));
  return { message: 'Diagnostics copied to the clipboard.' };
}

function installMcp(req) {
  const problem = validateInstall(req);
  if (problem) return Promise.reject(new Error(problem));
  const cmd = buildInstallCommand(req, engine);
  return new Promise((resolve, reject) => {
    execFile(cmd.command, cmd.args, {
      cwd: engineFolder(),
      windowsHide: true,
      timeout: 60000,
    }, (err, stdout, stderr) => {
      if (err) return reject(new Error((stderr || err.message).trim().split('\n').slice(-3).join(' ')));
      const lines = stdout.trim().split('\n');
      return resolve({ message: lines.slice(0, 1).concat(lines.slice(-1)).join(' ') });
    });
  });
}

// ── updates and removing ──────────────────────────────────────────────

async function askToUpdate(version) {
  if (SAYS_YES) return true;
  const { response } = await dialog.showMessageBox({
    type: 'info',
    message: `Cymatix ${version} is ready`,
    detail: 'Restart to update. Your stores and settings stay. Chats keep using the version from before until you '
      + 'start their program again.',
    buttons: ['Restart to update', 'Later'],
    defaultId: 0,
    cancelId: 1,
  });
  return response === 0;
}

// The servers have to end before their program is replaced.
async function stopForGood() {
  quitting = true;
  if (pollTimer) clearInterval(pollTimer);
  if (sidecar) await sidecar.stop().catch((err) => log('shutdown failed', err.message));
  shutdownDone = true;
}

function startUpdates() {
  const from = { ask: askToUpdate, beforeInstall: stopForGood, changed: buildTrayMenu, log };
  if (!app.isPackaged) return;
  if (process.platform === 'darwin') {
    updates = new Updates({ ...from, why: 'macOS updates only apps that are signed' });
    return;
  }
  if (!isKey(releaseKey)) {
    updates = new Updates({ ...from, why: 'this build knows no key to check updates with' });
    return;
  }
  const verify = (info) => checkSignature(releaseKey, info);
  try {
    updates = new Updates({ ...from, verify, updater: require('electron-updater').autoUpdater });
  } catch (err) {
    updates = new Updates({ ...from, why: `electron-updater is not there: ${err.message}` });
  }
  updates.check();
  setInterval(() => updates.check(), UPDATE_CHECK_MS);
}

// Runs the engine and reads its JSON. It ends with 1 when something is left,
// and says what in the same JSON.
function runEngine(args) {
  return new Promise((resolve, reject) => {
    execFile(engine, args, { cwd: engineFolder(), timeout: 300000, maxBuffer: 1 << 26 }, (err, stdout, stderr) => {
      try {
        resolve(JSON.parse(stdout));
      } catch {
        reject(new Error((stderr || (err && err.message) || 'no answer').trim().split('\n').slice(-3).join(' ')));
      }
    });
  });
}

async function askInWindow({ message, detail, checkbox, button }) {
  if (SAYS_YES) return { yes: true, checked: false };
  const { response, checkboxChecked } = await dialog.showMessageBox({
    type: 'warning', message, detail, checkboxLabel: checkbox, buttons: [button, 'Cancel'], defaultId: 1, cancelId: 1,
  });
  return { yes: response === 0, checked: checkboxChecked };
}

async function remove() {
  let report;
  try {
    report = await removeCymatix({
      run: runEngine,
      ask: askInWindow,
      before: stopForGood,
      after: async () => {
        app.setLoginItemSettings({ openAtLogin: false });
        const userData = app.getPath('userData');
        clearBrowserFilesAfter(process.pid, userData);
        // The copy for chats, which nothing starts any more.
        if (process.env.APPIMAGE) fs.rmSync(path.join(userData, 'resources'), { recursive: true, force: true });
      },
    });
  } catch (err) {
    report = { failed: [err.message] };
  }
  if (!report) return;
  const last = process.platform === 'darwin'
    ? 'Move Cymatix from Applications to the Trash to finish.'
    : `Delete ${process.env.APPIMAGE || 'the app'} to finish.`;
  if (SAYS_YES) report.failed.forEach((line) => log(`could not be removed: ${line}`));
  else await dialog.showMessageBox(report.failed.length
    ? { type: 'error', message: 'Some parts could not be removed', detail: report.failed.join('\n') }
    : { type: 'info', message: 'Cymatix is removed', detail: last });
  if (shutdownDone) app.quit();
}

function registerIpc() {
  const guard = (handler) => async (event, ...args) => {
    // Only the launcher page in our own window may call native actions.
    if (!event.senderFrame || !isLauncherUrl(event.senderFrame.url)) {
      throw new Error('not allowed from this page');
    }
    return handler(...args);
  };
  ipcMain.handle('cymatix:install-mcp', guard((req) => installMcp(req)));
  ipcMain.handle('cymatix:copy-diagnostics', guard(() => copyDiagnostics()));
  ipcMain.handle('cymatix:open-logs', guard(async () => {
    const err = await shell.openPath(LAUNCHER_LOGS);
    if (err) throw new Error(err);
    return { message: `Opened ${LAUNCHER_LOGS}` };
  }));
  // Native folder picker for per-store auto-sync. Returns the chosen path,
  // or null when the dialog is cancelled; the launcher validates it again.
  ipcMain.handle('cymatix:pick-folder', guard(async () => {
    const res = await dialog.showOpenDialog(win, {
      title: 'Choose a folder to keep in sync',
      properties: ['openDirectory'],
    });
    return res.canceled || !res.filePaths.length ? null : res.filePaths[0];
  }));
  ipcMain.handle('cymatix:get-login', guard(() => app.getLoginItemSettings().openAtLogin));
  ipcMain.handle('cymatix:set-login', guard((enabled) => {
    const on = Boolean(enabled);
    app.setLoginItemSettings({
      openAtLogin: on,
      args: on && prefs.startMinimized ? ['--hidden'] : [],
    });
    return { message: on ? 'Cymatix will start at login.' : 'Start at login turned off.' };
  }));
  // Reply first, then restart: the page that asked is about to be replaced.
  ipcMain.handle('cymatix:restart-engine', guard(() => {
    setImmediate(restartEngine);
    return { message: 'Restarting Cymatix…' };
  }));
  ipcMain.handle('cymatix:get-tray-prefs', guard(() => ({ ...prefs })));
  ipcMain.handle('cymatix:set-tray-prefs', guard((patch) => {
    const next = updateTrayPrefs(patch);
    return {
      prefs: next,
      message: 'Tray preferences saved.',
    };
  }));
}

// ── lifecycle ─────────────────────────────────────────────────────────

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', showWindow);

  app.whenReady().then(() => {
    prefs = loadPrefs(app.getPath('userData'));
    if (process.platform === 'win32') app.setAppUserModelId('com.cymatixcontext.desktop');
    // The dashboard needs no camera, mic, notifications or geolocation.
    session.defaultSession.setPermissionRequestHandler((_wc, _perm, callback) => callback(false));
    registerIpc();
    createWindow();
    createTray();
    setHealth('error');
    startEngine().then(() => {
      if (SAYS_YES && process.argv.includes('--remove')) return remove();
      return startUpdates();
    }).catch((err) => log(err.message));
  });

  app.on('activate', showWindow);
  // Closing the window hides it; the tray keeps the app (and lanes) alive.
  app.on('window-all-closed', () => {});

  app.on('before-quit', (event) => {
    if (shutdownDone) return;
    event.preventDefault();
    stopForGood().finally(() => app.quit());
  });
}
