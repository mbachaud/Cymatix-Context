//! Pages that a plugin answers itself, passed on by the launcher and the
//! server.

use base64::prelude::{Engine as _, BASE64_STANDARD};
use serde_json::{json, Value};

use crate::host::Problem;

pub struct Page {
    pub status: u16,
    pub kind: String,
    pub body: Vec<u8>,
}

/// A page is kept apart from everything else at this address.
pub const PAGE_POLICY: &str = "sandbox allow-forms allow-scripts";

/// What a plugin is told about a request.
pub fn page_question(
    method: &str,
    path: &str,
    query: &str,
    content_type: Option<&str>,
    body: &[u8],
) -> Value {
    let mut question = json!({
        "method": method,
        "path": format!("/{path}"),
        "query": query,
        "content_type": content_type,
    });
    match std::str::from_utf8(body) {
        Ok(text) => question["body"] = text.into(),
        Err(_) => question["body_base64"] = BASE64_STANDARD.encode(body).into(),
    }
    question
}

impl Page {
    pub fn read(answer: &Value) -> Result<Self, Problem> {
        let bad = |why: &str| Problem::BadAnswer(why.into());
        let status = answer["status"].as_u64().unwrap_or(200);
        let body = match (answer["body"].as_str(), answer["body_base64"].as_str()) {
            (Some(text), _) => text.as_bytes().to_vec(),
            (None, Some(coded)) => {
                let bytes = BASE64_STANDARD.decode(coded);
                bytes.map_err(|_| bad("its body is no base64"))?
            }
            (None, None) => Vec::new(),
        };
        let kind = answer["content_type"]
            .as_str()
            .unwrap_or("text/plain; charset=utf-8");
        let is_plain = kind.bytes().all(|b| (b' '..=b'~').contains(&b));
        Ok(Self {
            status: u16::try_from(status)
                .ok()
                .filter(|s| (200..600).contains(s))
                .ok_or_else(|| bad("its status"))?,
            kind: is_plain
                .then(|| kind.to_string())
                .ok_or_else(|| bad("its content type"))?,
            body,
        })
    }
}
