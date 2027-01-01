//! Answers requests: reads their fields the way the Python routes do, and
//! builds the bodies they send (`server/routes_context.py`).

use std::borrow::Cow;
use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::path::Path;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use indexmap::IndexMap;
use rusqlite::{params_from_iter, Connection, OptionalExtension, Transaction};
use serde_json::{json, Map, Value};

use crate::build_sidecars::{Refresher, SidecarReport};
use crate::clock::Clock;
use crate::config::{Config, ProfileError};
use crate::delivery::{delivery_session, manifest};
use crate::dump::StageDump;
use crate::erase::{self, Erased, Selection};
use crate::exchange::{self, Exchange};
use crate::files::resolved;
use crate::filing::{party_of_org, Local, Refused, Who};
use crate::ingest::{self, Ingestor, Item};
use crate::inspect::{self, Expand, Search, DIRECTIONS, PROFILES};
use crate::know::{
    calibration_age_days, calibration_warnings, decide_for_window, is_calibration_stale, Basis,
    KnowBlock, MissBlock, MtimeCache, Verdict,
};
use crate::know_own::{self, Calibration, Own};
use crate::learning::{synthetic_session, tier_totals, write_tail, Label, TailWrites};
use crate::marks::{self, About, Draw, Mark, NotMarked};
use crate::merge;
use crate::metrics::{self, Agents};
use crate::packet::{build_packet, PacketRequest};
use crate::party;
use crate::policy::{self, Incoming, Policy};
use crate::principal::{Bound, Viewer};
use crate::pytext::{self, fmt_fixed, round_to};
use crate::recent::{Recent, Stages};
use crate::registry;
use crate::signals::{is_true, py_int as whole, py_str};
use crate::store::{placeholders, wait_for_the_last_server, Reader, Store, StoreError};
use crate::sync::{self, PassReport, Sync};
use crate::tcm::Sessions;
use crate::trace::{self, Chunk, Parent, Settings, Tracer};
use crate::upkeep;
use crate::upsert::{upsert, Gate, GateRules, NewDocument};
use crate::window::{build_window, Window, WindowRequest};
use crate::wire::to_canonical;
use crate::writer::{Checkpoint, Writer};

#[derive(Debug)]
pub enum EngineError {
    Store(StoreError),
    /// `[budget] context_max_chars` leaves no room for a packet's own fields.
    PacketTooSmall,
    /// The answer has no form in the canonical vocabulary.
    Wire(String),
}

impl fmt::Display for EngineError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Store(e) => e.fmt(f),
            Self::PacketTooSmall => {
                f.write_str("context_max_chars is too small for packet metadata")
            }
            Self::Wire(e) => f.write_str(e),
        }
    }
}

impl std::error::Error for EngineError {}

impl From<StoreError> for EngineError {
    fn from(e: StoreError) -> Self {
        Self::Store(e)
    }
}

/// What goes back to the caller.
#[derive(Debug)]
pub struct Answer {
    pub status: u16,
    pub body: Value,
    /// Also sent as a header; `None` for a refused request.
    pub packet_id: Option<String>,
}

type Fields = Map<String, Value>;

/// Where a request came from.
#[derive(Clone, Copy)]
pub struct Caller<'a> {
    pub address: &'a str,
    /// The `traceparent` header, if any.
    pub traceparent: Option<&'a str>,
    /// The `X-Cymatix-Agent` header, if any.
    pub agent: Option<&'a str>,
}

impl Default for Caller<'_> {
    fn default() -> Self {
        Self {
            address: "127.0.0.1",
            traceparent: None,
            agent: None,
        }
    }
}

/// What a person or a program at this computer asks (`api.py`). It sees the
/// documents of every party.
#[derive(Default)]
pub struct Look<'a> {
    pub query: &'a str,
    /// At most about this many documents.
    pub k: Option<i64>,
    /// How the reader is told to read them.
    pub decoder: Option<&'a str>,
    /// The store may learn from the question.
    pub learns: bool,
}

pub struct Found {
    pub text: String,
    pub gene_ids: Vec<String>,
    pub est_tokens: i64,
}

/// An answer and how it came about.
pub struct Explained {
    pub window: Window,
    pub verdict: Verdict,
    /// What every step of the search left over.
    pub stages: Value,
}

/// Context for a chat.
pub struct ChatContext {
    pub text: String,
    /// How the model should read it.
    pub prompt: String,
    /// It is arranged for a small model.
    pub has_slate: bool,
    /// Too few documents to stand in for what was said before.
    pub is_new_store: bool,
    /// Whose chat it is.
    pub party: Option<String>,
    pub gene_ids: Vec<String>,
}

const CALLER_CLASSES: [&str; 3] = ["generic", "small_moe", "frontier"];

/// Whether an engine may write to its store.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Access {
    /// Writes nothing at all, and also opens stores of an older version.
    ReadOnly,
    /// What the store knows does not change. Who works with it, and what they
    /// were sent, is still written down.
    Frozen,
    ReadWrite,
}

/// What came of a heartbeat.
#[derive(Debug, PartialEq, Eq)]
pub enum Heard {
    /// Nobody has registered under this id.
    Unknown,
    /// The caller may not speak for them.
    NotTheirs,
    /// With the id of the note, if there is one.
    Noted(Option<String>),
    /// They are there, but the note may not be stored.
    Denied(String),
}

/// Of these documents the ones the caller may see, of their own organisation.
fn within_reach(
    tx: &Transaction<'_>,
    mut ids: Vec<String>,
    bound: Bound,
    scope: Option<&crate::scope::Scope>,
) -> Result<Vec<String>, StoreError> {
    match bound {
        Bound::Nothing => {}
        Bound::NoOrg => ids.clear(),
        Bound::Org(org) => {
            let of_org = Selection {
                ids: Some(ids),
                org: Some(org),
                ..Selection::default()
            };
            ids = of_org.find(tx)?;
        }
    }
    if let Some(scope) = scope {
        let visible = scope.visible(tx, has_owners(tx)?, &ids)?;
        ids.retain(|id| visible.contains(id));
    }
    Ok(ids)
}

fn has_owners(tx: &Transaction<'_>) -> Result<bool, StoreError> {
    let has_owners = "SELECT 1 FROM sqlite_master WHERE name = 'gene_attribution'";
    Ok(tx.prepare_cached(has_owners)?.exists([])?)
}

/// Of these documents the ones of this party, or without a party those that
/// nobody owns: an ingest replaces only what is the caller's own.
fn owned_alike(
    tx: &Transaction<'_>,
    mut ids: Vec<String>,
    party: Option<&str>,
) -> Result<Vec<String>, StoreError> {
    if !has_owners(tx)? {
        if party.is_some() {
            ids.clear();
        }
        return Ok(ids);
    }
    let mut owner = tx.prepare_cached("SELECT party_id FROM gene_attribution WHERE gene_id = ?")?;
    let mut own = Vec::with_capacity(ids.len());
    for id in ids {
        let found: Option<String> = owner.query_row([&id], |row| row.get(0)).optional()?;
        if found.as_deref() == party {
            own.push(id);
        }
    }
    Ok(own)
}

/// Why nothing was stored.
#[derive(Debug)]
pub enum NotIngested {
    /// The request says who ingests, but that is nobody known.
    Nobody,
    /// Nothing may be added to this store.
    Frozen,
    /// Who signed in may not store it under this name.
    Refused(&'static str),
    /// It may not be stored, by the rules somebody set.
    Denied(String),
    Failed(String),
}

/// One store and its settings, shared by all requests.
pub struct Engine {
    config: Config,
    store: Arc<Store>,
    /// `None` when the store was opened read-only.
    writer: Option<Arc<Writer>>,
    access: Access,
    clock: Arc<dyn Clock>,
    /// Who an anonymous caller is.
    local_party: Option<String>,
    modified: Arc<MtimeCache>,
    sessions: Arc<Sessions>,
    gate: Arc<GateRules>,
    /// Or which setting keeps this engine from ingesting.
    ingestor: Arc<Result<Ingestor, String>>,
    /// Who ingests when a request does not say.
    local: Local,
    /// Keeps the store in step with folders, when `[sync]` is on.
    sync: Option<Arc<Sync>>,
    /// How many exchanges were saved.
    learned: Arc<AtomicI64>,
    tracer: Arc<Tracer>,
    recent: Arc<Recent>,
    agents: Arc<Agents>,
    /// Who asks, and what they may see.
    viewer: Viewer,
    /// Who decides what may be stored.
    policy: Option<Arc<dyn Policy>>,
}

impl Engine {
    pub fn open(
        store: &Path,
        config: Config,
        access: Access,
        clock: Arc<dyn Clock>,
        env: &dyn Fn(&str) -> Option<String>,
    ) -> Result<Self, StoreError> {
        wait_for_the_last_server(store);
        let writer = open_writer(store, &config, access, &clock)?;
        let mut traces = Settings::new(&config, store, env);
        traces.enabled &= access != Access::ReadOnly;
        let gate = Arc::new(GateRules::new(&config)?);
        let local_party = local_party(&config, env);
        let ingestor = config
            .check_ingest(env)
            .map_err(|e| e.to_string())
            .map(|()| Ingestor::new(Arc::new(config.clone()), gate.clone(), clock.clone(), env));
        let sync = writer.as_ref().filter(|_| access == Access::ReadWrite);
        let store = Arc::new(Store::open(store, &config)?);
        let config = with_own_calibration(config, &store)?;
        Ok(Self {
            tracer: Arc::new(Tracer::open(traces, &config)),
            access,
            gate,
            ingestor: Arc::new(ingestor),
            local: Local::new(local_party.clone(), env),
            sync: sync.and_then(|writer| folder_sync(&config, writer).map(Arc::new)),
            store,
            writer: writer.map(Arc::new),
            local_party,
            config,
            clock,
            modified: Arc::default(),
            sessions: Arc::default(),
            learned: Arc::default(),
            recent: Arc::new(Recent::new(env)),
            agents: Arc::new(Agents::new(env)),
            viewer: Viewer::default(),
            policy: None,
        })
    }

    /// An engine with the same settings on another store. It keeps no folders
    /// in step: those belong to the store this server was started with.
    pub fn with_store(&self, store: &Path, access: Access) -> Result<Self, StoreError> {
        let writer = open_writer(store, &self.config, access, &self.clock)?;
        let store = Arc::new(Store::open(store, &self.config)?);
        let config = with_own_calibration(self.config.clone(), &store)?;
        Ok(Self {
            tracer: self.tracer.clone(),
            access,
            gate: self.gate.clone(),
            ingestor: self.ingestor.clone(),
            local: self.local.clone(),
            sync: None,
            store,
            writer: writer.map(Arc::new),
            local_party: self.local_party.clone(),
            config,
            clock: self.clock.clone(),
            modified: Arc::default(),
            sessions: Arc::default(),
            learned: self.learned.clone(),
            recent: self.recent.clone(),
            agents: self.agents.clone(),
            viewer: Viewer::default(),
            policy: self.policy.clone(),
        })
    }

