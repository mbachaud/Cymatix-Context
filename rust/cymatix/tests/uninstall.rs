//! `uninstall`, with real files in a made-up home and a made-up computer around
//! them. Nothing of the real one is looked at or changed.

use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use cymatix::chats::entries::{self, Program};
use cymatix::commands::uninstall::{uninstall, Options, Talk};
use cymatix::launcher::account::Safe;
use cymatix::lifecycle::files::{is_link, is_store, is_there};
use cymatix::lifecycle::footprint::{collect, Action, Footprint, Item, Look, Places};
use cymatix::lifecycle::machine::Machine;
use cymatix::lifecycle::owner::{Owners, Whose};
use cymatix::lifecycle::processes::{classify, find, Kind as Process_, Owner, Process, Raw};
use cymatix::lifecycle::uninstall::{execute, Report};
use cymatix::lifecycle::update::{Kind, MARKER};
use cymatix::roots::{under, Roots};
use cymatix_core::config::Config;
use serde_json::{json, Value};

const EXE: &str = std::env::consts::EXE_SUFFIX;
const SKILL: &str = include_str!("../../../skills/cymatix-context/SKILL.md");
const UNIT: &str = "home/.config/systemd/user/cymatix-launcher.service";
const AGENT: &str = "home/Library/LaunchAgents/io.cymatix.launcher.plist";

// -- The made-up computer ----------------------------------------------------------

#[derive(Default)]
struct Keys {
    values: Mutex<BTreeMap<String, String>>,
    is_missing: bool,
    is_locked: bool,
}

impl Safe for Keys {
    fn get(&self, key: &str) -> Result<Option<String>, String> {
        match self.is_missing {
            true => Err("no keyring".into()),
            false => Ok(self.values.lock().unwrap().get(key).cloned()),
        }
    }

    fn set(&self, key: &str, value: &str) -> Result<(), String> {
        self.values.lock().unwrap().insert(key.into(), value.into());
        Ok(())
    }

    fn delete(&self, key: &str) -> Result<(), String> {
        if self.is_locked {
            return Err("locked".into());
        }
        self.values.lock().unwrap().remove(key);
        Ok(())
    }
}

struct Home {
    root: PathBuf,
    places: Places,
    kind: Kind,
    config: Config,
    delete_data: bool,
    projects: Vec<PathBuf>,
    env: HashMap<&'static str, String>,
    // The rest of the computer.
    processes: Mutex<Vec<Raw>>,
    /// What answers on a port.
    ports: BTreeMap<u16, u32>,
    keys: Keys,
    shortcuts: Vec<(PathBuf, Option<String>)>,
    service: Option<bool>,
    commands: HashMap<&'static str, PathBuf>,
    path: Mutex<Vec<PathBuf>>,
    unstoppable: Vec<u32>,
    /// The account service cannot be reached.
    is_offline: bool,
    /// Started when another ends.
    comes_back: Option<(u32, Raw)>,
    /// What a program of the system answers.
    fails_with: Option<&'static str>,
    log: Mutex<Vec<String>>,
}

