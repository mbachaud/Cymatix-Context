//! What Cymatix has on this computer, and what should happen to each thing
//! (`lifecycle/footprint.py`).
//!
//! It only looks. `--dry-run`, the question, the uninstall and its check at
//! the end all use this one list, so they cannot disagree. In folders that are
//! shared, things are known by name: what is not recognised is kept and said.

use std::path::{Path, PathBuf};

use cymatix_core::config::Config;
use cymatix_core::files::is_network_path;
use cymatix_core::{lanes, trace};

use super::files::{
    children, files_under, is_file, is_folder, is_inside, is_link, is_same, is_store, is_there,
    joined, json, name_of, size_of,
};
use super::machine::Machine;
use super::owner::{is_absolute, stem, Owners, Whose};
use super::processes::{self, Owner, Process};
use super::update::{Kind, MARKER, OLD_MARKER};
use crate::chats::entries::{self, backups_of, digest, recorded, Entry, Starts};
use crate::chats::hosts::{self, Target};
use crate::commands::mcp::SKILL;
use crate::commands::Env;
use crate::launcher::account::KEYS;
use crate::launcher::{expanded, plugins, service, stores};
use crate::roots::{under, Roots};

pub const WINDOWS_SERVICE: &str = "CymatixLauncher";
const NOT_RECOGNISED: &str = "not recognised";
const IS_LINK: &str = "is a link";
const CHOICE: &str = "selected_genome.json";
/// Of the program, now and before its first release.
const NAMES: [&str; 2] = ["cymatix", "cymatix-rs"];
const STAGING: &str = ".cymatix-plugin-staging";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Action {
    Stop,
    Remove,
    Keep,
    /// The user has to do it.
    Manual,
    Unchecked,
}

impl Action {
    pub fn name(self) -> &'static str {
        match self {
            Self::Stop => "stop",
            Self::Remove => "remove",
            Self::Keep => "keep",
            Self::Manual => "manual",
            Self::Unchecked => "unchecked",
        }
    }
}

/// What an item is about, if that is not a file.
#[derive(Clone, Debug)]
pub enum Subject {
    Files,
    Process(Process),
    Entry(Entry),
}

#[derive(Clone, Debug)]
pub struct Item {
    /// `process`, `service`, `mcp`, `skill`, `host-plugin`, `shortcut`, `plugins`,
    /// `account`, `telemetry`, `state`, `store`, `trace`, `vault`, `bench`,
    /// `config`, `leftover`, `path`, `command` or `package`
    pub kind: &'static str,
    /// For the user.
    pub label: String,
    pub action: Action,
    pub paths: Vec<PathBuf>,
    pub size: u64,
    pub reason: String,
    pub subject: Subject,
    /// The project it is in: a link must not lead out of it.
    pub project: Option<PathBuf>,
    /// It could not be checked, and there are signs that something is there:
    /// the uninstall is not complete.
    pub is_blocking: bool,
}

