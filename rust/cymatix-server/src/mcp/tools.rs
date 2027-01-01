//! The tools: what a model sees of them, how their arguments are read, and
//! which request to Cymatix each one makes.

use std::sync::{Arc, LazyLock};

use cymatix_core::pytext::{parse_float, parse_int, repr_f64};
use cymatix_core::signals::is_true;
use rmcp::model::{Tool, ToolAnnotations};
use serde::Deserialize;
use serde_json::{json, Map, Value};

use super::client::Request;
use super::identity::{Identity, Settings};

type Object = Map<String, Value>;

/// Which tools are offered.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Profile {
    /// What an agent needs in every session.
    Lean,
    Full,
    /// Only reading, for callers on other machines.
    RemoteRead,
}

/// As Python's server describes a tool.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Described {
    name: String,
    description: String,
    input_schema: Arc<Object>,
    output_schema: Arc<Object>,
    annotations: ToolAnnotations,
    profiles: Vec<String>,
}

static ALL: LazyLock<Vec<Described>> = LazyLock::new(|| {
    let mut tools: Vec<Described> =
        serde_json::from_str(include_str!("tools.json")).expect("valid tools.json");
    for tool in &mut tools {
        if TAKE_REPHRASINGS.contains(&tool.name.as_str()) {
            add_rephrasings(tool);
        }
    }
    tools
});

/// The tools that take other wordings of the question, which Python's do not.
const TAKE_REPHRASINGS: [&str; 2] = ["cymatix_context", "cymatix_context_packet"];

/// Every agent reads this in every session, so it is short.
const ABOUT_REPHRASINGS: &str = "\
rephrasings: other wordings of `query`, searched too. Best: 3, in the words the
    documents would use: a formal restatement, keywords and names, a likely sentence.
";

fn add_rephrasings(tool: &mut Described) {
    tool.description.push_str(ABOUT_REPHRASINGS);
    let schema = Arc::make_mut(&mut tool.input_schema);
    if let Some(Value::Object(properties)) = schema.get_mut("properties") {
        let texts = json!({"type": "array", "items": {"type": "string"}});
        let field = json!({"anyOf": [texts, {"type": "null"}], "default": null});
        properties.insert("rephrasings".into(), field);
    }
}

pub fn tools(profile: Profile) -> Vec<Tool> {
    let is_offered = |tool: &&Described| match profile {
        Profile::Full => true,
        Profile::Lean => tool.profiles.iter().any(|p| p == "lean"),
        // The hint is asked for as well, so that a slip in the list cannot
        // hand out a tool that writes.
        Profile::RemoteRead => {
            tool.profiles.iter().any(|p| p == "remote-read")
                && tool.annotations.read_only_hint == Some(true)
        }
    };
    let describe = |tool: &Described| {
        let name = tool.name.clone();
        Tool::new(name, tool.description.clone(), tool.input_schema.clone())
            .with_raw_output_schema(tool.output_schema.clone())
            .with_annotations(tool.annotations.clone())
    };
    ALL.iter().filter(is_offered).map(describe).collect()
}

// -- Arguments ---------------------------------------------------------------

/// Arguments of the types their schema names, with the defaults filled in.
pub struct Args(Object);

impl Args {
    /// Reads loosely what a model may write loosely, such as `"4"` for 4. The
    /// error says what is wrong with each argument.
    pub fn read(tool: &str, schema: &Object, given: &Object) -> Result<Self, String> {
        let required = schema.get("required").and_then(Value::as_array);
        let is_required = |name: &str| required.is_some_and(|r| r.iter().any(|n| n == name));
        let mut args = Object::new();
        let mut problems = Vec::new();
        let properties = schema.get("properties").and_then(Value::as_object);
        for (name, property) in properties.into_iter().flatten() {
            let read = match given.get(name) {
                Some(value) => convert(value, property),
                None if is_required(name) => Err("Field required"),
                None => Ok(property.get("default").cloned().unwrap_or_default()),
            };
            match read {
                Ok(value) => {
                    args.insert(name.clone(), value);
                }
                Err(problem) => problems.push(format!("\n{name}\n  {problem}")),
            }
        }
        if problems.is_empty() {
            return Ok(Self(args));
        }
        let plural = if problems.len() == 1 { "" } else { "s" };
        Err(format!(
            "{} validation error{plural} for {tool}Arguments{}",
            problems.len(),
            problems.concat()
        ))
    }