impl Home {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let root = std::env::temp_dir().join(format!("cymatix-off-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let root = root.canonicalize().unwrap();
        // Not in the `\\?\` form.
        let root = PathBuf::from(root.to_string_lossy().trim_start_matches(r"\\?\"));
        let home = root.join("home");
        for folder in ["home", "work", "own"] {
            std::fs::create_dir_all(root.join(folder)).unwrap();
        }
        let program = root.join("own").join(format!("cymatix{EXE}"));
        std::fs::write(&program, "the program").unwrap();
        let state = home.join(".cymatix");
        let launcher = state.join("launcher");
        Self {
            places: Places {
                choice: launcher.clone(),
                launcher,
                plugins: under(&root, "data/cymatix/plugins"),
                telemetry: under(&root, "data/cymatix-context/observability"),
                desktop_apps: vec![under(&root, "apps/Cymatix")],
                scripted: under(&root, "data/cymatix/bin"),
                roots: Roots {
                    state,
                    cwd: root.join("work"),
                    platform: "linux",
                    appdata: Some(under(&home, "AppData/Roaming")),
                    program,
                    home,
                },
            },
            root,
            kind: Kind::Unknown,
            config: Config::default(),
            delete_data: false,
            projects: Vec::new(),
            env: HashMap::new(),
            processes: Mutex::default(),
            ports: BTreeMap::new(),
            keys: Keys::default(),
            shortcuts: Vec::new(),
            service: Some(false),
            commands: HashMap::new(),
            path: Mutex::default(),
            unstoppable: Vec::new(),
            is_offline: false,
            comes_back: None,
            fails_with: None,
            log: Mutex::default(),
        }
    }

    /// The install script put the program into its folder.
    fn scripted(mut self) -> Self {
        let folder = self.places.scripted.clone();
        std::fs::create_dir_all(&folder).unwrap();
        let program = folder.join(format!("cymatix{EXE}"));
        std::fs::rename(&self.places.roots.program, &program).unwrap();
        std::fs::remove_dir(self.root.join("own")).unwrap();
        std::fs::write(folder.join(MARKER), "{}").unwrap();
        self.places.roots.program = program;
        self.kind = Kind::Script;
        self
    }

    fn at(&self, path: &str) -> PathBuf {
        under(&self.root, path)
    }

    fn put(&self, path: &str, text: &str) -> PathBuf {
        let path = self.at(path);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, text).unwrap();
        path
    }

    fn put_store(&self, path: &str) -> PathBuf {
        let path = self.at(path);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let conn = rusqlite::Connection::open(&path).unwrap();
        conn.execute("CREATE TABLE genes (gene_id TEXT)", [])
            .unwrap();
        path
    }

    fn set(&mut self, settings: &str) {
        self.config = Config::parse(Some(settings), &|_| None).unwrap().0;
    }

    fn list(&self) -> Footprint {
        collect(&Look {
            places: &self.places,
            config: &self.config,
            env: &|name| self.env.get(name).cloned(),
            kind: self.kind,
            delete_data: self.delete_data,
            projects: &self.projects,
            machine: self,
        })
    }

    fn uninstall(&self) -> (Report, String) {
        let mut said = Vec::new();
        let report = execute(&self.list(), &|| self.list(), self, &mut |line| {
            said.push(line.to_string());
        });
        (report, said.join("\n"))
    }

    fn runs(&self, pid: u32, program: impl AsRef<Path>, args: &[&str]) {
        let program = program.as_ref().to_string_lossy().into_owned();
        let args = args.iter().map(|arg| (*arg).to_string());
        self.processes.lock().unwrap().push(Raw {
            pid,
            parent: Some(1),
            exe: Some(program.clone().into()),
            started: program.clone(),
            is_foreign: false,
            line: std::iter::once(program).chain(args).collect(),
        });
    }

    fn log(&self) -> Vec<String> {
        self.log.lock().unwrap().clone()
    }

    /// Another program of Cymatix that is there.
    fn another(&self) -> PathBuf {
        self.put(&format!("elsewhere/cymatix{EXE}"), "x")
    }

    /// Python with the package of the Python version, or without it.
    fn python(&self, folder: &str, has_us: bool) -> PathBuf {
        let packages = format!("{folder}/lib/python3.12/site-packages");
        self.put(&format!("{packages}/pip/x"), "x");
        if has_us {
            self.put(
                &format!("{packages}/cymatix_context-0.15.0.dist-info/METADATA"),
                "x",
            );
        }
        self.put(&format!("{folder}/bin/python{EXE}"), "x")
    }
}

impl Drop for Home {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

impl Machine for Home {
    fn processes(&self) -> Vec<Raw> {
        self.processes.lock().unwrap().clone()
    }

    fn server_on(&self, port: u16) -> Option<u32> {
        self.ports.get(&port).copied()
    }

    fn stop(&self, process: &Process) -> Result<(), String> {
        let kind = process.kind.name();
        self.log.lock().unwrap().push(format!("stop {kind}"));
        if self.unstoppable.contains(&process.pid) {
            return Err(format!("pid {} is still running", process.pid));
        }
        let mut all = self.processes.lock().unwrap();
        all.retain(|one| one.pid != process.pid);
        let back = self
            .comes_back
            .iter()
            .filter(|(pid, _)| *pid == process.pid);
        all.extend(back.map(|(_, one)| one.clone()));
        Ok(())
    }

    fn keyring(&self) -> &dyn Safe {
        &self.keys
    }

    fn end_session(&self) -> bool {
        self.log.lock().unwrap().push("sign out".into());
        !self.is_offline
    }

    fn shortcuts(&self) -> Vec<(PathBuf, Option<String>)> {
        let there = self.shortcuts.iter().filter(|(link, _)| link.exists());
        there.cloned().collect()
    }

    fn has_service(&self) -> Option<bool> {
        self.service
    }

    fn run(&self, line: &[&str]) -> Result<(), String> {
        self.log.lock().unwrap().push(line.join(" "));
        self.fails_with.map_or(Ok(()), |why| Err(why.into()))
    }

    fn command(&self, name: &str) -> Option<PathBuf> {
        self.commands.get(name).cloned()
    }

    fn is_on_path(&self, folder: &Path) -> Result<bool, String> {
        Ok(self.path.lock().unwrap().iter().any(|one| one == folder))
    }

    fn take_off_path(&self, folder: &Path) -> Result<(), String> {
        self.path.lock().unwrap().retain(|one| one != folder);
        Ok(())
    }
}

/// What happens to this path, and why; `None` when it is not listed.
fn fate(found: &Footprint, path: &Path) -> Option<(Action, String)> {
    let hits = found
        .items
        .iter()
        .filter(|item| item.paths.iter().any(|one| one == path));
    let hits: Vec<_> = hits
        .map(|item| (item.action, item.reason.clone()))
        .collect();
    assert!(hits.len() <= 1, "{hits:?}");
    hits.into_iter().next()
}

fn action(found: &Footprint, path: &Path) -> Option<Action> {
    fate(found, path).map(|(action, _)| action)
}

fn removed(found: &Footprint) -> Vec<PathBuf> {
    let items = found
        .items
        .iter()
        .filter(|item| item.action == Action::Remove);
    let mut paths: Vec<PathBuf> = items.flat_map(|item| item.paths.clone()).collect();
    paths.sort();
    paths
}

fn of<'a>(found: &'a Footprint, kind: &str) -> Vec<&'a Item> {
    let items = found.items.iter().filter(|item| item.kind == kind);
    items.collect()
}

fn link(link: &Path, target: &Path) {
    std::fs::create_dir_all(link.parent().unwrap()).unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(target, link).unwrap();
    // A junction, which needs no rights of its own.
    #[cfg(windows)]
    {
        let done = Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .args([link, target])
            .output()
            .unwrap();
        assert!(done.status.success(), "{done:?}");
    }
}
#[cfg(windows)]
use std::process::Command;

fn entry(program: &Path) -> Value {
    json!({"command": program.to_string_lossy(), "args": ["mcp", "serve"]})
}

fn servers(entries: Value) -> String {
    json!({"mcpServers": entries}).to_string()
}

fn python_entry(program: &str) -> Value {
    json!({"command": program, "args": ["-m", "cymatix_context.mcp_server"]})
}

// -- The list ------------------------------------------------------------------------

/// `scripts/parity/uninstall_vectors.py`
#[test]
fn python_lists_the_same() {
    let cases: Vec<Value> =
        serde_json::from_str(include_str!("data/uninstall_vectors.json")).unwrap();
    assert!(cases.len() > 20);
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let mut home = Home::new();
        let root = home.root.to_string_lossy().replace('\\', "/");
        let files = case["files"].as_object().cloned().unwrap_or_default();
        for (path, text) in &files {
            match text.as_str().unwrap() {
                "STORE" => _ = home.put_store(path),
                "SKILL" => _ = home.put(path, SKILL),
                _ if path.ends_with('/') => std::fs::create_dir_all(home.at(path)).unwrap(),
                text => _ = home.put(path, &text.replace("ROOT", &root)),
            }
        }
        if let Some(settings) = case["config"].as_str() {
            let settings = settings.replace("ROOT", &root);
            home.put("work/cymatix.toml", &settings);
            home.set(&settings);
        }
        home.config.source.path = home.at("work/cymatix.toml").display().to_string();
        home.delete_data = case["delete_data"] == true;
        let projects = case["projects"].as_array().into_iter().flatten();
        home.projects = projects
            .map(|path| home.at(path.as_str().unwrap()))
            .collect();
        home.places.roots.platform = match case["platform"].as_str() {
            Some("darwin") => "darwin",
            Some("win32") => "win32",
            _ => "linux",
        };
        if case.get("service").is_some() {
            home.service = case["service"].as_bool();
        }
        if let Some(folder) = case["choice"].as_str() {
            home.places.choice = home.at(folder);
        }
        match case.get("tokens") {
            Some(Value::Null) => home.keys.is_missing = true,
            keys => {
                for key in keys.and_then(Value::as_array).into_iter().flatten() {
                    home.keys.set(key.as_str().unwrap(), "x").unwrap();
                }
            }
        }

        let plain = |text: &str| text.replace('\\', "/").replace(&root, "ROOT");
        let found = home.list();
        let items = found.items.iter().filter(|item| item.kind != "package");
        let mut items: Vec<Value> = items
            .map(|item| {
                let paths = item.paths.iter().map(|path| plain(&path.to_string_lossy()));
                let mut paths: Vec<String> = paths.collect();
                paths.sort();
                let reason = match item.reason.contains("not readable") {
                    true => String::new(),
                    false => plain(&item.reason),
                };
                json!({
                    "kind": item.kind, "action": item.action.name(), "label": plain(&item.label),
                    "paths": paths, "blocking": item.is_blocking, "reason": reason,
                })
            })
            .collect();
        items.sort_by_key(|item| (item["kind"].to_string(), item["label"].to_string()));
        let mut wanted = case["listed"]["items"].as_array().unwrap().clone();
        wanted.sort_by_key(|item| (item["kind"].to_string(), item["label"].to_string()));
        for (item, wanted) in items.iter().zip(&wanted) {
            assert_eq!(item, wanted, "{name}");
        }
        assert_eq!(items.len(), wanted.len(), "{name}: {items:#?}");
        let other = found.other_install.as_deref().map(plain);
        assert_eq!(json!(other), case["listed"]["other_install"], "{name}");
    }
}

#[test]
fn a_clean_computer_has_nothing_to_remove() {
    let found = Home::new().list();
    let kinds: Vec<_> = found
        .items
        .iter()
        .map(|item| (item.kind, item.action))
        .collect();
    assert_eq!(kinds, [("package", Action::Manual)]);
}

#[test]
fn links_are_not_followed() {
    let mut home = Home::new();
    home.delete_data = true;
    let elsewhere = home.put("elsewhere/state.json", "{}");
    let elsewhere = elsewhere.parent().unwrap();
    link(&home.places.launcher, elsewhere);
    link(&home.at("home/.cymatix/vault"), elsewhere);
    link(&home.at("home/.cymatix/plugin-data"), elsewhere);
    link(&home.places.telemetry, elsewhere);
    link(&home.places.plugins, elsewhere);
    let found = home.list();
    assert_eq!(removed(&found), Vec::<PathBuf>::new());
    for path in [
        &home.places.launcher,
        &home.places.telemetry,
        &home.places.plugins,
    ] {
        assert_eq!(
            fate(&found, path).unwrap(),
            (Action::Keep, "is a link".into())
        );
    }

    let mut home = Home::new();
    home.delete_data = true;
    let real = home.put_store("real/genome.db");
    link(&home.at("work/linked"), real.parent().unwrap());
    home.set("[genome]\npath = 'linked/genome.db'\n");
    let found = home.list();
    let linked = home.at("work/linked/genome.db");
    assert_eq!(
        fate(&found, &linked).unwrap(),
        (Action::Keep, "is a link".into())
    );

    // Neither for the size.
    let home = Home::new();
    home.put("big/f", &"x".repeat(5000));
    home.put("data/cymatix-context/observability/a", "x");
    link(&home.places.telemetry.join("l"), &home.at("big"));
    assert_eq!(of(&home.list(), "telemetry")[0].size, 1);
}

