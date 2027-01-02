//! The way from the phone to a computer in the same network.
//!
//! Both know one key, which the computer makes and shows as a QR code. Every
//! message is sealed with it, so somebody else in the network, or a computer
//! at the same address in another network, can neither read nor answer.
//! One message each way per connection: four bytes of length, then the sealed
//! text. Sending the same batch twice changes nothing, so replays do no harm.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use chacha20poly1305::aead::{Aead, KeyInit, Payload};
use chacha20poly1305::{XChaCha20Poly1305, XNonce};
use serde_json::{json, Value};

use crate::{Node, NodeError};

pub const PORT: u16 = 11_460;
const NONCE: usize = 24;
const MOST: usize = 1024 * 1024;
const WAIT: Duration = Duration::from_secs(10);
const MOST_CALLERS: usize = 8;
const ASKS: &[u8] = b"cymatix-home 1 ask";

fn failed(e: impl std::fmt::Display) -> NodeError {
    NodeError(e.to_string())
}

/// Where the computer is, and the key.
#[derive(Clone)]
pub struct Pairing {
    /// `192.168.1.20:11460`
    pub address: String,
    key: [u8; 32],
}

impl Pairing {
    pub fn new(address: String) -> Result<Self, NodeError> {
        let mut key = [0; 32];
        getrandom::fill(&mut key).map_err(failed)?;
        Ok(Self { address, key })
    }

    /// `cymatix://pair?at=192.168.1.20:11460&key=...`
    pub fn link(&self) -> String {
        let key = URL_SAFE_NO_PAD.encode(self.key);
        format!("cymatix://pair?at={}&key={key}", self.address)
    }

    pub fn read(link: &str) -> Result<Self, NodeError> {
        let bad = || NodeError("this is not a pairing code from cymatix-home".into());
        let fields = link
            .trim()
            .strip_prefix("cymatix://pair?")
            .ok_or_else(bad)?;
        let field = |name: &str| {
            let mut pairs = fields.split('&').filter_map(|pair| pair.split_once('='));
            pairs.find(|(key, _)| *key == name).map(|(_, value)| value)
        };
        let address = field("at").filter(|at| at.contains(':')).ok_or_else(bad)?;
        let key = field("key").and_then(|key| URL_SAFE_NO_PAD.decode(key).ok());
        let key = key.and_then(|key| key.try_into().ok()).ok_or_else(bad)?;
        Ok(Self {
            address: address.into(),
            key,
        })
    }

    /// `about` has to be the same when it is opened.
    fn seal(&self, text: &[u8], about: &[u8]) -> Result<Vec<u8>, NodeError> {
        let mut sealed = vec![0; NONCE];
        getrandom::fill(&mut sealed).map_err(failed)?;
        let nonce = XNonce::clone_from_slice(&sealed);
        let cipher = XChaCha20Poly1305::new(&self.key.into());
        let payload = Payload {
            msg: text,
            aad: about,
        };
        sealed.extend(cipher.encrypt(&nonce, payload).map_err(failed)?);
        Ok(sealed)
    }

    fn open(&self, sealed: &[u8], about: &[u8]) -> Result<Vec<u8>, NodeError> {
        let wrong = || NodeError("a message with another key".into());
        let (nonce, text) = sealed.split_at_checked(NONCE).ok_or_else(wrong)?;
        let cipher = XChaCha20Poly1305::new(&self.key.into());
        let payload = Payload {
            msg: text,
            aad: about,
        };
        cipher
            .decrypt(XNonce::from_slice(nonce), payload)
            .map_err(|_| wrong())
    }
}

fn send(stream: &mut TcpStream, bytes: &[u8]) -> Result<(), NodeError> {
    let length = u32::try_from(bytes.len()).map_err(failed)?;
    stream.write_all(&length.to_be_bytes()).map_err(failed)?;
    stream.write_all(bytes).map_err(failed)
}

