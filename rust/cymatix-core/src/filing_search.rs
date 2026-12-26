//! Looking inside one filing. Annual reports of many companies and years say
//! the same things in the same words, and which report a page belongs to is
//! said only by its folder (`BESTBUY_2024Q2_10Q/page_0017.txt`). When a
//! question gives both the name and the year of a folder, its pieces are
//! ranked among themselves (`[retrieval] filing_search_enabled`).
//!
//! No list of companies: the names are those of the folders in the store.

use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex, PoisonError};

use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, OptionalExtension};

use crate::merge;
use crate::store::{Reader, StoreError};
use crate::tiers::PartyScope;

/// A question that fits more folders than this names none of them.
const MOST_FOLDERS: usize = 8;
/// More pieces than this are not read for one question.
const MOST_PIECES: usize = 3000;
/// How many words in a row may make up a name (`Best Buy`: `BESTBUY`).
const NAME_WORDS: usize = 3;

/// Parts of a folder's name that say what it holds, not whose it is
/// (`filing_scope._GENERIC_FOLDER_WORDS`).
const KINDS: [&str; 28] = [
    "10k",
    "10q",
    "8k",
    "20f",
    "annual",
    "report",
    "filing",
    "earnings",
    "statement",
    "financial",
    "corpus",
    "sources",
    "docs",
    "data",
    "files",
    "page",
    "pages",
    "sheet",
    "sheets",
    "table",
    "tables",
    "fy",
    "q1",
    "q2",
    "q3",
    "q4",
    "10ka",
    "10qa",
];

/// Words that say nothing about a page.
const COMMON: &str =
    "the and for that with this from have what which was were are does did how why \
    who when can will not you your any all has had but its our out use used using into than then \
    them they there their about would should could a an of to in is it on as at be by or if so do \
    no we me my up name based question answer following";

/// A folder whose name has a year in it.
struct Folder {
    /// With the separator at its end.
    path: String,
    words: Vec<String>,
    years: Vec<String>,
}

/// The folders of a store, and the state of the store they were read from.
#[derive(Default)]
pub(crate) struct Folders(Mutex<Option<Known>>);
type Known = ((i64, i64), Arc<Vec<Folder>>);

/// Pieces of the folders the question names, best first for all `texts`: the
/// question and other wordings of it. Nothing when it names none.
pub(crate) fn pieces(
    reader: &Reader<'_>,
    question: &str,
    texts: &[&str],
    party: &PartyScope,
) -> Result<Vec<String>, StoreError> {
    let years = years_in(question);
    if years.is_empty() {
        return Ok(Vec::new());
    }
    let folders = folders(reader)?;
    let paths = named(&folders, question, &years);
    if paths.is_empty() || paths.len() > MOST_FOLDERS {
        return Ok(Vec::new());
    }
    let pieces = read(reader, &paths, party)?;
    if pieces.len() > MOST_PIECES {
        return Ok(Vec::new());
    }
    let orders = ranked(&pieces, texts);
    let merged = merge::by_rank(&orders);
    Ok(merged.into_iter().map(|(id, _)| id).collect())
}

fn folders(reader: &Reader<'_>) -> Result<Arc<Vec<Folder>>, StoreError> {
    let last = reader
        .connection()
        .prepare_cached("SELECT rowid FROM genes ORDER BY rowid DESC LIMIT 1")?
        .query_row([], |row| row.get(0))
        .optional()?;
    let state = (reader.corpus_size()?, last.unwrap_or(0));
    let known = &reader.folders().0;
    let mut known = known.lock().unwrap_or_else(PoisonError::into_inner);
    if let Some((_, folders)) = known.as_ref().filter(|(at, _)| *at == state) {
        return Ok(folders.clone());
    }
    let mut seen: HashSet<String> = HashSet::new();
    let mut found = Vec::new();
    let mut statement = reader
        .connection()
        .prepare("SELECT DISTINCT source_id FROM genes WHERE source_id IS NOT NULL")?;
    let mut rows = statement.query([])?;
    while let Some(row) = rows.next()? {
        // A path that is no text is not one of a folder with a name.
        let Ok(source) = row.get_ref(0)?.as_str() else {
            continue;
        };
        let Some(end) = source.rfind(['/', '\\']) else {
            continue;
        };
        let path = &source[..=end];
        if !seen.contains(path) {
            seen.insert(path.to_string());
            found.extend(folder(path));
        }
    }
    let found = Arc::new(found);
    *known = Some((state, found.clone()));
    Ok(found)
}

fn folder(path: &str) -> Option<Folder> {
    let name = path[..path.len() - 1].rsplit(['/', '\\']).next()?;
    let (mut words, mut years) = (Vec::new(), Vec::new());
    for part in alphanumeric(name) {
        match year_of_part(&part) {
            Some(year) => years.push(year.to_string()),
            None if KINDS.contains(&part.as_str()) => {}
            None => words.push(part),
        }
    }
    let has_name = words.iter().any(|w| w.len() > 1) && !years.is_empty();
    has_name.then(|| Folder {
        path: path.to_string(),
        words,
        years,
    })
}

