//! Who may ask, how often, and from where (`server/security.py`).
//!
//! From the outside in: the name the server was called by, the web page the
//! request comes from, then its size, the caller, and how much they ask.

use std::collections::{HashMap, VecDeque};
use std::net::{IpAddr, SocketAddr};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use axum::extract::{ConnectInfo, Request, State};
use axum::http::{header, HeaderMap, HeaderName, HeaderValue, Method, StatusCode};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};
use cymatix_core::config::Config;
use cymatix_core::registry::random_id;

use crate::routes::about::same_bytes;
use crate::routes::{error, is_from_a_local_page, names_this_computer};
use crate::ServerError;

/// A caller who proved who they are. Handlers find it in the request.
#[derive(Debug, Clone)]
pub(crate) struct Principal {
    pub subject: String,
    pub org: Option<String>,
}

impl Principal {
    /// The session as the store knows it: two callers may use one name for it.
    pub fn session(&self, named: &str) -> String {
        let org = self.org.as_deref().unwrap_or("default");
        format!("{org}:{}:{named}", self.subject)
    }
}

pub(crate) struct Protections {
    needs_sign_in: bool,
    admin_token: String,
    max_bytes: Option<u64>,
    asked: Option<Limiter>,
    /// Requests without a valid sign-in, by address.
    failed: Option<Limiter>,
    trusts_proxy: bool,
    hosts: Vec<String>,
    origins: Vec<String>,
    is_local: bool,
}

impl Protections {
    /// Refuses settings that would only look like a protection.
    pub fn new(config: &Config, address: IpAddr) -> Result<Self, ServerError> {
        let s = &config.server;
        let refuse = |text: &str| Err(ServerError(text.into()));
        if s.require_auth && s.admin_token.is_empty() {
            log::warn!("[server] require_auth is on without an admin_token: nobody can sign in");
        }
        if !address.is_loopback() && (!s.require_auth || s.admin_token.is_empty()) {
            return refuse(
                "without sign-in this server only serves a loopback address such as 127.0.0.1; \
                 set [server] require_auth and admin_token to serve other computers",
            );
        }
        if s.require_auth && s.cors_allowed_origins.iter().any(|o| o == "*") {
            return refuse("cors_allowed_origins = [\"*\"] cannot go with require_auth = true");
        }
        let is_pattern = |host: &String| match host.strip_prefix('*') {
            Some(rest) => rest.is_empty() || (rest.starts_with('.') && !rest.contains('*')),
            None => !host.contains('*'),
        };
        if !s.trusted_hosts.iter().all(is_pattern) {
            return refuse("[server] trusted_hosts: a wildcard must look like \"*.example.com\"");
        }
        let limiter = || (s.rate_limit_rpm > 0).then(|| Limiter::new(s.rate_limit_rpm as usize));
        Ok(Self {
            needs_sign_in: s.require_auth,
            admin_token: s.admin_token.clone(),
            max_bytes: u64::try_from(s.max_request_bytes).ok().filter(|n| *n > 0),
            asked: limiter(),
            failed: limiter(),
            trusts_proxy: s.trust_proxy_headers,
            hosts: s.trusted_hosts.clone(),
            origins: s.cors_allowed_origins.clone(),
            is_local: address.is_loopback(),
        })
    }

    /// Whether who is asking can change what they may see.
    pub fn controls_access(&self) -> bool {
        self.needs_sign_in
    }

    fn sign_in(&self, headers: &HeaderMap) -> Option<Principal> {
        let given = headers.get(header::AUTHORIZATION)?.as_bytes();
        let wanted = format!("Bearer {}", self.admin_token);
        let is_admin = !self.admin_token.is_empty() && same_bytes(given, wanted.as_bytes());
        is_admin.then(|| Principal {
            subject: "admin_token".into(),
            org: None,
        })
    }

