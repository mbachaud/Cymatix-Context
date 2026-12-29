//! `diag corpus`: what the store holds, and `diag bed`: how it was built.

use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::Subcommand;
use cymatix_core::bed;
use cymatix_core::pytext::char_prefix;
use cymatix_core::signals::{is_true, py_str};
use serde_json::{json, Value};

use super::{load_config, with_engine, Env};
use crate::output::{print_wire, refused};

#[derive(Subcommand)]
pub enum Target {
    /// How many documents of which kind the store holds
    Corpus {
        /// Answer as JSON
        #[arg(long)]
        json: bool,
    },
    /// What built a store, and what was done to it since
    Bed {
        /// The store [default: the one of the settings]
        #[arg(long, value_name = "PATH")]
        db: Option<PathBuf>,
        /// Also one number for all document ids; slow on a large store
        #[arg(long)]
        identity: bool,
        /// Answer as JSON
        #[arg(long)]
        json: bool,
    },
}

pub fn run(target: &Target, env: Env<'_>) -> ExitCode {
    let (done, as_json) = match target {
        Target::Corpus { json } => (corpus(*json, env), *json),
        Target::Bed { db, identity, json } => (bed(db.as_deref(), *identity, *json, env), *json),
    };
    match done {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => refused(&e, as_json),
    }
}

fn corpus(as_json: bool, env: Env<'_>) -> Result<(), String> {
    let (stats, wire_format) = with_engine(env, |engine| {
        let stats = engine.stats().map_err(|e| e.to_string())?;
        Ok((stats, engine.config().budget.wire_format.clone()))
    })?;
    let tiers = ["open", "euchromatin", "heterochromatin"];
    if as_json {
        let tiers = tiers.map(|tier| (tier.to_string(), stats[tier].clone()));
        let shown = json!({
            "total_genes": stats["total_genes"],
            "total_codons": 0,
            "tier_distribution": serde_json::Map::from_iter(tiers),
            "compression_ratio": stats["compression_ratio"],
            "staleness": stats["health"],
        });
        print_wire(shown, &wire_format);
        return Ok(());
    }
    println!("total_genes: {}", stats["total_genes"]);
    println!("total_codons: 0");
    println!("compression_ratio: {}", py_str(&stats["compression_ratio"]));
    println!("tier_distribution:");
    for tier in tiers {
        println!("  {tier}: {}", stats[tier]);
    }
    println!("staleness:");
    for (name, value) in stats["health"].as_object().into_iter().flatten() {
        println!("  {name}: {}", py_str(value));
    }
    Ok(())
}

fn bed(db: Option<&Path>, identity: bool, as_json: bool, env: Env<'_>) -> Result<(), String> {
    let config = match load_config(None, env) {
        Ok(config) => Some(config),
        Err(e) if db.is_none() => return Err(e),
        // Then a store can still be looked at.
        Err(e) => {
            log::warn!("the settings cannot be read: {e}");
            None
        }
    };
    let configured = config.as_ref().map(|config| config.genome.path.as_str());
    let path = db.unwrap_or(Path::new(configured.unwrap_or_default()));
    if !path.exists() {
        return Err(format!("no such store: {}", path.display()));
    }
    let shown = Value::from(bed::describe(path, identity).map_err(|e| e.to_string())?);
    if as_json {
        let format = config.map_or("legacy".into(), |config| config.budget.wire_format);
        print_wire(shown, &format);
    } else {
        print_bed(&shown);
    }
    Ok(())
}

fn print_bed(bed: &Value) {
    let counts = ["db", "bytes", "live_gene_count", "live_fts_count"];
    for name in counts {
        println!("{name}: {}", py_str(&bed[name]));
    }
    if let Some(identity) = bed.get("live_identity_sha256") {
        println!("live_identity_sha256: {}", py_str(identity));
    }
    let events = bed["events"].as_array().map_or(&[][..], Vec::as_slice);
    if events.is_empty() {
        println!(
            "events: (none - this bed predates provenance stamping; run \
             scripts/stamp_bed_provenance.py to retro-stamp it)"
        );
        return;
    }
    println!("events: {}", events.len());
    for event in events {
        let text = |name: &str| py_str(&event[name]);
        let commit = event["git_sha"].as_str().filter(|sha| !sha.is_empty());
        println!(
            "  [{}] {} {} v{} sha={}{} ingest_c={} genes={}",
            text("id"),
            text("at_utc"),
            text("event"),
            text("cymatix_version"),
            char_prefix(commit.unwrap_or("?"), 12),
            if bed::is_dirty(event) { "+dirty" } else { "" },
            text("ingest_c"),
            text("gene_count"),
        );
        if is_true(&event["notes"]) {
            println!("        note: {}", text("notes"));
        }
    }
    let drift = bed["config_drift"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    if drift.is_empty() {
        println!("config_drift: none");
        return;
    }
    println!("config_drift:");
    for step in drift {
        let text = |name: &str| py_str(&step[name]);
        let (from, to, at) = (text("from_id"), text("to_id"), text("at_utc"));
        println!("  {from} -> {to} ({at}):");
        for (name, change) in step["changed"].as_object().into_iter().flatten() {
            let (from, to) = (py_str(&change["from"]), py_str(&change["to"]));
            println!("    {name}: {from} -> {to}");
        }
    }
}
