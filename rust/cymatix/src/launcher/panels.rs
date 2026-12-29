//! What the dashboard shows (`launcher/collector.py`): answers of the server,
//! put together for the pages. A panel without an answer is left out.

use std::collections::BTreeSet;
use std::time::Duration;

use cymatix_core::config::Config;
use cymatix_core::pytext::{py_sum, round_to};
use indexmap::IndexMap;
use serde_json::{json, Map, Value};

use super::supervisor::Supervisor;
use crate::commands::client;

const ASK_WITHIN: Duration = Duration::from_secs(4);
/// How many requests are listed.
const RUNS: usize = 20;
/// These run within another stage, whose time holds theirs.
const NESTED: [&str; 2] = ["delivery_lookup", "delivery_log"];
/// What a caller waits for; the rest is done after the answer.
const PACKET: [&str; 6] = [
    "classify", "extract", "express", "rerank", "splice", "assemble",
];

/// The server's process, with or without an answer from it.
pub fn process(server: &Supervisor) -> Value {
    let spec = server.spec();
    let pid = server.pid();
    let mut out = json!({
        "running": pid.is_some(),
        "port": spec.port,
        "host": spec.host,
        "availability": if pid.is_some() { "available" } else { "unavailable" },
        "paths": {
            "state_file": spec.state.to_string_lossy(),
            "cymatix_log": spec.log.to_string_lossy(),
        },
        "start_pending": server.is_pending(),
    });
    if let Some(pid) = pid {
        let (reason, at) = server.last_restart();
        out["pid"] = pid.into();
        out["uptime_s"] = round_to(server.uptime_s().unwrap_or_default(), 1).into();
        out["last_restart_reason"] = reason;
        out["last_restart_at"] = at;
        out["next_action"] =
            "Wait for the health probe or use Restart if Cymatix looks stuck.".into();
    } else {
        if let Some(pid) = server.stranger() {
            out["orphan_pid"] = pid.into();
        }
        out["next_action"] = "Click Start to launch Cymatix.".into();
    }
    if let Some(error) = server.last_error() {
        out["last_error"] = json!({
            "operation": error.operation,
            "message": error.message,
            "at": error.at,
        });
    }
    out
}

/// Asks a running server for everything and adds it to the state.
pub fn add_answers(state: &mut Map<String, Value>, base: &str) {
    let http = client(ASK_WITHIN);
    let ask = |path: &str| -> Option<Value> {
        let reply = http.as_ref().ok()?.get(format!("{base}{path}")).send();
        let reply = reply.ok().filter(|reply| reply.status() == 200)?;
        let answer = serde_json::from_slice(&reply.bytes().ok()?).ok()?;
        Some(answer).filter(|answer: &Value| answer.as_object().is_some_and(|a| !a.is_empty()))
    };
    let mut about = state["cymatix"].take();
    let mut is_there = false;

    if let Some(stats) = ask("/stats") {
        is_there = true;
        add_version(&mut about, &stats);
        state.insert("genes".into(), chunks(&stats));
    }
    let sessions = ask("/sessions?status=all");
    let people = sessions.as_ref().and_then(|s| s["participants"].as_array());
    if let Some(people) = people.filter(|people| !people.is_empty()) {
        is_there = true;
        add_people(state, people);
    }
    let health = ask("/health");
    if let Some(health) = &health {
        add_version(&mut about, health);
        about["ribosome"] = health["ribosome"].clone();
        about["health_message"] = health["message"].clone();
        let is_well = health["status"] == "ok";
        about["availability"] = if is_well { "available" } else { "degraded" }.into();
        let is_out = |what: &str| health["checks"][what] == false;
        about["next_action"] = match () {
            () if is_well => {
                "Cymatix is healthy. Query it through MCP or the OpenAI-compatible endpoint."
            }
            () if is_out("upstream_ready") => {
                "Start or fix the upstream model server, then use Restart if Cymatix stays \
                 degraded."
            }
            () if is_out("genome_ready") => {
                "Inspect the local genome database, then use Restart if Cymatix stays degraded."
            }
            () => "Cymatix responded unexpectedly. Restart it from the launcher UI.",
        }
        .into();
    }
    if let Some(tools) = ask("/admin/components").filter(|all| is_some(&all["components"])) {
        is_there = true;
        state.extend(components(&tools).map(|tools| ("tools".into(), tools)));
    }
    let tokens = ask("/metrics/tokens");
    if let Some(tokens) = tokens.filter(|t| is_some(&t["session"]) || is_some(&t["lifetime"])) {
        is_there = true;
        let counts = json!({
            "session": token_counts(&tokens["session"]),
            "lifetime": token_counts(&tokens["lifetime"]),
        });
        state.insert("tokens".into(), counts);
    }
    if let Some(store) = ask("/admin/genome") {
        is_there = true;
        let fields = [
            "path",
            "configured_path",
            "env_override",
            "size_bytes",
            "total_genes",
            "error",
        ];
        let fields = fields.map(|name| (name.to_string(), store[name].clone()));
        let live = Value::from_iter(fields);
        if let Some(panel) = state.get_mut("database") {
            panel["live"] = live;
        }
    }
    let events = ask("/debug/pipeline/recent?limit=128");
    if let Some((answer, events)) = events
        .as_ref()
        .and_then(|a| Some((a, a["events"].as_array()?)))
    {
        is_there = true;
        state.insert("pipeline".into(), pipeline(events, &answer["ring_max"]));
        state.extend(delivery(events).map(|delivery| ("delivery".into(), delivery)));
    }

    if health.is_none() {
        about["availability"] = if is_there { "available" } else { "degraded" }.into();
        about["next_action"] = match is_there {
            true => {
                "Cymatix is responding; the launcher health endpoint has not answered yet (cold \
                 start, or an older build)."
            }
            false => {
                "The Cymatix process exists but did not answer its health endpoints. Restart it \
                 from the launcher UI."
            }
        }
        .into();
    }
    state["cymatix"] = about;
}

