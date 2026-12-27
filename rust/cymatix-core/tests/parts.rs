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

/// What `choose` sends of one file.
fn shown(text: &str, question: &str, budget: usize) -> String {
    let files = [File::new(text, vec![])];
    render(text, &choose(&files, question, budget)[0])
}

#[test]
fn a_table_of_a_few_rows_comes_whole() {
    // Only its first lines have words of the question, not the row it asks for.
    let table = "The votes for the nominees were cast as set forth below:\n\n\
                 Name  Votes For Votes Against Abstentions\n\
                 Virginia C. Drosos  59,657,810 294,935  10,714,238\n\
                 Alan D. Feldman  54,760,830 5,184,437  10,721,716\n\
                 Richard A. Johnson  54,484,293 16,105,005  77,685\n\
                 Guillermo G. Marmol  54,193,921 5,753,395  10,719,667\n\
                 Darlene Nicosia  55,123,930 4,827,808  10,715,245\n\
                 Steven Oakland  55,421,657 4,524,393  10,720,933\n\
                 Ulice Payne, Jr.  54,993,396 4,950,917  10,722,670\n\
                 Kimberly Underhill  55,046,260 4,906,500  10,714,223\n\
                 Tristan Walker  55,528,794 4,419,340  10,718,849\n\
                 Dona D. Young  53,876,257 6,074,467  10,716,259\n";
    for before in 40..52 {
        let text = format!("{}{table}{}", filler("alpha", before), filler("beta", 60));
        let shown = shown(&text, "Which nominees had more votes against them?", 1300);
        assert!(shown.contains(table.trim_end()), "{before}: {shown}");
    }
}

#[test]
fn a_row_of_a_long_table_brings_the_names_of_the_columns() {
    let rows: String = (0..120)
        .map(|i| format!("| store{i} | {}.5 | {} |\n", i * 3, i * 7))
        .collect();
    let head = "| Store | Revenue 2021 | Revenue 2022 |\n|---|---|---|\n";
    let text = format!("{}\n{head}{rows}", filler("alpha", 40));
    let shown = shown(&text, "What did store97 sell?", 2000);
    assert!(shown.contains("| store97 | 291.5 | 679 |"), "{shown}");
    assert!(shown.contains(head.trim_end()), "{shown}");
}

#[test]
fn a_table_with_one_cell_on_each_line_keeps_its_head_too() {
    let rows: String = (0..100)
        .map(|i| format!("Area{}\n{},100\n{},200\n", i + 100, i + 3, i + 5))
        .collect();
    let head = "Sales by place\n(in millions)\n2022\n2021\n";
    let text = format!("{}\n{head}{rows}", filler("alpha", 40));
    let shown = shown(&text, "How much came from area188?", 2000);
    assert!(shown.contains("Area188\n91,100\n93,200"), "{shown}");
    assert!(shown.contains(head.trim_end()), "{shown}");
}

#[test]
fn a_heading_stays_with_the_text_under_it() {
    let section = "## Rollback of canaries\n\nGo back to the version before and page the owner.";
    for before in 40..52 {
        let text = format!(
            "{}\n{section}\n{}",
            filler("alpha", before),
            filler("beta", 60)
        );
        let shown = shown(&text, "How is a rollback of canaries done?", 1300);
        assert!(shown.contains(section), "{before}: {shown}");
    }
}

#[test]
fn a_file_of_one_piece_comes_whole_before_parts_of_others() {
    // The page of a filing: the question has words of its first half only.
    let page = format!(
        "Current assets of the company: 57,517\n{}Obligations due: 45,101\n",
        filler("page", 40)
    );
    let long = format!("current assets\n{}", filler("assets of a company", 200));
    let files = [File::new(&page, vec![]), File::new(&long, vec![])];
    let spans = choose(&files, "current assets of the company", 4000);
    assert_eq!(render(&page, &spans[0]), page);
    assert!(char_len(&render(&long, &spans[1])) > 600);
}

#[test]
fn a_file_of_one_piece_that_does_not_fit_gives_parts() {
    let page = format!("current assets\n{}", filler("page", 60));
    let files = [File::new(&page, vec![])];
    let shown = render(&page, &choose(&files, "current assets", 1500)[0]);
    assert!((900..1520).contains(&char_len(&shown)), "{shown}");
}

#[test]
fn a_long_table_does_not_break_the_budget() {
    let rows: String = (0..400)
        .map(|i| format!("| store{i} | {} | {} |\n", i * 3, i * 7))
        .collect();
    let text = format!("| Store | 2021 | 2022 |\n|---|---|---|\n{rows}");
    for budget in [1000, 3000, 8000] {
        let files = [File::new(&text, vec![])];
        let spans = choose(&files, "store1 store20 store300 2021", budget);
        let sent: usize = spans[0].iter().map(|s| char_len(&text[s.clone()])).sum();
        assert!(sent <= budget, "{sent} of {budget}");
    }
}

// -- In whole answers -------------------------------------------------------

const NOTES: &str = "/parity-fixture/cache/all.md";
const OTHER: &str = "/parity-fixture/cache/other.md";

/// The fixture store, with its notes about caches as the pieces of one file.
fn one_file_of_notes(config: &Config) -> (Store, TempDir) {
    notes_with(config, 0)
}