/// A timeout of the socket holds for one read, so a slow sender is counted
/// over all of them.
fn receive(stream: &mut TcpStream) -> Result<Vec<u8>, NodeError> {
    let until = Instant::now() + WAIT;
    let mut fill = |bytes: &mut [u8]| {
        let mut at = 0;
        while at < bytes.len() {
            let left = until.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(failed("too slow"));
            }
            stream.set_read_timeout(Some(left)).map_err(failed)?;
            match stream.read(&mut bytes[at..]).map_err(failed)? {
                0 => return Err(failed("the other side hung up")),
                got => at += got,
            }
        }
        Ok(())
    };
    let mut length = [0; 4];
    fill(&mut length)?;
    let length = u32::from_be_bytes(length) as usize;
    if length > MOST {
        return Err(failed("a message that is too long"));
    }
    let mut bytes = vec![0; length];
    fill(&mut bytes)?;
    Ok(bytes)
}

/// Sends everything the computer does not have yet, and returns how many
/// texts that were.
pub fn push(node: &Node, peer: &str, pairing: &Pairing) -> Result<usize, NodeError> {
    let mut sent = 0;
    loop {
        let batch = node.outbox(peer)?;
        let many = batch["texts"].as_array().map_or(0, Vec::len);
        if many == 0 {
            return Ok(sent);
        }
        let mut addresses = pairing.address.to_socket_addrs().map_err(failed)?;
        let address = addresses.next().ok_or_else(|| failed("no such address"))?;
        let mut stream = TcpStream::connect_timeout(&address, WAIT).map_err(failed)?;
        stream.set_write_timeout(Some(WAIT)).map_err(failed)?;
        let asked = pairing.seal(batch.to_string().as_bytes(), ASKS)?;
        send(&mut stream, &asked)?;
        // Sealed for this question, so no old answer passes for it.
        let answer = pairing.open(&receive(&mut stream)?, &asked[..NONCE])?;
        let answer: Value = serde_json::from_slice(&answer).map_err(failed)?;
        if let Some(why) = answer["error"].as_str() {
            return Err(failed(why));
        }
        let upto = answer["upto"].as_i64();
        if upto.is_none() || upto != batch["upto"].as_i64() {
            return Err(failed("the computer did not confirm what it got"));
        }
        node.confirm(peer, upto.unwrap_or_default())?;
        sent += many;
    }
}

fn answer(node: &Node, pairing: &Pairing, stream: &mut TcpStream) -> Result<Value, NodeError> {
    stream.set_write_timeout(Some(WAIT)).map_err(failed)?;
    let asked = receive(stream)?;
    // Whoever lacks the key hears nothing.
    let batch = pairing.open(&asked, ASKS)?;
    let batch: Value = serde_json::from_slice(&batch).map_err(failed)?;
    let done = node
        .receive(&batch)
        .unwrap_or_else(|e| json!({ "error": e.to_string() }));
    let sealed = pairing.seal(done.to_string().as_bytes(), &asked[..NONCE])?;
    send(stream, &sealed)?;
    Ok(done)
}

/// Answers until the process ends. `tell` hears what happened.
pub fn serve(node: Arc<Node>, pairing: Pairing, listener: &TcpListener, tell: fn(&str)) {
    let callers = Arc::new(AtomicUsize::new(0));
    for stream in listener.incoming() {
        let Ok(mut stream) = stream else {
            std::thread::sleep(Duration::from_millis(100));
            continue;
        };
        if callers.fetch_add(1, Ordering::SeqCst) >= MOST_CALLERS {
            callers.fetch_sub(1, Ordering::SeqCst);
            continue;
        }
        let (node, pairing, callers) = (node.clone(), pairing.clone(), callers.clone());
        std::thread::spawn(move || {
            match answer(&node, &pairing, &mut stream) {
                Ok(done) if done["error"].is_null() => {
                    tell(&format!("stored {} new summaries", done["stored"]));
                }
                Ok(done) => tell(&format!("refused a batch: {}", done["error"])),
                Err(e) => tell(&format!("ignored a caller: {e}")),
            }
            callers.fetch_sub(1, Ordering::SeqCst);
        });
    }
}