    /// The address to count by. Only a proxy on this computer is believed,
    /// and only the last address, which is the one it saw itself: the client
    /// can send any others, and whole lines of them.
    fn address(&self, headers: &HeaderMap, peer: IpAddr) -> IpAddr {
        if !self.trusts_proxy || !peer.is_loopback() {
            return peer;
        }
        let line = headers.get_all("x-forwarded-for").iter().next_back();
        let last = line.and_then(|line| line.to_str().ok()?.rsplit(',').next());
        let named = last.and_then(|last| last.trim().parse().ok());
        named.unwrap_or(peer)
    }

    /// The caller, if they gave a valid sign-in, or the answer that refuses.
    #[allow(clippy::result_large_err)]
    fn check(&self, request: &Request, peer: IpAddr) -> Result<Option<Principal>, Response> {
        let headers = request.headers();
        let length = headers.get(header::CONTENT_LENGTH);
        let length = length.and_then(|v| v.to_str().ok()?.parse::<u64>().ok());
        if length > self.max_bytes && self.max_bytes.is_some() {
            let text = "Request body too large";
            return Err(error(StatusCode::PAYLOAD_TOO_LARGE, text));
        }
        let is_health = is_health(request.uri().path());
        let address = format!("ip:{}", self.address(headers, peer));
        // Health tells a right token from a wrong one, so a request that
        // brings one counts there as anywhere else.
        let brings_token = self.needs_sign_in && headers.contains_key(header::AUTHORIZATION);
        let failed = self.failed.as_ref();
        let failed = failed.filter(|_| !is_health || brings_token);
        if let Some(wait) = failed.and_then(|failed| failed.wait(&address)) {
            return Err(too_many(wait));
        }
        let principal = self.needs_sign_in.then(|| self.sign_in(headers)).flatten();
        if self.needs_sign_in && principal.is_none() {
            if let Some(failed) = failed {
                let _ = failed.count(&address);
            }
        }
        if let Some(asked) = self.asked.as_ref().filter(|_| !is_health) {
            let who = principal.as_ref().map(|p| format!("sub:{}", p.subject));
            asked.count(&who.unwrap_or(address)).map_err(too_many)?;
        }
        if self.needs_sign_in && principal.is_none() && !is_health {
            let mut refused = error(StatusCode::UNAUTHORIZED, "Authentication required");
            let how = HeaderValue::from_static("Bearer");
            refused.headers_mut().insert(header::WWW_AUTHENTICATE, how);
            return Err(refused);
        }
        Ok(principal)
    }

    fn knows_host(&self, name: &str) -> bool {
        self.hosts
            .iter()
            .any(|known| match known.strip_prefix('*') {
                Some(end) => name.ends_with(end),
                None => name == known,
            })
    }

    fn allows_origin(&self, origin: &HeaderValue) -> bool {
        self.origins
            .iter()
            .any(|o| o == "*" || o.as_bytes() == origin.as_bytes())
    }
}

fn is_health(path: &str) -> bool {
    let mut parts = path.split('/').filter(|part| !part.is_empty());
    (parts.next(), parts.next()) == (Some("health"), None)
}

fn too_many(wait: u64) -> Response {
    let mut refused = error(StatusCode::TOO_MANY_REQUESTS, "Rate limit exceeded");
    refused
        .headers_mut()
        .insert(header::RETRY_AFTER, wait.into());
    refused
}

fn plain(status: StatusCode, text: String) -> Response {
    (status, text).into_response()
}

/// Every request passes here first.
pub(crate) async fn guard(
    State(protections): State<Arc<Protections>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    mut request: Request,
    next: Next,
) -> Response {
    let p = &*protections;
    if let Some(refused) = refuse_name(p, &request) {
        return refused;
    }
    let origin = request.headers().get(header::ORIGIN).cloned();
    if let Some(origin) = origin.as_ref().filter(|_| !p.origins.is_empty()) {
        if let Some(answer) = preflight(p, origin, &request) {
            return answer;
        }
    }
    let is_welcome = is_from_a_local_page(request.headers())
        || origin
            .as_ref()
            .is_some_and(|origin| p.allows_origin(origin));
    if !is_welcome {
        return error(StatusCode::FORBIDDEN, "Invalid origin");
    }

    let id = request_id(request.headers());
    let mut answer = match p.check(&request, peer.ip()) {
        Err(refused) => refused,
        Ok(principal) => {
            if let Some(principal) = principal {
                request.extensions_mut().insert(principal);
            }
            next.run(request).await
        }
    };
    if let Some(id) = id {
        answer.headers_mut().entry("x-request-id").or_insert(id);
    }
    if let Some(origin) = origin.filter(|_| !p.origins.is_empty()) {
        share(p, &origin, answer.headers_mut());
    }
    answer
}