/// The same, but every third note is of another file, and the first file has
/// this many more pieces at its end.
fn notes_with(config: &Config, more: usize) -> (Store, TempDir) {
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
    let mut places = [0i64; 2];
    for (index, id) in ids.iter().enumerate() {
        let is_other = more > 0 && index % 3 == 2;
        let source = if is_other { OTHER } else { NOTES };
        let place = &mut places[usize::from(is_other)];
        db.execute(
            "UPDATE genes SET source_id = ?, promoter = json_set(promoter, '$.sequence_index', ?) \
             WHERE gene_id = ? AND json_valid(promoter)",
            params![source, *place, id],
        )
        .unwrap();
        *place += 1;
    }
    let columns: Vec<String> = db
        .prepare("SELECT name FROM pragma_table_info('genes')")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .map(Result::unwrap)
        .collect();
    let values: Vec<&str> = columns
        .iter()
        .map(|c| match c.as_str() {
            "gene_id" => "?1",
            "content" => "?2",
            "promoter" => "json_set(promoter, '$.sequence_index', ?3)",
            name => name,
        })
        .collect();
    let copy = format!(
        "INSERT INTO genes ({}) SELECT {} FROM genes WHERE gene_id = ?4",
        columns.join(", "),
        values.join(", ")
    );
    for n in 0..more {
        let (id, text) = (format!("{n:016x}"), format!("Appendix {n} of the notes."));
        let place = places[0] + n as i64;
        db.execute(&copy, params![id, text, place, ids[0]]).unwrap();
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

// -- Whole files for the first few ------------------------------------------

/// So little room that no file comes whole by itself.
fn with_whole_files(files: i64) -> Config {
    let mut config = with_parts();
    config.budget.expression_tokens = 1000;
    config.budget.whole_top_files = files;
    config
}

/// The text of each file in the answer, without its header, best file first.
fn blocks(window: &Window) -> Vec<(String, String)> {
    let parts = window.text.split("<GENE src=\"").skip(1);
    parts
        .map(|part| {
            let (source, rest) = part.split_once('"').unwrap();
            let body = rest.split_once(">\n").unwrap().1;
            let body = body.split("\n</GENE>").next().unwrap();
            (source.to_string(), body.to_string())
        })
        .collect()
}

const MORE: usize = 60;

#[test]
fn the_first_file_comes_whole_and_the_others_stay_as_they_were() {
    let (store, _dir) = notes_with(&with_whole_files(0), MORE);
    let before = ask_in(&store, &with_whole_files(0), QUERY, None);
    let after = ask_in(&store, &with_whole_files(1), QUERY, None);
    let (before, after) = (blocks(&before), blocks(&after));
    assert!(before.len() > 1, "{before:?}");
    assert!(NOTES.ends_with(&after[0].0), "{}", after[0].0);
    // Also the pieces far from every one the search found.
    for n in 0..MORE {
        let text = format!("Appendix {n} of the notes.");
        assert!(after[0].1.contains(&text), "{text}");
    }
    assert!(!after[0].1.contains("[...]"), "{}", after[0].1);
    assert!(before[0].1.contains("[...]"), "{}", before[0].1);
    assert_eq!(before[1..], after[1..]);
}

#[test]
fn a_file_too_large_for_the_limit_gives_its_parts_and_the_next_comes_whole() {
    let (store, _dir) = notes_with(&with_whole_files(0), 3000);
    let mut config = with_whole_files(2);
    let before = blocks(&ask_in(&store, &with_whole_files(0), QUERY, None));
    config.budget.context_max_chars = 30_000; // the notes have about 80,000
    let answer = ask_in(&store, &config, QUERY, None);
    assert!(
        char_len(&answer.text) <= 30_000,
        "{}",
        char_len(&answer.text)
    );
    let after = blocks(&answer);
    assert_eq!(before[0], after[0]);
    assert!(before[1].1.contains("[...]"), "{}", before[1].1);
    assert!(!after[1].1.contains("[...]"), "{}", after[1].1);
    assert_eq!(before[2..], after[2..]);
}

#[test]
fn a_whole_file_takes_nothing_from_the_others_when_room_is_short() {
    for tokens in [-500, 0, 500] {
        let mut config = with_whole_files(0);
        config.budget.ribosome_tokens = tokens; // so that something has to go
        let (store, _dir) = notes_with(&config, MORE);
        let before = blocks(&ask_in(&store, &config, QUERY, None));
        config.budget.whole_top_files = 1;
        let after = blocks(&ask_in(&store, &config, QUERY, None));
        assert_eq!(before[1..], after[1..], "{tokens}");
        assert!(!after[0].1.contains("[budget-trimmed]"), "{}", after[0].1);
        let last = format!("Appendix {} of", MORE - 1);
        assert!(after[0].1.contains(&last), "{}", after[0].1);
    }
}

#[test]
fn every_piece_of_a_whole_file_counts_as_delivered() {
    let (store, _dir) = notes_with(&with_whole_files(1), MORE);
    let after = ask_in(&store, &with_whole_files(1), QUERY, None);
    let last = format!("{:016x}", MORE - 1);
    assert!(after.gene_ids.contains(&last), "{:?}", after.gene_ids);
}

#[test]
fn whole_files_need_matching_parts() {
    let refused = |text: &str| {
        let refused = Config::parse(Some(text), &|_| None).err();
        refused.is_some_and(|e| e.to_string().contains("whole_top_files"))
    };
    assert!(refused("[budget]\nwhole_top_files = 5\n"));
    assert!(refused(
        "[budget]\nmatching_parts = true\nwhole_top_files = -1\n"
    ));
    assert!(!refused(
        "[budget]\nmatching_parts = true\nwhole_top_files = 5\n"
    ));
}
