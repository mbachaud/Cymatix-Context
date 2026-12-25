//! A record of what was delivered for each question, for looking up later
//! (`telemetry/trace.py`, format in `docs/specs/packet-trace-v0.md`).
//!
//! At level `metadata` a record names documents and holds keyed hashes, never
//! the question or a text. Records are written by a thread of their own, and
//! nothing that goes wrong here reaches an answer.

use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{sync_channel, Receiver, SyncSender, TrySendError};
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use hmac::{Hmac, Mac};
use indexmap::IndexMap;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::config::Config;
use crate::principal::Bound;
use crate::pytext::{lower, round_to, split_ws, strip};
use crate::store::{Reader, StoreError};
use crate::tiers::Contributions;

pub(crate) const SCHEMA_VERSION: &str = "0";
const FILE: &str = "packets.jsonl";
const KEY_FILE: &str = ".trace_key";
/// Records that may wait to be written.
const QUEUE: usize = 10_000;
/// Sessions whose last packet is remembered.
const MAX_SESSIONS: usize = 10_000;
const CLOSE_WITHIN: Duration = Duration::from_secs(1);

// -- Settings ----------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
pub struct Settings {
    pub enabled: bool,
    /// Questions and texts are recorded too.
    pub full: bool,
    pub folder: PathBuf,
    pub hash_chain: bool,
    pub sampler_ratio: f64,
    pub rotate_bytes: u64,
}

impl Settings {
    /// `CYMATIX_TRACE_*` goes before `[trace]`.
    pub fn new(config: &Config, store: &Path, env: &dyn Fn(&str) -> Option<String>) -> Self {
        let env = |name: &str| {
            let value = env(name)?;
            Some(strip(&value).to_string()).filter(|v| !v.is_empty())
        };
        let trace = &config.trace;
        let level = env("CYMATIX_TRACE_LEVEL").unwrap_or_else(|| trace.level.clone());
        let level = lower(&level);
        if !["off", "metadata", "full"].contains(&level.as_str()) {
            log::warn!("[trace] level '{level}' is unknown; using 'metadata'");
        }
        let is_on = env("CYMATIX_TRACE_ENABLED").map_or(trace.enabled, |v| v == "1");
        let folder = env("CYMATIX_TRACE_PATH").unwrap_or_else(|| trace.path.clone());
        Self {
            enabled: is_on && level != "off",
            full: level == "full",
            folder: match folder.is_empty() {
                true => store.with_file_name("traces"),
                false => folder.into(),
            },
            hash_chain: trace.hash_chain,
            sampler_ratio: trace.sampler_ratio,
            rotate_bytes: trace.rotate_bytes.max(1) as u64,
        }
    }

    pub fn level(&self) -> &'static str {
        if self.full {
            "full"
        } else {
            "metadata"
        }
    }
}

// -- What is recorded --------------------------------------------------------

/// The caller's place in a wider trace, from a W3C `traceparent` header.
#[derive(Debug, Clone, PartialEq)]
pub struct Parent {
    trace_id: String,
    span_id: String,
    flags: String,
}

impl Parent {
    /// `None` for a header that is not valid.
    pub fn parse(header: &str) -> Option<Self> {
        let header = strip(header).to_ascii_lowercase();
        let parts: Vec<&str> = header.split('-').collect();
        let [version, trace_id, span_id, flags] = parts[..] else {
            return None;
        };
        let is_hex = |text: &str, length: usize| {
            text.len() == length && text.bytes().all(|b| b.is_ascii_hexdigit())
        };
        let is_zero = |text: &str| text.bytes().all(|b| b == b'0');
        let is_valid = is_hex(version, 2)
            && is_hex(trace_id, 32)
            && is_hex(span_id, 16)
            && is_hex(flags, 2)
            && version != "ff"
            && !is_zero(trace_id)
            && !is_zero(span_id);
        is_valid.then(|| Self {
            trace_id: trace_id.into(),
            span_id: span_id.into(),
            flags: flags.into(),
        })
    }

    fn as_json(&self) -> Value {
        json!({
            "trace_id": self.trace_id,
            "parent_span_id": self.span_id,
            "trace_flags": self.flags,
        })
    }
}

