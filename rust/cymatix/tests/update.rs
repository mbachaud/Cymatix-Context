//! `update`, from a made-up release server and with programs that stand in for
//! releases. Nothing of the real computer is touched.

use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU16, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use cymatix::lifecycle::release::{Source, MANIFEST, SIGNATURE};
use cymatix::lifecycle::update::{kind, update, Done, Kind, Setup, Wanted, MARKER};
use cymatix_plugins::{system, Key};
use ed25519_dalek::{Signer, SigningKey};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const EXE: &str = std::env::consts::EXE_SUFFIX;

fn signer() -> SigningKey {
    SigningKey::from_bytes(&[7; 32])
}

fn program(name: &str) -> Vec<u8> {
    let own = Path::new(env!("CARGO_BIN_EXE_cymatix"));
    let built = own.with_file_name("examples").join(format!("{name}{EXE}"));
    std::fs::read(built).expect("cargo build --examples")
}

/// The archive of a release for this computer, and its name.
fn archive(version: &str, program: &[u8]) -> (String, Vec<u8>) {
    let folder = format!("cymatix-{version}-{}", system());
    let inside = format!("{folder}/cymatix{EXE}");
    if cfg!(windows) {
        let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
        for (name, bytes) in [(format!("{folder}/LICENSE"), &b"x"[..]), (inside, program)] {
            let options = zip::write::SimpleFileOptions::default();
            zip.start_file(name, options).unwrap();
            zip.write_all(bytes).unwrap();
        }
        return (format!("{folder}.zip"), zip.finish().unwrap().into_inner());
    }
    let gz = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
    let mut tar = tar::Builder::new(gz);
    for (name, bytes) in [(format!("{folder}/LICENSE"), &b"x"[..]), (inside, program)] {
        let mut header = tar::Header::new_gnu();
        header.set_size(bytes.len() as u64);
        header.set_mode(0o755);
        tar.append_data(&mut header, name, bytes).unwrap();
    }
    let bytes = tar.into_inner().unwrap().finish().unwrap();
    (format!("{folder}.tar.gz"), bytes)
}

// -- The release server --------------------------------------------------------

/// What is in it, and how much of that is really sent.
type File = (Vec<u8>, Option<usize>);

#[derive(Clone, Default)]
struct Releases {
    /// By path.
    files: Arc<Mutex<BTreeMap<String, File>>>,
    asked: Arc<Mutex<Vec<String>>>,
}

impl Releases {
    fn start() -> (Self, String) {
        let this = Self::default();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let inner = this.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut lines = BufReader::new(stream.try_clone().unwrap()).lines();
                let first = lines.next().unwrap().unwrap();
                while lines
                    .next()
                    .is_some_and(|line| line.is_ok_and(|l| !l.is_empty()))
                {}
                let path = first.split(' ').nth(1).unwrap().to_string();
                inner.asked.lock().unwrap().push(path.clone());
                let found = inner.files.lock().unwrap().get(&path).cloned();
                let (status, body, sent) = match found {
                    Some((body, sent)) => (200, body, sent),
                    None => (404, Vec::new(), None),
                };
                let _ = write!(
                    stream,
                    "HTTP/1.1 {status} X\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(&body[..sent.unwrap_or(body.len())]);
            }
        });
        (this, url)
    }

    fn put(&self, path: &str, body: Vec<u8>) {
        self.files.lock().unwrap().insert(path.into(), (body, None));
    }

    /// A release as the workflow makes it, with these changes to the manifest.
    fn publish(&self, version: &str, program: &[u8], changes: Value) {
        let (name, bytes) = archive(version, program);
        let hash: String = Sha256::digest(&bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        let mut manifest = json!({
            "format": 1, "version": version,
            "archives": {system(): {"file": name, "sha256": hash, "size": bytes.len()}},
        });
        for (name, value) in changes.as_object().unwrap() {
            manifest[name] = value.clone();
        }
        let manifest = manifest.to_string().into_bytes();
        let signature = signer().sign(&manifest).to_bytes().to_vec();
        for at in [
            "/latest/download".to_string(),
            format!("/download/v{version}"),
        ] {
            self.put(&format!("{at}/{MANIFEST}"), manifest.clone());
            self.put(&format!("{at}/{SIGNATURE}"), signature.clone());
            self.put(&format!("{at}/{name}"), bytes.clone());
        }
    }
}

// -- The computer --------------------------------------------------------------

struct Place {
    dir: PathBuf,
    program: PathBuf,
    releases: Releases,
    source: Source,
    said: Mutex<Vec<String>>,
    children: Mutex<Vec<Child>>,
}

