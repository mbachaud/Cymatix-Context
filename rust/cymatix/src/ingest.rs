//! `cymatix-rs ingest` (`cli/cmd_ingest.py`): the same flags, files, report
//! and exit codes as the Python command.

use std::collections::{BTreeMap, HashSet};
use std::path::{Component, Path, PathBuf};
use std::process::ExitCode;
use std::sync::Arc;

use clap::Args;
use cymatix_core::build_sidecars::{build_sidecars, Which};
use cymatix_core::bulk::{ingest_many, Many};
use cymatix_core::chunk::{decode, Kind, Newlines};
use cymatix_core::clock;
use cymatix_core::config::Config;
use cymatix_core::ingest::{Ingestor, Item};
use cymatix_core::upsert::GateRules;
use cymatix_core::wire;
use cymatix_core::writer::Writer;
use serde_json::{json, Map, Value};

const EXTENSIONS: [&str; 10] = [
    ".txt", ".md", ".rst", ".py", ".ts", ".js", ".json", ".toml", ".yml", ".yaml",
];

/// Folders that hold copied, generated or cached files. A store full of
/// libraries finds those before the user's own code.
const SKIPPED: [&str; 31] = [
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "virtualenv",
    "site-packages",
    "node_modules",
    "bower_components",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    ".next",
    ".nuxt",
    ".parcel-cache",
    ".turbo",
    "dist",
    "build",
    "target",
    "out",
    "htmlcov",
    ".coverage",
    ".idea",
    ".vscode",
    ".gradle",
    ".terraform",
];

/// From this many files on, indexes are built after the ingest.
const MANY: usize = 50;

#[derive(Args)]
pub struct Options {
    /// A file or a folder
    path: PathBuf,
    /// Also the folders inside the folder
    #[arg(long, short)]
    recursive: bool,
    /// Report as JSON
    #[arg(long)]
    json: bool,
    /// Only files with this ending (--ext .txt); can be repeated
    /// [default: .txt .md .rst .py .ts .js .json .toml .yml .yaml]
    #[arg(long, value_name = "EXT")]
    ext: Vec<String>,
    /// Skip folders of this name too (besides .git, .venv, node_modules,
    /// dist, build and the like); can be repeated
    #[arg(long, value_name = "NAME")]
    exclude_dir: Vec<String>,
    /// Enter .git, .venv, node_modules and the like as well
    #[arg(long)]
    no_default_excludes: bool,
    /// Read this many files at once [default: [ingestion] ingest_workers; 0
    /// fits it to this computer]
    #[arg(long, value_name = "N", allow_negative_numbers = true)]
    workers: Option<i64>,
    /// Do not build the search indexes beside the store
    #[arg(long)]
    no_sidecars: bool,
    /// Keep all of the store's indexes during a big ingest
    #[arg(long)]
    no_defer_indexes: bool,
    /// Not built yet: use the Python command for Open Knowledge Format
    #[arg(long)]
    okf: bool,
    #[arg(long, hide = true)]
    bundle_id: Option<String>,
    #[arg(long, hide = true)]
    deterministic: bool,
}

type Env<'a> = &'a dyn Fn(&str) -> Option<String>;

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    let refused = |error: String| {
        if options.json {
            print_json(json!({"ok": false, "error": error}));
        } else {
            eprintln!("{error}");
        }
        ExitCode::FAILURE
    };
    if options.okf {
        return refused(
            "--okf is not built into cymatix-rs yet: use the Python command `cymatix ingest --okf`"
                .into(),
        );
    }
    if options.bundle_id.is_some() || options.deterministic {
        return refused("--bundle-id/--deterministic require --okf".into());
    }
    let root = plain(&options.path);
    if !root.exists() {
        return refused(format!("path not found: {}", root.display()));
    }
    let endings: Vec<&str> = match options.ext.is_empty() {
        true => EXTENSIONS.to_vec(),
        false => options.ext.iter().map(String::as_str).collect(),
    };
    let files = collect(&root, options, &endings);
    if files.is_empty() {
        let endings: Vec<String> = endings.iter().map(|e| format!("'{e}'")).collect();
        return refused(format!(
            "no matching files under {} (extensions: [{}])",
            root.display(),
            endings.join(", ")
        ));
    }
    match ingest(options, files, env) {
        Ok(done) => done.print(options.json),
        Err(error) => {
            if options.json {
                print_json(json!({
                    "ok": false,
                    "error": error,
                    "files_processed": 0,
                    "gene_ids": [],
                    "bytes_written": 0,
                    "errors": [],
                }));
            } else {
                eprintln!("{error}");
            }
            ExitCode::FAILURE
        }
    }
}

