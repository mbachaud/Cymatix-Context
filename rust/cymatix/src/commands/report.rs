//! `report`: one file to attach to a bug report. Nothing is sent anywhere.
//!
//! What anybody may read is put together by [`cymatix_core::report`]. Only
//! `--full` adds private things, from [`cymatix_core::report_full`].

use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::Args;
use cymatix_core::clock;
use cymatix_core::config::{Config, ConfigError};
use cymatix_core::engine::{Access, Engine};
use cymatix_core::trace::{files_newest_first, is_question, newest, utc_stamp, Settings};
use cymatix_core::{report as safe, report_full};
use serde_json::{json, Value};

use super::status::{ask_as, server_to_ask, ServerToAsk, Target};
use super::trace_switch::{dump, token, uses, PATIENCE};
use super::Env;
use crate::ingest::plain;
use crate::output::Style;
use crate::roots::Roots;

const FORMAT: i64 = 1;
/// Records that are listed when no packet is named.
const LISTED: usize = 20;
/// Records that are counted.
const COUNTED: usize = 1000;
/// Of a log only the end is read.
const LOG_BYTES: u64 = 1024 * 1024;
const LOG_LINES: usize = 200;

const SAFE: &str = "Safe to share. It has no question, no text of a document or an answer, no \
                    path, address, key, or name of a person or computer. Such things are left out \
                    or have a name like document-1.";
const PRIVATE: &str = "PRIVATE. It has your question, texts of your documents, paths and names. \
                       Do not post it in public. Keys and passwords were looked for and taken out, \
                       but one that does not look like one can still be in a text: read it before \
                       you give it to somebody.";

#[derive(Args)]
pub struct Options {
    /// The answer it is about: the packet_id of a reply
    packet_id: Option<String>,
    /// Also the question, the documents and why some were left out. PRIVATE
    #[arg(long)]
    full: bool,
    /// The question, when the trace does not have it
    #[arg(long, requires = "full", value_name = "TEXT")]
    question: Option<String>,
    /// A file with the answer the model gave
    #[arg(long, requires = "full", value_name = "FILE")]
    answer: Option<PathBuf>,
    /// What a good answer says; documents that say it are marked
    #[arg(long, requires = "full", value_name = "TEXT")]
    expected: Option<String>,
    /// Where to [default: cymatix-report-<time>.json in this folder]
    #[arg(long, value_name = "FILE")]
    out: Option<PathBuf>,
    /// The settings [default: CYMATIX_CONFIG, else ./cymatix.toml]
    #[arg(long, value_name = "FILE")]
    config: Option<PathBuf>,
    /// A log to look through, besides those of the launcher
    #[arg(long = "log", value_name = "FILE")]
    logs: Vec<PathBuf>,
    /// The running server [default: the one `cymatix status` shows]
    #[arg(long)]
    url: Option<String>,
    /// Do not ask the server
    #[arg(long, conflicts_with = "url")]
    no_network: bool,
}

/// What a report is wanted about. The default is safe to share.
#[derive(Default)]
pub struct Asked {
    pub packet_id: Option<String>,
    /// Private things as well.
    pub full: Option<Full>,
    pub config: Option<PathBuf>,
    /// `None` asks no server.
    pub server: Option<ServerToAsk>,
    pub logs: Vec<PathBuf>,
}

#[derive(Default)]
pub struct Full {
    pub question: Option<String>,
    pub answer: Option<String>,
    pub expected: Option<String>,
}

pub struct Report {
    pub is_private: bool,
    /// The file, whole.
    pub text: String,
    /// What is in it, a line for each part.
    pub summary: Vec<String>,
    /// What its maker should know.
    pub notes: Vec<String>,
}

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    match written(options, env) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("no report was written: {e}");
            ExitCode::FAILURE
        }
    }
}

