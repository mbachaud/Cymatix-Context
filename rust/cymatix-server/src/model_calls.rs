//! What a call to a model server took and cost, for a collector
//! (`telemetry/genai_telemetry.py`).

use cymatix_core::metrics;
use cymatix_core::pytext::char_prefix;
use cymatix_core::signals::{is_true, py_int, py_str};
use serde_json::{Map, Value};

use crate::proxy::Listener;
use crate::Shared;

struct Price {
    model: &'static str,
    input: f64,
    output: f64,
    cached: f64,
}

const fn price(model: &'static str, input: f64, output: f64, cached: f64) -> Price {
    Price {
        model,
        input,
        output,
        cached,
    }
}

/// Dollars for a million tokens: `PRICE_TABLE`, which a test compares.
const PRICES: [Price; 12] = [
    price("claude-opus-4-7", 15.0, 75.0, 1.5),
    price("claude-sonnet-4-6", 3.0, 15.0, 0.3),
    price("claude-haiku-4-5", 0.8, 4.0, 0.08),
    price("gpt-5", 2.5, 10.0, 1.25),
    price("gpt-4o", 2.5, 10.0, 1.25),
    price("gpt-4o-mini", 0.15, 0.6, 0.075),
    price("gemini-2.5-pro", 1.25, 5.0, 0.3125),
    price("gemini-2.5-flash", 0.075, 0.3, 0.01875),
    price("qwen3:8b", 0.0, 0.0, 0.0),
    price("qwen3:4b", 0.0, 0.0, 0.0),
    price("gemma4:e4b", 0.0, 0.0, 0.0),
    price("gemma4:e2b", 0.0, 0.0, 0.0),
];

/// A name from a request or a reply, as a label: not longer than any real
/// one. How many there can be is limited where they are counted.
pub fn label(value: &Value) -> Option<String> {
    let text = is_true(value).then(|| py_str(value))?;
    Some(char_prefix(&text, 128).to_string())
}

/// Who is at this address, by its looks.
pub fn provider(url: &str) -> &'static str {
    let url = url.to_lowercase();
    let known = [
        ("ollama", "ollama"),
        (":11434", "ollama"),
        ("localhost", "ollama"),
        ("anthropic", "anthropic"),
        ("claude", "anthropic"),
        ("openai", "openai"),
        ("googleapis", "google"),
        ("gemini", "google"),
        ("litellm", "litellm"),
    ];
    let known = known.into_iter().find(|(part, _)| url.contains(part));
    match known {
        _ if url.is_empty() => "unknown",
        Some((_, provider)) => provider,
        None => "openai-compat",
    }
}

/// One call. Nothing is worked out when nobody collects.
pub struct Call {
    provider: &'static str,
    model: String,
}

impl Call {
    pub fn new(shared: &Shared, chat: &Map<String, Value>) -> Self {
        let model = chat.get("model").and_then(label);
        Self {
            provider: shared.upstream.provider(),
            model: model.unwrap_or_else(|| "unknown".into()),
        }
    }

    pub fn answered(&self, reply: &Value) {
        if metrics::is_on() {
            let finish = label(&reply["choices"][0]["finish_reason"]);
            self.report(&reply["usage"], label(&reply["model"]), finish);
        }
    }

    pub fn streamed(&self, heard: &Listener) {
        if !metrics::is_on() {
            return;
        }
        let usage = heard.usage.as_ref().unwrap_or(&Value::Null);
        self.report(usage, heard.model.clone(), heard.finish.clone());
        if let Some(took) = heard.first_after {
            let model = heard.model.as_deref().unwrap_or(&self.model);
            metrics::measure(
                "cymatix_genai_time_to_first_chunk_seconds",
                took.as_secs_f64(),
                &self.labels(model),
            );
        }
    }

    fn report(&self, usage: &Value, model: Option<String>, finish: Option<String>) {
        if let Some(finish) = &finish {
            let labels = [("finish_reason", finish.as_str())];
            metrics::count("cymatix_genai_finish_reasons_total", 1, &labels);
        }
        let common = self.labels(model.as_deref().unwrap_or(&self.model));
        let count = |value: &Value| py_int(value).unwrap_or(0);
        let input = count(&usage["prompt_tokens"]);
        let output = count(&usage["completion_tokens"]);
        let cached = count(&usage["prompt_tokens_details"]["cached_tokens"]);
        let thought = count(&usage["completion_tokens_details"]["reasoning_tokens"]);
        // The first two are always told, the others when there are any.
        for (kind, tokens, least) in [
            ("input", input, 0),
            ("output", output, 0),
            ("cached", cached, 1),
            ("reasoning", thought, 1),
        ] {
            if tokens >= least {
                let [a, b, c, d] = common;
                let labels = [a, b, c, d, ("gen_ai.token.type", kind)];
                metrics::measure("cymatix_genai_client_token_usage", tokens as f64, &labels);
            }
        }
        if let Some(price) = PRICES.iter().find(|price| price.model == self.model) {
            let millionths = input as f64 * price.input
                + output as f64 * price.output
                + cached as f64 * price.cached
                + thought as f64 * price.output;
            metrics::measure("cymatix_genai_cost_usd", millionths / 1e6, &common);
        }
    }

    fn labels<'a>(&'a self, answered_by: &'a str) -> [(&'static str, &'a str); 4] {
        [
            ("gen_ai.provider.name", self.provider),
            ("gen_ai.request.model", &self.model),
            ("gen_ai.response.model", answered_by),
            ("gen_ai.operation.name", "chat"),
        ]
    }
}
