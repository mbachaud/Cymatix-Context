//! What the tests share: the fixture stores and scratch folders.
#![allow(dead_code)] // each test file uses a part of this

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use cymatix_core::config::Config;
use sha2::{Digest, Sha256};

/// The frozen clock of every recorded answer (`build_fixture.NOW`).
pub const NOW: f64 = 1_798_000_000.0;

pub fn parity_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity")
}

/// A committed fixture store: `store` or `store-parties`.
pub fn fixture(name: &str) -> PathBuf {
    parity_dir().join(format!("{name}.db"))
}

/// The shipped settings.
pub fn config() -> Config {
    let shipped = include_str!("../../../../cymatix.toml");
    Config::parse(Some(shipped), &|_| None).unwrap().0
}

pub fn sha256(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// A folder of its own for one test, removed when the test ends.
pub struct TempDir(PathBuf);

impl TempDir {
    pub fn new(name: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let unique = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "cymatix-core-{}-{unique}-{name}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }

    pub fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }

    pub fn copy_fixture(&self, name: &str) -> PathBuf {
        let copy = self.path(&format!("{name}.db"));
        std::fs::copy(fixture(name), &copy).unwrap();
        copy
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
