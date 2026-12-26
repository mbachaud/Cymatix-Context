# Deploy templates for `cymatix launcher`

`cymatix launcher install-service` sets the launcher up to start when you log
in, on Windows, macOS and Linux, and `cymatix launcher uninstall-service` undoes
it. Add `--dry-run` to see first what it would do. The templates here are for
those who would rather write the service themselves.

| Platform | File | Notes |
|---|---|---|
| Linux | [`systemd/cymatix-launcher.service`](systemd/cymatix-launcher.service) | User-level systemd unit. Edit `ExecStart` and copy to `~/.config/systemd/user/`. |
| macOS | [`launchd/io.cymatix.launcher.plist`](launchd/io.cymatix.launcher.plist) | Per-user LaunchAgent. Edit `ProgramArguments` and copy to `~/Library/LaunchAgents/`. |
| Windows | none | Use `cymatix launcher install-service`. |

## What the launcher does once it's running

- Spawns and supervises one `cymatix-context` server child process
- Serves the dashboard at `http://127.0.0.1:11438/`
- Restarts the cymatix child via the announce-then-kill protocol when
  asked
- Adopts an already-running cymatix from the state file at
  `~/.cymatix/launcher/state.json` if the launcher itself is restarted

See [`docs/LAUNCHER.md`](../docs/architecture/LAUNCHER.md) for the full architecture.
