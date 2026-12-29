'use strict';

// Updates of the app, engine included. They are downloaded in the background
// and installed only when the user says so: quitting is not agreeing.

class Updates {
  // `updater` is electron-updater's, or absent, and then `why` says why.
  // `verify` throws when what it downloaded is not from us.
  constructor({ updater, why, verify, ask, beforeInstall, changed = () => {}, log = () => {} }) {
    if (updater && !verify) throw new Error('updates need `verify`');
    Object.assign(this, { updater, verify, ask, beforeInstall, changed, log });
    this.state = updater ? 'unknown' : 'off';
    this.error = updater ? undefined : why;
    this.checkedAt = undefined;
    this.ready = null; // the version that waits to be installed
    this.installing = false;
    this.latest = null; // what was downloaded last, checked or not
    this.asked = null; // the version that the user was asked about
    if (!updater) return;
    updater.autoDownload = true;
    updater.autoInstallOnAppQuit = false;
    updater.on('update-not-available', () => this._set('current'));
    updater.on('update-available', () => this._set('downloading'));
    updater.on('update-downloaded', (info) => this._downloaded(info));
    updater.on('error', (err) => this._failed(err));
  }

  _set(state, error) {
    this.state = state;
    this.error = error;
    this.checkedAt = new Date().toISOString();
    this.changed();
  }

  _failed(err) {
    const text = String((err && err.message) || err).split('\n')[0];
    this.log(`update failed: ${text}`);
    this._set('failed', text);
  }

  async _downloaded(info) {
    const { version } = info;
    this.latest = info;
    this.ready = null;
    try {
      await this.verify(info);
    } catch (err) {
      if (this.latest === info) this._failed(err);
      return;
    }
    if (this.latest !== info) return;
    this.ready = version;
    this._set('ready');
    if (this.asked === version) return;
    this.asked = version;
    try {
      if (await this.ask(version)) await this.install();
    } catch (err) {
      this._failed(err);
    }
  }

  async check() {
    // Another download would take the place of the one that waits.
    if (!this.updater || this.ready || this.installing) return;
    try {
      await this.updater.checkForUpdates();
    } catch (err) {
      this._failed(err);
    }
  }

  // Stops the engine, installs what was downloaded and starts the app again.
  // The file is checked once more: it may have waited for days.
  async install() {
    if (!this.ready || this.installing) return;
    this.installing = true;
    const info = this.latest;
    try {
      await this.verify(info);
      await this.beforeInstall();
      if (this.latest !== info) throw new Error('another update came in between, so none is installed');
    } catch (err) {
      this.installing = false;
      this.ready = null;
      this._failed(err);
      return;
    }
    this.updater.quitAndInstall(true, true);
  }

  // For "Copy diagnostics".
  report() {
    const report = { state: this.state };
    if (this.error) report.error = this.error;
    if (this.checkedAt) report.checked_at = this.checkedAt;
    if (this.ready) report.ready = this.ready;
    return report;
  }
}

module.exports = { Updates };
