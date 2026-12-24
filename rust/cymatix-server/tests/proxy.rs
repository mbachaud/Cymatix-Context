//! Chats on their way to the model server and back. What the model server
//! receives is compared with Python's in `scripts/parity/write_check.py`.

mod common;

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::time::{Duration, Instant};

use rusqlite::Connection;
use serde_json::{json, Value};

use common::{start_with, Running, ENV};

const SOON: Duration = Duration::from_secs(20);

/// A model server that answers every request with `reply`, which gets the
/// connection and the body.
fn model(reply: impl Fn(&mut TcpStream, Value) + Send + 'static) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut head = BufReader::new(stream.try_clone().unwrap());
            let mut length = 0;
            loop {
                let mut line = String::new();
                head.read_line(&mut line).unwrap();
                let line = line.trim().to_lowercase();
                if let Some(given) = line.strip_prefix("content-length:") {
                    length = given.trim().parse().unwrap();
                }
                if line.is_empty() {
                    break;
                }
            }
            let mut body = vec![0; length];
            head.read_exact(&mut body).unwrap();
            reply(&mut stream, serde_json::from_slice(&body).unwrap());
        }
    });
    format!("http://{address}")
}

fn send(stream: &mut TcpStream, status: &str, kind: &str, body: &str) {
    let head = format!(
        "HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n",
        body.len()
    );
    stream.write_all(head.as_bytes()).unwrap();
    stream.write_all(body.as_bytes()).unwrap();
}

/// The head of a reply whose end is the end of the connection's chunks.
fn begin(stream: &mut TcpStream) {
    let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
                Transfer-Encoding: chunked\r\n\r\n";
    stream.write_all(head.as_bytes()).unwrap();
}

fn piece(stream: &mut TcpStream, text: &str) -> std::io::Result<()> {
    write!(stream, "{:x}\r\n{text}\r\n", text.len())?;
    stream.flush()
}

fn words(text: &str) -> String {
    format!(
        "data: {}\r\n\r\n",
        json!({"choices": [{"delta": {"content": text}}]})
    )
}

fn proxy(upstream: &str) -> Running {
    start_with(&format!("upstream = '{upstream}'"), &ENV)
}

fn chat(question: &str, stream: bool) -> Value {
    let messages = json!([{"role": "user", "content": question}]);
    json!({"model": "large", "stream": stream, "messages": messages})
}

const CHAT: &str = "/v1/chat/completions";

fn session_tokens(server: &Running) -> Value {
    server.read("/metrics/tokens").1["session"].clone()
}

/// Saved questions, once the server has stopped and stored everything.
fn saved(mut server: Running) -> Vec<String> {
    server.stop();
    let store = Connection::open(&server.store).unwrap();
    let sql = "SELECT content FROM genes WHERE content LIKE 'User query: %' ORDER BY content";
    let mut find = store.prepare(sql).unwrap();
    let rows = find.query_map([], |row| row.get(0)).unwrap();
    rows.map(Result::unwrap).collect()
}

