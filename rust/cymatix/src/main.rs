//! The `cymatix-rs` command. `serve` arrives with phase 1, task 13.

use clap::Parser;

/// The Rust version of Cymatix (in development; use the Python `cymatix`).
#[derive(Parser)]
#[command(name = "cymatix-rs", version)]
struct Cli {}

fn main() {
    Cli::parse();
}