/// A project can be somebody else's, and a link in it could have a file far
/// from it changed.
#[test]
fn a_link_out_of_a_project_is_left_alone() {
    let mut home = Home::new();
    let own = home.places.roots.program.clone();
    let text = servers(json!({"cymatix-context": entry(&own)}));
    let far = home.put("far/mcp.json", &text);
    home.put("far/skills/cymatix-context/SKILL.md", SKILL);
    let far = far.parent().unwrap().to_path_buf();
    // The folder it was started in, one that was named, and one of the record.
    for project in ["work", "named", "noted"] {
        link(&home.at(project).join(".cursor"), &far);
    }
    home.projects = vec![home.at("named")];
    let noted = home.at("noted/.cursor/mcp.json");
    let wrote = entries::Wrote::Config(&noted);
    entries::record(&home.places.roots, "cursor", &wrote).unwrap();
    let found = home.list();
    let items = [of(&found, "mcp"), of(&found, "skill")].concat();
    assert_eq!(items.len(), 4, "{items:#?}");
    for item in items {
        assert_eq!(
            (item.action, item.reason.as_str()),
            (Action::Keep, "is a link")
        );
    }
    assert!(home.uninstall().0.is_complete());
    assert_eq!(std::fs::read_to_string(far.join("mcp.json")).unwrap(), text);

    // One that came after the list was made.
    let near = home.put("other/.cursor/mcp.json", &text);
    home.projects = vec![home.at("other")];
    let listed = home.list();
    assert_eq!(action(&listed, &near), Some(Action::Remove));
    std::fs::remove_dir_all(near.parent().unwrap()).unwrap();
    link(near.parent().unwrap(), &far);
    let report = execute(&listed, &|| home.list(), &home, &mut |_| {});
    assert!(report
        .failed
        .iter()
        .any(|line| line.contains("leads out of the project")));
    assert_eq!(std::fs::read_to_string(far.join("mcp.json")).unwrap(), text);

    // In the home folder a link is the user's own.
    let home = Home::new();
    home.put(
        "dotfiles/mcp.json",
        &servers(json!({"cymatix-context": entry(&home.places.roots.program)})),
    );
    link(&home.at("home/.cursor"), &home.at("dotfiles"));
    assert!(home.uninstall().0.is_complete());
    let text = std::fs::read_to_string(home.at("dotfiles/mcp.json")).unwrap();
    assert!(!text.contains("cymatix"), "{text}");
}