fn written(options: &Options, env: Env<'_>) -> Result<(), String> {
    if options.full {
        eprintln!("This report will be {PRIVATE}\n");
    }
    let full = match options.full {
        false => None,
        true => Some(Full {
            question: options.question.clone(),
            answer: match &options.answer {
                None => None,
                Some(file) => {
                    let bytes = std::fs::read(file);
                    let bytes = bytes.map_err(|e| format!("{}: {e}", file.display()))?;
                    Some(String::from_utf8_lossy(&bytes).into_owned())
                }
            },
            expected: options.expected.clone(),
        }),
    };
    let asked = Asked {
        packet_id: options.packet_id.clone(),
        full,
        config: options.config.clone(),
        server: match options.no_network {
            true => None,
            false => Some(server_to_ask(options.url.as_deref(), env)),
        },
        logs: options.logs.clone(),
    };
    let report = make(&asked, &Roots::real(env)?, env)?;
    let path = match &options.out {
        Some(path) => path.clone(),
        None => report.file_name()?.into(),
    };
    save(&path, &report.text).map_err(|e| format!("{}: {e}", path.display()))?;
    let shown = std::path::absolute(&path).unwrap_or(path);
    for note in &report.notes {
        eprintln!("Note: {note}");
    }
    println!("Wrote {}", shown.display());
    for line in &report.summary {
        println!("  {line}");
    }
    println!(
        "{}",
        match report.is_private {
            true => "It is PRIVATE: do not post it in public.",
            false => "It is safe to share: attach it to the issue. Nothing was sent anywhere.",
        }
    );
    Ok(())
}

/// Only its owner can read it, and nothing is written over.
fn save(path: &Path, text: &str) -> std::io::Result<()> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    options.open(path)?.write_all(text.as_bytes())
}

impl Report {
    /// A name that says when it was made, and whether it is private.
    pub fn file_name(&self) -> Result<String, String> {
        let private = if self.is_private { "PRIVATE-" } else { "" };
        let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
        let time = super::local_time(now.unwrap_or_default())?;
        Ok(format!("cymatix-report-{private}{time}.json"))
    }
}

// -- Putting it together -----------------------------------------------------

struct Loaded {
    config: Option<Config>,
    warnings: usize,
    problem: Option<&'static str>,
}

fn load(path: Option<&Path>, env: Env<'_>) -> Loaded {
    match Config::load(path, env) {
        Ok((config, warnings)) => Loaded {
            config: Some(config),
            warnings: warnings.len(),
            problem: None,
        },
        Err(e) => {
            // One that Python can run with still says where the store is.
            let is_readable = matches!(e, ConfigError::Unsupported(_));
            let path = path.map(Path::to_path_buf);
            let path = path.or_else(|| env("CYMATIX_CONFIG").map(PathBuf::from));
            let text = std::fs::read_to_string(path.unwrap_or_else(|| "cymatix.toml".into()));
            let parsed = text
                .ok()
                .filter(|_| is_readable)
                .and_then(|text| Config::parse(Some(&text), env).ok());
            Loaded {
                config: parsed.map(|(config, _)| config),
                warnings: 0,
                problem: Some(safe::settings_problem(&e)),
            }
        }
    }
}

