//! `[budget] matching_parts`: files put together again, and the parts of them
//! that match the question.

mod common;

use cymatix_core::chunk::BLOCK_CHARS;
use cymatix_core::config::Config;
use cymatix_core::delivery::log_deliveries;
use cymatix_core::parts::{choose, rejoin, render, File};
use cymatix_core::pytext::char_len;
use cymatix_core::store::Store;
use cymatix_core::window::{build_window, Window, WindowRequest};
use rusqlite::{params, Connection};

use common::{config, TempDir, NOW};

fn joined(pieces: &[(&str, i64)]) -> String {
    rejoin(pieces.iter().copied()).0
}

#[test]
fn a_cut_inside_the_text_leaves_no_trace() {
    // A row of a table, cut in the middle of a number.
    let first = format!("{}| revenue | 12", "x".repeat(BLOCK_CHARS - 14));
    assert_eq!(char_len(&first), BLOCK_CHARS);
    let text = joined(&[(&first, 0), ("34 |\n| cost | 9 |", 1)]);
    assert!(text.ends_with("| revenue | 1234 |\n| cost | 9 |"));
}

#[test]
fn a_cut_between_paragraphs_gets_its_blank_line_back() {
    let text = joined(&[("Balance sheet (in millions)", 3), ("Cash | 12", 4)]);
    assert_eq!(text, "Balance sheet (in millions)\n\nCash | 12");
}

#[test]
fn a_missing_piece_is_marked() {
    let text = joined(&[("one", 0), ("three", 2)]);
    assert_eq!(text, "one\n[...]\nthree");
}

#[test]
fn each_piece_is_found_again_in_the_file() {
    let pieces = [("one", 0), ("two é", 1), ("four", 3)];
    let (text, spans) = rejoin(pieces);
    let found: Vec<&str> = spans.iter().map(|s| &text[s.clone()]).collect();
    assert_eq!(found, ["one", "two é", "four"]);
}

fn filler(name: &str, lines: usize) -> String {
    (0..lines)
        .map(|i| format!("{name} line {i} says nothing of use to anybody at all.\n"))
        .collect()
}

#[test]
fn the_answer_far_below_the_start_is_chosen() {
    let answer = "The rollback threshold for canary deploys is 2.5 percent.\n";
    let text = format!("{}{answer}{}", filler("alpha", 200), filler("beta", 200));
    let files = [File::new(&text, vec![])];
    let spans = choose(&files, "What is the canary rollback threshold?", 2000);
    let shown = render(&text, &spans[0]);
    assert!(shown.contains(answer.trim()), "{shown}");
    assert!(
        shown.starts_with("alpha line 0"),
        "the start tells what it is"
    );
    assert!(shown.contains("\n[...]\n"), "a gap is marked");
    assert!(
        char_len(&shown) <= 2000 + 3 * "\n[...]\n".len(),
        "{}",
        char_len(&shown)
    );
}

#[test]
fn short_files_come_whole() {
    let texts = ["Alpha is the first letter.", "Beta is the second."];
    let files: Vec<File> = texts.iter().map(|t| File::new(t, vec![])).collect();
    let spans = choose(&files, "nothing in common", 5000);
    for (text, spans) in texts.iter().zip(&spans) {
        assert_eq!(render(text, spans), *text);
    }
}

#[test]
fn what_the_search_found_keeps_a_part() {
    // The search found the second file by a word the question does not have.
    let first = "canary rollback threshold ".repeat(400);
    let second = format!("{}{}", filler("gamma", 100), filler("delta", 100));
    let hit = second.find("delta line 0").unwrap();
    let files = [
        File::new(&first, vec![]),
        File::new(&second, std::iter::once(hit..second.len()).collect()),
    ];
    let spans = choose(&files, "canary rollback threshold", 4000);
    assert!(render(&second, &spans[1]).contains("delta line"));
}

#[test]
fn letters_of_many_bytes_are_never_split() {
    let text = "Größe über alles – 価格は十二円。".repeat(300);
    let files = [File::new(&text, vec![])];
    for budget in [0, 1, 299, 301, 2500] {
        let spans = choose(&files, "価格 größe", budget);
        render(&text, &spans[0]);
    }
}

