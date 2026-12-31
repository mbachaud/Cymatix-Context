//! Who is asking: over HTTP the caller's own headers, then the environment
//! this program was started with.

use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use axum::http::{header, HeaderMap, HeaderValue};
use cymatix_core::party;

use crate::{Env, ServerError};

const DEFAULT_URL: &str = "http://127.0.0.1:11437";
const CALLER_CLASSES: [&str; 3] = ["frontier", "generic", "small_moe"];

/// What the environment says, read once at the start.
pub struct Settings {
    /// The Cymatix server, without a slash at the end.
    pub url: String,
    pub timeout: Duration,
    /// The name of this program among the sessions. Several chats can share
    /// it, today or later.
    pub handle: String,
    /// What this run of the program was sent is not sent to it twice. No
    /// other run has the same, so no chat is pointed to what another one got.
    pub session: String,
    pub caller_class: String,
    /// Sent to the server, which may guard some addresses.
    pub api_token: Option<String>,
    /// Calls over HTTP carry the caller's own sign-in to the server instead.
    pub forwards_sign_in: bool,
    pub agent: Option<String>,
    pub party: Option<String>,
    pub org: Option<String>,
    pub user: Option<String>,
    pub agent_kind: Option<String>,
    pub host: Option<String>,
    /// The program around this one, and how that is known.
    pub ide: (Option<String>, &'static str),
}

impl Settings {
    pub fn new(url: Option<&str>, env: Env<'_>) -> Result<Self, ServerError> {
        // A host whose setting was left blank passes an empty text, or the
        // name of the setting as it stands in its file: `${user_config.user}`.
        let is_blank = |v: &str| v.is_empty() || (v.starts_with("${") && v.ends_with('}'));
        let set = |name: &str| env(name).filter(|v| !is_blank(v.trim()));
        let trimmed = |name: &str| set(name).map(|v| v.trim().to_string());
        let url = url.map(String::from).or_else(|| set("CYMATIX_MCP_URL"));
        let url = url.unwrap_or_else(|| DEFAULT_URL.into());

        let timeout = trimmed("CYMATIX_MCP_TIMEOUT").unwrap_or_else(|| "30".into());
        let seconds = timeout.parse().ok().filter(|s| *s > 0.0);
        let read = seconds.and_then(|s| Duration::try_from_secs_f64(s).ok());
        let timeout = read.ok_or_else(|| {
            ServerError(format!(
                "CYMATIX_MCP_TIMEOUT is '{timeout}', not a number of seconds"
            ))
        })?;

        let class = trimmed("CYMATIX_CALLER_MODEL_CLASS").unwrap_or_else(|| "generic".into());
        if !CALLER_CLASSES.contains(&class.as_str()) {
            return Err(ServerError(format!(
                "Invalid CYMATIX_CALLER_MODEL_CLASS='{class}'; allowed values: {}",
                CALLER_CLASSES.join(", ")
            )));
        }
        let named = set("CYMATIX_MCP_HANDLE");
        let handle = named.clone();
        let handle = handle.unwrap_or_else(|| format!("mcp-{}", std::process::id()));
        Ok(Self {
            url: url.trim().trim_end_matches('/').into(),
            timeout,
            caller_class: class,
            api_token: trimmed("CYMATIX_API_TOKEN").or_else(|| trimmed("CYMATIX_ADMIN_TOKEN")),
            forwards_sign_in: env("CYMATIX_MCP_FORWARD_AUTH").is_some_and(|v| super::is_on(&v)),
            agent: set("CYMATIX_AGENT").or(named),
            session: format!("{handle}@{}", this_run()),
            handle,
            party: party::from_env(env),
            org: set("CYMATIX_ORG"),
            user: set("CYMATIX_USER"),
            agent_kind: set("CYMATIX_AGENT_KIND"),
            host: set("CYMATIX_MCP_HOST"),
            ide: ide(&trimmed),
        })
    }

    /// The party for what has to belong to somebody.
    pub fn party_or_host(&self) -> String {
        let party = self.party.clone().or_else(party::host);
        party.unwrap_or_else(|| "unknown-host".into())
    }
}

/// When this program started and its number: the system gives a number out
/// again, but not at the same moment.
fn this_run() -> String {
    let now = SystemTime::now().duration_since(UNIX_EPOCH);
    let now = now.unwrap_or_default().as_nanos();
    format!("{now:x}-{:x}", std::process::id())
}

/// Only variables the surrounding program sets on purpose count.
fn ide(set: &dyn Fn(&str) -> Option<String>) -> (Option<String>, &'static str) {
    if let Some(host) = set("CYMATIX_MCP_HOST").filter(|host| host != "unknown") {
        return (Some(host), "explicit:CYMATIX_MCP_HOST");
    }
    if set("VSCODE_PID").is_some() {
        return (Some("vscode".into()), "env:VSCODE_PID");
    }
    if set("CURSOR_TRACE_ID").is_some() {
        return (Some("cursor".into()), "env:CURSOR_TRACE_ID");
    }
    (None, "no_match")
}

/// Who one call comes from.
#[derive(Default)]
pub struct Identity {
    pub agent: Option<String>,
    pub user: Option<String>,
    pub party: Option<String>,
    /// The caller is one of many, and shares no session with the others.
    pub is_remote: bool,
    /// The proof of who they are, if they sent one. Only Cymatix judges it.
    pub authorization: Option<HeaderValue>,
}

impl Identity {
    /// From the headers of a call over HTTP. They are labels anybody can
    /// choose, not a proof.
    pub fn from_headers(headers: &HeaderMap) -> Self {
        Self {
            agent: label(headers, "x-cymatix-agent", &AGENT_WARNED),
            user: label(headers, "x-cymatix-user", &USER_WARNED),
            party: label(headers, "x-cymatix-party", &PARTY_WARNED),
            is_remote: true,
            authorization: headers.get(header::AUTHORIZATION).cloned(),
        }
    }

