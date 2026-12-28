//! `POST /v1/chat/completions`: passes a chat on to the model server with
//! context from the store in it, and saves the question and its answer
//! (`chat_proxy` and its helpers in `server/helpers.py`).

use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::body::Body as Reply;
use axum::extract::State;
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::chat::{is_easily_lost, question, quiet, with_context};
use cymatix_core::config::Config;
use cymatix_core::pytext::{char_len, char_prefix};
use cymatix_core::signals::is_true;
use futures_util::stream;
use serde_json::{Map, Value};

use crate::caller::{Caller, Note};
use crate::model_calls::{self, label, Call};
use crate::routes::{detail, error, fields_of, noted, seated, Body};
use crate::Shared;

const CONNECT_WITHIN: Duration = Duration::from_secs(10);

/// The connection to the model server.
pub struct Upstream {
    client: reqwest::Client,
    url: String,
    provider: &'static str,
}

impl Upstream {
    pub fn new(config: &Config) -> Result<Self, reqwest::Error> {
        let patience = config.server.upstream_timeout;
        let patience = Duration::try_from_secs_f64(patience).unwrap_or(Duration::MAX);
        let plain = || {
            reqwest::Client::builder()
                .connect_timeout(CONNECT_WITHIN)
                .read_timeout(patience)
                .redirect(reqwest::redirect::Policy::none())
        };
        // A system without certificates cannot check an `https` upstream, and
        // the call to it says so. All else works.
        let client = plain().build();
        let client = client.or_else(|_| plain().tls_certs_only([]).build())?;
        let url = format!("{}/v1/chat/completions", config.server.upstream);
        let provider = model_calls::provider(&config.server.upstream);
        Ok(Self {
            client,
            url,
            provider,
        })
    }

    /// Who answers there, as far as the address tells.
    pub fn provider(&self) -> &'static str {
        self.provider
    }

    /// The reply once it begins, or what to tell the client instead.
    async fn send(&self, chat: &Map<String, Value>) -> Result<reqwest::Response, Response> {
        let body = serde_json::to_vec(chat).map_err(|e| {
            log::error!("a chat could not be written: {e}");
            error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
        })?;
        let request = self.client.post(&self.url);
        let request = request.header(header::CONTENT_TYPE, "application/json");
        let reply = request.body(body).send().await.map_err(unreachable)?;
        let status = reply.status();
        if !status.is_client_error() && !status.is_server_error() {
            return Ok(reply);
        }
        let text = reply.bytes().await.map_err(unreachable)?;
        let text = String::from_utf8_lossy(&text);
        let status = StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
        Err(detail(status, char_prefix(&text, 2000)))
    }

    /// The whole reply.
    async fn ask(&self, chat: &Map<String, Value>) -> Result<Value, Response> {
        let reply = self.send(chat).await?;
        let text = reply.bytes().await.map_err(unreachable)?;
        serde_json::from_slice(&text).map_err(|e| {
            log::warn!("the model server sent no JSON: {e}");
            let problem = "Upstream chat backend returned a non-JSON response.";
            detail(StatusCode::BAD_GATEWAY, problem)
        })
    }
}

fn unreachable(e: reqwest::Error) -> Response {
    // The address may hold a password.
    let e = e.without_url();
    log::warn!("the model server failed: {e}");
    let problem = format!("Upstream chat backend unreachable: {e}");
    detail(StatusCode::BAD_GATEWAY, &problem)
}

/// What is left to do after the answer: save it and count its tokens.
struct Exchange {
    shared: Arc<Shared>,
    who: Caller,
    question: String,
    party: Option<String>,
}

impl Exchange {
    fn finish(self, answer: String, usage: Option<&Value>) {
        let tokens = &self.shared.tokens;
        if !usage.is_some_and(|usage| tokens.add_usage(usage)) {
            tokens.add(estimate(&self.question), estimate(&answer), true);
        }
        if self.shared.learns && !answer.is_empty() {
            let engine = self.who.engine(&self.shared);
            engine.learn(self.question, answer, self.party);
        }
    }
}

/// About four characters each.
fn estimate(text: &str) -> i64 {
    match char_len(text) {
        0 => 0,
        length => (length as i64 / 4).max(1),
    }
}

pub async fn chat(State(shared): State<Arc<Shared>>, who: Caller, body: Body) -> Response {
    match answered(shared, who, body).await {
        Ok(reply) | Err(reply) => reply,
    }
}