/// Asks for a stream and gives back the connection, to read as it comes.
fn listen(server: &Running, question: &str) -> BufReader<TcpStream> {
    let body = chat(question, true).to_string();
    let mut client = TcpStream::connect(server.address).unwrap();
    client.set_read_timeout(Some(SOON)).unwrap();
    let head = format!(
        "POST {CHAT} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n\
         Connection: close\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    client.write_all((head + &body).as_bytes()).unwrap();
    BufReader::new(client)
}

fn read_until(client: &mut impl BufRead, wanted: &str) {
    let mut line = String::new();
    while !line.contains(wanted) {
        line.clear();
        assert!(client.read_line(&mut line).unwrap() > 0, "no {wanted}");
    }
}

#[test]
fn the_first_chunk_arrives_before_the_last_is_sent() {
    let (go, wait): (Sender<()>, Receiver<()>) = channel();
    let upstream = model(move |stream, _| {
        begin(stream);
        piece(stream, &words("first")).unwrap();
        wait.recv_timeout(SOON).unwrap();
        piece(stream, &words("last")).unwrap();
        piece(stream, "").unwrap();
    });
    let server = proxy(&upstream);
    let mut client = listen(&server, "stream this");
    read_until(&mut client, "first");
    go.send(()).unwrap();
    read_until(&mut client, "last");
    // Leaving before the end would be another case.
    client.read_to_end(&mut Vec::new()).unwrap();
    assert_eq!(
        saved(server),
        ["User query: stream this\n\nAssistant response: firstlast"]
    );
}

#[test]
fn a_stream_keeps_its_bytes_but_for_the_line_ends() {
    let upstream = model(|stream, _| {
        begin(stream);
        // Cut in the middle of a line, a character and a line end.
        let text =
            ": hello\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"a\u{2028}ü\"}}]}\r\n\
                    \rdata: {\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2}}\n\n\
                    data: [DONE]"
                .as_bytes();
        for part in text.chunks(3) {
            write!(stream, "{:x}\r\n", part.len()).unwrap();
            stream.write_all(part).unwrap();
            stream.write_all(b"\r\n").unwrap();
            stream.flush().unwrap();
            std::thread::sleep(Duration::from_millis(1));
        }
        piece(stream, "").unwrap();
    });
    let server = proxy(&upstream);
    let reply = server.post(CHAT, chat("q", true).to_string().as_bytes());
    assert_eq!(reply.status, 200);
    let kind = "content-type: text/event-stream; charset=utf-8";
    assert!(reply.head.contains(kind), "{}", reply.head);
    // Without the lengths of the chunks it was sent in.
    let lines: Vec<&str> = reply.body.split("\r\n").skip(1).step_by(2).collect();
    assert_eq!(
        lines.concat(),
        ": hello\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"a\u{2028}ü\"}}]}\n\n\
         data: {\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2}}\n\ndata: [DONE]\n"
    );
    let tokens = session_tokens(&server);
    assert_eq!(
        (&tokens["prompt_tokens"], &tokens["total"]),
        (&json!(5), &json!(7))
    );
    assert_eq!(
        saved(server),
        ["User query: q\n\nAssistant response: a\u{2028}ü"]
    );
}

#[test]
fn a_client_that_leaves_closes_the_upstream_and_saves_nothing() {
    let (closed, wait) = channel();
    let upstream = model(move |stream, _| {
        begin(stream);
        let started = Instant::now();
        while started.elapsed() < SOON {
            if piece(stream, &words("more")).is_err() {
                closed.send(()).unwrap();
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    });
    let server = proxy(&upstream);
    let mut client = listen(&server, "never mind");
    read_until(&mut client, "more");
    drop(client);
    wait.recv_timeout(SOON).expect("the model server goes on");
    assert_eq!(session_tokens(&server)["estimated_total"], 0);
    assert!(saved(server).is_empty());
}

#[test]
fn an_upstream_that_dies_midway_saves_nothing() {
    let upstream = model(|stream, _| {
        begin(stream);
        piece(stream, &words("half")).unwrap();
    });
    let server = proxy(&upstream);
    let mut client = listen(&server, "break off");
    let mut text = Vec::new();
    let _ = client.read_to_end(&mut text);
    let text = String::from_utf8(text).unwrap();
    assert!(text.contains("half"), "{text}");
    // The client can tell that this was not the end.
    assert!(!text.ends_with("0\r\n\r\n"), "{text}");
    assert_eq!(session_tokens(&server)["estimated_total"], 0);
    assert!(saved(server).is_empty());
}

/// Whoever stops the server does not have to wait for the end of a chat.
#[test]
fn an_open_stream_does_not_keep_the_server_from_stopping() {
    let (_open, wait): (Sender<()>, Receiver<()>) = channel();
    let upstream = model(move |stream, _| {
        begin(stream);
        piece(stream, &words("and so on")).unwrap();
        let _ = wait.recv_timeout(Duration::from_secs(30));
    });
    let server = proxy(&upstream);
    let mut client = listen(&server, "tell me everything");
    read_until(&mut client, "and so on");
    let started = Instant::now();
    assert!(saved(server).is_empty());
    assert!(started.elapsed() < Duration::from_secs(10));
}

#[test]
fn a_question_that_waits_for_the_store_does_not_keep_the_server_from_stopping() {
    let mut server = common::start();
    let other = Connection::open(&server.store).unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    let body = json!({"query": "how does the cache expire entries"}).to_string();
    let mut client = TcpStream::connect(server.address).unwrap();
    let head = format!(
        "POST /context HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n\
         Content-Length: {}\r\n\r\n",
        body.len()
    );
    client.write_all((head + &body).as_bytes()).unwrap();
    std::thread::sleep(Duration::from_secs(1));
    let started = Instant::now();
    server.stop();
    assert!(started.elapsed() < Duration::from_secs(10));
}

#[test]
fn an_unreachable_upstream_gives_pythons_status() {
    let port = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = port.local_addr().unwrap();
    drop(port);
    let server = proxy(&format!("http://me:secret@{address}"));
    let nobody_asks = json!({"messages": [{"role": "system", "content": "x"}]});
    for chat in [chat("q", false), chat("q", true), nobody_asks] {
        let (status, body) = server.tell(CHAT, chat);
        assert_eq!(status, 502, "{body}");
        let problem = body["detail"].as_str().unwrap();
        assert!(problem.contains("unreachable"), "{problem}");
        assert!(!problem.contains("secret"), "{problem}");
    }
    assert!(saved(server).is_empty());
}

#[test]
fn a_refusal_or_nonsense_from_the_model_server_is_passed_on() {
    let upstream = model(|stream, body| {
        let question = body["messages"][1]["content"].as_str().unwrap();
        match question {
            "nonsense" => send(stream, "200 OK", "text/html", "<html>"),
            "moved" => send(stream, "302 Found", "text/html", ""),
            _ => send(
                stream,
                "429 Too Many Requests",
                "application/json",
                "slow \u{fc}",
            ),
        }
    });
    let server = proxy(&upstream);
    for stream in [false, true] {
        let (status, body) = server.tell(CHAT, chat("refuse", stream));
        assert_eq!((status, body), (429, json!({"detail": "slow ü"})));
    }
    for question in ["nonsense", "moved"] {
        assert_eq!(server.tell(CHAT, chat(question, false)).0, 502);
    }
    assert!(saved(server).is_empty());
}

#[test]
fn tokens_are_counted_or_estimated() {
    let upstream = model(|stream, body| {
        let mut reply = json!({"choices": [{"message": {"content": "x".repeat(41)}}]});
        if body["model"] == "counts" {
            reply["usage"] = json!({"prompt_tokens": 30, "completion_tokens": 4});
        }
        send(stream, "200 OK", "application/json", &reply.to_string());
    });
    let server = proxy(&upstream);
    let mut asked = chat("how many", false);
    asked["model"] = "counts".into();
    assert_eq!(server.tell(CHAT, asked).0, 200);
    assert_eq!(server.tell(CHAT, chat("how many", false)).0, 200);
    let tokens = session_tokens(&server);
    assert_eq!(
        (&tokens["prompt_tokens"], &tokens["total"]),
        (&json!(30), &json!(34))
    );
    assert_eq!(tokens["estimated_prompt_tokens"], 2);
    assert_eq!(tokens["estimated_completion_tokens"], 10);
}

#[test]
fn nothing_is_saved_when_learning_is_off() {
    let upstream = model(|stream, _| {
        let reply = json!({"choices": [{"message": {"content": "yes"}}]});
        send(stream, "200 OK", "application/json", &reply.to_string());
    });
    let env = [&ENV[..], &[("CYMATIX_DISABLE_LEARN", " True ")]].concat();
    let server = start_with(&format!("upstream = '{upstream}'"), &env);
    assert_eq!(server.tell(CHAT, chat("q", false)).0, 200);
    assert!(saved(server).is_empty());
}

#[test]
fn a_chat_without_usable_messages_is_refused() {
    let server = proxy("http://127.0.0.1:9");
    let user = |content: Value| json!({"messages": [{"role": "user", "content": content}]});
    for (chat, problem) in [
        (json!({}), "No messages provided"),
        (json!({"messages": []}), "No messages provided"),
        (json!({"messages": "hello"}), "messages must be a list"),
        (
            json!({"messages": ["hello"]}),
            "every message must be an object",
        ),
        (
            user(json!([{"type": "text"}])),
            "the content of a message must be text",
        ),
    ] {
        let (status, body) = server.tell(CHAT, chat);
        assert_eq!((status, &body["error"]), (400, &json!(problem)));
    }
}