/// A delivered document.
pub struct Chunk<'a> {
    pub gene_id: &'a str,
    pub text: &'a str,
    pub score: Option<f64>,
    pub source_kind: Option<&'a str>,
}

pub struct Packet<'a> {
    pub packet_id: &'a str,
    pub session: Option<&'a str>,
    pub query: &'a str,
    /// When it was asked.
    pub at: f64,
    /// The best first.
    pub chunks: Vec<Chunk<'a>>,
    /// What each search found, delivered or not.
    pub contrib: Option<&'a Contributions>,
    pub pool_total: Option<usize>,
    pub verdict: Value,
    pub total_ms: f64,
    pub parent: Option<Parent>,
    /// Of a caller who may only see the records of this one.
    pub org: Option<&'a str>,
}

/// Something an agent did with a packet.
pub struct Action<'a> {
    pub session: Option<&'a str>,
    pub tool: &'a str,
    pub args: &'a Value,
    /// Else the last one of the session.
    pub packet_id: Option<&'a str>,
    pub parent: Option<Parent>,
    pub org: Option<&'a str>,
}

/// Whether somebody may read this record. One without an organisation is only
/// for those who may read everything.
fn is_within(record: &Value, bound: &Bound) -> bool {
    match bound {
        Bound::Nothing => true,
        Bound::Org(org) => record["org_id"] == *org,
        Bound::NoOrg => false,
    }
}

// -- Recording ---------------------------------------------------------------

pub struct Tracer {
    settings: Settings,
    key: OnceLock<[u8; 32]>,
    config_hash: String,
    /// `None` once closed, and when nothing is recorded.
    queue: Mutex<Option<SyncSender<Map<String, Value>>>>,
    thread: Mutex<Option<JoinHandle<()>>>,
    is_dropping: AtomicBool,
    /// Session to its last packet, the oldest first.
    latest: Mutex<IndexMap<String, String>>,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Which settings an answer was given with, without the admin token.
fn config_hash(config: &Config) -> String {
    let mut shown = json!(config);
    shown["server"]["admin_token"] = match config.server.admin_token.is_empty() {
        true => "".into(),
        false => "<redacted>".into(),
    };
    hex(&Sha256::digest(shown.to_string()))
}

impl Tracer {
    pub fn open(settings: Settings, config: &Config) -> Self {
        let tracer = Self {
            key: OnceLock::new(),
            config_hash: config_hash(config),
            queue: Mutex::new(None),
            thread: Mutex::new(None),
            is_dropping: AtomicBool::new(false),
            latest: Mutex::default(),
            settings,
        };
        if tracer.settings.enabled {
            let (send, receive) = sync_channel(QUEUE);
            let journal = Journal::new(&tracer.settings);
            let thread = std::thread::Builder::new().name("trace".into());
            match thread.spawn(move || journal.run(receive)) {
                Ok(thread) => {
                    *lock(&tracer.thread) = Some(thread);
                    *lock(&tracer.queue) = Some(send);
                }
                Err(e) => log::warn!("no thread to record traces: {e}"),
            }
        }
        tracer
    }

    /// The tracer for these settings: the old one, when they are the same. Else
    /// the old one writes what is waiting and stops, so that two never write to
    /// one file. An answer that is being worked on just then is not recorded.
    pub fn with_settings(old: &Arc<Self>, settings: Settings, config: &Config) -> Arc<Self> {
        if old.settings == settings && old.config_hash == config_hash(config) {
            return old.clone();
        }
        old.close();
        let new = Self::open(settings, config);
        *lock(&new.latest) = lock(&old.latest).clone();
        Arc::new(new)
    }

    pub fn is_enabled(&self) -> bool {
        self.settings.enabled
    }

    /// `metadata` or `full`
    pub fn level(&self) -> &'static str {
        self.settings.level()
    }

    pub fn folder(&self) -> &Path {
        &self.settings.folder
    }

