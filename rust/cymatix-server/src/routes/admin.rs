//! Looking after the store (`server/routes_admin.py`).

use std::path::Path;
use std::sync::{Arc, PoisonError};
use std::time::{Duration, Instant};

use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::config::Config;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::erase::Selection;
use cymatix_core::files::{is_network_path, real_path, seconds};
use cymatix_core::marks::{NotMarked, MOST_DRAWN};
use cymatix_core::pytext::{char_prefix, round_to};
use cymatix_core::signals::is_true;
use cymatix_core::store::StoreError;
use cymatix_core::store_settings::StoreSettings;
use cymatix_core::writer::Checkpoint;
use serde_json::{json, Map, Value};

use super::params::{Params, RawParams};
use super::{answer_from, error, fields_of, seated, Body, Fields};
use crate::caller::Caller;
use crate::Shared;

type App = State<Arc<Shared>>;

/// One at a time, and beside the questions.
async fn done(
    shared: Arc<Shared>,
    who: Caller,
    headers: &HeaderMap,
    what: &'static str,
    work: impl FnOnce(&Engine) -> Result<Value, StoreError> + Send + 'static,
) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, headers) {
        return refused;
    }
    let seat = shared.seats.upkeep.clone();
    let work = move |engine: &Engine| Ok((StatusCode::OK, work(engine)?));
    answer_from(seat, shared, who, what, work).await
}

/// Questions always see the last change, so there is nothing to open again.
pub async fn refresh(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    done(shared, who, &headers, "a refresh", |engine| {
        engine.forget_file_times();
        Ok(json!({"refreshed": true, "genes": engine.corpus_size()?}))
    })
    .await
}

pub async fn checkpoint(
    State(shared): App,
    who: Caller,
    headers: HeaderMap,
    params: RawParams,
) -> Response {
    let mode = Params::from(params).owned("mode");
    let mode = mode.unwrap_or_else(|| "PASSIVE".into());
    done(shared, who, &headers, "a checkpoint", move |engine| {
        let how = match mode.to_uppercase().as_str() {
            "FULL" => Checkpoint::Full,
            "RESTART" => Checkpoint::Restart,
            "TRUNCATE" => Checkpoint::Truncate,
            _ => Checkpoint::Passive,
        };
        // One that a question holds up is no failure.
        if let Err(e) = engine.checkpoint(how) {
            log::warn!("a checkpoint failed: {e}");
        }
        Ok(json!({"checkpointed": true, "mode": mode}))
    })
    .await
}

pub async fn vacuum(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    done(shared, who, &headers, "a vacuum", |engine| {
        let size = || {
            let file = std::fs::metadata(engine.store().path());
            file.map_or(0, |file| file.len() as i64)
        };
        let before = size();
        engine.vacuum()?;
        let after = size();
        let share = (before - after) as f64 / before.max(1) as f64;
        Ok(json!({
            "ok": true,
            "before_bytes": before,
            "after_bytes": after,
            "reclaimed_bytes": before - after,
            "reclaimed_pct": round_to(share * 100.0, 1),
        }))
    })
    .await
}

pub async fn compact(
    State(shared): App,
    who: Caller,
    headers: HeaderMap,
    params: RawParams,
) -> Response {
    let dry_run = match Params::from(params).flag("dry_run", false) {
        Ok(dry_run) => dry_run,
        Err(refused) => return *refused,
    };
    done(shared, who, &headers, "a compaction", move |engine| {
        Ok(json!(engine.compact(dry_run)?))
    })
    .await
}

pub async fn backfill_facts(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    done(shared, who, &headers, "a search for facts", |engine| {
        let looked_at = engine.backfill_facts()?;
        Ok(json!({"backfilled": looked_at, "total": engine.corpus_size()?}))
    })
    .await
}