#[allow(clippy::result_large_err)]
async fn answered(shared: Arc<Shared>, who: Caller, body: Body) -> Result<Response, Response> {
    let bad = |problem: &str| error(StatusCode::BAD_REQUEST, problem);
    let mut chat = fields_of(body)?;
    // Ours, not the model server's.
    let party = chat.shift_remove("party_id");
    let messages = match chat.get_mut("messages") {
        Some(Value::Array(messages)) if !messages.is_empty() => std::mem::take(messages),
        Some(other) if is_true(other) => return Err(bad("messages must be a list")),
        _ => return Err(bad("No messages provided")),
    };
    let Some(question) = question(&messages).map_err(|e| bad(e.0))? else {
        // Nobody asks anything, so there is nothing to look for.
        chat.insert("messages".into(), messages.into());
        let reply = shared.upstream.ask(&chat).await?;
        shared.tokens.add_usage(&reply["usage"]);
        Call::new(&shared, &chat).answered(&reply);
        return Ok(Json(reply).into_response());
    };

    let model = chat.get("model").and_then(Value::as_str);
    let model = model.unwrap_or_default().to_string();
    let found = {
        let (shared, who, question) = (shared.clone(), who.clone(), question.clone());
        let class = chat.get("caller_model_class").cloned();
        let model = model.clone();
        let seat = shared.seats.questions.clone();
        let look = move || {
            let engine = who.engine(&shared);
            engine.context_window(&question, &model, class.as_ref(), party.as_ref())
        };
        seated(&seat, look).await
    };
    let failed = |cause: &dyn std::fmt::Display| {
        log::error!("finding context for a chat failed: {cause}");
        error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
    };
    let found = found.map_err(|e| failed(&e))?.map_err(|e| failed(&e))?;

    let messages = with_context(messages, &found.prompt, &found.text, found.is_new_store);
    let mut messages = messages.map_err(|e| bad(e.0))?;
    if found.has_slate || is_easily_lost(&model) {
        chat.insert("temperature".into(), 0.into());
        quiet(&mut messages);
    }
    chat.insert("messages".into(), messages.into());

    let exchange = Exchange {
        shared: shared.clone(),
        who,
        question,
        party: found.party,
    };
    let note = Some(Note {
        resource_ids: found.gene_ids,
        ..Note::default()
    });
    let call = Call::new(&shared, &chat);
    if chat.get("stream").is_some_and(is_true) {
        let reply = shared.upstream.send(&chat).await?;
        return Ok(noted(passed_on(reply, exchange, call), note));
    }
    let reply = shared.upstream.ask(&chat).await?;
    call.answered(&reply);
    let answer = reply["choices"][0]["message"]["content"].as_str();
    exchange.finish(answer.unwrap_or_default().to_string(), reply.get("usage"));
    Ok(noted(Json(reply).into_response(), note))
}

// -- Streams -----------------------------------------------------------------

/// Sends the reply on as it comes in, and listens along. When the client
/// leaves, all of this is dropped, which ends the reply of the model server
/// too, and nothing is saved.
fn passed_on(reply: reqwest::Response, exchange: Exchange, call: Call) -> Response {
    let listener = Listener {
        since: Some(Instant::now()),
        ..Listener::default()
    };
    let start = Some((reply, listener, (exchange, call)));
    let pieces = stream::try_unfold(start, |state| async {
        let Some((mut reply, mut listener, (exchange, call))) = state else {
            return Ok(None);
        };
        loop {
            match reply.chunk().await {
                Ok(Some(piece)) => {
                    let lines = listener.hear(&piece);
                    if !lines.is_empty() {
                        return Ok(Some((lines, Some((reply, listener, (exchange, call))))));
                    }
                }
                Ok(None) => {
                    let rest = listener.hear_end();
                    call.streamed(&listener);
                    exchange.finish(listener.answer, listener.usage.as_ref());
                    // An empty piece would end the reply early.
                    return Ok(Some((rest, None)).filter(|(rest, _)| !rest.is_empty()));
                }
                Err(e) => {
                    let e = e.without_url();
                    log::warn!("the model server broke off its reply: {e}");
                    // An error ends the connection at once. Until something is
                    // awaited, what came before it may not have been sent.
                    tokio::task::yield_now().await;
                    return Err(e);
                }
            }
        }
    });
    let kind = [(header::CONTENT_TYPE, "text/event-stream; charset=utf-8")];
    (kind, Reply::from_stream(pieces)).into_response()
}

/// Splits a stream of events into lines and collects the answer in them.
#[derive(Default)]
pub struct Listener {
    /// The start of a line whose end has not come yet.
    rest: Vec<u8>,
    answer: String,
    pub usage: Option<Value>,
    since: Option<Instant>,
    /// Until the first words came.
    pub first_after: Option<Duration>,
    /// Which model answers.
    pub model: Option<String>,
    /// Why it stopped.
    pub finish: Option<String>,
}

impl Listener {
    /// The lines that are now complete, each with one plain line end.
    fn hear(&mut self, piece: &[u8]) -> Vec<u8> {
        self.rest.extend_from_slice(piece);
        let text = std::mem::take(&mut self.rest);
        let mut lines = Vec::with_capacity(text.len());
        let mut start = 0;
        while let Some(length) = text[start..].iter().position(|b| b"\r\n".contains(b)) {
            let end = start + length;
            let next = match (text[end], text.get(end + 1)) {
                // The other half of this line end may still come.
                (b'\r', None) => break,
                (b'\r', Some(b'\n')) => end + 2,
                _ => end + 1,
            };
            self.line(&text[start..end]);
            lines.extend_from_slice(&text[start..end]);
            lines.push(b'\n');
            start = next;
        }
        self.rest = text[start..].to_vec();
        lines
    }

    /// What was left without a line end.
    fn hear_end(&mut self) -> Vec<u8> {
        match self.rest.is_empty() {
            true => Vec::new(),
            false => self.hear(b"\n"),
        }
    }

    fn line(&mut self, line: &[u8]) {
        let Some(data) = line.strip_prefix(b"data: ") else {
            return;
        };
        // Also skips the `[DONE]` at the end.
        let Ok(mut event) = serde_json::from_slice::<Value>(data) else {
            return;
        };
        if let Some(text) = event["choices"][0]["delta"]["content"].as_str() {
            self.answer.push_str(text);
            if self.first_after.is_none() && !text.is_empty() {
                self.first_after = self.since.map(|since| since.elapsed());
            }
        }
        if let Some(finish) = label(&event["choices"][0]["finish_reason"]) {
            self.finish = Some(finish);
        }
        if self.model.is_none() {
            self.model = label(&event["model"]);
        }
        if event["usage"].is_object() {
            self.usage = Some(event["usage"].take());
        }
    }
}