    /// Records a delivery, or not, as the sampler decides.
    pub fn emit(&self, packet: &Packet<'_>, reader: &Reader<'_>) {
        if !self.settings.enabled || !self.is_sampled() {
            return;
        }
        match self.packet_event(packet, reader) {
            Ok(event) => self.submit(event),
            Err(e) => log::warn!("a packet was not traced: {e}"),
        }
        if let Some(session) = packet.session {
            let mut latest = lock(&self.latest);
            latest.shift_remove(session);
            latest.insert(session.into(), packet.packet_id.into());
            if latest.len() > MAX_SESSIONS {
                latest.shift_remove_index(0);
            }
        }
    }

    fn is_sampled(&self) -> bool {
        let mut random = [0u8; 4];
        self.settings.sampler_ratio >= 1.0
            || getrandom::fill(&mut random).is_ok()
                && f64::from(u32::from_le_bytes(random)) / 4_294_967_296.0
                    < self.settings.sampler_ratio
    }

    fn packet_event(
        &self,
        packet: &Packet<'_>,
        reader: &Reader<'_>,
    ) -> Result<Map<String, Value>, TraceError> {
        let mut chunks = Vec::new();
        for (n, chunk) in packet.chunks.iter().enumerate() {
            let mut out = Map::new();
            let mut put = |name: &str, value: Value| {
                out.insert(name.into(), value);
            };
            put("chunk_id", chunk.gene_id.into());
            put("doc_id", chunk.gene_id.into());
            put("content_hash", self.hash(chunk.text)?.into());
            put("rank", (n + 1).into());
            if let Some(score) = chunk.score {
                put("score", round_to(score, 6).into());
            }
            if let Some(kind) = chunk.source_kind {
                put("source_kind", kind.into());
            }
            let tiers = packet.contrib.and_then(|c| c.get(chunk.gene_id));
            if let Some(tiers) = tiers.filter(|tiers| !tiers.is_empty()) {
                put("lane_contribs", json!(tiers));
            }
            if self.settings.full {
                put("text", chunk.text.into());
            }
            chunks.push(Value::Object(out));
        }
        let mut event = json!({
            "schema_version": SCHEMA_VERSION,
            "event": "packet",
            "packet_id": packet.packet_id,
            "pipeline_request_id": null,
            "session_id": packet.session,
            "ts": round_to(packet.at, 3),
            "level": self.settings.level(),
            "query_hash": self.hash(packet.query)?,
            "query_len_terms": split_ws(packet.query).len(),
            "replay": self.replay(reader)?,
            "chunks": chunks,
            "verdict": packet.verdict,
            "timing_ms": {"total": packet.total_ms},
        });
        let mut pool: IndexMap<&str, usize> = IndexMap::new();
        for tier in packet.contrib.into_iter().flatten().flat_map(|(_, t)| t) {
            *pool.entry(tier.0).or_insert(0) += 1;
        }
        if let Some(total) = packet.pool_total {
            pool.insert("pool_total", total);
        }
        if !pool.is_empty() {
            event["pool"] = json!(pool);
        }
        if let Some(org) = packet.org {
            event["org_id"] = org.into();
        }
        if let Some(parent) = &packet.parent {
            event["trace"] = parent.as_json();
        }
        if self.settings.full {
            event["query"] = packet.query.into();
        }
        Ok(object(event))
    }

    /// What it would take to get the same answer again.
    fn replay(&self, reader: &Reader<'_>) -> Result<Value, StoreError> {
        let count = reader.corpus_size()?;
        let last: i64 = reader
            .connection()
            .prepare_cached("SELECT COALESCE(MAX(rowid), 0) FROM genes")?
            .query_row([], |row| row.get(0))?;
        let state = hex(&Sha256::digest(format!("{count}:{last}")));
        Ok(json!({
            "index_fingerprint": state[..32],
            "doc_count": count,
            "config_hash": self.config_hash,
            "cymatix_version": concat!("rs-", env!("CARGO_PKG_VERSION")),
            "git_sha": option_env!("CYMATIX_BUILD_COMMIT"),
        }))
    }

