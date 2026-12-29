//! A made-up computer for tests that run the program itself: a home folder, a
//! project with settings and a store, and servers on it. Nothing real is
//! looked at.
#![allow(dead_code)] // each test file uses a part of this

use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use serde_json::Value;

pub const USER: &str = "janedoe";
pub const HOST: &str = "JANES-LAPTOP";

pub struct Place {
    pub dir: PathBuf,
    pub home: PathBuf,
    pub project: PathBuf,
    pub settings: PathBuf,
    pub store: PathBuf,
}

impl Place {
    /// `settings` come after `[genome] path`.
    pub fn new(settings: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("cymatix-place-{}-{n}", std::process::id());
        let dir = std::env::temp_dir().join(name);
        let _ = std::fs::remove_dir_all(&dir);
        let place = Self {
            home: dir.join("home").join(USER),
            project: dir.join("clientproject"),
            settings: dir.join("clientproject").join("cymatix.toml"),
            store: dir.join("clientproject").join("store.db"),
            dir,
        };
        std::fs::create_dir_all(&place.home).unwrap();
        std::fs::create_dir_all(&place.project).unwrap();
        let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/store.db");
        std::fs::copy(fixture, &place.store).unwrap();
        let path = place.store.display().to_string().replace('\\', "/");
        let text = format!("# ours\n[genome]\npath = \"{path}\"\n\n{settings}");
        std::fs::write(&place.settings, text).unwrap();
        place
    }

    pub fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_cymatix"));
        #[cfg(windows)]
        {
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            std::os::windows::process::CommandExt::creation_flags(&mut command, CREATE_NO_WINDOW);
        }
        command.args(args).current_dir(&self.project).env_clear();
        for name in ["SystemRoot", "PATH", "TEMP", "TMP", "TMPDIR"] {
            if let Some(value) = std::env::var_os(name) {
                command.env(name, value);
            }
        }
        command
            .env("HOME", &self.home)
            .env("USERPROFILE", &self.home)
            .env("APPDATA", self.home.join("AppData"))
            .env("USERNAME", USER)
            .env("USER", USER)
            .env("COMPUTERNAME", HOST)
            .stdin(Stdio::null());
        command
    }

    pub fn run(&self, args: &[&str]) -> Output {
        self.command(args).output().unwrap()
    }

    /// Runs it and expects that it works. Returns what it printed.
    pub fn works(&self, args: &[&str]) -> String {
        let done = self.run(args);
        let (out, err) = (text(&done.stdout), text(&done.stderr));
        assert!(done.status.success(), "{args:?}: {out}\n{err}");
        out
    }

    pub fn serve(&self, more: &[&str]) -> Serving {
        self.serve_with(more, &[])
    }

    pub fn serve_with(&self, more: &[&str], env: &[(&str, &str)]) -> Serving {
        let settings = self.settings.display().to_string();
        let mut args = vec!["serve", "--config", &settings, "--port", "0"];
        args.extend(more);
        let mut command = self.command(&args);
        command.envs(env.iter().copied());
        let mut child = command.stderr(Stdio::piped()).spawn().unwrap();
        let mut lines = BufReader::new(child.stderr.take().unwrap()).lines();
        let mut said = Vec::new();
        let url = loop {
            let Some(Ok(line)) = lines.next() else {
                let _ = child.kill();
                panic!("the server did not start: {said:?}");
            };
            if let Some((_, url)) = line.split_once("listens on ") {
                break url.trim().to_string();
            }
            said.push(line);
        };
        // Or it would wait for somebody to read what it logs.
        std::thread::spawn(move || lines.for_each(drop));
        Serving { child, url }
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

pub fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

pub struct Serving {
    child: Child,
    pub url: String,
}

impl Serving {
    pub fn ask(&self, path: &str, token: &str, body: Option<Value>) -> (u16, Value) {
        let client = reqwest::blocking::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(30))
            .build()
            .unwrap();
        let url = format!("{}{path}", self.url);
        let request = match body {
            Some(body) => client
                .post(url)
                .header("Content-Type", "application/json")
                .body(body.to_string()),
            None => client.get(url),
        };
        let reply = request.bearer_auth(token).send().unwrap();
        let status = reply.status().as_u16();
        let body = reply.text().unwrap();
        (status, serde_json::from_str(&body).unwrap_or(body.into()))
    }

    /// Asks it to end, so that it writes what is waiting.
    pub fn stop(mut self, token: &str) {
        self.ask("/admin/shutdown", token, Some(serde_json::json!({})));
        // A busy computer with Windows needs more than ten seconds for this.
        for _ in 0..1200 {
            if self.child.try_wait().unwrap().is_some() {
                return;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        panic!("the server did not end");
    }
}

impl Drop for Serving {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