/// Goes on with another store, without a restart.
pub async fn swap(State(shared): App, who: Caller, headers: HeaderMap, body: Body) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    let path = match fields.get("path") {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(path)) => path.clone(),
        Some(_) => return error(StatusCode::BAD_REQUEST, "path must be a string"),
    };
    let read_only = fields.get("read_only").is_some_and(is_true);
    // Before anything looks at the path: a caller must not learn whether a
    // file outside these folders exists.
    let roots = shared.whole_engine().config().server.swap_db_roots.clone();
    let roots: Vec<&String> = roots.iter().filter(|root| !root.is_empty()).collect();
    if !roots.is_empty() && !path.is_empty() && !is_within(&path, &roots) {
        let text = format!("path outside [server] swap_db_roots: {path}");
        return error(StatusCode::FORBIDDEN, &text);
    }
    if path.is_empty() || !Path::new(&path).exists() {
        let text = format!("path not found: {path}");
        return error(StatusCode::BAD_REQUEST, &text);
    }
    let seat = shared.seats.upkeep.clone();
    let swapped = seated(&seat, move || swap_to(&shared, &path, read_only)).await;
    let failed = |e: &dyn std::fmt::Display| {
        log::warn!("the store was not swapped: {e}");
        let text = format!("swap failed: {e}");
        error(StatusCode::INTERNAL_SERVER_ERROR, &text)
    };
    match swapped {
        Ok(Ok(body)) => Json(body).into_response(),
        Ok(Err(e)) => failed(&e),
        Err(e) => failed(&e),
    }
}

/// Whether the path is below one of these folders, links followed. Looking at
/// a path on another host connects to that host, so such a path has to be
/// spelled as below a folder first.
fn is_within(path: &str, roots: &[&String]) -> bool {
    let below = |root: &&String| Path::new(path).starts_with(Path::new(root.as_str()));
    if is_network_path(path) && !roots.iter().any(below) {
        return false;
    }
    let wanted = real_path(Path::new(path));
    let mut roots = roots.iter().map(|root| real_path(Path::new(root)));
    roots.any(|root| wanted.starts_with(root))
}

/// The settings lie beside the store, and beside each link to it.
fn is_frozen(store: &Path) -> bool {
    StoreSettings::load(store).is_frozen || StoreSettings::load(&real_path(store)).is_frozen
}

fn swap_to(shared: &Shared, path: &str, read_only: bool) -> Result<Value, StoreError> {
    let started = Instant::now();
    let old = shared.whole_engine();
    let access = match old.access() {
        // This server was started to write nothing at all.
        Access::ReadOnly => Access::ReadOnly,
        _ if read_only || is_frozen(Path::new(path)) => Access::Frozen,
        _ => Access::ReadWrite,
    };
    let new = Arc::new(old.with_store(Path::new(path), access)?);
    shared.go_on_with(new.clone());
    let old_path = old.store().path().to_string_lossy().into_owned();
    leave(old);
    let elapsed = round_to(started.elapsed().as_secs_f64() * 1000.0, 1);
    log::info!("swapped the store {old_path} for {path}");
    Ok(json!({
        "swapped": true,
        "old_path": old_path,
        "new_path": path,
        "read_only": read_only,
        "genes": new.corpus_size()?,
        "elapsed_ms": elapsed,
    }))
}

