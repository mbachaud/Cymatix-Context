# Deploy templates for `cymatix launcher`

`cymatix launcher install-service` writes these files on Linux and macOS with the
right paths in them, and says how to switch the service on;
`uninstall-service` undoes it. Add `--dry-run` to see first what it would do. Use
the templates by hand if you want something else.

| Platform | File | Notes |
|---|---|---|
| Linux | [`systemd/cymatix-launcher.service`](systemd/cymatix-launcher.service) | User-level systemd unit. Edit `ExecStart` and copy to `~/.config/systemd/user/`. |
| macOS | [`launchd/io.cymatix.launcher.plist`](launchd/io.cymatix.launcher.plist) | Per-user LaunchAgent. Edit `ProgramArguments` and copy to `~/Library/LaunchAgents/`. |
| Windows | none | The desktop app can start at login. `cymatix launcher install-service` prints how to make a service with NSSM. |

## What the launcher does once it's running

- Spawns and supervises one `cymatix-context` server child process
- Serves the dashboard at `http://127.0.0.1:11438/`
- Restarts the cymatix child via the announce-then-kill protocol when
  asked
- Adopts an already-running cymatix from the state file at
  `~/.cymatix/launcher/state.json` if the launcher itself is restarted

See [`docs/LAUNCHER.md`](../docs/architecture/LAUNCHER.md) for the full architecture.