impl Item {
    pub fn process(&self) -> Option<&Process> {
        match &self.subject {
            Subject::Process(process) => Some(process),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct Footprint {
    pub items: Vec<Item>,
    /// Why what several installs use is kept.
    pub other_install: Option<String>,
    /// Folders only Cymatix makes, the inner ones first.
    pub prune: Vec<PathBuf>,
}

/// Where to look, besides [`Roots`].
#[derive(Clone, Debug)]
pub struct Places {
    pub roots: Roots,
    /// Of the launcher: `~/.cymatix/launcher`.
    pub launcher: PathBuf,
    /// Where the Python launcher keeps the choice of a store.
    pub choice: PathBuf,
    /// The usual folder of plugins.
    pub plugins: PathBuf,
    /// Data of the telemetry programs of the Python version.
    pub telemetry: PathBuf,
    pub desktop_apps: Vec<PathBuf>,
    /// Where the install script puts this program.
    pub scripted: PathBuf,
}

impl Places {
    pub fn real(roots: Roots, env: Env<'_>) -> Self {
        let set = |name: &str| {
            env(name)
                .filter(|value| !value.is_empty())
                .map(PathBuf::from)
        };
        let local = set("LOCALAPPDATA").unwrap_or_else(|| roots.home.join("AppData").join("Local"));
        let shared = set("XDG_DATA_HOME");
        let shared = shared.unwrap_or_else(|| roots.home.join(".local").join("share"));
        let data = match roots.platform {
            "win32" => local.clone(),
            "darwin" => under(&roots.home, "Library/Application Support"),
            _ => shared.clone(),
        };
        let launcher = roots.state.join("launcher");
        let desktop_apps = match roots.platform {
            "win32" => {
                let own = ["Cymatix", "cymatix-desktop"].map(|n| local.join("Programs").join(n));
                let all = ["ProgramFiles", "ProgramW6432"].iter();
                let all = all.filter_map(|name| Some(set(name)?.join("Cymatix")));
                own.into_iter().chain(all).collect()
            }
            "darwin" => vec![
                "/Applications/Cymatix.app".into(),
                roots.home.join("Applications").join("Cymatix.app"),
            ],
            // An AppImage runs from wherever the user put it, but keeps a copy
            // of its engine with its data.
            _ => vec![under(&roots.home, ".config/Cymatix")],
        };
        Self {
            choice: set("CYMATIX_LAUNCHER_STATE_DIR").unwrap_or_else(|| launcher.clone()),
            launcher,
            // The one of the settings is not the usual one.
            plugins: cymatix_plugins::folder_of(&Config::default(), &|name| env(name))
                .unwrap_or_else(|| data.join("cymatix").join("plugins")),
            telemetry: data.join("cymatix-context").join("observability"),
            desktop_apps,
            scripted: match roots.platform {
                // `Programs\Cymatix` is the desktop app's, which deletes all of it.
                "win32" => local.join("Programs").join("cymatix-cli"),
                _ => shared.join("cymatix").join("bin"),
            },
            roots,
        }
    }
}

/// What to list, and for whom.
pub struct Look<'a> {
    pub places: &'a Places,
    pub config: &'a Config,
    pub env: Env<'a>,
    /// How this program was installed.
    pub kind: Kind,
    pub delete_data: bool,
    /// Projects to look into besides the folder this was started in.
    pub projects: &'a [PathBuf],
    pub machine: &'a dyn Machine,
}

pub fn collect(look: &Look<'_>) -> Footprint {
    let places = look.places;
    let mut this = Collector {
        look,
        owners: Owners {
            program: &places.roots.program,
            is_desktop: look.kind == Kind::Desktop,
            home: &places.roots.home,
        },
        items: Vec::new(),
        other: None,
        skills: recorded(&places.roots)
            .into_iter()
            .filter(|row| row.kind.as_deref() == Some("skill"))
            .map(|row| (row.path, row.digest))
            .collect(),
    };
    let processes = this.find_processes();
    let targets = this.targets();
    let (entries, problems) = entries::scan(&targets);
    this.other = this.other_install(&entries, &processes);

    this.processes(&processes);
    this.service();
    this.mcp(&targets, &entries, &problems);
    this.skills();
    this.shortcuts();
    this.plugins();
    this.account();
    this.telemetry();
    this.state();
    this.stores();
    this.vaults();
    this.config_file();
    this.leftovers();
    this.program();
    let prune = match this.other {
        Some(_) => Vec::new(),
        None => own_folders(places),
    };
    Footprint {
        items: without_nested(this.items),
        other_install: this.other,
        prune,
    }
}

fn own_folders(places: &Places) -> Vec<PathBuf> {
    let state = &places.roots.state;
    let lanes = children(&state.join("lanes"));
    let lanes = lanes.into_iter().filter(|lane| is_folder(lane));
    let mut out: Vec<PathBuf> = lanes.flat_map(|lane| [lane.join("shared"), lane]).collect();
    out.extend(["lanes", "shared", "launcher"].map(|name| state.join(name)));
    out.push(state.clone());
    let above = |path: &Path| path.parent().map(PathBuf::from);
    out.extend(above(&places.plugins));
    out.extend(above(&places.telemetry));
    // Windows has this name twice, one in the other.
    let twice = above(&places.plugins).and_then(|path| above(&path));
    out.extend(twice.filter(|path| name_of(path) == "cymatix"));
    out
}

/// A folder that holds something that is kept is kept.
fn without_nested(mut items: Vec<Item>) -> Vec<Item> {
    let kept: Vec<PathBuf> = items
        .iter()
        .filter(|item| item.action == Action::Keep)
        .flat_map(|item| item.paths.clone())
        .collect();
    for item in &mut items {
        let holds = |path: &PathBuf| kept.iter().any(|one| one != path && is_inside(one, path));
        if item.action == Action::Remove && item.kind != "mcp" && item.paths.iter().any(holds) {
            item.action = Action::Keep;
            item.reason = "holds something that is kept".into();
        }
    }
    items
}

// -- The parts -----------------------------------------------------------------

struct Collector<'a> {
    look: &'a Look<'a>,
    owners: Owners<'a>,
    items: Vec<Item>,
    /// Why there is another install.
    other: Option<String>,
    /// Skills that were written, with the hash of each.
    skills: Vec<(PathBuf, String)>,
}

impl<'a> Collector<'a> {
    fn roots(&self) -> &'a Roots {
        &self.look.places.roots
    }

    fn add(
        &mut self,
        kind: &'static str,
        label: impl Into<String>,
        action: Action,
        paths: Vec<PathBuf>,
        reason: impl Into<String>,
    ) {
        self.items.push(Item {
            kind,
            label: label.into(),
            action,
            size: paths.iter().map(|path| size_of(path)).sum(),
            paths,
            reason: reason.into(),
            subject: Subject::Files,
            project: None,
            is_blocking: false,
        });
    }

    fn keep(&mut self, kind: &'static str, label: impl Into<String>, path: &Path, why: &str) {
        self.add(kind, label, Action::Keep, vec![path.into()], why);
    }

    /// Something every install uses: only the last one takes it away.
    fn shared(&mut self, kind: &'static str, label: impl Into<String>, paths: Vec<PathBuf>) {
        match self.other {
            Some(_) => self.add(kind, label, Action::Keep, paths, "another install uses it"),
            None => self.add(kind, label, Action::Remove, paths, ""),
        }
    }

    /// Something of the user, which goes only when they say so.
    fn data(&mut self, kind: &'static str, label: impl Into<String>, paths: Vec<PathBuf>) {
        match self.look.delete_data {
            true => self.add(kind, label, Action::Remove, paths, ""),
            false => self.add(kind, label, Action::Keep, paths, "your data"),
        }
    }

    /// `~/x` for what is in the home folder.
    fn short(&self, path: &Path) -> String {
        match path.strip_prefix(&self.roots().home) {
            Ok(rest) => {
                let parts = rest
                    .components()
                    .map(|part| part.as_os_str().to_string_lossy());
                format!("~/{}", parts.collect::<Vec<_>>().join("/"))
            }
            Err(_) => path.display().to_string(),
        }
    }

    // -- Processes -------------------------------------------------------------

    fn ports(&self) -> Vec<u16> {
        let lanes = lanes::resolve(self.look.config);
        let mut ports: Vec<u16> = lanes
            .iter()
            .filter_map(|lane| u16::try_from(lane.port).ok())
            .collect();
        for path in children(&self.look.places.launcher) {
            let name = name_of(&path);
            if name == "state.json" || name.ends_with("-state.json") {
                let port = json(&path)
                    .get("cymatix_port")
                    .and_then(|port| port.as_u64());
                ports.extend(port.and_then(|port| u16::try_from(port).ok()));
            }
        }
        ports.retain(|port| *port > 0);
        ports.sort_unstable();
        ports.dedup();
        ports
    }