    /// The same engine with other settings, on the store it has open. Those
    /// that a running server cannot change must be the same in both.
    pub fn with_config(
        &self,
        mut config: Config,
        env: &dyn Fn(&str) -> Option<String>,
    ) -> Result<Self, StoreError> {
        // Made again soon if the new settings change answers.
        config.know.own = self.config.know.own.clone();
        let gate = Arc::new(GateRules::new(&config)?);
        let ingestor = config
            .check_ingest(env)
            .map_err(|e| e.to_string())
            .map(|()| {
                let config = Arc::new(config.clone());
                Ingestor::new(config, gate.clone(), self.clock.clone(), env)
            });
        let mut traces = Settings::new(&config, self.store.path(), env);
        traces.enabled &= self.access != Access::ReadOnly;
        if config.trace.path == self.config.trace.path {
            // Also after this server went on with another store.
            traces.folder = self.tracer.folder().into();
        }
        Ok(Self {
            tracer: Tracer::with_settings(&self.tracer, traces, &config),
            access: self.access,
            gate,
            ingestor: Arc::new(ingestor),
            local: self.local.clone(),
            sync: self.sync.clone(),
            store: self.store.clone(),
            writer: self.writer.clone(),
            local_party: self.local_party.clone(),
            config,
            clock: self.clock.clone(),
            modified: self.modified.clone(),
            sessions: self.sessions.clone(),
            learned: self.learned.clone(),
            recent: self.recent.clone(),
            agents: self.agents.clone(),
            viewer: Viewer::default(),
            policy: self.policy.clone(),
        })
    }

    /// The same engine for one caller: it answers with nothing they may not
    /// see. For a request, not to be kept.
    pub fn seen_by(&self, viewer: Viewer) -> Self {
        let modified = match viewer.limit() {
            None => self.modified.clone(),
            // Whoever stores a document names its file, and would be told
            // whether there is one.
            Some(_) => {
                let roots = self.config.sync.roots.iter();
                let roots = roots.filter(|_| self.config.sync.enabled);
                Arc::new(MtimeCache::below(
                    roots.map(|root| resolved(root)).collect(),
                ))
            }
        };
        Self {
            config: self.config.clone(),
            store: self.store.clone(),
            writer: self.writer.clone(),
            access: self.access,
            clock: self.clock.clone(),
            local_party: self.local_party.clone(),
            modified,
            sessions: self.sessions.clone(),
            gate: self.gate.clone(),
            ingestor: self.ingestor.clone(),
            local: self.local.clone(),
            sync: self.sync.clone(),
            learned: self.learned.clone(),
            tracer: self.tracer.clone(),
            recent: self.recent.clone(),
            agents: self.agents.clone(),
            viewer,
            policy: self.policy.clone(),
        }
    }

    /// The same engine, which stores only what `policy` allows.
    pub fn with_policy(self, policy: Arc<dyn Policy>) -> Self {
        Self {
            policy: Some(policy),
            ..self
        }
    }

    pub fn viewer(&self) -> &Viewer {
        &self.viewer
    }

    fn reader(&self) -> Result<Reader<'_>, StoreError> {
        self.store.reader_for(self.viewer.limit())
    }

    /// The organisation a record of this caller is filed under.
    fn bound_org(&self) -> Option<String> {
        match self.viewer.bound() {
            Bound::Org(org) => Some(org),
            Bound::Nothing | Bound::NoOrg => None,
        }
    }

    /// How long the parts of the last answers took.
    pub fn recent(&self) -> &Recent {
        &self.recent
    }

    pub fn config(&self) -> &Config {
        &self.config
    }

    pub fn store(&self) -> &Store {
        &self.store
    }

    pub fn tracer(&self) -> &Tracer {
        &self.tracer
    }

    /// Reads the store as it is now. `job` also gets the time.
    pub fn read<T>(
        &self,
        job: impl FnOnce(&Connection, f64) -> Result<T, StoreError>,
    ) -> Result<T, StoreError> {
        let reader = self.reader()?;
        job(reader.connection(), self.clock.now())
    }

    /// Changes the store in one transaction, and returns once it is stored.
    pub fn write<T: Send + 'static>(
        &self,
        job: impl FnOnce(&Transaction<'_>, f64) -> Result<T, StoreError> + Send + 'static,
    ) -> Result<T, StoreError> {
        let writer = self.writer.as_ref().ok_or(StoreError::ReadOnly)?;
        let now = self.clock.now();
        writer.write(move |tx| job(tx, now))
    }

    /// Stores a document, or replaces the one with its id. Returns the id.
    pub fn store_document(&self, new: NewDocument, gate: Gate) -> Result<String, StoreError> {
        let (rules, config) = (self.gate.clone(), self.config.clone());
        if self.access == Access::Frozen {
            let id = new.gene_id.clone().filter(|id| !id.is_empty());
            return Ok(id.unwrap_or_else(|| crate::upsert::gene_id(&new.content)));
        }
        self.write(move |tx, now| upsert(tx, new, gate, &rules, &config, now))
    }

    /// Saves a question and its answer. Returns at once; the writer does the
    /// work when it comes to it, after the policy has seen both.
    pub fn learn(&self, query: String, response: String, party: Option<String>) {
        let bound = self.viewer.bound();
        if self.content_writer().is_none() || bound == Bound::NoOrg {
            return;
        }
        let party = match bound {
            Bound::Org(_) => self.party_or(party),
            _ => party,
        };
        let exchange = Exchange {
            query,
            response,
            party,
            org: self.bound_org(),
        };
        let Some(policy) = self.policy.clone() else {
            return self.save(exchange);
        };
        let this = self.seen_by(self.viewer.clone());
        let check = move || {
            let checked = |text: String| {
                let verdict = policy.decide(&Incoming {
                    principal: this.viewer.principal.as_deref(),
                    content: &text,
                    content_type: "chat",
                    metadata: None,
                });
                match verdict {
                    policy::Verdict::Allowed(changes) => Some(changes.content.unwrap_or(text)),
                    policy::Verdict::Denied(_) | policy::Verdict::Unknown => None,
                }
            };
            match (checked(exchange.query), checked(exchange.response)) {
                (Some(query), Some(response)) => this.save(Exchange {
                    query,
                    response,
                    party: exchange.party,
                    org: exchange.org,
                }),
                _ => log::info!("a chat was not saved: the policy does not allow it"),
            }
        };
        let thread = std::thread::Builder::new().name("cymatix-policy".into());
        if let Err(e) = thread.spawn(check) {
            log::warn!("a chat was not saved: {e}");
        }
    }

    fn save(&self, exchange: Exchange) {
        let Some(writer) = self.content_writer() else {
            return;
        };
        self.learned.fetch_add(1, Ordering::Relaxed);
        let (rules, config) = (self.gate.clone(), self.config.clone());
        let clock = self.clock.clone();
        writer.submit(move |tx| exchange::save(tx, &exchange, &rules, &config, clock.now()));
    }

