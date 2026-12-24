//! A chat on its way to the model: the context goes into the system message,
//! and the history is left out once the store covers it (`_munge_messages`).

use serde_json::{json, Value};

use crate::pytext::strip;

/// What is wrong with a message.
#[derive(Debug, PartialEq)]
pub struct Unusable(pub &'static str);

fn role(message: &Value) -> Option<&str> {
    message["role"].as_str()
}

/// The text of the last message a person wrote; `None` without one.
pub fn question(messages: &[Value]) -> Result<Option<String>, Unusable> {
    if !messages.iter().all(Value::is_object) {
        return Err(Unusable("every message must be an object"));
    }
    let last = messages.iter().rev().find(|m| role(m) == Some("user"));
    match last.map(|m| &m["content"]) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) => Ok(Some(text.clone()).filter(|t| !t.is_empty())),
        Some(_) => Err(Unusable("the content of a message must be text")),
    }
}

/// The first system message gets the context after its own text, and comes
/// first. Of the others only the last is kept, and in a store that has just
/// begun the two before it as well.
pub fn with_context(
    messages: Vec<Value>,
    prompt: &str,
    context: &str,
    is_new_store: bool,
) -> Result<Vec<Value>, Unusable> {
    let is_system = |m: &Value| role(m) == Some("system");
    let mut others = messages;
    let mut system = match others.iter().position(is_system) {
        Some(at) => others.remove(at),
        None => json!({"role": "system", "content": ""}),
    };
    let own = system["content"].as_str();
    let own = own.ok_or(Unusable("the content of the system message must be text"))?;
    system["content"] = match strip(own) {
        "" => format!("{prompt}\n\n{context}"),
        _ => format!("{own}\n\n{prompt}\n\n{context}"),
    }
    .into();
    let kept = if is_new_store { 3 } else { 1 };
    let history = others.split_off(others.len().saturating_sub(kept));
    Ok(std::iter::once(system).chain(history).collect())
}

/// Tells a small model to answer at once: thinking would use up all it may
/// write.
pub fn quiet(messages: &mut [Value]) {
    let last = messages.iter_mut().rev().find(|m| role(m) == Some("user"));
    if let Some(Value::String(text)) = last.and_then(|m| m.get_mut("content")) {
        if !text.starts_with("/no_think") {
            text.insert_str(0, "/no_think ");
        }
    }
}

/// Models that lose themselves in thought.
pub fn is_easily_lost(model: &str) -> bool {
    let model = model.to_lowercase();
    ["qwen3:4b", "qwen3:1.7b", "qwen3:0.6b"]
        .iter()
        .any(|name| model.starts_with(name))
}