    fn find_processes(&self) -> Vec<Process> {
        let machine = self.look.machine;
        let ports = self.ports();
        let answers: Vec<(u16, u32)> = std::thread::scope(|scope| {
            let ports = ports.iter().copied();
            let asked: Vec<_> = ports
                .map(|port| (port, scope.spawn(move || machine.server_on(port))))
                .collect();
            let answers = asked.into_iter();
            answers
                .filter_map(|(port, asked)| Some((port, asked.join().ok()??)))
                .collect()
        });
        let all = machine.processes();
        processes::find(&all, std::process::id(), &answers, &self.owners)
    }

    fn processes(&mut self, all: &[Process]) {
        for one in all {
            let port = one.port.map(|port| format!(", port {port}"));
            let label = match one.pid {
                0 => format!("server on port {}", one.port.unwrap_or_default()),
                pid => format!("{} pid {pid}{}", one.kind.name(), port.unwrap_or_default()),
            };
            let (action, reason) = match one.owner {
                _ if one.pid == 0 => (
                    Action::Unchecked,
                    "something answers there, but which process it is could not be checked",
                ),
                Owner::Parent => (
                    Action::Unchecked,
                    "it started this command; quit it and run this from another terminal",
                ),
                Owner::Other => (Action::Keep, "belongs to another install"),
                Owner::Foreign => (Action::Keep, "another account runs it"),
                Owner::Unknown if self.other.is_some() => {
                    (Action::Keep, "may belong to the other install")
                }
                _ => (Action::Stop, ""),
            };
            self.items.push(Item {
                kind: "process",
                label,
                action,
                paths: Vec::new(),
                size: 0,
                reason: reason.into(),
                subject: Subject::Process(one.clone()),
                project: None,
                is_blocking: action == Action::Unchecked,
            });
        }
    }

    // -- Starting at login -----------------------------------------------------

    /// The program a file for login starts, when that is another install.
    fn starts_another(&self, file: &Path) -> Option<String> {
        let program = service::program_of(file, self.roots())?;
        let whose = self.owners.of(&program, Whose::Other);
        (whose == Whose::Other).then_some(program)
    }

    fn service(&mut self) {
        for file in service::files(self.roots()) {
            let label = format!("login service {}", self.short(&file));
            match self.starts_another(&file) {
                Some(_) => self.keep("service", label, &file, "starts another install"),
                None => self.add("service", label, Action::Remove, vec![file], ""),
            }
        }
        if self.roots().platform != "win32" {
            return;
        }
        let name = WINDOWS_SERVICE;
        match self.look.machine.has_service() {
            Some(true) => {
                let how = format!(
                    "Windows service, as administrator: nssm stop {name}, then nssm remove {name} confirm"
                );
                self.add("service", how, Action::Manual, Vec::new(), "");
            }
            Some(false) => {}
            None => self.add(
                "service",
                format!("Windows service {name}"),
                Action::Unchecked,
                Vec::new(),
                "Windows did not say whether it exists",
            ),
        }
    }

    // -- Chat programs ---------------------------------------------------------

    /// Every file that can hold an entry of ours.
    fn targets(&self) -> Vec<Target> {
        let roots = self.roots();
        let mut out = hosts::targets(roots);
        for project in self.look.projects {
            let there = hosts::targets(&roots.clone().moved(None, Some(project)));
            out.extend(
                there
                    .into_iter()
                    .filter(|target| target.scope == "workspace"),
            );
        }
        for row in recorded(roots).into_iter().filter(|row| row.kind.is_none()) {
            if let Some((host, _)) = hosts::all().get_key_value(&row.host) {
                out.push(Target {
                    host,
                    scope: "workspace".into(),
                    project: hosts::project_of(&row.path, &roots.home),
                    path: row.path,
                });
            }
        }
        out
    }

    fn whose_entry(&self, entry: &Entry) -> Whose {
        let program = entry.program.as_deref().unwrap_or_default();
        match entry.starts {
            Starts::Address => Whose::This,
            Starts::Other => Whose::Other,
            // The desktop app takes its entries away itself.
            Starts::Desktop if !self.owners.is_desktop => Whose::Other,
            _ if is_absolute(program) => self.owners.of(program, Whose::Other),
            _ => {
                let found = self.look.machine.command(&stem(program));
                found.map_or(Whose::Nobody, |path| {
                    self.owners.of(&path.to_string_lossy(), Whose::Nobody)
                })
            }
        }
    }

    fn is_ours(&self, entry: &Entry) -> bool {
        self.whose_entry(entry) != Whose::Other
    }

    fn mcp(&mut self, targets: &[Target], entries: &[Entry], problems: &[String]) {
        let bundles = self.host_plugins(entries);
        let is_in_bundle = |path: &Path| bundles.iter().any(|bundle| is_inside(path, bundle));
        for entry in entries.iter().filter(|entry| !is_in_bundle(&entry.path)) {
            let leads_out = entry.stays_inside().is_err();
            let is_ours = !leads_out && self.is_ours(entry);
            self.items.push(Item {
                kind: "mcp",
                label: format!("{} in {}", entry.name, self.short(&entry.path)),
                action: match is_ours {
                    true => Action::Remove,
                    false => Action::Keep,
                },
                paths: vec![entry.path.clone()],
                size: 0,
                reason: match entry.starts {
                    _ if is_ours => "",
                    _ if leads_out => IS_LINK,
                    Starts::Desktop => "belongs to the desktop app",
                    Starts::Python => "belongs to another Python environment",
                    Starts::Rust => "belongs to another install",
                    Starts::Other | Starts::Address => "does not start Cymatix",
                }
                .into(),
                subject: Subject::Entry(entry.clone()),
                project: entry.project.clone(),
                is_blocking: false,
            });
        }
        let mut seen: Vec<&Path> = Vec::new();
        for path in targets.iter().map(|target| target.path.as_path()) {
            if seen.iter().any(|other| is_same(other, path)) || is_in_bundle(path) {
                continue;
            }
            seen.push(path);
            let shown = path.display().to_string();
            if let Some(problem) = problems.iter().find(|problem| problem.contains(&shown)) {
                let label = self.short(path);
                self.add("mcp", label, Action::Unchecked, vec![path.into()], problem);
                let last = self.items.last_mut().expect("it was just added");
                last.size = 0;
                last.is_blocking = mentions_us(path);
            }
            for backup in backups_of(path) {
                let label = format!("backup {}", self.short(&backup));
                self.keep("config", label, &backup, "may hold your other settings");
            }
        }
    }