/// Makes a report and writes nothing. For this command and for the dashboard.
pub fn make(asked: &Asked, roots: &Roots, env: Env<'_>) -> Result<Report, String> {
    let is_private = asked.full.is_some();
    let loaded = load(asked.config.as_deref(), env);
    let config = loaded.config.as_ref();
    let store = config.map(|config| plain(Path::new(&config.genome.path)));
    let mut notes = Vec::new();

    let values = config.map(|config| safe::settings(&config.shown()));
    let settings = json!({
        "found": config.map(|config| config.source.status == "file"),
        "problem": loaded.problem,
        "warnings": loaded.warnings,
        "variables_set": safe::variables(env),
        "values": values,
    });
    let about_store = match (config, &store) {
        (Some(config), Some(store)) => safe::store(store, config),
        _ => json!({"problem": "unknown, as the settings cannot be used"}),
    };
    let traces = config.zip(store.as_ref()).map(|(config, store)| {
        let settings = Settings::new(config, store, env);
        Traces::read(settings, asked.packet_id.as_deref(), &mut notes)
    });
    if traces.is_none() {
        notes.push("the settings cannot be used, so no trace was read".into());
    }
    let server = match &asked.server {
        None => json!({"asked": false}),
        Some(ServerToAsk::Elsewhere) => json!({
            "asked": false,
            "problem": "it is on another computer, so it is only asked when --url names it",
        }),
        Some(ServerToAsk::At(url)) => about_server(url, config, values.as_ref()),
    };
    let logs = read_logs(roots, &asked.logs);
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
    let mut report = json!({
        "report": {
            "format": FORMAT,
            "private": is_private,
            "notice": if is_private { PRIVATE } else { SAFE },
            "made_at_utc": utc_stamp(now.unwrap_or_default().as_secs() as i64),
        },
        "program": safe::program(),
        "system": safe::system(
            sysinfo::System::os_version(),
            sysinfo::System::kernel_version(),
        ),
        "settings": settings,
        "store": about_store,
        "server": server,
        "logs": logs.iter().map(Log::told).collect::<Value>(),
        "traces": traces.as_ref().map_or(Value::Null, Traces::told),
    });
    let summary = summary(&report);
    if let Some(full) = &asked.full {
        let parts = Parts {
            config,
            store: store.as_deref(),
            traces: traces.as_ref(),
            logs: &logs,
        };
        report["full"] = everything(full, asked, &parts, &mut notes, env);
        let scrubber = report_full::Scrubber::new(config, env);
        report = scrubber.clean(&report);
        // Not before: a key can have many lines.
        for log in report["full"]["ends_of_the_logs"]
            .as_array_mut()
            .into_iter()
            .flatten()
        {
            let text = log["text"].as_str().unwrap_or_default();
            let lines: Vec<&str> = text.lines().collect();
            *log = json!({
                "of": log["of"],
                "lines": lines[lines.len().saturating_sub(LOG_LINES)..],
            });
        }
    }
    const STYLE: Style = Style {
        sorts: false,
        indents: true,
        is_tight: false,
        is_ascii: false,
    };
    let text = STYLE.text(&report) + "\n";
    if !is_private {
        safe::check(&text)?;
    }
    Ok(Report {
        is_private,
        text,
        summary: summary
            .into_iter()
            .chain(is_private.then(|| "your question, documents, paths and settings".into()))
            .collect(),
        notes,
    })
}

fn many(n: usize, what: &str) -> String {
    format!("{n} {what}{}", if n == 1 { "" } else { "s" })
}

fn summary(report: &Value) -> Vec<String> {
    let settings = &report["settings"];
    let store = &report["store"];
    let problem = |part: &Value| part["problem"].as_str().map(String::from);
    let count = |list: &Value| list.as_array().map_or(0, Vec::len);
    let logs = report["logs"].as_array().into_iter().flatten();
    let known: usize = logs.map(|log| count(&log["known"])).sum();
    vec![
        format!(
            "cymatix {} on {}",
            report["program"]["version"].as_str().unwrap_or("?"),
            report["system"]["os"].as_str().unwrap_or("?")
        ),
        match problem(settings) {
            Some(problem) => format!("settings: {problem}"),
            None => "settings, without texts of your own".into(),
        },
        match problem(store) {
            Some(problem) => format!("store: {problem}"),
            None => format!(
                "sizes and state of the store, {} documents",
                store["documents"]
            ),
        },
        match report["server"]["answers"].as_bool() {
            None => "server: not asked".into(),
            Some(true) => "version and state of the running server".into(),
            Some(false) => "server: none answers".into(),
        },
        many(count(&report["traces"]["records"]), "trace record"),
        format!(
            "{}, with {}",
            many(count(&report["logs"]), "log"),
            many(known, "known problem")
        ),
    ]
}

// -- Traces ------------------------------------------------------------------

struct Traces {
    settings: Settings,
    files: usize,
    bytes: u64,
    /// The newest first, as they were written.
    listed: Vec<Value>,
    counted: Vec<Value>,
}

impl Traces {
    fn read(settings: Settings, packet_id: Option<&str>, notes: &mut Vec<String>) -> Self {
        let folder = &settings.folder;
        let listed = match packet_id {
            Some(id) => newest(folder, LISTED, |record| record["packet_id"] == id),
            None => newest(folder, LISTED, |_| true),
        };
        if packet_id.is_some() && listed.is_empty() {
            let why = match settings.enabled {
                true => "it may be older than the traces, or from another server",
                false => "the packet trace is off; `cymatix trace on` turns it on",
            };
            notes.push(format!("there is no record of this packet: {why}"));
        }
        let files = files_newest_first(folder);
        let sizes = files.iter().filter_map(|file| std::fs::metadata(file).ok());
        Self {
            files: files.len(),
            bytes: sizes.map(|file| file.len()).sum(),
            counted: newest(folder, COUNTED, |record| record["event"] == "packet"),
            listed,
            settings,
        }
    }

