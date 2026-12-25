//! Starting the launcher at login: a file for systemd or launchd
//! (`launcher/installer.py`). It is only written; the user switches it on.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use crate::roots::{under, Roots};

const UNIT: &str = include_str!("../../../../deploy/systemd/cymatix-launcher.service");
const AGENT: &str = include_str!("../../../../deploy/launchd/io.cymatix.launcher.plist");

const UNIT_PATH: &str = ".config/systemd/user/cymatix-launcher.service";
const AGENT_PATH: &str = "Library/LaunchAgents/io.cymatix.launcher.plist";
/// The name it had before 0.5.
const OLD_AGENT_PATH: &str = "Library/LaunchAgents/com.swiftwing21.cymatix-launcher.plist";

const ON_WINDOWS: &str = "\
Windows service installation is not automated. The desktop app can start at login; without it, \
NSSM can make a service of the launcher:

    1. Install NSSM:
         choco install nssm   (or scoop install nssm)

    2. Register the launcher (run as admin):
         nssm install CymatixLauncher \"PROGRAM\" launcher --no-browser

    3. Start it:
         nssm start CymatixLauncher";

const OFF_WINDOWS: &str = "\
Windows uninstall is not automated. Run:

    nssm stop CymatixLauncher
    nssm remove CymatixLauncher confirm";

/// The files that are there, also those of the Python version.
pub fn files(roots: &Roots) -> Vec<PathBuf> {
    let paths: &[&str] = match roots.platform {
        "win32" => &[],
        "darwin" => &[AGENT_PATH, OLD_AGENT_PATH],
        _ => &[UNIT_PATH],
    };
    let files = paths.iter().map(|path| under(&roots.home, path));
    files
        .filter(|path| path.symlink_metadata().is_ok())
        .collect()
}

/// The program such a file starts.
pub fn program_of(file: &Path, roots: &Roots) -> Option<String> {
    let text = std::fs::read(file).ok()?;
    let text = String::from_utf8_lossy(&text);
    if roots.platform == "darwin" {
        let (_, after) = text.split_once("<key>ProgramArguments</key>")?;
        let (_, after) = after.split_once("<string>")?;
        let program = after.split_once("</string>")?.0.trim();
        let program = program.replace("&lt;", "<").replace("&gt;", ">");
        return Some(program.replace("&amp;", "&"));
    }
    let line = text
        .lines()
        .find_map(|line| line.trim().strip_prefix("ExecStart="))?;
    let program = match line.strip_prefix('"') {
        Some(rest) => rest.split('"').next(),
        None => line.split_whitespace().next(),
    }?;
    let home = roots.home.to_string_lossy();
    // `%%` is a `%`, so it must not be taken for the begin of `%h`.
    let parts = program.split("%%").map(|part| part.replace("%h", &home));
    let program = parts.collect::<Vec<_>>().join("%");
    Some(program.replace("\\\\", "\\"))
}

/// Where the file goes, and what it holds.
fn file(roots: &Roots) -> (PathBuf, String) {
    let program = roots.program.to_string_lossy();
    if roots.platform == "darwin" {
        let xml = |text: &str| {
            let text = text.replace('&', "&amp;");
            text.replace('<', "&lt;").replace('>', "&gt;")
        };
        let line = "    <string>/usr/local/bin/cymatix-launcher</string>\n";
        let ours = format!(
            "    <string>{}</string>\n    <string>launcher</string>\n",
            xml(&program)
        );
        let text = AGENT.replace("\r\n", "\n").replace(line, &ours);
        let text = text.replace("/Users/USERNAME", &xml(&roots.home.to_string_lossy()));
        return (under(&roots.home, AGENT_PATH), text);
    }
    // systemd takes `%` and `\` for more than themselves.
    let program = program.replace('\\', "\\\\").replace('%', "%%");
    let program = match program.contains(' ') {
        true => format!("\"{program}\""),
        false => program,
    };
    let usual = "\nExecStart=%h/.local/share/cymatix/.venv/bin/cymatix-launcher --no-browser";
    let ours = format!("\nExecStart={program} launcher --no-browser");
    let text = UNIT.replace("\r\n", "\n").replace(usual, &ours);
    (under(&roots.home, UNIT_PATH), text)
}