    /// Where chat programs look for a skill or a plugin, in the home folder and
    /// in the projects that were named.
    fn placed(
        &self,
        of: impl Fn(&hosts::Host) -> &indexmap::IndexMap<String, String>,
    ) -> Vec<PathBuf> {
        let mut out = Vec::new();
        for host in hosts::all().values() {
            let place = of(host);
            out.extend(
                place
                    .get("user")
                    .map(|path| under(&self.roots().home, path)),
            );
            if let Some(path) = place.get("workspace") {
                out.extend(
                    self.look
                        .projects
                        .iter()
                        .map(|project| under(project, path)),
                );
            }
        }
        out
    }

    /// The project a skill or a plugin is in, and whether a link leads it out.
    fn project_of(&self, path: &Path) -> (Option<PathBuf>, bool) {
        let project = hosts::project_of(path, &self.roots().home);
        let leads_out = project
            .as_ref()
            .is_some_and(|project| entries::stays_inside(path, "workspace", project).is_err());
        (project, leads_out)
    }

    /// Whether this file is what an install of ours wrote.
    fn is_known_skill(&self, path: &Path) -> bool {
        let Ok(text) = std::fs::read_to_string(path) else {
            return false;
        };
        let hash = digest(&text);
        hash == digest(SKILL)
            || self
                .skills
                .iter()
                .any(|(written, known)| *known == hash && is_same(written, path))
    }

    fn skills(&mut self) {
        // A project may have its own copy of the text, so one there counts only
        // when we wrote it or the project was named.
        let mut paths = self.placed(|host| &host.skill);
        paths.extend(self.skills.iter().map(|(path, _)| path.clone()));
        let mut seen: Vec<PathBuf> = Vec::new();
        for path in paths {
            if !is_there(&path) || seen.contains(&path) {
                continue;
            }
            seen.push(path.clone());
            let label = format!("skill {}", self.short(&path));
            let (project, leads_out) = self.project_of(&path);
            if is_link(&path) || path.parent().is_some_and(is_link) || leads_out {
                self.keep("skill", label, &path, IS_LINK);
            } else if self.is_known_skill(&path) {
                self.shared("skill", label, vec![path]);
                self.items.last_mut().expect("it was just added").project = project;
            } else {
                let why = "changed since it was installed, or from another version";
                self.keep("skill", label, &path, why);
            }
        }
    }

    /// Adds the plugin folders, and returns those that go as a whole.
    fn host_plugins(&mut self, entries: &[Entry]) -> Vec<PathBuf> {
        let mut folders = self.placed(|host| &host.plugin);
        let rows = recorded(self.roots()).into_iter();
        let rows = rows.filter(|row| row.kind.as_deref() == Some("plugin"));
        folders.extend(rows.map(|row| row.path));
        let (mut whole, mut seen) = (Vec::new(), Vec::new());
        for folder in folders {
            if !is_there(&folder) || seen.contains(&folder) {
                continue;
            }
            seen.push(folder.clone());
            let label = format!("chat plugin {}", self.short(&folder));
            let inside = entries.iter().filter(|e| is_inside(&e.path, &folder));
            let inside: Vec<&Entry> = inside.collect();
            let (project, leads_out) = self.project_of(&folder);
            if is_link(&folder) || leads_out {
                self.keep("host-plugin", label, &folder, IS_LINK);
            } else if inside.iter().any(|entry| !self.is_ours(entry)) {
                self.keep("host-plugin", label, &folder, "belongs to another install");
            } else if self.is_untouched(&folder, &inside) {
                self.add(
                    "host-plugin",
                    label,
                    Action::Remove,
                    vec![folder.clone()],
                    "",
                );
                self.items.last_mut().expect("it was just added").project = project;
                whole.push(folder);
            } else {
                self.keep(
                    "host-plugin",
                    label,
                    &folder,
                    "holds something we did not write",
                );
            }
        }
        whole
    }

    fn is_untouched(&self, folder: &Path, ours: &[&Entry]) -> bool {
        let skill = under(folder, "skills/cymatix-context/SKILL.md");
        let config = folder.join("mcp_config.json");
        let mut known = vec![folder.join("plugin.json"), config.clone(), skill.clone()];
        let backups: Vec<PathBuf> = known.iter().flat_map(|path| backups_of(path)).collect();
        known.extend(backups);
        let is_ours = |path: &PathBuf| known.contains(path) && !is_link(path);
        let servers = json(&config)
            .remove("mcpServers")
            .unwrap_or_else(|| serde_json::json!({}));
        let has_ours_only = servers.as_object().is_some_and(|servers| {
            let mut names = servers.keys();
            names.all(|name| ours.iter().any(|entry| entry.name == *name))
        });
        files_under(folder).iter().all(is_ours)
            && has_ours_only
            && json(&folder.join("plugin.json"))
                .get("name")
                .and_then(|n| n.as_str())
                == Some(entries::NAME)
            && (!is_there(&skill) || self.is_known_skill(&skill))
    }

    // -- Shortcuts, plugins, the account, telemetry ------------------------------