// -- In whole answers -------------------------------------------------------

const NOTES: &str = "/parity-fixture/cache/all.md";

/// The fixture store, with its notes about caches as the pieces of one file.
fn one_file_of_notes(config: &Config) -> (Store, TempDir) {
    let dir = TempDir::new("parts");
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    let mut find = db
        .prepare("SELECT gene_id FROM genes WHERE source_id LIKE '/parity-fixture/cache/%' ORDER BY source_id")
        .unwrap();
    let ids: Vec<String> = find
        .query_map([], |row| row.get(0))
        .unwrap()
        .map(Result::unwrap)
        .collect();
    drop(find);
    assert!(ids.len() > 3);
    for (index, id) in ids.iter().enumerate() {
        db.execute(
            "UPDATE genes SET source_id = ?, promoter = json_set(promoter, '$.sequence_index', ?) \
             WHERE gene_id = ? AND json_valid(promoter)",
            params![NOTES, index as i64, id],
        )
        .unwrap();
    }
    drop(db);
    (Store::open(&path, config).unwrap(), dir)
}

fn ask_in(store: &Store, config: &Config, query: &str, session: Option<&str>) -> Window {
    let request = WindowRequest {
        query,
        caller_class: "generic",
        delivery_session: session,
        ..WindowRequest::default()
    };
    build_window(&store.reader().unwrap(), &request, config, NOW, None).unwrap()
}

fn ask(config: &Config, query: &str) -> Window {
    let (store, _dir) = one_file_of_notes(config);
    ask_in(&store, config, query, None)
}

fn with_parts() -> Config {
    let mut config = config();
    config.budget.matching_parts = true;
    config
}

const QUERY: &str = "cache eviction policy";

#[test]
fn an_answer_has_each_file_once() {
    let window = ask(&with_parts(), QUERY);
    let mut sources: Vec<&str> = window
        .text
        .lines()
        .filter_map(|line| line.strip_prefix("<GENE src=\""))
        .filter_map(|rest| rest.split('"').next())
        .collect();
    sources.retain(|source| NOTES.ends_with(source));
    assert_eq!(sources.len(), 1, "{}", window.text);
}

#[test]
fn pieces_without_a_place_in_the_file_stay_apart() {
    // Twenty statements of one source, none of which says where it stands.
    let window = ask(&with_parts(), "identical twin statement variant tiegroup0");
    let twins = window.text.matches("tie/twins.md\"").count();
    assert!(twins > 1, "{}", window.text);
    assert!(!window.text.contains("variant a\n\ntiegroup"));
}

#[test]
fn a_session_gets_other_parts_of_a_file_but_not_the_same_text_again() {
    let mut config = with_parts();
    config.budget.expression_tokens = 1000; // not all of the file fits
    let (store, dir) = one_file_of_notes(&config);
    let first = ask_in(&store, &config, QUERY, Some("s"));
    let mut db = Connection::open(dir.path("store.db")).unwrap();
    let tx = db.transaction().unwrap();
    log_deliveries(&tx, "s", &first.new_deliveries, NOW).unwrap();
    tx.commit().unwrap();
    let says_so = |w: &Window| w.text.contains("see earlier response");
    assert!(!says_so(&first));
    assert!(says_so(&ask_in(&store, &config, QUERY, Some("s"))));
    let other = ask_in(
        &store,
        &config,
        "cache invalidation warm redis memory",
        Some("s"),
    );
    assert!(other.text.contains("cache/all.md\""), "{}", other.text);
}

#[test]
fn every_document_found_is_still_delivered() {
    let before = ask(&config(), QUERY);
    let after = ask(&with_parts(), QUERY);
    for id in &before.gene_ids {
        assert!(after.gene_ids.contains(id), "{id} is gone");
    }
    assert!(after.est_tokens <= 10_000, "{}", after.est_tokens);
}

#[test]
fn both_ways_to_deliver_more_text_at_once_are_refused() {
    let text = "[budget]\nmatching_parts = true\nfull_text_delivery = true\n";
    let refused = Config::parse(Some(text), &|_| None).err().unwrap();
    assert!(refused.to_string().contains("matching_parts"));
}