struct Done {
    files: usize,
    ids: Vec<String>,
    bytes: usize,
    /// `(file, error)`
    errors: Vec<(String, String)>,
    sidecars: Option<Value>,
    /// Report under the names of `[budget] wire_format = "canonical"`.
    is_canonical: bool,
}

fn ingest(options: &Options, files: Vec<PathBuf>, env: Env<'_>) -> Result<Done, String> {
    let (config, warnings) = Config::load(None, env).map_err(|e| e.to_string())?;
    for warning in warnings {
        log::warn!("{warning}");
    }
    config.check_ingest(env).map_err(|e| e.to_string())?;
    let store = PathBuf::from(&config.genome.path);
    let clock = clock::from_env(env);
    let writer = Writer::open(&store, &config, clock.now()).map_err(|e| e.to_string())?;
    let rules = GateRules::new(&config).map_err(|e| e.to_string())?;
    let config = Arc::new(config);
    let ingestor = Ingestor::new(config.clone(), Arc::new(rules), clock, env);

    let settings = &config.ingestion;
    let workers = match options.workers.unwrap_or(settings.ingest_workers) {
        0 => fitting_workers(),
        n => usize::try_from(n).unwrap_or(1).max(1),
    };
    let how = Many {
        workers,
        defer_indexes: !options.no_defer_indexes && settings.defer_indexes && files.len() >= MANY,
    };
    let names: Vec<String> = files.iter().map(|f| f.display().to_string()).collect();
    let sizes: Vec<std::sync::OnceLock<usize>> = files.iter().map(|_| Default::default()).collect();
    let prepare = |at: usize| {
        let bytes = std::fs::read(&files[at]).map_err(|e| e.to_string())?;
        let text = decode(&bytes, Newlines::Translate);
        let _ = sizes[at].set(text.len());
        let mut metadata = Map::new();
        metadata.insert("path".into(), names[at].clone().into());
        metadata.insert("source_id".into(), names[at].clone().into());
        ingestor.prepare(&Item {
            text: &text,
            content_type: match Kind::of_file(&files[at]) {
                Kind::Code => "code",
                Kind::Text => "text",
            },
            metadata: Some(&metadata),
        })
    };
    let results = ingest_many(&writer, &ingestor, 0..files.len(), prepare, how);
    let mut done = Done {
        files: 0,
        ids: Vec::new(),
        bytes: 0,
        errors: Vec::new(),
        sidecars: None,
        is_canonical: config.budget.wire_format == "canonical",
    };
    for (at, result) in results.map_err(|e| e.to_string())?.into_iter().enumerate() {
        match result {
            Ok(ids) => {
                done.ids.extend(ids);
                done.bytes += sizes[at].get().copied().unwrap_or_default();
                done.files += 1;
            }
            Err(error) => done.errors.push((names[at].clone(), error)),
        }
    }
    if !options.no_sidecars && settings.build_sidecars_on_ingest && done.files > 0 {
        done.sidecars = Some(build_sidecars(&writer, &store, &config, Which::BOTH).to_json());
    }
    writer.close();
    Ok(done)
}

/// `parallel.auto_workers`: leaves an eighth of the processors free, and one
/// for writing.
fn fitting_workers() -> usize {
    let processors = std::thread::available_parallelism().map_or(4, |n| n.get());
    let free = (processors.div_ceil(8) + 1).max(2);
    processors.saturating_sub(free).max(1)
}