    fn shortcuts(&mut self) {
        for (link, target) in self.look.machine.shortcuts() {
            let label = format!("shortcut {}", self.short(&link));
            match target {
                None => self.keep("shortcut", label, &link, "could not read where it points"),
                Some(to) if self.owners.of(&to, Whose::Other) == Whose::Other => {
                    self.keep("shortcut", label, &link, &format!("points to {to}"));
                }
                Some(_) => self.add("shortcut", label, Action::Remove, vec![link], ""),
            }
        }
    }

    fn plugins(&mut self) {
        let usual = &self.look.places.plugins;
        let chosen = &self.look.config.plugins.dir;
        if !chosen.is_empty() {
            let folder =
                cymatix_plugins::folder_of(self.look.config, &|name| (self.look.env)(name));
            if let Some(folder) = folder.filter(|path| is_there(path) && !is_same(path, usual)) {
                let label = format!("plugins {}", self.short(&folder));
                self.keep("plugins", label, &folder, "a folder you chose");
            }
        }
        let above = usual.parent().unwrap_or(Path::new("")).to_path_buf();
        let mut paths = vec![usual.clone(), above.join(STAGING)];
        paths.retain(|path| is_there(path));
        for link in paths.iter().filter(|path| is_link(path)) {
            let label = format!("plugins {}", self.short(link));
            self.keep("plugins", label, link, IS_LINK);
        }
        paths.retain(|path| !is_link(path));
        if !paths.is_empty() {
            let count = children(usual).iter().filter(|path| path.is_dir()).count();
            let label = format!("{count} plugin{}", if count == 1 { "" } else { "s" });
            self.shared("plugins", label, paths);
        }
        for other in children(&above) {
            let is_known = is_same(&other, usual) || name_of(&other) == STAGING;
            // The install script puts this program into the same folder.
            let is_program =
                is_same(&other, &self.look.places.scripted) || is_there(&other.join(MARKER));
            if !is_known && !is_program {
                let label = format!("plugin data {}", self.short(&other));
                self.keep("plugins", label, &other, NOT_RECOGNISED);
            }
        }
    }

    fn account(&mut self) {
        const LABEL: &str = "sign-in token in the OS keyring";
        let keyring = self.look.machine.keyring();
        let found = KEYS.iter().try_fold(false, |found, key| {
            let value = keyring.get(key)?;
            Ok::<bool, String>(found | value.is_some_and(|value| !value.is_empty()))
        });
        match found {
            Ok(true) => self.shared("account", LABEL, Vec::new()),
            Ok(false) => {}
            Err(_) => {
                let why = "the OS keyring could not be opened";
                self.add("account", LABEL, Action::Unchecked, Vec::new(), why);
                let last = self.items.last_mut().expect("it was just added");
                last.is_blocking = is_there(&self.look.places.plugins);
            }
        }
    }

    fn telemetry(&mut self) {
        let folder = &self.look.places.telemetry;
        if is_there(folder) {
            let label = format!("telemetry data and logs {}", self.short(folder));
            match is_link(folder) {
                true => self.keep("telemetry", label, folder, IS_LINK),
                false => self.shared("telemetry", label, vec![folder.clone()]),
            }
        }
    }

    // -- ~/.cymatix --------------------------------------------------------------

    fn state(&mut self) {
        let places = self.look.places;
        let (state, launcher) = (&places.roots.state, &places.launcher);
        let mut known: Vec<PathBuf> = Vec::new();
        let mut unknown: Vec<PathBuf> = Vec::new();
        let mut sort_out = |folder: &Path, is_known: &dyn Fn(&Path) -> bool, skip: &[&str]| {
            for path in children(folder) {
                if skip.contains(&name_of(&path).as_str()) {
                    continue;
                }
                match is_known(&path) && !is_link(&path) {
                    true => known.push(path),
                    false => unknown.push(path),
                }
            }
        };
        let elsewhere = [
            "launcher",
            "shared",
            "lanes",
            "vault",
            "bench",
            "plugin-data",
        ];
        sort_out(
            state,
            &|path| is_file(path) && is_state_file(&name_of(path)),
            &elsewhere,
        );
        sort_out(
            launcher,
            &|path| is_file(path) && is_launcher_file(path),
            &[],
        );
        let lanes = children(&state.join("lanes"));
        let (folders, others): (Vec<_>, Vec<_>) = lanes.into_iter().partition(|p| is_folder(p));
        for lane in &folders {
            sort_out(lane, &|_| false, &["shared", "vault"]);
        }
        let shared = folders.iter().map(|lane| lane.join("shared"));
        let shared: Vec<PathBuf> = [state.join("shared")].into_iter().chain(shared).collect();
        for folder in &shared {
            let is_known = |path: &Path| {
                is_folder(path) && ["outbox", "signals"].contains(&name_of(path).as_str())
            };
            sort_out(folder, &is_known, &["inbox"]);
        }
        unknown.extend(others);

        for inbox in shared
            .iter()
            .map(|folder| folder.join("inbox"))
            .filter(|p| is_there(p))
        {
            let is_empty = files_under(&inbox).is_empty();
            if !is_link(&inbox) && (self.look.delete_data || is_empty) {
                known.push(inbox);
            } else {
                let label = format!("inbox {}", self.short(&inbox));
                self.keep(
                    "state",
                    label,
                    &inbox,
                    "holds notes that were never added to a store",
                );
            }
        }
        let own_data = plugins::data(&places.roots);
        if is_there(&own_data) {
            let label = format!("plugin data {}", self.short(&own_data));
            if is_link(&own_data) {
                self.keep("plugins", label, &own_data, IS_LINK);
            } else if files_under(&own_data).is_empty() {
                known.push(own_data);
            } else if self.other.is_some() {
                self.keep("plugins", label, &own_data, "another install uses it");
            } else {
                self.data("plugins", label, vec![own_data]);
            }
        }
        if !is_same(&places.choice, launcher) {
            // The user chose this folder, and only the choice of a store is ours.
            for path in children(&places.choice)
                .into_iter()
                .filter(|path| is_choice(path))
            {
                let label = format!("saved store selection {}", self.short(&path));
                self.shared("state", label, vec![path]);
            }
        }
        if places.roots.platform == "darwin" {
            let folder = under(&places.roots.home, "Library/Logs");
            let logs = ["cymatix-launcher.log", "cymatix-launcher.err.log"].map(|n| folder.join(n));
            let logs: Vec<PathBuf> = logs.into_iter().filter(|path| is_file(path)).collect();
            if !logs.is_empty() {
                let label = format!("login service logs {}", self.short(&folder));
                self.shared("state", label, logs);
            }
        }
        for link in [
            state.clone(),
            launcher.clone(),
            state.join("shared"),
            state.join("lanes"),
        ] {
            if is_link(&link) {
                self.keep("state", self.short(&link), &link, IS_LINK);
            }
        }
        if !known.is_empty() {
            let label = format!("{} (launcher, lanes, shared)", self.short(state));
            self.shared("state", label, known);
        }
        for path in unknown {
            let why = if is_link(&path) {
                IS_LINK
            } else {
                NOT_RECOGNISED
            };
            self.keep("state", self.short(&path), &path, why);
        }
    }

