//! The clock queries read.

use std::path::PathBuf;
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

/// Reads the moment from a file at every call, so that a test can move it.
struct FileClock(PathBuf);

impl Clock for FileClock {
    fn now(&self) -> f64 {
        std::fs::read_to_string(&self.0)
            .ok()
            .and_then(|text| moment(&text))
            .unwrap_or_else(|| SystemClock.now())
    }
}

fn moment(text: &str) -> Option<f64> {
    pytext::parse_float(text).filter(|at| at.is_finite() && *at > 0.0)
}

/// `CYMATIX_TEST_NOW` freezes the clock, so that two engines can answer at
/// the same moment; `@FILE` reads the moment from that file each time.
/// Anything but a positive number is ignored.
pub fn from_env(env: &dyn Fn(&str) -> Option<String>) -> Arc<dyn Clock> {
    let text = env("CYMATIX_TEST_NOW").unwrap_or_default();
    if let Some(file) = text.strip_prefix('@') {
        return Arc::new(FileClock(file.into()));
    }
    match moment(&text) {
        Some(at) => Arc::new(FixedClock(at)),
        None => Arc::new(SystemClock),
    }
}

/// `2026-12-23 04:26:40`
pub fn utc(now: f64) -> String {
    let seconds = now.floor() as i64;
    let (days, rest) = (seconds.div_euclid(86_400), seconds.rem_euclid(86_400));
    // Years that start in March put the leap day last.
    let days = days + 719_468;
    let era = days.div_euclid(146_097);
    let day = days.rem_euclid(146_097);
    let year = (day - day / 1460 + day / 36_524 - day / 146_096) / 365;
    let day = day - (365 * year + year / 4 - year / 100);
    let month = (5 * day + 2) / 153;
    let day = day - (153 * month + 2) / 5 + 1;
    let (month, next) = if month < 10 {
        (month + 3, 0)
    } else {
        (month - 9, 1)
    };
    let year = year + era * 400 + next;
    let (hour, minute, second) = (rest / 3600, rest / 60 % 60, rest % 60);
    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}")
}
