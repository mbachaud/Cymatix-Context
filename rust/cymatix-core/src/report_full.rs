//! What a bug report says when its owner asked for all of it: the question,
//! the documents, what each search thought of them, and why some were left
//! out. All of that is private. Only what gives access is taken out.

use std::collections::BTreeSet;
use std::sync::LazyLock;

use regex::{NoExpand, Regex, RegexBuilder};
use serde_json::{json, Map, Value};

use crate::config::Config;
use crate::engine::{Engine, EngineError, Explained};
use crate::pytext::{char_prefix, lower, round_to, strip};

/// So many documents are told of, those that were delivered included.
const MOST: usize = 40;
/// Of a document that was left out only the beginning is told.
const START: usize = 600;
const REMOVED: &str = "[removed]";

// -- What gives access -------------------------------------------------------

/// Texts that are a key by how they look.
static KEYS: LazyLock<Regex> = LazyLock::new(|| {
    let looks = [
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?s:.*?)(?:-----END [A-Z ]*PRIVATE KEY-----|\z)",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
        r"\b(?:sk|pk|rk|whsec)[-_][A-Za-z0-9_-]{16,}",
        r"\bxox[a-z]-[A-Za-z0-9-]{10,}",
        r"\bAIza[A-Za-z0-9_-]{30,}",
        r"\bhf_[A-Za-z0-9]{20,}",
        r"\bglpat-[A-Za-z0-9_-]{16,}",
        r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]*)?",
    ];
    Regex::new(&looks.join("|")).expect("the patterns are fixed")
});

/// Texts that are named as a secret. The secret itself is group 1.
static NAMED: LazyLock<Vec<Regex>> = LazyLock::new(|| {
    let looks = [
        r#"(?i)(?:api[_ -]?key|access[_ -]?key|secret(?:[_ -]?key)?|token|passwd|password|passphrase|pwd)["'`]?\s*(?:=>|:=|[=:])\s*["'`]?([^\s"'`,;&]{4,})"#,
        r#"(?i)\b(?:passwd|password|passphrase|pwd)\s+is\s+["'`]?([^\s"'`,;&]{4,})"#,
        // "The token is checked" tells nothing.
        r#"(?i)\b(?:key|secret|token)\s+is\s+["'`]?([^\s"'`,;&]*\d[^\s"'`,;&]*)"#,
        r#"(?i)\b(?:bearer|authorization["']?\s*[:=]\s*["']?basic)\s+([A-Za-z0-9._~+/=-]{8,})"#,
        // In an address: name and password, before the `@`.
        r"(?i)\b[a-z][a-z0-9+.-]*://([^\s/@]+)@",
    ];
    let looks = looks.map(|look| Regex::new(look).expect("the patterns are fixed"));
    looks.into()
});

/// Fields that hold a secret, by the end of their name: `apiKey`, `MY_TOKEN`.
static SECRET_FIELD: LazyLock<Regex> = LazyLock::new(|| {
    let look = r"(?i)(?:(?:api|access|private|secret|signing|encryption)[ _.-]?key|token|secret|passwd|password|passphrase|pwd|authorization|credentials?|cookie)$";
    Regex::new(look).expect("the pattern is fixed")
});

/// The end of a private key.
static KEY_END: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("-----END [A-Z ]*PRIVATE KEY-----").expect("the pattern is fixed"));

/// What can stand between two lines of a key: spaces, a line break that is
/// written out, the marks of a quote, a comment or a source, and a gap.
const BETWEEN: &str = r#"(?:\s|\\[nr]|["'`>#|,;+*]|//|\[?\.\.\.\]?)+"#;

/// The rest of a private key that began in another document, up to its end.
static KEY_REST: LazyLock<Regex> = LazyLock::new(|| {
    let long = format!("(?:[A-Za-z0-9+/=]{{40,}}{BETWEEN})");
    let short = r"(?:^[ \t]*[A-Za-z0-9+/=]+[ \t]*\r?\n\s*)";
    let last = format!("(?:{long}[A-Za-z0-9+/=]+{BETWEEN})?");
    let look = format!("(?m)(?:{long}|{short})*{last}{}", KEY_END.as_str());
    Regex::new(&look).expect("the pattern is fixed")
});

/// Lines of a key without its beginning and its end.
static KEY_LINES: LazyLock<Regex> = LazyLock::new(|| {
    let long = "[A-Za-z0-9+/]{60,}={0,2}";
    let look = format!("{long}(?:{BETWEEN}{long})+(?:{BETWEEN}[A-Za-z0-9+/]{{16,}}={{0,2}})?");
    Regex::new(&look).expect("the pattern is fixed")
});