/// `2024` in `2024` and in `2024q2`.
fn year_of_part(part: &str) -> Option<&str> {
    let (year, quarter) = part.split_at_checked(4)?;
    let is_quarter = matches!(quarter, "" | "q1" | "q2" | "q3" | "q4");
    (is_year(year) && is_quarter).then_some(year)
}

fn is_year(text: &str) -> bool {
    let is_number = text.len() == 4 && text.bytes().all(|b| b.is_ascii_digit());
    is_number && (text.starts_with("19") || text.starts_with("20"))
}

/// Runs of letters and digits, in lower case.
fn alphanumeric(text: &str) -> Vec<String> {
    let parts = text.split(|c: char| !c.is_ascii_alphanumeric());
    let parts = parts.filter(|part| !part.is_empty());
    parts.map(str::to_ascii_lowercase).collect()
}

/// The years a question is about: `2018`, `FY2018`, `FY 18`, `FY'18`.
fn years_in(question: &str) -> Vec<String> {
    let mut years = Vec::new();
    let mut after_fy = false;
    for part in question.split_inclusive(|c: char| !(c.is_alphanumeric() || c == '_')) {
        let end = part.trim_end_matches(|c: char| !(c.is_alphanumeric() || c == '_'));
        let gap = &part[end.len()..];
        let word = end.to_lowercase();
        let fiscal = word.strip_prefix("fy").or(after_fy.then_some(&*word));
        if is_year(&word) {
            years.push(word.clone());
        } else if let Some(year) = fiscal.filter(|y| y.bytes().all(|b| b.is_ascii_digit())) {
            if is_year(year) {
                years.push(year.to_string());
            } else if let (2, Ok(short)) = (year.len(), year.parse::<u32>()) {
                years.push(format!("{}{short:02}", if short < 50 { 20 } else { 19 }));
            }
        }
        let is_joint = gap
            .chars()
            .all(|c| c.is_whitespace() || ['\'', '"', '\u{2019}'].contains(&c));
        after_fy = is_joint && (word == "fy" || (after_fy && word.is_empty()));
    }
    years
}

/// The folders whose name and year are both in the question.
fn named<'f>(folders: &'f [Folder], question: &str, years: &[String]) -> Vec<&'f str> {
    let words = alphanumeric(question);
    let mut said: HashSet<String> = HashSet::new();
    for many in 1..=NAME_WORDS {
        said.extend(words.windows(many).map(<[String]>::concat));
    }
    let single: HashSet<&String> = words.iter().collect();
    let is_named = |folder: &&Folder| {
        let mut parts = folder.words.iter().filter(|word| word.len() > 1);
        folder.years.iter().any(|year| years.contains(year))
            && (said.contains(&folder.words.concat()) || parts.all(|word| single.contains(word)))
    };
    let named = folders.iter().filter(is_named);
    named.map(|folder| folder.path.as_str()).collect()
}

fn read(
    reader: &Reader<'_>,
    paths: &[&str],
    party: &PartyScope,
) -> Result<Vec<(String, String)>, StoreError> {
    let sql = format!(
        "SELECT g.gene_id, g.content FROM genes g WHERE g.source_id >= ? AND g.source_id < ? \
         AND g.chromatin < 2 {} LIMIT {}",
        party.clause(),
        MOST_PIECES + 1
    );
    let mut statement = reader.connection().prepare_cached(&sql)?;
    let mut pieces: Vec<(String, String)> = Vec::new();
    for path in paths {
        let range = [path.to_string(), format!("{path}\u{ffff}")];
        let params = range.into_iter().map(Sql::Text).chain(party.params());
        let mut rows = statement.query(params_from_iter(params))?;
        while let Some(row) = rows.next()? {
            let content: Option<String> = row.get(1)?;
            pieces.push((row.get(0)?, content.unwrap_or_default()));
        }
        if pieces.len() > MOST_PIECES {
            break;
        }
    }
    reader.keep_visible(&mut pieces, |(id, _)| id)?;
    pieces.sort_unstable();
    pieces.dedup_by(|a, b| a.0 == b.0);
    Ok(pieces)
}

/// Lower-case words and numbers, with `netIncome` as two.
fn words_of(text: &str, mut each: impl FnMut(&str)) {
    let mut word = String::new();
    let mut last = ' ';
    for c in text.chars().chain([' ']) {
        let joins = match (last, c) {
            (l, c) if l.is_ascii_digit() && c.is_ascii_digit() => true,
            (l, c) if l.is_ascii_alphabetic() && c.is_ascii_alphabetic() => {
                !(l.is_ascii_lowercase() && c.is_ascii_uppercase())
            }
            _ => false,
        };
        if !joins && !word.is_empty() {
            if word.len() > 1 {
                each(&word);
            }
            word.clear();
        }
        if c.is_ascii_alphanumeric() {
            word.push(c.to_ascii_lowercase());
        }
        last = c;
    }
}