/// A web page can give its own name this computer's address, and would then
/// be allowed to read answers; its name still shows as the host. Who serves
/// other computers has sign-in instead.
fn refuse_name(p: &Protections, request: &Request) -> Option<Response> {
    if p.hosts.is_empty() {
        let is_fine = !p.is_local || names_this_computer(request.headers());
        return (!is_fine).then(|| error(StatusCode::BAD_REQUEST, "Invalid host header"));
    }
    let host = request.headers().get(header::HOST);
    let host = host.and_then(|v| v.to_str().ok()).unwrap_or_default();
    let name = host.split(':').next().unwrap_or_default();
    if p.knows_host(name) {
        return None;
    }
    let www = format!("www.{name}");
    if p.hosts.contains(&www) {
        let rest = request.uri().path_and_query().map_or("/", |r| r.as_str());
        let to = HeaderValue::from_str(&format!("http://www.{host}{rest}")).ok()?;
        let headers = [(header::LOCATION, to)];
        return Some((StatusCode::TEMPORARY_REDIRECT, headers).into_response());
    }
    Some(plain(StatusCode::BAD_REQUEST, "Invalid host header".into()))
}

const METHODS: [&str; 7] = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"];

/// What a browser asks before it sends a page's request.
fn preflight(p: &Protections, origin: &HeaderValue, request: &Request) -> Option<Response> {
    let headers = request.headers();
    let method = headers.get(header::ACCESS_CONTROL_REQUEST_METHOD)?;
    if request.method() != Method::OPTIONS {
        return None;
    }
    let mut problems = Vec::new();
    if !p.allows_origin(origin) {
        problems.push("origin");
    }
    if !METHODS.iter().any(|m| m.as_bytes() == method.as_bytes()) {
        problems.push("method");
    }
    if headers.contains_key("access-control-request-private-network") {
        problems.push("private-network");
    }
    let mut answer = match problems.is_empty() {
        true => plain(StatusCode::OK, "OK".into()),
        false => {
            let text = format!("Disallowed CORS {}", problems.join(", "));
            plain(StatusCode::BAD_REQUEST, text)
        }
    };
    let told = answer.headers_mut();
    if p.origins.iter().any(|o| o == "*") {
        told.insert(
            header::ACCESS_CONTROL_ALLOW_ORIGIN,
            HeaderValue::from_static("*"),
        );
    } else {
        told.insert(header::VARY, HeaderValue::from_static("Origin"));
        let yes = HeaderValue::from_static("true");
        told.insert(header::ACCESS_CONTROL_ALLOW_CREDENTIALS, yes);
        if p.allows_origin(origin) {
            told.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin.clone());
        }
    }
    let methods = HeaderValue::from_str(&METHODS.join(", ")).expect("plain text");
    told.insert(header::ACCESS_CONTROL_ALLOW_METHODS, methods);
    told.insert(
        header::ACCESS_CONTROL_MAX_AGE,
        HeaderValue::from_static("600"),
    );
    if let Some(asked) = headers.get(header::ACCESS_CONTROL_REQUEST_HEADERS) {
        told.insert(header::ACCESS_CONTROL_ALLOW_HEADERS, asked.clone());
    }
    Some(answer)
}

/// Lets the page read the answer.
fn share(p: &Protections, origin: &HeaderValue, headers: &mut HeaderMap) {
    if p.origins.iter().any(|o| o == "*") {
        let any = HeaderValue::from_static("*");
        headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, any);
        return;
    }
    let yes = HeaderValue::from_static("true");
    headers.insert(header::ACCESS_CONTROL_ALLOW_CREDENTIALS, yes);
    if p.allows_origin(origin) {
        headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin.clone());
        headers.append(header::VARY, HeaderValue::from_static("Origin"));
    }
}

