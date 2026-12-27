//! `marks`: draws questions from the log of a running server, and tells it
//! which answers were right. The server decides who may, and does the work.

use std::process::ExitCode;
use std::time::Duration;

use clap::{Args, Subcommand};
use cymatix_core::pytext::split_ws;
use serde_json::{json, Map, Value};

use super::status::{server_to_ask, ServerToAsk, Target};
use super::trace_switch::token;
use super::{client, load_config, Env};
use crate::output::{print_json, refused};

/// Every question is searched for again, some of them twice.
const PATIENCE: Duration = Duration::from_secs(120);

#[derive(Subcommand)]
pub enum Action {
    /// How many answers are marked, and what that gave
    Status(Options),
    /// Show questions that wait for a mark, or draw new ones at random
    Draw {
        /// At most this many
        #[arg(short, long, default_value_t = 10, value_parser = clap::value_parser!(u8).range(1..=10))]
        number: u8,
        #[command(flatten)]
        options: Options,
    },
    /// The same with answers the store calls known by its own estimate. Too many
    /// wrong ones silence that
    Check {
        /// At most this many
        #[arg(short, long, default_value_t = 10, value_parser = clap::value_parser!(u8).range(1..=10))]
        number: u8,
        #[command(flatten)]
        options: Options,
    },
    /// These documents hold the answer
    Right {
        /// The number of the question
        id: i64,
        /// The ids of the documents, as `draw` shows them
        #[arg(required = true)]
        documents: Vec<String>,
        #[command(flatten)]
        options: Options,
    },
    /// None of the documents holds the answer
    Wrong(One),
    /// It cannot be told. Counts as wrong
    Unsure(One),
    /// Take a mark back
    Undo(One),
}

#[derive(Args)]
pub struct One {
    /// The number of the question
    id: i64,
    #[command(flatten)]
    options: Options,
}

#[derive(Args)]
pub struct Options {
    /// The running server [default: the one `cymatix status` shows]
    #[arg(long)]
    url: Option<String>,
    /// Answer as JSON
    #[arg(long)]
    json: bool,
}

pub fn run(action: &Action, env: Env<'_>) -> ExitCode {
    let mark = |one: &One, verdict: Value| Some(json!({"id": one.id, "verdict": verdict}));
    let (options, body) = match action {
        Action::Status(options) => (options, None),
        Action::Draw { number, options } => (options, Some(json!({ "draw": number }))),
        Action::Check { number, options } => {
            (options, Some(json!({"draw": number, "of": "known"})))
        }
        Action::Right {
            id,
            documents,
            options,
        } => {
            let body = json!({"id": id, "verdict": "right", "gene_ids": documents});
            (options, Some(body))
        }
        Action::Wrong(one) => (&one.options, mark(one, "wrong".into())),
        Action::Unsure(one) => (&one.options, mark(one, "unsure".into())),
        Action::Undo(one) => (&one.options, mark(one, Value::Null)),
    };
    let answer = match ask(options.url.as_deref(), body.as_ref(), env) {
        Ok(answer) => answer,
        Err(why) => return refused(&why, options.json),
    };
    if options.json {
        print_json(&Value::from(answer));
        return ExitCode::SUCCESS;
    }
    if matches!(action, Action::Draw { .. } | Action::Check { .. }) {
        print_questions(&answer);
    }
    print_status(&answer);
    ExitCode::SUCCESS
}

fn ask(
    url: Option<&str>,
    body: Option<&Value>,
    env: Env<'_>,
) -> Result<Map<String, Value>, String> {
    let ServerToAsk::At(url) = server_to_ask(url, env) else {
        return Err("the server is on another computer; name it with --url to ask it".into());
    };
    let target = Target::read(&url);
    let base = target
        .request
        .as_ref()
        .ok_or("this is no address of a server")?;
    let address = format!("{}/admin/know/marks", base.trim_end_matches('/'));
    let client = client(PATIENCE)?;
    let mut request = match body {
        Some(body) => client
            .post(address)
            .header("Content-Type", "application/json")
            .body(body.to_string()),
        None => client.get(address),
    };
    let config = load_config(None, env).ok();
    if let Some(token) = token(config.as_ref(), &target) {
        request = request.bearer_auth(token);
    }
    let reply = request.send().map_err(|_| "no server answers there")?;
    let (status, text) = (reply.status(), reply.text().unwrap_or_default());
    let answer: Value = serde_json::from_str(&text).unwrap_or_default();
    match answer {
        Value::Object(answer) if status.is_success() => Ok(answer),
        answer => {
            let why = answer["error"].as_str().or(answer["detail"].as_str());
            Err(match why {
                Some(why) => why.into(),
                None => format!("the server answers with {status}; is it an older version?"),
            })
        }
    }
}

/// Without what a terminal would take for a command.
fn plain(text: &str) -> String {
    let words = split_ws(text).join(" ");
    words.chars().filter(|c| !c.is_control()).collect()
}

fn print_questions(answer: &Map<String, Value>) {
    let questions = answer["questions"].as_array().into_iter().flatten();
    let mut is_any = false;
    for question in questions {
        is_any = true;
        let text = plain(question["question"].as_str().unwrap_or_default());
        println!("Question {}: {text}", question["id"]);
        for document in question["documents"].as_array().into_iter().flatten() {
            let of = |names: [&str; 2]| names.iter().find_map(|name| document[*name].as_str());
            println!(
                "\n  {}  {}\n    {}",
                of(["gene_id", "document_id"]).unwrap_or_default(),
                plain(of(["source_id", "source"]).unwrap_or_default()),
                plain(document["preview"].as_str().unwrap_or_default())
            );
        }
        println!();
    }
    match is_any {
        true => println!(
            "Mark each one: cymatix marks right <question> <document>..., or wrong or unsure \
             <question>.\nWhat you leave out keeps this draw from counting.\n"
        ),
        false => println!("There are no more questions to draw. Ask some first.\n"),
    }
}

fn print_status(answer: &Map<String, Value>) {
    let number = |name: &str| answer[name].as_i64().unwrap_or_default();
    let marked = number("drawn") - number("open");
    println!("Marked: {marked} of {} questions needed", number("needed"));
    println!("Open:   {}", number("open"));
    if number("picked") > 0 {
        println!("Picked: {}, which do not count", number("picked"));
    }
    for (name, path) in [("context", "/context"), ("packet", "/context/packet")] {
        let Some(made) = answer[name].as_object() else {
            continue;
        };
        let percent = |name: &str| 100.0 * made[name].as_f64().unwrap_or_default();
        println!(
            "{path}: {} marks count, {} right; says know for {:.0}% of the questions",
            made["counted"],
            made["right"],
            percent("share")
        );
    }
    if answer["required"] != true {
        println!("They change nothing until [know] require_marks = true.");
    }
}
