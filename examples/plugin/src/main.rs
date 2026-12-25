//! A plugin that counts how often its button was pressed (docs/plugins.md).

use std::io::Read;

use serde_json::{json, Value};
use tiny_http::{Method, Response, Server};

fn main() {
    if env("CYMATIX_PLUGIN_ROLE") == "command" {
        let words: Vec<String> = std::env::args().skip(1).collect();
        println!("Hello {}!", words.join(" "));
        return;
    }

    // Cymatix holds the other end of stdin: when it is gone, so are we.
    std::thread::spawn(|| {
        let _ = std::io::stdin().read_to_end(&mut Vec::new());
        std::process::exit(0);
    });

    let token = env("CYMATIX_PLUGIN_TOKEN");
    assert!(!token.is_empty(), "start this through Cymatix");
    let server = Server::http("127.0.0.1:0").expect("a free port");
    let port = server.server_addr().to_ip().expect("an address").port();
    println!("CYMATIX_PLUGIN_READY {}", json!({ "port": port }));

    let bearer = format!("Bearer {token}");
    let mut presses = 0;
    for mut request in server.incoming_requests() {
        let mut headers = request.headers().iter();
        let is_cymatix = headers.any(|h| h.field.equiv("Authorization") && h.value == bearer);
        let mut body = String::new();
        let is_read = request.as_reader().take(1 << 20).read_to_string(&mut body).is_ok();
        let question = serde_json::from_str(&body).unwrap_or(Value::Null);
        let (status, answer) = match request.url() {
            _ if !is_cymatix => (401, json!({"error": "wrong token"})),
            _ if !is_read || *request.method() != Method::Post => (400, json!({"error": "no question"})),
            path => match answer(path, &question, &mut presses) {
                Some(answer) => (200, answer),
                None => (404, json!({"error": "unknown"})),
            },
        };
        let _ = request.respond(Response::from_string(answer.to_string()).with_status_code(status));
    }
}

fn env(name: &str) -> String {
    std::env::var(name).unwrap_or_default()
}

fn answer(path: &str, question: &Value, presses: &mut u32) -> Option<Value> {
    Some(match path {
        "/v1/status" => json!({"level": "ok", "text": format!("Pressed {presses} times")}),
        "/v1/menu" => json!({"items": [{"id": "press", "label": "Press", "enabled": true}]}),
        "/v1/action" => match question["id"].as_str()? {
            "press" => {
                *presses += 1;
                json!({"message": format!("That was number {presses}")})
            }
            "reset" => {
                *presses = 0;
                json!({})
            }
            _ => return None,
        },
        "/v1/panels" => json!({"panels": [{"id": "main", "title": "Hello", "items": [
            {"label": "Presses", "value": presses.to_string()},
            {"button": "Press", "action": "press"},
            {"button": "Start again", "action": "reset", "confirm": "Forget the count?"},
        ]}]}),
        _ => return None,
    })
}