pub fn install(roots: &Roots, port: u16, is_dry: bool) -> Result<String, String> {
    if roots.platform == "win32" {
        let program = roots.program.to_string_lossy();
        return Err(ON_WINDOWS.replace("PROGRAM", &program));
    }
    let (path, text) = file(roots);
    let shown = path.display();
    let is_mac = roots.platform == "darwin";
    let old = is_mac.then(|| take_old_away(roots, is_dry)).flatten();
    let old = old.map(|note| note + "\n\n").unwrap_or_default();
    if is_dry {
        return Ok(format!("{old}[dry run] Would write {shown}\n\n{text}"));
    }
    let folder = path.parent().unwrap_or(Path::new("."));
    let written = std::fs::create_dir_all(folder).and_then(|()| std::fs::write(&path, text));
    written.map_err(|e| format!("{shown} could not be written: {e}"))?;
    let next = match is_mac {
        true => format!(
            "    launchctl load {shown}\n\n\
             Verify:\n\n    launchctl list | grep cymatix-launcher\n    \
             tail -f ~/Library/Logs/cymatix-launcher.log"
        ),
        false => "    systemctl --user daemon-reload\n    \
             systemctl --user enable --now cymatix-launcher.service\n\n\
             Verify:\n\n    systemctl --user status cymatix-launcher.service\n    \
             journalctl --user -u cymatix-launcher.service -f"
            .into(),
    };
    Ok(format!(
        "{old}Wrote {shown}\n\nNext steps:\n\n{next}\n\nOpen http://127.0.0.1:{port}/ in your browser."
    ))
}

pub fn uninstall(roots: &Roots, is_dry: bool) -> Result<String, String> {
    if roots.platform == "win32" {
        return Err(OFF_WINDOWS.into());
    }
    let path = file(roots).0;
    let shown = path.display();
    if !path.exists() {
        return Err(format!("Not installed \u{2014} {shown} does not exist"));
    }
    if is_dry {
        return Ok(format!("[dry run] Would remove {shown}"));
    }
    std::fs::remove_file(&path).map_err(|e| format!("{shown} could not be removed: {e}"))?;
    Ok(match roots.platform {
        "darwin" => format!(
            "Removed {shown}\n\nIf the service was loaded, unload it:\n\n    \
             launchctl unload {shown}\n    \
             (it's already removed, so the unload may say 'No such process')"
        ),
        _ => format!(
            "Removed {shown}\n\nIf the service was running, stop and disable it:\n\n    \
             systemctl --user disable --now cymatix-launcher.service\n    \
             systemctl --user daemon-reload"
        ),
    })
}

/// Removes the file with the old name, so that there are not two launchers.
fn take_old_away(roots: &Roots, is_dry: bool) -> Option<String> {
    let path = under(&roots.home, OLD_AGENT_PATH);
    let shown = path.display();
    if !path.exists() {
        return None;
    }
    if is_dry {
        return Some(format!(
            "[dry run] Would unload + remove legacy plist {shown}"
        ));
    }
    let mut unload = Command::new("launchctl");
    unload.arg("unload").arg(&path).stdin(Stdio::null());
    // It may not be loaded, which is as good.
    if let Err(e) = unload.output() {
        log::warn!("launchctl did not run: {e}");
    }
    Some(match std::fs::remove_file(&path) {
        Ok(()) => format!("Migrated legacy LaunchAgent: unloaded + removed {shown}"),
        Err(e) => format!(
            "Found legacy plist {shown} but could not remove it ({e}); remove it by hand:\n\n    \
             rm {shown}"
        ),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_files_start_this_program() {
        let roots = |platform| Roots {
            home: "/home/me".into(),
            state: "/home/me/.cymatix".into(),
            cwd: "/".into(),
            platform,
            appdata: None,
            program: "/opt/a & b/cymatix-rs".into(),
        };
        let (_, unit) = file(&roots("linux"));
        assert!(unit.contains("\nExecStart=\"/opt/a & b/cymatix-rs\" launcher --no-browser\n"));
        let (_, agent) = file(&roots("darwin"));
        for (platform, text) in [("linux", &unit), ("darwin", &agent)] {
            let name = format!("cymatix-{platform}-{}", std::process::id());
            let path = std::env::temp_dir().join(name);
            std::fs::write(&path, text).unwrap();
            let program = program_of(&path, &roots(platform));
            std::fs::remove_file(&path).unwrap();
            assert_eq!(program.unwrap(), "/opt/a & b/cymatix-rs");
        }
        let line = "<string>/opt/a &amp; b/cymatix-rs</string>\n    <string>launcher</string>\n";
        assert!(agent.contains(line));
        assert!(agent.contains("<string>/home/me/Library/Logs/cymatix-launcher.log</string>"));
    }
}
