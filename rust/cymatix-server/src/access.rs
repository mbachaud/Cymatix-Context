//! Asks plugins who somebody is, what they may do and see, and what may be
//! stored, and tells them what happened (`docs/plugins.md`).
//!
//! A plugin that does not answer, or answers with nonsense, lets nobody pass.

use std::collections::VecDeque;
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use axum::http::{HeaderMap, StatusCode};
use cymatix_core::config::Config;
use cymatix_core::policy::{Changes, Incoming, Policy, Verdict};
use cymatix_core::principal::Principal;
use cymatix_core::scope::Scope;
use cymatix_plugins::{Belongs, Found, Host, Page, Part, Problem};
use serde_json::{json, Map, Value};
use tokio::sync::{oneshot, Semaphore};

use crate::{Env, ServerError};

/// Requests that wait for a plugin at the same time; the rest wait for them.
pub const ASKING: usize = 64;
/// They have ten seconds to be ready.
const READY_WITHIN: Duration = Duration::from_secs(12);
/// An answer is held back for so long until its record has arrived.
const RECORDED_WITHIN: Duration = Duration::from_secs(5);
const TRY_AGAIN_AFTER: Duration = Duration::from_secs(1);
const EVENTS_AT_ONCE: usize = 200;
/// With so many waiting for a plugin, nothing more may happen.
const MOST_WAITING: usize = 10_000;
const LAST_RECORDS_WITHIN: Duration = Duration::from_secs(2);

pub(crate) struct Access {
    host: Host,
    seats: Arc<Semaphore>,
    authenticate: Vec<String>,
    authorize: Vec<String>,
    scopes: Vec<String>,
    ingest: Vec<String>,
    records: Vec<Arc<Records>>,
}

/// Why a request goes no further.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct Refusal {
    pub status: StatusCode,
    pub text: String,
}

impl Refusal {
    fn unavailable(what: &str) -> Self {
        Self {
            status: StatusCode::SERVICE_UNAVAILABLE,
            text: format!("{what} unavailable"),
        }
    }
}

/// A request, as plugins are told of it.
#[derive(Debug, Clone)]
pub(crate) struct Asked {
    pub method: String,
    pub path: String,
    pub action: String,
}

/// The plugins that decide something here, by what they offer. Fails for one
/// that should and cannot: it must not be passed over.
pub(crate) fn guards(found: &[Found], config: &Config) -> Result<(), ServerError> {
    let refuse = |why: String| Err(ServerError(why));
    for name in &config.plugins.required {
        let one = found.iter().find(|one| one.name == *name);
        let why = match one.map(|one| &one.plugin) {
            Some(Ok(_)) => continue,
            Some(Err(why)) => why.as_str(),
            None if !config.plugins.enabled => "[plugins] enabled = false",
            None => "it is not there",
        };
        return refuse(format!(
            "[plugins] required names {name}, which does not run: {why}"
        ));
    }
    for one in found {
        if let Err(why) = &one.plugin {
            if one.controls_access && !config.plugins.disabled.contains(&one.name) {
                return refuse(format!(
                    "the plugin {} controls access and does not run: {why}. Name it in [plugins] \
                     disabled to go on without it",
                    one.name
                ));
            }
        }
    }
    Ok(())
}

pub(crate) fn offers(found: &[Found], part: Part) -> bool {
    let mut plugins = found.iter().filter_map(|one| one.plugin.as_ref().ok());
    plugins.any(|plugin| plugin.manifest.provides.contains(&part))
}

