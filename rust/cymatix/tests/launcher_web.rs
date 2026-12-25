//! `cymatix-rs launcher` as the desktop app starts it, in a made-up home.

use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use cymatix::launcher::processes::{command_line, end, find};
use reqwest::blocking::{Client, RequestBuilder};
use serde_json::{json, Value};

const PROGRAM: &str = env!("CARGO_BIN_EXE_cymatix-rs");
const TOKEN: &str = "s3cret";

/// A launcher with a project and a home folder of its own. Whatever it leaves
/// running is ended with it.
struct Launcher {
    process: Child,
    url: String,
    folder: PathBuf,
    port: u16,
}

/// Below those the system gives to connections, which another test could get.
fn free_port() -> u16 {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let first = 20_000 + std::process::id() as usize * 40 % 12_000;
    loop {
        let port = (first + NEXT.fetch_add(1, Ordering::Relaxed)) as u16;
        if std::net::TcpStream::connect(("127.0.0.1", port)).is_err() {
            return port;
        }
    }
}

fn folder() -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let n = NEXT.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("cymatix-web-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("home")).unwrap();
    std::fs::write(dir.join("cymatix.toml"), "[trace]\nenabled = false\n").unwrap();
    dir
}

fn command(folder: &Path, args: &[&str]) -> Command {
    let mut command = program(folder);
    command.arg("launcher").args(args);
    command
}

/// The program in a home of its own.
fn program(folder: &Path) -> Command {
    let mut command = Command::new(PROGRAM);
    command.current_dir(folder);
    for (name, _) in std::env::vars().filter(|(name, _)| name.starts_with("CYMATIX_")) {
        command.env_remove(name);
    }
    for name in [
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_DATA_HOME",
    ] {
        command.env(name, folder.join("home"));
    }
    command.stdin(Stdio::null());
    command
}

impl Launcher {
    fn start(more: &[&str], env: &[(&str, String)]) -> Self {
        Self::start_in(folder(), more, env)
    }

    fn start_in(folder: PathBuf, more: &[&str], env: &[(&str, String)]) -> Self {
        let port = free_port();
        let port_text = port.to_string();
        let args = ["--headless", "--port", "0", "--cymatix-port", &port_text];
        let mut process = command(&folder, &[&args, more].concat())
            .env("CYMATIX_LAUNCHER_TOKEN", TOKEN)
            .envs(env.iter().map(|(name, value)| (name, value)))
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let mut line = String::new();
        let mut out = BufReader::new(process.stdout.take().unwrap());
        out.read_line(&mut line).unwrap();
        let ready = line.strip_prefix("CYMATIX_LAUNCHER_READY ").expect(&line);
        let ready: Value = serde_json::from_str(ready).unwrap();
        assert_eq!(ready["pid"], process.id());
        assert_eq!(ready["host"], "127.0.0.1");
        Self {
            url: format!("http://127.0.0.1:{}", ready["port"]),
            process,
            folder,
            port,
        }
    }

    fn request(&self, method: &str, path: &str) -> RequestBuilder {
        let http = Client::builder().no_proxy().build().unwrap();
        http.request(method.parse().unwrap(), format!("{}{path}", self.url))
    }

    fn ask(&self, method: &str, path: &str, body: Value) -> (u16, Value) {
        let request = self.request(method, path).bearer_auth(TOKEN);
        let reply = request.body(body.to_string()).send().unwrap();
        let status = reply.status().as_u16();
        (
            status,
            serde_json::from_slice(&reply.bytes().unwrap()).unwrap(),
        )
    }

    fn state(&self) -> Value {
        self.ask("GET", "/api/state", Value::Null).1
    }

    fn servers(&self) -> Vec<u32> {
        let port = self.port.to_string();
        let is_mine = |line: &[String]| {
            line.get(1).is_some_and(|word| word == "serve") && line.contains(&port)
        };
        find(is_mine).into_iter().map(|(pid, _)| pid).collect()
    }

