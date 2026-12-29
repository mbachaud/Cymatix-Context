//! Builds the search indexes beside a store:
//!
//!     cargo run --release -p cymatix-core --example index_store -- <store.db> <settings.toml>

use std::path::Path;
use std::time::SystemTime;

use cymatix_core::build_sidecars::{build_sidecars, Which};
use cymatix_core::config::Config;
use cymatix_core::writer::Writer;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [store, settings] = args.as_slice() else {
        panic!("usage: index_store <store> <settings>");
    };
    let env = |name: &str| std::env::var(name).ok();
    let (config, _) = Config::load(Some(Path::new(settings)), &env).expect("config");
    let now = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
    let store = Path::new(store);
    let writer = Writer::open(store, &config, now.expect("a clock").as_secs_f64()).expect("store");
    let report = build_sidecars(&writer, store, &config, Which::BOTH);
    writer.close();
    assert!(report.errors.is_empty(), "{:?}", report.errors);
}
