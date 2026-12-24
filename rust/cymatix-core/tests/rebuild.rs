//! Python replaces the full-text index while this engine runs. Windows only
//! lets it when no file of the old one is open.

mod common;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use cymatix_core::config::Config;
use cymatix_core::store::Store;
use cymatix_core::tiers::{party_scope, run_tiers, QueryTerms};

use common::{build_sidecars, config, TempDir};

/// The kernels keep open files for the whole process, and every test closes
/// all of them when it ends. That must not help another test here.
fn alone() -> std::sync::MutexGuard<'static, ()> {
    static ONE: std::sync::Mutex<()> = std::sync::Mutex::new(());
    ONE.lock().unwrap_or_else(|e| e.into_inner())
}

/// The full-text scores: the index gives others than SQLite.
fn search(store: &Store, config: &Config) -> Vec<(String, f64)> {
    let reader = store.reader().unwrap();
    let words = ["cache".to_string(), "eviction".to_string()];
    let terms = QueryTerms::new(Some("cache eviction"), &words, &[], 12, config);
    let party = party_scope(&reader, None).unwrap();
    let pool = run_tiers(&reader, &terms, config, &party, None).unwrap();
    pool.unwrap().shortlist.unwrap()
}

fn beside(store: &Path, suffix: &str) -> PathBuf {
    PathBuf::from(format!("{}{suffix}", store.display()))
}

/// As `sidecars._swap_dir`: about two seconds of trying.
fn swap(store: &Path, new: &Path) -> std::io::Result<()> {
    let (index, old) = (beside(store, ".tantivy"), beside(store, ".tantivy.old-1"));
    let mut tried = std::fs::rename(&index, &old);
    for _ in 0..20 {
        if tried.is_ok() {
            return std::fs::rename(new, &index);
        }
        std::thread::sleep(Duration::from_millis(100));
        tried = std::fs::rename(&index, &old);
    }
    tried
}

/// The next build, where Python puts it: a copy is as good as a new one.
fn new_index(store: &Path) -> PathBuf {
    let new = beside(store, ".tantivy.tmp-1");
    std::fs::create_dir(&new).unwrap();
    for file in std::fs::read_dir(beside(store, ".tantivy")).unwrap() {
        let file = file.unwrap();
        std::fs::copy(file.path(), new.join(file.file_name())).unwrap();
    }
    new
}

#[test]
fn an_idle_engine_lets_the_index_be_replaced() {
    let _alone = alone();
    let config = config();
    let dir = TempDir::new("swap-idle");
    let path = dir.copy_fixture("store");
    build_sidecars(&path);
    let store = Store::open(&path, &config).unwrap();
    let before = search(&store, &config);
    let new = new_index(&path);
    swap(&path, &new).expect("the index can be moved");
    assert_eq!(before, search(&store, &config));
}

#[test]
fn a_busy_engine_lets_the_index_be_replaced() {
    let _alone = alone();
    let config = config();
    let dir = TempDir::new("swap-busy");
    let path = dir.copy_fixture("store");
    build_sidecars(&path);
    let store = Store::open(&path, &config).unwrap();
    let before = search(&store, &config);
    let done = AtomicBool::new(false);
    std::thread::scope(|scope| {
        scope.spawn(|| {
            while !done.load(Ordering::Relaxed) {
                search(&store, &config);
                std::thread::sleep(Duration::from_millis(5));
            }
        });
        let new = new_index(&path);
        let swapped = swap(&path, &new);
        done.store(true, Ordering::Relaxed);
        swapped.expect("the index can be moved");
    });
    assert_eq!(before, search(&store, &config));
}

/// A build that crashed leaves its folder behind for good.
#[test]
fn an_abandoned_build_is_not_waited_for() {
    let _alone = alone();
    let dir = TempDir::new("swap-abandoned");
    let path = dir.copy_fixture("store");
    build_sidecars(&path);
    let left = beside(&path, ".tantivy.tmp-9");
    std::fs::create_dir(&left).unwrap();
    let store = path.to_str().unwrap();
    let index = format!("{store}.tantivy");
    assert!(cymatix_core::sidecars::is_being_replaced(
        &index,
        Duration::from_secs(60)
    ));
    std::thread::sleep(Duration::from_millis(50));
    assert!(!cymatix_core::sidecars::is_being_replaced(
        &index,
        Duration::from_millis(20)
    ));
}
