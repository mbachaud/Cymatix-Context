//! Doing what a [`Footprint`] says, then listing again to see that nothing was
//! left (`lifecycle/uninstall.py`).
//!
//! Every item is a step of its own: a failure is noted and the rest goes on.
//! Only what a process uses that did not end is not deleted.

use std::collections::HashSet;
use std::path::PathBuf;

use super::files::{is_link, name_of, prune, remove, unlink};
use super::footprint::{Action, Footprint, Item, Subject};
use super::machine::Machine;
use super::processes::Kind;
use crate::chats::entries;
use crate::launcher::account::KEYS;

const STOPS: [Kind; 4] = [Kind::Launcher, Kind::Server, Kind::Telemetry, Kind::Mcp];
const REMOVES: [&str; 11] = [
    "skill",
    "host-plugin",
    "shortcut",
    "plugins",
    "account",
    "telemetry",
    "state",
    "store",
    "trace",
    "vault",
    "path",
];

/// What a process that does not end may still use.
fn used_by(kind: Kind) -> &'static [&'static str] {
    match kind {
        Kind::Launcher | Kind::Server => &["plugins", "state", "store", "trace", "vault"],
        Kind::Telemetry => &["telemetry"],
        Kind::Mcp => &[],
    }
}

#[derive(Default)]
pub struct Report {
    pub done: Vec<String>,
    pub failed: Vec<String>,
    pub manual: Vec<Item>,
    pub unchecked: Vec<Item>,
}

impl Report {
    pub fn is_complete(&self) -> bool {
        self.failed.is_empty() && !self.unchecked.iter().any(|item| item.is_blocking)
    }
}

struct Run<'a> {
    machine: &'a dyn Machine,
    say: &'a mut dyn FnMut(&str),
    report: Report,
    /// Kinds of things that a process still uses.
    in_use: HashSet<&'static str>,
    /// Labels of what failed.
    failed: HashSet<String>,
}

impl Run<'_> {
    fn ok(&mut self, message: String) {
        (self.say)(&message);
        self.report.done.push(message);
    }

    fn fail(&mut self, item: &Item, message: String) {
        (self.say)(&format!("FAILED: {message}"));
        self.failed.insert(item.label.clone());
        self.report.failed.push(message);
    }

    fn service(&mut self, item: &Item) {
        let file = item.paths[0].display().to_string();
        let name = name_of(&item.paths[0]);
        let is_systemd = name.ends_with(".service");
        if is_systemd {
            let done = self
                .machine
                .run(&["systemctl", "--user", "disable", "--now", &name]);
            if let Err(why) = done {
                return self.fail(item, format!("could not disable {name}: {why}"));
            }
        } else if let Err(why) = self.machine.run(&["launchctl", "unload", &file]) {
            // So it is when it was not loaded. One that still runs is seen at
            // the end.
            log::info!("launchctl unload {file}: {why}");
        }
        self.files(item, false);
        if is_systemd {
            if let Err(why) = self.machine.run(&["systemctl", "--user", "daemon-reload"]) {
                log::warn!("systemctl daemon-reload: {why}");
            }
        }
    }

    fn stop(&mut self, items: &[Item], kinds: &[Kind]) {
        for kind in kinds {
            for item in items.iter().filter(|item| item.action == Action::Stop) {
                let Some(process) = item.process().filter(|one| one.kind == *kind) else {
                    continue;
                };
                match self.machine.stop(process) {
                    Ok(()) => self.ok(format!("stopped {}", item.label)),
                    Err(why) => {
                        self.fail(item, format!("{}: {why}", item.label));
                        self.in_use.extend(used_by(*kind));
                    }
                }
            }
        }
    }

    fn entry(&mut self, item: &Item) -> bool {
        let Subject::Entry(entry) = &item.subject else {
            return true;
        };
        match entries::remove(entry) {
            Ok((message, backup)) => {
                self.ok(message);
                if let Some(backup) = backup {
                    (self.say)(&format!(
                        "  previous file backed up to {}",
                        backup.display()
                    ));
                }
                true
            }
            Err(why) => {
                self.fail(item, why);
                false
            }
        }
    }

    fn account(&mut self, item: &Item) {
        let is_ended = self.machine.end_session();
        let keyring = self.machine.keyring();
        match KEYS.iter().try_for_each(|key| keyring.delete(key)) {
            Ok(()) => {
                self.ok(format!("removed {}", item.label));
                if !is_ended {
                    let how = "  The account service did not confirm that this computer is signed \
                               out. You can end its session in your account.";
                    (self.say)(how);
                }
            }
            Err(why) => self.fail(item, format!("could not delete the {}: {why}", item.label)),
        }
    }

    fn files(&mut self, item: &Item, keeps_record: bool) {
        let paths = item.paths.iter();
        let paths = paths.filter(|path| !(keeps_record && name_of(path) == entries::RECORD));
        // A link can have come since it was listed.
        let checked = |path: &PathBuf| {
            let mut project = item.project.iter();
            project.try_for_each(|project| entries::stays_inside(path, "workspace", project))
        };
        let problems: Vec<String> = paths
            .flat_map(|path| checked(path).map_or_else(|why| vec![why], |()| remove(path)))
            .collect();
        match problems.is_empty() {
            true => self.ok(format!("removed {}", item.label)),
            false => {
                let why = problems.join("; ");
                self.fail(item, format!("could not remove {}: {why}", item.label));
            }
        }
    }

    /// The program itself, and the link that starts it.
    fn program(&mut self, item: &Item) {
        if item.kind == "package" {
            return self.files(item, false);
        }
        match item
            .paths
            .iter()
            .filter(|p| is_link(p))
            .try_for_each(|p| unlink(p))
        {
            Ok(()) => self.ok(format!("removed {}", item.label)),
            Err(e) => self.fail(item, format!("could not remove {}: {e}", item.label)),
        }
    }
}