/// Closes the store once the questions that still read it are answered. After
/// five seconds the last of them closes it.
fn leave(engine: Arc<Engine>) {
    let started = Instant::now();
    let mut engine = engine;
    loop {
        match Arc::try_unwrap(engine) {
            Ok(last) => return last.leave_store(),
            Err(shared) => engine = shared,
        }
        if started.elapsed() > Duration::from_secs(5) {
            log::warn!("the old store is still in use by a request");
            return;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// Deletes documents for good. Every field narrows what is meant, so one that
/// is not understood is refused.
pub async fn erase(State(shared): App, who: Caller, headers: HeaderMap, body: Body) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    let (selection, dry_run) = match selection(&fields) {
        Ok(read) => read,
        Err(problem) => return error(StatusCode::BAD_REQUEST, &problem),
    };
    let seat = shared.seats.upkeep.clone();
    answer_from(seat, shared, who, "an erasure", move |engine| {
        Ok(match engine.erase(&selection, dry_run)? {
            Ok(done) => (StatusCode::OK, json!(done)),
            Err(why) => (StatusCode::FORBIDDEN, json!({ "error": why })),
        })
    })
    .await
}

fn selection(fields: &Fields) -> Result<(Selection, bool), String> {
    let (mut selection, mut dry_run) = (Selection::default(), false);
    for (name, value) in fields {
        let text = || match value {
            Value::String(text) if !text.is_empty() => Ok(Some(text.clone())),
            _ => Err(format!("{name} must be a text")),
        };
        match name.as_str() {
            "org_id" => selection.org = text()?,
            "participant_id" => selection.participant = text()?,
            "source_id" => selection.source = text()?,
            "gene_ids" => {
                let ids = serde_json::from_value(value.clone());
                selection.ids = Some(ids.map_err(|_| "gene_ids must be a list of texts")?);
            }
            "before" => {
                let before = value.as_f64().ok_or("before must be a number of seconds")?;
                selection.before = Some(before);
            }
            "dry_run" => dry_run = value.as_bool().ok_or("dry_run must be true or false")?,
            _ => return Err(format!("unknown field {name}")),
        }
    }
    match selection.is_empty() {
        true => Err("name gene_ids, org_id, participant_id, source_id or before".into()),
        false => Ok((selection, dry_run)),
    }
}

/// How far the marks are.
pub async fn marks(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    marked(shared, who, &headers, |engine| engine.marks()).await
}

/// Draws questions with `draw`, or marks the answers to one.
pub async fn mark(State(shared): App, who: Caller, headers: HeaderMap, body: Body) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    let Some(number) = fields.get("draw") else {
        return marked(shared, who, &headers, move |engine| engine.mark(&fields)).await;
    };
    let number = number.as_u64().and_then(|n| usize::try_from(n).ok());
    let number = number.filter(|n| (1..=MOST_DRAWN).contains(n));
    // Of all questions, or of those whose answers the store calls known.
    let is_check = match (fields.get("of").and_then(Value::as_str), fields.len()) {
        (None, 1) | (Some("all"), 2) => Some(false),
        (Some("known"), 2) => Some(true),
        _ => None,
    };
    match number.zip(is_check) {
        Some((n, is_check)) => {
            let draw = move |engine: &Engine| match is_check {
                true => engine.draw_check(n),
                false => engine.draw_marks(n),
            };
            marked(shared, who, &headers, draw).await
        }
        None => {
            let text = format!(
                "draw must be a number from 1 to {MOST_DRAWN}, alone or with \"of\": all or known"
            );
            error(StatusCode::BAD_REQUEST, &text)
        }
    }
}

async fn marked(
    shared: Arc<Shared>,
    who: Caller,
    headers: &HeaderMap,
    work: impl FnOnce(&Engine) -> Result<Value, NotMarked> + Send + 'static,
) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, headers) {
        return refused;
    }
    let seat = shared.seats.upkeep.clone();
    answer_from(seat, shared, who, "marking answers", move |engine| {
        let problem = match work(engine) {
            Ok(done) => return Ok((StatusCode::OK, done)),
            Err(NotMarked::Failed(e)) => return Err(e),
            Err(problem) => problem,
        };
        let status = match problem {
            NotMarked::Refused(_) => StatusCode::BAD_REQUEST,
            _ => StatusCode::FORBIDDEN,
        };
        Ok((status, json!({ "error": problem.to_string() })))
    })
    .await
}

/// What this server is made of, for the dashboard. Python also lists parts
/// that this server never has.
pub async fn components(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let active = shared.active.lock();
    let quiet = active.unwrap_or_else(PoisonError::into_inner).elapsed();
    let status = match quiet < IDLE_AFTER {
        true => "running",
        false => "idle",
    };
    // Python looks whether spaCy is loaded, which the rules tagger never does.
    let mut parts = vec![json!({
        "name": "cpu_tagger",
        "kind": "encoder",
        "status": "idle (not loaded)",
        "loaded": false,
    })];
    if shared.whole_engine().config().ingestion.entity_graph {
        let part = json!({
            "name": "entity_graph",
            "kind": "encoder",
            "status": status,
            "loaded": true,
        });
        parts.push(part);
    }
    Json(json!({
        "count": parts.len(),
        "components": parts,
        "last_activity_s_ago": round_to(quiet.as_secs_f64(), 1),
        "idle_threshold_s": IDLE_AFTER.as_secs_f64(),
    }))
    .into_response()
}