    /// `POST /ingest`, for a `content` that is text with something in it.
    pub fn ingest(&self, fields: &Fields) -> Result<Value, NotIngested> {
        if self.content_writer().is_none() {
            return Err(NotIngested::Frozen);
        }
        let failed = |e: StoreError| NotIngested::Failed(e.to_string());
        let ingestor = self.ingestor.as_ref().as_ref();
        let ingestor = ingestor.map_err(|e| NotIngested::Failed(e.clone()))?;
        let org_of = |party: &str| self.read(|conn, _| registry::org_of(conn, party));
        let who = Who::read_for(fields, &self.viewer, org_of);
        let who = Arc::new(who.map_err(|Refused(why)| NotIngested::Refused(why))?);
        let content_type = match fields.get("content_type") {
            None => "text".into(),
            Some(Value::Null) => String::new(),
            Some(value) => py_str(value),
        };
        let changed;
        let fields = match self.checked(fields, &content_type)? {
            Some(checked) => {
                changed = checked;
                &changed
            }
            None => fields,
        };
        let filing = if who.is_open() {
            let (asked, local) = (who.clone(), self.local.clone());
            let filing = self.write(move |tx, now| asked.complete(tx, &local, now));
            filing.unwrap_or_else(|e| {
                log::warn!("who ingests could not be recorded: {e}");
                who.as_said_here(&self.local)
            })
        } else {
            who.as_said(&self.local)
        };
        let owner = {
            let reader = self.reader().map_err(failed)?;
            let owner = who.owner(&filing, reader.connection());
            owner.map_err(|_| NotIngested::Nobody)?
        };

        let metadata = match fields.get("metadata").filter(|value| is_true(value)) {
            None => None,
            Some(Value::Object(metadata)) => Some(metadata),
            Some(_) => return Err(NotIngested::Failed("metadata is not an object".into())),
        };
        let item = Item {
            text: fields
                .get("content")
                .and_then(Value::as_str)
                .unwrap_or_default(),
            content_type: &content_type,
            metadata,
        };
        // `supersede`: this text replaces what its source held before. Asked
        // for it needs a source; not said, a file (`metadata.path`) is replaced
        // and a mere `source_id`, which may stand for many texts, is not.
        let source = || ingest::source(metadata).map_err(NotIngested::Failed);
        let replaces = match fields.get("supersede") {
            Some(asked) if !is_true(asked) => None,
            Some(_) => match source()? {
                Some(source) if !source.is_empty() => Some(source.to_string()),
                _ => {
                    let text = "supersede needs metadata.source_id or metadata.path";
                    return Err(NotIngested::Failed(text.into()));
                }
            },
            None if !self.config.ingestion.supersede_same_path => None,
            None => match metadata.and_then(|m| m.get("path")).filter(|p| is_true(p)) {
                Some(_) => source()?.filter(|s| !s.is_empty()).map(String::from),
                None => None,
            },
        };
        let (bound, scope) = (self.viewer.bound(), self.viewer.limit());
        let tagged = ingestor.prepare(&item).map_err(NotIngested::Failed)?;
        let names_anyone = filing.names_anyone();
        let (rules, config) = (ingestor.rules.clone(), ingestor.config.clone());
        let asked = Instant::now();
        let stored = self.write(move |tx, now| {
            let started = Instant::now();
            let before = match &replaces {
                Some(source) => Some(ingest::versions(tx, source)?),
                None => None,
            };
            let ids = ingest::store(tx, tagged, owner.as_ref(), &rules, &config, now)?;
            let filed = match &owner {
                Some(owner) => filing.record(tx, owner, &ids, now)?,
                None => 0,
            };
            let hidden = match before {
                None => None,
                Some(before) => {
                    let party = owner.as_ref().map(|owner| owner.party.as_str());
                    let may = |tx: &Transaction<'_>, ids: Vec<String>| {
                        let ids = within_reach(tx, ids, bound, scope.as_deref())?;
                        owned_alike(tx, ids, party)
                    };
                    Some(ingest::supersede(tx, before, &ids, may)?)
                }
            };
            Ok((ids, filed, hidden, started.elapsed()))
        });
        let (ids, filed, hidden, storing) = stored.map_err(failed)?;
        ingest::report("ingest_upsert", storing);
        ingest::report("ingest_commit", asked.elapsed().saturating_sub(storing));
        let mut done = json!({"gene_ids": ids, "count": ids.len()});
        if names_anyone {
            done["attributed"] = filed.into();
        }
        // Unasked, an ingest that replaced nothing answers as it always did.
        let asked = fields.get("supersede").is_some();
        if let Some(hidden) = hidden.filter(|hidden| asked || !hidden.is_empty()) {
            done["superseded"] = hidden.into();
        }
        Ok(done)
    }

    /// The fields as the policy wants them; `None` for as they are.
    fn checked(&self, fields: &Fields, content_type: &str) -> Result<Option<Fields>, NotIngested> {
        let Some(policy) = &self.policy else {
            return Ok(None);
        };
        let content_type = if content_type.is_empty() {
            "text"
        } else {
            content_type
        };
        let content = fields.get("content").and_then(Value::as_str);
        let incoming = Incoming {
            principal: self.viewer.principal.as_deref(),
            content: content.unwrap_or_default(),
            content_type,
            metadata: fields.get("metadata").and_then(Value::as_object),
        };
        let changes = match policy.decide(&incoming) {
            policy::Verdict::Allowed(changes) => changes,
            policy::Verdict::Denied(why) => return Err(NotIngested::Denied(why)),
            policy::Verdict::Unknown => {
                return Err(NotIngested::Denied("Ingest policy check failed".into()))
            }
        };
        let mut fields = fields.clone();
        if let Some(content) = changes.content {
            fields.insert("content".into(), content.into());
        }
        if !changes.metadata.is_empty() {
            let metadata = fields.get("metadata").and_then(Value::as_object);
            let mut metadata = metadata.cloned().unwrap_or_default();
            metadata.extend(changes.metadata);
            fields.insert("metadata".into(), metadata.into());
        }
        Ok(Some(fields))
    }

    /// One pass of the folder sync; `None` when it is off.
    pub fn sync_folders(&self, allow_mass_delete: bool) -> Result<Option<PassReport>, StoreError> {
        let (Some(sync), Some(writer)) = (&self.sync, &self.writer) else {
            return Ok(None);
        };
        let ingestor = self.ingestor.as_ref().as_ref();
        let ingestor = ingestor.map_err(|e| StoreError::Write(e.clone()))?;
        let clock = || self.clock.now();
        let policy = self.policy.as_deref();
        let report = sync.run_pass(writer, ingestor, policy, &clock, allow_mass_delete)?;
        Ok(Some(report))
    }

    /// How the folder sync is doing; `None` when it is off.
    pub fn sync_status(&self) -> Result<Option<sync::Status>, StoreError> {
        let Some(sync) = &self.sync else {
            return Ok(None);
        };
        let tracked = self.read(|conn, _| {
            Ok(conn.query_row("SELECT COUNT(*) FROM sync_tracked", [], |row| row.get(0))?)
        })?;
        Ok(Some(sync.status(tracked)))
    }

    /// Seconds between two passes of the folder sync, when it is on.
    pub fn sync_interval_s(&self) -> Option<f64> {
        self.sync.as_deref().map(Sync::interval_s)
    }

    /// `POST /admin/genes/tombstone`: hides everything from one source.
    pub fn hide_source(&self, source: String) -> Result<Vec<String>, StoreError> {
        if self.access == Access::Frozen {
            return Ok(Vec::new());
        }
        let (bound, scope) = (self.viewer.bound(), self.viewer.limit());
        self.write(move |tx, _| {
            let ids = upkeep::live_documents(tx, &source)?;
            upkeep::tombstone(tx, &within_reach(tx, ids, bound, scope.as_deref())?)
        })
    }

    /// Deletes documents for good: of those that are selected the ones this
    /// caller may see, in their own organisation if they are bound to one.
    /// `Err` inside says why they may not.
    pub fn erase(
        &self,
        selection: &Selection,
        dry_run: bool,
    ) -> Result<Result<Erased, &'static str>, StoreError> {
        if self.content_writer().is_none() {
            return Err(StoreError::ReadOnly);
        }
        let mut selection = selection.clone();
        match self.viewer.bound() {
            Bound::Nothing => {}
            Bound::NoOrg => return Ok(Err("Authenticated principal lacks org_id")),
            Bound::Org(org) => match &selection.org {
                Some(asked) if *asked != org => return Ok(Err("org_id is not the caller's org")),
                _ if selection.is_empty() => {}
                _ => selection.org = Some(org),
            },
        }
        let (ids, files) = {
            let reader = self.reader()?;
            let mut ids = selection.find(reader.connection())?;
            reader.keep_visible(&mut ids, |id| id)?;
            let mut files = erase::files_of(reader.connection(), &ids)?;
            reader.keep_visible(&mut files, |id| id)?;
            if let Some(org) = &selection.org {
                let of_org = Selection {
                    ids: Some(files),
                    org: Some(org.clone()),
                    ..Selection::default()
                };
                files = of_org.find(reader.connection())?;
            }
            (ids, files)
        };
        let mut done = Erased {
            dry_run,
            matched: ids.len(),
            deleted: 0,
            gene_ids: ids,
            file_gene_ids: files,
        };
        if dry_run {
            return Ok(Ok(done));
        }
        let all: Vec<String> = done
            .gene_ids
            .iter()
            .chain(&done.file_gene_ids)
            .cloned()
            .collect();
        // In parts, so that other writes get their turn.
        for part in all.chunks(500) {
            let part = part.to_vec();
            done.deleted += self.write(move |tx, _| {
                // What was deleted is written over in the file, too.
                tx.pragma_update(None, "secure_delete", "ON")?;
                erase::erase(tx, &part)
            })?;
        }
        // In steps for the same reason: for a million documents it takes minutes.
        let mut is_first = true;
        while done.deleted > 0 && self.write(move |tx, _| erase::forget_words(tx, is_first))? {
            is_first = false;
        }
        if let Err(e) = self.checkpoint(Checkpoint::Truncate) {
            log::warn!("what was erased is still in the log of the store: {e}");
        }
        Ok(Ok(done))
    }

    /// Builds the search indexes again when they are due. See [`Refresher`].
    pub fn refresh_indexes(&self, refresher: &mut Refresher, now: f64) -> Option<SidecarReport> {
        let writer = self.content_writer()?;
        refresher.tick(writer, self.store.path(), &self.config, now)
    }

    /// Finds out when a match in this store can be trusted, if that is due.
    /// `rest` is asked after every question, see [`know_own::calibrate`].
    pub fn calibrate_know(&self, rest: &dyn Fn(Duration) -> bool) -> Result<bool, StoreError> {
        let is_new = know_own::calibrate(&self.store, &self.config, self.clock.now(), rest)?;
        if is_new && self.access != Access::ReadOnly {
            if let Some(made) = self.config.know.own.get() {
                made.save(self.store.path())
                    .unwrap_or_else(|e| log::warn!("the calibration was not kept: {e}"));
            }
        }
        Ok(is_new)
    }

    /// Nobody knows who asked what, and a mark counts for everybody, so only
    /// those who may see everything have to do with marks.
    fn whole_reader(&self) -> Result<Reader<'_>, NotMarked> {
        if self.viewer.bound() != Bound::Nothing || self.viewer.scope.is_some() {
            return Err(NotMarked::Limited);
        }
        Ok(self.reader()?)
    }

    /// `GET /admin/know/marks`: how far the marks are.
    pub fn marks(&self) -> Result<Value, NotMarked> {
        let rows = marks::rows(self.whole_reader()?.connection())?;
        Ok(marks::status(&rows, &self.config).into())
    }

    /// Questions for somebody to mark, with what the answers hold: those that
    /// are open, or else at most `most` new ones, drawn from the log at random.
    pub fn draw_marks(&self, most: usize) -> Result<Value, NotMarked> {
        self.draw(most, Draw::Random)
    }

    /// The same with answers that the store calls known by its own estimate, to
    /// find out whether that is good enough.
    pub fn draw_check(&self, most: usize) -> Result<Value, NotMarked> {
        self.draw(most, Draw::Check)
    }

    fn draw(&self, most: usize, draw: Draw) -> Result<Value, NotMarked> {
        let reader = self.whole_reader()?;
        if self.content_writer().is_none() {
            return Err(NotMarked::Frozen);
        }
        let most = most.clamp(1, marks::MOST_DRAWN);
        let now = self.clock.now();
        let made = self.config.know.own.get();
        let judged = made.as_deref().and_then(|made| made.marks.as_ref());
        if draw == Draw::Check && made.is_none() {
            let why = "this store has not calibrated itself yet, so it calls nothing known";
            return Err(NotMarked::Refused(why.into()));
        }
        let mut rows = marks::rows(reader.connection())?;
        if marks::open(&rows, judged, draw).is_empty() {
            marks::check_index(&reader, &self.config)?;
            let mut drawn = Vec::new();
            let known_by = made.as_deref().filter(|_| draw == Draw::Check);
            for question in marks::undrawn(reader.connection(), &rows, draw)? {
                // The calibration leaves out what finds nothing, too.
                let found = marks::shown(&reader, &self.config, known_by, &question, now)?;
                if let Some(shown) = found {
                    drawn.push((question, shown));
                }
                if drawn.len() == most {
                    break;
                }
            }
            self.write(move |tx, _| marks::add_draw(tx, &drawn, draw))?;
            rows = marks::rows(self.whole_reader()?.connection())?;
        }
        let mut questions = Vec::new();
        for row in marks::open(&rows, judged, draw).into_iter().take(most) {
            let shown = marks::shown(&reader, &self.config, None, &row.question, now)?;
            let (id, shown) = (row.id, shown.unwrap_or_default());
            questions.push(row.as_json(&shown));
            self.write(move |tx, _| marks::offer(tx, id, &shown))?;
        }
        let mut answer = marks::status(&rows, &self.config);
        answer.insert("questions".into(), questions.into());
        Ok(answer.into())
    }

    /// Notes what somebody says about the answers to one question.
    pub fn mark(&self, fields: &Fields) -> Result<Value, NotMarked> {
        let reader = self.whole_reader()?;
        if self.content_writer().is_none() {
            return Err(NotMarked::Frozen);
        }
        let mark = Mark::read(fields)?;
        let rows = marks::rows(reader.connection())?;
        let known = rows.iter().find(|row| match &mark.about {
            About::Id(id) => row.id == *id,
            About::Question(question) => row.question == *question,
        });
        let id = match (known, &mark.about) {
            (Some(row), _) => {
                mark.check(row.shown())?;
                row.id
            }
            (None, About::Id(id)) => {
                return Err(NotMarked::Refused(format!("there is no question {id}")))
            }
            (None, About::Question(question)) => {
                marks::check_index(&reader, &self.config)?;
                let is_logged = marks::is_logged(reader.connection(), question)?;
                let now = self.clock.now();
                let shown = match is_logged {
                    true => marks::shown(&reader, &self.config, None, question, now)?,
                    false => None,
                };
                let Some(shown) = shown else {
                    let why = "the log has no such question with an answer";
                    return Err(NotMarked::Refused(why.into()));
                };
                let ids = shown.iter().filter_map(|d| d["gene_id"].as_str());
                mark.check(&ids.map(String::from).collect::<Vec<_>>())?;
                let question = question.clone();
                self.write(move |tx, _| marks::add_picked(tx, &question, &shown))?
            }
        };
        self.write(move |tx, now| mark.write(tx, id, now))?;
        let rows = marks::rows(self.whole_reader()?.connection())?;
        let mut answer = marks::status(&rows, &self.config);
        answer.insert("id".into(), id.into());
        Ok(answer.into())
    }

    /// Moves what was written from the log into the store.
    pub fn checkpoint(&self, mode: Checkpoint) -> Result<(), StoreError> {
        let writer = self.writer.as_ref().ok_or(StoreError::ReadOnly)?;
        writer.checkpoint(mode)
    }

    /// Stores what is still waiting, for a few seconds at most, and stops
    /// writing. What does not fit in that time is lost, and nothing else.
    pub fn close(&self) {
        self.close_store();
        self.tracer.close();
    }

    fn close_store(&self) {
        if let Some(writer) = &self.writer {
            if let Some(sync) = &self.sync {
                sync.stop(writer);
            }
            writer.close();
        }
    }

    /// Closes the store and every file of it, for an engine that goes on with
    /// another.
    pub fn leave_store(self) {
        self.close_store();
        let path = self.store.path().to_path_buf();
        drop(self);
        crate::store::release(&path);
    }

    /// The writer, when what the store knows may change.
    fn content_writer(&self) -> Option<&Writer> {
        let writer = self.writer.as_deref();
        writer.filter(|_| self.access == Access::ReadWrite)
    }

    pub fn corpus_size(&self) -> Result<i64, StoreError> {
        self.reader()?.corpus_size()
    }

    /// Looks at the source files again when a question needs to know them.
    pub fn forget_file_times(&self) {
        self.modified.clear();
    }

    /// `POST /admin/vacuum`
    pub fn vacuum(&self) -> Result<(), StoreError> {
        let writer = self.writer.as_ref().ok_or(StoreError::ReadOnly)?;
        self.store.close_idle();
        writer.vacuum()
    }

    /// `POST /admin/compact`. A frozen store is only judged.
    pub fn compact(&self, dry_run: bool) -> Result<upkeep::Compacted, StoreError> {
        if self.access == Access::ReadOnly && !dry_run {
            return Err(StoreError::ReadOnly);
        }
        let reader = self.reader()?;
        let writer = self.content_writer().filter(|_| !dry_run);
        let now = self.clock.now();
        let done = upkeep::compact(reader.connection(), writer, &self.gate, now)?;
        drop(reader);
        if let Some(writer) = writer {
            writer.checkpoint(Checkpoint::Passive)?;
        }
        Ok(done)
    }

    /// `POST /admin/kv-backfill`
    pub fn backfill_facts(&self) -> Result<usize, StoreError> {
        let writer = self.content_writer().ok_or(StoreError::ReadOnly)?;
        let reader = self.reader()?;
        upkeep::backfill_facts(reader.connection(), writer)
    }

    /// Marks the documents whose source files have changed.
    pub fn mark_changed_sources(&self) -> Result<usize, StoreError> {
        let Some(writer) = self.content_writer() else {
            return Ok(0);
        };
        let reader = self.reader()?;
        upkeep::mark_changed_sources(reader.connection(), writer, self.clock.now())
    }

    pub fn now(&self) -> f64 {
        self.clock.now()
    }

    /// `POST /sessions/{id}/heartbeat`. With a note about what somebody is
    /// doing, others can find it.
    pub fn heartbeat(&self, participant: &str, note: &Fields) -> Result<Heard, StoreError> {
        let (id, bound) = (participant.to_string(), self.viewer.bound());
        let heard = self.write(move |tx, now| {
            if registry::may_write_for(tx, &id, &bound)? == Some(false) {
                return Ok(Some(Heard::NotTheirs));
            }
            let is_known = registry::heartbeat(tx, &id, now)?;
            Ok((!is_known).then_some(Heard::Unknown))
        })?;
        if let Some(ends) = heard {
            return Ok(ends);
        }
        if note.is_empty() {
            return Ok(Heard::Noted(None));
        }
        let mut note = note.clone();
        if self.viewer.bound() != Bound::Nothing {
            // The note would name a party that is not theirs.
            note.shift_remove("party_id");
        }
        let note = registry::presence_note(participant, &note, self.clock.now());
        if let Some(policy) = &self.policy {
            let verdict = policy.decide(&Incoming {
                principal: self.viewer.principal.as_deref(),
                content: &note.content,
                content_type: "text",
                metadata: None,
            });
            // With other words it would be no note of theirs.
            let is_fine = matches!(&verdict, policy::Verdict::Allowed(c) if c.content.is_none());
            if !is_fine {
                let why = match verdict {
                    policy::Verdict::Denied(why) => why,
                    _ => "Presence blocked by policy".into(),
                };
                return Ok(Heard::Denied(why));
            }
        }
        let stored = self.store_note(participant, note);
        // The heartbeat itself has worked.
        let stored = stored.map_err(|e| log::warn!("a presence note was not stored: {e}"));
        Ok(Heard::Noted(stored.ok()))
    }

    /// Everybody finds the note of somebody; that of a caller who is bound to
    /// an organisation belongs to their party.
    fn store_note(&self, participant: &str, note: NewDocument) -> Result<String, StoreError> {
        let Bound::Org(org) = self.viewer.bound() else {
            return self.store_document(note, Gate::Bypass);
        };
        if self.access == Access::Frozen {
            return self.store_document(note, Gate::Bypass);
        }
        let (rules, config) = (self.gate.clone(), self.config.clone());
        let participant = participant.to_string();
        self.write(move |tx, now| {
            let id = upsert(tx, note, Gate::Bypass, &rules, &config, now)?;
            if let Some(party) = registry::party_of(tx, &participant)? {
                let whose = registry::Attribution {
                    party: &party,
                    participant: Some(&participant),
                    org: Some(&org),
                    ..registry::Attribution::default()
                };
                registry::attribute(tx, &id, &whose, now)?;
            }
            Ok(id)
        })
    }

    /// Whether this engine writes to its store.
    pub fn access(&self) -> Access {
        self.access
    }

    /// `POST /context`, asked from this computer. `may_dump` allows a request
    /// to ask for the stages.
    pub fn context(&self, fields: &Fields, may_dump: bool) -> Result<Answer, EngineError> {
        self.context_from(fields, Caller::default(), may_dump)
    }

    /// `POST /context` from somebody else.
    pub fn context_from(
        &self,
        fields: &Fields,
        caller: Caller<'_>,
        may_dump: bool,
    ) -> Result<Answer, EngineError> {
        self.answered(fields, may_dump, |dump| {
            self.context_body(fields, caller, dump)
        })
    }

    /// `POST /context/packet`, asked from this computer.
    pub fn packet(&self, fields: &Fields, may_dump: bool) -> Result<Answer, EngineError> {
        self.packet_from(fields, Caller::default(), may_dump)
    }

    /// `POST /context/packet` from somebody else.
    pub fn packet_from(
        &self,
        fields: &Fields,
        caller: Caller<'_>,
        may_dump: bool,
    ) -> Result<Answer, EngineError> {
        let started = Instant::now();
        self.answered(fields, may_dump, |dump| {
            self.clean(fields);
            let query = asked_query(fields)?;
            let (config, profile) = self.profiled(fields)?;
            let max_genes = fields.get("max_genes").and_then(whole).unwrap_or(8);
            let party = self.party(fields);
            if self.config.know.judges_itself() {
                self.config.know.own.note(&query);
            }
            let request = PacketRequest {
                query: &query,
                rephrasings: &rephrasings(fields)?,
                party: party.as_deref(),
                task: &task_type(fields),
                max_genes: max_genes.clamp(1, 32) as usize,
                raw: flag(fields, "include_raw"),
                max_item_chars: fields.get("max_item_chars").and_then(whole),
            };
            let trace = Trace {
                started,
                caller,
                session: session(fields).map(String::from),
            };
            let (know, mut packet, packet_id) =
                self.packet_body(&request, &config, profile, trace, dump)?;
            // The verdict leads here, and only the one that is there is sent.
            let mut body = Map::new();
            body.extend(know);
            packet.retain(|key, _| key != "know" && key != "miss");
            body.append(&mut packet);
            Ok((body.into(), packet_id))
        })
    }

    /// `POST /context/refresh-plan`: only which sources to read again.
    pub fn refresh_plan(&self, fields: &Fields) -> Result<Answer, EngineError> {
        self.settled((|| {
            self.clean(fields);
            let query = asked_query(fields)?;
            let max_genes = fields.get("max_genes").and_then(whole).unwrap_or(8);
            let task = match fields.get("task_type") {
                Some(task) if is_true(task) => py_str(task),
                _ => "edit".into(),
            };
            let party = self.party(fields);
            let request = PacketRequest {
                query: &query,
                rephrasings: &rephrasings(fields)?,
                party: party.as_deref(),
                task: &task,
                max_genes: max_genes.clamp(1, 32) as usize,
                raw: false,
                max_item_chars: None,
            };
            // Python does not hand these two settings on here, so a plan can
            // ask for a source that a packet calls verified.
            let mut config = self.config.clone();
            config.context.freshness_basis = "clock".into();
            config.budget.full_text_delivery = false;
            let reader = self.reader().map_err(EngineError::from)?;
            let now = self.clock.now();
            let packet = build_packet(&reader, &request, &config, now, &self.modified, None)?;
            Ok(json!({
                "query": query,
                "task_type": task,
                "refresh_targets": packet.refresh_targets,
                "response_mode": "refresh_plan",
            }))
        })())
    }

    /// `POST /fingerprint`: which documents a query finds and why, without
    /// their text.
    pub fn fingerprint(&self, fields: &Fields) -> Result<Answer, EngineError> {
        let started = Instant::now();
        self.settled((|| {
            let query = match fields.get("query") {
                Some(Value::String(query)) if !query.is_empty() => query,
                Some(other) if is_true(other) => {
                    return Err(Refusal::new(400, "query must be a string").into())
                }
                _ => return Err(Refusal::new(400, "No query provided").into()),
            };
            let default = &self.config.context.fingerprint_mode_profile;
            let profile = match fields.get("profile") {
                Some(profile) if is_true(profile) => py_str(profile),
                _ => default.clone(),
            };
            let profile = pytext::lower(pytext::strip(&profile));
            if !PROFILES.contains(&profile.as_str()) {
                return Err(Refusal::with_allowed("Invalid profile", &PROFILES).into());
            }
            if flag(fields, "clean") && !cleans_its_own(fields) {
                self.sessions.reset(None);
            }
            let default = self.config.budget.max_fingerprints_per_turn;
            let limit = fields.get("max_results").map_or(Some(default), whole);
            let score_floor = match fields.get("score_floor") {
                None | Some(Value::Null) => 0.0,
                Some(floor) => number(floor)
                    .ok_or_else(|| Refusal::new(400, "score_floor must be a number"))?,
            };
            if score_floor < 0.0 {
                return Err(Refusal::new(400, "score_floor must be >= 0").into());
            }
            let party = self.party(fields);
            let request = Search {
                query,
                session_context: fields.get("session_context"),
                party: party.as_deref(),
                profile: &profile,
                limit: limit.unwrap_or(default).clamp(1, 200) as usize,
                score_floor,
                limit_name: "max_results",
            };
            let reader = self.reader().map_err(EngineError::from)?;
            let found = inspect::search(&reader, &request, &self.config, self.clock.now());
            let mut body = found.map_err(EngineError::from)?;

            let mut totals: BTreeMap<String, f64> = BTreeMap::new();
            if let Some(Value::Array(rows)) = body.get_mut("fingerprints") {
                let ids = rows.iter().filter_map(|row| row["gene_id"].as_str());
                let ids: Vec<String> = ids.map(String::from).collect();
                let authors = authors(&reader, &ids).map_err(StoreError::from);
                let authors = authors.map_err(EngineError::from)?;
                for (row, id) in rows.iter_mut().zip(&ids) {
                    if let Some((party, handle)) = authors.get(id) {
                        row["authored_by_party"] = json!(party);
                        if let Some(handle) = handle.as_deref().filter(|h| !h.is_empty()) {
                            row["authored_by_handle"] = handle.into();
                        }
                    }
                    let tiers = row["tier_contributions"].as_object();
                    for (tier, score) in tiers.into_iter().flatten() {
                        *totals.entry(tier.clone()).or_insert(0.0) += score.as_f64().unwrap_or(0.0);
                    }
                }
            }
            totals.values_mut().for_each(|x| *x = round_to(*x, 4));
            body.insert("mode".into(), "fingerprint".into());
            let agent = json!({
                "recommendation": "triage",
                "hint": "Use tier fingerprints to decide which genes to fetch in full.",
                "latency_ms": milliseconds(started),
                // Kept for old readers; these never change.
                "cold_tier_used": false,
                "cold_tier_count": 0,
                "tier_totals": totals,
            });
            body.insert("agent".into(), agent);
            Ok(body.into())
        })())
    }

    /// `GET /debug/preview`: like [`Self::fingerprint`], for a person looking.
    pub fn preview(
        &self,
        query: &str,
        profile: &str,
        max_genes: i64,
        score_floor: f64,
        party: Option<&str>,
    ) -> Result<Value, StoreError> {
        let party = self.party_named(party);
        let request = Search {
            query,
            session_context: None,
            party: party.as_deref(),
            profile,
            // No store has more, and no smaller number means anything.
            limit: max_genes.clamp(0, 1_000_000) as usize,
            score_floor,
            limit_name: "max_genes",
        };
        let reader = self.reader()?;
        let mut body = inspect::search(&reader, &request, &self.config, self.clock.now())?;
        let rows = body.get_mut("fingerprints").and_then(Value::as_array_mut);
        for row in rows.into_iter().flatten() {
            row.as_object_mut().map(|row| row.shift_remove("source"));
        }
        body.insert("candidates".into(), body["fingerprints"].clone());
        let note = "Splice step skipped; these are pre-splice candidates.";
        body.insert("note".into(), note.into());
        Ok(body.into())
    }

    /// `GET /genes/{id}`. `None` for a document that is not there or is
    /// somebody else's.
    pub fn document(&self, id: &str, party: Option<&str>) -> Result<Option<Value>, StoreError> {
        let party = self.party_named(party);
        let reader = self.reader()?;
        inspect::document(&reader, id, party.as_deref(), self.clock.now())
    }

    /// `GET /context/expand`; `direction` is one of [`DIRECTIONS`].
    pub fn expand(
        &self,
        id: &str,
        direction: &str,
        k: i64,
        session: Option<&str>,
        party: Option<&str>,
    ) -> Result<Value, StoreError> {
        debug_assert!(DIRECTIONS.contains(&direction));
        let party = self.party_named(party);
        let request = Expand {
            gene_id: id,
            direction,
            k: k.clamp(1, 100) as usize,
            session,
            party: party.as_deref(),
        };
        inspect::expand(&self.reader()?, &request, self.clock.now())
    }

    /// `GET /stats`
    pub fn stats(&self) -> Result<Value, StoreError> {
        let reader = self.reader()?;
        let mut body = inspect::stats(&reader, &self.config)?;
        if metrics::is_on() {
            if let Err(e) = inspect::report_sizes(&reader) {
                log::warn!("the size of the store was not reported: {e}");
            }
        }
        // Python has a language model go over every tenth exchange and counts
        // from the start again. There is none here, and the count stays.
        let since = self.learned.load(Ordering::Relaxed) % 10;
        body.insert("pending_replications".into(), 0.into());
        body.insert("session_buffer_size".into(), since.into());
        body.insert("session_learn_count".into(), since.into());
        Ok(body.into())
    }

    /// `cymatix query`: one answer, without a verdict on it.
    pub fn look(&self, look: &Look<'_>) -> Result<Found, EngineError> {
        // A session of its own, which ends with the answer.
        let session = match self.config.budget.session_delivery_enabled {
            true => Some(format!("sess-{}", registry::random_id()?)),
            false => None,
        };
        let request = WindowRequest {
            query: look.query,
            caller_class: "generic",
            max_genes: look.k.map(|k| usize::try_from(k).unwrap_or(1).max(1)),
            decoder: look.decoder,
            learns: look.learns && self.writer.is_some(),
            delivery_session: session.as_deref(),
            ..WindowRequest::default()
        };
        let reader = self.reader()?;
        let now = self.clock.now();
        let mut window = build_window(&reader, &request, &self.config, now, None)?;
        let (used, weights) = match window.lesson.take() {
            Some(lesson) => (Some(lesson.gene_ids), lesson.weights),
            None => (None, Vec::new()),
        };
        let new = std::mem::take(&mut window.new_deliveries);
        let tail = TailWrites {
            deliveries: session.map(|session| (session, new)),
            now,
            query: look.query.to_string(),
            used,
            weights,
            health: window.delivery.is_some().then_some(window.health),
            label: None,
        };
        self.record(reader, tail, Stages::default());
        Ok(Found {
            text: window.text,
            gene_ids: window.gene_ids,
            est_tokens: window.est_tokens,
        })
    }

    /// Answers a question as `POST /context` does, and keeps all that led to
    /// the answer. Nothing is written.
    pub fn explain(&self, query: &str) -> Result<Explained, EngineError> {
        let party = self.local_party.as_deref();
        let request = WindowRequest {
            query,
            party,
            caller_class: "generic",
            ..WindowRequest::default()
        };
        let (reader, now) = (self.reader()?, self.clock.now());
        let mut dump = StageDump::new(None);
        let config = &self.config;
        let window = build_window(&reader, &request, config, now, Some(&mut dump))?;
        let cache = &self.modified;
        let verdict = decide_for_window(&reader, &window, query, party, config, now, cache);
        Ok(Explained {
            window,
            verdict,
            stages: dump.as_json()["stages"].take(),
        })
    }

    /// `cymatix packet`: evidence that says how fresh it is.
    pub fn evidence(
        &self,
        query: &str,
        task: &str,
        max_genes: i64,
        raw: bool,
    ) -> Result<Value, EngineError> {
        let request = PacketRequest {
            query,
            rephrasings: &[],
            party: None,
            task,
            max_genes: usize::try_from(max_genes).unwrap_or(0),
            raw,
            max_item_chars: None,
        };
        let (reader, now) = (self.reader()?, self.clock.now());
        let packet = build_packet(&reader, &request, &self.config, now, &self.modified, None)?;
        Ok(json!(packet))
    }

    /// `cymatix document`: one document, whoever it belongs to.
    pub fn any_document(&self, id: &str) -> Result<Option<Value>, StoreError> {
        inspect::document(&self.reader()?, id, None, self.clock.now())
    }

    /// `GET /health/history`
    pub fn health_history(&self, limit: i64) -> Result<Value, StoreError> {
        let mut rows = inspect::health_history(&self.reader()?, limit)?;
        // It is not known who asked what, so nobody is told but those who may
        // know everything.
        if self.viewer.bound() != Bound::Nothing || self.viewer.scope.is_some() {
            for row in rows.as_array_mut().into_iter().flatten() {
                row["query"] = Value::Null;
            }
        }
        Ok(rows)
    }

    /// Turns a refusal into its answer and gives the fields their configured
    /// names.
    fn settled(&self, done: Result<Value, Failure>) -> Result<Answer, EngineError> {
        let (status, mut body) = match done {
            Ok(body) => (200, body),
            Err(Failure::Refused(refusal)) => (refusal.status, refusal.body),
            Err(Failure::Failed(e)) => return Err(e),
        };
        if self.config.budget.wire_format == "canonical" {
            body = to_canonical(body).map_err(EngineError::Wire)?;
        }
        Ok(Answer {
            status,
            body,
            packet_id: None,
        })
    }

    /// Runs one request and adds what every answer shares.
    fn answered(
        &self,
        fields: &Fields,
        may_dump: bool,
        body: impl FnOnce(Option<&mut StageDump>) -> Result<(Value, String), Failure>,
    ) -> Result<Answer, EngineError> {
        let mut dump = asked_dump(fields).filter(|_| may_dump);
        let mut id = None;
        let done = body(dump.as_mut()).map(|(mut body, packet_id)| {
            id = Some(packet_id);
            let target = match &mut body {
                Value::Array(answers) => answers.first_mut(),
                body => Some(body),
            };
            if let (Some(Value::Object(fields)), Some(dump)) = (target, dump) {
                fields.insert("stage_dump".into(), dump.as_json());
            }
            body
        });
        let answer = self.settled(done)?;
        Ok(Answer {
            packet_id: id,
            ..answer
        })
    }

    /// The config for this request, and the name of the profile that changed it.
    fn profiled<'a>(
        &'a self,
        fields: &'a Fields,
    ) -> Result<(Cow<'a, Config>, Option<&'a str>), Refusal> {
        let name = match fields.get("retrieval_profile") {
            None | Some(Value::Null) => None,
            Some(Value::String(name)) => Some(name.as_str()),
            Some(_) => {
                return Err(Refusal::with_allowed(
                    "retrieval_profile must be a string",
                    &self.config.profile_names(),
                ))
            }
        };
        let refused = |e: ProfileError| Refusal::with_allowed(&e.to_string(), &e.allowed);
        Ok(match self.config.get_profile(name).map_err(refused)? {
            Some(mut config) => {
                // The store calibrated itself with other settings.
                config.know.own = Own::default();
                (Cow::Owned(config), name.map(pytext::strip))
            }
            None => (Cow::Borrowed(&self.config), None),
        })
    }

    /// `_request_party_id`: who asks. They find their own documents and those
    /// nobody owns. Without sign-in the request says who it is.
    fn party(&self, fields: &Fields) -> Option<String> {
        self.party_or(fields.get("party_id").and_then(identity))
    }

    /// The party a caller acts as who names this one. Who signed in with a
    /// party of their own is that one, whatever they name.
    fn party_or(&self, named: Option<String>) -> Option<String> {
        let Some(principal) = &self.viewer.principal else {
            return named.or_else(|| self.local_party.clone());
        };
        let named = match &principal.party_id {
            Some(own) => party::name(own),
            None => named.filter(|party| self.may_act_as(party)),
        };
        named.or_else(|| match principal.bound() {
            // What they store without naming a party is this one's.
            Bound::Org(org) => Some(party_of_org(&org)),
            _ if principal.is_operator() => self.local_party.clone(),
            _ => Some(self.config.session.default_party_id.clone()),
        })
    }

    /// Those that callers act as who name none: nobody can claim them.
    pub fn reserved_parties(&self) -> Vec<String> {
        let named = party::name(&self.config.session.default_party_id);
        let named = named.into_iter().chain(["default".to_string()]);
        self.local.parties().cloned().chain(named).collect()
    }

    /// The newest records of packets this caller may read.
    pub fn traces(
        &self,
        session: Option<&str>,
        limit: i64,
        event: Option<&str>,
    ) -> Result<Vec<Value>, StoreError> {
        let bound = self.viewer.bound();
        let mut found = self.tracer.recent(session, limit, event, &bound);
        for record in &mut found {
            self.narrow(record)?;
        }
        Ok(found)
    }

    /// The newest record about one packet.
    pub fn trace(&self, packet_id: &str) -> Result<Option<Value>, StoreError> {
        let mut found = self.tracer.get(packet_id, &self.viewer.bound());
        if let Some(record) = &mut found {
            self.narrow(record)?;
        }
        Ok(found)
    }

    /// Takes out of a record what a scope hides. What somebody asked or did
    /// goes, too: it could tell of what they saw.
    fn narrow(&self, record: &mut Value) -> Result<(), StoreError> {
        if !self.viewer.is_narrowed() {
            return Ok(());
        }
        if let Some(chunks) = record["chunks"].as_array_mut() {
            let id = |chunk: &Value| chunk["chunk_id"].as_str().unwrap_or_default().to_string();
            let ids: Vec<String> = chunks.iter().map(id).collect();
            let visible = self.reader()?.visible(&ids)?.unwrap_or_default();
            chunks.retain(|chunk| visible.contains(&id(chunk)));
        }
        for name in ["query", "args", "pool"] {
            if let Some(fields) = record.as_object_mut() {
                fields.remove(name);
            }
        }
        Ok(())
    }

    /// Whether a caller without a party of their own may name this one.
    fn may_act_as(&self, party: &str) -> bool {
        let org = match self.viewer.bound() {
            Bound::Nothing => return true,
            Bound::NoOrg => return false,
            Bound::Org(org) => org,
        };
        let is_theirs = self.read(|conn, _| registry::is_of_org(conn, party, &org));
        is_theirs.unwrap_or_else(|e| {
            log::warn!("could not look up a party: {e}");
            false
        })
    }

    /// The same for a name from an address.
    fn party_named(&self, name: Option<&str>) -> Option<String> {
        self.party_or(name.and_then(party::name))
    }

    /// The verdict under its name, the packet's fields, and its id.
    #[allow(clippy::type_complexity)]
    fn packet_body(
        &self,
        request: &PacketRequest<'_>,
        config: &Config,
        profile: Option<&str>,
        trace: Trace<'_>,
        dump: Option<&mut StageDump>,
    ) -> Result<(Option<(String, Value)>, Fields, String), EngineError> {
        let reader = self.reader()?;
        let now = self.clock.now();
        let packet = build_packet(&reader, request, config, now, &self.modified, dump)?;
        let know = match (&packet.know, &packet.miss) {
            (Some(know), _) => Some(("know".to_string(), json!(know))),
            (None, Some(miss)) => Some(("miss".to_string(), json!(miss))),
            (None, None) => None,
        };
        let Value::Object(mut fields) = json!(packet) else {
            unreachable!("a packet is an object");
        };
        let packet_id = new_packet_id();
        if self.tracer.is_enabled() {
            let items = packet.verified.iter().chain(&packet.stale_risk);
            let chunks = items.map(|item| Chunk {
                gene_id: &item.gene_id,
                text: &item.content,
                score: Some(item.relevance_score),
                source_kind: item.source_kind.as_deref(),
            });
            let verdict = match (&packet.know, &packet.miss) {
                (Some(know), _) => traced_know(know),
                (None, Some(miss)) => traced_miss(miss),
                (None, None) => json!({ "kind": null }),
            };
            let org = self.bound_org();
            let traced = trace::Packet {
                packet_id: &packet_id,
                session: trace.session.as_deref(),
                query: request.query,
                at: now,
                chunks: chunks.collect(),
                contrib: None,
                pool_total: None,
                verdict,
                total_ms: milliseconds(trace.started),
                parent: trace.caller.traceparent.and_then(Parent::parse),
                org: org.as_deref(),
            };
            self.tracer.emit(&traced, &reader);
        }
        fields.insert("response_mode".into(), "packet".into());
        fields.insert("packet_id".into(), packet_id.clone().into());
        if let Some(name) = profile {
            fields.insert("retrieval_profile".into(), name.into());
        }
        Ok((know, fields, packet_id))
    }

    /// The session a question is filed under: the one it names, else one for
    /// all questions from this address at about this time.
    fn label_session(&self, fields: &Fields, caller: Caller<'_>) -> Option<String> {
        let named = session(fields).map(String::from);
        let made_up = || synthetic_session(caller.address, self.clock.now(), &self.config);
        named.or_else(made_up)
    }

    /// `"clean": true` forgets what the session was about, or every session
    /// when the request names none. This comes before the request is checked.
    fn clean(&self, fields: &Fields) {
        let session = session(fields);
        if flag(fields, "clean") && (session.is_some() || !cleans_its_own(fields)) {
            self.sessions.reset(session);
        }
    }

    /// `GET /session/{id}/manifest`
    pub fn manifest(&self, session: &str, limit: i64) -> Result<Value, StoreError> {
        let reader = self.reader()?;
        let mut rows = manifest(reader.connection(), session, limit.clamp(1, 5000))?;
        reader.keep_visible(&mut rows, |row| row["gene_id"].as_str().unwrap_or_default())?;
        Ok(json!({"session_id": session, "count": rows.len(), "deliveries": rows}))
    }

    /// `GET /sessions/{handle}/recent`: what somebody added.
    pub fn recently_added(
        &self,
        handle: &str,
        party: Option<&str>,
        since: Option<f64>,
        limit: i64,
    ) -> Result<Vec<Value>, StoreError> {
        let own = self.viewer.principal.as_ref();
        let own = own.and_then(|principal| principal.party_id.as_deref());
        let reader = self.reader()?;
        let party = own.or(party);
        let org = match self.viewer.bound() {
            Bound::Nothing => None,
            Bound::NoOrg => return Ok(Vec::new()),
            Bound::Org(org) => Some(org),
        };
        let whose = (party, org.as_deref());
        let mut found = registry::recent(reader.connection(), handle, whose, since, limit)?;
        reader.keep_visible(&mut found, |row| {
            row["gene_id"].as_str().unwrap_or_default()
        })?;
        Ok(found)
    }

    /// Whether a question may change how later ones are answered. `--learn` of
    /// `cymatix query` asks for it by itself, whatever the settings say.
    fn learns(&self) -> bool {
        self.config.retrieval.learn_from_questions && self.writer.is_some()
    }

    /// Stores what a question left behind, before its answer goes out. The
    /// caller gets the answer even when that fails.
    ///
    /// Takes the question's view of the store and gives it up first: the
    /// writer may be waiting for the last reader to leave.
    fn record(&self, reader: Reader<'_>, tail: TailWrites, stages: Stages) {
        drop(reader);
        stages.skip();
        let has_answer = tail.health.is_some();
        self.store_tail(tail);
        if has_answer {
            let commits = i64::from(self.writer.is_some());
            let what = [("commits".into(), commits.into())];
            stages.done_with("tail_writes", what.into_iter().collect());
        }
        self.recent.add(stages);
    }

    fn store_tail(&self, mut tail: TailWrites) {
        if self.access == Access::Frozen {
            (tail.used, tail.health) = (None, None);
        }
        let Some(writer) = &self.writer else { return };
        if let Err(e) = writer.write(move |tx| write_tail(tx, &tail)) {
            log::warn!("what a question left behind was not stored: {e}");
        }
    }

    /// Context for a chat that goes on to the model `model`. An unknown
    /// `class` of model counts as none.
    pub fn context_window(
        &self,
        query: &str,
        model: &str,
        class: Option<&Value>,
        party: Option<&Value>,
    ) -> Result<ChatContext, EngineError> {
        let class = class.map(py_str).unwrap_or_default();
        let class = CALLER_CLASSES.into_iter().find(|c| *c == class);
        let party = self.party_or(party.and_then(identity));
        let stages = Stages::default();
        let request = WindowRequest {
            query,
            party: party.as_deref(),
            caller_class: class.unwrap_or("generic"),
            model: Some(model).filter(|m| !m.is_empty()),
            learns: self.learns(),
            stages: Some(&stages),
            ..WindowRequest::default()
        };
        let reader = self.reader()?;
        let now = self.clock.now();
        let mut window = build_window(&reader, &request, &self.config, now, None)?;
        stages.skip();
        let (used, weights) = match window.lesson.take() {
            Some(lesson) => (Some(lesson.gene_ids), lesson.weights),
            None => (None, Vec::new()),
        };
        let tail = TailWrites {
            deliveries: None,
            now,
            query: query.to_string(),
            used,
            weights,
            health: window.delivery.is_some().then_some(window.health),
            label: None,
        };
        let is_new_store = reader.corpus_size()? < self.config.genome.cold_start_threshold;
        self.record(reader, tail, stages);
        Ok(ChatContext {
            text: window.text,
            prompt: window.decoder_prompt,
            has_slate: window.has_slate,
            is_new_store,
            party,
            gene_ids: window.gene_ids,
        })
    }

    fn context_body(
        &self,
        fields: &Fields,
        caller: Caller<'_>,
        dump: Option<&mut StageDump>,
    ) -> Result<(Value, String), Failure> {
        let started = Instant::now();
        self.clean(fields);
        let query = match fields.get("query") {
            Some(Value::String(query)) if !query.is_empty() => query,
            // Python fails on these with a server error.
            Some(other) if is_true(other) => {
                return Err(Refusal::new(400, "query must be a string").into())
            }
            _ => return Err(Refusal::new(400, "No query provided").into()),
        };
        let mode = fields.get("response_mode").or_else(|| fields.get("format"));
        let mode = mode.map_or("continue".into(), py_str);
        let mode = pytext::lower(pytext::strip(&mode));
        let modes = ["continue", "packet"];
        if !modes.contains(&mode.as_str()) {
            return Err(Refusal::with_allowed("Invalid response_mode", &modes).into());
        }
        let (config, profile) = self.profiled(fields)?;

        if mode == "packet" {
            if pytext::strip(query).is_empty() {
                return Err(Refusal::new(400, "No query provided").into());
            }
            let default = config.budget.max_genes_per_turn;
            let max_genes = fields.get("max_genes").and_then(whole).unwrap_or(default);
            let party = self.party(fields);
            let request = PacketRequest {
                query,
                rephrasings: &rephrasings(fields)?,
                party: party.as_deref(),
                task: &task_type(fields),
                max_genes: max_genes.clamp(1, 32) as usize,
                raw: false,
                max_item_chars: None,
            };
            let trace = Trace {
                started,
                caller,
                session: self.label_session(fields, caller),
            };
            let (_, packet, packet_id) =
                self.packet_body(&request, &config, profile, trace, dump)?;
            return Ok((packet.into(), packet_id));
        }

        let caller_class = match fields.get("caller_model_class") {
            None | Some(Value::Null) => "generic",
            Some(asked) => {
                let asked = py_str(asked);
                let known = CALLER_CLASSES.into_iter().find(|c| *c == asked);
                let problem = "Invalid caller_model_class";
                known.ok_or_else(|| Refusal::with_allowed(problem, &CALLER_CLASSES))?
            }
        };
        let session = session(fields);
        let topic = self.sessions.context(session);
        let tracks = config.budget.session_delivery_enabled && !flag(fields, "ignore_delivered");
        let delivery_session = session
            .filter(|_| tracks)
            .map(|session| delivery_session(session, profile));
        let decoder = fields.get("decoder_mode").and_then(Value::as_str);
        let model = fields.get("model").or(match fields.contains_key("model") {
            true => None,
            false => fields.get("downstream_model"),
        });
        let party = self.party(fields);
        let stages = Stages::default();
        let rephrasings = rephrasings(fields)?;
        let request = WindowRequest {
            query,
            rephrasings: &rephrasings,
            session_context: fields.get("session_context"),
            party: party.as_deref(),
            caller_class,
            max_genes: None,
            decoder: decoder.filter(|d| ["full", "condensed", "minimal", "none"].contains(d)),
            model: model.and_then(Value::as_str),
            learns: self.learns() && !is_read_only(fields),
            topic: topic.as_ref(),
            has_session: session.is_some(),
            delivery_session: delivery_session.as_deref(),
            stages: Some(&stages),
        };

        let reader = self.reader().map_err(EngineError::from)?;
        let now = self.clock.now();
        let mut dump = dump;
        let mut window = build_window(&reader, &request, &config, now, dump.as_deref_mut())
            .map_err(EngineError::from)?;
        stages.skip();
        let (used, weights) = match window.lesson.take() {
            Some(lesson) => (Some(lesson.gene_ids), lesson.weights),
            None => (None, Vec::new()),
        };
        if let Some(session) = session {
            self.sessions.drift(session, &window.topics);
        }
        let new = std::mem::take(&mut window.new_deliveries);
        let labelled = self.label_session(fields, caller);
        if self.config.know.judges_itself() {
            self.config.know.own.note(query);
        }
        let tail = TailWrites {
            deliveries: delivery_session.map(|session| (session, new)),
            now,
            query: query.clone(),
            used,
            weights,
            health: window.delivery.is_some().then(|| window.health.clone()),
            label: Some(Label {
                session: labelled.clone(),
                party: party.clone(),
                tier_totals: tier_totals(&window.contrib),
                top_gene_id: window.gene_ids.first().cloned(),
            }),
        };
        let verdict = decide_for_window(
            &reader,
            &window,
            query,
            party.as_deref(),
            &config,
            now,
            &self.modified,
        );
        if let Some(dump) = dump {
            dump.put("know", json!(verdict));
        }
        let packet_id = new_packet_id();
        let mut body = Map::new();
        let name = match verdict {
            Verdict::Know(_) => "know",
            Verdict::Miss(_) => "miss",
        };
        body.insert(name.into(), json!(verdict));
        let health = &window.health;
        body.insert("packet_id".into(), packet_id.clone().into());
        body.insert("name".into(), "Cymatix Genome Context".into());
        let description = format!(
            "{} genes expressed, {}x compression, health={} (Δε={})",
            health.genes_expressed,
            fmt_fixed(window.compression_ratio, 1),
            health.status,
            fmt_fixed(health.ellipticity, 2)
        );
        body.insert("description".into(), description.into());
        body.insert("content".into(), window.text.as_str().into());
        body.insert("context_health".into(), json!(health));
        if let Some(delivery) = &window.delivery {
            let value = json!({
                "pool_size": delivery.pool_size,
                "delivered_count": window.gene_ids.len(),
                "delivered_gene_ids": window.gene_ids,
                "cap_binding": delivery.cap_binding,
            });
            body.insert("delivery".into(), value);
        }

        let verbose = flag(fields, "verbose");
        let (recommendation, hint) = advice(&verdict, health.status);
        let age = calibration_age_days(config.know.calibrated_at.as_deref(), now);
        let mut agent = json!({
            "caller_model_class": caller_class,
            "recommendation": recommendation,
            "hint": hint,
            "citations": citations(&reader, &window, verbose)?,
            "latency_ms": milliseconds(started),
            "total_tokens_est": window.est_tokens,
            "compression_ratio": round_to(window.compression_ratio, 2),
            "moe_mode": window.has_slate,
            "budget_tier": window.budget_tier,
            "budget_tokens_est": window.budget_tokens_est,
            // These three are kept for old readers and never change.
            "cold_tier_used": false,
            "cold_tier_count": 0,
            "ann_threshold_mode": "absolute",
            "abstain_mode": config.abstain.mode,
            "calibration_age_days": age,
            "calibration_stale": is_calibration_stale(&config.know, age),
            "warnings": calibration_warnings(&config.know, age),
        });
        if verbose {
            let mut totals: IndexMap<&str, f64> = IndexMap::new();
            let mut delivered = Map::new();
            for (id, tiers) in &window.contrib {
                if window.gene_ids.contains(id) {
                    delivered.insert(id.clone(), json!(tiers));
                    for (tier, score) in tiers {
                        *totals.entry(tier).or_insert(0.0) += score;
                    }
                }
            }
            totals.values_mut().for_each(|x| *x = round_to(*x, 3));
            agent["tier_contributions"] = delivered.into();
            agent["tier_totals"] = json!(totals);
        }
        body.insert("agent".into(), agent);
        if self.tracer.is_enabled() {
            let chunks = window.documents.iter().map(|document| Chunk {
                gene_id: &document.gene_id,
                text: &document.content,
                score: window.scores.get(&document.gene_id).copied(),
                source_kind: document.source_kind.as_deref(),
            });
            let org = self.bound_org();
            let traced = trace::Packet {
                packet_id: &packet_id,
                session: labelled.as_deref(),
                query,
                at: now,
                chunks: chunks.collect(),
                contrib: Some(&window.contrib),
                pool_total: window.pool_total,
                verdict: match &verdict {
                    Verdict::Know(know) => traced_know(know),
                    Verdict::Miss(miss) => traced_miss(miss),
                },
                total_ms: milliseconds(started),
                parent: caller.traceparent.and_then(Parent::parse),
                org: org.as_deref(),
            };
            self.tracer.emit(&traced, &reader);
        }
        self.record(reader, tail, stages);
        if metrics::is_on() {
            let agent = self.agents.label(fields.get("agent"), caller.agent);
            let who = [("class", caller_class), ("agent", agent)];
            let labels = [
                ("health", health.status),
                ("budget_tier", window.budget_tier),
                ("cold_tier_used", "False"),
                who[0],
                who[1],
            ];
            let took = started.elapsed().as_secs_f64();
            metrics::measure("cymatix_context_latency_seconds", took, &labels);
            metrics::count("cymatix_context_calls_by_class", 1, &who);
        }
        Ok((json!([body]), packet_id))
    }
}

