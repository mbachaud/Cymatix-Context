//! Sends the numbers of `cymatix_core::metrics` to an OpenTelemetry collector
//! (`setup_telemetry` in `telemetry/otel.py`). Off unless asked for.
//!
//! Whoever records a number only adds it to a sum in memory. The sums are
//! sent from threads of their own, so a collector that is slow or gone holds
//! nothing up. Python also sends traces and its log; this version does not.

use std::collections::HashMap;
use std::fmt;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::time::Duration;

use cymatix_core::config;
use cymatix_core::metrics::{self, Labels, Sink};
use opentelemetry::metrics::{Counter, Gauge, Histogram, Meter, MeterProvider};
use opentelemetry::KeyValue;
use opentelemetry_otlp::tonic_types::transport::ClientTlsConfig;
use opentelemetry_otlp::{MetricExporter, WithExportConfig, WithTonicConfig};
use opentelemetry_sdk::error::OTelSdkResult;
use opentelemetry_sdk::metrics::data::ResourceMetrics;
use opentelemetry_sdk::metrics::exporter::PushMetricExporter;
use opentelemetry_sdk::metrics::{PeriodicReader, SdkMeterProvider, Temporality};
use opentelemetry_sdk::Resource;
use tokio::runtime::Runtime;

use crate::Env;

const SEND_EVERY: Duration = Duration::from_secs(15);
const SEND_WITHIN: Duration = Duration::from_secs(10);
/// How long the end of the server waits for the last numbers to leave.
const FINISH_WITHIN: Duration = Duration::from_secs(2);

#[derive(Clone, Copy)]
enum Kind {
    Count,
    Spread,
    State,
}

/// Every number this program sends, with its unit. The collector puts most
/// units into the name our dashboards ask for.
const NUMBERS: [(&str, Kind, &str); 29] = [
    ("cymatix_abstain_total", Kind::Count, ""),
    ("cymatix_budget_tier_total", Kind::Count, ""),
    ("cymatix_chromatin_state_total", Kind::State, ""),
    ("cymatix_context_calls_by_class", Kind::Count, ""),
    ("cymatix_context_ellipticity", Kind::Spread, ""),
    ("cymatix_context_health_status_total", Kind::Count, ""),
    ("cymatix_context_latency_seconds", Kind::Spread, "s"),
    ("cymatix_cwola_bucket_total", Kind::Count, ""),
    ("cymatix_freshness_demotion_total", Kind::Count, ""),
    ("cymatix_genai_client_token_usage", Kind::Spread, "{token}"),
    ("cymatix_genai_cost_usd", Kind::Spread, ""),
    ("cymatix_genai_finish_reasons_total", Kind::Count, ""),
    (
        "cymatix_genai_time_to_first_chunk_seconds",
        Kind::Spread,
        "s",
    ),
    ("cymatix_genome_checkpoint_blocked_total", Kind::Count, ""),
    ("cymatix_genome_signal_seconds", Kind::Spread, "s"),
    ("cymatix_genome_size_bytes", Kind::State, "By"),
    ("cymatix_genome_wal_size_bytes", Kind::State, "By"),
    ("cymatix_harmonic_edges_total", Kind::State, ""),
    ("cymatix_hitl_events_total", Kind::Count, ""),
    ("cymatix_hub_concentration_ratio", Kind::State, ""),
    ("cymatix_hub_inbound_degree", Kind::State, ""),
    ("cymatix_know_confidence", Kind::Spread, "1"),
    ("cymatix_know_decision_total", Kind::Count, ""),
    ("cymatix_pipeline_stage_seconds", Kind::Spread, "s"),
    ("cymatix_session_elided_total", Kind::Count, ""),
    ("cymatix_session_tokens_saved_total", Kind::Count, ""),
    ("cymatix_splice_ratio", Kind::Spread, ""),
    ("cymatix_tier_contribution", Kind::Spread, "score"),
    ("cymatix_tier_fired_total", Kind::Count, ""),
];

/// `resolve_telemetry_settings`: the environment wins over the file.
#[derive(Debug, PartialEq)]
struct Settings {
    enabled: bool,
    /// With `http://` or `https://`.
    endpoint: String,
    is_encrypted: bool,
}

