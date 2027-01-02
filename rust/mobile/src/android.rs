//! What `Native.kt` calls. Everything goes through one function: the name of
//! what to do and JSON in, JSON out.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::Path;
use std::sync::{Arc, Mutex, PoisonError};

use cymatix_core::clock::SystemClock;
use jni::objects::{JClass, JString};
use jni::sys::jstring;
use jni::JNIEnv;
use serde_json::{json, Value};

use crate::home::{push, Pairing};
use crate::{Node, NodeError, Reading};

/// One process, one store.
static NODE: Mutex<Option<Arc<Node>>> = Mutex::new(None);

fn node() -> Result<Arc<Node>, NodeError> {
    let node = NODE.lock().unwrap_or_else(PoisonError::into_inner);
    node.clone()
        .ok_or_else(|| NodeError("the store is not open".into()))
}

fn call(what: &str, with: &Value) -> Result<Value, NodeError> {
    let text = |name: &str| {
        let value = with[name].as_str();
        value.ok_or_else(|| NodeError(format!("{what}: no {name}")))
    };
    let number = |name: &str| {
        let value = with[name].as_i64();
        value.ok_or_else(|| NodeError(format!("{what}: no {name}")))
    };
    Ok(match what {
        "open" => {
            let mut open = NODE.lock().unwrap_or_else(PoisonError::into_inner);
            if open.is_none() {
                let folder = Path::new(text("folder")?);
                let node = Node::open(folder, text("device")?, Arc::new(SystemClock))?;
                *open = Some(Arc::new(node));
            }
            json!({})
        }
        "record" => {
            let readings = with["readings"].as_array().into_iter().flatten();
            let readings: Vec<Reading> = readings
                .filter_map(|reading| {
                    Some(Reading {
                        kind: reading["kind"].as_str()?.into(),
                        at: reading["at"].as_f64()?,
                        value: reading["value"].as_f64()?,
                    })
                })
                .collect();
            json!({ "new": node()?.record(&readings, number("offset_s")?)? })
        }
        "summarize" => json!({ "written": node()?.summarize(with["all"] == true)? }),
        "outbox" => node()?.outbox(text("peer")?)?,
        "confirm" => {
            node()?.confirm(text("peer")?, number("upto")?)?;
            json!({})
        }
        "forget" => {
            node()?.forget(text("peer")?)?;
            json!({})
        }
        "receive" => node()?.receive(with)?,
        "ask" => node()?.ask(text("question")?, number("offset_s")?)?,
        "status" => node()?.status()?,
        "check_pairing" => json!({ "address": Pairing::read(text("link")?)?.address }),
        "push_home" => {
            let pairing = Pairing::read(text("link")?)?;
            json!({ "sent": push(&*node()?, "home", &pairing)? })
        }
        _ => return Err(NodeError(format!("nothing is called {what}"))),
    })
}

#[no_mangle]
pub extern "system" fn Java_com_cymatixcontext_sensors_Native_call(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    what: JString<'_>,
    with: JString<'_>,
) -> jstring {
    let mut read = |text: &JString<'_>| env.get_string(text).map(String::from);
    let answer = match (read(&what), read(&with)) {
        (Ok(what), Ok(with)) => {
            let done = catch_unwind(AssertUnwindSafe(|| {
                let with = serde_json::from_str(&with).map_err(|e| NodeError(e.to_string()))?;
                call(&what, &with)
            }));
            done.unwrap_or_else(|_| Err(NodeError(format!("{what} broke off"))))
        }
        _ => Err(NodeError("the call could not be read".into())),
    };
    let answer = answer.unwrap_or_else(|e| json!({ "error": e.to_string() }));
    match env.new_string(answer.to_string()) {
        Ok(text) => text.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}
