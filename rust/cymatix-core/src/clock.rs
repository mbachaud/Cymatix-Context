//! The clock queries read.

use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::pytext;

pub trait Clock: Send + Sync {
    /// Seconds since 1970.
    fn now(&self) -> f64;
}

pub struct SystemClock;

impl Clock for SystemClock {
    fn now(&self) -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0.0, |d| d.as_secs_f64())
    }
}

pub struct FixedClock(pub f64);

impl Clock for FixedClock {
    fn now(&self) -> f64 {
        self.0
    }
}

/// `CYMATIX_TEST_NOW` freezes the clock, so that two engines can answer at
/// the same moment. Anything but a positive number is ignored.
pub fn from_env(env: &dyn Fn(&str) -> Option<String>) -> Arc<dyn Clock> {
    let frozen = env("CYMATIX_TEST_NOW")
        .and_then(|text| pytext::parse_float(&text))
        .filter(|at| at.is_finite() && *at > 0.0);
    match frozen {
        Some(at) => Arc::new(FixedClock(at)),
        None => Arc::new(SystemClock),
    }
}