    /// Records an action. Returns the packet it belongs to; the outer `None`
    /// when it could not be recorded.
    pub fn action(&self, action: &Action<'_>) -> Option<Option<String>> {
        if !self.settings.enabled {
            return None;
        }
        let latest = |session: &str| lock(&self.latest).get(session).cloned();
        let named = action.packet_id.filter(|id| !id.is_empty());
        let packet_id = match named {
            Some(id) => Some(id.to_string()),
            None => action.session.and_then(latest),
        };
        let args_hash = match self.hash(&ascii_json(&sorted(action.args))) {
            Ok(hash) => hash,
            Err(e) => {
                log::warn!("an action was not traced: {e}");
                return None;
            }
        };
        let mut keys: Vec<&String> = action
            .args
            .as_object()
            .into_iter()
            .flat_map(|o| o.keys())
            .collect();
        keys.sort();
        let mut event = json!({
            "schema_version": SCHEMA_VERSION,
            "event": "action",
            "packet_id": packet_id,
            "orphan": packet_id.is_none(),
            "session_id": action.session,
            "ts": round_to(seconds_now(), 3),
            "level": self.settings.level(),
            "tool_name": action.tool,
            "args_hash": args_hash,
            "args_keys": keys,
        });
        if let Some(parent) = &action.parent {
            event["trace"] = parent.as_json();
        }
        if let Some(org) = action.org {
            event["org_id"] = org.into();
        }
        if self.settings.full {
            event["args"] = action.args.clone();
        }
        self.submit(object(event));
        Some(packet_id)
    }

    fn submit(&self, event: Map<String, Value>) {
        let sent = match &*lock(&self.queue) {
            Some(queue) => queue.try_send(event),
            None => return,
        };
        match sent {
            Ok(()) => self.is_dropping.store(false, Ordering::Relaxed),
            // Said once, not ten thousand times.
            Err(TrySendError::Full(_)) => {
                if !self.is_dropping.swap(true, Ordering::Relaxed) {
                    log::warn!("traces come in faster than they are written; some are lost");
                }
            }
            Err(TrySendError::Disconnected(_)) => log::warn!("a trace was lost"),
        }
    }

    /// HMAC-SHA256 with this store's secret. The plain hash of a short
    /// question could be found by trying questions.
    fn hash(&self, text: &str) -> Result<String, TraceError> {
        let key = match self.key.get() {
            Some(key) => key,
            None => {
                let read = secret(&self.settings.folder)?;
                self.key.get_or_init(|| read)
            }
        };
        let mut hash = Hmac::<Sha256>::new_from_slice(key).expect("any length is a key");
        hash.update(text.as_bytes());
        Ok(hex(&hash.finalize().into_bytes()))
    }

    // -- Reading -------------------------------------------------------------

    /// The newest record about this packet, if it may be read.
    pub fn get(&self, packet_id: &str, bound: &Bound) -> Option<Value> {
        // In the search: one of somebody else must not hide the caller's own.
        let is_it = |record: &Value| record["packet_id"] == packet_id && is_within(record, bound);
        self.find(1, is_it).pop()
    }

    /// The newest records, at most 500, of one session or kind if asked.
    pub fn recent(
        &self,
        session: Option<&str>,
        limit: i64,
        event: Option<&str>,
        bound: &Bound,
    ) -> Vec<Value> {
        let is = |record: &Value, name: &str, wanted: Option<&str>| {
            wanted.is_none_or(|wanted| record[name] == wanted)
        };
        self.find(limit.clamp(1, 500) as usize, |record| {
            is(record, "session_id", session)
                && is(record, "event", event)
                && is_within(record, bound)
        })
    }

    fn find(&self, limit: usize, wanted: impl Fn(&Value) -> bool) -> Vec<Value> {
        match self.settings.enabled {
            true => newest(&self.settings.folder, limit, wanted),
            false => Vec::new(),
        }
    }

    /// Writes what is still waiting, for a few seconds at most.
    pub fn close(&self) {
        drop(lock(&self.queue).take());
        let Some(thread) = lock(&self.thread).take() else {
            return;
        };
        let started = Instant::now();
        while !thread.is_finished() && started.elapsed() < CLOSE_WITHIN {
            std::thread::sleep(Duration::from_millis(2));
        }
        if thread.is_finished() {
            let _ = thread.join();
        }
    }
}