/// The end of a log without the rest of a private key that began before it.
pub fn without_cut_key(text: &str) -> String {
    match KEY_END.find(text) {
        Some(end) if !text[..end.start()].contains("-----BEGIN ") => {
            format!("{REMOVED}{}", &text[end.end()..])
        }
        _ => text.into(),
    }
}

/// Variables of this and other programs that hold a secret.
const VARIABLES: [&str; 14] = [
    "CYMATIX_ADMIN_TOKEN",
    "CYMATIX_API_TOKEN",
    "CYMATIX_MCP_HTTP_TOKEN",
    "TYPESAFE_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "HF_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
];

/// Takes out of any text what gives access to something.
pub struct Scrubber {
    /// Those that are known to be one, wherever they stand.
    known: BTreeSet<String>,
}

impl Scrubber {
    pub fn new(config: Option<&Config>, env: &dyn Fn(&str) -> Option<String>) -> Self {
        let mut known: BTreeSet<String> = VARIABLES.iter().filter_map(|name| env(name)).collect();
        if let Some(config) = config {
            known.insert(config.server.admin_token.clone());
            known.extend(env(&config.system_one.api_key_env));
            known.extend(access_in_addresses(&json!(config)));
        }
        let mut scrubber = Self {
            known: BTreeSet::new(),
        };
        known.into_iter().for_each(|text| scrubber.learn(&text));
        scrubber
    }

    fn learn(&mut self, secret: &str) {
        let secret = strip(secret);
        // Shorter ones would take words apart.
        if secret.chars().count() >= 4 {
            self.known.insert(secret.into());
        }
    }

    /// The same value without secrets. One that is named as such somewhere is
    /// also taken out where it is not.
    pub fn clean(mut self, value: &Value) -> Value {
        self.look_for_named(value);
        // The longest first: one can be the beginning of another.
        let mut known: Vec<String> = self.known.iter().map(|text| regex::escape(text)).collect();
        known.sort_by_key(|text| std::cmp::Reverse(text.len()));
        let known = match known.is_empty() {
            true => None,
            false => {
                let built = RegexBuilder::new(&known.join("|"))
                    .case_insensitive(true)
                    .size_limit(1 << 28)
                    .build();
                Some(built.expect("escaped texts are a pattern"))
            }
        };
        cleaned(value, known.as_ref())
    }

    fn look_for_named(&mut self, value: &Value) {
        match value {
            Value::String(text) => {
                for found in NAMED.iter().flat_map(|look| look.captures_iter(text)) {
                    let secret = found[1].trim_end_matches(['.', ')', ']', '}', '>', '!', '?']);
                    self.learn_named(secret);
                }
            }
            Value::Array(items) => items.iter().for_each(|item| self.look_for_named(item)),
            Value::Object(fields) => fields.iter().for_each(|(name, item)| {
                if SECRET_FIELD.is_match(name) {
                    self.learn_all(item);
                }
                self.look_for_named(item);
            }),
            _ => {}
        }
    }

    /// Everything in a field that holds a secret.
    fn learn_all(&mut self, value: &Value) {
        match value {
            Value::String(text) => self.learn_named(strip(text)),
            Value::Array(items) => items.iter().for_each(|item| self.learn_all(item)),
            Value::Object(fields) => fields.values().for_each(|item| self.learn_all(item)),
            _ => {}
        }
    }

    fn learn_named(&mut self, secret: &str) {
        // `password: required` is no reason to take out "required".
        let is_word = secret.chars().all(char::is_alphabetic);
        if !is_word && !is_hidden(secret) && secret.chars().count() >= 6 {
            self.known.insert(secret.into());
        }
    }
}

/// Names and passwords before the `@` of an address, and what is behind its
/// `?`, which can be a key.
fn access_in_addresses(value: &Value) -> Vec<String> {
    match value {
        Value::String(text) => {
            let Some((_, rest)) = text.split_once("://") else {
                return Vec::new();
            };
            let place = rest.split(['/', '?', '#']).next().unwrap_or_default();
            let user = place.rsplit_once('@').map(|(user, _)| user);
            let password = user.and_then(|user| user.split_once(':')).map(|(_, p)| p);
            let query = rest.split_once('?').map_or("", |(_, query)| query);
            let query = query.split('&').filter_map(|pair| pair.split_once('='));
            let found = password.into_iter().chain(query.map(|(_, value)| value));
            found.map(String::from).collect()
        }
        Value::Array(items) => items.iter().flat_map(access_in_addresses).collect(),
        Value::Object(fields) => fields.values().flat_map(access_in_addresses).collect(),
        _ => Vec::new(),
    }
}

