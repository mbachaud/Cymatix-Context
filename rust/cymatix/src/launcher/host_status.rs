//! How the chat program on this computer is connected to Cymatix
//! (`collect_status` and `launcher/status_cache.py`). What the page shows of
//! it are words from fixed lists: no path, no address, no text of an error.

use std::path::Path;
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use cymatix_core::clock;
use serde_json::{json, Map, Value};

use super::state::now;
use crate::chats::entries::load;
use crate::chats::hosts::{chosen, Chosen, Format, Setup, StatusHost};
use crate::commands::status::{patience, probe, Target};
use crate::commands::Env;
use crate::roots::{under, Roots};

/// The page asks every two seconds.
const FRESH_FOR: Duration = Duration::from_secs(5);
/// How long a page waits for a new report before it shows the last one.
const WAITS: Duration = Duration::from_millis(250);
/// A report that took longer is not used.
const LATEST: Duration = Duration::from_secs(25);

const SCOPE: &str = "Local launcher execution account and workspace";
const ASK_THE_COMMAND: &str = "Run cymatix-status in this workspace for the full local diagnosis.";

const BAD_ADDRESS: &str =
    "Pass a valid absolute HTTP(S) --server-url without credentials, query, or fragment.";
const OWN_ADDRESS: &str = "Status target is the launcher's own address; point the \
     cymatix-context MCP URL at the Cymatix server, not at the launcher.";

// -- The report ----------------------------------------------------------------

/// Whom to ask.
pub struct Asked {
    pub roots: Roots,
    /// The server when no chat program names one.
    pub usual: String,
    /// The launcher's own address, which is never asked.
    pub own: String,
    pub patience: Duration,
}

impl Asked {
    pub fn new(roots: Roots, env: Env<'_>) -> Self {
        let set = |name: &str, otherwise: &str| {
            let url = env(name).unwrap_or_else(|| otherwise.into());
            url.trim_end_matches('/').to_string()
        };
        let own = set("CYMATIX_LAUNCHER_URL", "http://127.0.0.1:11438");
        Self {
            roots,
            usual: set("CYMATIX_STATUS_URL", "http://127.0.0.1:11437"),
            own: match own.contains("://") {
                true => own,
                false => format!("http://{own}"),
            },
            patience: patience(env),
        }
    }
}