impl Settings {
    fn new(config: &config::Telemetry, env: Env<'_>) -> Self {
        let set = |name: &str| env(name).filter(|value| !value.trim().is_empty());
        let switch = |name: &str, file: bool| set(name).map_or(file, |value| value == "1");
        let endpoint = set("CYMATIX_OTEL_ENDPOINT").unwrap_or_else(|| config.endpoint.clone());
        let (scheme, place) = endpoint.split_once("://").unwrap_or(("", &endpoint));
        // Only the computer and the port count. What else an address can
        // hold, such as a password, would end up in the log.
        let place = place.split(['/', '?', '#']).next().unwrap_or_default();
        let place = place.rsplit('@').next().unwrap_or_default();
        // Who writes `https` gets it, whatever the switch says.
        let is_encrypted = scheme.eq_ignore_ascii_case("https")
            || !switch("CYMATIX_OTEL_INSECURE", config.insecure);
        let scheme = if is_encrypted { "https" } else { "http" };
        Self {
            enabled: switch("CYMATIX_OTEL_ENABLED", config.enabled),
            endpoint: format!("{scheme}://{place}"),
            is_encrypted,
        }
    }
}

/// The export, until [`Telemetry::finish`].
pub struct Telemetry {
    provider: SdkMeterProvider,
    /// The connection lives here, apart from the one that answers requests.
    runtime: Runtime,
}

impl Telemetry {
    /// `None` when it is off or cannot be turned on: a server without its
    /// numbers still serves.
    pub fn start(config: &config::Telemetry, env: Env<'_>) -> Option<Self> {
        let settings = Settings::new(config, env);
        if !settings.enabled {
            return None;
        }
        let telemetry = Self::connect(&settings, env)
            .map_err(|e| log::warn!("no metrics are sent: {e}"))
            .ok()?;
        let meter = telemetry.provider.meter("cymatix-context");
        if !metrics::send_to(Box::new(Instruments::new(&meter))) {
            log::warn!("no metrics are sent for a second server in one program");
            return None;
        }
        log::warn!("metrics are sent to {}", settings.endpoint);
        Some(telemetry)
    }

    fn connect(settings: &Settings, env: Env<'_>) -> Result<Self, Box<dyn std::error::Error>> {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(1)
            .thread_name("cymatix-metrics")
            .enable_all()
            .build()?;
        let _inside = runtime.enter();
        let mut exporter = MetricExporter::builder()
            .with_tonic()
            .with_endpoint(&settings.endpoint)
            .with_timeout(SEND_WITHIN)
            // Prometheus takes no other.
            .with_temporality(Temporality::Cumulative);
        if settings.is_encrypted {
            exporter = exporter.with_tls_config(ClientTlsConfig::new().with_native_roots());
        }
        let exporter = Reporting {
            exporter: exporter.build()?,
            endpoint: settings.endpoint.clone(),
            is_failing: AtomicBool::new(false),
        };
        let reader = PeriodicReader::builder(exporter)
            .with_interval(SEND_EVERY)
            .build();
        let provider = SdkMeterProvider::builder()
            .with_resource(resource(env))
            .with_reader(reader)
            .build();
        drop(_inside);
        Ok(Self { provider, runtime })
    }

    /// Sends what is left, if the collector takes it soon enough.
    pub fn finish(self) {
        let (done, is_done) = mpsc::channel();
        let provider = self.provider;
        let sending = std::thread::spawn(move || {
            // A failure was logged where it happened.
            let _ = provider.shutdown();
            let _ = done.send(());
        });
        if is_done.recv_timeout(FINISH_WITHIN).is_ok() {
            let _ = sending.join();
        }
        self.runtime.shutdown_background();
    }
}

/// Which server the numbers are from. All lanes have one service name, so the
/// lane tells them apart.
fn resource(env: Env<'_>) -> Resource {
    let lane = env("CYMATIX_LANE").map(|lane| lane.trim().to_string());
    let lane = lane.filter(|lane| !lane.is_empty());
    let lane = lane.unwrap_or_else(|| "stable".into());
    let host = env("COMPUTERNAME").filter(|name| !name.is_empty());
    let host = host.or_else(cymatix_core::party::host).unwrap_or_default();
    Resource::builder_empty()
        .with_attributes([
            KeyValue::new("service.name", "cymatix-context"),
            KeyValue::new("service.version", env!("CARGO_PKG_VERSION")),
            KeyValue::new("service.instance.id", lane.clone()),
            KeyValue::new("cymatix.lane", lane),
            KeyValue::new("deployment.host", host),
        ])
        .build()
}

/// Says once that the collector cannot be reached, and once that it can.
struct Reporting {
    exporter: MetricExporter,
    endpoint: String,
    is_failing: AtomicBool,
}