/// The same for a skill and a plugin that were noted, with the link further up.
#[test]
fn a_noted_skill_or_plugin_behind_a_link_is_left_alone() {
    const SKILL_AT: &str = ".claude/skills/cymatix-context/SKILL.md";
    const PLUGIN_AT: &str = ".agents/plugins/cymatix-context";
    let home = Home::new();
    let note = |project: &str| {
        let skill = under(&home.at(project), SKILL_AT);
        let plugin = under(&home.at(project), PLUGIN_AT);
        let wrote = entries::Wrote::Skill(&skill, SKILL);
        entries::record(&home.places.roots, "claude-code", &wrote).unwrap();
        let wrote = entries::Wrote::Plugin(&plugin);
        entries::record(&home.places.roots, "antigravity", &wrote).unwrap();
        (skill, plugin)
    };
    let fill = |claude: &str, agents: &str| {
        let skill = home.put(&format!("{claude}/skills/cymatix-context/SKILL.md"), SKILL);
        let plugin = format!("{agents}/plugins/cymatix-context/plugin.json");
        let plugin = home.put(&plugin, r#"{"name": "cymatix-context"}"#);
        (skill, plugin)
    };
    let far = fill("far/claude", "far/agents");
    let (skill, plugin) = note("project");
    link(&home.at("project/.claude"), &home.at("far/claude"));
    link(&home.at("project/.agents"), &home.at("far/agents"));
    let found = home.list();
    for path in [&skill, &plugin] {
        assert_eq!(
            fate(&found, path).unwrap(),
            (Action::Keep, "is a link".into())
        );
    }
    assert!(home.uninstall().0.is_complete());
    assert!(far.0.exists() && far.1.exists());

    // Links that came after the list was made.
    let near = fill("other/.claude", "other/.agents");
    let (skill, plugin) = note("other");
    let listed = home.list();
    assert_eq!(action(&listed, &skill), Some(Action::Remove));
    assert_eq!(action(&listed, &plugin), Some(Action::Remove));
    std::fs::remove_dir_all(home.at("other")).unwrap();
    link(&home.at("other/.claude"), &home.at("far/claude"));
    link(&home.at("other/.agents"), &home.at("far/agents"));
    let report = execute(&listed, &|| home.list(), &home, &mut |_| {});
    let refused = report
        .failed
        .iter()
        .filter(|line| line.contains("leads out"));
    assert_eq!(refused.count(), 2, "{:?}", report.failed);
    assert!(far.0.exists() && far.1.exists());

    // Without links they go, and in the home folder a link is the user's own.
    std::fs::remove_dir(home.at("other/.claude"))
        .or_else(|_| std::fs::remove_file(home.at("other/.claude")))
        .unwrap();
    std::fs::remove_dir(home.at("other/.agents"))
        .or_else(|_| std::fs::remove_file(home.at("other/.agents")))
        .unwrap();
    fill("other/.claude", "other/.agents");
    note("other");
    let own = home.put("dotfiles/skills/cymatix-context/SKILL.md", SKILL);
    link(&home.at("home/.claude"), &home.at("dotfiles"));
    assert!(home.uninstall().0.is_complete());
    assert!(!near.0.exists() && !near.1.exists() && !own.exists());
}

#[test]
fn a_store_whose_tables_are_in_the_log_is_one() {
    let home = Home::new();
    let store = home.at("work/an #odd% name.db");
    let conn = rusqlite::Connection::open(&store).unwrap();
    conn.execute_batch("PRAGMA journal_mode=WAL; CREATE TABLE genes (gene_id TEXT);")
        .unwrap();
    assert!(is_store(&store));
    drop(conn);
    for (name, sql) in [("other.db", "CREATE TABLE photos (id)"), ("empty.db", "")] {
        let path = home.at("work").join(name);
        let conn = rusqlite::Connection::open(&path).unwrap();
        conn.execute_batch(sql).unwrap();
        assert!(!is_store(&path), "{name}");
    }
    assert!(!is_store(&home.at("work")));
}

#[test]
fn synced_folders_are_never_listed() {
    let mut home = Home::new();
    home.delete_data = true;
    let source = home.put("project/a.py", "x");
    let source = source.parent().unwrap().to_path_buf();
    let shown = source.to_string_lossy().replace('\\', "/");
    home.set(&format!("[sync]\nenabled = true\nroots = ['{shown}']\n"));
    let found = home.list();
    let paths = found.items.iter().flat_map(|item| &item.paths);
    assert_eq!(paths.filter(|path| source.starts_with(path)).count(), 0);
}

#[test]
fn data_of_plugins_belongs_to_the_user() {
    let mut home = Home::new();
    home.put("home/.cymatix/plugin-data/pro/data.db", "x");
    home.put("home/.cymatix/launcher/update.lock", "");
    home.put("home/.cymatix/launcher/update-11442.log", "x");
    let data = home.at("home/.cymatix/plugin-data");
    assert_eq!(
        fate(&home.list(), &data).unwrap(),
        (Action::Keep, "your data".into())
    );
    assert_eq!(removed(&home.list()).len(), 2, "the launcher's own files");
    home.delete_data = true;
    assert_eq!(action(&home.list(), &data), Some(Action::Remove));
    std::fs::remove_file(data.join("pro/data.db")).unwrap();
    home.delete_data = false;
    assert_eq!(
        action(&home.list(), &data),
        Some(Action::Remove),
        "nothing is in it"
    );
}

#[test]
fn a_skill_of_another_version_is_known_by_its_record() {
    let home = Home::new();
    let path = home.put(
        "home/.cline/skills/cymatix-context/SKILL.md",
        "older text\r\n",
    );
    let wrote = entries::Wrote::Skill(&path, "older text\n");
    entries::record(&home.places.roots, "cline", &wrote).unwrap();
    assert_eq!(action(&home.list(), &path), Some(Action::Remove));
    std::fs::write(&path, "mine").unwrap();
    assert_eq!(action(&home.list(), &path), Some(Action::Keep));
}

#[test]
fn a_config_of_a_project_is_found_by_its_record() {
    let home = Home::new();
    let program = home.places.roots.program.clone();
    let path = home.put(
        "project/.mcp.json",
        &servers(json!({"cymatix-context": entry(&program)})),
    );
    assert_eq!(fate(&home.list(), &path), None);
    let wrote = entries::Wrote::Config(&path);
    entries::record(&home.places.roots, "claude-code", &wrote).unwrap();
    assert_eq!(action(&home.list(), &path), Some(Action::Remove));
}

// -- Whose it is ----------------------------------------------------------------------

#[test]
fn what_leads_to_a_cymatix_that_is_gone_goes_too() {
    let home = Home::new();
    let gone = home.python("gone", false);
    let gone = gone.to_string_lossy();
    let config = json!({
        "cymatix-context": entry(&home.places.roots.program),
        "cymatix-context-a": entry(&home.at("nowhere/cymatix-rs")),
        "cymatix-context-b": python_entry(&gone),
        "cymatix-context-c": python_entry("/nowhere/bin/python"),
        "cymatix-context-d": python_entry("python"),
        "cymatix-context-e": {"command": "/nowhere/bin/cymatix-mcp"},
    });
    home.put("home/.cursor/mcp.json", &servers(config));
    // A server of it that still runs.
    home.runs(7, &*gone, &["-m", "uvicorn", "cymatix_context._asgi:app"]);
    let unit = home.put(
        UNIT,
        "[Service]\nExecStart=/nowhere/cymatix-launcher --no-browser\n",
    );
    home.put("home/.cymatix/launcher/state.json", "{}");
    let found = home.list();
    assert_eq!(found.other_install, None);
    let entries = of(&found, "mcp");
    assert_eq!(entries.len(), 6);
    assert!(
        entries.iter().all(|item| item.action == Action::Remove),
        "{entries:#?}"
    );
    assert_eq!(of(&found, "process")[0].action, Action::Stop);
    assert_eq!(action(&found, &unit), Some(Action::Remove));
    assert_eq!(of(&found, "state")[0].action, Action::Remove);
}

#[test]
fn another_install_keeps_its_things_and_what_both_use() {
    type Setup = fn(&mut Home);
    let cases: [(&str, Setup); 12] = [
        ("runs from another install", |home| {
            home.runs(5, home.another(), &["launcher"]);
        }),
        ("runs from another install", |home| {
            home.runs(
                5,
                home.python("env", true),
                &["-m", "cymatix_context.mcp_server"],
            );
        }),
        ("mcp.json starts", |home| {
            let config = json!({"cymatix-context": entry(&home.another())});
            home.put("home/.cursor/mcp.json", &servers(config));
        }),
        ("mcp.json starts", |home| {
            let python = home.python("env", true);
            let config = json!({"cymatix-context": python_entry(&python.to_string_lossy())});
            home.put("home/.cursor/mcp.json", &servers(config));
        }),
        ("mcp.json starts python", |home| {
            home.commands.insert("python", home.python("env", true));
            let config = json!({"cymatix-context": python_entry("python")});
            home.put("home/.cursor/mcp.json", &servers(config));
        }),
        ("the login service starts", |home| {
            let program = home.another();
            home.put(UNIT, &format!("ExecStart={} launcher\n", program.display()));
        }),
        ("the cymatix command is installed", |home| {
            home.commands
                .insert("cymatix", home.put("env/bin/cymatix", "x"));
        }),
        ("cymatix is installed", |home| {
            home.put(&format!("data/cymatix/bin/{MARKER}"), "{}");
            home.put(&format!("data/cymatix/bin/cymatix{EXE}"), "x");
        }),
        ("cymatix-rs is installed", |home| {
            home.put("data/cymatix/bin/.cymatix-rs-install.json", "{}");
            home.put(&format!("data/cymatix/bin/cymatix-rs{EXE}"), "x");
        }),
        ("the desktop app is installed", |home| {
            home.put(
                &format!("apps/Cymatix/resources/engine/cymatix-rs{EXE}"),
                "x",
            );
        }),
        ("the cymatix-rs command is installed", |home| {
            home.commands
                .insert("cymatix-rs", home.put("env/bin/cymatix-rs", "x"));
        }),
        ("the desktop app is installed", |home| {
            home.put(&format!("apps/Cymatix/resources/engine/cymatix{EXE}"), "x");
        }),
    ];
    for (why, set_up) in cases {
        let mut home = Home::new();
        home.delete_data = true;
        set_up(&mut home);
        home.put("data/cymatix/plugins/pro/plugin.json", "x");
        home.put("data/cymatix-context/observability/x", "x");
        home.put("home/.cymatix/launcher/state.json", "{}");
        home.put("home/.cymatix/vault/n.md", "x");
        home.put("home/.cymatix/plugin-data/pro/x", "x");
        home.keys.set("account-token", "t").unwrap();
        let own = home.places.roots.program.clone();
        home.runs(4, &own, &["serve", "--port", "11442"]);
        let config = json!({"cymatix-context-own": entry(&own)});
        home.put("home/.kimi/mcp.json", &servers(config));
        let found = home.list();
        let other = found.other_install.clone().unwrap_or_default();
        assert!(other.contains(why), "{why}: {other}");
        for kind in [
            "plugins",
            "telemetry",
            "state",
            "vault",
            "account",
            "service",
        ] {
            for item in of(&found, kind) {
                assert_eq!(item.action, Action::Keep, "{why}: {}", item.label);
            }
        }
        // Its own things still go.
        let stops = found
            .items
            .iter()
            .filter(|item| item.action == Action::Stop);
        let stops: Vec<u32> = stops.map(|item| item.process().unwrap().pid).collect();
        assert_eq!(stops, [4], "{why}");
        let own_config = home.at("home/.kimi/mcp.json");
        assert_eq!(action(&found, &own_config), Some(Action::Remove), "{why}");

        let (report, _) = home.uninstall();
        assert!(report.is_complete(), "{why}: {:?}", report.failed);
        assert!(home.places.plugins.join("pro/plugin.json").exists());
        assert!(home.at("home/.cymatix/plugin-data/pro/x").exists());
    }
}

#[test]
fn a_program_is_ours_under_every_name_it_has() {
    let home = Home::new();
    let program = &home.places.roots.program;
    let owners = |is_desktop| Owners {
        program,
        is_desktop,
        home: &home.places.roots.home,
    };
    let whose = |path: &Path| owners(false).of(&path.to_string_lossy(), Whose::Other);
    assert_eq!(whose(program), Whose::This);
    link(&home.at("linked"), program.parent().unwrap());
    let linked = home.at("linked").join(program.file_name().unwrap());
    assert_eq!(whose(&linked), Whose::This);
    let old = home.put(&format!("own/cymatix.old-12{EXE}"), "x");
    assert_eq!(whose(&old), Whose::This);
    let beside = home.put(&format!("own/cymatix-server{EXE}"), "x");
    assert_eq!(whose(&beside), Whose::Other, "of the Python version");
    let engine = home.put(&format!("own/cymatix-engine{EXE}"), "x");
    assert_eq!(whose(&engine), Whose::Other);
    let engine = engine.to_string_lossy();
    assert_eq!(owners(true).of(&engine, Whose::Other), Whose::This);

    // Settings of a project can name a program on another computer, which must
    // not be asked: this one would be there.
    #[cfg(windows)]
    {
        let there = home.put("other/python3.12.exe", "x");
        let share = there.display().to_string().replacen(':', "$", 1);
        let share = format!(r"\\localhost\{share}");
        assert!(Path::new(&share).is_file());
        assert_eq!(owners(false).of(&share, Whose::Nobody), Whose::Other);
    }

    // A Python with packages in an unusual place.
    let odd = home.put("odd/python3.12", "x");
    let odd = odd.to_string_lossy();
    assert_eq!(owners(false).of(&odd, Whose::Other), Whose::Other);
    assert_eq!(owners(false).of(&odd, Whose::Nobody), Whose::Nobody);
    // The package is with those of the user.
    let python = home.python("bare", false);
    assert_eq!(whose(&python), Whose::Nobody);
    home.put(
        "home/.local/lib/python3.12/site-packages/cymatix_context/x",
        "x",
    );
    assert_eq!(whose(&python), Whose::Other);
}

/// The app's uninstaller deletes its whole folder.
#[test]
fn the_script_and_the_app_have_folders_of_their_own() {
    let home = Home::new();
    for platform in ["win32", "darwin", "linux"] {
        let mut roots = home.places.roots.clone();
        roots.platform = platform;
        let places = Places::real(roots, &|_| None);
        for app in &places.desktop_apps {
            assert!(!places.scripted.starts_with(app), "{platform}: {app:?}");
        }
    }
}

// -- Processes ---------------------------------------------------------------------------

#[test]
fn it_is_known_what_runs() {
    use Process_::{Launcher, Mcp, Server, Telemetry};
    let app = "cymatix_context._asgi:app";
    let cases: &[(&[&str], Option<Process_>)] = &[
        (&["python", "-m", "uvicorn", app], Some(Server)),
        (&["/v/bin/python3.12", "/v/bin/uvicorn", app], Some(Server)),
        (&["cymatix-engine.exe", "-m", "uvicorn", app], Some(Server)),
        (&["C:/v/Scripts/cymatix-server.exe"], Some(Server)),
        (&["/v/bin/python", "/v/bin/cymatix-server"], Some(Server)),
        (&["C:\\v\\Scripts\\Cymatix-Launcher.exe"], Some(Launcher)),
        (
            &["pythonw", "-m", "cymatix_context.launcher.app", "--tray"],
            Some(Launcher),
        ),
        (
            &["cymatix-engine.exe", "launcher", "--headless"],
            Some(Launcher),
        ),
        (
            &["python", "-m", "cymatix_context.desktop_entry", "launcher"],
            Some(Launcher),
        ),
        (&["cymatix-engine.exe", "mcp"], Some(Mcp)),
        (
            &["cymatix-engine", "cli", "mcp", "serve", "--http"],
            Some(Mcp),
        ),
        (&["python", "-m", "cymatix_context.mcp_server"], Some(Mcp)),
        (
            &["python", "-m", "cymatix_context.mcp.mcp_server"],
            Some(Mcp),
        ),
        (&["/v/bin/cymatix", "mcp", "serve", "--http"], Some(Mcp)),
        (
            &["F:/bin/cymatix-rs.exe", "serve", "--port", "11442"],
            Some(Server),
        ),
        (&["C:/x/Cymatix.exe", "serve"], Some(Server)),
        (
            &["/v/bin/cymatix", "launcher", "--headless"],
            Some(Launcher),
        ),
        (&["/v/bin/cymatix", "mcp", "lanes"], None),
        (&["/v/bin/cymatix-rs", "launcher"], Some(Launcher)),
        (&["/v/bin/cymatix-rs", "mcp", "serve"], Some(Mcp)),
        (&["/v/bin/cymatix-rs", "mcp", "lanes"], None),
        (&["/v/bin/cymatix-rs", "uninstall"], None),
        (
            &["/r/tools/native-otel/loki/loki", "-config.file=x"],
            Some(Telemetry),
        ),
        (&["/otel/loki"], None),
        (&["/v/bin/cymatix", "uninstall"], None),
        (&["cymatix-engine", "cli", "uninstall"], None),
        (
            &["cmd", "/c", "python", "-m", "cymatix_context.mcp_server"],
            None,
        ),
        (&["rg", app], None),
        (&["code.exe", "F:/Projects/cymatix-context"], None),
        (
            &["python", "-m", "pytest", "tests/test_cymatix_context.py"],
            None,
        ),
        (&["python", "-m"], None),
        (&["python"], None),
        (&[], None),
    ];
    for (line, kind) in cases {
        let line: Vec<String> = line.iter().map(|word| (*word).into()).collect();
        assert_eq!(classify(&line), *kind, "{line:?}");
    }
}

#[test]
fn a_process_belongs_to_who_started_it() {
    let home = Home::new();
    let own = home.places.roots.program.clone();
    let theirs = home.python("env", true);
    home.runs(5, &own, &["launcher"]);
    // A lane that runs the Python version.
    home.runs(
        6,
        &theirs,
        &["-m", "uvicorn", "cymatix_context._asgi:app", "--port=12"],
    );
    home.runs(7, &theirs, &["-m", "cymatix_context.mcp_server"]);
    home.runs(8, "python", &["-m", "cymatix_context.mcp_server"]);
    home.runs(9, home.at("editor"), &["x"]);
    let mut all = home.processes();
    all[1].parent = Some(5);
    // That an editor is above it says nothing.
    all[2].parent = Some(9);
    let owners = Owners {
        program: &own,
        is_desktop: false,
        home: &home.places.roots.home,
    };
    let owner = |found: &[Process]| {
        let owners = found.iter().map(|one| (one.pid, one.owner));
        owners.collect::<Vec<_>>()
    };
    let found = find(&all, 99, &[], &owners);
    let wanted = [
        (5, Owner::This),
        (6, Owner::This),
        (7, Owner::Other),
        (8, Owner::Unknown),
    ];
    assert_eq!(owner(&found), wanted);
    assert_eq!(found[1].port, Some(12));

    // On Windows the Python of an environment starts that of the system, which
    // may have a Cymatix of its own.
    let gone = home.python("gone", false);
    let app = ["-m", "uvicorn", "cymatix_context._asgi:app"];
    let before = home.processes().len();
    home.runs(20, &gone, &app);
    home.runs(21, &theirs, &app);
    home.runs(22, &theirs, &["-m", "cymatix_context.launcher"]);
    let mut pair = home.processes().split_off(before);
    (pair[1].parent, pair[2].parent) = (Some(20), Some(20));
    let wanted = [
        (20, Owner::Unknown),
        (21, Owner::Unknown),
        (22, Owner::Other),
    ];
    assert_eq!(owner(&find(&pair, 99, &[], &owners)), wanted);
    home.processes.lock().unwrap().truncate(before);

    // This command was started by the launcher; the numbers go in a circle.
    all[4].parent = Some(5);
    all[0].parent = Some(9);
    let found = find(&all, 9, &[(11442, 5), (12, 6), (13, 77), (14, 0)], &owners);
    assert_eq!(found[0].owner, Owner::Parent);
    assert_eq!(found[1].port, Some(12), "it is listed once");
    // Number 77 is no server of ours, so it is not believed.
    let others: Vec<_> = found[4..].iter().map(|one| (one.pid, one.port)).collect();
    assert_eq!(others, [(0, Some(13)), (0, Some(14))]);
    // A server that does not say its number is known by its port.
    let found = find(&all, 99, &[(12, 0)], &owners);
    assert_eq!(found.len(), 4);

    home.runs(10, &own, &["serve"]);
    let found = find(&home.processes(), 99, &[(11437, 0)], &owners);
    assert_eq!(found.last().unwrap().port, Some(11437), "the usual one");
    assert_eq!(found.len(), 5);
    // Or that of its settings, which its command line does not say.
    let found = find(&home.processes(), 99, &[(11500, 0)], &owners);
    assert_eq!(found.last().unwrap().port, Some(11500));
    assert_eq!(found.len(), 5);
    // With two of them it is not known which one answers.
    home.runs(11, &theirs, &["serve"]);
    home.runs(12, home.at("other/cymatix"), &["serve"]);
    let found = find(&home.processes(), 99, &[(11500, 0)], &owners);
    assert_eq!(found.last().unwrap().pid, 0);
}

#[test]
fn servers_are_looked_for_on_all_known_ports() {
    let mut home = Home::new();
    home.set("[[lanes]]\nname = 'a'\nport = 12001\ngenome_path = 'x/genome.db'\n");
    home.put(
        "home/.cymatix/launcher/state.json",
        r#"{"cymatix_port": 12002}"#,
    );
    home.put("home/.cymatix/launcher/bad-state.json", "[");
    for port in [11437, 12001, 12002, 12003] {
        home.ports.insert(port, 0);
    }
    let found = home.list();
    let items = of(&found, "process");
    let ports: Vec<_> = items
        .iter()
        .map(|item| item.process().unwrap().port)
        .collect();
    assert_eq!(ports, [Some(11437), Some(12001), Some(12002)]);
    assert!(items
        .iter()
        .all(|item| item.action == Action::Unchecked && item.is_blocking));
}

// -- Doing it ------------------------------------------------------------------------------

/// An administrator could end it, and the folders are not theirs.
#[test]
fn what_another_account_runs_is_left_alone() {
    let mut home = Home::new();
    furnish(&mut home);
    home.processes.lock().unwrap()[2].is_foreign = true;
    let found = home.list();
    let server = of(&found, "process")[2];
    assert_eq!(server.action, Action::Keep);
    assert!(server.reason.contains("another account"));
    assert_eq!(found.other_install, None);
    assert!(home.uninstall().0.is_complete());
    assert_eq!(
        home.log()[..3],
        ["stop launcher", "stop telemetry", "stop mcp"]
    );
}

/// One of everything.
fn furnish(home: &mut Home) -> HashMap<&'static str, PathBuf> {
    let own = home.places.roots.program.clone();
    home.runs(1, &own, &["mcp", "serve"]);
    home.runs(2, "/r/tools/native-otel/loki/loki", &[]);
    home.runs(3, &own, &["serve", "--port", "11442"]);
    home.runs(4, &own, &["launcher"]);
    let config = json!({"cymatix-context": entry(&own), "other": {"command": "x"}});
    let shortcut = home.put("desktop/Cymatix.lnk", "x");
    let target = own.to_string_lossy().into_owned();
    home.shortcuts = vec![(shortcut.clone(), Some(target))];
    home.keys.set("account-token", "t").unwrap();
    home.keys.set("account-email", "e").unwrap();
    home.keys.set("account-origin", "o").unwrap();
    HashMap::from([
        ("mcp", home.put("home/.cursor/mcp.json", &servers(config))),
        ("state", home.put("home/.cymatix/launcher/state.json", "{}")),
        (
            "plugins",
            home.put("data/cymatix/plugins/pro/plugin.json", "x"),
        ),
        (
            "telemetry",
            home.put("data/cymatix-context/observability/loki/x", "x"),
        ),
        ("shortcut", shortcut),
        ("store", home.put_store("work/genomes/main/genome.db")),
        ("vault", home.put("home/.cymatix/vault/n.md", "x")),
    ])
}