/// Looks at everything once.
pub fn report(asked: &Asked) -> Value {
    let chosen = chosen(&asked.roots);
    let setup = match &chosen {
        Chosen::One(_, setup) => Some(setup),
        _ => None,
    };
    let configured = setup.and_then(|setup| setup.env("CYMATIX_MCP_URL"));
    let target = Target::read(configured.unwrap_or(&asked.usual));
    let refused = refusal(&target, configured.is_some(), &asked.own);
    let request = target.request.as_ref().filter(|_| refused.is_none());
    let request = request.map(|url| url.trim_end_matches('/'));
    let ask = |path: &str| {
        let url = request.map(|base| format!("{base}{path}"))?;
        probe(&url, asked.patience)
    };

    let answer = ask("/health");
    let health = match &answer {
        Some(Some(health)) if health["status"] == "ok" => "healthy",
        Some(Some(_)) => "unhealthy",
        _ => "unknown",
    };
    // Another address than the one the chat uses would prove nothing.
    let is_match = (configured.is_some() && target.request.is_some()).then_some(true);
    let server = json!({
        "transport": if answer.is_some() { "reachable" } else { "unreachable" },
        "health": health,
        "source": if configured.is_some() { "configured" } else { "default" },
        "configured_url_match": is_match,
    });

    let (host, setup) = match chosen {
        Chosen::One(host, setup) => (host, setup),
        other => {
            let (selection, configuration, next) = match other {
                Chosen::Several => (
                    "ambiguous",
                    "invalid",
                    "Multiple host configs contain cymatix-context; pass --host explicitly.",
                ),
                _ => (
                    "unknown",
                    "missing",
                    "Pass --host or add one canonical cymatix-context MCP entry.",
                ),
            };
            return json!({
                "host": {"selection": selection, "profile": null},
                "server": server,
                "mcp": {"configuration": configuration, "activation": "unknown", "live": "unknown"},
                "skill": {"installation": "missing", "activation": "unknown"},
                "configured_ready": false,
                "guided_ready": false,
                "next_action": next,
            });
        }
    };

    let activation = activation(host, &setup, &asked.roots);
    let live = match (
        setup.env("CYMATIX_MCP_HANDLE"),
        setup.env("CYMATIX_MCP_HOST"),
    ) {
        (Some(handle), Some(host))
            if is_match == Some(true) && !handle.trim().is_empty() && !host.trim().is_empty() =>
        {
            let sessions = ask("/sessions?status=active").flatten();
            sessions.map_or("unknown", |sessions| live(&sessions, handle, host))
        }
        _ => "unknown",
    };
    let (installation, skill) = skill(host, &setup, &asked.roots);
    let known_health = is_match.map_or("unknown", |_| health);
    let configured = configured_ready(setup.is_canonical, activation, known_health);
    let guided = match (configured, installation, skill) {
        (Some(false), ..) | (_, "missing", _) | (.., "disabled") => Some(false),
        (None, ..) | (.., "unknown") => None,
        _ => Some(true),
    };
    let next = match () {
        () if !setup.is_canonical => {
            "Add or repair the canonical cymatix-context MCP entry for this host."
        }
        () if refused.is_some() => refused.unwrap_or_default(),
        () if activation == "disabled" => {
            "Enable the cymatix-context MCP entry in the selected host config."
        }
        () if activation == "unknown" => {
            "Confirm the selected host has enabled the cymatix-context MCP entry."
        }
        () if health != "healthy" => {
            "Start or repair the Cymatix server configured for this MCP entry."
        }
        () if installation == "missing" => "Install or restore the shared cymatix-context skill.",
        () if skill == "disabled" => "Enable the installed cymatix-context skill.",
        () if skill == "unknown" => {
            "Confirm the selected host has enabled the cymatix-context skill."
        }
        () if live == "disconnected" => {
            "Restart or refresh the host MCP session to establish a live connection."
        }
        () if live == "unknown" => {
            "Configure an unambiguous MCP handle and host, then verify the active session registry."
        }
        () => "Use cymatix_context for repo questions.",
    };
    json!({
        "host": {"selection": host.host, "profile": host.name},
        "server": server,
        "mcp": {
            "configuration": if setup.is_canonical { "canonical" } else { "noncanonical" },
            "activation": activation,
            "live": live,
        },
        "skill": {"installation": installation, "activation": skill},
        "configured_ready": configured,
        "guided_ready": guided,
        "next_action": next,
    })
}

/// Why an address is not asked, as advice.
fn refusal(target: &Target, is_configured: bool, own: &str) -> Option<&'static str> {
    if target.request.is_none() {
        return Some(BAD_ADDRESS);
    }
    if !target.is_local {
        return Some(match is_configured {
            true => {
                "Configured MCP server URL is not loopback; pass --server-url explicitly to opt \
                 in to remote status probing."
            }
            false => {
                "Automatic server URL is not loopback; pass --server-url explicitly to opt in to \
                 remote status probing."
            }
        });
    }
    // The launcher would wait for its own answer.
    let is_own = target.is_same_local(&Target::read(own));
    is_own.then_some(OWN_ADDRESS)
}

fn configured_ready(is_canonical: bool, activation: &str, health: &str) -> Option<bool> {
    match (is_canonical, activation, health) {
        (false, ..) | (_, "disabled", _) => Some(false),
        (_, "enabled", health) => Some(health == "healthy"),
        (.., "healthy") => None,
        _ => Some(false),
    }
}

/// Whether the chat program uses the entry, as far as its files tell.
fn activation(host: &StatusHost, setup: &Setup, roots: &Roots) -> &'static str {
    let word = |value: &Value, enabled: bool| match value.as_bool() {
        Some(value) if value == enabled => "enabled",
        Some(_) => "disabled",
        None => "unknown",
    };
    let field = |name: &str, usual: bool| {
        let value = setup.entry.get(name);
        value.cloned().unwrap_or_else(|| usual.into())
    };
    match host.host.as_str() {
        _ if setup.entry.is_null() => "unknown",
        // A file cannot prove that the user has allowed it.
        "claude-code" | "claude-desktop" => "unknown",
        "codex" => word(&field("enabled", true), true),
        "gemini-cli" => {
            let record = host.activation_record.as_deref().unwrap_or_default();
            listed(&under(&roots.home, record)).unwrap_or("unknown")
        }
        _ => word(&field("disabled", false), false),
    }
}