    fn value(&self, name: &str) -> Option<&Value> {
        self.0.get(name).filter(|value| !value.is_null())
    }

    fn text(&self, name: &str) -> Option<&str> {
        self.value(name)?.as_str()
    }

    /// A text that says something.
    fn words(&self, name: &str) -> Option<&str> {
        self.text(name).filter(|text| !text.is_empty())
    }

    fn whole(&self, name: &str) -> i64 {
        self.value(name).and_then(Value::as_i64).unwrap_or(0)
    }
}

fn convert(value: &Value, property: &Value) -> Result<Value, &'static str> {
    let types: Vec<&str> = match property.get("anyOf").and_then(Value::as_array) {
        Some(any) => any.iter().filter_map(|t| t["type"].as_str()).collect(),
        None => property["type"].as_str().into_iter().collect(),
    };
    let wanted = types.iter().find(|t| **t != "null").copied();
    if value.is_null() && types.contains(&"null") {
        return Ok(Value::Null);
    }
    // Some clients send lists and objects as a text that holds them.
    let parsed = value.as_str().filter(|_| wanted != Some("string"));
    let parsed = parsed.and_then(|text| serde_json::from_str::<Value>(text).ok());
    let parsed = parsed.filter(|v| v.is_array() || v.is_object());
    let value = parsed.as_ref().unwrap_or(value);
    match wanted {
        Some("string") => match value {
            Value::String(_) => Ok(value.clone()),
            _ => Err("Input should be a valid string"),
        },
        Some("integer") => integer(value),
        Some("number") => match value {
            Value::Number(n) => n.as_f64(),
            Value::Bool(b) => Some(f64::from(u8::from(*b))),
            Value::String(s) => parse_float(s),
            _ => return Err("Input should be a valid number"),
        }
        .map(Value::from)
        .ok_or("Input should be a valid number, unable to parse string as a number"),
        Some("boolean") => boolean(value)
            .map(Value::from)
            .ok_or("Input should be a valid boolean, unable to interpret input"),
        Some("array") => match value {
            Value::Array(items) if items.iter().all(Value::is_string) => Ok(value.clone()),
            Value::Array(_) => Err("Input should be a valid string"),
            _ => Err("Input should be a valid list"),
        },
        Some("object") => match value {
            Value::Object(_) => Ok(value.clone()),
            _ => Err("Input should be a valid dictionary"),
        },
        _ => Ok(value.clone()),
    }
}

fn integer(value: &Value) -> Result<Value, &'static str> {
    let from_float = |x: f64| match x.fract() == 0.0 && x.abs() < 9e15 {
        true => Ok(Value::from(x as i64)),
        false => Err("Input should be a valid integer, got a number with a fractional part"),
    };
    match value {
        Value::Number(n) => match n.as_i64() {
            Some(whole) => Ok(whole.into()),
            None => from_float(n.as_f64().unwrap_or(f64::NAN)),
        },
        Value::Bool(b) => Ok(i64::from(*b).into()),
        Value::String(s) => match (parse_int(s), parse_float(s)) {
            (Some(whole), _) => Ok(whole.into()),
            (None, Some(x)) if x.fract() == 0.0 => from_float(x),
            _ => Err("Input should be a valid integer, unable to parse string as an integer"),
        },
        _ => Err("Input should be a valid integer"),
    }
}

fn boolean(value: &Value) -> Option<bool> {
    match value {
        Value::Bool(b) => Some(*b),
        Value::Number(n) => match n.as_f64()? {
            0.0 => Some(false),
            1.0 => Some(true),
            _ => None,
        },
        Value::String(s) => match s.to_ascii_lowercase().as_str() {
            "1" | "true" | "t" | "yes" | "y" | "on" => Some(true),
            "0" | "false" | "f" | "no" | "n" | "off" => Some(false),
            _ => None,
        },
        _ => None,
    }
}

