//! `[ingestion] squeeze_tables`

mod common;

use std::borrow::Cow;
use std::sync::Arc;

use cymatix_core::clock::FixedClock;
use cymatix_core::ingest::{Ingestor, Item};
use cymatix_core::tables::squeeze;
use cymatix_core::upsert::GateRules;
use cymatix_core::writer::Writer;
use rusqlite::Connection;

use common::{config, TempDir, NOW};

const PADDED: &str = "\
Table 5 Results

| Indicator                      |    % | Level   |
|:-------------------------------|-----:|---------|
| Falls risk assessment          | 97.8 | Good    |
| Bone  density within 12 weeks  | 55.2 |         |

After it.
";

#[test]
fn the_padding_of_a_table_goes() {
    let squeezed = "\
Table 5 Results

| Indicator | % | Level |
|:---|---:|---|
| Falls risk assessment | 97.8 | Good |
| Bone  density within 12 weeks | 55.2 | |

After it.
";
    assert_eq!(squeeze(PADDED), squeezed);
    assert!(matches!(squeeze(squeezed), Cow::Borrowed(_)));
}

#[test]
fn line_ends_and_escaped_bars_stay() {
    let text = "| a   | b \\|   c   |\r\n|-----|-----|\r\n|  1  |     2 |";
    let squeezed = "| a | b \\|   c |\r\n|---|---|\r\n| 1 | 2 |";
    assert_eq!(squeeze(text), squeezed);
}

#[test]
fn everything_else_stays() {
    let table = "| a    | b    |\n|------|------|\n| 1    | 2    |\n";
    for text in [
        format!("```\n{table}```\n"),
        format!("~~~~ text\n```\n{table}~~~~\n"),
        table.lines().map(|line| format!("    {line}\n")).collect(),
        // No line of dashes, so nothing says that it is a table.
        "| a    | b    |\n| 1    | 2    |\n".into(),
        "a    b\n------\n1    2\n".into(),
        "x   |   y\n----|----\n".into(),
        String::new(),
    ] {
        assert!(matches!(squeeze(&text), Cow::Borrowed(_)), "{text}");
    }
    // The code block is over.
    let after = format!("```\nx\n```\n{table}");
    assert!(matches!(squeeze(&after), Cow::Owned(_)));
}

/// What the store holds of a text.
fn stored(squeeze_tables: bool, content_type: &str) -> String {
    let dir = TempDir::new("tables");
    let mut config = config();
    assert!(!config.ingestion.squeeze_tables);
    config.ingestion.squeeze_tables = squeeze_tables;
    let config = Arc::new(config);
    let rules = Arc::new(GateRules::new(&config).unwrap());
    let ingestor = Ingestor::new(config.clone(), rules, Arc::new(FixedClock(NOW)), &|_| None);
    let item = Item {
        text: PADDED,
        content_type,
        metadata: None,
    };
    let path = dir.path("genome.db");
    let writer = Writer::open(&path, &config, NOW).unwrap();
    let tagged = ingestor.prepare(&item).unwrap();
    assert_eq!(ingestor.store(&writer, tagged, None).unwrap().len(), 1);
    drop(writer);
    let db = Connection::open(&path).unwrap();
    db.query_row("SELECT content FROM genes", [], |row| row.get(0))
        .unwrap()
}

#[test]
fn only_the_setting_changes_what_is_stored() {
    assert_eq!(stored(true, "text"), squeeze(PADDED).trim());
    assert_eq!(stored(false, "text"), PADDED.trim());
    assert_eq!(stored(true, "code"), PADDED.trim());
}