/// What the record of a packet needs to know about its request.
struct Trace<'a> {
    started: Instant,
    caller: Caller<'a>,
    session: Option<String>,
}

fn milliseconds(since: Instant) -> f64 {
    round_to(since.elapsed().as_secs_f64() * 1000.0, 1)
}

fn traced_know(know: &KnowBlock) -> Value {
    let mut traced = json!({"kind": "know", "confidence": know.confidence});
    if let Some(basis) = know.basis {
        traced["basis"] = json!(basis);
    }
    traced
}

fn traced_miss(miss: &MissBlock) -> Value {
    json!({"kind": "miss", "reason": miss.reason})
}

// -- Reading requests --------------------------------------------------------

/// A request that is answered with an error.
struct Refusal {
    status: u16,
    body: Value,
}

impl Refusal {
    fn new(status: u16, error: &str) -> Self {
        Self {
            status,
            body: json!({ "error": error }),
        }
    }

    fn with_allowed(error: &str, allowed: &[impl AsRef<str>]) -> Self {
        let allowed: Vec<&str> = allowed.iter().map(AsRef::as_ref).collect();
        Self {
            status: 400,
            body: json!({"error": error, "allowed": allowed}),
        }
    }
}

enum Failure {
    Refused(Refusal),
    Failed(EngineError),
}

