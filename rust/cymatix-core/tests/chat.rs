//! A chat with context put into it (`scripts/parity/chat_vectors.py`).

use cymatix_core::chat::{question, quiet, with_context};
use serde_json::{json, Value};

#[test]
fn context_goes_where_python_puts_it() {
    let vectors: Vec<Value> = serde_json::from_str(include_str!("data/chat_vectors.json")).unwrap();
    assert!(vectors.len() >= 18);
    for v in vectors {
        let messages = v["messages"].as_array().unwrap().clone();
        let is_new_store = v["documents"].as_i64().unwrap() < 10;
        let changed = with_context(messages, "Decode.", "<context>ü</context>", is_new_store);
        assert_eq!(Value::from(changed.unwrap()), v["expect"], "{}", v["name"]);
    }
}

#[test]
fn the_last_user_message_is_the_question() {
    let ask = |messages: Value| question(messages.as_array().unwrap());
    let user = |content: Value| json!({"role": "user", "content": content});
    let other = json!({"role": "assistant", "content": "b"});
    let asked = ask(json!([user("a".into()), user("q".into()), other]));
    assert_eq!(asked.unwrap().as_deref(), Some("q"));
    // Python looks no further back than that message.
    for empty in [json!(""), json!(null)] {
        let asked = ask(json!([user("a".into()), user(empty)]));
        assert_eq!(asked.unwrap(), None);
    }
    assert_eq!(ask(json!([other])).unwrap(), None);

    assert!(ask(json!([user(json!([{"type": "text"}]))])).is_err());
    assert!(ask(json!(["hello"])).is_err());
}

#[test]
fn a_system_prompt_that_is_no_text_is_refused() {
    let messages = vec![
        json!({"role": "system"}),
        json!({"role": "user", "content": "q"}),
    ];
    assert!(with_context(messages, "p", "c", false).is_err());
}

#[test]
fn small_models_are_told_not_to_think() {
    let mut messages = vec![
        json!({"role": "user", "content": "a"}),
        json!({"role": "user", "content": "q"}),
        json!({"role": "assistant", "content": "b"}),
    ];
    for _ in 0..2 {
        quiet(&mut messages);
        assert_eq!(messages[0]["content"], "a");
        assert_eq!(messages[1]["content"], "/no_think q");
    }
}
