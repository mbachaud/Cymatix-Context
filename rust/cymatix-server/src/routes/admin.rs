//! Looking after the store (`server/routes_admin.py`).

use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::files::{is_network_path, real_path};
use cymatix_core::pytext::round_to;
use cymatix_core::signals::is_true;
use cymatix_core::store::StoreError;
use cymatix_core::store_settings::StoreSettings;
use cymatix_core::writer::Checkpoint;
use serde_json::{json, Value};

use super::about::refuse_stranger;
use super::params::{Params, RawParams};
use super::{answer_from, error, fields_of, seated, Body};
use crate::Shared;

type App = State<Arc<Shared>>;

/// One at a time, and beside the questions.
async fn done(
    shared: Arc<Shared>,
    headers: &HeaderMap,
    what: &'static str,
    work: impl FnOnce(&Engine) -> Result<Value, StoreError> + Send + 'static,
) -> Response {
    if let Some(refused) = refuse_stranger(&shared, headers) {
        return refused;
    }
    let seat = shared.seats.upkeep.clone();
    let work = move |engine: &Engine| Ok((StatusCode::OK, work(engine)?));
    answer_from(seat, shared, what, work).await
}

/// Questions always see the last change, so there is nothing to open again.
pub async fn refresh(State(shared): App, headers: HeaderMap) -> Response {
    done(shared, &headers, "a refresh", |engine| {
        engine.forget_file_times();
        Ok(json!({"refreshed": true, "genes": engine.corpus_size()?}))
    })
    .await
}

pub async fn checkpoint(State(shared): App, headers: HeaderMap, params: RawParams) -> Response {
    let mode = Params::from(params).owned("mode");
    let mode = mode.unwrap_or_else(|| "PASSIVE".into());
    done(shared, &headers, "a checkpoint", move |engine| {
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

pub async fn vacuum(State(shared): App, headers: HeaderMap) -> Response {
    done(shared, &headers, "a vacuum", |engine| {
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

pub async fn compact(State(shared): App, headers: HeaderMap, params: RawParams) -> Response {
    let dry_run = match Params::from(params).flag("dry_run", false) {
        Ok(dry_run) => dry_run,
        Err(refused) => return *refused,
    };
    done(shared, &headers, "a compaction", move |engine| {
        Ok(json!(engine.compact(dry_run)?))
    })
    .await
}

pub async fn backfill_facts(State(shared): App, headers: HeaderMap) -> Response {
    done(shared, &headers, "a search for facts", |engine| {
        let looked_at = engine.backfill_facts()?;
        Ok(json!({"backfilled": looked_at, "total": engine.corpus_size()?}))
    })
    .await
}

/// Goes on with another store, without a restart.
pub async fn swap(State(shared): App, headers: HeaderMap, body: Body) -> Response {
    if let Some(refused) = refuse_stranger(&shared, &headers) {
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
    let roots = shared.engine().config().server.swap_db_roots.clone();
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
    let old = shared.engine();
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