/// Whether Python would call it true.
fn is_some(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(is_so) => *is_so,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
    }
}

fn number(value: &Value) -> f64 {
    value.as_f64().unwrap_or_default()
}

/// A field, or this if the answer lacks it.
fn field(of: &Value, name: &str, otherwise: impl Into<Value>) -> Value {
    of.get(name).cloned().unwrap_or_else(|| otherwise.into())
}

fn add_version(about: &mut Value, answer: &Value) {
    let version = [&answer["version"], &answer["cymatix_version"]];
    let version = version.into_iter().find(|version| is_some(version));
    let version = version.and_then(Value::as_str).map(str::trim);
    if let Some(version) = version.filter(|version| !version.is_empty()) {
        about["version"] = version.into();
    }
}

fn chunks(stats: &Value) -> Value {
    json!({
        "total": field(stats, "total_genes", 0),
        "raw_chars": field(stats, "total_chars_raw", 0),
        "compressed_chars": field(stats, "total_chars_compressed", 0),
        "compression_ratio": round_to(number(&field(stats, "compression_ratio", 1.0)), 2),
    })
}

fn token_counts(counts: &Value) -> Value {
    let count = |name: &str| number(&counts[name]) as i64;
    let (exact, estimated) = (count("total"), count("estimated_total"));
    json!({"total": exact + estimated, "exact": exact, "estimated": estimated})
}

// -- Who is connected ----------------------------------------------------------

fn rank(status: &str) -> usize {
    let order = ["active", "idle", "stale", "gone"];
    let status = status.trim().to_lowercase();
    order.iter().position(|one| *one == status).unwrap_or(99)
}

fn text<'a>(of: &'a Value, name: &str) -> &'a str {
    of[name].as_str().unwrap_or_default()
}

/// The chat program, unless it did not say.
fn program<'a>(of: &'a Value, name: &str) -> Option<&'a str> {
    of[name]
        .as_str()
        .filter(|name| !["", "unknown"].contains(name))
}

/// Who somebody is and where, as one text.
fn label(of: &Value) -> Option<String> {
    let kind = Some(text(of, "agent_kind")).filter(|kind| !kind.is_empty());
    match (kind, program(of, "mcp_host")) {
        (Some(kind), Some(host)) if kind.to_lowercase() != host.to_lowercase() => {
            Some(format!("{kind} + {host}"))
        }
        (kind, host) => kind.or(host).map(String::from),
    }
}