// -- Requests ----------------------------------------------------------------

/// What a tool does with its arguments.
pub enum Step {
    Ask(Request),
    /// Tells the server which model this is, under the name this program
    /// registered with.
    Announce(Object),
}

pub fn step(tool: &str, args: &Args, who: &Identity, settings: &Settings) -> Step {
    let party = || who.named_party(settings);
    let with_party = |mut body: Object| {
        if let Some(party) = party() {
            body.insert("party_id".into(), party.into());
        }
        body
    };
    Step::Ask(match tool {
        "cymatix_context" | "cymatix_document_query" => {
            let class = args.text("caller_model_class");
            let mut body = object(json!({
                "query": args.text("query"),
                "caller_model_class": class.unwrap_or(&settings.caller_class),
            }));
            if who.is_remote {
                // Callers would hide documents from each other, or reach into
                // a session that is not theirs.
                body.insert("ignore_delivered".into(), true.into());
            } else {
                let session = args.words("session_id").unwrap_or(&settings.handle);
                body.insert("session_id".into(), session.into());
            }
            copy(args, &mut body, &["decoder_mode", "retrieval_profile"]);
            copy_rephrasings(args, &mut body);
            if let Some(model) = args.text("model") {
                body.insert("model".into(), model.into());
            }
            if let Some(agent) = who.agent(settings) {
                body.insert("agent".into(), agent.into());
            }
            Request::post("/context", with_party(body))
        }
        "cymatix_context_packet" | "cymatix_refresh_targets" => {
            let mut body = object(json!({
                "query": args.text("query"),
                "task_type": args.text("task_type"),
                "max_genes": args.whole("max_genes"),
            }));
            copy(args, &mut body, &["retrieval_profile"]);
            copy_rephrasings(args, &mut body);
            let path = match tool {
                "cymatix_context_packet" => "/context/packet",
                _ => "/context/refresh-plan",
            };
            Request::post(path, with_party(body))
        }
        "cymatix_fingerprint" | "cymatix_document_fingerprint" => {
            let mut body = object(json!({ "query": args.text("query") }));
            if let Some(max) = args.value("max_results") {
                body.insert("max_results".into(), max.clone());
            }
            copy(args, &mut body, &["profile"]);
            Request::post("/fingerprint", with_party(body))
        }
        "cymatix_stats" => Request::get("/stats"),
        "cymatix_health" => Request::get("/health"),
        "cymatix_metrics_tokens" => Request::get("/metrics/tokens"),
        "cymatix_resonance" => Request::get(address(
            "/debug/resonance",
            &[
                ("query", args.text("query").map(String::from)),
                ("k", Some(args.whole("k").to_string())),
                ("downsample", Some(args.whole("downsample").to_string())),
            ],
        )),
        "cymatix_splice_preview" | "cymatix_document_preview" => {
            let limit = match tool {
                "cymatix_splice_preview" => "max_genes",
                _ => "max_docs",
            };
            let query = &[
                ("query", args.text("query").map(String::from)),
                ("max_genes", Some(args.whole(limit).to_string())),
                ("party_id", party()),
            ];
            Request::get(address_of("/debug/preview", query, true))
        }
        "cymatix_gene_get" | "cymatix_document_get" => {
            let id = args.text("gene_id").or(args.text("document_id"));
            let path = format!("/genes/{}", quoted(id.unwrap_or_default(), true));
            Request::get(address_of(&path, &[("party_id", party())], true))
        }
        "cymatix_hitl_emit" => Request::post("/hitl/emit", pause(args, who, settings)),
        "cymatix_hitl_recent" => {
            let named = args.text("party_id").map(String::from);
            let party = named.unwrap_or_else(|| who.party_or_host(settings));
            Request::get(address(
                "/hitl/recent",
                &[
                    ("party_id", Some(party)),
                    ("pause_type", args.words("pause_type").map(String::from)),
                    ("since", since(args)),
                    ("limit", Some(args.whole("limit").to_string())),
                ],
            ))
        }
        "cymatix_sessions_list" => {
            let given = |name: &str| args.words(name).map(String::from);
            Request::get(address(
                "/sessions",
                &[
                    ("party_id", given("party_id")),
                    ("status", given("status")),
                    ("workspace", given("workspace")),
                ],
            ))
        }
        "cymatix_session_recent" => {
            let handle = quoted(args.text("handle").unwrap_or_default(), true);
            Request::get(address(
                &format!("/sessions/{handle}/recent"),
                &[
                    ("limit", Some(args.whole("limit").to_string())),
                    ("party_id", args.words("party_id").map(String::from)),
                    ("since", since(args)),
                ],
            ))
        }
        "cymatix_announce" => {
            let mut body = object(json!({ "model_id": args.text("model_id") }));
            if let Some(ide) = args.text("ide_override") {
                body.insert("ide_override".into(), ide.into());
            }
            return Step::Announce(body);
        }
        "cymatix_swap_db" => {
            let read_only = args.value("read_only") == Some(&Value::Bool(true));
            let body = json!({"path": args.text("path"), "read_only": read_only});
            Request::post("/admin/swap-db", object(body))
        }
        // `cymatix_ingest`
        _ => {
            let mut body = object(json!({
                "content": args.text("content"),
                "content_type": args.text("content_type"),
            }));
            if let Some(metadata) = args.value("metadata").filter(|value| is_true(value)) {
                body.insert("metadata".into(), metadata.clone());
            }
            if let Some(supersede) = args.value("supersede").filter(|v| v.is_boolean()) {
                body.insert("supersede".into(), supersede.clone());
            }
            for (name, value) in who.for_ingest(settings) {
                body.insert(name.into(), value.into());
            }
            Request::post("/ingest", body)
        }
    })
}

