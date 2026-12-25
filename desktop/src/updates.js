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
    this.seen = null; // the version that is being checked, or was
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
    if (this.seen === version) return;
    this.seen = version;
    this.ready = null;
    try {
      await this.verify(info);
    } catch (err) {
      this.seen = null;
      this._failed(err);
      return;
    }
    this.ready = version;
    this._set('ready');
    try {
      if (await this.ask(version)) await this.install();
    } catch (err) {
      this._failed(err);
    }
  }

  async check() {
    if (!this.updater) return;
    try {
      await this.updater.checkForUpdates();
    } catch (err) {
      this._failed(err);
    }
  }

  // Stops the engine, installs what was downloaded and starts the app again.
  async install() {
    if (!this.ready || this.installing) return;
    this.installing = true;
    await this.beforeInstall();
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
