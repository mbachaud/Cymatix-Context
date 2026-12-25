//! What an uninstall needs of this computer besides files. Tests bring their
//! own, so they never end a real process or open the real keyring.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;
use sysinfo::{Pid, ProcessRefreshKind, ProcessesToUpdate, Signal, System, UpdateKind};

use super::owner::{is_absolute, is_python, stem};
use super::processes::{Owner, Process, Raw};
use crate::commands::{client, Env};
use crate::launcher::account::{Keyring, Safe};
use crate::launcher::processes::{command_line, detached};

/// A process has this long to end by itself.
const GRACE: Duration = Duration::from_secs(3);
const PATIENCE: Duration = Duration::from_secs(10);
/// How the framework builds of macOS start Python, whatever was called.
const FRAMEWORK: &str = "/Python.app/Contents/MacOS/";

pub trait Machine: Sync {
    fn processes(&self) -> Vec<Raw>;
    /// The process that says it serves on this port: 0 when a server of ours
    /// answers without saying which it is, `None` when none answers.
    fn server_on(&self, port: u16) -> Option<u32>;
    /// Ends a process, or says why it did not.
    fn stop(&self, process: &Process) -> Result<(), String>;
    fn keyring(&self) -> &dyn Safe;
    /// Asks the account service to end the session of the token in the keyring.
    fn end_session(&self) -> bool;
    /// The shortcuts named like ours, and where each points, if that is known.
    fn shortcuts(&self) -> Vec<(PathBuf, Option<String>)>;
    /// Whether Windows has a service of our name. `None`: it did not say.
    fn has_service(&self) -> Option<bool>;
    /// Runs a program of the system. It is as good if there is none.
    fn run(&self, line: &[&str]) -> Result<(), String>;
    /// A program on the `PATH`.
    fn command(&self, name: &str) -> Option<PathBuf>;
    /// Whether the settings of the user name this folder in their `PATH`.
    fn is_on_path(&self, folder: &Path) -> Result<bool, String>;
    fn take_off_path(&self, folder: &Path) -> Result<(), String>;
}

/// This computer.
pub struct Computer {
    keyring: Keyring,
    path: Option<String>,
}

impl Computer {
    pub fn new(env: Env<'_>) -> Self {
        Self {
            keyring: Keyring {
                service: "cymatix".into(),
                is_off: env("CYMATIX_NO_KEYRING").as_deref() == Some("1"),
            },
            path: env("PATH"),
        }
    }
}

/// By its full path: a program of that name could lie in this folder.
#[cfg(windows)]
fn of_system(program: &str) -> PathBuf {
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    Path::new(&root).join("System32").join(program)
}

/// The output of a program, and its exit code. It is ended if it takes too long.
fn output_of(command: &mut Command, patience: Duration) -> std::io::Result<(Option<i32>, String)> {
    command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let child = detached(command).spawn()?;
    let pid = child.id();
    let (send, receive) = std::sync::mpsc::channel();
    std::thread::spawn(move || send.send(child.wait_with_output()));
    let done = match receive.recv_timeout(patience) {
        Ok(done) => done?,
        Err(_) => {
            crate::launcher::processes::end(pid);
            return Err(std::io::Error::other("it took too long"));
        }
    };
    let text = |bytes: &[u8]| String::from_utf8_lossy(bytes).trim().to_string();
    let (out, err) = (text(&done.stdout), text(&done.stderr));
    let is_fine = done.status.success();
    let said = if is_fine || err.is_empty() { out } else { err };
    Ok((done.status.code(), said))
}

fn on_path(name: &str, path: &str) -> Option<PathBuf> {
    let file = format!("{name}{}", std::env::consts::EXE_SUFFIX);
    let folders = std::env::split_paths(path).filter(|folder| folder.is_absolute());
    let mut files = folders.map(|folder| folder.join(&file));
    files.find(|file| file.is_file())
}

/// The program as it was started. On Linux the file that runs is that of the
/// system, also for the Python of an environment.
fn started(process: &sysinfo::Process, line: &[String]) -> String {
    let program = line.first().cloned().unwrap_or_default();
    let environ = |name: &str| {
        let begin = format!("{name}=");
        let lines = process.environ().iter().map(|line| line.to_string_lossy());
        let mut lines = lines.filter_map(|line| line.strip_prefix(&begin).map(String::from));
        lines.next()
    };
    if program.contains(FRAMEWORK) {
        return environ("__PYVENV_LAUNCHER__").unwrap_or_default();
    }
    if is_absolute(&program) {
        return program;
    }
    let name = stem(&program);
    let is_name = !program.is_empty() && !program.contains(['/', '\\']);
    let found = is_name.then(|| on_path(&name, &environ("PATH")?)).flatten();
    let found = found.or_else(|| process.exe().map(PathBuf::from));
    found.map_or(program, |path| path.to_string_lossy().into_owned())
}

