//! Signing in to a Cymatix account, which only add-ons need that ask for one
//! (`plugins/account.py`).
//!
//! The service gives a short code, the user approves it in the browser, and
//! the launcher asks until it gets a token. The token is only in the keyring
//! of the system, and goes only to the service that gave it.

use std::io::Read;
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use reqwest::blocking::{Client, RequestBuilder, Response};
use reqwest::Url;
use serde_json::{json, Value};

pub const DEFAULT_SERVICE: &str = "https://cymatix.tech";
/// All that is ever in the keyring.
pub const KEYS: [&str; 3] = [TOKEN, EMAIL, ORIGIN];
const TOKEN: &str = "account-token";
const EMAIL: &str = "account-email";
/// The service that gave the token. Without it that is the usual one.
const ORIGIN: &str = "account-origin";
const CLIENT_NAME: &str = "Cymatix desktop";
const PATIENCE: Duration = Duration::from_secs(15);
const LONGEST_ANSWER: u64 = 1 << 20;
/// Windows keeps no more than 1,280 characters in one entry.
const LONGEST_TOKEN: usize = 1200;
const LONGEST_EMAIL: usize = 254;

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(PoisonError::into_inner)
}

// -- Where secrets are ---------------------------------------------------------

/// A keyring. An error is for the user, and says that there is none.
pub trait Safe: Send + Sync {
    fn get(&self, key: &str) -> Result<Option<String>, String>;
    fn set(&self, key: &str, value: &str) -> Result<(), String>;
    fn delete(&self, key: &str) -> Result<(), String>;
}

/// The keyring of the system, under the names the Python version uses.
pub struct Keyring {
    /// `cymatix`
    pub service: String,
    /// `CYMATIX_NO_KEYRING=1`: leave it alone.
    pub is_off: bool,
}

impl Keyring {
    /// Where an entry can be. Python puts the last one it wrote under the
    /// name of the service on Windows, and moves the others.
    fn entries(&self, key: &str) -> Result<Vec<keyring::Entry>, String> {
        if self.is_off {
            return Err("CYMATIX_NO_KEYRING is set, so you cannot sign in.".into());
        }
        let service = self.service.as_str();
        if !cfg!(windows) {
            let entry = keyring::Entry::new(service, key).map_err(|e| no_keyring(&e))?;
            return Ok(vec![entry]);
        }
        let own = format!("{key}@{service}");
        let entries = [own.as_str(), service]
            .map(|target| keyring::Entry::new_with_target(target, service, key));
        let entries: Result<Vec<_>, _> = entries.into_iter().collect();
        let mut entries = entries.map_err(|e| no_keyring(&e))?;
        // The second place is shared, so it can hold another key.
        let is_it = |entry: &keyring::Entry| {
            let about = entry.get_attributes();
            about.is_ok_and(|about| about.get("username").is_some_and(|name| name == key))
        };
        if !is_it(&entries[1]) {
            entries.pop();
        }
        Ok(entries)
    }
}

fn no_keyring(e: &keyring::Error) -> String {
    log::warn!("the keyring cannot be used: {e}");
    "No usable keyring was found, so you cannot sign in. Cymatix keeps the account token only in \
     the keyring of the system. On Linux install and unlock one, for example gnome-keyring or \
     KeePassXC."
        .into()
}

impl Safe for Keyring {
    fn get(&self, key: &str) -> Result<Option<String>, String> {
        for entry in self.entries(key)? {
            match entry.get_password() {
                Ok(value) => return Ok(Some(value)),
                Err(keyring::Error::NoEntry) => {}
                Err(e) => return Err(no_keyring(&e)),
            }
        }
        Ok(None)
    }

    fn set(&self, key: &str, value: &str) -> Result<(), String> {
        let entries = self.entries(key)?;
        entries[0].set_password(value).map_err(|e| no_keyring(&e))?;
        // Python would find the old one first.
        for other in &entries[1..] {
            let _ = other.delete_credential();
        }
        Ok(())
    }

    fn delete(&self, key: &str) -> Result<(), String> {
        for entry in self.entries(key)? {
            match entry.delete_credential() {
                Ok(()) | Err(keyring::Error::NoEntry) => {}
                Err(e) => return Err(no_keyring(&e)),
            }
        }
        Ok(())
    }
}

// -- Addresses -----------------------------------------------------------------

/// `[plugins] account_base` as an origin, `https` unless it is this computer.
pub fn base_url(text: &str) -> Result<String, String> {
    let url = Url::parse(text).map_err(|e| format!("account_base is no address: {e}"))?;
    let host = url.host_str().unwrap_or_default();
    if host.is_empty() || text.contains('@') {
        return Err("account_base must name a host and carry no user info".into());
    }
    if url.path() != "/" || url.query().is_some() || url.fragment().is_some() {
        return Err("account_base must be a bare origin such as https://cymatix.tech".into());
    }
    let is_here = ["localhost", "127.0.0.1", "[::1]"].contains(&host);
    match url.scheme() {
        "https" => {}
        "http" if is_here => {}
        _ => return Err("account_base must use https (plain http only to localhost)".into()),
    }
    Ok(url.origin().ascii_serialization())
}