impl Drop for Tracer {
    fn drop(&mut self) {
        self.close();
    }
}

/// The newest records in a folder of traces, whichever version wrote them.
pub fn newest(folder: &Path, limit: usize, wanted: impl Fn(&Value) -> bool) -> Vec<Value> {
    let mut found = Vec::new();
    for path in files_newest_first(folder) {
        let text = match fs::read(&path) {
            Ok(text) => text,
            Err(e) => {
                log::warn!("cannot read the traces in {}: {e}", path.display());
                continue;
            }
        };
        for line in text.rsplit(|b| *b == b'\n') {
            // A line that is half written or damaged is no record.
            let Ok(record) = serde_json::from_slice::<Value>(line) else {
                continue;
            };
            if wanted(&record) {
                found.push(record);
                if found.len() >= limit {
                    return found;
                }
            }
        }
    }
    found
}

/// Whether a record in this folder is about this question. `None` without the
/// secret to tell by.
pub fn is_question(folder: &Path, question: &str, recorded: &str) -> Option<bool> {
    let key = fs::read(folder.join(KEY_FILE)).ok()?;
    let mut hash = Hmac::<Sha256>::new_from_slice(&key).expect("any length is a key");
    hash.update(question.as_bytes());
    Some(hex(&hash.finalize().into_bytes()) == recorded)
}

pub fn files_newest_first(folder: &Path) -> Vec<PathBuf> {
    let mut old: Vec<PathBuf> = fs::read_dir(folder)
        .into_iter()
        .flatten()
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| {
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            name.starts_with("packets-") && name.ends_with(".jsonl")
        })
        .collect();
    old.sort();
    let live = Some(folder.join(FILE)).filter(|path| path.exists());
    live.into_iter().chain(old.into_iter().rev()).collect()
}

// -- Writing -----------------------------------------------------------------

#[derive(Debug)]
enum TraceError {
    File(io::Error),
    Store(StoreError),
}

impl std::fmt::Display for TraceError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::File(e) => e.fmt(f),
            Self::Store(e) => e.fmt(f),
        }
    }
}

impl From<io::Error> for TraceError {
    fn from(e: io::Error) -> Self {
        Self::File(e)
    }
}

impl From<StoreError> for TraceError {
    fn from(e: StoreError) -> Self {
        Self::Store(e)
    }
}

// -- Files ------------------------------------------------------------------
//
// Traces tell who asked for what, and at level `full` hold questions and
// texts, so on Unix only their owner may read them. On Windows they inherit
// the permissions of the folder they are in.

/// Makes the trace folder. One that exists keeps its permissions: it may be
/// shared with other programs.
fn make_folder(folder: &Path) -> io::Result<()> {
    if folder.is_dir() {
        return Ok(());
    }
    if let Some(parent) = folder.parent() {
        fs::create_dir_all(parent)?;
    }
    #[cfg_attr(not(unix), allow(unused_mut))]
    let mut new = fs::DirBuilder::new();
    #[cfg(unix)]
    std::os::unix::fs::DirBuilderExt::mode(&mut new, 0o700);
    match new.create(folder) {
        // Somebody else was faster.
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists && folder.is_dir() => Ok(()),
        made => made,
    }
}

/// How to open a file that, when new, only its owner may read.
fn owner_only() -> OpenOptions {
    #[cfg_attr(not(unix), allow(unused_mut))]
    let mut options = OpenOptions::new();
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    options
}

/// Whether this account may write to a trace file of `file_owner`. An
/// administrator may run the server on somebody's folder, but in a shared one a
/// file may be anybody's.
#[cfg(unix)]
fn is_ours(account: u32, file_owner: u32, folder_owner: u32) -> bool {
    file_owner == account || (account == 0 && file_owner == folder_owner)
}