fn tooltip(of: &Value) -> Value {
    let said = |name: &str, otherwise: &str| match text(of, name) {
        "" => otherwise.to_string(),
        text => text.to_string(),
    };
    let place = program(of, "ide_detected").or(program(of, "mcp_host"));
    json!({
        "model_label": said("model_id", "Not announced"),
        "ide_label": place.unwrap_or("Not detected"),
        "agent_kind_label": said("agent_kind", "Not set"),
        "ide_detection_via": said("ide_detection_via", "no_match"),
    })
}

fn identity(of: &Value) -> String {
    let party = text(of, "party_id");
    match text(of, "workspace") {
        "" => party.into(),
        workspace => format!("{party} \u{b7} {workspace}"),
    }
}

fn one_session(of: &Value, status: Value) -> Value {
    let id = text(of, "participant_id");
    json!({
        "handle": of["handle"],
        "party_id": of["party_id"],
        "workspace": of["workspace"],
        "status": status,
        "last_seen_s_ago": field(of, "last_seen_s_ago", 0),
        "participant_id": id,
        "participant_id_short": id.chars().take(8).collect::<String>(),
        "identifier": identity(of),
        "host_label": label(of),
        "tooltip": tooltip(of),
    })
}

fn add_people(state: &mut Map<String, Value>, people: &[Value]) {
    let parties: BTreeSet<&str> = people.iter().map(|one| text(one, "party_id")).collect();
    let parties = json!({"count": parties.len(), "party_ids": parties});
    state.insert("parties".into(), parties);
    state.insert("participants".into(), identities(people));

    let mut sorted: Vec<&Value> = people.iter().collect();
    let seen = |one: &Value| number(&one["last_seen_s_ago"]);
    sorted.sort_by(|a, b| {
        let ranks = rank(text(a, "status")).cmp(&rank(text(b, "status")));
        ranks.then_with(|| seen(a).total_cmp(&seen(b)))
    });
    let mut away = Vec::new();
    for one in &sorted {
        let status = text(one, "status").trim().to_lowercase();
        if status != "active" {
            let status = if status.is_empty() {
                "unknown"
            } else {
                &status
            };
            away.push(one_session(one, status.into()));
        }
    }
    if !away.is_empty() {
        let away = json!({"count": away.len(), "entries": away});
        state.insert("disconnected_agents".into(), away);
    }
    let all: Vec<Value> = sorted
        .iter()
        .map(|one| one_session(one, one["status"].clone()))
        .collect();
    let active = all.iter().filter(|one| one["status"] == "active").count();
    let all = json!({"count": all.len(), "active_count": active, "entries": all});
    state.insert("all_agents".into(), all);
}

/// Several sessions of the same agent are shown as one.
fn identities(people: &[Value]) -> Value {
    let mut groups: IndexMap<[String; 3], Value> = IndexMap::new();
    for one in people {
        let key = ["party_id", "handle", "workspace"];
        let key = key.map(|name| text(one, name).trim().to_lowercase());
        let group = groups.entry(key).or_insert_with(|| {
            json!({
                "handle": one["handle"],
                "party_id": one["party_id"],
                "workspace": one["workspace"],
                "identifier": identity(one),
                "status": one["status"],
                "last_seen_s_ago": one["last_seen_s_ago"],
                "session_count": 0,
                "active_session_count": 0,
                "host_label": label(one),
                "tooltip": tooltip(one),
            })
        });
        let more = |count: &Value, by: bool| (count.as_i64().unwrap_or(0) + i64::from(by)).into();
        let is_active = one["status"] == "active";
        group["session_count"] = more(&group["session_count"], true);
        group["active_session_count"] = more(&group["active_session_count"], is_active);
        if rank(text(one, "status")) < rank(text(group, "status")) {
            group["status"] = one["status"].clone();
        }
        if number(&one["last_seen_s_ago"]) < number(&group["last_seen_s_ago"]) {
            group["last_seen_s_ago"] = one["last_seen_s_ago"].clone();
        }
    }
    let known = groups.len();
    let active = groups
        .into_values()
        .filter(|group| group["status"] == "active");
    let mut active: Vec<Value> = active.collect();
    let seen = |one: &Value| number(&one["last_seen_s_ago"]);
    active.sort_by(|a, b| seen(a).total_cmp(&seen(b)));
    json!({
        "count": active.len(),
        "identity_total_count": known,
        "total_count": people.len(),
        "entries": active,
    })
}