/// The page to sign in at opens in the browser, so it must be one of the
/// service.
fn is_page_of(base: &str, url: &str) -> bool {
    let is_odd = |c: char| c == '\\' || c == '@' || c.is_control() || c.is_whitespace();
    let origin = Url::parse(url).map(|url| url.origin().ascii_serialization());
    !url.contains(is_odd) && origin.is_ok_and(|origin| origin == base)
}

/// Asks the service. It is never led to another one.
pub fn client(base: &str) -> Client {
    let plain = || {
        Client::builder()
            .timeout(PATIENCE)
            .redirect(reqwest::redirect::Policy::none())
    };
    // No proxy leads back to this computer.
    let client = match base.starts_with("https:") {
        // A system without certificates trusts nobody, and says so then.
        true => plain()
            .build()
            .or_else(|_| plain().tls_certs_only([]).build()),
        false => plain().no_proxy().tls_certs_only([]).build(),
    };
    client.expect("a client with plain settings")
}

/// The answer as JSON, `null` if it is none.
pub fn json_of(answer: Response) -> Value {
    let mut text = Vec::new();
    let read = answer.take(LONGEST_ANSWER).read_to_end(&mut text);
    read.ok()
        .and_then(|_| serde_json::from_slice(&text).ok())
        .unwrap_or_default()
}

/// What went wrong on the way, without addresses.
pub fn way(e: &reqwest::Error) -> &'static str {
    match e {
        e if e.is_timeout() => "it took too long",
        e if e.is_connect() => "no connection",
        _ => "the connection broke off",
    }
}

// -- The account ---------------------------------------------------------------

/// Why signing in or out did not work, for the user.
#[derive(Debug)]
pub enum Trouble {
    NoKeyring(String),
    Service(String),
}

struct Pending {
    id: u64,
    code: String,
    url: String,
    /// Never leaves the launcher.
    token: String,
    until: Instant,
    pause: Duration,
    asked: Option<Instant>,
}

pub struct Account {
    base: String,
    http: Client,
    safe: Box<dyn Safe>,
    pending: Mutex<(u64, Option<Pending>)>,
    /// A token and where it is from are read and changed together.
    keeping: Mutex<()>,
}

impl Account {
    pub fn new(base: String, safe: Box<dyn Safe>) -> Self {
        Self {
            http: client(&base),
            base,
            safe,
            pending: Mutex::default(),
            keeping: Mutex::default(),
        }
    }

    fn post(&self, path: &str, body: &Value) -> RequestBuilder {
        let request = self.http.post(format!("{}{path}", self.base));
        let request = request.header("Content-Type", "application/json");
        request.body(body.to_string())
    }

    /// The token, if this service gave it.
    fn own_token(&self) -> Result<Option<String>, String> {
        let _pair = held(&self.keeping);
        let Some(token) = self.safe.get(TOKEN)?.filter(|token| !token.is_empty()) else {
            return Ok(None);
        };
        let origin = self.safe.get(ORIGIN)?;
        let is_ours = origin.as_deref().unwrap_or(DEFAULT_SERVICE) == self.base;
        Ok(is_ours.then_some(token))
    }

    /// `None` for nobody, also when the keyring cannot be used.
    pub fn token(&self) -> Option<String> {
        self.own_token().unwrap_or_default()
    }