/// Opens a file only its owner may read. On Unix it takes other accounts'
/// access away, and refuses what somebody who may write to the folder could
/// have planted there: a link, or a file of their own.
#[cfg(unix)]
fn open_private(path: &Path, options: &mut OpenOptions) -> io::Result<File> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};

    use rustix::fs::OFlags;

    // Without NONBLOCK, opening a pipe would wait for its other end.
    let flags = OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let file = options.custom_flags(flags.bits() as i32).open(path)?;
    let found = file.metadata()?;
    if !found.is_file() {
        return Err(io::Error::other("it is not a regular file"));
    }
    if found.nlink() != 1 {
        return Err(io::Error::other("it has another name as well"));
    }
    let folder = path.parent().filter(|folder| *folder != Path::new(""));
    let folder = fs::metadata(folder.unwrap_or(Path::new(".")))?;
    let account = rustix::process::geteuid().as_raw();
    if !is_ours(account, found.uid(), folder.uid()) {
        return Err(io::Error::other("it belongs to another account"));
    }
    if found.mode() & 0o077 != 0 {
        file.set_permissions(fs::Permissions::from_mode(0o600))?;
    }
    Ok(file)
}

#[cfg(not(unix))]
fn open_private(path: &Path, options: &mut OpenOptions) -> io::Result<File> {
    options.open(path)
}

/// Takes other accounts' access to files that earlier versions wrote.
#[cfg(unix)]
fn close_old_files(folder: &Path) {
    // The current one too: if it is full, it is renamed before it is written to.
    for path in files_newest_first(folder) {
        if let Err(e) = open_private(&path, owner_only().read(true)) {
            log::warn!("other accounts may be able to read {}: {e}", path.display());
        }
    }
}

#[cfg(not(unix))]
fn close_old_files(_folder: &Path) {}

/// The secret of this folder, made when there is none.
fn secret(folder: &Path) -> io::Result<[u8; 32]> {
    make_folder(folder)?;
    let path = folder.join(KEY_FILE);
    match owner_only().write(true).create_new(true).open(&path) {
        Ok(mut file) => {
            let mut key = [0; 32];
            getrandom::fill(&mut key).map_err(|e| io::Error::other(e.to_string()))?;
            file.write_all(&key)?;
            Ok(key)
        }
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            let key = fs::read(&path)?;
            // Python uses a key of any length; both only ever write this one.
            key.try_into()
                .map_err(|_| io::Error::other(format!("{} is damaged", path.display())))
        }
        Err(e) => Err(e),
    }
}

/// The file records are added to.
struct Journal {
    folder: PathBuf,
    rotate_bytes: u64,
    has_chain: bool,
    /// The hash of the line before.
    last: Option<String>,
    has_closed_old_files: bool,
}

impl Journal {
    fn new(settings: &Settings) -> Self {
        Self {
            folder: settings.folder.clone(),
            rotate_bytes: settings.rotate_bytes,
            has_chain: settings.hash_chain,
            last: None,
            has_closed_old_files: false,
        }
    }

    fn run(mut self, records: Receiver<Map<String, Value>>) {
        for record in records {
            if let Err(e) = self.write(record) {
                log::warn!("a trace was not written: {e}");
            }
        }
    }

    fn write(&mut self, mut record: Map<String, Value>) -> io::Result<()> {
        make_folder(&self.folder)?;
        if !self.has_closed_old_files {
            close_old_files(&self.folder);
            self.has_closed_old_files = true;
        }
        let path = self.folder.join(FILE);
        if self.has_chain {
            if self.last.is_none() {
                self.last = last_line(&path)?.map(|line| hex(&Sha256::digest(line)));
            }
            record.insert("prev_hash".into(), json!(self.last));
        }
        let line = ascii_json(&Value::Object(record));
        if fs::metadata(&path).is_ok_and(|m| m.len() >= self.rotate_bytes) {
            fs::rename(&path, self.name_for_old())?;
        }
        let mut file = open_private(&path, owner_only().append(true).create(true))?;
        file.write_all(format!("{line}\n").as_bytes())?;
        if self.has_chain {
            self.last = Some(hex(&Sha256::digest(line)));
        }
        Ok(())
    }

    fn name_for_old(&self) -> PathBuf {
        let stamp = utc_stamp(seconds_now() as i64);
        let name = |n: usize| match n {
            0 => format!("packets-{stamp}.jsonl"),
            n => format!("packets-{stamp}-{n}.jsonl"),
        };
        let mut paths = (0..).map(|n| self.folder.join(name(n)));
        paths
            .find(|path| !path.exists())
            .expect("some name is free")
    }
}