const IDLE_AFTER: Duration = Duration::from_secs(60);

/// Which file is open, so that the launcher can see when it is not the one
/// that was chosen.
pub async fn store_file(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    done(shared, who, &headers, "looking at the store", |engine| {
        let path = real_path(engine.store().path());
        let mut shown = json!({
            "path": path.to_string_lossy(),
            "configured_path": engine.config().genome.path,
            "env_override": std::env::var("CYMATIX_GENOME_PATH").ok(),
        });
        match std::fs::metadata(&path) {
            Ok(file) => {
                shown["size_bytes"] = file.len().into();
                let changed = file.modified().ok().map(seconds);
                shown["mtime"] = json!(changed);
            }
            Err(e) => shown["error"] = format!("stat failed: {e}").into(),
        }
        shown["total_genes"] = engine.corpus_size()?.into();
        Ok(shown)
    })
    .await
}

/// Goes on with the settings as the file has them now. What a running server
/// cannot change is named, and stays.
pub async fn reload(State(shared): App, who: Caller, headers: HeaderMap) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let seat = shared.seats.upkeep.clone();
    match seated(&seat, move || reloaded(&shared)).await {
        Ok(body) => Json(body).into_response(),
        Err(e) => {
            log::error!("reading the settings again crashed: {e}");
            error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
        }
    }
}

fn reloaded(shared: &Shared) -> Value {
    let env = |name: &str| std::env::var(name).ok();
    let old = shared.whole_engine();
    let (mut changes, mut fixed) = (Map::new(), Vec::new());
    let load = || {
        let loaded = Config::load(shared.settings.as_deref(), &env);
        let (mut config, warnings) = loaded.map_err(|e| e.to_string())?;
        for warning in warnings {
            log::warn!("{warning}");
        }
        if shared.settings.is_some() && config.source.status == "missing" {
            return Err(format!("no such config file: {}", config.source.path));
        }
        // The store was named when this server started.
        config.genome.path = old.config().genome.path.clone();
        StoreSettings::load(old.store().path()).apply_to(&mut config.sync);
        let fixed = config.keep_fixed(old.config());
        let new = old.with_config(config, &env).map_err(|e| e.to_string())?;
        Ok((new, fixed))
    };
    match load() {
        Ok((new, differ)) => {
            let size = |engine: &Engine| engine.config().budget.max_genes_per_turn;
            if size(&old) == size(&new) {
                let text = "reloaded (no visible changes)";
                changes.insert("config".into(), text.into());
            } else {
                let sizes = json!({"old": size(&old), "new": size(&new)});
                changes.insert("max_genes_per_turn".into(), sizes);
            }
            fixed = differ;
            shared.go_on_with(Arc::new(new));
        }
        Err(e) => {
            log::warn!("the settings stay as they were: {e}");
            let text = char_prefix(&e, 200);
            changes.insert("config_error".into(), text.into());
        }
    }
    let engine = shared.whole_engine();
    engine.forget_file_times();
    match engine.corpus_size() {
        Ok(count) => changes.insert("genome_genes".into(), count.into()),
        Err(e) => changes.insert("genome_error".into(), e.to_string().into()),
    };
    log::info!("read the settings again");
    let mut body = json!({"reloaded": true, "changes": changes});
    if !fixed.is_empty() {
        body["restart_required"] = fixed.into();
    }
    body
}

/// Answers, then ends this server as Ctrl+C does.
pub async fn shut_down(
    State(shared): App,
    who: Caller,
    headers: HeaderMap,
    body: Body,
) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let fields = fields_of(body).unwrap_or_default();
    let said = |name: &str, default: &str| match fields.get(name).filter(|v| is_true(v)) {
        Some(value) => value.clone(),
        None => default.into(),
    };
    let actor = said("actor", "unknown");
    let reason = said("reason", "manual shutdown");
    log::warn!("asked to end by {actor}: {reason}");
    shared.ends.notify_one();
    Json(json!({
        "shutting_down": true,
        "actor": actor,
        "reason": reason,
        "hint": "Poll GET /stats -- connection refused means shutdown complete.",
    }))
    .into_response()
}