// -- Parts of the server, and models -------------------------------------------

fn components(answer: &Value) -> Option<Value> {
    let all = answer["components"].as_array()?;
    let name = |one: &Value| text(one, "name").trim().to_lowercase();
    // The compressor has no place here: it is no tool of its own.
    let shown = all.iter().filter(|one| name(one) != "ribosome").cloned();
    let shown = shown.map(|mut one| {
        if !is_some(&one["description"]) {
            if let Some(text) = about_component(&name(&one)) {
                one["description"] = text.into();
            }
        }
        one
    });
    let shown: Vec<Value> = shown.collect();
    let count = answer["count"]
        .as_i64()
        .filter(|_| answer.get("count").is_some());
    let count = match answer.get("count") {
        Some(_) => count.unwrap_or(0),
        None => all.len() as i64,
    };
    (!shown.is_empty()).then(|| {
        json!({
            "count": shown.len(),
            "source_count": count,
            "hidden_count": (count - shown.len() as i64).max(0),
            "entries": shown,
            "last_activity_s_ago": answer["last_activity_s_ago"],
        })
    })
}

fn about_component(name: &str) -> Option<&'static str> {
    Some(match name {
        "cpu_tagger" => "Ingest-time tagger: assigns keywords and entities to each chunk, on CPU.",
        "entity_graph" => "Entity index: links chunks that mention the same entity.",
        "headroom" => "Headroom proxy integration: routes upstream requests through Headroom.",
        _ => return None,
    })
}

/// The models Ollama has in memory just now.
pub fn models(ollama: &str) -> Option<Value> {
    let url = format!("{}/api/ps", ollama.trim_end_matches('/'));
    let reply = client(ASK_WITHIN).ok()?.get(url).send().ok()?;
    let reply = Some(reply).filter(|reply| reply.status() == 200)?;
    let answer: Value = serde_json::from_slice(&reply.bytes().ok()?).ok()?;
    let models = answer["models"].as_array()?.iter().map(|model| {
        let size = number(&model["size"]);
        json!({
            "name": field(model, "name", "unknown"),
            "size_mb": (size != 0.0).then(|| round_to(size / (1024.0 * 1024.0), 1)),
            "source": "ollama",
        })
    });
    let models: Vec<Value> = models.collect();
    (!models.is_empty()).then(|| json!({"loaded": models}))
}

// -- Recent requests -----------------------------------------------------------

fn event_text<'a>(event: &'a Value, name: &str) -> &'a str {
    match text(event, name) {
        "" => "?",
        text => text,
    }
}

fn pipeline(events: &[Value], ring: &Value) -> Value {
    let mut runs: IndexMap<&str, Value> = IndexMap::new();
    for event in events {
        let (id, stage) = (event_text(event, "request_id"), event_text(event, "stage"));
        let (ms, at) = (number(&event["ms"]), number(&event["ts"]));
        let run = runs.entry(id).or_insert_with(|| {
            json!({
                "request_id": id,
                "stages": {},
                "ts": at,
                "total_ms": 0.0,
                "delivered_chunks": null,
                "delivered_chars": null,
            })
        });
        if stage == "assemble" {
            run["delivered_chunks"] = event["delivered_chunks"].clone();
            run["delivered_chars"] = event["delivered_chars"].clone();
        }
        let sum = |before: &Value| round_to(number(before) + ms, 3).into();
        run["stages"][stage] = sum(&run["stages"][stage]);
        if !NESTED.contains(&stage) {
            run["total_ms"] = sum(&run["total_ms"]);
        }
        if at > number(&run["ts"]) {
            run["ts"] = at.into();
        }
    }
    let mut runs: Vec<Value> = runs.into_values().collect();
    runs.sort_by(|a, b| number(&b["ts"]).total_cmp(&number(&a["ts"])));
    runs.truncate(RUNS);
    json!({
        "runs": runs,
        "event_count": events.len(),
        "ring_max": number(ring) as i64,
    })
}