/// Below those the system gives to connections, which another test could get.
fn free_port() -> u16 {
    static NEXT: AtomicU16 = AtomicU16::new(0);
    let first = 20_000 + (std::process::id() * 20 % 12_000) as u16;
    loop {
        let port = first + NEXT.fetch_add(1, Ordering::Relaxed);
        if std::net::TcpStream::connect(("127.0.0.1", port)).is_err() {
            return port;
        }
    }
}

impl Place {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("cymatix-update-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("bin")).unwrap();
        let dir = dir.canonicalize().unwrap();
        // Not in the `\\?\` form.
        let dir = PathBuf::from(dir.to_string_lossy().trim_start_matches(r"\\?\"));
        let path = dir.join("bin").join(format!("cymatix{EXE}"));
        std::fs::write(&path, program("release-old")).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        std::fs::write(dir.join("bin").join(MARKER), "{}").unwrap();
        let (releases, base) = Releases::start();
        Self {
            dir,
            program: path,
            releases,
            source: Source {
                base,
                keys: vec![Key(signer().verifying_key().to_bytes())],
            },
            said: Mutex::default(),
            children: Mutex::default(),
        }
    }

    fn update(&self, wanted: &Wanted) -> Result<Done, String> {
        self.update_with(wanted, u64::MAX, true)
    }

    fn update_with(&self, wanted: &Wanted, free: u64, agrees: bool) -> Result<Done, String> {
        update(
            wanted,
            &Setup {
                program: &self.program,
                current: "0.0.1",
                source: &self.source,
                logs: &self.dir.join("logs"),
                free: &|_| Some(free),
                say: &|line| self.said.lock().unwrap().push(line.into()),
                agrees: &|| agrees,
                patience: Duration::from_secs(10),
            },
        )
    }

    fn said(&self) -> String {
        self.said.lock().unwrap().join("\n")
    }

    fn version(&self) -> String {
        let done = Command::new(&self.program).arg("--version").output();
        String::from_utf8(done.unwrap().stdout)
            .unwrap()
            .trim()
            .into()
    }

    /// The names beside the program.
    fn beside(&self) -> Vec<String> {
        let files = std::fs::read_dir(self.dir.join("bin")).unwrap().flatten();
        let mut names: Vec<String> = files
            .map(|file| file.file_name().into_string().unwrap())
            .filter(|name| name != MARKER)
            .collect();
        names.sort();
        names
    }

    fn run(&self, args: &[&str]) -> u32 {
        let child = Command::new(&self.program)
            .args(args)
            .current_dir(&self.dir)
            .env("RELEASE_TEST", "kept")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let pid = child.id();
        self.children.lock().unwrap().push(child);
        pid
    }

    fn serve(&self) -> u16 {
        let port = free_port();
        self.run(&["serve", "--port", &port.to_string()]);
        wait_for(port);
        port
    }

    fn unchanged(&self) {
        assert_eq!(self.version(), "cymatix 0.0.1");
        assert_eq!(self.beside(), [format!("cymatix{EXE}")]);
    }
}

fn wait_for(port: u16) {
    let started = Instant::now();
    while health(port).is_null() {
        assert!(started.elapsed() < Duration::from_secs(10));
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn health(port: u16) -> Value {
    let client = reqwest::blocking::Client::builder().no_proxy().build();
    let answer = client
        .unwrap()
        .get(format!("http://127.0.0.1:{port}/health"));
    let body = answer.send().and_then(|answer| answer.bytes());
    body.ok()
        .and_then(|body| serde_json::from_slice(&body).ok())
        .unwrap_or_default()
}

impl Drop for Place {
    fn drop(&mut self) {
        for child in self.children.lock().unwrap().iter_mut() {
            let _ = child.kill();
            let _ = child.wait();
        }
        // Also what the update started.
        let program = self.program.clone();
        for one in cymatix::lifecycle::update::running(&program) {
            cymatix::launcher::processes::end(one.pid);
        }
        std::thread::sleep(Duration::from_millis(100));
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

// -- What happens --------------------------------------------------------------

#[test]
fn a_newer_version_takes_the_place() {
    let place = Place::new();
    place
        .releases
        .publish("0.0.2", &program("release-new"), json!({}));
    let check = Wanted {
        only_checks: true,
        ..Wanted::default()
    };
    assert_eq!(place.update(&check), Ok(Done::Available("0.0.2".into())));
    let dry = Wanted {
        is_dry: true,
        ..Wanted::default()
    };
    assert_eq!(place.update(&dry), Ok(Done::Available("0.0.2".into())));
    let asked = place.releases.asked.lock().unwrap().join(" ");
    assert!(
        !asked.contains("cymatix-0.0.2"),
        "nothing is downloaded: {asked}"
    );
    let no = place.update_with(&Wanted::default(), u64::MAX, false);
    assert_eq!(no, Ok(Done::NotWanted));
    place.unchanged();

    let done = place.update(&Wanted::default());
    assert_eq!(done, Ok(Done::Updated("0.0.2".into())), "{}", place.said());
    assert_eq!(place.version(), "cymatix 0.0.2");
    assert_eq!(place.beside(), [format!("cymatix{EXE}")]);
}

#[test]
fn what_is_current_stays() {
    let place = Place::new();
    for version in ["0.0.1", "0.0.0"] {
        place
            .releases
            .publish(version, &program("release-new"), json!({}));
        assert_eq!(place.update(&Wanted::default()), Ok(Done::Current));
    }
    // An older one only for who names it, and they are told what that means.
    let older = Wanted {
        version: Some("0.0.0".into()),
        is_dry: true,
        ..Wanted::default()
    };
    assert_eq!(place.update(&older), Ok(Done::Available("0.0.0".into())));
    assert!(place.said().contains("older"), "{}", place.said());
    place.unchanged();
}

#[test]
fn what_is_not_as_it_was_signed_is_refused() {
    let new = program("release-new");
    type Damage = fn(&Releases, &[u8]);
    let cases: [(&str, Damage); 9] = [
        ("signature", |it, new| {
            it.publish("0.0.2", new, json!({}));
            it.put(&format!("/latest/download/{SIGNATURE}"), vec![1; 64]);
        }),
        ("signature", |it, new| {
            it.publish("0.0.2", new, json!({}));
            it.put(&format!("/latest/download/{SIGNATURE}"), Vec::new());
        }),
        ("hash", |it, new| {
            it.publish("0.0.2", new, json!({}));
            let (name, mut bytes) = archive("0.0.2", new);
            let last = bytes.len() - 1;
            bytes[last] ^= 1;
            it.put(&format!("/latest/download/{name}"), bytes);
        }),
        ("no program for", |it, new| {
            it.publish("0.0.2", new, json!({"archives": {}}))
        }),
        ("format", |it, new| {
            it.publish("0.0.2", new, json!({"format": 2}))
        }),
        ("version", |it, new| {
            it.publish("0.0.2", new, json!({"version": "../0.0.2"}))
        }),
        ("file", |it, new| {
            let one = json!({"file": "../x.zip", "sha256": "0".repeat(64), "size": 5});
            it.publish("0.0.2", new, json!({"archives": {system(): one}}))
        }),
        // Signed, but what is in it is something else.
        ("says it is", |it, _| {
            it.publish("0.0.2", &program("release-old"), json!({}))
        }),
        ("not be started", |it, _| {
            it.publish("0.0.2", b"no program", json!({}))
        }),
    ];
    for (word, damage) in cases {
        let place = Place::new();
        damage(&place.releases, &new);
        let why = place.update(&Wanted::default()).unwrap_err();
        assert!(why.contains(word), "{word}: {why}");
        place.unchanged();
    }
}

#[test]
fn what_breaks_on_the_way_changes_nothing() {
    let place = Place::new();
    let why = place.update(&Wanted::default()).unwrap_err();
    assert!(why.contains("404"), "{why}");
    place
        .releases
        .publish("0.0.2", &program("release-new"), json!({}));
    let other = Wanted {
        version: Some("0.0.3".into()),
        ..Wanted::default()
    };
    assert!(place.update(&other).unwrap_err().contains("404"));
    for odd in ["../x", "", "latest", "1.0/../.."] {
        let odd = Wanted {
            version: Some(odd.into()),
            ..Wanted::default()
        };
        assert!(place.update(&odd).unwrap_err().contains("no version"));
    }
    let why = place
        .update_with(&Wanted::default(), 1000, true)
        .unwrap_err();
    assert!(why.contains("space"), "{why}");
    let (name, _) = archive("0.0.2", b"");
    let path = format!("/latest/download/{name}");
    place
        .releases
        .files
        .lock()
        .unwrap()
        .get_mut(&path)
        .unwrap()
        .1 = Some(1000);
    let why = place.update(&Wanted::default()).unwrap_err();
    assert!(why.contains("broke off"), "{why}");
    place.unchanged();

    let nobody = Source {
        base: place.source.base.clone(),
        keys: Vec::new(),
    };
    let why = nobody.latest(None).unwrap_err();
    assert!(why.contains("key"), "{why}");
}

#[test]
fn servers_go_on_with_the_new_version_and_chats_with_the_old() {
    let place = Place::new();
    let ports = [place.serve(), place.serve()];
    let chat = place.run(&["mcp", "serve"]);
    place
        .releases
        .publish("0.0.2", &program("release-new"), json!({}));
    let done = place.update(&Wanted::default());
    assert_eq!(done, Ok(Done::Updated("0.0.2".into())), "{}", place.said());
    for port in ports {
        let now = health(port);
        assert_eq!(now["engine"]["version"], "0.0.2");
        assert_eq!(now["told"], "kept", "with the variables it had");
    }
    assert!(cymatix::launcher::processes::command_line(chat).is_some());
    let said = place.said();
    assert!(said.contains(&chat.to_string()), "{said}");
    // It is in use as long as the chat runs.
    if cfg!(windows) {
        assert_eq!(place.beside().len(), 2);
        for child in place.children.lock().unwrap().iter_mut() {
            let _ = child.kill();
            let _ = child.wait();
        }
        place
            .releases
            .publish("0.0.3", &program("release-new"), json!({}));
        assert!(place.update(&Wanted::default()).is_err(), "it is 0.0.2");
        assert_eq!(place.beside().len(), 1, "the next one tidies up");
    }
}

/// `serve` without a port takes that of its settings, so the update has to
/// know it too.
#[test]
fn a_server_on_the_port_of_its_settings_goes_on() {
    let place = Place::new();
    let port = free_port();
    std::fs::write(
        place.dir.join("cymatix.toml"),
        format!("[server]\nport = {port}\n"),
    )
    .unwrap();
    place.run(&["serve"]);
    wait_for(port);
    place
        .releases
        .publish("0.0.2", &program("release-new"), json!({}));
    let done = place.update(&Wanted::default());
    assert_eq!(done, Ok(Done::Updated("0.0.2".into())), "{}", place.said());
    assert_eq!(health(port)["engine"]["version"], "0.0.2");
}

/// A script that reads what `update` says must not wait for as long as the
/// servers run that it started again.
#[test]
fn what_is_started_does_not_hold_our_output_open() {
    const PROGRAM: &str = "UPDATE_TEST_STARTS";
    if let Some(program) = std::env::var_os(PROGRAM) {
        // The second time, as the process that is read.
        let mut command = Command::new(program);
        command
            .args(["serve", "--port", &free_port().to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        let started = cymatix::launcher::processes::detached(&mut command).spawn();
        println!("started {}", started.unwrap().id());
        return;
    }
    let place = Place::new();
    let mut command = Command::new(std::env::current_exe().unwrap());
    command
        .args([
            "--exact",
            "what_is_started_does_not_hold_our_output_open",
            "--nocapture",
        ])
        .env(PROGRAM, &place.program)
        .stdin(Stdio::null());
    let (send, receive) = std::sync::mpsc::channel();
    std::thread::spawn(move || send.send(command.output()));
    let done = receive.recv_timeout(Duration::from_secs(20));
    let done = done.expect("its output ends when it does").unwrap();
    assert!(done.status.success());
    assert!(String::from_utf8_lossy(&done.stdout).contains("started "));
    assert_eq!(cymatix::lifecycle::update::running(&place.program).len(), 1);
}

#[test]
fn a_version_that_does_not_serve_is_taken_back() {
    let place = Place::new();
    let port = place.serve();
    place
        .releases
        .publish("0.0.2", &program("release-broken"), json!({}));
    let why = place.update(&Wanted::default()).unwrap_err();
    assert!(why.contains("0.0.1"), "{why}");
    assert_eq!(place.version(), "cymatix 0.0.1");
    assert_eq!(health(port)["engine"]["version"], "0.0.1", "it runs again");
}

#[test]
fn two_at_once_do_not_mix() {
    let place = Place::new();
    place
        .releases
        .publish("0.0.2", &program("release-new"), json!({}));
    let results: Vec<_> = std::thread::scope(|scope| {
        let both = [0, 1].map(|_| scope.spawn(|| place.update(&Wanted::default())));
        both.into_iter().map(|one| one.join().unwrap()).collect()
    });
    assert!(
        results.contains(&Ok(Done::Updated("0.0.2".into()))),
        "{results:?}"
    );
    assert_eq!(place.version(), "cymatix 0.0.2");
}

/// Holds files the way a virus scanner does: others may read and start them,
/// not rename them. Elsewhere an open file can be renamed.
#[cfg(windows)]
mod held {
    use super::*;
    use std::os::windows::fs::OpenOptionsExt;

    const FILE_SHARE_READ: u32 = 1;

    /// Holds it from when it is there and written.
    fn hold(path: &Path) -> std::fs::File {
        let until = Instant::now() + Duration::from_secs(30);
        loop {
            let mut how = std::fs::OpenOptions::new();
            match how.read(true).share_mode(FILE_SHARE_READ).open(path) {
                Ok(file) => return file,
                Err(e) => assert!(Instant::now() < until, "{}: {e}", path.display()),
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    fn wait_until_there(path: &Path) {
        let until = Instant::now() + Duration::from_secs(30);
        while !path.exists() {
            assert!(Instant::now() < until, "{}", path.display());
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    fn place() -> (Place, PathBuf, PathBuf) {
        let place = Place::new();
        place
            .releases
            .publish("0.0.2", &program("release-new"), json!({}));
        let (new, old) = (
            place.program.with_file_name("cymatix.new.exe"),
            place.program.with_file_name("cymatix.old.exe"),
        );
        (place, new, old)
    }

    fn is_updated(place: &Place, done: Result<Done, String>) {
        assert_eq!(done, Ok(Done::Updated("0.0.2".into())), "{}", place.said());
        assert_eq!(place.version(), "cymatix 0.0.2");
        assert_eq!(place.beside(), ["cymatix.exe"]);
    }

    #[test]
    fn the_new_program_is_moved_once_it_is_free() {
        let (place, new, old) = place();
        std::thread::scope(|scope| {
            scope.spawn(|| {
                let _held = hold(&new);
                // The old one is out of the way: the new one is next.
                wait_until_there(&old);
                std::thread::sleep(Duration::from_secs(1));
            });
            is_updated(&place, place.update(&Wanted::default()));
        });
    }

    #[test]
    fn the_old_program_is_moved_once_it_is_free() {
        let (place, new, _) = place();
        let held = hold(&place.program);
        std::thread::scope(|scope| {
            scope.spawn(|| {
                let _held = held;
                wait_until_there(&new);
                // It is written, and started once, well within that.
                std::thread::sleep(Duration::from_secs(3));
            });
            is_updated(&place, place.update(&Wanted::default()));
        });
    }

    /// The worst case: without its old program a computer has none.
    #[test]
    fn the_old_program_comes_back_once_it_is_free() {
        let (place, new, old) = place();
        let (ended, is_ended) = std::sync::mpsc::channel::<()>();
        let new = &new;
        std::thread::scope(|scope| {
            scope.spawn(move || {
                let _held = hold(new);
                let _ = is_ended.recv();
            });
            scope.spawn(|| {
                let _held = hold(&old);
                // Longer than the new one is waited for.
                std::thread::sleep(Duration::from_secs(7));
            });
            let done = place.update(&Wanted::default());
            drop(ended);
            let why = done.unwrap_err();
            assert!(why.ends_with("It is as it was."), "{why}");
        });
        assert_eq!(place.version(), "cymatix 0.0.1");
        assert!(!old.exists());
    }
}

#[test]
fn how_it_was_installed_decides() {
    let place = Place::new();
    assert_eq!(kind(&place.program), Kind::Script);
    let at = |path: &str, more: &[&str]| {
        let file = place.dir.join(path);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(&file, "").unwrap();
        for one in more {
            let one = place.dir.join(one);
            std::fs::create_dir_all(one.parent().unwrap()).unwrap();
            std::fs::write(one, "").unwrap();
        }
        kind(&file)
    };
    assert_eq!(at("app/resources/engine/cymatix", &[]), Kind::Desktop);
    assert_eq!(at("v/bin/cymatix", &["v/pyvenv.cfg"]), Kind::Pip);
    let pipx = ["p/pyvenv.cfg", "p/pipx_metadata.json"];
    assert_eq!(at("p/bin/cymatix", &pipx), Kind::Pipx);
    let uv = ["u/pyvenv.cfg", "u/uv-receipt.toml"];
    assert_eq!(at("u/bin/cymatix", &uv), Kind::Uv);
    let user = ["l/lib/python3.12/site-packages/cymatix_context-1.0.dist-info/METADATA"];
    assert_eq!(at("l/bin/cymatix", &user), Kind::Pip);
    assert_eq!(at("src/target/release/cymatix", &[]), Kind::Unknown);
    for kind in [
        Kind::Desktop,
        Kind::Pip,
        Kind::Pipx,
        Kind::Uv,
        Kind::Unknown,
    ] {
        assert!(!kind.advice().is_empty());
    }
    assert!(Kind::Pipx.advice().contains("pipx upgrade cymatix-context"));
}