impl Access {
    /// Starts the plugins for this server and waits until they are ready.
    /// `None` when there is none.
    pub fn start(
        found: Vec<Found>,
        config: &Config,
        url: String,
        data: PathBuf,
        env: Env<'_>,
    ) -> Option<Arc<Self>> {
        let is_ours = |part: &Part| part.role() == Some("server");
        let has_ours = |one: &Found| {
            let plugin = one.plugin.as_ref().ok();
            plugin.is_some_and(|plugin| plugin.manifest.provides.iter().any(is_ours))
        };
        if !found.iter().any(has_ours) {
            return None;
        }
        let lane = env("CYMATIX_LANE").map(|lane| lane.trim().to_string());
        let lane = lane.filter(|lane| !lane.is_empty());
        let mut belongs = Belongs::new("server", url, data, config);
        belongs
            .more
            .push(("CYMATIX_LANE", lane.unwrap_or_else(|| "stable".into())));
        let host = Host::start(found, belongs);
        let with =
            |part: Part| -> Vec<String> { host.with(part).into_iter().map(String::from).collect() };
        let (authenticate, authorize) = (with(Part::Authenticate), with(Part::Authorize));
        let (scopes, ingest) = (with(Part::RetrievalScope), with(Part::IngestPolicy));
        let audit = with(Part::Audit);
        for name in host.wait_until_ready(READY_WITHIN) {
            log::error!("plugin {name} is not ready; what it decides is refused until it is");
        }
        let access = Arc::new(Self {
            host,
            seats: Arc::new(Semaphore::new(ASKING)),
            authenticate,
            authorize,
            scopes,
            ingest,
            records: audit.into_iter().map(Records::new).collect(),
        });
        for records in &access.records {
            let (records, access) = (records.clone(), Arc::downgrade(&access));
            let send = move || records.send_all(&access);
            crate::in_background("cymatix-audit", send);
        }
        Some(access)
    }

    pub fn signs_in(&self) -> bool {
        !self.authenticate.is_empty()
    }

    pub fn authorizes(&self) -> bool {
        !self.authorize.is_empty()
    }

    pub fn sets_scopes(&self) -> bool {
        !self.scopes.is_empty()
    }

    pub fn checks_ingests(&self) -> bool {
        !self.ingest.is_empty()
    }

    /// Whether who is asking can change what they may see.
    pub fn controls_access(&self) -> bool {
        self.signs_in() || self.authorizes() || self.sets_scopes()
    }