impl Machine for Computer {
    fn processes(&self) -> Vec<Raw> {
        let mut system = System::new();
        let what = ProcessRefreshKind::nothing()
            .with_exe(UpdateKind::Always)
            .with_cmd(UpdateKind::Always)
            .with_environ(UpdateKind::Always)
            .with_user(UpdateKind::Always);
        system.refresh_processes_specifics(ProcessesToUpdate::All, true, what);
        let own = system.process(Pid::from_u32(std::process::id()));
        let own = own.and_then(|own| own.user_id());
        let all = system.processes().iter();
        let all = all.filter(|(_, one)| {
            one.thread_kind().is_none() && one.status() != sysinfo::ProcessStatus::Zombie
        });
        all.map(|(pid, one)| {
            let words = one.cmd().iter();
            let line: Vec<String> = words.map(|w| w.to_string_lossy().into_owned()).collect();
            Raw {
                pid: pid.as_u32(),
                parent: one.parent().map(Pid::as_u32),
                exe: one.exe().map(PathBuf::from),
                started: started(one, &line),
                is_foreign: one.user_id().is_some_and(|user| Some(user) != own),
                line,
            }
        })
        .collect()
    }

    fn server_on(&self, port: u16) -> Option<u32> {
        let http = client(Duration::from_secs(2)).ok()?;
        let answer = http.get(format!("http://127.0.0.1:{port}/health")).send();
        let body: Value = serde_json::from_slice(&answer.ok()?.bytes().ok()?).ok()?;
        body.get("status")?;
        let pid = body["pid"].as_u64().and_then(|pid| u32::try_from(pid).ok());
        Some(pid.unwrap_or(0))
    }