/// The caller's own, so that both sides can find a request in their logs.
fn request_id(headers: &HeaderMap) -> Option<HeaderValue> {
    let given = headers.get(HeaderName::from_static("x-request-id"));
    let given = given.and_then(|v| v.to_str().ok()).map(str::trim);
    let is_plain = |id: &&str| {
        let is_known = |b: u8| b.is_ascii_alphanumeric() || b"._-".contains(&b);
        (1..=128).contains(&id.len()) && id.bytes().all(is_known)
    };
    match given.filter(is_plain) {
        Some(id) => HeaderValue::from_str(id).ok(),
        None => HeaderValue::from_str(&random_id().ok()?).ok(),
    }
}

const WINDOW: Duration = Duration::from_secs(60);
const MOST_CALLERS: usize = 10_000;

/// So many requests in any sixty seconds, counted for each caller.
struct Limiter {
    allowed: usize,
    callers: Mutex<HashMap<String, VecDeque<Instant>>>,
}

impl Limiter {
    fn new(allowed: usize) -> Self {
        Self {
            allowed,
            callers: Mutex::default(),
        }
    }

    /// Seconds until this caller may ask again, if they may not now.
    fn wait(&self, caller: &str) -> Option<u64> {
        let mut callers = self.callers.lock().unwrap_or_else(PoisonError::into_inner);
        self.left(callers.get_mut(caller)?, Instant::now())
    }

    fn left(&self, times: &mut VecDeque<Instant>, now: Instant) -> Option<u64> {
        while times
            .front()
            .is_some_and(|at| now.duration_since(*at) >= WINDOW)
        {
            times.pop_front();
        }
        let first = times.front().filter(|_| times.len() >= self.allowed)?;
        Some((WINDOW - now.duration_since(*first)).as_secs() + 1)
    }

    /// Counts a request, unless there were too many.
    fn count(&self, caller: &str) -> Result<(), u64> {
        let now = Instant::now();
        let mut callers = self.callers.lock().unwrap_or_else(PoisonError::into_inner);
        if !callers.contains_key(caller) && callers.len() > 1024 {
            let is_recent = |at: &Instant| now.duration_since(*at) < WINDOW;
            callers.retain(|_, times| times.back().is_some_and(is_recent));
            while callers.len() >= MOST_CALLERS {
                // Whoever asked longest ago; an address costs an attacker little.
                let oldest = callers
                    .iter()
                    .min_by_key(|(_, times)| times.back().copied());
                let Some(oldest) = oldest.map(|(name, _)| name.clone()) else {
                    break;
                };
                callers.remove(&oldest);
            }
        }
        let times = callers.entry(caller.to_string()).or_default();
        match self.left(times, now) {
            Some(wait) => Err(wait),
            None => {
                times.push_back(now);
                Ok(())
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_window_slides() {
        let limiter = Limiter::new(2);
        assert_eq!((limiter.count("a"), limiter.count("a")), (Ok(()), Ok(())));
        assert!(limiter.count("a").unwrap_err() > 58);
        assert!(limiter.wait("a").is_some());
        assert_eq!(limiter.count("b"), Ok(()));
        let long_ago = Instant::now().checked_sub(WINDOW).unwrap();
        limiter.callers.lock().unwrap().get_mut("a").unwrap()[0] = long_ago;
        assert_eq!(limiter.count("a"), Ok(()));
        assert!(limiter.count("a").is_err());
    }

    #[test]
    fn many_addresses_do_not_fill_the_memory() {
        let limiter = Limiter::new(1);
        for n in 0..MOST_CALLERS + 50 {
            let _ = limiter.count(&n.to_string());
        }
        assert!(limiter.callers.lock().unwrap().len() <= MOST_CALLERS);
        assert!(limiter.wait(&(MOST_CALLERS + 49).to_string()).is_some());
    }
}