fn left(files: &HashMap<&'static str, PathBuf>) -> Vec<&'static str> {
    let there = files.iter().filter(|(_, path)| path.exists());
    let mut names: Vec<_> = there.map(|(name, _)| *name).collect();
    names.sort_unstable();
    names
}

#[test]
fn all_that_is_ours_goes_and_the_users_data_stays() {
    let mut home = Home::new();
    let files = furnish(&mut home);
    let (report, said) = home.uninstall();
    assert_eq!(report.failed, Vec::<String>::new());
    assert!(report.is_complete());
    assert_eq!(left(&files), ["mcp", "store", "vault"]);
    let config: Value = serde_json::from_slice(&std::fs::read(&files["mcp"]).unwrap()).unwrap();
    assert_eq!(config, json!({"mcpServers": {"other": {"command": "x"}}}));
    assert!(said.contains(".bak-"), "{said}");
    assert_eq!(home.keys.values.lock().unwrap().len(), 0);
    assert!(!said.contains("in your account"), "{said}");
    assert!(
        !home.places.launcher.exists(),
        "folders that are empty go, too"
    );
    assert!(!home.at("data/cymatix").exists() && !home.at("data/cymatix-context").exists());
    let steps = [
        "stop launcher",
        "stop server",
        "stop telemetry",
        "stop mcp",
        "sign out",
    ];
    assert_eq!(home.log(), steps);

    // Another time there is nothing to do.
    home.log.lock().unwrap().clear();
    let found = home.list();
    let is_work = |item: &&Item| [Action::Stop, Action::Remove].contains(&item.action);
    assert_eq!(found.items.iter().filter(is_work).count(), 0);
    assert!(home.uninstall().0.is_complete());
    assert_eq!(home.log(), Vec::<String>::new());
}

#[test]
fn the_steps_are_in_order() {
    let mut home = Home::new();
    home.delete_data = true;
    let files = furnish(&mut home);
    home.put(UNIT, "x");
    let (report, _) = home.uninstall();
    assert!(report.is_complete(), "{:?}", report.failed);
    assert_eq!(left(&files), ["mcp"]);
    let log = home.log();
    let begin = [
        "systemctl --user disable --now cymatix-launcher.service",
        "systemctl --user daemon-reload",
        "stop launcher",
    ];
    assert_eq!(log[..3], begin);
    let place = |part: &str| report.done.iter().position(|line| line.contains(part));
    let order = [
        "login service",
        "stopped launcher",
        "stopped mcp",
        "removed cymatix-context from",
        "shortcut",
        "1 plugin",
        "sign-in token",
        "telemetry data",
        "(launcher, lanes, shared)",
        "removed store",
        "removed vault",
    ];
    let places: Vec<_> = order.iter().map(|part| place(part)).collect();
    assert!(
        places.iter().all(Option::is_some) && places.is_sorted(),
        "{places:?}"
    );
}

#[test]
fn what_a_process_uses_that_does_not_end_is_left() {
    for (pid, safe) in [
        (3, vec!["mcp", "plugins", "state", "store", "vault"]),
        (4, vec!["mcp", "plugins", "state", "store", "vault"]),
        (2, vec!["mcp", "telemetry"]),
        (1, vec!["mcp"]),
    ] {
        let mut home = Home::new().scripted();
        home.delete_data = true;
        let files = furnish(&mut home);
        home.unstoppable = vec![pid];
        let (report, said) = home.uninstall();
        assert!(!report.is_complete());
        assert!(report
            .failed
            .iter()
            .any(|line| line.contains(&format!("pid {pid}"))));
        assert_eq!(left(&files), safe, "{pid}");
        // The program is needed for another try.
        assert!(home.places.roots.program.exists());
        assert!(said.contains("try again"), "{said}");
    }

    // The same for a server nobody knows, and for one that started this command.
    let mut home = Home::new();
    home.delete_data = true;
    let files = furnish(&mut home);
    home.processes.lock().unwrap().clear();
    home.ports.insert(11437, 0);
    assert!(!home.uninstall().0.is_complete());
    assert_eq!(left(&files), ["mcp", "plugins", "state", "store", "vault"]);
}

#[test]
fn a_chat_that_starts_it_again_is_noticed() {
    let mut home = Home::new();
    furnish(&mut home);
    home.processes.lock().unwrap().retain(|one| one.pid == 1);
    let mut again = home.processes()[0].clone();
    again.pid = 9;
    home.comes_back = Some((1, again));
    assert!(home.uninstall().0.is_complete());
    assert_eq!(home.log(), ["stop mcp", "stop mcp", "sign out"]);
}

#[test]
fn an_entry_that_cannot_be_cut_keeps_the_record() {
    let home = Home::new();
    let config = home.put(
        "project/.codex/config.toml",
        "mcp_servers = { cymatix-context = { command = \"cymatix\", args = [\"mcp\", \"serve\"] } }\n",
    );
    let wrote = entries::Wrote::Config(&config);
    entries::record(&home.places.roots, "codex", &wrote).unwrap();
    let (report, _) = home.uninstall();
    let shown = config.display().to_string();
    // It is taken out when the text can be changed safely, else it is said.
    match std::fs::read_to_string(&config)
        .unwrap()
        .contains("cymatix")
    {
        true => {
            assert!(report.failed.iter().any(|line| line.contains(&shown)));
            assert!(home.at("home/.cymatix/mcp_targets.json").exists());
        }
        false => assert!(report.is_complete()),
    }
}

#[test]
fn a_file_in_use_is_said_and_the_rest_goes() {
    let mut home = Home::new();
    let files = furnish(&mut home);
    let locked = home.put("data/cymatix-context/observability/grafana/locked.db", "x");
    #[cfg(windows)]
    let _open = {
        use std::os::windows::fs::OpenOptionsExt;
        // Nobody else may delete it.
        let open = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(1)
            .open(&locked);
        open.unwrap()
    };
    #[cfg(unix)]
    let rights = |mode| {
        use std::os::unix::fs::PermissionsExt;
        let folder = locked.parent().unwrap();
        std::fs::set_permissions(folder, std::fs::Permissions::from_mode(mode)).unwrap();
    };
    #[cfg(unix)]
    rights(0o500);
    let (report, _) = home.uninstall();
    #[cfg(unix)]
    rights(0o700);
    // An administrator may delete it all the same.
    if locked.exists() {
        assert!(!report.is_complete());
        assert!(
            report.failed.iter().any(|line| line.contains("locked.db")),
            "{:?}",
            report.failed
        );
        assert!(!files["telemetry"].exists() && !files["plugins"].exists());
    }
}

#[test]
fn links_are_deleted_as_links() {
    let home = Home::new();
    let precious = home.put("precious/data.txt", "x");
    home.put("data/cymatix-context/observability/a", "x");
    link(
        &home.places.telemetry.join("link"),
        precious.parent().unwrap(),
    );
    assert!(home.uninstall().0.is_complete());
    assert!(precious.exists() && !home.places.telemetry.exists());

    // One that came after the list was made.
    home.put("data/cymatix-context/observability/a", "x");
    let listed = home.list();
    std::fs::remove_dir_all(&home.places.telemetry).unwrap();
    link(&home.places.telemetry, precious.parent().unwrap());
    let report = execute(&listed, &|| home.list(), &home, &mut |_| {});
    assert!(precious.exists() && is_link(&home.places.telemetry));
    assert!(report
        .failed
        .iter()
        .any(|line| line.contains("is a link now")));
}

#[cfg(windows)]
#[test]
fn what_is_read_only_goes_too() {
    let home = Home::new();
    let file = home.put("data/cymatix-context/observability/a", "x");
    let mut rights = std::fs::metadata(&file).unwrap().permissions();
    rights.set_readonly(true);
    std::fs::set_permissions(&file, rights).unwrap();
    assert!(home.uninstall().0.is_complete());
    assert!(!file.exists());
}

#[test]
fn what_is_left_at_the_end_is_a_failure() {
    let home = Home::new();
    let full = Home::new();
    full.put("home/.cymatix/launcher/state.json", "{}");
    let report = execute(&home.list(), &|| full.list(), &home, &mut |_| {});
    assert!(!report.is_complete());
    assert!(report.failed[0].contains("still there: ~/.cymatix"));
}

#[test]
fn a_keyring_that_does_not_open_is_said() {
    let mut home = Home::new();
    home.keys.is_missing = true;
    let (report, _) = home.uninstall();
    assert!(report.is_complete() && report.unchecked.len() == 1);
    // Plugins are a sign that there may be a token, also once they are gone.
    home.put("data/cymatix/plugins/pro/plugin.json", "x");
    let (report, _) = home.uninstall();
    assert!(!report.is_complete() && !home.places.plugins.exists());

    // The service is asked to end the session; without an answer the token goes
    // all the same.
    let mut home = Home::new();
    home.keys.set("account-token", "t").unwrap();
    home.is_offline = true;
    let (report, said) = home.uninstall();
    assert!(
        report.is_complete() && said.contains("in your account"),
        "{said}"
    );
    assert_eq!(home.keys.values.lock().unwrap().len(), 0);

    let mut home = Home::new();
    home.keys.set("account-token", "t").unwrap();
    home.keys.is_locked = true;
    let (report, _) = home.uninstall();
    assert!(report.failed[0].contains("locked"));
}

#[test]
fn what_starts_at_login_is_switched_off_first() {
    let home = Home::new();
    let unit = home.put(UNIT, "x");
    assert!(home.uninstall().0.is_complete() && !unit.exists());

    let mut home = Home::new();
    let unit = home.put(UNIT, "x");
    home.fails_with = Some("bus error");
    let (report, _) = home.uninstall();
    assert!(!report.is_complete() && unit.exists());
    assert!(report.failed[0].contains("bus error"));

    // One that is not loaded cannot be unloaded.
    home.places.roots.platform = "darwin";
    std::fs::remove_file(unit).unwrap();
    let agent = home.put(AGENT, "x");
    home.log.lock().unwrap().clear();
    assert!(home.uninstall().0.is_complete() && !agent.exists());
    assert_eq!(
        home.log(),
        [format!("launchctl unload {}", agent.display())]
    );
}

#[test]
fn a_shortcut_goes_when_it_leads_to_us_or_nowhere() {
    let mut home = Home::new();
    let own = home.places.roots.program.to_string_lossy().into_owned();
    let other = home
        .put("other/start.bat", "x")
        .to_string_lossy()
        .into_owned();
    let gone = home.at("gone.bat").to_string_lossy().into_owned();
    let file = home.put("desktop/Cymatix.lnk", "x");
    for (target, wanted) in [
        (Some(own), Action::Remove),
        (Some(gone), Action::Remove),
        (Some(other), Action::Keep),
        (None, Action::Keep),
    ] {
        home.shortcuts = vec![(file.clone(), target)];
        assert_eq!(action(&home.list(), &file), Some(wanted));
    }
}

// -- The program itself -----------------------------------------------------------------------

#[test]
fn the_program_goes_last_and_completely() {
    let mut home = Home::new().scripted();
    let files = furnish(&mut home);
    let folder = home.places.scripted.clone();
    home.put(&format!("data/cymatix/bin/cymatix.old-1{EXE}"), "x");
    home.put("data/cymatix/bin/.install.aB3xyz/x", "x");
    let command = home.at("home/.local/bin/cymatix");
    #[cfg(unix)]
    link(&command, &home.places.roots.program.clone());
    let found = home.list();
    let last = found.items.last().unwrap();
    assert_eq!((last.kind, last.action), ("package", Action::Remove));
    assert_eq!(last.paths.len(), 4);
    let (report, _) = home.uninstall();
    assert!(report.is_complete(), "{:?}", report.failed);
    assert!(!folder.exists() && !home.at("data/cymatix").exists());
    assert!(!is_there(&command));
    assert_eq!(left(&files), ["mcp", "store", "vault"]);

    // The program had another name before its first release.
    let mut home = Home::new().scripted();
    let files = furnish(&mut home);
    let before = home.put(&format!("data/cymatix/bin/cymatix-rs{EXE}"), "x");
    home.put(&format!("data/cymatix/bin/cymatix-rs.old-1{EXE}"), "x");
    home.put("data/cymatix/bin/.cymatix-rs-install.json", "{}");
    let command = home.at("home/.local/bin/cymatix-rs");
    #[cfg(unix)]
    link(&command, &before);
    home.commands.insert("cymatix-rs", before);
    assert_eq!(home.list().other_install, None);
    assert!(home.uninstall().0.is_complete());
    assert!(!home.at("data/cymatix").exists() && !is_there(&command));
    assert_eq!(left(&files), ["mcp", "store", "vault"]);

    // What else is in its folder stays, and a command that is somebody else's.
    let home = Home::new().scripted();
    let mine = home.put("data/cymatix/bin/.installer/x", "x");
    let notes = home.put("data/cymatix/bin/cymatix.older-notes", "x");
    let command = home.put("home/.local/bin/cymatix", "x");
    assert!(home.uninstall().0.is_complete());
    assert!(mine.exists() && notes.exists() && command.exists());
    assert!(!home.places.roots.program.exists());
}

#[test]
fn on_windows_the_user_gets_a_command_for_the_program() {
    let mut home = Home::new().scripted();
    home.places.roots.platform = "win32";
    let folder = home.places.scripted.clone();
    home.path.lock().unwrap().push(folder.clone());
    let old = home.put(&format!("data/cymatix/bin/cymatix.old-1{EXE}"), "x");
    let (report, _) = home.uninstall();
    assert!(report.is_complete(), "{:?}", report.failed);
    assert_eq!(home.path.lock().unwrap().len(), 0);
    assert!(!old.exists() && home.places.roots.program.exists());
    let [last] = &report.manual[..] else {
        panic!("{:?}", report.manual)
    };
    let shown = folder.display();
    let command = format!("in PowerShell: Remove-Item -Recurse -Force -LiteralPath '{shown}'");
    assert_eq!(last.label, command);

    // Something else can be in the same folder.
    home.put("data/cymatix/bin/Notes.exe", "x");
    let label = home.list().items.last().unwrap().label.clone();
    assert!(!label.contains("-Recurse"), "{label}");
    assert!(
        label.contains(MARKER) && !label.contains("Notes.exe"),
        "{label}"
    );
}

#[test]
fn a_program_that_came_otherwise_goes_as_it_came() {
    let mut home = Home::new();
    home.put(&format!("own/python{EXE}"), "x");
    let python = home.at("own").join(format!("python{EXE}"));
    for (kind, how) in [
        (
            Kind::Pip,
            format!("{} -m pip uninstall cymatix-context", python.display()),
        ),
        (Kind::Pipx, "pipx uninstall cymatix-context".into()),
        (Kind::Uv, "uv tool uninstall cymatix-context".into()),
        (Kind::Desktop, "Delete the AppImage".into()),
        (Kind::Unknown, "Delete the program: ".into()),
    ] {
        home.kind = kind;
        let found = home.list();
        let last = found.items.last().unwrap();
        assert_eq!((last.kind, last.action), ("package", Action::Manual));
        assert!(last.label.contains(&how), "{kind:?}: {}", last.label);
    }
}

// -- The command --------------------------------------------------------------------------------

#[derive(Default)]
struct Script {
    /// `None`: nobody is there.
    answers: Option<Vec<Option<&'static str>>>,
    asked: Vec<String>,
    out: Vec<String>,
    err: Vec<String>,
    json: Option<Value>,
}

impl Talk for Script {
    fn say(&mut self, line: &str) {
        self.out.push(line.into());
    }

    fn complain(&mut self, line: &str) {
        self.err.push(line.into());
    }

    fn show(&mut self, report: &Value) {
        self.json = Some(report.clone());
    }

    fn ask(&mut self, question: &str) -> Option<String> {
        self.asked.push(question.into());
        let answers = self.answers.as_mut().expect("somebody is there");
        answers.remove(0).map(String::from)
    }

    fn has_somebody(&self) -> bool {
        self.answers.is_some()
    }
}

fn furnished() -> Home {
    let mut home = Home::new();
    let config = home.put("work/cymatix.toml", "");
    home.env
        .insert("CYMATIX_CONFIG", config.display().to_string());
    home.put("home/.cymatix/launcher/state.json", "{}");
    home.put("home/.cymatix/vault/n.md", "x");
    home.put_store("work/genomes/main/genome.db");
    home
}

fn type_in(home: &Home, options: &Options, answers: &[Option<&'static str>]) -> (u8, Script) {
    let mut talk = Script {
        answers: (!answers.is_empty()).then(|| answers.to_vec()),
        ..Script::default()
    };
    let env = |name: &str| home.env.get(name).cloned();
    let code = uninstall(options, &home.places, home, &env, &mut talk);
    (code, talk)
}

fn gone(home: &Home) -> Vec<&'static str> {
    let files = [
        ("state", "home/.cymatix/launcher/state.json"),
        ("store", "work/genomes/main/genome.db"),
        ("vault", "home/.cymatix/vault"),
    ];
    let gone = files.iter().filter(|(_, path)| !home.at(path).exists());
    gone.map(|(name, _)| *name).collect()
}

fn yes() -> Options {
    Options {
        yes: true,
        ..Options::default()
    }
}

#[test]
fn it_asks_before_it_does_anything() {
    let dry = Options {
        dry_run: true,
        ..Options::default()
    };
    let home = furnished();
    let (code, talk) = type_in(&home, &dry, &[]);
    assert_eq!((code, gone(&home)), (0, vec![]));
    assert!(talk.out.contains(&"Remove".into()));

    let (code, talk) = type_in(&home, &Options::default(), &[]);
    assert_eq!((code, gone(&home)), (2, vec![]));
    assert!(talk.err[0].contains("--yes"));
    for answer in [None, Some(""), Some("n"), Some("yep"), Some("delete")] {
        let (code, talk) = type_in(&home, &Options::default(), &[answer]);
        assert_eq!((code, gone(&home)), (1, vec![]), "{answer:?}");
        assert_eq!(talk.asked, ["Continue? [y/N] "]);
        assert!(talk.out.contains(&"Nothing changed.".into()));
    }
    for answer in ["y\n", "YES", " y "] {
        let home = furnished();
        let (code, _) = type_in(&home, &Options::default(), &[Some(answer)]);
        assert_eq!((code, gone(&home)), (0, vec!["state"]));
    }
}

#[test]
fn data_is_deleted_only_when_that_is_said_twice() {
    let all = |yes| Options {
        delete_data: true,
        yes,
        ..Options::default()
    };
    let home = furnished();
    for answer in [None, Some("yes"), Some(""), Some("DELETE")] {
        let (code, talk) = type_in(&home, &all(false), &[Some("y"), answer]);
        assert_eq!((code, gone(&home)), (1, vec![]), "{answer:?}");
        let question = "Type delete to permanently delete the data listed above: ";
        assert_eq!(talk.asked[1], question);
    }
    let (code, _) = type_in(&home, &all(false), &[Some("y"), Some("delete\n")]);
    assert_eq!((code, gone(&home)), (0, vec!["state", "store", "vault"]));
    let home = furnished();
    assert_eq!(type_in(&home, &yes(), &[]).0, 0);
    assert_eq!(gone(&home), ["state"], "--yes alone deletes no data");
    assert_eq!(type_in(&home, &all(true), &[]).0, 0);
    assert_eq!(gone(&home), ["state", "store", "vault"]);
}

#[test]
fn settings_that_cannot_be_read_name_no_store() {
    for text in ["not toml [", "[server]\nport = 'x'\n"] {
        let home = furnished();
        home.put("work/cymatix.toml", text);
        let options = Options {
            delete_data: true,
            ..yes()
        };
        let (code, talk) = type_in(&home, &options, &[]);
        assert_eq!((code, gone(&home)), (1, vec![]), "{text}");
        assert!(talk.err[0].contains("refused"));
        assert_eq!(type_in(&home, &yes(), &[]).0, 0);
        assert_eq!(gone(&home), ["state"]);
    }
}

#[test]
fn the_plan_is_easy_to_read() {
    let home = furnished();
    let own = home.places.roots.program.clone();
    home.runs(4120, &own, &["serve", "--port", "11442"]);
    for pid in [11, 12, 13] {
        home.runs(pid, &own, &["mcp", "serve"]);
    }
    let dry = Options {
        dry_run: true,
        ..Options::default()
    };
    let (_, talk) = type_in(&home, &dry, &[]);
    let lines = &talk.out;
    let heads = ["Stop", "Remove", "Keep", "Do yourself"];
    let found = lines.iter().filter(|line| heads.contains(&line.as_str()));
    assert!(found.eq(heads), "{lines:#?}");
    let has = |line: &str| assert!(lines.iter().any(|l| l == line), "{line}: {lines:#?}");
    has("  server       pid 4120, port 11442");
    has("  mcp          3 processes started by chat apps: pids 11, 12, 13");
    has("  vault        ~/.cymatix/vault, 1 B  (your data)");
    has("Stores created from other folders are not listed.");
    let store = lines
        .iter()
        .find(|line| line.starts_with("  store        "));
    assert!(store.is_some_and(|line| line.contains(" KB  (your data)")));

    home.put("apps/Cymatix/resources/engine/cymatix-engine", "x");
    let (_, talk) = type_in(&home, &dry, &[]);
    let text = talk.out.join("\n");
    assert!(text.contains("the desktop app is installed at"), "{text}");
}

#[test]
fn other_programs_get_json() {
    let home = furnished();
    let json = |dry_run, yes| Options {
        json: true,
        dry_run,
        yes,
        ..Options::default()
    };
    assert_eq!(type_in(&home, &json(false, false), &[]).0, 2);
    let (code, talk) = type_in(&home, &json(true, false), &[]);
    let told = talk.json.unwrap();
    assert_eq!((code, talk.out.len()), (0, 0));
    let fields = |value: &Value| {
        let fields = value.as_object().unwrap().keys();
        fields.cloned().collect::<Vec<_>>()
    };
    assert_eq!(fields(&told), ["items", "other_install"]);
    let wanted = [
        "kind", "label", "action", "paths", "size", "reason", "blocking",
    ];
    assert_eq!(fields(&told["items"][0]), wanted);
    let (code, talk) = type_in(&home, &json(false, true), &[]);
    let told = talk.json.unwrap();
    assert_eq!((code, &told["failed"]), (0, &json!([])));
    assert!(!told["done"].as_array().unwrap().is_empty() && talk.out.is_empty());
}

#[test]
fn a_named_project_is_looked_into() {
    let home = furnished();
    let program = home.places.roots.program.clone();
    let file = home.at("project/.mcp.json");
    let url = "http://127.0.0.1:11442";
    let edit = entries::edit(
        "claude-code",
        &file,
        "stable",
        url,
        &Program::default(),
        &home.places.roots,
    );
    edit.unwrap().write().unwrap();
    assert!(
        std::fs::read_to_string(&file).unwrap().contains("cymatix"),
        "{program:?}"
    );
    let options = Options {
        workspace: vec!["../project".into()],
        ..yes()
    };
    let (code, talk) = type_in(&home, &options, &[]);
    assert_eq!(code, 0);
    let config: Value = serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap();
    assert_eq!(config, json!({"mcpServers": {}}));
    assert!(talk
        .out
        .iter()
        .any(|line| line.contains("Restart your chat apps")));
}