    fn until(&self, what: &str, is_so: impl Fn(&Value) -> bool) {
        let started = Instant::now();
        while !is_so(&self.state()) {
            assert!(
                started.elapsed() < Duration::from_secs(20),
                "{what}: {:#}",
                self.state()
            );
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    fn has_ended(&mut self) -> bool {
        let started = Instant::now();
        while started.elapsed() < Duration::from_secs(20) {
            if self.process.try_wait().unwrap().is_some() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        false
    }
}

impl Drop for Launcher {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
        self.servers().into_iter().for_each(end);
        let _ = std::fs::remove_dir_all(&self.folder);
    }
}

fn path_of(state: &Value) -> String {
    let path = state["database"]["live"]["path"].as_str();
    path.unwrap_or_default().replace('\\', "/")
}

#[test]
fn only_this_computer_and_only_with_the_token() {
    let it = Launcher::start(&["--no-autostart"], &[]);
    let status = |request: RequestBuilder| request.send().unwrap().status().as_u16();
    for path in [
        "/",
        "/api/state",
        "/static/launcher.js",
        "/api/plugins",
        "/nowhere",
    ] {
        assert_eq!(status(it.request("GET", path)), 401, "{path}");
        assert_eq!(status(it.request("GET", path).bearer_auth("other")), 401);
    }
    let cookie = format!("x=y; cymatix_launcher_token={TOKEN}");
    assert_eq!(status(it.request("GET", "/").header("Cookie", cookie)), 200);

    let known = |method: &str, path: &str| it.request(method, path).bearer_auth(TOKEN);
    let port = it.url.rsplit_once(':').unwrap().1;
    for host in ["localhost", "[::1]", "127.0.0.1"] {
        let host = format!("{host}:{port}");
        assert_eq!(status(known("GET", "/api/lanes").header("Host", host)), 200);
    }
    // A name of another site that leads here, and a page of another site.
    let evil = known("GET", "/").header("Host", "evil.example");
    assert_eq!(status(evil), 403);
    let press = |origin: &str| {
        let request = known("POST", "/api/control/stop");
        status(request.header("Origin", origin))
    };
    assert_eq!(press("http://evil.example"), 403);
    assert_eq!(press("null"), 403);
    assert_eq!(
        press(&it.url),
        409,
        "nothing runs, but the request is let in"
    );
    let plugin = "/api/plugins/x/actions/y";
    assert_eq!(status(known("POST", plugin)), 403);
    assert_eq!(
        status(known("POST", plugin).header("X-Cymatix-Action", "1")),
        404
    );
    let settings = std::fs::read(it.folder.join("cymatix.toml")).unwrap();
    for action in [
        "account/signin/start",
        "account/signin/poll",
        "account/signin/cancel",
        "account/signout",
        "plugins/x/enable",
        "plugins/x/disable",
        "plugins/x/install",
        "plugins/x/update",
        "plugins/x/uninstall",
    ] {
        let path = format!("/api/plugin-manager/{action}");
        assert_eq!(status(known("POST", &path)), 403, "{action}");
        assert_eq!(status(it.request("POST", &path)), 401, "{action}");
    }
    let after = std::fs::read(it.folder.join("cymatix.toml")).unwrap();
    assert_eq!(after, settings);
}

#[test]
fn the_end_of_the_app_is_the_end_of_its_servers() {
    let mut it = Launcher::start(&[], &[]);
    let servers = it.servers();
    assert_eq!(servers.len(), 1);
    #[cfg(target_os = "linux")]
    {
        let env = std::fs::read(format!("/proc/{}/environ", servers[0])).unwrap();
        assert!(!String::from_utf8_lossy(&env).contains(TOKEN));
    }
    let (status, done) = it.ask("POST", "/api/shutdown", Value::Null);
    assert_eq!((status, &done["stopped"]), (200, &json!(["stable"])));
    assert!(it.has_ended());
    assert!(command_line(servers[0]).is_none());
}

#[test]
fn a_killed_app_takes_the_launcher_with_it() {
    // Anything that runs for a while stands in for the app.
    let app_folder = folder();
    let mut app = Command::new(PROGRAM)
        .args(["mcp", "serve"])
        .env("HOME", &app_folder)
        .env("USERPROFILE", &app_folder)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let parent = ("CYMATIX_DESKTOP_PARENT_PID", app.id().to_string());
    let mut it = Launcher::start(&[], &[parent]);
    assert_eq!(it.servers().len(), 1);
    std::thread::sleep(Duration::from_secs(1));
    assert!(it.process.try_wait().unwrap().is_none());
    app.kill().unwrap();
    app.wait().unwrap();
    assert!(it.has_ended());
    assert!(it.servers().is_empty());
    let _ = std::fs::remove_dir_all(app_folder);
}

#[test]
fn stores_are_made_chosen_and_frozen() {
    let it = Launcher::start(&[], &[]);
    let main = "genomes/main/genome.db";
    it.until("the first store", |state| path_of(state).ends_with(main));
    let server = it.servers();

    let new = it.folder.join("genomes/new/one.db");
    let (status, _) = it.ask("POST", "/api/genome/create", json!({"path": new}));
    assert_eq!(status, 202);
    it.until("the new store", |state| {
        path_of(state).ends_with("new/one.db")
    });
    assert_ne!(it.servers(), server);
    let choice = it
        .folder
        .join("home/.cymatix/launcher/selected_genome.json");
    let choice: Value = serde_json::from_slice(&std::fs::read(choice).unwrap()).unwrap();
    assert!(choice["genome_path"].as_str().unwrap().ends_with("one.db"));

    // A store that is used is served anew with its settings.
    let freeze = json!({"path": new, "frozen": true});
    let (status, done) = it.ask("POST", "/api/genome/settings", freeze);
    assert_eq!((status, &done["restarting"]), (202, &json!(true)));
    let add = || {
        let http = Client::builder().no_proxy().build().unwrap();
        let request = http.post(format!("http://127.0.0.1:{}/ingest", it.port));
        let request = request.header("Content-Type", "application/json");
        let sent = request
            .body(json!({"content": "some text"}).to_string())
            .send();
        sent.map_or(0, |reply| reply.status().as_u16())
    };
    let started = Instant::now();
    while add() != 409 {
        assert!(
            started.elapsed() < Duration::from_secs(20),
            "it still takes documents"
        );
        std::thread::sleep(Duration::from_millis(100));
    }
    // One that is not used needs no new server.
    let first = it.folder.join(main);
    let (status, _) = it.ask(
        "POST",
        "/api/genome/settings",
        json!({"path": first, "frozen": true}),
    );
    assert_eq!(status, 200);
    let (status, _) = it.ask("POST", "/api/genome/select", json!({"path": "nowhere.db"}));
    assert_eq!(status, 404);
}

#[test]
fn what_it_cannot_do_is_said_at_once() {
    let folder = folder();
    let taken = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = taken.local_addr().unwrap().port().to_string();
    for (args, code, word) in [
        (
            vec!["--headless", "--host", "0.0.0.0", "--port", "0"],
            1,
            "only for this computer",
        ),
        (vec!["--headless", "--port", &port], 1, "cannot listen"),
        (vec!["--tray"], 2, "desktop app"),
        (vec!["--native"], 2, "desktop app"),
    ] {
        let mut child = command(&folder, &args)
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let mut said = String::new();
        child
            .stderr
            .take()
            .unwrap()
            .read_to_string(&mut said)
            .unwrap();
        assert_eq!(child.wait().unwrap().code(), Some(code), "{args:?}: {said}");
        assert!(said.contains(word), "{args:?}: {said}");
    }
    let _ = std::fs::remove_dir_all(folder);
}

// -- Plugins -------------------------------------------------------------------

/// A project with `tests/programs/plugin.rs` and one for the Python version.
fn with_plugin(provides: &[&str]) -> PathBuf {
    let folder = folder();
    let dir = folder.join("plugins/demo");
    std::fs::create_dir_all(&dir).unwrap();
    let program = if cfg!(windows) { "demo.exe" } else { "demo" };
    let built = format!("demo-plugin{}", std::env::consts::EXE_SUFFIX);
    let built = Path::new(PROGRAM).with_file_name("examples").join(built);
    std::fs::copy(built, dir.join(program)).expect("cargo build --examples");
    let mut programs = serde_json::Map::new();
    for os in ["windows", "linux", "macos"] {
        for cpu in ["x64", "arm64"] {
            programs.insert(format!("{os}-{cpu}"), program.into());
        }
    }
    let manifest = json!({
        "protocol": 1, "name": "demo", "version": "2.5", "publisher": "tests",
        "requires_core": ">=0", "programs": programs, "provides": provides, "files": {},
    });
    std::fs::write(dir.join("plugin.json"), manifest.to_string()).unwrap();
    let old = folder.join("plugins/old");
    std::fs::create_dir_all(&old).unwrap();
    std::fs::write(
        old.join("plugin.json"),
        r#"{"name": "old", "entry": "x:y"}"#,
    )
    .unwrap();
    let settings = "[trace]\nenabled = false\n[plugins]\ndir = 'plugins'\n";
    std::fs::write(folder.join("cymatix.toml"), settings).unwrap();
    folder
}

/// The settings are named by their full path, as only then may they lead to
/// unsigned plugins.
fn unsigned(folder: &Path) -> [(&'static str, String); 2] {
    let config = folder.join("cymatix.toml");
    [
        ("CYMATIX_ALLOW_UNSIGNED_PLUGINS", "1".into()),
        ("CYMATIX_CONFIG", config.to_string_lossy().into_owned()),
    ]
}

#[test]
fn a_plugin_is_shown_and_its_buttons_work() {
    let folder = with_plugin(&["status", "menu", "action", "panels", "pages"]);
    let env = unsigned(&folder);
    let it = Launcher::start_in(folder, &["--no-autostart"], &env);
    let page = || {
        let request = it.request("GET", "/api/state/panels").bearer_auth(TOKEN);
        request.send().unwrap().text().unwrap()
    };
    let started = Instant::now();
    while !page().contains("plugin-demo-main") {
        assert!(started.elapsed() < Duration::from_secs(20), "{}", page());
        std::thread::sleep(Duration::from_millis(100));
    }
    let html = page();
    // Everything a plugin says is text; nothing of it is HTML.
    assert!(html.contains("&lt;b&gt;bold&lt;/b&gt;") && !html.contains("<b>bold"));
    assert!(html.contains("data-plugin-action=\"press\""));
    assert!(html.contains("data-confirm=\"Sure?\""));
    assert!(html.contains("src=\"data:image/png;base64,iVBORw0KGgo=\""));
    assert!(html.contains("href=\"https://example.org/\""));
    for bad in ["javascript:", "http://plain", "image/svg", "onerror"] {
        assert!(!html.contains(bad), "{bad}: {html}");
    }

    let (_, all) = it.ask("GET", "/api/plugins", Value::Null);
    let [demo, old] = &all["plugins"].as_array().unwrap()[..] else {
        panic!("{all}");
    };
    assert_eq!(
        (&demo["status"], &demo["version"]),
        (&json!("loaded"), &json!("2.5"))
    );
    assert_eq!(
        demo["status_info"],
        json!({"level": "warn", "text": "pressed 0"})
    );
    assert_eq!(demo["menu"][0]["id"], "press");
    assert_eq!(
        (&old["status"], &old["reason"]),
        (&json!("skipped"), &json!("needs a new version"))
    );

    let press = |id: &str| {
        let path = format!("/api/plugins/demo/actions/{id}");
        let request = it
            .request("POST", &path)
            .bearer_auth(TOKEN)
            .header("X-Cymatix-Action", "1");
        let reply = request.send().unwrap();
        (
            reply.status().as_u16(),
            serde_json::from_slice::<Value>(&reply.bytes().unwrap()).unwrap(),
        )
    };
    assert_eq!(
        press("press").1,
        json!({"ok": true, "result": {"message": "thanks", "show": "plugin-demo-main"}})
    );
    let (_, all) = it.ask("GET", "/api/plugins", Value::Null);
    assert_eq!(all["plugins"][0]["status_info"]["text"], "pressed 1");
    assert_eq!(press("nothing").0, 502);

    // Its pages can do nothing with the dashboard they lie beside.
    let page = it
        .request("GET", "/plugins/demo/a/b?c=d")
        .bearer_auth(TOKEN)
        .send()
        .unwrap();
    assert_eq!(page.status(), 201);
    assert_eq!(
        page.headers()["content-security-policy"],
        "sandbox allow-forms allow-scripts"
    );
    let said = page.text().unwrap();
    assert!(
        said.contains("/a/b") && said.contains("c=d") && !said.contains(TOKEN),
        "{said}"
    );
    let (status, _) = it.ask("GET", "/plugins/other/x", Value::Null);
    assert_eq!(status, 404);
}

#[test]
fn the_plugins_page_works_without_a_keyring() {
    let folder = with_plugin(&["panels"]);
    let mut env = unsigned(&folder).to_vec();
    env.push(("CYMATIX_NO_KEYRING", "1".into()));
    let mut listed = program(&folder);
    listed.args(["plugins", "list"]).envs(env.iter().cloned());
    let listed = String::from_utf8(listed.output().unwrap().stdout).unwrap();
    let lines: Vec<&str> = listed.lines().collect();
    assert_eq!(lines[0].split_whitespace().last(), Some("status"));
    assert!(
        lines[1].starts_with("demo") && lines[1].ends_with("loaded"),
        "{listed}"
    );
    assert!(
        lines[2].contains("skipped (needs a new version)"),
        "{listed}"
    );

    let it = Launcher::start_in(folder, &["--no-autostart"], &env);
    let act = |what: &str| {
        let path = format!("/api/plugin-manager/{what}");
        let request = it.request("POST", &path).bearer_auth(TOKEN);
        let reply = request.header("X-Cymatix-Action", "1").send().unwrap();
        let status = reply.status().as_u16();
        let body: Value = serde_json::from_slice(&reply.bytes().unwrap()).unwrap();
        (status, body)
    };
    let state = || it.ask("GET", "/api/plugin-manager/state", Value::Null).1;
    let started = Instant::now();
    while state()["installed"][0]["panels"] == json!([]) {
        assert!(started.elapsed() < Duration::from_secs(20), "{:#}", state());
        std::thread::sleep(Duration::from_millis(100));
    }
    let now = state();
    assert_eq!(now["installed"][1]["reason"], "needs a new version");
    assert_eq!(now["account"]["keyring"], false);
    assert_eq!(now["account_base"], "https://cymatix.tech");
    let (status, said) = act("account/signin/start");
    assert_eq!(
        (status, &said["error"]),
        (503, &json!("keyring_unavailable"))
    );

    let (status, done) = act("plugins/demo/disable");
    assert_eq!((status, &done["restart_required"]), (200, &json!(true)));
    let settings = std::fs::read_to_string(it.folder.join("cymatix.toml")).unwrap();
    assert!(settings.contains("disabled = [\"demo\"]"), "{settings}");
    // It runs, so its program is in use until it is ended.
    assert_eq!(act("plugins/demo/uninstall").0, 200);
    assert!(!it.folder.join("plugins/demo").exists());
    assert_eq!(act("plugins/demo/dance").0, 404);
    let page = it.request("GET", "/").bearer_auth(TOKEN).send().unwrap();
    let page = page.text().unwrap();
    assert!(page.contains("data-tab=\"plugins\"") && page.contains("id=\"plugins-view\""));
}

/// Something of the Support tab.
fn support(it: &Launcher, what: &str, body: &Value) -> (u16, Value) {
    press(it, &format!("/api/support/{what}"), body)
}

fn press(it: &Launcher, path: &str, body: &Value) -> (u16, Value) {
    let request = it.request("POST", path).bearer_auth(TOKEN);
    let request = request.header("X-Cymatix-Action", "1");
    let reply = request.body(body.to_string()).send().unwrap();
    let status = reply.status().as_u16();
    (
        status,
        serde_json::from_slice(&reply.bytes().unwrap()).unwrap(),
    )
}

#[test]
fn a_report_can_be_made_in_the_dashboard() {
    let it = Launcher::start(&[], &[]);
    it.until("the server", |state| state["cymatix"]["running"] == true);
    assert_eq!(it.ask("POST", "/api/support/report", json!({})).0, 403);
    let (status, made) = support(&it, "report", &json!({"packet_id": " "}));
    assert_eq!((status, &made["private"]), (200, &json!(false)), "{made}");
    let name = made["file_name"].as_str().unwrap();
    assert!(name.starts_with("cymatix-report-2") && name.ends_with(".json"));
    let text = made["text"].as_str().unwrap();
    let folder = it.folder.file_name().unwrap().to_str().unwrap();
    assert!(!text.contains(folder), "it has a path");
    let report: Value = serde_json::from_str(text).unwrap();
    assert_eq!(report["report"]["private"], false);
    assert_eq!(report["server"]["asked"], true, "{}", report["server"]);
    let files = std::fs::read_dir(&it.folder).unwrap().flatten();
    let mut names = files.map(|file| file.file_name().into_string().unwrap());
    assert!(names.all(|name| !name.contains("report")), "it writes none");

    // A question must not be left out in silence.
    let asked = json!({"question": "Where is the zebra?"});
    assert_eq!(support(&it, "report", &asked).0, 400);
    let asked = json!({"question": "Where is the zebra?", "private": true});
    let (status, made) = support(&it, "report", &asked);
    assert_eq!((status, &made["private"]), (200, &json!(true)), "{made}");
    assert!(made["file_name"].as_str().unwrap().contains("PRIVATE"));
    assert!(made["text"].as_str().unwrap().contains("zebra"));
    let long = json!({"question": "x".repeat(300_000), "private": true});
    assert_eq!(support(&it, "report", &long).0, 400);
}

/// Without a token of its own the launcher does not know who asks. It must not
/// lend them the rights that the server asks for.
#[test]
fn who_cannot_ask_the_server_gets_no_help_from_the_dashboard() {
    for (sign_in, has_token, is_let) in [
        ("admin_token = 'x'", false, false),
        ("require_auth = true", false, false),
        ("admin_token = 'x'", true, true),
        ("", false, true),
        // A plugin that signs people in.
        ("guard", false, false),
        ("guard", true, true),
    ] {
        let folder = folder();
        let mut settings = format!("[trace]\nenabled = false\n[server]\n{sign_in}\n");
        if sign_in == "guard" {
            settings = "[trace]\nenabled = false\n[plugins]\ndir = 'plugins'\n".into();
            let guard = folder.join("plugins/guard");
            std::fs::create_dir_all(&guard).unwrap();
            let manifest = r#"{"protocol": 1, "provides": ["authenticate"]}"#;
            std::fs::write(guard.join("plugin.json"), manifest).unwrap();
        }
        std::fs::write(folder.join("cymatix.toml"), &settings).unwrap();
        let token = if has_token { TOKEN } else { "" };
        let env = [
            ("CYMATIX_LAUNCHER_TOKEN", token.to_string()),
            ("CYMATIX_NO_KEYRING", "1".into()),
        ];
        let it = Launcher::start_in(folder, &["--no-autostart"], &env);
        let private = support(&it, "report", &json!({"private": true}));
        let switched = support(&it, "trace", &json!({"to": "full"}));
        let wanted = if is_let { 200 } else { 403 };
        assert_eq!(
            (private.0, switched.0),
            (wanted, wanted),
            "{sign_in}: {private:?}"
        );
        let now = std::fs::read_to_string(it.folder.join("cymatix.toml")).unwrap();
        assert_eq!(now != settings, is_let, "{now}");
        if !is_let {
            assert!(private.1["message"]
                .as_str()
                .unwrap()
                .contains("cymatix-rs report"));
        }
        // Or they could switch off the plugin that asks for sign-in.
        for action in ["disable", "uninstall", "install", "enable"] {
            let path = format!("/api/plugin-manager/plugins/guard/{action}");
            let status = press(&it, &path, &json!({})).0;
            assert_eq!(status == 403, !is_let, "{sign_in} {action}: {status}");
        }
        for action in ["signin/start", "signin/poll", "signin/cancel", "signout"] {
            let path = format!("/api/plugin-manager/account/{action}");
            let status = press(&it, &path, &json!({})).0;
            assert_eq!(status == 403, !is_let, "{sign_in} {action}: {status}");
        }
        // What anybody may read is no secret.
        assert_eq!(support(&it, "report", &json!({})).0, 200);
    }
}

#[test]
fn whether_the_server_asks_for_sign_in_is_looked_up_each_time() {
    let folder = folder();
    let start = "[trace]\nenabled = false\n[plugins]\ndir = 'plugins'\n";
    std::fs::write(folder.join("cymatix.toml"), start).unwrap();
    let env = [("CYMATIX_LAUNCHER_TOKEN", String::new())];
    let it = Launcher::start_in(folder, &["--no-autostart"], &env);
    let status = || support(&it, "report", &json!({"private": true})).0;
    assert_eq!(status(), 200);
    let settings = it.folder.join("cymatix.toml");
    for later in [
        "[server]\nadmin_token = 'x'\n",
        "[plugins]\nrequired = ['guard']\n",
        "[plugins\n",
    ] {
        std::fs::write(&settings, later).unwrap();
        assert_eq!(status(), 403, "{later}");
    }
    // A folder that cannot be read may hold one.
    std::fs::write(&settings, start).unwrap();
    std::fs::write(it.folder.join("plugins"), "no folder").unwrap();
    assert_eq!(status(), 403);
    std::fs::remove_file(it.folder.join("plugins")).unwrap();
    assert_eq!(status(), 200);
    let guard = it.folder.join("plugins/guard");
    std::fs::create_dir_all(&guard).unwrap();
    std::fs::write(guard.join("plugin.json"), r#"{"provides": ["audit"]}"#).unwrap();
    assert_eq!(status(), 403);
}

#[test]
fn the_trace_is_switched_in_the_dashboard() {
    let it = Launcher::start(&[], &[]);
    let trace = || it.ask("GET", "/api/support/trace", Value::Null).1;
    let started = Instant::now();
    while !trace()["server"].is_object() {
        assert!(started.elapsed() < Duration::from_secs(20), "{}", trace());
        std::thread::sleep(Duration::from_millis(100));
    }
    assert_eq!(
        (&trace()["recording"], &trace()["server"]["recording"]),
        (&json!(false), &json!(false))
    );
    assert_eq!(
        it.ask("POST", "/api/support/trace", json!({"to": "on"})).0,
        403
    );
    assert_eq!(support(&it, "trace", &json!({"to": "loud"})).0, 400);
    for (to, recording, level) in [
        ("on", true, "metadata"),
        ("full", true, "full"),
        ("off", false, "full"),
    ] {
        let (status, done) = support(&it, "trace", &json!({ "to": to }));
        assert_eq!(
            (status, &done["server"]),
            (200, &json!("The running server follows.")),
            "{done}"
        );
        let now = trace();
        assert_eq!(
            (&now["recording"], &now["server"]["recording"]),
            (&json!(recording), &json!(recording))
        );
        assert_eq!(now["level"], level, "{to}");
    }
    let page = it.request("GET", "/").bearer_auth(TOKEN).send().unwrap();
    let page = page.text().unwrap();
    assert!(page.contains("data-tab=\"support\"") && page.contains("/static/support.js"));
}

#[test]
fn a_plugin_ends_with_the_launcher() {
    let folder = with_plugin(&["status"]);
    let env = unsigned(&folder);
    let mut it = Launcher::start_in(folder, &["--no-autostart"], &env);
    let pid = || it.ask("GET", "/api/plugins", Value::Null).1["services"][0]["pid"].as_u64();
    let started = Instant::now();
    while pid().is_none() {
        assert!(started.elapsed() < Duration::from_secs(20));
        std::thread::sleep(Duration::from_millis(100));
    }
    let pid = pid().unwrap() as u32;
    assert!(command_line(pid).is_some());
    it.ask("POST", "/api/shutdown", Value::Null);
    assert!(it.has_ended());
    assert!(command_line(pid).is_none());
}

#[test]
fn a_plugin_can_be_a_command() {
    let folder = with_plugin(&["command"]);
    let run_with = |args: &[&str], allows: &str, config: Option<&Path>| {
        let mut command = Command::new(PROGRAM);
        command
            .args(args)
            .current_dir(&folder)
            .env_remove("CYMATIX_CONFIG")
            .envs(config.map(|path| ("CYMATIX_CONFIG", path)))
            .env("CYMATIX_ALLOW_UNSIGNED_PLUGINS", allows);
        for name in [
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "XDG_DATA_HOME",
        ] {
            command.env(name, folder.join("home"));
        }
        let done = command.output().unwrap();
        let text = |bytes| String::from_utf8_lossy(bytes).into_owned();
        (done.status.code(), text(&done.stdout), text(&done.stderr))
    };
    let run =
        |args: &[&str], allows: &str| run_with(args, allows, Some(&folder.join("cymatix.toml")));
    let (code, out, errors) = run(&["demo", "a b", "--version"], "1");
    assert_eq!(
        (code, out.trim()),
        (Some(4), "said a b|--version"),
        "{errors}"
    );
    let (code, _, errors) = run(&["demo", "x"], "0");
    assert_eq!(code, Some(2));
    assert!(errors.contains("unsigned"), "{errors}");
    // The settings of whatever project this is may not lead to one.
    for config in [None, Some(Path::new("cymatix.toml"))] {
        let (code, _, errors) = run_with(&["demo", "x"], "1", config);
        assert_eq!(code, Some(2), "{config:?}");
        assert!(errors.contains("unsigned"), "{errors}");
    }
    // Settings from elsewhere mean a folder beside them, not one that this
    // project has under the same name.
    let elsewhere = folder.join("home/cymatix.toml");
    std::fs::copy(folder.join("cymatix.toml"), &elsewhere).unwrap();
    let (code, _, errors) = run_with(&["demo", "x"], "1", Some(&elsewhere));
    assert_eq!(code, Some(2));
    assert!(errors.contains("unrecognized subcommand"), "{errors}");
    let (code, _, errors) = run(&["qerry"], "1");
    assert_eq!(code, Some(2));
    assert!(
        errors.contains("unrecognized subcommand") && errors.contains("query"),
        "{errors}"
    );
    let _ = std::fs::remove_dir_all(folder);
}
