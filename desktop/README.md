# Cymatix desktop

> **Experimental, not released yet.** `scripts/smoke_desktop.py` tests installing,
> updating and removing. Signing is wired but not set up.

An Electron window and tray around the Cymatix launcher. The app runs
`cymatix-rs launcher` as a child process (the *sidecar*) and shows the
launcher's own dashboard. Nothing in it needs Python.

```
Electron main ──spawn──▶ cymatix-rs launcher --headless --port 0
     │                     │  prints CYMATIX_LAUNCHER_READY {"port": …}
     │                     └─ supervises the lanes (stable 11437, bench, staging…)
     ├─ BrowserWindow ──▶ http://127.0.0.1:<port>/?embedded=1   (token cookie)
     ├─ Tray + badge  ◀── GET /api/lanes every 5 s
     └─ preload bridge (window.cymatix): MCP setup, diagnostics, logs, login item
```

## How it fits together

- **Sidecar** (`src/sidecar.js`): starts the launcher on a free port with a
  per-launch token passed by environment variable. It waits for the READY
  line and restarts the launcher with backoff if it dies. On quit it calls
  `POST /api/shutdown`, which stops the lanes this launcher started and
  leaves adopted ones running.
- **Window**: the launcher dashboard in embedded mode, which adds a
  collapsible rail of native actions. Settings are `contextIsolation`,
  `sandbox` and no `nodeIntegration`. Navigation is locked to the launcher's
  origin, and other links open in your browser.
- **Trust boundary.** The page talks to the launcher over loopback HTTP,
  authenticated by the per-launch token held in an httpOnly cookie. This
  deliberately departs from "renderer only through ipcMain" so the whole
  existing dashboard can be reused. Only native actions go through IPC,
  and each IPC handler checks that the call comes from the launcher's
  origin.
- **Tray and badge** (`src/health.js`):
  - green when everything that should run is running;
  - amber when an autostart lane is stopped;
  - red when the launcher or the primary lane is down.

  A loaded plugin that reports a warn or error status also makes a green
  state amber, never red.

  Plugin menu items come from `GET /api/plugins` (polled with the lanes)
  and appear in the tray menu after `Lanes`. A disabled item is greyed and
  does nothing; an enabled one calls
  `POST /api/plugins/{name}/actions/{id}` with the `X-Cymatix-Action: 1`
  header. If the plugins request fails, the tray shows none and health is
  unchanged.

  The state is shown as the tray icon, the Windows taskbar overlay, the
  macOS dock badge, or the Linux badge count.
- **Connect a chat**: runs `cymatix-rs mcp install --host … --lane …`. The
  entry starts the engine of the app (`cymatix-rs mcp serve`).
- **Data**: packaged builds keep `cymatix.toml` and every store in the app's
  user-data folder, never inside the app bundle, so updates cannot wipe them.
  An AppImage also keeps a copy of its engine there: the image itself is only
  mounted while the app runs, and chats start the engine by its path.
- **Updates**: downloaded in the background from the release `desktop-latest`,
  and installed when you say so, at once or later from the tray. "Copy
  diagnostics" says how the last check went. Only an update with our Ed25519
  signature is used; a build without the key for it looks for none. macOS updates only signed apps, so
  there is no update there yet (#477).
- **Removing**: the Windows uninstaller disconnects chats, removes what Cymatix
  noted for itself and asks whether to delete your stores; silent, it keeps
  them. On macOS and Linux the tray has "Remove Cymatix from this computer…",
  which shows what goes and what stays before it does anything.

## Release

A tag `desktop-vX.Y.Z` builds the app, signs the lists of updates and makes a
draft release. Publishing the draft gives the version to everyone: only then do
its files go to `desktop-latest`. Before the first one the repository needs, as
for `cymatix-rs update`:

- the environment `release`, which asks a person first and lets only release
  tags in, with the secret `CYMATIX_RELEASE_SIGNING_KEY`;
- the variable `CYMATIX_RELEASE_PUBLIC_KEY`, which is built into the app.

Without them the tag ends in an error and makes no release.

## Develop

You need **Node.js 22.12 or newer** (the minimum of Electron 44, see `engines`
in `package.json`) and **Rust**.

```bash
cargo build -p cymatix --manifest-path ../rust/Cargo.toml
npm install
npm test
npm start
```

`npm start` runs the newest `cymatix-rs` in `rust/target/`, in the checkout;
`CYMATIX_PROGRAM` names another one.

`npm install` does not download the Electron binary. Since Electron 44 the
`electron` package has no install script: the binary (about 100 MB) is
fetched the first time `electron` runs, so the first `npm start` takes
longer. A script that starts `node_modules/electron/dist/electron.exe`
directly skips that step. Fetch the binary first with
`npx install-electron --no`.

## Package

```bash
npm run build:engine
npm run dist
```

`python scripts/smoke_desktop.py --only-start desktop/dist/win-unpacked` starts an
unpacked app with folders and ports of its own. Without the option it installs,
updates and removes the app for real, so that is for throwaway machines.

CI (`.github/workflows/desktop.yml`) builds win-x64, mac-arm64, mac-x64,
linux-x64 and linux-arm64 on a `desktop-v*` tag, tries them out, and publishes
them. Signing (Azure Trusted Signing, Apple Developer ID + notarization) runs
only when its secrets are configured.

Icons come from `assets/brand/` (see its README). They are rendered by
`scripts/build_brand_icons.py` and never edited by hand.