impl From<Refusal> for Failure {
    fn from(refusal: Refusal) -> Self {
        Self::Refused(refusal)
    }
}

impl From<EngineError> for Failure {
    fn from(e: EngineError) -> Self {
        Self::Failed(e)
    }
}

fn flag(fields: &Fields, name: &str) -> bool {
    fields.get(name).is_some_and(is_true)
}

/// `_request_read_only`: `clean` means so too, unless the request says
/// otherwise.
fn is_read_only(fields: &Fields) -> bool {
    match fields.get("read_only") {
        None | Some(Value::Null) => flag(fields, "clean"),
        Some(asked) => is_true(asked),
    }
}

/// `float(value)`; `None` where Python raises, and for what is no amount.
fn number(value: &Value) -> Option<f64> {
    let number = match value {
        Value::Bool(b) => Some(f64::from(u8::from(*b))),
        Value::Number(n) => n.as_f64(),
        Value::String(s) => pytext::parse_float(s),
        _ => None,
    };
    number.filter(|x| x.is_finite())
}

/// The query of a packet, which may be any value but not an empty one.
fn asked_query(fields: &Fields) -> Result<String, Refusal> {
    let query = fields.get("query").filter(|query| is_true(query));
    let query = query.map(py_str).unwrap_or_default();
    match pytext::strip(&query) {
        "" => Err(Refusal::new(400, "No query provided")),
        _ => Ok(query),
    }
}