    async fn on_thread<T: Send + 'static>(
        self: &Arc<Self>,
        work: impl FnOnce(&Self) -> T + Send + 'static,
    ) -> Option<T> {
        let seat = self.seats.clone().acquire_owned().await.ok()?;
        let this = self.clone();
        let work = move || {
            let _seat = seat;
            work(&this)
        };
        let done = tokio::task::spawn_blocking(work).await;
        done.map_err(|e| log::error!("asking a plugin crashed: {e}"))
            .ok()
    }

    /// Asks one, and says in the log why there is no answer.
    fn ask<T>(
        &self,
        name: &str,
        part: Part,
        question: &Value,
        read: impl FnOnce(&Value) -> Result<T, String>,
    ) -> Option<T> {
        let answer = self.host.call(name, part, question);
        let read = answer
            .map_err(|problem| problem.to_string())
            .and_then(|answer| read(&answer));
        read.map_err(|why| log::warn!("plugin {name}, {}: {why}", part.name()))
            .ok()
    }

    /// Who this is; `None` when no plugin knows them.
    pub async fn who(
        self: &Arc<Self>,
        asked: &Asked,
        headers: &HeaderMap,
        peer: IpAddr,
    ) -> Result<Option<Principal>, Refusal> {
        if !self.signs_in() {
            return Ok(None);
        }
        let question = json!({
            "method": asked.method,
            "path": asked.path,
            "headers": told_headers(headers),
            "client_ip": peer.to_string(),
        });
        let read = |answer: &Value| match answer.get("principal") {
            Some(Value::Null) => Ok(None),
            Some(principal) => Principal::read(principal).map(Some),
            None => Err("it does not say who that is".into()),
        };
        let look = move |this: &Self| {
            for name in &this.authenticate {
                if let Some(who) = this.ask(name, Part::Authenticate, &question, read)? {
                    return Some(Some(who));
                }
            }
            Some(None)
        };
        let who = self.on_thread(look).await.flatten();
        who.ok_or_else(|| Refusal::unavailable("Authentication service"))
    }

    /// Whether they may do this, and what they may see while they do.
    pub async fn permit(
        self: &Arc<Self>,
        asked: &Asked,
        principal: Option<&Principal>,
    ) -> Result<Option<Scope>, Refusal> {
        if !self.authorizes() && !self.sets_scopes() {
            return Ok(None);
        }
        let question = json!({
            "principal": principal,
            "action": asked.action,
            "path": asked.path,
            "method": asked.method,
        });
        let decide = move |this: &Self| {
            for name in &this.authorize {
                let read = |answer: &Value| match answer["allowed"].as_bool() {
                    Some(true) => Ok(None),
                    Some(false) => {
                        let reason = answer["reason"].as_str().unwrap_or_default();
                        Ok(Some(reason.to_string()))
                    }
                    None => Err("it does not say whether that is allowed".into()),
                };
                match this.ask(name, Part::Authorize, &question, read) {
                    Some(None) => {}
                    Some(Some(reason)) => {
                        let is_said = !reason.trim().is_empty();
                        return Err(Refusal {
                            status: StatusCode::FORBIDDEN,
                            text: if is_said { reason } else { "Forbidden".into() },
                        });
                    }
                    None => return Err(Refusal::unavailable("Authorization service")),
                }
            }
            let mut narrowest: Option<Scope> = None;
            for name in &this.scopes {
                let read = |answer: &Value| match answer.get("scope") {
                    Some(Value::Null) => Ok(None),
                    Some(scope) => Scope::read(scope).map(Some),
                    None => Err("it does not say what may be seen".into()),
                };
                let scope = this
                    .ask(name, Part::RetrievalScope, &question, read)
                    .ok_or_else(|| Refusal::unavailable("Retrieval scope"))?;
                narrowest = match (narrowest, scope) {
                    (Some(a), Some(b)) => Some(a.intersect(&b)),
                    (a, b) => a.or(b),
                };
            }
            Ok(narrowest)
        };
        let decided = self.on_thread(decide).await;
        decided.unwrap_or_else(|| Err(Refusal::unavailable("Authorization service")))
    }

    /// Hands a request for one of its pages to a plugin.
    pub async fn page(
        self: &Arc<Self>,
        name: String,
        question: Value,
    ) -> Result<Answered, Problem> {
        let ask = move |this: &Self| {
            let answer = this.host.call(&name, Part::ServerPages, &question)?;
            let audit = &answer["audit"];
            let ids = audit["resource_ids"].as_array().into_iter().flatten();
            Ok(Answered {
                page: Page::read(&answer)?,
                action: audit["action"].as_str().map(String::from),
                resource_ids: ids.filter_map(Value::as_str).map(String::from).collect(),
            })
        };
        let answered = self.on_thread(ask).await;
        answered.unwrap_or(Err(Problem::NotRunning))
    }

    /// Whether records arrive. While they do not, nothing may happen.
    pub fn can_record(&self) -> bool {
        self.records.iter().all(|records| {
            let now = held(&records.now);
            !now.is_failing && now.waiting.len() < MOST_WAITING
        })
    }

    /// Tells every plugin that keeps records. Waits until they have it, for a
    /// moment; `false` when one does not.
    pub async fn record(&self, event: Value, waits: bool) -> bool {
        let sent: Vec<_> = self
            .records
            .iter()
            .map(|records| records.add(event.clone()))
            .collect();
        if !waits {
            return true;
        }
        let all = async {
            for arrived in sent {
                if arrived.await.is_err() {
                    return false;
                }
            }
            true
        };
        tokio::time::timeout(RECORDED_WITHIN, all)
            .await
            .unwrap_or(false)
    }

    /// Sends what is still waiting, for a moment, and ends the plugins.
    pub fn stop(&self) {
        let until = Instant::now() + LAST_RECORDS_WITHIN;
        for records in &self.records {
            let mut now = held(&records.now);
            now.is_ending = true;
            records.changed.notify_all();
            while !now.waiting.is_empty() {
                let left = until.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    log::error!("{} audit events were not delivered", now.waiting.len());
                    break;
                }
                let waited = records.changed.wait_timeout(now, left);
                now = waited.unwrap_or_else(PoisonError::into_inner).0;
            }
        }
        self.host.stop();
    }
}

/// What a plugin answered for one of its pages, and what to record of it.
pub(crate) struct Answered {
    pub page: Page,
    pub action: Option<String>,
    pub resource_ids: Vec<String>,
}

/// Those that can say who somebody is. One that comes twice shows as such.
fn told_headers(headers: &HeaderMap) -> Value {
    let mut told: Map<String, Value> = Map::new();
    for (name, value) in headers {
        let name = name.as_str();
        if ["authorization", "cookie"].contains(&name) || name.starts_with("x-") {
            let value = String::from_utf8_lossy(value.as_bytes()).into_owned();
            let values = told.entry(name).or_insert_with(|| json!([]));
            values.as_array_mut().expect("a list").push(value.into());
        }
    }
    told.into()
}