    fn stop(&self, process: &Process) -> Result<(), String> {
        let pid = process.pid;
        match process.port {
            Some(port) if pid == 0 => {
                return Err(format!("could not tell which process serves port {port}"))
            }
            _ if pid == 0 || process.line.is_empty() => {
                return Err(format!(
                    "could not check what pid {pid} is, so it was left alone"
                ))
            }
            _ if process.owner == Owner::Parent => {
                return Err(format!(
                    "pid {pid} started this command, so it was left alone"
                ))
            }
            _ => {}
        }
        // The number can belong to another process by now.
        match command_line(pid) {
            Some(line) if line.is_empty() => {
                return Err(format!(
                    "pid {pid} can no longer be read, so it was left alone"
                ))
            }
            Some(line) if line == process.line => kill(pid),
            _ => return Ok(()),
        }
        let until = Instant::now() + PATIENCE;
        while command_line(pid).is_some_and(|line| line.is_empty() || line == process.line) {
            if Instant::now() > until {
                return Err(format!("pid {pid} is still running"));
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Ok(())
    }

    fn keyring(&self) -> &dyn Safe {
        &self.keyring
    }

    fn end_session(&self) -> bool {
        crate::launcher::account::end_session(&self.keyring).unwrap_or_else(|e| {
            log::info!("the session was not ended: {e}");
            false
        })
    }

    #[cfg(not(windows))]
    fn shortcuts(&self) -> Vec<(PathBuf, Option<String>)> {
        Vec::new()
    }

    /// The desktop is often somewhere else than in the home folder, so Windows
    /// is asked.
    #[cfg(windows)]
    fn shortcuts(&self) -> Vec<(PathBuf, Option<String>)> {
        const SCRIPT: &str = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; \
            $shell = New-Object -ComObject WScript.Shell; \
            foreach ($name in 'DesktopDirectory', 'Programs') { \
              $folder = [Environment]::GetFolderPath($name); if (-not $folder) { continue }; \
              $link = Join-Path $folder 'Cymatix.lnk'; \
              if (Test-Path -LiteralPath $link) { \
                \"$link`t$($shell.CreateShortcut($link).TargetPath)\" } }";
        let mut command = Command::new(of_system("WindowsPowerShell\\v1.0\\powershell.exe"));
        command.args(["-NoProfile", "-NonInteractive", "-Command", SCRIPT]);
        let said = match output_of(&mut command, Duration::from_secs(30)) {
            Ok((Some(0), said)) => said,
            failed => {
                log::warn!("the shortcuts could not be looked at: {failed:?}");
                return Vec::new();
            }
        };
        let rows = said.lines().filter_map(|line| line.split_once('\t'));
        rows.map(|(link, target)| {
            let target = Some(target.trim().to_string()).filter(|target| !target.is_empty());
            (link.into(), target)
        })
        .collect()
    }

    #[cfg(not(windows))]
    fn has_service(&self) -> Option<bool> {
        Some(false)
    }

    #[cfg(windows)]
    fn has_service(&self) -> Option<bool> {
        let mut command = Command::new(of_system("sc.exe"));
        command.args(["query", super::footprint::WINDOWS_SERVICE]);
        match output_of(&mut command, Duration::from_secs(15)) {
            Ok((Some(0), _)) => Some(true),
            // There is no such service.
            Ok((Some(1060), _)) => Some(false),
            _ => None,
        }
    }

    fn run(&self, line: &[&str]) -> Result<(), String> {
        let mut command = Command::new(line[0]);
        command.args(&line[1..]);
        match output_of(&mut command, Duration::from_secs(60)) {
            Ok((Some(0), _)) => Ok(()),
            Ok((code, said)) if said.is_empty() => {
                Err(code.map_or("it was ended".into(), |code| format!("exit code {code}")))
            }
            Ok((_, said)) => Err(said),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(e.to_string()),
        }
    }

    fn command(&self, name: &str) -> Option<PathBuf> {
        on_path(name, self.path.as_deref()?)
    }

    #[cfg(not(windows))]
    fn is_on_path(&self, _folder: &Path) -> Result<bool, String> {
        Ok(false)
    }

    #[cfg(not(windows))]
    fn take_off_path(&self, _folder: &Path) -> Result<(), String> {
        Ok(())
    }

    #[cfg(windows)]
    fn is_on_path(&self, folder: &Path) -> Result<bool, String> {
        let (_, value) = path_setting()?;
        let text = value.map(|value| text_of(&value)).unwrap_or_default();
        Ok(without(&text, folder).is_some())
    }

    #[cfg(windows)]
    fn take_off_path(&self, folder: &Path) -> Result<(), String> {
        let (key, value) = path_setting()?;
        let Some(value) = value else { return Ok(()) };
        let Some(text) = without(&text_of(&value), folder) else {
            return Ok(());
        };
        // Of the same type: in the usual one, what is in `%` signs is replaced.
        let bytes: Vec<u8> = text
            .encode_utf16()
            .chain([0])
            .flat_map(u16::to_le_bytes)
            .collect();
        let value = winreg::RegValue {
            bytes: bytes.into(),
            vtype: value.vtype,
        };
        key.set_raw_value("Path", &value).map_err(|e| e.to_string())
    }
}

#[cfg(windows)]
type Setting = (winreg::RegKey, Option<winreg::RegValue<'static>>);

#[cfg(windows)]
fn path_setting() -> Result<Setting, String> {
    use winreg::enums::{HKEY_CURRENT_USER, KEY_READ, KEY_WRITE, REG_EXPAND_SZ, REG_SZ};
    let user = winreg::RegKey::predef(HKEY_CURRENT_USER);
    let key = user.open_subkey_with_flags("Environment", KEY_READ | KEY_WRITE);
    let key = key.map_err(|e| e.to_string())?;
    match key.get_raw_value("Path") {
        Ok(value) if [REG_SZ, REG_EXPAND_SZ].contains(&value.vtype) => Ok((key, Some(value))),
        Ok(_) => Err("PATH is no text".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok((key, None)),
        Err(e) => Err(e.to_string()),
    }
}

/// As it is written, with what is in `%` signs.
#[cfg(windows)]
fn text_of(value: &winreg::RegValue<'_>) -> String {
    let (units, _) = value.bytes.as_chunks::<2>();
    let units: Vec<u16> = units.iter().map(|two| u16::from_le_bytes(*two)).collect();
    let text = String::from_utf16_lossy(&units);
    text.trim_end_matches('\0').into()
}

/// A `PATH` of Windows without this folder, `None` if it is not in it.
#[cfg(any(windows, test))]
fn without(path: &str, folder: &Path) -> Option<String> {
    let plain = |part: &str| {
        // The install script writes the whole path; somebody may have put
        // a variable for the first part of it.
        let mut out = String::new();
        let mut rest = part;
        while let Some((before, after)) = rest.split_once('%') {
            out.push_str(before);
            match after.split_once('%') {
                Some((name, after)) if std::env::var(name).is_ok() => {
                    out.push_str(&std::env::var(name).unwrap_or_default());
                    rest = after;
                }
                _ => {
                    out.push('%');
                    rest = after;
                }
            }
        }
        out.push_str(rest);
        out.trim_end_matches('\\').to_lowercase()
    };
    let folder = plain(&folder.to_string_lossy());
    let parts: Vec<&str> = path.split(';').collect();
    let kept: Vec<&str> = parts
        .iter()
        .copied()
        .filter(|part| plain(part) != folder)
        .collect();
    (kept.len() < parts.len()).then(|| kept.join(";"))
}

/// Ends a process and those that belong to it: Python, our programs, and the
/// proxy of the Python version. Never all it started: the launcher opens the
/// browser, which can end up below it.
fn kill(pid: u32) {
    let mut system = System::new();
    let all = |system: &mut System| {
        let what = ProcessRefreshKind::nothing().with_exe(UpdateKind::Always);
        system.refresh_processes_specifics(ProcessesToUpdate::All, true, what);
    };
    all(&mut system);
    let belongs = |one: &sysinfo::Process| {
        let name = stem(&one.name().to_string_lossy());
        let ours = ["cymatix", "headroom", "uvicorn"];
        is_python(&name) || ours.iter().any(|begin| name.starts_with(begin))
    };
    let mut ends = vec![Pid::from_u32(pid)];
    let mut at = 0;
    while at < ends.len() {
        let below = system.processes().iter().filter(|(pid, one)| {
            one.thread_kind().is_none()
                && one.parent() == Some(ends[at])
                && belongs(one)
                && !ends.contains(pid)
        });
        let below: Vec<Pid> = below.map(|(pid, _)| *pid).collect();
        ends.extend(below);
        at += 1;
    }
    // With the time each began, so that no other of the same number is ended.
    let since = |system: &System, pid: Pid| system.process(pid).map(sysinfo::Process::start_time);
    let ends: Vec<(Pid, Option<u64>)> = ends
        .into_iter()
        .map(|pid| (pid, since(&system, pid)))
        .collect();
    let send = |system: &System, signal: Signal| {
        let mut is_any = false;
        for (pid, began) in &ends {
            let Some(one) = system
                .process(*pid)
                .filter(|_| since(system, *pid) == *began)
            else {
                continue;
            };
            is_any |= one.status() != sysinfo::ProcessStatus::Zombie;
            // Windows has only the one way.
            if one.kill_with(signal).is_none() {
                one.kill();
            }
        }
        is_any
    };
    send(&system, Signal::Term);
    let until = Instant::now() + GRACE;
    while Instant::now() < until {
        std::thread::sleep(Duration::from_millis(50));
        if ends
            .iter()
            .all(|(pid, _)| command_line(pid.as_u32()).is_none())
        {
            return;
        }
    }
    all(&mut system);
    send(&system, Signal::Kill);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_folder_is_taken_off_the_path() {
        let folder = Path::new(r"C:\Users\me\Programs\Cymatix");
        let path = r"%SystemRoot%\x;C:\Users\ME\Programs\Cymatix\;C:\other;";
        let left = without(path, folder).unwrap();
        assert_eq!(left, r"%SystemRoot%\x;C:\other;");
        assert_eq!(without(&left, folder), None);
        assert_eq!(without("", folder), None);
        assert_eq!(without(r"100%;C:\Users\me\Programs", folder), None);
    }

    /// Only a look: that the list is read as this system gives it.
    #[test]
    fn this_test_is_in_the_list() {
        let computer = Computer::new(&|_| None);
        let own = std::process::id();
        let all = computer.processes();
        let this = all.iter().find(|one| one.pid == own).unwrap();
        assert!(!this.line.is_empty() && this.exe.is_some());
        assert!(is_absolute(&this.started), "{}", this.started);
        assert!(!this.is_foreign);
    }

    #[test]
    fn a_process_and_what_belongs_to_it_are_ended() {
        let computer = Computer::new(&|_| None);
        let mut command = match cfg!(windows) {
            true => {
                let mut ping = Command::new("ping");
                ping.args(["-n", "60", "127.0.0.1"]);
                ping
            }
            false => {
                let mut sleep = Command::new("sleep");
                sleep.arg("60");
                sleep
            }
        };
        let mut child = detached(&mut command)
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let pid = child.id();
        // As a shell would: else it stays in the list after its end.
        let waits = std::thread::spawn(move || child.wait());
        let until = Instant::now() + Duration::from_secs(10);
        let line = loop {
            match command_line(pid).filter(|line| !line.is_empty()) {
                Some(line) if line[0].contains("ping") || line[0].contains("sleep") => break line,
                _ => assert!(Instant::now() < until),
            }
        };
        let mut process = Process {
            pid,
            kind: super::super::processes::Kind::Server,
            owner: Owner::Parent,
            port: None,
            line: line.clone(),
        };
        assert!(computer
            .stop(&process)
            .unwrap_err()
            .contains("started this"));
        process.owner = Owner::This;
        // Another process has this number now.
        process.line = vec!["another".into()];
        assert_eq!(computer.stop(&process), Ok(()));
        assert!(command_line(pid).is_some());
        process.line = Vec::new();
        assert!(computer.stop(&process).is_err());
        process.line = line;
        assert_eq!(computer.stop(&process), Ok(()));
        assert!(waits.join().unwrap().is_ok());
        process.pid = 0;
        process.port = Some(1);
        assert!(computer.stop(&process).unwrap_err().contains("port 1"));
    }
}