    fn told(&self) -> Value {
        // The names are given from the oldest on.
        let mut records = safe::records(self.listed.iter().rev());
        records.reverse();
        json!({
            "recording": self.settings.enabled,
            "level": self.settings.level(),
            "files": self.files,
            "bytes": self.bytes,
            "packets": safe::packets(&self.counted),
            "records": records,
        })
    }

    fn packet(&self) -> Option<&Value> {
        self.listed.iter().find(|r| r["event"] == "packet")
    }
}

// -- The server and the logs -------------------------------------------------

fn about_server(url: &str, config: Option<&Config>, values: Option<&Value>) -> Value {
    let target = Target::read(url);
    let Some(base) = target.request.as_ref().map(|url| url.trim_end_matches('/')) else {
        return json!({"asked": false, "problem": "its address cannot be used"});
    };
    let token = token(config, &target);
    let ask = |path: &str| {
        let url = format!("{base}{path}");
        ask_as(&url, false, token.as_deref(), PATIENCE, 1 << 20)
    };
    let Some(health) = ask("/health") else {
        return json!({"asked": true, "answers": false});
    };
    const STATUS: [&str; 3] = ["ok", "degraded", "error"];
    let status = STATUS.iter().find(|known| health["status"] == **known);
    let mut out = json!({
        "asked": true,
        "answers": true,
        "is_on_this_computer": target.is_local,
        "status": status.unwrap_or(&"other"),
        "documents": health["genes"].as_i64(),
    });
    if let Some(dump) = dump(url, config) {
        let name = dump["engine"]["name"].as_str().unwrap_or_default();
        let is_rust = ["cymatix", "cymatix-rs"].contains(&name);
        out["program"] = if is_rust { name } else { "python" }.into();
        out["version"] = safe::version(&dump["engine"]["version"]);
        let source = config.map(|config| Path::new(&config.source.path));
        out["has_the_same_settings_file"] = json!(source.map(|path| uses(&dump, path)));
        let theirs = safe::settings(&dump["config"]);
        let differs = values.map(|ours| safe::differences(ours, &theirs));
        out["differs_from_the_file"] = json!(differs);
        let level = ["metadata", "full"].into_iter();
        out["trace"] = json!({
            "recording": dump["trace"]["recording"].as_bool(),
            "level": level.into_iter().find(|known| dump["trace"]["level"] == *known),
        });
    }
    if let Some(recent) = ask("/debug/pipeline/recent?limit=200") {
        out["ms_of_the_last_answers"] = safe::stages(&recent["events"]);
    }
    out
}

struct Log {
    of: &'static str,
    text: Option<String>,
}

impl Log {
    fn told(&self) -> Value {
        let mut told = match &self.text {
            Some(text) => safe::log(text),
            None => json!({"problem": "cannot be read"}),
        };
        told["of"] = self.of.into();
        told
    }
}

/// The logs of the servers the launcher started, and those that were named.
fn read_logs(roots: &Roots, named: &[PathBuf]) -> Vec<Log> {
    let entries = std::fs::read_dir(roots.state.join("launcher"));
    let paths = entries.into_iter().flatten().flatten().map(|e| e.path());
    let mut found: Vec<(PathBuf, &str)> = paths
        .filter_map(|path| {
            let name = path.file_name()?.to_str()?;
            let is_log = name.starts_with("cymatix") && name.ends_with(".log");
            let of = match name {
                "cymatix.log" => "the main server",
                _ => "a lane",
            };
            is_log.then(|| (path.clone(), of))
        })
        .collect();
    found.sort();
    found.extend(
        named
            .iter()
            .map(|path| (path.clone(), "a file that was named")),
    );
    let logs = found.into_iter().map(|(path, of)| Log {
        of,
        text: end_of(&path)
            .map_err(|e| log::warn!("{}: {e}", path.display()))
            .ok(),
    });
    logs.collect()
}