    /// The party that was named, by the caller or by the environment.
    pub fn named_party(&self, settings: &Settings) -> Option<String> {
        let party = self.party.as_deref().and_then(party::name);
        party.or_else(|| settings.party.clone())
    }

    pub fn party_or_host(&self, settings: &Settings) -> String {
        let party = self.named_party(settings);
        party.unwrap_or_else(|| settings.party_or_host())
    }

    /// What an ingest says about who it is from.
    pub fn for_ingest(&self, settings: &Settings) -> Vec<(&'static str, String)> {
        let user = self.user.as_ref().or(settings.user.as_ref());
        let kind = settings.agent_kind.as_ref().or(settings.host.as_ref());
        let named = |text: Option<&String>| party::name(text?);
        let fields = [
            ("org_id", named(settings.org.as_ref())),
            ("party_id", self.named_party(settings)),
            ("participant_handle", named(user)),
            ("agent_handle", self.agent(settings).and_then(party::name)),
            ("agent_kind", named(kind)),
        ];
        let fields = fields.into_iter();
        fields
            .filter_map(|(name, value)| Some((name, value?)))
            .collect()
    }

    pub fn agent<'a>(&'a self, settings: &'a Settings) -> Option<&'a str> {
        self.agent.as_deref().or(settings.agent.as_deref())
    }
}

static AGENT_WARNED: AtomicBool = AtomicBool::new(false);
static USER_WARNED: AtomicBool = AtomicBool::new(false);
static PARTY_WARNED: AtomicBool = AtomicBool::new(false);

/// `None` for a header that is missing, empty or not a plain name; the last
/// is said once.
fn label(headers: &HeaderMap, name: &str, warned: &AtomicBool) -> Option<String> {
    let value = headers.get_all(name).iter().next_back()?;
    let value = value.as_bytes().trim_ascii();
    if value.is_empty() {
        return None;
    }
    let is_plain = |b: &u8| b.is_ascii_alphanumeric() || b"._:@-".contains(b);
    if value.len() > 64 || !value.iter().all(is_plain) {
        if !warned.swap(true, Ordering::Relaxed) {
            log::warn!("ignoring an invalid {name} header");
        }
        return None;
    }
    Some(String::from_utf8_lossy(value).into_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn settings(vars: &[(&str, &str)]) -> Result<Settings, ServerError> {
        let vars: Vec<(String, String)> = vars
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        Settings::new(None, &move |name| {
            let found = vars.iter().find(|(k, _)| k == name);
            found.map(|(_, v)| v.clone())
        })
    }

    #[test]
    fn an_empty_url_variable_uses_the_default() {
        for vars in [
            &[][..],
            &[("CYMATIX_MCP_URL", "")],
            &[("CYMATIX_MCP_URL", " ")],
        ] {
            assert_eq!(settings(vars).unwrap().url, DEFAULT_URL);
        }
        let named = settings(&[("CYMATIX_MCP_URL", "http://a:1/")]).unwrap();
        assert_eq!(named.url, "http://a:1");
        let given = Settings::new(Some("http://b:2"), &|_| Some("1".into()));
        assert!(given.is_err(), "1 is no class of model");
    }

    #[test]
    fn only_plain_names_are_taken_from_headers() {
        let mut headers = HeaderMap::new();
        headers.insert("x-cymatix-agent", "  a.b:c@d-1  ".parse().unwrap());
        headers.insert("x-cymatix-party", "p".repeat(65).parse().unwrap());
        let who = Identity::from_headers(&headers);
        assert_eq!(who.agent.as_deref(), Some("a.b:c@d-1"));
        assert_eq!(who.party, None);
        headers.insert("x-cymatix-agent", "x/y".parse().unwrap());
        headers.insert("x-cymatix-party", "  ".parse().unwrap());
        let who = Identity::from_headers(&headers);
        assert!(who.agent.is_none() && who.party.is_none());
    }

    #[test]
    fn a_setting_left_blank_is_none() {
        for blank in ["", "  ", "${user_config.cymatix_user}", " ${CYMATIX_USER} "] {
            let env = |_: &str| Some(blank.to_string());
            let read = Settings::new(None, &env).unwrap_or_else(|e| panic!("{blank:?}: {}", e.0));
            assert_eq!((read.user, read.api_token), (None, None), "{blank:?}");
            assert_eq!(read.url, DEFAULT_URL, "{blank:?}");
        }
    }
}