fn last_line(path: &Path) -> io::Result<Option<String>> {
    let file = match File::open(path) {
        Ok(file) => file,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e),
    };
    let mut last = None;
    // Python writes Windows line ends on Windows; `lines` takes both off.
    for line in BufReader::new(file).lines() {
        last = Some(line?).filter(|line| !line.is_empty()).or(last);
    }
    Ok(last)
}

fn seconds_now() -> f64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.unwrap_or_default().as_secs_f64()
}

/// `20261223T190501`
pub fn utc_stamp(seconds: i64) -> String {
    let time = crate::clock::utc(seconds as f64).replace(' ', "T");
    time.replace(['-', ':'], "")
}

fn object(value: Value) -> Map<String, Value> {
    match value {
        Value::Object(fields) => fields,
        _ => unreachable!("a record is an object"),
    }
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// JSON as Python writes it, with nothing but ASCII in it. Python's reader
/// would end a line at some other characters.
fn ascii_json(value: &Value) -> String {
    let json = value.to_string();
    if json.is_ascii() {
        return json;
    }
    let mut out = String::with_capacity(json.len() * 2);
    for c in json.chars() {
        if c.is_ascii() {
            out.push(c);
        } else {
            for unit in c.encode_utf16(&mut [0; 2]) {
                out.push_str(&format!("\\u{unit:04x}"));
            }
        }
    }
    out
}

/// The same with the fields of every object in order.
fn sorted(value: &Value) -> Value {
    match value {
        Value::Object(fields) => {
            let mut fields: Vec<_> = fields.iter().collect();
            fields.sort_by_key(|(name, _)| *name);
            let fields = fields.into_iter();
            Value::Object(fields.map(|(k, v)| (k.clone(), sorted(v))).collect())
        }
        Value::Array(items) => items.iter().map(sorted).collect(),
        other => other.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stamps_are_dates() {
        assert_eq!(utc_stamp(0), "19700101T000000");
        assert_eq!(utc_stamp(951_782_399), "20000228T235959");
        assert_eq!(utc_stamp(951_782_400), "20000229T000000");
        assert_eq!(utc_stamp(1_798_000_000), "20261223T042640");
        assert_eq!(utc_stamp(1_798_761_599), "20261231T235959");
    }

    #[test]
    fn json_is_ascii() {
        let value = json!({"é": "\u{2028}🚀\"\n"});
        let text = ascii_json(&value);
        assert_eq!(text, r#"{"\u00e9":"\u2028\ud83d\ude80\"\n"}"#);
        assert_eq!(serde_json::from_str::<Value>(&text).unwrap(), value);
    }

    #[cfg(unix)]
    mod modes {
        use std::os::unix::fs::PermissionsExt;

        use super::*;

        fn mode(path: &Path) -> u32 {
            fs::metadata(path).unwrap().permissions().mode() & 0o777
        }

        /// A new folder that others may read.
        fn open_folder(name: &str) -> PathBuf {
            let name = format!("cymatix-trace-{name}-{}", std::process::id());
            let folder = std::env::temp_dir().join(name);
            let _ = fs::remove_dir_all(&folder);
            fs::create_dir(&folder).unwrap();
            fs::set_permissions(&folder, fs::Permissions::from_mode(0o755)).unwrap();
            folder
        }

        fn journal(folder: &Path, rotate_bytes: u64) -> Journal {
            Journal {
                folder: folder.into(),
                rotate_bytes,
                has_chain: false,
                last: None,
                has_closed_old_files: false,
            }
        }

        #[test]
        fn only_the_owner_can_read_new_traces() {
            for makes_key_first in [true, false] {
                let store = open_folder("new");
                let folder = store.join("traces");
                if makes_key_first {
                    secret(&folder).unwrap();
                }
                let mut journal = journal(&folder, 1);
                for n in 0..3 {
                    journal.write(object(json!({ "n": n }))).unwrap();
                }
                let files = files_newest_first(&folder);
                assert_eq!(files.len(), 3);
                assert!(files.iter().all(|file| mode(file) == 0o600));
                assert_eq!(mode(&folder), 0o700);
                assert_eq!(mode(&store), 0o755);
                fs::remove_dir_all(store).unwrap();
            }
        }

        #[test]
        fn traces_of_earlier_versions_become_private() {
            let folder = open_folder("old");
            let names = [
                "packets.jsonl",
                "packets-20261001T000000.jsonl",
                "notes.jsonl",
            ];
            let files = names.map(|name| folder.join(name));
            for file in &files {
                fs::write(file, "{}\n").unwrap();
                fs::set_permissions(file, fs::Permissions::from_mode(0o644)).unwrap();
            }
            let mut journal = journal(&folder, 1 << 20);
            journal.write(object(json!({}))).unwrap();
            // Neither of the last two is ours: a file of another name, and a
            // folder that was there.
            assert_eq!(files.map(|file| mode(&file)), [0o600, 0o600, 0o644]);
            assert_eq!(mode(&folder), 0o755);
            fs::remove_dir_all(folder).unwrap();
        }

        /// It is renamed before anything is written to it.
        #[test]
        fn a_full_journal_of_an_earlier_version_becomes_private() {
            let folder = open_folder("full");
            let live = folder.join(FILE);
            fs::write(&live, "{}\n".repeat(100)).unwrap();
            fs::set_permissions(&live, fs::Permissions::from_mode(0o644)).unwrap();
            let mut journal = journal(&folder, 100);
            journal.write(object(json!({}))).unwrap();
            let files = files_newest_first(&folder);
            assert_eq!(files.len(), 2);
            assert!(files.iter().all(|file| mode(file) == 0o600));
            fs::remove_dir_all(folder).unwrap();
        }

        /// Others may be able to write to the folder `[trace] path` names.
        #[test]
        fn a_planted_link_is_not_followed() {
            for is_hard in [false, true] {
                let folder = open_folder("link");
                let mine = folder.join("mine.txt");
                fs::write(&mine, "keep\n").unwrap();
                fs::set_permissions(&mine, fs::Permissions::from_mode(0o644)).unwrap();
                for name in ["packets.jsonl", "packets-20261001T000000.jsonl"] {
                    let at = folder.join(name);
                    match is_hard {
                        true => fs::hard_link(&mine, at).unwrap(),
                        false => std::os::unix::fs::symlink(&mine, at).unwrap(),
                    }
                }
                let mut journal = journal(&folder, 1 << 20);
                assert!(journal.write(object(json!({}))).is_err());
                assert_eq!(fs::read_to_string(&mine).unwrap(), "keep\n");
                assert_eq!(mode(&mine), 0o644);
                fs::remove_dir_all(folder).unwrap();
            }
        }

        #[test]
        fn whose_trace_files_are_written() {
            assert!(is_ours(7, 7, 0));
            assert!(!is_ours(7, 8, 7));
            assert!(!is_ours(7, 8, 8));
            assert!(is_ours(0, 0, 8));
            assert!(is_ours(0, 8, 8));
            assert!(!is_ours(0, 8, 0));
            assert!(!is_ours(0, 8, 9));
        }
    }

    #[test]
    fn a_full_queue_does_not_block() {
        let settings = Settings {
            enabled: true,
            full: false,
            folder: PathBuf::from("never-written"),
            hash_chain: false,
            sampler_ratio: 1.0,
            rotate_bytes: 1,
        };
        let tracer = Tracer {
            settings,
            key: OnceLock::new(),
            config_hash: String::new(),
            queue: Mutex::new(None),
            thread: Mutex::new(None),
            is_dropping: AtomicBool::new(false),
            latest: Mutex::default(),
        };
        // Nobody takes anything out of this one.
        let (send, receive) = sync_channel(3);
        *lock(&tracer.queue) = Some(send);
        let started = Instant::now();
        for n in 0..1000 {
            tracer.submit(object(json!({ "n": n })));
        }
        assert!(started.elapsed() < Duration::from_secs(5));
        assert_eq!(receive.try_iter().count(), 3);
        // Once there is room, records are taken again.
        tracer.submit(object(json!({})));
        assert_eq!(receive.try_iter().count(), 1);
    }
}