impl PushMetricExporter for Reporting {
    async fn export(&self, metrics: &ResourceMetrics) -> OTelSdkResult {
        let sent = self.exporter.export(metrics).await;
        let was_failing = self.is_failing.swap(sent.is_err(), Ordering::Relaxed);
        match &sent {
            Err(e) if !was_failing => {
                log::warn!("the collector at {} takes no metrics: {e}", self.endpoint);
            }
            Ok(()) if was_failing => {
                log::warn!("the collector at {} takes metrics again", self.endpoint);
            }
            _ => {}
        }
        sent
    }

    fn force_flush(&self) -> OTelSdkResult {
        self.exporter.force_flush()
    }

    fn shutdown_with_timeout(&self, timeout: Duration) -> OTelSdkResult {
        self.exporter.shutdown_with_timeout(timeout)
    }

    fn temporality(&self) -> Temporality {
        self.exporter.temporality()
    }
}

enum Instrument {
    Count(Counter<u64>),
    Spread(Histogram<f64>),
    State(Gauge<f64>),
}

struct Instruments(HashMap<&'static str, Instrument>);

impl Instruments {
    fn new(meter: &Meter) -> Self {
        let made = NUMBERS.map(|(name, kind, unit)| {
            let made = match kind {
                Kind::Count => Instrument::Count(meter.u64_counter(name).with_unit(unit).build()),
                Kind::Spread => {
                    Instrument::Spread(meter.f64_histogram(name).with_unit(unit).build())
                }
                Kind::State => Instrument::State(meter.f64_gauge(name).with_unit(unit).build()),
            };
            (name, made)
        });
        Self(made.into())
    }
}

fn key_values(labels: Labels<'_>) -> Vec<KeyValue> {
    let pairs = labels.iter();
    pairs
        .map(|(key, value)| KeyValue::new(*key, value.to_string()))
        .collect()
}

fn not_listed(name: &str) {
    debug_assert!(false, "{name} is missing in NUMBERS or is of another kind");
}

impl Sink for Instruments {
    fn count(&self, name: &'static str, by: u64, labels: Labels<'_>) {
        match self.0.get(name) {
            Some(Instrument::Count(counter)) => counter.add(by, &key_values(labels)),
            _ => not_listed(name),
        }
    }

    fn measure(&self, name: &'static str, value: f64, labels: Labels<'_>) {
        match self.0.get(name) {
            Some(Instrument::Spread(histogram)) => histogram.record(value, &key_values(labels)),
            _ => not_listed(name),
        }
    }

    fn set(&self, name: &'static str, value: f64, labels: Labels<'_>) {
        match self.0.get(name) {
            Some(Instrument::State(gauge)) => gauge.record(value, &key_values(labels)),
            _ => not_listed(name),
        }
    }
}

impl fmt::Debug for Telemetry {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Telemetry")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn settings(config: &config::Telemetry, env: &[(&str, &str)]) -> Settings {
        Settings::new(config, &|name| {
            let found = env.iter().find(|(key, _)| *key == name);
            found.map(|(_, value)| value.to_string())
        })
    }

    #[test]
    fn it_is_off_unless_asked_for() {
        let file = config::Telemetry::default();
        assert!(!settings(&file, &[]).enabled);
        assert!(!settings(&file, &[("CYMATIX_OTEL_ENABLED", "true")]).enabled);
        assert!(settings(&file, &[("CYMATIX_OTEL_ENABLED", "1")]).enabled);
    }

    #[test]
    fn the_environment_wins_over_the_file() {
        let file = config::Telemetry {
            enabled: true,
            endpoint: "collector:1".into(),
            insecure: false,
            ..config::Telemetry::default()
        };
        let from_file = settings(&file, &[("CYMATIX_OTEL_ENABLED", " ")]);
        assert!(from_file.enabled);
        assert_eq!(from_file.endpoint, "https://collector:1");

        let env = [
            ("CYMATIX_OTEL_ENABLED", "0"),
            ("CYMATIX_OTEL_ENDPOINT", "http://other:2/v1"),
            ("CYMATIX_OTEL_INSECURE", "1"),
        ];
        let from_env = settings(&file, &env);
        assert!(!from_env.enabled);
        assert_eq!(from_env.endpoint, "http://other:2");
    }

    #[test]
    fn an_encrypted_address_stays_encrypted_and_holds_no_password() {
        let file = config::Telemetry::default();
        assert!(file.insecure);
        for address in ["https://me:s3cret@far:4317/v1?key=1", "HTTPS://far:4317#x"] {
            let env = [
                ("CYMATIX_OTEL_ENDPOINT", address),
                ("CYMATIX_OTEL_INSECURE", "1"),
            ];
            let found = settings(&file, &env);
            assert!(found.is_encrypted);
            assert_eq!(found.endpoint, "https://far:4317");
        }
    }
}