/// BM25 of the pieces for each text. How rare a word is, is counted in these
/// pieces alone: every page of a filing names the company.
fn ranked(pieces: &[(String, String)], texts: &[&str]) -> Vec<Vec<String>> {
    const K1: f64 = 1.2;
    const B: f64 = 0.75;
    let common: HashSet<&str> = COMMON.split_whitespace().collect();
    // Every word that is asked for gets a number.
    let mut numbers: HashMap<String, usize> = HashMap::new();
    let mut asked: Vec<Vec<usize>> = Vec::new();
    for text in texts {
        let mut words = Vec::new();
        words_of(text, |word| {
            if !common.contains(word) {
                let next = numbers.len();
                words.push(*numbers.entry(word.to_string()).or_insert(next));
            }
        });
        words.sort_unstable();
        words.dedup();
        asked.push(words);
    }
    let mut counts = vec![vec![0u32; numbers.len()]; pieces.len()];
    let mut lengths = vec![0usize; pieces.len()];
    for ((_, content), (counts, length)) in pieces.iter().zip(counts.iter_mut().zip(&mut lengths)) {
        words_of(content, |word| {
            if let Some(number) = numbers.get(word) {
                counts[*number] += 1;
            } else if common.contains(word) {
                return;
            }
            *length += 1;
        });
    }
    let total = pieces.len() as f64;
    let mean = (lengths.iter().sum::<usize>() as f64 / total.max(1.0)).max(1.0);
    let rarity: Vec<f64> = (0..numbers.len())
        .map(|word| {
            let with = counts.iter().filter(|c| c[word] > 0).count() as f64;
            (1.0 + (total - with + 0.5) / (with + 0.5)).ln()
        })
        .collect();
    let order = |words: &Vec<usize>| {
        let mut scored: Vec<(f64, &String)> = Vec::new();
        for ((id, _), (counts, length)) in pieces.iter().zip(counts.iter().zip(&lengths)) {
            let norm = K1 * (1.0 - B + B * *length as f64 / mean);
            let score = words.iter().map(|word| {
                let count = f64::from(counts[*word]);
                rarity[*word] * count * (K1 + 1.0) / (count + norm)
            });
            scored.push((score.sum(), id));
        }
        scored.retain(|(score, _)| *score > 0.0);
        scored.sort_by(|a, b| {
            let by_score = b.0.partial_cmp(&a.0).unwrap_or(Ordering::Equal);
            by_score.then_with(|| a.1.cmp(b.1))
        });
        scored.into_iter().map(|(_, id)| id.clone()).collect()
    };
    asked.iter().map(order).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn years_are_read_as_people_write_them() {
        let years = |text| years_in(text).join(" ");
        assert_eq!(years("sales in 2018 and FY2019, FY20"), "2018 2019 2020");
        assert_eq!(years("FY'18, fy 17 or FY \u{2019}16"), "2018 2017 2016");
        assert_eq!(years("FY98"), "1998");
        assert_eq!(years("20181 pages, 1800, FY, item 18, x2018, FY123"), "");
        assert_eq!(years("the fy report has 18 pages"), "");
    }

    #[test]
    fn a_folder_is_named_by_owner_and_year() {
        let folders: Vec<Folder> = [
            "C:\\f\\BESTBUY_2023_10K\\",
            "C:\\f\\BESTBUY_2024Q2_10Q\\",
            "/f/3M_2018_10K/",
            "/f/BEST_2023/",
            "/f/2023/",
            "/f/notes/",
        ]
        .into_iter()
        .filter_map(folder)
        .collect();
        assert_eq!(folders.len(), 4);
        let named = |question: &str| named(&folders, question, &years_in(question)).join(" ");
        assert_eq!(
            named("Best Buy's margin in FY2023?"),
            "C:\\f\\BESTBUY_2023_10K\\ /f/BEST_2023/"
        );
        assert_eq!(named("bestbuy Q2 of FY2024"), "C:\\f\\BESTBUY_2024Q2_10Q\\");
        assert_eq!(named("3M capex in 2018"), "/f/3M_2018_10K/");
        assert_eq!(named("3M capex in 2017"), "");
        assert_eq!(named("capex in 2018"), "");
    }

    #[test]
    fn the_words_of_a_filing_are_rare_in_that_filing() {
        let piece = |id: &str, text: &str| (id.to_string(), text.to_string());
        let pieces = [
            piece("a", "Acme net revenue and netIncome of Acme"),
            piece("b", "Acme Acme Acme"),
            piece("c", "nothing"),
        ];
        let orders = ranked(&pieces, &["Acme net income", "nothing at all", "zzz"]);
        assert_eq!(orders, [vec!["a", "b"], vec!["c"], vec![]]);
    }
}
