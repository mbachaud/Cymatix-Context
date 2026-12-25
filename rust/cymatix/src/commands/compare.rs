//! `compare`: asks two running servers the same questions and writes down
//! where their answers differ.

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use clap::Args;
use cymatix_core::lanes;
use cymatix_core::pytext::{fmt_fixed, py_sum, strip};
use cymatix_core::signals::{is_true, py_str};
use reqwest::blocking::{Client, RequestBuilder};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use super::{client, load_config, Env};
use crate::ingest::plain;
use crate::output::{Style, BAD_ARGUMENTS};

const PATIENCE: Duration = Duration::from_secs(60);

#[derive(Args)]
pub struct Options {
    /// Two lanes of the settings, such as stable,staging
    #[arg(long, value_name = "A,B")]
    lanes: String,
    /// The questions: .txt with one per line, .jsonl or .json
    #[arg(long, value_name = "FILE")]
    queries: PathBuf,
    /// At most about this many documents per answer
    #[arg(long, default_value_t = 8, allow_negative_numbers = true)]
    max_docs: i64,
    /// Where to write [default: compare-<a>-vs-<b>-<time>.json]
    #[arg(long, value_name = "FILE")]
    out: Option<PathBuf>,
    /// The admin token of the servers [default: CYMATIX_ADMIN_TOKEN]
    #[arg(long)]
    token: Option<String>,
}

/// What to say, and the exit code.
type Refusal = (String, u8);

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    match compare(options, env) {
        Ok(()) => ExitCode::SUCCESS,
        Err((problem, code)) => {
            eprintln!("{problem}");
            code.into()
        }
    }
}

fn compare(options: &Options, env: Env<'_>) -> Result<(), Refusal> {
    let bad = |problem: String| (problem, BAD_ARGUMENTS);
    let failed = |problem: String| (problem, 1);
    let names = options.lanes.split(',').map(strip);
    let names: Vec<&str> = names.filter(|name| !name.is_empty()).collect();
    let [one, two] = names[..] else {
        return Err(bad(TWO_LANES.into()));
    };
    if one == two {
        return Err(bad(TWO_LANES.into()));
    }
    let known = lanes::resolve(&load_config(None, env).map_err(failed)?);
    let is_known = |name: &&str| known.iter().any(|lane| lane.name == *name);
    let unknown: Vec<&str> = [one, two].into_iter().filter(|n| !is_known(n)).collect();
    if !unknown.is_empty() {
        let known: Vec<&str> = known.iter().map(|lane| lane.name.as_str()).collect();
        let (unknown, known) = (unknown.join(", "), known.join(", "));
        return Err(bad(format!("unknown lane(s): {unknown}; known: {known}")));
    }

    let shown = options.queries.display();
    let queries = read_queries(&options.queries);
    let queries = queries.map_err(|e| failed(format!("cannot read queries from {shown}: {e}")))?;
    if queries.is_empty() {
        return Err(bad(format!("no queries in {shown}")));
    }

    let token = options
        .token
        .clone()
        .or_else(|| env("CYMATIX_ADMIN_TOKEN"))
        .filter(|token| !token.is_empty());
    let http = client(PATIENCE).map_err(failed)?;
    // A name declared twice means its last entry.
    let port = |name: &str| known.iter().rfind(|lane| lane.name == name).map(|l| l.port);
    let servers = [one, two].map(|name| Lane {
        name,
        url: format!("http://127.0.0.1:{}", port(name).unwrap_or_default()),
        http: &http,
        token: token.as_deref(),
    });
    let mut about = Vec::new();
    for lane in &servers {
        let dump = lane.config_dump().map_err(|e| {
            let (name, url) = (lane.name, &lane.url);
            failed(format!(
                "lane {name} ({url}) did not answer /admin/config-dump: {e}"
            ))
        })?;
        about.push(json!({"name": lane.name, "url": lane.url, "config_dump": dump}));
    }

    let mut results = Vec::new();
    for query in &queries {
        let ask = |lane: &Lane<'_>| {
            let packet = lane.packet(query, options.max_docs);
            packet.map_err(|e| {
                let name = lane.name;
                failed(format!("lane {name} failed on query {query:?}: {e}"))
            })
        };
        let (a, b) = (ask(&servers[0])?, ask(&servers[1])?);
        results.push(difference(query, &a, &b));
    }

    let count = |name: &str| results.iter().filter(|r| r[name] == true).count();
    let agree = results
        .iter()
        .filter(|r| r["know_a"]["found"] == r["know_b"]["found"]);
    let agree = agree.count();
    let (total, same) = (results.len(), count("identical"));
    let (same_set, same_first) = (count("same_set"), count("top1_same"));
    let overlap = results.iter().filter_map(|r| r["jaccard"].as_f64());
    let overlap = py_sum(overlap) / total as f64;
    let now = SystemTime::now().duration_since(UNIX_EPOCH);
    let now = now.unwrap_or_default().as_secs_f64();
    let receipt = json!({
        "kind": "cymatix-compare",
        "created_at": now,
        "lanes": about,
        "queries_file": resolved(&options.queries),
        "queries_sha256": format!("{:x}", Sha256::digest(queries.join("\n"))),
        "max_docs": options.max_docs,
        "summary": {
            "n": total,
            "identical": same,
            "same_set": same_set,
            "top1_same": same_first,
            "know_agree": agree,
            "mean_jaccard": overlap,
        },
        "results": results,
    });
    let to = match options.out.as_deref() {
        Some(out) => plain(out),
        None => {
            let at = local_time().map_err(|e| failed(e.to_string()))?;
            format!("compare-{one}-vs-{two}-{at}.json").into()
        }
    };
    write(&to, &receipt).map_err(|e| failed(format!("cannot write {}: {e}", to.display())))?;
    let overlap = fmt_fixed(overlap, 3);
    println!(
        "{one} vs {two}: {total} queries, {same} identical, {same_set} same set, {same_first} \
         same top-1, mean jaccard {overlap}, know agreement {agree}/{total}"
    );
    println!("receipt: {}", to.display());
    Ok(())
}