/// Other wordings of the question, which the caller wrote.
fn rephrasings(fields: &Fields) -> Result<Vec<String>, Refusal> {
    let texts = match fields.get("rephrasings") {
        None | Some(Value::Null) => return Ok(Vec::new()),
        Some(Value::Array(texts)) if texts.len() <= merge::MOST => texts,
        Some(Value::Array(_)) => {
            let most = format!("at most {} rephrasings are searched for", merge::MOST);
            return Err(Refusal::new(400, &most));
        }
        Some(_) => return Err(Refusal::new(400, "rephrasings must be a list of texts")),
    };
    let texts: Option<Vec<String>> = texts.iter().map(|t| t.as_str().map(String::from)).collect();
    texts.ok_or_else(|| Refusal::new(400, "rephrasings must be a list of texts"))
}

fn task_type(fields: &Fields) -> String {
    match fields.get("task_type") {
        Some(task) if is_true(task) => py_str(task),
        _ => "explain".into(),
    }
}

/// `_normalize_identity_token`
fn identity(value: &Value) -> Option<String> {
    party::name(&is_true(value).then(|| py_str(value))?)
}

/// As `"clean"`: forget the named session, and nothing when none is named.
pub const OWN_SESSION: &str = "own-session";

fn cleans_its_own(fields: &Fields) -> bool {
    fields
        .get("clean")
        .is_some_and(|value| value == OWN_SESSION)
}