fn object(value: Value) -> Object {
    match value {
        Value::Object(fields) => fields,
        _ => unreachable!("a request body is an object"),
    }
}

fn copy(args: &Args, body: &mut Object, names: &[&str]) {
    for name in names {
        if let Some(text) = args.words(name) {
            body.insert(name.to_string(), text.into());
        }
    }
}

fn copy_rephrasings(args: &Args, body: &mut Object) {
    let texts = args.value("rephrasings");
    if let Some(texts) = texts.filter(|t| t.as_array().is_some_and(|t| !t.is_empty())) {
        body.insert("rephrasings".into(), texts.clone());
    }
}

fn since(args: &Args) -> Option<String> {
    Some(repr_f64(args.value("since_ts")?.as_f64()?))
}

fn pause(args: &Args, who: &Identity, settings: &Settings) -> Object {
    let mut body = object(json!({ "pause_type": args.text("pause_type") }));
    copy(args, &mut body, &["task_context"]);
    if args.value("resolved_without_operator") == Some(&Value::Bool(true)) {
        body.insert("resolved_without_operator".into(), true.into());
    }
    let mut signals = Object::new();
    if let Some(tone) = args.value("tone_uncertainty") {
        signals.insert("tone_uncertainty".into(), tone.clone());
    }
    let words = args.value("risk_keywords");
    if let Some(words) = words.filter(|w| w.as_array().is_some_and(|w| !w.is_empty())) {
        signals.insert("risk_keywords".into(), words.clone());
    }
    copy(args, &mut signals, &["recoverability"]);
    if !signals.is_empty() {
        body.insert("chat_signals".into(), signals.into());
    }
    copy(args, &mut body, &["participant_id", "party_id"]);
    // Nobody named: the event still has to belong somewhere.
    if !body.contains_key("participant_id") && !body.contains_key("party_id") {
        body.insert("party_id".into(), who.party_or_host(settings).into());
    }
    body
}

// -- Addresses ---------------------------------------------------------------

fn address(path: &str, query: &[(&str, Option<String>)]) -> String {
    address_of(path, query, false)
}

