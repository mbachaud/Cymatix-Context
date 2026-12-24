//! The test clock: frozen by a number, moved through a file.

mod common;

use std::fs;
use std::sync::Arc;

use cymatix_core::clock::{self, Clock};

use common::TempDir;

fn clock_for(value: &str) -> Arc<dyn Clock> {
    let value = value.to_string();
    clock::from_env(&move |name| (name == "CYMATIX_TEST_NOW").then(|| value.clone()))
}

#[test]
fn the_clock_reads_the_file_each_time() {
    let dir = TempDir::new("clock");
    let file = dir.path("now");
    fs::write(&file, "1798000000\n").unwrap();
    let clock = clock_for(&format!("@{}", file.display()));
    assert_eq!(clock.now(), 1798000000.0);
    fs::write(&file, "1798000060.5").unwrap();
    assert_eq!(clock.now(), 1798000060.5);
}

#[test]
fn a_file_without_a_moment_gives_the_real_time() {
    let dir = TempDir::new("clock");
    let file = dir.path("now");
    let clock = clock_for(&format!("@{}", file.display()));
    let real = clock_for("").now();
    assert!((clock.now() - real).abs() < 5.0);
    for text in ["", "soon", "-4", "nan"] {
        fs::write(&file, text).unwrap();
        assert!((clock.now() - real).abs() < 5.0, "{text}");
    }
}