impl Policy for Access {
    fn decide(&self, incoming: &Incoming<'_>) -> Verdict {
        let mut content: Option<String> = None;
        let mut added = Map::new();
        let mut metadata = incoming.metadata.cloned().unwrap_or_default();
        for name in &self.ingest {
            let now = content.as_deref().unwrap_or(incoming.content);
            let question = json!({
                "principal": incoming.principal,
                "content": now,
                "content_type": incoming.content_type,
                "metadata": metadata,
            });
            // Written as JSON a text can be six times as long.
            let limit = now.len().saturating_mul(6).saturating_add(1 << 20);
            let answer = self
                .host
                .call_for(name, Part::IngestPolicy, &question, limit);
            let answer = match answer {
                Ok(answer) => answer,
                Err(problem) => {
                    log::warn!("plugin {name}, ingest_policy: {problem}");
                    return Verdict::Unknown;
                }
            };
            match answer["allowed"].as_bool() {
                Some(true) => {}
                Some(false) => {
                    let reason = answer["reason"].as_str().filter(|why| !why.is_empty());
                    return Verdict::Denied(reason.unwrap_or("Blocked by ingest policy").into());
                }
                None => {
                    log::warn!("plugin {name}, ingest_policy: it does not say whether");
                    return Verdict::Unknown;
                }
            }
            match &answer["content"] {
                Value::Null => {}
                Value::String(text) => content = Some(text.clone()),
                _ => return Verdict::Unknown,
            }
            match &answer["metadata_patch"] {
                Value::Null => {}
                Value::Object(patch) => {
                    added.extend(patch.clone());
                    metadata.extend(patch.clone());
                }
                _ => return Verdict::Unknown,
            }
        }
        Verdict::Allowed(Changes {
            content: content.filter(|text| text != incoming.content),
            metadata: added,
        })
    }
}

// -- Records -----------------------------------------------------------------

/// The events one plugin has not confirmed yet, in order.
struct Records {
    name: String,
    now: Mutex<Waiting>,
    changed: Condvar,
}

#[derive(Default)]
struct Waiting {
    waiting: VecDeque<(Value, Option<oneshot::Sender<()>>)>,
    is_failing: bool,
    is_ending: bool,
}

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Records {
    fn new(name: String) -> Arc<Self> {
        Arc::new(Self {
            name,
            now: Mutex::default(),
            changed: Condvar::new(),
        })
    }

    fn add(&self, event: Value) -> oneshot::Receiver<()> {
        let (arrived, waits) = oneshot::channel();
        let mut now = held(&self.now);
        if now.waiting.len() < MOST_WAITING {
            now.waiting.push_back((event, Some(arrived)));
            self.changed.notify_all();
        } else {
            // Whoever waits for it is told that it did not arrive.
            log::error!("plugin {}, audit: too many events wait", self.name);
        }
        waits
    }

    /// Until the server ends. What was not confirmed is sent again, so an
    /// event can arrive twice; its `event_id` tells.
    fn send_all(&self, access: &std::sync::Weak<Access>) {
        let mut at_once = EVENTS_AT_ONCE;
        loop {
            let events: Vec<Value> = {
                let now = held(&self.now);
                let is_idle = |now: &mut Waiting| now.waiting.is_empty() && !now.is_ending;
                let now = self.changed.wait_while(now, is_idle);
                let now = now.unwrap_or_else(PoisonError::into_inner);
                if now.waiting.is_empty() {
                    return;
                }
                let events = now.waiting.iter().take(at_once);
                events.map(|(event, _)| event.clone()).collect()
            };
            let Some(access) = access.upgrade() else {
                return;
            };
            let sent = access
                .host
                .call(&self.name, Part::Audit, &json!({ "events": events }));
            let mut now = held(&self.now);
            match sent {
                Ok(_) => {
                    at_once = EVENTS_AT_ONCE;
                    if std::mem::take(&mut now.is_failing) {
                        log::info!("plugin {} takes audit events again", self.name);
                    }
                    for (_, arrived) in now.waiting.drain(..events.len()) {
                        let _ = arrived.map(|arrived| arrived.send(()));
                    }
                    self.changed.notify_all();
                }
                Err(problem) => {
                    // It may be one of them that the plugin does not take, or
                    // that they are too many.
                    if std::mem::replace(&mut at_once, 1) > 1 && events.len() > 1 {
                        log::warn!("plugin {}, audit: {problem}; one at a time now", self.name);
                        continue;
                    }
                    if !now.is_failing {
                        let name = &self.name;
                        log::error!("plugin {name}, audit: {problem}. Requests are refused");
                    }
                    now.is_failing = true;
                    let pause = self
                        .changed
                        .wait_timeout_while(now, TRY_AGAIN_AFTER, |now| !now.is_ending);
                    drop(pause);
                }
            }
        }
    }
}