/// Whether the settings have hidden it before.
fn is_hidden(secret: &str) -> bool {
    secret.contains("<redacted")
}

/// What is in a field that holds a secret. That there is nothing in it stays.
fn removed(value: &Value) -> Value {
    match value {
        Value::String(text) if !text.is_empty() && !is_hidden(text) => REMOVED.into(),
        Value::Number(_) => REMOVED.into(),
        Value::Array(items) => items.iter().map(removed).collect(),
        Value::Object(fields) => {
            let fields = fields.iter();
            let fields = fields.map(|(name, value)| (name.clone(), removed(value)));
            fields.collect::<Map<_, _>>().into()
        }
        other => other.clone(),
    }
}

fn cleaned(value: &Value, known: Option<&Regex>) -> Value {
    match value {
        Value::String(text) => clean_text(text, known).into(),
        Value::Array(items) => items.iter().map(|item| cleaned(item, known)).collect(),
        Value::Object(fields) => {
            let fields = fields.iter().map(|(name, value)| {
                let value = match SECRET_FIELD.is_match(name) {
                    true => cleaned(&removed(value), known),
                    false => cleaned(value, known),
                };
                (clean_text(name, known), value)
            });
            fields.collect::<Map<_, _>>().into()
        }
        other => other.clone(),
    }
}

fn clean_text(text: &str, known: Option<&Regex>) -> String {
    let text = KEYS.replace_all(text, NoExpand(REMOVED));
    let text = KEY_REST.replace_all(&text, NoExpand(REMOVED));
    let lines = KEY_LINES.replace_all(&text, |found: &regex::Captures<'_>| {
        // A list of checksums is no key.
        let is_other = |c: char| c.is_ascii_alphanumeric() && !c.is_ascii_hexdigit();
        match found[0].contains(is_other) {
            true => REMOVED.to_string(),
            false => found[0].to_string(),
        }
    });
    let mut text = lines.into_owned();
    if let Some(known) = known {
        text = known.replace_all(&text, NoExpand(REMOVED)).into_owned();
    }
    for look in NAMED.iter() {
        let clean = look.replace_all(&text, |found: &regex::Captures<'_>| {
            let (whole, secret) = (
                found.get(0).expect("a match"),
                found.get(1).expect("a group"),
            );
            let from = secret.start() - whole.start();
            let to = secret.end() - whole.start();
            let whole = whole.as_str();
            format!("{}{REMOVED}{}", &whole[..from], &whole[to..])
        });
        text = clean.into_owned();
    }
    text
}

// -- How an answer came about ------------------------------------------------

/// Asks the question again, now, and tells of every document that was looked
/// at. `also` names documents to tell of in any case. `expected` is a text
/// that a good answer has.
pub fn explain(
    engine: &Engine,
    question: &str,
    also: &[String],
    expected: Option<&str>,
) -> Result<Value, EngineError> {
    let Explained {
        window,
        verdict,
        stages,
    } = engine.explain(question)?;
    let delivered = &window.gene_ids;
    let mut ranked: Vec<(&String, f64)> = window.scores.iter().map(|(id, x)| (id, *x)).collect();
    ranked.sort_by(|a, b| b.1.total_cmp(&a.1).then_with(|| a.0.cmp(b.0)));
    let mut ids: Vec<String> = delivered.clone();
    let others = also.iter().chain(ranked.iter().map(|(id, _)| *id));
    for id in others {
        if ids.len() >= MOST.max(delivered.len() + also.len()) {
            break;
        }
        if !ids.contains(id) {
            ids.push(id.clone());
        }
    }

    let expected = expected.map(|text| lower(strip(text)));
    let holds = |text: &str| expected.as_ref().map(|wanted| lower(text).contains(wanted));
    let reader = engine.store().reader()?;
    let documents = reader.documents(&ids, 0.0)?;
    let candidates = ids.iter().map(|id| {
        let place = delivered.iter().position(|other| other == id);
        let mut out = json!({
            "id": id,
            "delivered_as": place.map(|at| at + 1),
            "score": window.scores.get(id).map(|x| round_to(*x, 6)),
            "tiers": window.contrib.get(id).map(|tiers| json!(tiers)),
        });
        if place.is_none() {
            out["why_left_out"] = why(id, &stages, window.budget_tier).into();
        }
        let Some(document) = documents.get(id) else {
            out["problem"] = "this document is not in the store".into();
            return out;
        };
        out["source"] = json!(document.source_id);
        out["kind"] = json!(document.source_kind);
        out["tags"] = json!({"domains": document.domains, "entities": document.entities});
        if expected.is_some() {
            out["holds_expected"] = holds(&document.content).into();
        }
        out["length"] = document.content.chars().count().into();
        out["text"] = match place {
            Some(_) => document.content.as_str(),
            None => char_prefix(&document.content, START),
        }
        .into();
        out
    });
    let candidates: Vec<Value> = candidates.collect();
    let mut out = json!({
        "note": "Asked again just now, as POST /context does for a caller who gives no name. \
                 The store and the settings may have changed since.",
        "verdict": {},
        "health": window.health,
        "kind_of_question": stages["classify"],
        "searched_for": {
            "tags": stages["query_terms"],
            "words": stages["fts_terms"],
            "title": stages["title_terms"],
        },
        "found": window.pool_total,
        "size": window.budget_tier,
        "tokens": window.est_tokens,
        "limited_by": window.delivery.as_ref().map(|d| d.cap_binding),
        "delivered": delivered,
        "candidates": candidates,
        "text": window.text,
    });
    let name = match &verdict {
        crate::know::Verdict::Know(_) => "know",
        crate::know::Verdict::Miss(_) => "miss",
    };
    out["verdict"][name] = json!(verdict);
    if expected.is_some() {
        out["expected_is_in_what_was_delivered"] = holds(&window.text).into();
    }
    Ok(out)
}