/// The session a request names. Anything but a text that says something is
/// no session.
fn session(fields: &Fields) -> Option<&str> {
    let named = fields.get("session_id")?.as_str()?;
    Some(pytext::strip(named)).filter(|id| !id.is_empty())
}

/// `"stage_dump": true`, or a list of stage names.
fn asked_dump(fields: &Fields) -> Option<StageDump> {
    match fields.get("stage_dump")? {
        Value::Bool(true) => Some(StageDump::new(None)),
        Value::Array(names) if !names.is_empty() => {
            Some(StageDump::new(Some(names.iter().map(py_str).collect())))
        }
        _ => None,
    }
}

/// `_anonymous_party_id`: the configured party, else the name of this device,
/// which is also what documents added without a party get.
fn open_writer(
    store: &Path,
    config: &Config,
    access: Access,
    clock: &Arc<dyn Clock>,
) -> Result<Option<Writer>, StoreError> {
    if access == Access::ReadOnly {
        return Ok(None);
    }
    let now = clock.now();
    let clock = clock.clone();
    let upkeep = move |tx: &Transaction<'_>| registry::sweep(tx, clock.now());
    Writer::with_upkeep(store, config, now, Box::new(upkeep)).map(Some)
}

/// The settings with what the store found out about itself earlier.
fn with_own_calibration(mut config: Config, store: &Store) -> Result<Config, StoreError> {
    config.know.own = Own::default();
    if config.know.judges_itself() {
        if let Some(made) = Calibration::load(store.path()) {
            if made.fits(&store.reader()?, &config)? {
                config.know.own.set(made);
            }
        }
    }
    Ok(config)
}