impl Done {
    fn print(&self, as_json: bool) -> ExitCode {
        let built = |name: &str| {
            let report = self.sidecars.as_ref()?;
            (!report[name].is_null()).then(|| name.to_string())
        };
        if as_json {
            let errors = self.errors.iter();
            let errors: Vec<Value> = errors
                .map(|(file, error)| json!({"file": file, "error": error}))
                .collect();
            let mut report = json!({
                "ok": self.errors.is_empty(),
                "files_processed": self.files,
                "gene_ids": self.ids,
                "bytes_written": self.bytes,
                "errors": errors,
            });
            if let Some(sidecars) = &self.sidecars {
                report["sidecars"] = sidecars.clone();
            }
            if self.is_canonical {
                report = wire::to_canonical(report.clone()).unwrap_or(report);
            }
            print_json(report);
        } else {
            println!("ingested {} file(s)", self.files);
            println!("  gene_ids: {}", self.ids.len());
            println!("  bytes:    {}", self.bytes);
            let built: Vec<String> = ["tagidx", "tantivy"]
                .into_iter()
                .filter_map(built)
                .collect();
            if !built.is_empty() {
                println!("  sidecars: {}", built.join(", "));
            }
            if !self.errors.is_empty() {
                println!("  failed:   {} file(s)", self.errors.len());
                for (file, error) in &self.errors {
                    println!("    - {file}: {error}");
                }
            }
        }
        match self.errors.is_empty() {
            true => ExitCode::SUCCESS,
            false => ExitCode::FAILURE,
        }
    }
}

/// As `json.dumps(…, indent=2, sort_keys=True)`: sorted names, ASCII only.
fn print_json(report: Value) {
    let text = serde_json::to_string_pretty(&sorted(report)).expect("a report has a form");
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        if c.is_ascii() {
            out.push(c);
        } else {
            for unit in c.encode_utf16(&mut [0; 2]) {
                out.push_str(&format!("\\u{unit:04x}"));
            }
        }
    }
    println!("{out}");
}

fn sorted(value: Value) -> Value {
    match value {
        Value::Object(fields) => {
            let fields: BTreeMap<String, Value> =
                fields.into_iter().map(|(k, v)| (k, sorted(v))).collect();
            Value::Object(fields.into_iter().collect())
        }
        Value::Array(items) => items.into_iter().map(sorted).collect(),
        other => other,
    }
}

// -- Finding files -----------------------------------------------------------

/// As Python's `Path` writes it: the system's separators, no `.` parts.
fn plain(path: &Path) -> PathBuf {
    let parts = path.components().filter(|part| *part != Component::CurDir);
    let path: PathBuf = parts.collect();
    match path.as_os_str().is_empty() {
        true => ".".into(),
        false => path,
    }
}

fn collect(root: &Path, options: &Options, endings: &[&str]) -> Vec<PathBuf> {
    let endings: HashSet<String> = endings
        .iter()
        .map(|e| format!(".{}", e.strip_prefix('.').unwrap_or(e)).to_lowercase())
        .collect();
    let is_wanted = |path: &Path| {
        let ending = path.extension().and_then(|e| e.to_str()).unwrap_or("\0");
        endings.contains(&format!(".{}", ending.to_lowercase()))
    };
    if root.is_file() {
        // One file, too: `ingest program.exe` would store nonsense.
        return Vec::from_iter(is_wanted(root).then(|| root.to_path_buf()));
    }
    let mut skipped: HashSet<String> = options.exclude_dir.iter().map(|d| lower(d)).collect();
    if !options.no_default_excludes {
        skipped.extend(SKIPPED.map(String::from));
    }
    let is_entered = |name: &str| {
        let name = lower(name);
        !skipped.contains(&name) && !name.ends_with(".egg-info")
    };
    let mut found = Vec::new();
    let mut folders = vec![root.to_path_buf()];
    while let Some(folder) = folders.pop() {
        // Python passes over what it may not read, too.
        for entry in std::fs::read_dir(&folder).into_iter().flatten().flatten() {
            let path = match folder.as_os_str() == "." {
                true => PathBuf::from(entry.file_name()),
                false => entry.path(),
            };
            let Ok(kind) = entry.file_type() else {
                continue;
            };
            // Links to folders are not followed: they can lead in a circle.
            let is_folder = kind.is_dir() || (kind.is_symlink() && path.is_dir());
            if !is_folder {
                if is_wanted(&path) && (options.recursive || path.is_file()) {
                    found.push(path);
                }
            } else if options.recursive
                && kind.is_dir()
                && is_entered(&entry.file_name().to_string_lossy())
            {
                folders.push(path);
            }
        }
    }
    found.sort_by_cached_key(|path| order(path));
    found
}

fn lower(name: &str) -> String {
    name.to_lowercase()
}

/// How Python sorts paths: part by part, on Windows without regard to case.
fn order(path: &Path) -> Vec<String> {
    path.components()
        .map(|part| {
            let part = part.as_os_str().to_string_lossy();
            match cfg!(windows) {
                true => part.to_lowercase(),
                false => part.into_owned(),
            }
        })
        .collect()
}