#[derive(Default)]
struct Packet<'a> {
    at: f64,
    ms: f64,
    has_begun: bool,
    /// The stage that ends it; one that found nothing has none.
    end: Option<&'a Value>,
}

/// What the last packets held and how long they took.
fn delivery(events: &[Value]) -> Option<Value> {
    let mut packets: IndexMap<&str, Packet> = IndexMap::new();
    for event in events {
        let packet = packets.entry(event_text(event, "request_id")).or_default();
        let stage = text(event, "stage");
        packet.at = packet.at.max(number(&event["ts"]));
        if PACKET.contains(&stage) {
            packet.ms += number(&event["ms"]);
        }
        packet.has_begun |= stage == "classify";
        if stage == "assemble" {
            packet.end = Some(event);
        }
    }
    // One whose beginning is no longer known would look too fast.
    let mut packets: Vec<Packet> = packets.into_values().filter(|p| p.has_begun).collect();
    packets.sort_by(|a, b| a.at.total_cmp(&b.at));
    // The newest may still be running.
    packets.pop_if(|last| last.end.is_none());
    let last = packets.last()?;

    let average =
        |values: &[f64]| round_to(py_sum(values.iter().copied()) / values.len() as f64, 1);
    let sizes = |name: &str| {
        let sizes = packets.iter().map(|packet| match packet.end {
            Some(end) => end[name].clone(),
            None => 0.into(),
        });
        let sizes: Vec<Value> = sizes.filter(Value::is_number).collect();
        let numbers: Vec<f64> = sizes.iter().map(number).collect();
        let last = sizes.last()?;
        Some(json!({"last": last, "avg": average(&numbers)}))
    };
    let mut times: Vec<f64> = packets.iter().map(|packet| packet.ms).collect();
    times.sort_by(f64::total_cmp);
    let slow = (95 * times.len()).div_ceil(100).max(1);
    Some(json!({
        "samples": packets.len(),
        "chunks": sizes("delivered_chunks"),
        "chars": sizes("delivered_chars"),
        "latency_ms": {
            "last": round_to(last.ms, 1),
            "avg": average(&times),
            "p95": round_to(times[slow - 1], 1),
        },
    }))
}

// -- Settings ------------------------------------------------------------------

/// The settings that change most how a question is answered.
pub fn switchboard(config: &Result<Config, String>) -> Value {
    let config = match config {
        Ok(config) => config,
        Err(e) => return json!({"error": e, "settings": []}),
    };
    let on = |is_on: bool| String::from(if is_on { "on" } else { "off" });
    let (budget, retrieval) = (&config.budget, &config.retrieval);
    let rows = [
        (
            "fusion_mode",
            "rrf".into(),
            "retrieval",
            "rrf \u{2014} how per-tier scores combine (the only mode)",
        ),
        (
            "rerank_enabled",
            on(retrieval.rerank_enabled),
            "retrieval",
            "Cross-encoder rerank on candidates",
        ),
        (
            "decoder_mode",
            budget.decoder_mode.clone(),
            "budget",
            "full | condensed | minimal | none \u{2014} decoder prompt size",
        ),
        (
            "expression_tokens",
            budget.expression_tokens.to_string(),
            "budget",
            "Retrieved-context token cap per turn",
        ),
        (
            "max_genes_per_turn",
            budget.max_genes_per_turn.to_string(),
            "budget",
            "Hard ceiling on documents returned per query",
        ),
        (
            "session_delivery_enabled",
            on(budget.session_delivery_enabled),
            "budget",
            "Elide already-delivered docs from session",
        ),
        (
            "classifier_enabled",
            on(config.classifier.enabled),
            "classifier",
            "Rule-based query classifier picks decoder mode",
        ),
    ];
    let summary = format!(
        "rrf \u{b7} rerank:{} \u{b7} decoder:{}",
        rows[1].1, rows[2].1
    );
    let is_off = |value: &str| ["off", "false", "disabled", "none", ""].contains(&value);
    let settings = rows.map(|(label, value, group, description)| {
        json!({
            "label": label,
            "active": !is_off(&value),
            "value": value,
            "group": group,
            "description": description,
        })
    });
    json!({"settings": settings, "summary": summary})
}