fn end_of(path: &Path) -> std::io::Result<String> {
    let mut file = File::open(path)?;
    let from = file.metadata()?.len().saturating_sub(LOG_BYTES);
    file.seek(SeekFrom::Start(from))?;
    let mut bytes = Vec::new();
    file.take(LOG_BYTES).read_to_end(&mut bytes)?;
    let text = String::from_utf8_lossy(&bytes).into_owned();
    Ok(match (from, text.split_once('\n')) {
        // The first line is only the rest of one.
        (1.., Some((_, rest))) => rest.into(),
        _ => text,
    })
}

// -- A full report -----------------------------------------------------------

struct Parts<'a> {
    config: Option<&'a Config>,
    store: Option<&'a Path>,
    traces: Option<&'a Traces>,
    logs: &'a [Log],
}

fn everything(
    full: &Full,
    asked: &Asked,
    parts: &Parts<'_>,
    notes: &mut Vec<String>,
    env: Env<'_>,
) -> Value {
    let packet = parts.traces.and_then(Traces::packet);
    let recorded: Vec<&Value> = match (&asked.packet_id, parts.traces) {
        (Some(_), Some(traces)) => traces.listed.iter().rev().collect(),
        // Without a packet's id it is about the last question, unless another
        // one was named.
        (None, Some(_)) if full.question.is_none() => packet.into_iter().collect(),
        _ => Vec::new(),
    };
    let packet = recorded.iter().find(|r| r["event"] == "packet");
    let question = full.question.as_deref();
    let question = question.or_else(|| packet?["query"].as_str());
    if question.is_none() {
        notes.push(
            "the question is not known, so nothing says how its answer came about. The trace \
             holds questions only at level `full`; give it with --question"
                .into(),
        );
    }

    let ids = |packet: &Value| -> Vec<String> {
        let chunks = packet["chunks"].as_array().into_iter().flatten();
        let ids = chunks.filter_map(|chunk| chunk["chunk_id"].as_str());
        ids.map(String::from).collect()
    };
    let also = packet.map(|packet| ids(packet)).unwrap_or_default();
    let again = match (question, parts.config, parts.store) {
        (Some(question), Some(config), Some(store)) => {
            let expected = full.expected.as_deref();
            match ask_again(config, store, question, &also, expected, env) {
                Ok(again) => again,
                Err(e) => {
                    notes.push(format!("the question could not be asked again: {e}"));
                    json!({ "problem": e })
                }
            }
        }
        _ => Value::Null,
    };
    let same = packet.filter(|_| again["delivered"].is_array()).map(|_| {
        let now = again["delivered"].as_array().into_iter().flatten();
        let mut now: Vec<&str> = now.filter_map(Value::as_str).collect();
        let mut then: Vec<&str> = also.iter().map(String::as_str).collect();
        now.sort_unstable();
        then.sort_unstable();
        now == then
    });
    let is_it = question.zip(packet).and_then(|(question, packet)| {
        let folder = &parts.traces?.settings.folder;
        is_question(folder, question, packet["query_hash"].as_str()?)
    });
    let ends = parts.logs.iter().map(|log| {
        let text = log.text.as_deref().unwrap_or_default();
        json!({"of": log.of, "text": report_full::without_cut_key(text)})
    });
    json!({
        "question": question,
        "question_is_the_recorded_one": is_it,
        "answer": full.answer,
        "expected": full.expected,
        "recorded": recorded,
        "same_documents_as_recorded": same,
        "asked_again": again,
        "settings": parts.config.map(Config::shown),
        "settings_from": parts.config.map(|config| &config.source),
        "ends_of_the_logs": ends.collect::<Value>(),
    })
}

/// Reads the store and writes nothing to it, no trace either.
fn ask_again(
    config: &Config,
    store: &Path,
    question: &str,
    also: &[String],
    expected: Option<&str>,
    env: Env<'_>,
) -> Result<Value, String> {
    let clock = clock::from_env(env);
    let engine = Engine::open(store, config.clone(), Access::ReadOnly, clock, env);
    let engine = engine.map_err(|e| e.to_string())?;
    let told = report_full::explain(&engine, question, also, expected);
    engine.close();
    told.map_err(|e| e.to_string())
}