/// Gemini CLI notes which servers are switched off in a file of its own.
fn listed(record: &Path) -> Option<&'static str> {
    if !record.is_file() {
        return None;
    }
    let record = load(record, Format::Json).ok()?;
    let is_on = |state: &Value| state.get("enabled").and_then(Value::as_bool);
    if record.values().any(|state| is_on(state).is_none()) {
        return None;
    }
    match record.get("cymatix-context").and_then(is_on) {
        Some(false) => Some("disabled"),
        _ => Some("enabled"),
    }
}

/// Whether the session of this chat program is in the list of the server.
fn live(sessions: &Value, handle: &str, host: &str) -> &'static str {
    let Some(people) = sessions["participants"].as_array() else {
        return "unknown";
    };
    for one in people {
        let text = |name: &str| one[name].as_str();
        let (Some(its), Some(place), Some(status)) =
            (text("handle"), text("mcp_host"), text("status"))
        else {
            return "unknown";
        };
        if its == handle && place == host && status == "active" {
            return "connected";
        }
    }
    "disconnected"
}

/// Whether the text about how to use Cymatix is there, and is used.
fn skill(host: &StatusHost, setup: &Setup, roots: &Roots) -> (&'static str, &'static str) {
    let path = host.skill(roots);
    if !path.is_file() {
        return ("missing", "unknown");
    }
    if host.host != "codex" {
        return ("present", "enabled");
    }
    let settings = load(&setup.path, Format::Toml).unwrap_or_default();
    (
        "present",
        codex_skill(&settings, &path).unwrap_or("unknown"),
    )
}

fn codex_skill(settings: &Map<String, Value>, path: &Path) -> Option<&'static str> {
    let Some(skills) = settings.get("skills") else {
        return Some("enabled");
    };
    let overrides = match skills.as_object()?.get("config") {
        Some(overrides) => overrides.as_array()?.as_slice(),
        None => &[],
    };
    let real = |path: &Path| super::lanes::resolved(&path.to_string_lossy(), Path::new(""));
    let (path, mut is_off) = (real(path), false);
    for one in overrides {
        let place = one.as_object()?.get("path").and_then(Value::as_str);
        if place.is_some_and(|place| real(Path::new(place)) == path) {
            is_off |= !one["enabled"].as_bool()?;
        }
    }
    Some(if is_off { "disabled" } else { "enabled" })
}

// -- One report for all pages --------------------------------------------------

/// The last report and how old it is. One new report at a time is made, in
/// the background; a page waits only a moment for it.
pub struct HostStatus {
    look: Box<dyn Fn() -> Value + Send + Sync>,
    last: Mutex<Last>,
    is_done: Condvar,
}

#[derive(Default)]
struct Last {
    report: Option<(Value, Instant, String)>,
    asked_at: Option<String>,
    /// Since when a new one is being made.
    running: Option<Instant>,
    /// Another try before this would fail the same way.
    not_before: Option<Instant>,
    outcome: &'static str,
}

impl HostStatus {
    pub fn new(look: impl Fn() -> Value + Send + Sync + 'static) -> Arc<Self> {
        Arc::new(Self {
            look: Box::new(look),
            last: Mutex::new(Last {
                outcome: "idle",
                ..Last::default()
            }),
            is_done: Condvar::new(),
        })
    }

    fn last(&self) -> MutexGuard<'_, Last> {
        self.last.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn get(self: &Arc<Self>) -> Value {
        let mut last = self.last();
        if last.is_fresh() {
            return last.shown();
        }
        let is_waiting = last.not_before.is_some_and(|until| Instant::now() < until);
        if last.running.is_none() && !is_waiting {
            last.running = Some(Instant::now());
            last.asked_at = Some(utc(now()));
            let this = self.clone();
            let name = "cymatix-host-status".to_string();
            let started = std::thread::Builder::new()
                .name(name)
                .spawn(move || this.refresh());
            if let Err(e) = started {
                log::warn!("the state of the chat program is not looked at: {e}");
                last.settle(None);
            }
        }
        if last.running.is_some_and(|since| since.elapsed() <= LATEST) {
            let wait = self
                .is_done
                .wait_timeout_while(last, WAITS, |last| last.running.is_some());
            last = wait.unwrap_or_else(PoisonError::into_inner).0;
        }
        last.shown()
    }

    fn refresh(&self) {
        let look = std::panic::AssertUnwindSafe(|| (self.look)());
        let report = std::panic::catch_unwind(look).ok();
        self.last().settle(report);
        self.is_done.notify_all();
    }
}