    // -- What belongs to the user --------------------------------------------------

    /// A path of the settings.
    fn named(&self, path: &str) -> PathBuf {
        let roots = self.roots();
        joined(&roots.cwd, &expanded(path, &roots.home))
    }

    fn store_paths(&self) -> Vec<PathBuf> {
        let lanes = lanes::resolve(self.look.config);
        let mut named: Vec<String> = lanes.into_iter().map(|lane| lane.genome_path).collect();
        let choice = json(&self.look.places.choice.join(CHOICE));
        named.extend(
            choice
                .get("genome_path")
                .and_then(|p| p.as_str())
                .map(String::from),
        );
        let mut out: Vec<PathBuf> = Vec::new();
        for name in named
            .iter()
            .filter(|name| !["", ":memory:"].contains(&name.as_str()))
        {
            let path = self.named(name);
            if is_there(&path) && !out.iter().any(|other| is_same(other, &path)) {
                out.push(path);
            }
        }
        out
    }

    fn stores(&mut self) {
        const COUNTS: [&str; 2] = ["prompt_tokens", "first_seen_at"];
        let mut stores: Vec<PathBuf> = Vec::new();
        for store in self.store_paths() {
            let mut label = format!("store {}", self.short(&store));
            // The path is from a file of settings, so it can name anything.
            if self.look.delete_data && !is_link(&store) && !is_store(&store) {
                self.keep("store", label, &store, "not a Cymatix store");
                continue;
            }
            stores.push(store.clone());
            if is_link(&store) || store.parent().is_some_and(is_link) {
                self.keep("store", label, &store, IS_LINK);
                continue;
            }
            if name_of(&store) == "main.genome.db" {
                let why = "routes to separate shard files; delete its folder yourself";
                self.keep("store", label, &store, why);
                continue;
            }
            let mut beside = stores::beside(&store);
            beside.retain(|path| !is_link(path));
            beside.sort();
            let metrics = store.with_file_name("metrics.json");
            // Others use this name too, so it must hold what a server writes.
            let has_counts = || {
                let fields = json(&metrics);
                COUNTS.iter().all(|name| fields.contains_key(*name))
            };
            if is_file(&metrics) && has_counts() {
                beside.push(metrics);
                label += " with its metrics.json";
            }
            beside.insert(0, store);
            self.data("store", label, beside);
        }
        // Beside each store, unless the settings name a folder.
        let env = |name: &str| (self.look.env)(name);
        let beside = Path::new("beside each store");
        let traces = trace::Settings::new(self.look.config, &beside.join("x"), &env).folder;
        let folders: Vec<PathBuf> = match traces == beside.join("traces") {
            false => vec![self.named(&traces.to_string_lossy())],
            true => stores
                .iter()
                .filter(|store| !store.parent().is_some_and(is_link))
                .map(|store| store.with_file_name("traces"))
                .collect(),
        };
        let mut seen: Vec<PathBuf> = Vec::new();
        for folder in folders {
            let mut files = children(&folder);
            files.retain(|path| is_file(path) && is_trace_file(&name_of(path)));
            if files.is_empty() || seen.contains(&folder) {
                continue;
            }
            let label = format!("packet traces {}", self.short(&folder));
            match self.look.delete_data {
                true => self.add("trace", label, Action::Remove, files, ""),
                false => self.keep("trace", label, &folder, "your data"),
            }
            seen.push(folder);
        }
    }

    fn vaults(&mut self) {
        let state = &self.roots().state;
        let lanes = children(&state.join("lanes"));
        let lanes = lanes.into_iter().filter(|lane| is_folder(lane));
        let own = [state.join("vault")].into_iter();
        let folders: Vec<PathBuf> = own.chain(lanes.map(|lane| lane.join("vault"))).collect();
        // Only the Python version has vaults, so our settings leave them out.
        let text = std::fs::read_to_string(&self.look.config.source.path).unwrap_or_default();
        let settings = crate::chats::toml::read(&text).unwrap_or_default();
        let chosen = settings
            .get("vault")
            .and_then(|vault| vault["path"].as_str());
        if let Some(chosen) = chosen.filter(|path| !path.is_empty()) {
            let chosen = self.named(chosen);
            if is_there(&chosen) && !folders.iter().any(|folder| is_same(folder, &chosen)) {
                let label = format!("vault {}", self.short(&chosen));
                self.keep("vault", label, &chosen, "a folder you chose");
            }
        }
        for folder in folders.into_iter().filter(|folder| is_there(folder)) {
            let label = format!("vault {}", self.short(&folder));
            if is_link(&folder) {
                self.keep("vault", label, &folder, IS_LINK);
            } else if self.other.is_some() {
                self.keep("vault", label, &folder, "another install uses it");
            } else {
                self.data("vault", label, vec![folder]);
            }
        }
        let bench = state.join("bench");
        if is_there(&bench) {
            let label = format!("benchmark results {}", self.short(&bench));
            self.keep("bench", label, &bench, "your data");
        }
    }