    /// What is waited for, unless it took too long.
    fn waiting(&self) -> MutexGuard<'_, (u64, Option<Pending>)> {
        let mut now = held(&self.pending);
        let is_over = |one: &mut Pending| Instant::now() >= one.until;
        now.1.take_if(is_over);
        now
    }

    pub fn status(&self) -> Value {
        let found = self.own_token().and_then(|token| match token {
            Some(_) => Ok((true, self.safe.get(EMAIL)?)),
            None => Ok((false, None)),
        });
        let (is_in, email, problem) = match found {
            Ok((is_in, email)) => (is_in, email, None),
            Err(problem) => (false, None, Some(problem)),
        };
        let pending = self.waiting().1.as_ref().map(|one| {
            let left = one.until.saturating_duration_since(Instant::now());
            json!({"userCode": one.code, "verifyUrl": one.url, "expiresIn": left.as_secs()})
        });
        json!({
            "signed_in": is_in,
            "email": email,
            "keyring": problem.is_none(),
            "keyring_error": problem,
            "pending": pending,
        })
    }

    pub fn start(&self) -> Result<Value, Trouble> {
        // Without a keyring the token would have no place: nobody is asked.
        self.safe.get(TOKEN).map_err(Trouble::NoKeyring)?;
        let failed = |why: String| Trouble::Service(why);
        let odd = || failed("the account service returned an unexpected response".into());
        let asked = self.post("/api/app/signin/start", &json!({"clientName": CLIENT_NAME}));
        let answer = asked.send().map_err(|e| {
            let why = way(&e);
            failed(format!(
                "could not reach the Cymatix account service ({why})"
            ))
        })?;
        let status = answer.status().as_u16();
        if ![200, 201].contains(&status) {
            return Err(failed(format!("sign-in could not start (HTTP {status})")));
        }
        let answer = json_of(answer);
        let text = |name: &str| answer[name].as_str().map(String::from).ok_or_else(odd);
        let (code, url, token) = (text("userCode")?, text("verifyUrl")?, text("pollToken")?);
        if !is_page_of(&self.base, &url) {
            let why = "the account service returned an untrusted sign-in URL";
            return Err(failed(why.into()));
        }
        // A day is longer than anybody waits.
        let left = answer["expiresIn"].as_u64().unwrap_or(600).clamp(1, 86_400);
        let pause = answer["interval"].as_f64().unwrap_or(5.0).clamp(0.0, 60.0);
        let mut now = held(&self.pending);
        now.0 += 1;
        let id = now.0;
        now.1 = Some(Pending {
            id,
            code: code.clone(),
            url: url.clone(),
            token,
            until: Instant::now() + Duration::from_secs(left),
            pause: Duration::from_secs_f64(pause),
            asked: None,
        });
        Ok(json!({"userCode": code, "verifyUrl": url, "expiresIn": left, "interval": pause}))
    }

    /// Asks once whether the user has approved.
    pub fn poll(&self) -> Value {
        let waits = || json!({"status": "pending"});
        let (id, token) = {
            let mut now = self.waiting();
            let Some(one) = &mut now.1 else {
                return json!({"status": "none"});
            };
            // The page can ask more often than the service allows.
            if one.asked.is_some_and(|at| at.elapsed() < one.pause) {
                return waits();
            }
            one.asked = Some(Instant::now());
            (one.id, one.token.clone())
        };
        let answer = self.post("/api/app/signin/poll", &json!({ "pollToken": token }));
        let Ok(answer) = answer.send() else {
            return waits();
        };
        let done = match answer.status().as_u16() {
            404 | 410 => json!({"status": "expired"}),
            500.. => return waits(),
            200 => match json_of(answer) {
                answer if answer["status"] == "pending" => return waits(),
                answer if answer["status"] == "approved" => {
                    // It may have been cancelled meanwhile.
                    let is_wanted = self.waiting().1.as_ref().is_some_and(|one| one.id == id);
                    if !is_wanted {
                        return json!({"status": "none"});
                    }
                    self.approved(&answer)
                }
                answer
                    if ["expired", "denied"]
                        .iter()
                        .any(|is| answer["status"] == *is) =>
                {
                    json!({"status": answer["status"]})
                }
                _ => odd_answer(),
            },
            _ => odd_answer(),
        };
        let mut now = held(&self.pending);
        now.1.take_if(|one| one.id == id);
        done
    }

    fn approved(&self, answer: &Value) -> Value {
        // It is sent in a header, and a keyring has little room.
        let is_token = |token: &&str| {
            (1..=LONGEST_TOKEN).contains(&token.len())
                && token.bytes().all(|b| b.is_ascii_graphic())
        };
        let Some(token) = answer["token"].as_str().filter(is_token) else {
            return odd_answer();
        };
        let email = answer["account"]["email"].as_str();
        let email = email.filter(|email| (1..=LONGEST_EMAIL).contains(&email.len()));
        let _pair = held(&self.keeping);
        // The old token goes first and the new one comes last. Whatever fails
        // in between, none is there with the origin of another.
        let kept = self.safe.delete(TOKEN).and_then(|()| {
            self.safe.set(ORIGIN, &self.base)?;
            match email {
                Some(email) => self.safe.set(EMAIL, email),
                None => self.safe.delete(EMAIL),
            }?;
            self.safe.set(TOKEN, token)
        });
        match kept {
            Ok(()) => {
                log::info!("signed in to the Cymatix account service");
                json!({"status": "approved", "email": email})
            }
            Err(why) => json!({"status": "error", "message": why}),
        }
    }

    pub fn cancel(&self) {
        held(&self.pending).1 = None;
    }

    /// Drops the token, for example one the service does not know any more.
    pub fn forget(&self) -> Result<(), String> {
        let _pair = held(&self.keeping);
        KEYS.iter().try_for_each(|key| self.safe.delete(key))
    }

    pub fn sign_out(&self) -> Result<Value, Trouble> {
        self.cancel();
        let remote = match self.own_token().map_err(Trouble::NoKeyring)? {
            None => "skipped",
            Some(token) => {
                let asked = self.post("/api/app/signout", &json!({}));
                match is_ended(asked.bearer_auth(token)) {
                    true => "ok",
                    false => "failed",
                }
            }
        };
        self.forget().map_err(Trouble::NoKeyring)?;
        Ok(json!({"ok": true, "remote": remote}))
    }
}