impl Last {
    fn is_fresh(&self) -> bool {
        let made = self.report.as_ref().map(|(_, made, _)| made.elapsed());
        made.is_some_and(|age| age < FRESH_FOR)
    }

    fn settle(&mut self, report: Option<Value>) {
        let took = self.running.take().map(|since| since.elapsed());
        self.outcome = match report {
            // The pages have said by now that it took too long.
            Some(_) if took.is_some_and(|took| took > LATEST) => "timed_out",
            Some(report) => {
                self.report = Some((report, Instant::now(), utc(now())));
                self.not_before = None;
                self.outcome = "idle";
                return;
            }
            None => "failed",
        };
        self.not_before = Some(Instant::now() + FRESH_FOR);
    }

    fn shown(&self) -> Value {
        let mut shown = json!({
            "observation_scope": SCOPE,
            "freshness": "unavailable",
            "observed_at": null,
            "last_success_at": null,
            "last_attempt_at": self.asked_at,
            "refresh_state": match self.running {
                Some(since) if since.elapsed() > LATEST => "timed_out",
                Some(_) => "refreshing",
                None => self.outcome,
            },
            "age_s": null,
            "fresh_for_s": null,
            "host": null,
            "server": null,
            "mcp": null,
            "skill": null,
            "configured_ready": null,
            "guided_ready": null,
            "next_action": ASK_THE_COMMAND,
        });
        if let Some((report, made, at)) = &self.report {
            let age = made.elapsed();
            let seconds = |time: Duration| (time.as_secs_f64() * 1e3).round() / 1e3;
            let is_fresh = age < FRESH_FOR;
            shown["freshness"] = if is_fresh { "fresh" } else { "stale" }.into();
            shown["observed_at"] = at.clone().into();
            shown["last_success_at"] = at.clone().into();
            shown["age_s"] = seconds(age).into();
            shown["fresh_for_s"] = seconds(FRESH_FOR.saturating_sub(age)).into();
            for (name, value) in report.as_object().into_iter().flatten() {
                shown[name] = value.clone();
            }
        }
        shown
    }
}

/// `2026-12-24T09:30:00Z`
pub fn utc(seconds: f64) -> String {
    clock::utc(seconds).replace(' ', "T") + "Z"
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[test]
    fn times_are_written_as_python_writes_them() {
        assert_eq!(utc(0.0), "1970-01-01T00:00:00Z");
        assert_eq!(utc(1_709_210_096.9), "2024-02-29T12:34:56Z");
        assert_eq!(utc(1_798_761_599.0), "2026-12-31T23:59:59Z");
    }

    #[test]
    fn many_pages_share_one_report() {
        let looks = Arc::new(AtomicUsize::new(0));
        let count = looks.clone();
        let status = HostStatus::new(move || {
            count.fetch_add(1, Ordering::SeqCst);
            std::thread::sleep(Duration::from_millis(100));
            json!({"next_action": "x"})
        });
        std::thread::scope(|scope| {
            for _ in 0..8 {
                scope.spawn(|| assert_eq!(status.get()["freshness"], "fresh"));
            }
        });
        assert_eq!(looks.load(Ordering::SeqCst), 1);
        assert_eq!(status.get()["next_action"], "x");
    }

    #[test]
    fn a_page_does_not_wait_for_a_slow_report() {
        let status = HostStatus::new(|| {
            std::thread::sleep(Duration::from_secs(1));
            json!({})
        });
        let started = Instant::now();
        let shown = status.get();
        assert!(started.elapsed() < Duration::from_millis(900));
        assert_eq!(shown["freshness"], "unavailable");
        assert_eq!(shown["refresh_state"], "refreshing");
    }

    #[test]
    fn a_failed_report_is_not_tried_again_at_once() {
        let looks = Arc::new(AtomicUsize::new(0));
        let count = looks.clone();
        let status = HostStatus::new(move || {
            count.fetch_add(1, Ordering::SeqCst);
            panic!("this test wants it")
        });
        // A busy computer can take longer over it than a page waits.
        let until = Instant::now() + Duration::from_secs(20);
        while status.get()["refresh_state"] == "refreshing" && Instant::now() < until {}
        for _ in 0..3 {
            assert_eq!(status.get()["refresh_state"], "failed");
        }
        assert_eq!(looks.load(Ordering::SeqCst), 1);
    }
}