/// `path` with the values that are there after a `?`.
fn address_of(path: &str, query: &[(&str, Option<String>)], slashes_too: bool) -> String {
    let given = query.iter().filter_map(|(name, value)| {
        let value = quoted(value.as_deref()?, slashes_too);
        Some(format!("{name}={value}"))
    });
    let query = given.collect::<Vec<_>>().join("&");
    match query.is_empty() {
        true => path.to_string(),
        false => format!("{path}?{query}"),
    }
}

/// `urllib.parse.quote`
fn quoted(text: &str, slashes_too: bool) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        let is_plain =
            byte.is_ascii_alphanumeric() || b"_.-~".contains(&byte) || byte == b'/' && !slashes_too;
        match is_plain {
            true => out.push(byte as char),
            false => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

// -- Results -----------------------------------------------------------------

/// The reply as the tool shows it.
pub fn shown(tool: &str, reply: Value) -> Value {
    match tool {
        "cymatix_context" | "cymatix_document_query" => unwrapped(reply),
        "cymatix_health" => health(reply),
        _ => reply,
    }
}

/// `/context` answers with a list of one.
fn unwrapped(reply: Value) -> Value {
    match reply {
        Value::Array(mut items) if items.len() == 1 && items[0].is_object() => items.remove(0),
        Value::Array(items) => {
            json!({"items": items, "_note": "unexpected list shape from /context"})
        }
        other => other,
    }
}

/// `_normalize_health_payload`: whether Cymatix can be used, and what to do.
fn health(server: Value) -> Value {
    let text = |name: &str| server[name].as_str().filter(|t| !t.is_empty());
    let error = text("_error");
    let (availability, next, message) = if error == Some("cymatix unreachable") {
        (
            "unavailable",
            "Run `cymatix-launcher` to start the canonical supervisor. If you intentionally run \
             Cymatix elsewhere, update CYMATIX_MCP_URL.",
            text("_detail").unwrap_or("Cymatix is unreachable."),
        )
    } else if let Some(error) = error {
        (
            "degraded",
            "Inspect the server error details, then restart Cymatix with `cymatix-launcher` if \
             the issue persists.",
            text("_detail").unwrap_or(error),
        )
    } else {
        match text("status") {
            Some("ok") => {
                let count = server.get("documents").unwrap_or(&server["genes"]);
                let next = match count.as_i64().unwrap_or(0) {
                    0 => {
                        "Cymatix is up but the genome is empty. Ingest project content or point \
                         Cymatix at the intended database before relying on retrieval."
                    }
                    _ => "Use `cymatix_context` for repo questions.",
                };
                ("available", next, "Cymatix answered /health successfully.")
            }
            Some(status @ ("degraded" | "unavailable")) => (
                status,
                text("message").unwrap_or(
                    "Inspect the Cymatix health payload, then restart with `cymatix-launcher` if \
                     needed.",
                ),
                text("message").unwrap_or("Cymatix reported a degraded health state."),
            ),
            _ => (
                "degraded",
                "Cymatix responded, but the health payload was unexpected. Check `/health`, then \
                 restart with `cymatix-launcher` if needed.",
                "Unexpected /health payload.",
            ),
        }
    };
    json!({
        "server": server,
        "availability": availability,
        "next_action": next,
        "message": message,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_reading_is_offered_to_other_machines() {
        let names: Vec<_> = tools(Profile::RemoteRead)
            .into_iter()
            .map(|tool| tool.name.into_owned())
            .collect();
        assert_eq!(
            names,
            [
                "cymatix_context",
                "cymatix_context_packet",
                "cymatix_health",
                "cymatix_document_get",
                "cymatix_document_query",
                "cymatix_document_preview",
                "cymatix_document_fingerprint",
            ]
        );
    }

    #[test]
    fn text_is_quoted_like_python_does_it() {
        assert_eq!(quoted("a b/ü~&=+", false), "a%20b/%C3%BC~%26%3D%2B");
        assert_eq!(quoted("../x", true), "..%2Fx");
    }
}