/// Whether the service has ended a session, or did not know it any more.
fn is_ended(asked: RequestBuilder) -> bool {
    let status = asked.send().map(|answer| answer.status().as_u16());
    status.is_ok_and(|status| [200, 204, 401].contains(&status))
}

/// Asks the service that gave the token in this keyring to end the session,
/// whatever service the settings name. `false` when it did not.
pub fn end_session(safe: &dyn Safe) -> Result<bool, String> {
    let Some(token) = safe.get(TOKEN)?.filter(|token| !token.is_empty()) else {
        return Ok(true);
    };
    let origin = safe.get(ORIGIN)?;
    let base = base_url(origin.as_deref().unwrap_or(DEFAULT_SERVICE))?;
    let asked = client(&base).post(format!("{base}/api/app/signout"));
    let asked = asked.header("Content-Type", "application/json").body("{}");
    Ok(is_ended(asked.bearer_auth(token)))
}

fn odd_answer() -> Value {
    let why = "the account service returned an unexpected response";
    json!({"status": "error", "message": why})
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Uses the real keyring under a name of its own. For machines that are
    /// thrown away: CI runs it with `--ignored`.
    #[test]
    #[ignore = "it uses the keyring of this computer"]
    fn the_keyring_of_the_system_keeps_a_secret() {
        let safe = Keyring {
            service: "cymatix-selftest".into(),
            is_off: false,
        };
        match safe.get("a") {
            Err(why) => {
                // A server without a desktop has none.
                assert_eq!(std::env::consts::OS, "linux", "{why}");
                assert!(why.contains("gnome-keyring"), "{why}");
                assert!(safe.set("a", "x").is_err());
            }
            Ok(found) => {
                assert_eq!(found, None);
                for (key, value) in [("a", "one"), ("b", "zwei \u{fc}"), ("a", "three")] {
                    safe.set(key, value).unwrap();
                    assert_eq!(safe.get(key).unwrap().as_deref(), Some(value));
                }
                assert_eq!(safe.get("b").unwrap().as_deref(), Some("zwei \u{fc}"));
                for key in ["a", "b", "b"] {
                    safe.delete(key).unwrap();
                    assert_eq!(safe.get(key).unwrap(), None);
                }
            }
        }
    }

    #[test]
    fn a_session_is_ended_where_it_began() {
        use std::io::{BufRead, BufReader, Write};
        struct Held(String);
        impl Safe for Held {
            fn get(&self, key: &str) -> Result<Option<String>, String> {
                Ok(match key {
                    TOKEN => Some("t0k".into()),
                    ORIGIN => Some(self.0.clone()),
                    _ => None,
                })
            }
            fn set(&self, _: &str, _: &str) -> Result<(), String> {
                Ok(())
            }
            fn delete(&self, _: &str) -> Result<(), String> {
                Ok(())
            }
        }
        let service = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", service.local_addr().unwrap());
        for (status, ended) in [(204, true), (401, true), (500, false)] {
            let asked = std::thread::scope(|scope| {
                let asked = scope.spawn(|| {
                    let mut stream = service.accept().unwrap().0;
                    let lines = BufReader::new(stream.try_clone().unwrap()).lines();
                    let lines = lines.map(|line| line.unwrap().to_lowercase());
                    let lines: Vec<String> = lines.take_while(|line| !line.is_empty()).collect();
                    write!(stream, "HTTP/1.1 {status} x\r\nContent-Length: 0\r\n\r\n").unwrap();
                    lines
                });
                assert_eq!(end_session(&Held(base.clone())), Ok(ended));
                asked.join().unwrap()
            });
            assert!(asked[0].starts_with("post /api/app/signout "));
            assert!(asked.contains(&"authorization: bearer t0k".into()));
        }
        // It goes to no other place, and not in the clear.
        assert!(end_session(&Held("http://example.org".into())).is_err());
    }

    #[test]
    fn a_keyring_can_be_left_alone() {
        let safe = Keyring {
            service: "cymatix-selftest".into(),
            is_off: true,
        };
        assert!(safe.get("a").unwrap_err().contains("CYMATIX_NO_KEYRING"));
        assert!(safe.set("a", "x").is_err() && safe.delete("a").is_err());
    }
}