    fn config_file(&mut self) {
        let named = (self.look.env)("CYMATIX_CONFIG").filter(|path| !path.is_empty());
        let path = self
            .roots()
            .cwd
            .join(named.unwrap_or_else(|| "cymatix.toml".into()));
        if is_file(&path) {
            let label = format!("config {}", self.short(&path));
            self.keep("config", label, &path, "your settings");
        }
    }

    fn leftovers(&mut self) {
        let roots = self.roots();
        if self.look.kind != Kind::Desktop {
            let data = match roots.platform {
                "win32" => match &roots.appdata {
                    Some(appdata) => appdata.join("Cymatix"),
                    None => under(&roots.home, "AppData/Roaming/Cymatix"),
                },
                "darwin" => under(&roots.home, "Library/Application Support/Cymatix"),
                _ => under(&roots.home, ".config/Cymatix"),
            };
            if is_there(&data) {
                let label = format!("desktop app data {}", self.short(&data));
                self.keep(
                    "leftover",
                    label,
                    &data,
                    "may hold the desktop app's stores",
                );
            }
        }
        let telemetry = self.look.places.telemetry.parent();
        let telemetry = telemetry.map(|folder| folder.with_file_name("helix-context"));
        for old in [Some(roots.home.join(".helix")), telemetry]
            .into_iter()
            .flatten()
        {
            if is_there(&old) {
                let label = format!("files from before the rename {}", self.short(&old));
                let why = "delete the folder if you don't need it";
                self.add("leftover", label, Action::Manual, vec![old], why);
            }
        }
    }

    // -- This program --------------------------------------------------------------

    /// How it goes away: by itself if the install script put it there, else as
    /// it came. It comes last.
    fn program(&mut self) {
        let program = &self.roots().program;
        let folder = program.parent().unwrap_or(Path::new("")).to_path_buf();
        let shown = program.display();
        let by_hand = match self.look.kind {
            Kind::Script => return self.scripted(&folder),
            Kind::Desktop => match self.roots().platform {
                "win32" => "Uninstall Cymatix from your system's app settings".into(),
                "darwin" => "Move Cymatix from Applications to the Trash".into(),
                _ => "Delete the AppImage of Cymatix".into(),
            },
            Kind::Pipx => "pipx uninstall cymatix-context".into(),
            Kind::Uv => "uv tool uninstall cymatix-context".into(),
            Kind::Pip => {
                let pythons = ["python", "python3"];
                let mut pythons = pythons
                    .iter()
                    .map(|name| folder.join(format!("{name}{}", std::env::consts::EXE_SUFFIX)));
                let python = pythons.find(|path| path.is_file());
                let python = python.map_or("python".into(), |path| path.display().to_string());
                // PowerShell takes a quoted path for a text.
                let python = match python.contains(' ') {
                    true => format!("\"{python}\""),
                    false => python,
                };
                format!("{python} -m pip uninstall cymatix-context")
            }
            Kind::Unknown => format!("Delete the program: {shown}"),
        };
        self.add("package", by_hand, Action::Manual, Vec::new(), "");
    }

    fn scripted(&mut self, folder: &Path) {
        let program = &self.roots().program;
        let is_ours = |path: &PathBuf| {
            let name = name_of(path);
            path == program
                || name == format!("cymatix-rs{}", std::env::consts::EXE_SUFFIX)
                || [MARKER, OLD_MARKER].contains(&name.as_str())
                || is_older_program(&name)
                || (is_broken_install(&name) && is_folder(path))
        };
        let (ours, others): (Vec<_>, Vec<_>) = children(folder).into_iter().partition(is_ours);
        let label = format!("program {}", self.short(program));
        if self.roots().platform != "win32" {
            for name in NAMES {
                let link = under(&self.roots().home, ".local/bin").join(name);
                let leads_here = || link.canonicalize().is_ok_and(|to| self.owners.is_ours(&to));
                if is_link(&link) && leads_here() {
                    let label = format!("command {}", self.short(&link));
                    self.add("command", label, Action::Remove, vec![link], "");
                }
            }
            self.add("package", label, Action::Remove, ours, "");
            return;
        }
        match self.look.machine.is_on_path(folder) {
            Ok(true) => {
                let label = format!("path entry {}", folder.display());
                self.add("path", label, Action::Remove, vec![folder.into()], "");
                self.items.last_mut().expect("it was just added").size = 0;
            }
            Ok(false) => {}
            Err(why) => {
                let label = format!("path entry {}", folder.display());
                self.add("path", label, Action::Unchecked, Vec::new(), why);
            }
        }
        // Windows deletes no program that runs, and this one does.
        let is_last = |path: &PathBuf| path == program || name_of(path) == MARKER;
        let (last, older): (Vec<_>, Vec<_>) = ours.into_iter().partition(is_last);
        if !older.is_empty() {
            let label = format!("program versions from before in {}", self.short(folder));
            self.add("package", label, Action::Remove, older, "");
        }
        let quoted = |path: &Path| format!("'{}'", path.display().to_string().replace('\'', "''"));
        let command = match others.is_empty() {
            true => format!(
                "Remove-Item -Recurse -Force -LiteralPath {}",
                quoted(folder)
            ),
            false => {
                let last: Vec<String> = last.iter().map(|path| quoted(path)).collect();
                format!("Remove-Item -Force -LiteralPath {}", last.join(", "))
            }
        };
        self.add(
            "package",
            format!("in PowerShell: {command}"),
            Action::Manual,
            Vec::new(),
            "",
        );
    }

    // -- Another install -------------------------------------------------------------