const TWO_LANES: &str = "--lanes takes exactly two different lane names, e.g. stable,staging";

fn write(to: &Path, receipt: &Value) -> std::io::Result<()> {
    if let Some(folder) = to.parent().filter(|f| !f.as_os_str().is_empty()) {
        std::fs::create_dir_all(folder)?;
    }
    let style = Style {
        sorts: false,
        indents: true,
        is_tight: false,
    };
    std::fs::write(to, style.text(receipt))
}

/// The whole path, without the sign Windows puts before it.
fn resolved(path: &Path) -> String {
    let whole = path.canonicalize().unwrap_or_else(|_| path.to_path_buf());
    let whole = whole.to_string_lossy();
    whole.strip_prefix(r"\\?\").unwrap_or(&whole).to_string()
}

/// `20261224-231500`. SQLite knows the time zone of this computer.
fn local_time() -> rusqlite::Result<String> {
    let sql = "SELECT strftime('%Y%m%d-%H%M%S', 'now', 'localtime')";
    rusqlite::Connection::open_in_memory()?.query_row(sql, [], |row| row.get(0))
}

// -- Questions -----------------------------------------------------------------

/// `load_queries`
fn read_queries(path: &Path) -> Result<Vec<String>, String> {
    let text = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    let ending = path.extension().unwrap_or_default().to_ascii_lowercase();
    let lines = text.lines().filter(|line| !strip(line).is_empty());
    let parsed = |text: &str| serde_json::from_str::<Value>(text).map_err(|e| e.to_string());
    let items: Vec<Value> = match ending.to_str() {
        Some("json") => match parsed(&text)? {
            Value::Array(items) => items,
            _ => return Err("this is no list of questions".into()),
        },
        Some("jsonl") => lines.map(parsed).collect::<Result<_, _>>()?,
        _ => lines
            .filter(|line| !strip(line).starts_with('#'))
            .map(Value::from)
            .collect(),
    };
    let texts = items.iter().filter_map(|item| {
        let text = match item {
            Value::String(text) => text.clone(),
            Value::Object(item) => {
                let mut names = ["question", "query"].iter();
                py_str(names.find_map(|name| item.get(*name).filter(|v| is_true(v)))?)
            }
            _ => return None,
        };
        Some(strip(&text).to_string()).filter(|text| !text.is_empty())
    });
    Ok(texts.collect())
}

// -- Answers -------------------------------------------------------------------

struct Lane<'a> {
    name: &'a str,
    url: String,
    http: &'a Client,
    token: Option<&'a str>,
}

impl Lane<'_> {
    fn config_dump(&self) -> Result<Value, String> {
        self.send(self.http.get(format!("{}/admin/config-dump", self.url)))
    }

    fn packet(&self, query: &str, max_docs: i64) -> Result<Value, String> {
        let body = json!({"query": query, "max_genes": max_docs, "ignore_delivered": true});
        let request = self.http.post(format!("{}/context/packet", self.url));
        let request = request.header("Content-Type", "application/json");
        self.send(request.body(body.to_string()))
    }

    fn send(&self, mut request: RequestBuilder) -> Result<Value, String> {
        if let Some(token) = self.token {
            request = request.bearer_auth(token);
        }
        let reply = request.send().and_then(|reply| reply.error_for_status());
        let body = reply.and_then(|reply| reply.bytes());
        let body = body.map_err(|e| e.without_url().to_string())?;
        serde_json::from_slice(&body).map_err(|e| e.to_string())
    }
}

/// The documents of an answer, each once.
fn delivered(packet: &Value) -> Vec<&str> {
    let mut ids = Vec::new();
    for part in ["verified", "stale_risk"] {
        for item in packet[part].as_array().into_iter().flatten() {
            let id = item["gene_id"].as_str().unwrap_or_default();
            if !id.is_empty() && !ids.contains(&id) {
                ids.push(id);
            }
        }
    }
    ids
}

fn verdict(packet: &Value) -> Value {
    match packet["know"].is_object() {
        true => json!({"found": true, "confidence": packet["know"]["confidence"]}),
        false => json!({"found": false, "reason": packet["miss"]["reason"]}),
    }
}

fn difference(query: &str, a: &Value, b: &Value) -> Value {
    let (know_a, know_b) = (verdict(a), verdict(b));
    let (a, b) = (delivered(a), delivered(b));
    let (all_a, all_b): (HashSet<_>, HashSet<_>) = (a.iter().collect(), b.iter().collect());
    let shared = all_a.intersection(&all_b).count() as f64;
    let either = all_a.union(&all_b).count();
    let only = |these: &[&str], those: &[&str]| {
        let these = these.iter().filter(|id| !those.contains(id));
        these.map(|id| id.to_string()).collect::<Vec<_>>()
    };
    json!({
        "query": query,
        "a": a,
        "b": b,
        "identical": a == b,
        "same_set": all_a == all_b,
        "top1_same": a.first() == b.first(),
        "jaccard": if either == 0 { 1.0 } else { shared / either as f64 },
        "only_a": only(&a, &b),
        "only_b": only(&b, &a),
        "know_a": know_a,
        "know_b": know_b,
    })
}
