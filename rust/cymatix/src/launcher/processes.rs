//! Finding and ending the processes of servers.

use std::ffi::OsString;
use std::process::Command;
use std::time::{Duration, Instant};

use sysinfo::{Pid, ProcessRefreshKind, ProcessesToUpdate, System, UpdateKind};

/// How long a server has to end by itself.
const GRACE: Duration = Duration::from_secs(3);

/// The command line of a process, or `None` when it is gone.
pub fn command_line(pid: u32) -> Option<Vec<String>> {
    let pid = Pid::from_u32(pid);
    let mut system = System::new();
    let what = ProcessRefreshKind::nothing().with_cmd(UpdateKind::Always);
    system.refresh_processes_specifics(ProcessesToUpdate::Some(&[pid]), true, what);
    let process = system.process(pid)?;
    // One that ended and that nobody has asked about yet.
    let is_dead = process.status() == sysinfo::ProcessStatus::Zombie;
    (!is_dead).then(|| texts(process.cmd()))
}

fn texts(line: &[OsString]) -> Vec<String> {
    let parts = line.iter();
    parts
        .map(|part| part.to_string_lossy().into_owned())
        .collect()
}

/// The processes whose command line fits. One that was started by another
/// that fits is left out: a Python server on Windows is two processes.
pub fn find(fits: impl Fn(&[String]) -> bool) -> Vec<(u32, Vec<String>)> {
    let mut system = System::new();
    let what = ProcessRefreshKind::nothing().with_cmd(UpdateKind::Always);
    system.refresh_processes_specifics(ProcessesToUpdate::All, true, what);
    let found: Vec<_> = system
        .processes()
        .iter()
        .filter(|(_, process)| process.thread_kind().is_none())
        .map(|(pid, process)| (*pid, process.parent(), texts(process.cmd())))
        .filter(|(_, _, line)| fits(line))
        .collect();
    let is_there = |pid: Pid| found.iter().any(|(other, _, _)| *other == pid);
    let first = found
        .iter()
        .filter(|(_, parent, _)| !parent.is_some_and(is_there));
    let first = first.map(|(pid, _, line)| (pid.as_u32(), line.clone()));
    first.collect()
}

/// Starts without a window, and apart from this program: closing the one does
/// not close the other, and who reads what this one says does not wait for the
/// other to end.
pub fn detached(command: &mut Command) -> &mut Command {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        keep_our_output();
        command.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    command
}

/// On Windows a new process gets every handle that may be passed on, whatever
/// its own input and output are, and those we were started with may be. One
/// that is meant to get ours still does: `Command` makes it a copy.
#[cfg(windows)]
fn keep_our_output() {
    use windows_sys::Win32::Foundation::{SetHandleInformation, HANDLE_FLAG_INHERIT};
    use windows_sys::Win32::System::Console::{
        GetStdHandle, STD_ERROR_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE,
    };
    for one in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
        // SAFETY: both only take numbers. Where there is no such handle, the
        // second one fails and changes nothing.
        unsafe { SetHandleInformation(GetStdHandle(one), HANDLE_FLAG_INHERIT, 0) };
    }
}

/// Ends a process and those it started.
#[cfg(windows)]
pub fn end(pid: u32) {
    use std::process::Stdio;
    // By its full path: a program of that name could lie in this folder.
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let mut command = Command::new(std::path::Path::new(&root).join("System32\\taskkill.exe"));
    command
        .args(["/F", "/T", "/PID", &pid.to_string()])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    if let Err(e) = detached(&mut command).status() {
        log::warn!("process {pid} could not be ended: {e}");
    }
}

/// Asks a process and those it started to end, and ends them if they do not.
#[cfg(unix)]
pub fn end(pid: u32) {
    use rustix::process::{getpgid, kill_process, kill_process_group, Signal};
    let Some(id) = i32::try_from(pid)
        .ok()
        .and_then(rustix::process::Pid::from_raw)
    else {
        return;
    };
    // One that was started by hand may share its group with strangers.
    let leads = getpgid(Some(id)).is_ok_and(|group| group == id);
    let send = |signal| match leads {
        true => kill_process_group(id, signal),
        false => kill_process(id, signal),
    };
    if send(Signal::TERM).is_err() {
        return;
    }
    let until = Instant::now() + GRACE;
    while Instant::now() < until {
        if command_line(pid).is_none() {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let _ = send(Signal::KILL);
}

/// Waits until it is gone.
pub fn is_gone_within(pid: u32, patience: Duration) -> bool {
    let until = Instant::now() + patience.max(GRACE.min(patience));
    loop {
        if command_line(pid).is_none() {
            return true;
        }
        if Instant::now() > until {
            return false;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}