/// Without it the store still answers.
fn folder_sync(config: &Config, writer: &Writer) -> Option<Sync> {
    if !config.sync.enabled {
        return None;
    }
    let sync = Sync::new(&config.sync, writer);
    sync.map_err(|e| log::warn!("the folder sync is off: {e}"))
        .ok()
}

fn local_party(config: &Config, env: &dyn Fn(&str) -> Option<String>) -> Option<String> {
    let configured = &config.session.default_party_id;
    let named = party::name(configured).filter(|p| p != "default");
    named
        .or_else(|| party::from_env(env))
        .or_else(party::host)
        .or_else(|| Some(configured.clone()).filter(|p| !p.is_empty()))
}

// -- Writing answers ---------------------------------------------------------

/// What the agent should do with this answer.
fn advice(verdict: &Verdict, status: &str) -> (&'static str, String) {
    let quoted = |names: &[&str]| {
        let names: Vec<String> = names.iter().map(|n| format!("'{n}'")).collect();
        names.join(", ")
    };
    let (what, hint) = match verdict {
        Verdict::Miss(miss) if miss.reason == "unverified" => {
            return (
                "verify",
                format!(
                    "The source of the best match is gone, so nobody can check whether its text \
                     is current. Answer what the documents state and name the missing source: {}",
                    miss.refresh_targets.join(", ")
                ),
            )
        }
        Verdict::Miss(miss) if !miss.do_not_answer_from_genome => {
            return (
                "verify",
                format!(
                    "These documents matched, but nothing rated how well: this store has no \
                     calibration of its own. Answer only what they state. If they do not state \
                     it, use a tool from escalate_to: [{}]",
                    quoted(&miss.escalate_to)
                ),
            )
        }
        Verdict::Miss(miss) if !miss.refresh_targets.is_empty() => {
            let targets: Vec<&str> = miss
                .refresh_targets
                .iter()
                .take(3)
                .map(String::as_str)
                .collect();
            return (
                "refresh",
                format!(
                    "Genome has a {} candidate. Do not answer from genome. Re-read \
                     refresh_targets and re-call /context: {}",
                    miss.reason,
                    targets.join(", ")
                ),
            );
        }
        Verdict::Miss(miss) => {
            return (
                "escalate",
                format!(
                    "Genome has no usable signal for query. Do not answer from genome. Use a \
                     tool from escalate_to: [{}]",
                    quoted(&miss.escalate_to)
                ),
            )
        }
        Verdict::Know(know) if know.soft_stale => (
            "refresh",
            match know.basis {
                Some(Basis::Estimated) => {
                    "Top-1 is fresh; supporting context is stale. Plan a refresh of lower-ranked \
                     supporting genes."
                }
                _ => {
                    "Top-1 is fresh; supporting context is stale. Answer is safe to use, plan a \
                     refresh of lower-ranked supporting genes."
                }
            },
        ),
        Verdict::Know(_) => match status {
            "aligned" => ("trust", "Context is well-grounded. Use directly."),
            "sparse" => (
                "verify",
                "Context has gaps. Verify specific values before acting on them.",
            ),
            "stale" => (
                "refresh",
                "Expressed genes are outdated. Re-ingest source files or verify from disk.",
            ),
            _ => (
                "reread_raw",
                "Context is unreliable. Read raw files instead of trusting the genome.",
            ),
        },
    };
    let basis = match verdict {
        Verdict::Know(know) => know.basis,
        Verdict::Miss(_) => None,
    };
    match basis {
        None => (what, hint.to_string()),
        Some(Basis::Checked) => {
            let hint = format!("{hint} People checked answers like this one in this store.");
            (what, hint)
        }
        // Whatever else is said, nobody may take it for more than it is.
        Some(Basis::Estimated) => {
            let what = if what == "trust" { "verify" } else { what };
            let hint = match what {
                "verify" => "",
                _ => hint,
            };
            let hint = format!(
                "{hint} That these documents answer the question is this store's own estimate; \
                 nobody has checked it. Answer from them, name the source, and verify what \
                 matters."
            );
            (what, hint.trim_start().to_string())
        }
    }
}

/// Where each delivered document comes from, and who added it.
fn citations(
    reader: &Reader<'_>,
    window: &Window,
    verbose: bool,
) -> Result<Vec<Value>, EngineError> {
    let authors = authors(reader, &window.gene_ids).map_err(StoreError::from)?;
    let first = |tags: &[String]| json!(tags[..tags.len().min(5)]);
    let cite = |document: &crate::document::Document| {
        let id = &document.gene_id;
        let score = window.scores.get(id).copied().unwrap_or(0.0);
        let mut out = json!({
            "gene_id": id,
            "source": document.source_id.as_deref().unwrap_or_default(),
            "score": round_to(score, 3),
        });
        if let Some((party, handle)) = authors.get(id) {
            out["authored_by_party"] = json!(party);
            if let Some(handle) = handle.as_deref().filter(|h| !h.is_empty()) {
                out["authored_by_handle"] = handle.into();
            }
        }
        if verbose && !document.domains.is_empty() {
            out["domains"] = first(&document.domains);
        }
        if verbose && !document.entities.is_empty() {
            out["entities"] = first(&document.entities);
        }
        out
    };
    Ok(window.documents.iter().map(cite).collect())
}

type Authors = HashMap<String, (Option<String>, Option<String>)>;

/// The party of each document and the current name of who added it.
fn authors(reader: &Reader<'_>, ids: &[String]) -> rusqlite::Result<Authors> {
    let features = reader.features();
    if ids.is_empty() || !features.has_table("gene_attribution") {
        return Ok(Authors::new());
    }
    let (handle, join) = if features.has_table("participants") {
        let join = "LEFT JOIN participants p ON p.participant_id = ga.participant_id";
        ("p.handle", join)
    } else {
        ("NULL", "")
    };
    let sql = format!(
        "SELECT ga.gene_id, ga.party_id, {handle} FROM gene_attribution ga {join} \
         WHERE ga.gene_id IN ({})",
        placeholders(ids.len())
    );
    let mut statement = reader.connection().prepare(&sql)?;
    let rows = statement.query_map(params_from_iter(ids), |row| {
        Ok((row.get(0)?, (row.get(1)?, row.get(2)?)))
    })?;
    rows.collect()
}

/// A ULID: the time in milliseconds and 80 random bits, in 26 characters.
fn new_packet_id() -> String {
    const LETTERS: &[u8; 32] = b"0123456789ABCDEFGHJKMNPQRSTVWXYZ";
    let mut random = [0u8; 16];
    // Without a random source the ids still differ by time.
    if let Err(e) = getrandom::fill(&mut random) {
        log::warn!("no random numbers for a packet id: {e}");
    }
    let now = SystemTime::now().duration_since(UNIX_EPOCH);
    let milliseconds = now.map_or(0, |d| d.as_millis()) & ((1 << 48) - 1);
    let value = (milliseconds << 80) | (u128::from_be_bytes(random) >> 48);
    (0..26)
        .rev()
        .map(|i| LETTERS[(value >> (5 * i)) as usize & 31] as char)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn know(basis: Option<Basis>, soft_stale: bool) -> Verdict {
        Verdict::Know(KnowBlock {
            found: true,
            confidence: 0.9,
            top_score: 1.0,
            score_gap: 0.5,
            lexical_dense_agree: false,
            gene_id_match: None,
            coordinate_confidence: 0.5,
            soft_stale,
            basis,
        })
    }

    #[test]
    fn advice_never_hides_that_a_know_is_an_estimate() {
        for status in ["aligned", "sparse", "stale", "denatured"] {
            for is_old in [false, true] {
                let (what, hint) = advice(&know(Some(Basis::Estimated), is_old), status);
                assert_ne!(what, "trust", "{status}");
                assert!(hint.contains("own estimate"), "{status}: {hint}");
                assert!(!hint.contains("safe to use"), "{status}: {hint}");
                assert!(!hint.contains("Use directly"), "{status}: {hint}");

                let plain = advice(&know(None, is_old), status);
                let checked = advice(&know(Some(Basis::Checked), is_old), status);
                assert_eq!(checked.0, plain.0);
                assert!(checked.1.starts_with(&plain.1), "{checked:?}");
                assert!(checked.1.contains("People checked"));
            }
        }
    }
}