// -- Actions -----------------------------------------------------------------

/// What a request does, for those who decide about it and for the record
/// (`classify_route`). The path is the one the routes see, decoded.
pub(crate) fn action_of(method: &str, path: &str) -> String {
    let parts: Vec<&str> = path.split('/').filter(|part| !part.is_empty()).collect();
    let reads = ["GET", "HEAD"].contains(&method);
    let gets = method == "GET";
    let by = |read: bool, a: &str, b: &str| if read { a.to_string() } else { b.to_string() };
    let first = parts.first().copied().unwrap_or_default();
    let named = match (first, parts.len()) {
        ("health", _) => "health.read",
        ("stats", 1) => "stats.read",
        _ if first.starts_with("metrics") => "metrics.read",
        ("context", 1) => "context.query",
        ("fingerprint", 1) => "context.packet",
        ("genes" | "documents", 2..) => "document.read",
        ("debug", 2..) => "debug.read",
        ("ingest", 1) => "ingest.write",
        ("consolidate", 1) => "consolidate.write",
        ("sessions", 1) => "session.read",
        ("sessions", _) => return by(gets, "session.read", "session.write"),
        ("session", 3..) if parts.last() == Some(&"manifest") => "session.read",
        ("replicas", 1) => "replica.read",
        ("replicas", _) => "replica.admin",
        ("bridge", 2) if parts[1] == "status" => "bridge.read",
        ("bridge", 2..) => "bridge.write",
        ("vault", 2) if parts[1] == "status" => "vault.read",
        ("vault", 2..) => "vault.write",
        ("sync", 2) if parts[1] == "status" => "sync.read",
        ("sync", 2..) => "sync.admin",
        ("trace", 2..) => return by(gets, "trace.read", "trace.write"),
        ("plugins", 2..) => return format!("plugin.{}", parts[1]),
        _ => match parts.join("/").as_str() {
            "v1/chat/completions" => "context.query",
            "context/packet" | "context/refresh-plan" => "context.packet",
            "context/expand" => "document.read",
            "hitl/emit" => "session.write",
            "hitl/recent" => "session.read",
            "export/obsidian" => "vault.write",
            "admin/swap-db" => "admin.swap_db",
            "admin/shutdown" | "admin/announce_restart" => "admin.shutdown",
            "admin/genes/tombstone" => "admin.tombstone",
            "admin/documents/delete" => "documents.delete",
            _ if first == "admin" && parts.len() > 1 => {
                return by(reads, "admin.read", "admin.write")
            }
            _ => return by(reads, "api.read", "api.write"),
        },
    };
    named.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn events_do_not_fill_the_memory() {
        let records = Records::new("guard".into());
        let mut last = records.add(json!({}));
        for _ in 1..MOST_WAITING {
            last = records.add(json!({}));
        }
        assert_eq!(last.try_recv(), Err(oneshot::error::TryRecvError::Empty));
        let mut refused = records.add(json!({}));
        let closed = Err(oneshot::error::TryRecvError::Closed);
        assert_eq!(refused.try_recv(), closed);
        assert_eq!(held(&records.now).waiting.len(), MOST_WAITING);
    }

    #[test]
    fn requests_are_named_as_in_python() {
        let vectors = include_str!("../../cymatix-core/tests/data/scope_vectors.json");
        let vectors: Value = serde_json::from_str(vectors).unwrap();
        let actions = vectors["actions"].as_array().unwrap();
        assert!(actions.len() > 60);
        for case in actions {
            let text = |at: usize| case[at].as_str().unwrap();
            assert_eq!(action_of(text(0), text(1)), text(2), "{case}");
        }
        let erase = action_of("POST", "/admin/documents/delete");
        assert_eq!(erase, "documents.delete");
    }

    #[test]
    fn a_header_that_comes_twice_shows() {
        let mut headers = HeaderMap::new();
        for (name, value) in [
            ("x-user", "a"),
            ("x-user", "b"),
            ("host", "h"),
            ("authorization", "Bearer x"),
        ] {
            headers.append(name, value.parse().unwrap());
        }
        let told = told_headers(&headers);
        assert_eq!(
            told,
            json!({"x-user": ["a", "b"], "authorization": ["Bearer x"]})
        );
    }
}