/// `list` looks at everything again.
pub fn execute(
    listed: &Footprint,
    list: &dyn Fn() -> Footprint,
    machine: &dyn Machine,
    say: &mut dyn FnMut(&str),
) -> Report {
    let mut run = Run {
        machine,
        say,
        report: Report::default(),
        in_use: HashSet::new(),
        failed: HashSet::new(),
    };
    let items = &listed.items;
    let to_remove = |kind: &'static str| {
        let items = items.iter();
        items.filter(move |item| item.kind == kind && item.action == Action::Remove)
    };

    // Nothing may start again what is ended, so what starts at login goes first.
    to_remove("service").for_each(|item| run.service(item));
    run.stop(items, &STOPS);
    if items
        .iter()
        .any(|item| item.kind == "process" && item.is_blocking)
    {
        run.in_use.extend(used_by(Kind::Server));
    }

    let is_mcp = |item: &Item| item.process().is_some_and(|one| one.kind == Kind::Mcp);
    let entries: Vec<&Item> = to_remove("mcp").collect();
    let failed = entries.iter().filter(|item| !run.entry(item)).count();
    if !entries.is_empty() || items.iter().any(is_mcp) {
        // While its entry was there, a chat program may have started one again.
        let mut again = list().items;
        again.retain(|item| !run.failed.contains(&item.label));
        run.stop(&again, &[Kind::Mcp]);
    }

    for kind in REMOVES {
        for item in to_remove(kind) {
            if run.in_use.contains(kind) {
                let label = &item.label;
                let why = format!("left {label} alone: a process that uses it is still running");
                run.fail(item, why);
            } else if kind == "account" {
                run.account(item);
            } else if kind == "path" {
                match machine.take_off_path(&item.paths[0]) {
                    Ok(()) => run.ok(format!("removed {}", item.label)),
                    Err(e) => run.fail(item, format!("could not remove {}: {e}", item.label)),
                }
            } else {
                // Without the record, the settings of projects are not found
                // another time.
                run.files(item, kind == "state" && failed > 0);
            }
        }
    }
    let emptied = items
        .iter()
        .filter(|item| item.action == Action::Remove && ["skill", "trace"].contains(&item.kind));
    let emptied = emptied.flat_map(|item| item.paths.iter().filter_map(|path| path.parent()));
    let emptied: Vec<PathBuf> = emptied.map(PathBuf::from).collect();
    prune(&emptied);
    prune(&listed.prune);

    let is_program = |item: &Item| ["package", "command"].contains(&item.kind);
    let after = list();
    for item in &after.items {
        let is_left = [Action::Stop, Action::Remove].contains(&item.action);
        if is_left && !is_program(item) && !run.failed.contains(&item.label) {
            run.fail(item, format!("still there: {}", item.label));
        }
    }
    let of = |action: Action| {
        let items = after.items.iter().filter(move |item| item.action == action);
        items.cloned().collect::<Vec<Item>>()
    };
    run.report.manual = of(Action::Manual);
    // What was a sign of it may just have been removed.
    let had_signs: HashSet<&str> = items
        .iter()
        .filter(|item| item.is_blocking)
        .map(|item| item.label.as_str())
        .collect();
    run.report.unchecked = of(Action::Unchecked);
    for item in &mut run.report.unchecked {
        item.is_blocking |= had_signs.contains(item.label.as_str());
    }

    // The program last, and only when it is not needed for another try.
    let own = items
        .iter()
        .filter(|item| is_program(item) && item.action == Action::Remove);
    let own: Vec<&Item> = own.collect();
    if run.report.is_complete() {
        own.iter().for_each(|item| run.program(item));
        let folders = own.iter().filter(|item| item.kind == "package");
        let folders: Vec<PathBuf> = folders
            .flat_map(|item| item.paths.iter().take(1))
            .filter_map(|path| path.parent().map(PathBuf::from))
            .collect();
        prune(&folders);
        prune(&listed.prune);
    } else if !own.is_empty() {
        (run.say)("The program stays, so that you can try again.");
    }
    run.report
}