/// The step of the search a document did not get past.
fn why(id: &str, stages: &Value, tier: &str) -> String {
    // A stage is a list of ids, or of ids with their scores.
    let has = |list: &Value| {
        let items = list.as_array().into_iter().flatten();
        let mut ids = items.map(|item| item.get(0).unwrap_or(item));
        ids.any(|item| item == id)
    };
    let budget = &stages["budget"];
    if has(&budget["gene_ids"]) {
        return "chosen, but it did not fit into the token budget".into();
    }
    if has(&stages["refined"]) {
        return match budget["abstain"] == true {
            true => "nothing was delivered: the best score was too weak to be trusted".into(),
            false => format!("below the cut for this answer's size ({tier})"),
        };
    }
    if has(&stages["retrieved"]) {
        return "found, but others were better after the last scoring".into();
    }
    if has(&stages["combined"]) {
        return "its score was too low to be among the documents that are read".into();
    }
    if stages["shortlist"].is_array() && !has(&stages["shortlist"]) {
        return "it is not on the short list, which the full-text search makes".into();
    }
    "no search found it".into()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn clean(value: Value) -> String {
        Scrubber::new(None, &|_| None).clean(&value).to_string()
    }

    #[test]
    fn what_gives_access_is_taken_out() {
        for (text, secret) in [
            ("password = hunter2", "hunter2"),
            ("my password is swordfish, ok", "swordfish"),
            ("Authorization: Basic amFuZTpwdw==", "amFuZTpwdw"),
            ("\"api_key\": \"abcd-1234\", next", "abcd-1234"),
            ("The token is Zq8!x-99.", "Zq8!x-99"),
            ("Authorization: Bearer abc.def-123", "abc.def-123"),
            ("postgres://jane:pw99@host/db", "pw99"),
            ("use sk-proj-0123456789abcdefgh now", "0123456789"),
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n", "MIIabc"),
            ("eyJhbGciOi.eyJzdWIiOi.c2lnbmF0", "eyJzdWIiOi"),
        ] {
            let shown = clean(json!([text]));
            assert!(!shown.contains(secret), "{text}: {shown}");
        }
        // Texts about secrets stay.
        for text in [
            "The token is checked and a token budget of 7000 tokens applies.",
            "Basic information is in the token table.",
        ] {
            assert_eq!(clean(json!(text)), json!(text).to_string());
        }
        // So do the marks of what was hidden before.
        let hidden = json!({"a": "http://<redacted>@host/", "b": "<redacted>"});
        let shown = Scrubber::new(None, &|_| None).clean(&hidden);
        assert_eq!(shown["b"], "<redacted>");
    }

    #[test]
    fn the_rest_of_a_key_that_began_in_another_document_is_taken_out() {
        let line = "bWlkZGxlb2ZrZXliWlkZGxlb2ZrZXliWlkZGxlb2ZrZXliWlkZGxlb2ZrZXkabcd";
        let end = "-----END RSA PRIVATE KEY-----";
        for text in [
            format!("ZXk=\n{line}\n{line}\nbGFzdA==\n{end}\nThe end stays."),
            format!("A line before stays.\r\n  {line}\r\n\r\n  ...\r\n  {line}\r\n  {end}\r\nThe end stays."),
            format!("A line before stays.\n{line} {line} {end} The end stays."),
        ] {
            let shown = clean(json!([text]));
            for secret in ["bWlk", "bGFzdA", "ZXk="] {
                assert!(!shown.contains(secret), "{shown}");
            }
            assert!(shown.contains("The end stays."), "{shown}");
            assert_eq!(shown.contains("A line before stays."), text.contains("before"), "{shown}");
        }
        // Whole keys take nothing else with them.
        let whole =
            format!("one\n-----BEGIN PRIVATE KEY-----\n{line}\n-----END PRIVATE KEY-----\ntwo");
        assert_eq!(
            clean(json!(whole)),
            json!("one\n[removed]\ntwo").to_string()
        );
    }

    #[test]
    fn lines_of_a_key_are_known_without_its_beginning_and_end() {
        let line = "bWlkZGxlb2ZrZXliWlkZGxlb2ZrZXliWlkZGxlb2ZrZXliWlkZGxlb2ZrZXkabcd";
        let end = "-----END PRIVATE KEY-----";
        for text in [
            // The middle of a long key, and one that was cut.
            format!("Before.\n{line}\n{line}\n{line}\nAfter."),
            format!("Before.\n{line}\n{line}\n{}", &line[..30]),
            // As they stand in sources, settings, mails and one line.
            format!("Before. \"{line}\\n\" +\n \"{line}\\n\" After."),
            format!("Before.\n> {line}\n> {line}\n> bGFzdA==\n> {end}\nAfter."),
            format!("Before. {line} {line} bGFzdA== {end} After."),
            format!("Before. {line}\\n{line}\\nbGFzdA==\\n{end}\\nAfter."),
            format!("Before.\n# {line}\n# bGFzdA==\n# {end}\nAfter."),
        ] {
            let shown = clean(json!([text]));
            for secret in ["bWlk", "bGFzdA"] {
                assert!(!shown.contains(secret), "{text}\n{shown}");
            }
            assert!(shown.contains("Before."), "{shown}");
            assert_eq!(shown.contains("After."), text.contains("After."), "{shown}");
        }
        // Checksums and one long word are no key.
        let sum = "0123456789abcdef".repeat(4);
        for text in [format!("{sum}\n{sum}\n{sum}"), format!("see {line} there")] {
            assert_eq!(clean(json!(text)), json!(text).to_string());
        }
    }

    #[test]
    fn the_name_of_a_field_tells_that_it_holds_a_secret() {
        for name in [
            "password",
            "Passwd",
            "api_key",
            "apiKey",
            "x-api-key",
            "client_secret",
            "accessToken",
            "GITHUB_TOKEN",
            "secretKey",
            "passphrase",
            "Authorization",
            "private_key",
            "cookie",
        ] {
            let shown = clean(json!({"args": {name: "Quokka-77"}, "b": "and quokka-77 too"}));
            assert!(!shown.to_lowercase().contains("quokka"), "{name}: {shown}");
            assert!(shown.contains(name), "{shown}");
        }
        let shown = clean(json!({"password": ["quokka", {"now": "wombat"}, 12345678]}));
        for secret in ["quokka", "wombat", "12345678"] {
            assert!(!shown.contains(secret), "{shown}");
        }
        // A plain word is taken out there only.
        let shown = clean(json!({"token": "wombat", "b": "a wombat"}));
        assert_eq!(shown, r#"{"token":"[removed]","b":"a wombat"}"#);
        // These name no secret, or hold none.
        for value in [
            json!({"tokens": 7000, "expression_tokens": 9, "api_key_env": "MY_NAME"}),
            json!({"admin_token": "<redacted>", "token": "", "password": null, "secret": true}),
            json!({"tokenizer": "porter", "key": "a", "keywords": ["b"]}),
        ] {
            assert_eq!(clean(value.clone()), value.to_string());
        }
    }

    #[test]
    fn a_secret_named_once_is_taken_out_everywhere() {
        let shown = clean(json!({"a": "pwd=Abc12345", "b": ["x abc12345 y"], "Abc12345": 1}));
        assert!(!shown.to_lowercase().contains("abc12345"), "{shown}");
        let config =
            "[server]\nadmin_token = 'plain words'\nupstream = 'http://u:pass1@h/?k=v234'\n\
                      [system_one]\napi_key_env = 'MINE'";
        let config = Config::parse(Some(config), &|_| None).unwrap().0;
        let env = |name: &str| (name == "MINE").then(|| "from-env".to_string());
        let scrubber = Scrubber::new(Some(&config), &env);
        let shown = scrubber.clean(&json!("plain words, pass1, v234 and from-env"));
        assert_eq!(shown, "[removed], [removed], [removed] and [removed]");
    }
}