    fn other_install(&self, entries: &[Entry], processes: &[Process]) -> Option<String> {
        if let Some(one) = processes.iter().find(|one| one.owner == Owner::Other) {
            let kind = one.kind.name();
            return Some(format!("{kind} pid {} runs from another install", one.pid));
        }
        for entry in entries.iter().filter(|entry| entry.starts != Starts::Other) {
            let program = entry.program.as_deref().unwrap_or_default();
            // One of the desktop app is kept also when the app is gone.
            let is_there = entry.starts != Starts::Desktop
                || (!is_network_path(program) && Path::new(program).is_file());
            if self.whose_entry(entry) == Whose::Other && is_there {
                return Some(format!("{} starts {program}", self.short(&entry.path)));
            }
        }
        for file in service::files(self.roots()) {
            if let Some(program) = self.starts_another(&file) {
                return Some(format!("the login service starts {program}"));
            }
        }
        for name in NAMES {
            let found = self.look.machine.command(name);
            if let Some(path) = found.filter(|path| !self.owners.is_ours(path)) {
                return Some(format!(
                    "the {name} command is installed at {}",
                    path.display()
                ));
            }
        }
        let places = self.look.places;
        for (name, marker) in NAMES.iter().zip([MARKER, OLD_MARKER]) {
            let program = format!("{name}{}", std::env::consts::EXE_SUFFIX);
            let program = places.scripted.join(program);
            if is_there(&places.scripted.join(marker))
                && program.is_file()
                && !self.owners.is_ours(&program)
            {
                return Some(format!("{name} is installed at {}", program.display()));
            }
        }
        if self.look.kind == Kind::Desktop {
            return None;
        }
        places.desktop_apps.iter().find_map(|app| {
            let engines = ["resources/engine", "Contents/Resources/engine"].iter();
            let mut programs = engines.flat_map(|engine| {
                let names = [
                    "cymatix-engine",
                    "cymatix-engine.exe",
                    "cymatix",
                    "cymatix.exe",
                    "cymatix-rs",
                    "cymatix-rs.exe",
                ];
                names.map(|name| under(app, engine).join(name))
            });
            let is_there = programs.any(|program| program.is_file());
            is_there.then(|| format!("the desktop app is installed at {}", app.display()))
        })
    }
}

// -- Names we know ---------------------------------------------------------------

fn is_state_file(name: &str) -> bool {
    ["mem_sync_state.json", entries::RECORD].contains(&name)
        || name == format!("{}.tmp", entries::RECORD)
}

fn is_choice(path: &Path) -> bool {
    let name = name_of(path);
    is_file(path)
        && name
            .strip_prefix(CHOICE)
            .is_some_and(|rest| ["", ".tmp"].contains(&rest))
}

fn is_launcher_file(path: &Path) -> bool {
    let name = name_of(path);
    if name.ends_with("-state.json") {
        // Of a lane; other tools use this ending too.
        return json(path).contains_key("cymatix_pid");
    }
    let is_half = name.starts_with("state_") && name.ends_with(".tmp");
    is_half
        || is_choice(path)
        || ["state.json", "update.lock"].contains(&name.as_str())
        || is_log(&name)
}

/// `launcher.log`, `cymatix-<lane>.log`, `headroom.log` and `update-<port>.log`, also
/// with a number after it.
fn is_log(name: &str) -> bool {
    let is_number = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    let name = match name.rsplit_once('.') {
        Some((rest, number)) if is_number(number) => rest,
        _ => name,
    };
    let Some(name) = name.strip_suffix(".log") else {
        return false;
    };
    let is_lane = |text: &str| {
        let is_plain = |b: u8| b.is_ascii_lowercase() || b.is_ascii_digit() || b"_-".contains(&b);
        !text.is_empty() && text.bytes().all(is_plain)
    };
    ["launcher", "cymatix", "headroom"].contains(&name)
        || name.strip_prefix("cymatix-").is_some_and(is_lane)
        || name.strip_prefix("update-").is_some_and(is_number)
}

/// `cymatix.old` and `cymatix.old-<number>`, and the same with `new`: what an
/// update puts aside, or did not finish.
fn is_older_program(name: &str) -> bool {
    let name = name
        .strip_suffix(std::env::consts::EXE_SUFFIX)
        .unwrap_or(name);
    let behind = |own: &&str| name.strip_prefix(*own)?.strip_prefix('.');
    let rest = NAMES.iter().find_map(behind);
    let rest = rest.and_then(|rest| rest.strip_prefix("old").or(rest.strip_prefix("new")));
    rest.is_some_and(|rest| {
        let number = rest.strip_prefix('-').unwrap_or(rest);
        (rest.is_empty() || rest.starts_with('-'))
            && number.bytes().all(|b| b.is_ascii_alphanumeric())
    })
}

/// The folder an install works in: `.install.x1Y2z3`, and on Windows `.install-` and
/// 32 digits.
fn is_broken_install(name: &str) -> bool {
    let is_plain = |text: &str, length| {
        text.len() == length && text.bytes().all(|b| b.is_ascii_alphanumeric())
    };
    name.strip_prefix(".install.")
        .is_some_and(|rest| is_plain(rest, 6))
        || name
            .strip_prefix(".install-")
            .is_some_and(|rest| is_plain(rest, 32))
}

fn is_trace_file(name: &str) -> bool {
    let live = name
        .strip_prefix("packets")
        .and_then(|rest| rest.strip_suffix(".jsonl"));
    name == ".trace_key"
        || live.is_some_and(|rest| rest.is_empty() || (rest.starts_with('-') && rest.len() > 1))
}

/// A file that cannot be read as settings: does it name us? One that cannot be
/// read at all may.
fn mentions_us(path: &Path) -> bool {
    let Ok(mut text) = std::fs::read(path) else {
        return true;
    };
    // UTF-16 reads the same without the zeros.
    text.retain(|byte| *byte != 0);
    let name = entries::NAME.as_bytes();
    text.windows(name.len()).any(|part| part == name)
}
