//! Answers that people marked right or wrong, and from when on a store may say
//! know because of them (`[know] require_marks`), or no longer because of its own
//! estimate (`[know] self_calibrate`).
//!
//! The marks say how often answers are right, by how well they match compared
//! with the store's past questions. That holds only for questions drawn at
//! random, so only those count, and a draw counts once all of it is marked:
//! else leaving out the hard ones would make a store look good. What is open
//! again later counts as wrong meanwhile. What the store learned from questions
//! is left out of the answers that are judged: it changes with every question,
//! and marks would never settle. The rule and its test:
//! `docs/benchmarks/2026-12-26-know-self-calibration-marks.md`.

use std::collections::{BTreeMap, HashSet};
use std::fmt;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

use crate::assemble::sha256_hex;
use crate::config::Config;
use crate::know_own::{answer_to, Calibration, Way, MOST_QUESTIONS, TARGET};
use crate::pytext::char_prefix;
use crate::sidecars;
use crate::store::{Reader, Store, StoreError};

/// With fewer the rule was not tested.
pub const FEWEST_MARKS: usize = 30;
/// The newest ones count. With more it was not tested either.
const MOST_MARKS: usize = 200;
/// So many questions are drawn at most before the last ones are marked.
pub const MOST_DRAWN: usize = 10;
/// How likely it has to be that [`TARGET`] is kept.
const SURE: f64 = 0.90;
/// An estimate is silent when it is less likely than this that enough of it is
/// right (`docs/benchmarks/2026-12-26-know-estimated.md`).
const GOOD_ENOUGH: f64 = 0.80;
const SURE_OF_ESTIMATE: f64 = 0.70;
/// Fewer checked answers do not silence it.
pub const FEWEST_CHECKED: usize = 10;
/// So many are asked for.
const CHECKS: usize = 30;
/// Marks on random questions say little about the few answers that are called
/// known, so they have to be this clear.
const HARDLY: f64 = 0.10;
/// How much of a document is shown to who marks.
const SHOWN_CHARS: usize = 600;

// -- The rule --------------------------------------------------------------------

/// The shares of questions that can be let through.
const SHARES: [f64; 20] = [
    0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85,
    0.9, 0.95, 1.0,
];

/// One way in which the chance of a right answer can depend on its place:
/// `logistic(a + b * z)`, `z` being the place as a normal deviate.
struct Curve {
    a: f64,
    b: f64,
    /// How likely it is before there are marks, as a logarithm.
    before: f64,
    /// The share of right ones among each of the best [`SHARES`].
    right: [f64; SHARES.len()],
}

static CURVES: LazyLock<Vec<Curve>> = LazyLock::new(|| {
    const STEPS: usize = 200;
    let step = |i: usize| normal_deviate((i as f64 + 0.5) / STEPS as f64);
    let deviates: Vec<f64> = (0..STEPS).rev().map(step).collect();
    let mut curves = Vec::new();
    for i in 0..61 {
        for j in 0..36 {
            let (a, b) = (-5.0 + 0.2 * f64::from(i), -0.5 + 0.1 * f64::from(j));
            let mut sum = 0.0;
            let mut sums = Vec::with_capacity(STEPS);
            for z in &deviates {
                sum += logistic(a + b * z);
                sums.push(sum);
            }
            curves.push(Curve {
                a,
                b,
                before: -(a / 1.5).powi(2) / 2.0 - ((b - 0.4) / 0.4).powi(2) / 2.0,
                right: SHARES.map(|share| {
                    let best = (STEPS as f64 * share).round() as usize;
                    sums[best - 1] / best as f64
                }),
            });
        }
    }
    curves
});

fn logistic(x: f64) -> f64 {
    1.0 / (1.0 + (-x).exp())
}

/// The largest share of questions that may be called known, and how many of
/// these are likely right. A mark is the place of its answer among past
/// questions, from 0 to 1, and whether it is right. `own` is the share that
/// the store lets through by itself: it stays unless the marks speak against
/// it.
pub fn best_share(marks: &[(f64, bool)], own: f64) -> (f64, f64) {
    let after = After::new(marks);
    let holds = |at: usize| after.holds(at, TARGET);
    let best = (0..SHARES.len()).rev().find(|at| holds(*at) >= SURE);
    if own > 0.0 && best.is_none_or(|at| SHARES[at] < own) {
        let near = nearest(own);
        if holds(near) >= 0.5 {
            return (own, after.expected(near));
        }
    }
    best.map_or((0.0, 0.0), |at| (SHARES[at], after.expected(at)))
}

/// How likely it is that at least `right` of the best `share` of the questions
/// are right.
pub fn chance_of(marks: &[(f64, bool)], share: f64, right: f64) -> f64 {
    After::new(marks).holds(nearest(share), right)
}

fn nearest(share: f64) -> usize {
    let apart = |at: &usize| (SHARES[*at] - share).abs();
    let near = (0..SHARES.len()).min_by(|a, b| apart(a).total_cmp(&apart(b)));
    near.expect("there are shares")
}

/// How likely each curve is after some marks.
struct After(Vec<f64>);

impl After {
    fn new(marks: &[(f64, bool)]) -> Self {
        let marks: Vec<(f64, bool)> = marks
            .iter()
            .map(|(place, right)| (normal_deviate(place.clamp(1e-3, 1.0 - 1e-3)), *right))
            .collect();
        let mut chances: Vec<f64> = CURVES
            .iter()
            .map(|curve| {
                let fits = |(z, right): &(f64, bool)| {
                    let x = curve.a + curve.b * z;
                    logistic(if *right { x } else { -x }).ln()
                };
                curve.before + marks.iter().map(fits).sum::<f64>()
            })
            .collect();
        let most = chances.iter().copied().fold(f64::MIN, f64::max);
        chances.iter_mut().for_each(|c| *c = (*c - most).exp());
        let all: f64 = chances.iter().sum();
        chances.iter_mut().for_each(|c| *c /= all);
        Self(chances)
    }

    fn over(&self, of: impl Fn(&Curve) -> f64) -> f64 {
        let parts = CURVES.iter().zip(&self.0);
        parts.map(|(curve, chance)| chance * of(curve)).sum()
    }

    fn holds(&self, at: usize, right: f64) -> f64 {
        self.over(|curve| f64::from(u8::from(curve.right[at] >= right)))
    }

    fn expected(&self, at: usize) -> f64 {
        self.over(|curve| curve.right[at])
    }
}

/// Which value a normally distributed one stays below with the chance `p`
/// (Acklam's approximation, good to nine digits).
#[allow(clippy::excessive_precision)]
fn normal_deviate(p: f64) -> f64 {
    const A: [f64; 6] = [
        -3.969683028665376e+01,
        2.209460984245205e+02,
        -2.759285104469687e+02,
        1.383577518672690e+02,
        -3.066479806614716e+01,
        2.506628277459239e+00,
    ];
    const B: [f64; 6] = [
        -5.447609879822406e+01,
        1.615858368580409e+02,
        -1.556989798598866e+02,
        6.680131188771972e+01,
        -1.328068155288572e+01,
        1.0,
    ];
    const C: [f64; 6] = [
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e+00,
        -2.549732539343734e+00,
        4.374664141464968e+00,
        2.938163982698783e+00,
    ];
    const D: [f64; 5] = [
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e+00,
        3.754408661907416e+00,
        1.0,
    ];
    let polynomial = |of: &[f64], x: f64| of.iter().fold(0.0, |sum, c| sum * x + c);
    let tail = |p: f64| {
        let q = (-2.0 * p.ln()).sqrt();
        polynomial(&C, q) / polynomial(&D, q)
    };
    if p < 0.02425 {
        tail(p)
    } else if p > 1.0 - 0.02425 {
        -tail(1.0 - p)
    } else {
        let q = p - 0.5;
        polynomial(&A, q * q) * q / polynomial(&B, q * q)
    }
}

// -- What the marks of a store say ---------------------------------------------------

/// What they say about one kind of answer.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Marked {
    /// How many marks count.
    pub counted: usize,
    /// For how many of these the answer is right.
    pub right: usize,
    /// The share of questions that is called known; 0 for none.
    pub share: f64,
    /// These are the ones that the store lets through by itself.
    pub is_own_cut: bool,
    /// The share of right ones among them, as far as the marks tell.
    pub expected: f64,
    /// How many answers that the store called known were checked.
    pub checked: usize,
    pub checked_right: usize,
    /// The marks speak against the store's own estimate.
    pub is_silent: bool,
}

/// Kept with the calibration. It holds no question and no text.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Marks {
    /// Tells whether the marks are still those it was made from.
    made_from: String,
    /// The marks that are open again, because the answer now holds what nobody
    /// has judged, and how often each had been changed.
    pub lapsed: BTreeMap<i64, i64>,
    context: Marked,
    packet: Marked,
}

impl Marks {
    pub fn of(&self, way: Way) -> &Marked {
        match way {
            Way::Context => &self.context,
            Way::Packet => &self.packet,
        }
    }

    fn is_open_again(&self, row: &Row) -> bool {
        self.lapsed.get(&row.id) == Some(&row.changes)
    }
}

/// What the marks say now, if that is not what `made` has. `None` also when
/// `rest` wants to stop.
pub(crate) fn judge(
    store: &Store,
    config: &Config,
    made: &Calibration,
    now: f64,
    rest: &dyn Fn(Duration) -> bool,
) -> Result<Option<Marks>, StoreError> {
    let reader = store.reader()?;
    let rows = rows(reader.connection())?;
    if rows.is_empty() && made.marks.is_none() {
        return Ok(None);
    }
    let random = counting(&rows, Draw::Random);
    let check = counting(&rows, Draw::Check);
    let mut rows = random.clone();
    rows.extend(
        check
            .iter()
            .filter(|c| !random.iter().any(|r| r.id == c.id)),
    );
    let made_from = fingerprint(reader.connection(), &rows)?;
    if made
        .marks
        .as_ref()
        .is_some_and(|m| m.made_from == made_from)
    {
        return Ok(None);
    }
    drop(reader);
    let mut lapsed = BTreeMap::new();
    let ids = |rows: &[&Row]| rows.iter().map(|row| row.id).collect::<HashSet<i64>>();
    let (random, check) = (ids(&random), ids(&check));
    // Of each kind of answer the marks on random questions, and those on answers
    // that the store calls known.
    let mut of_way = [(); 2].map(|()| (Vec::new(), Vec::new()));
    for row in rows {
        let started = Instant::now();
        let reader = store.reader()?;
        for (way, (marks, checked)) in [Way::Context, Way::Packet].into_iter().zip(&mut of_way) {
            let answer = answer_to(&reader, config, way, &row.question, now)?;
            // The calibration left out such questions as well.
            let Some((look, delivered)) = answer else {
                continue;
            };
            let is_right = delivered.iter().any(|id| row.documents.contains(id));
            if !is_right && delivered.iter().any(|id| !row.shown.contains(id)) {
                lapsed.insert(row.id, row.changes);
            }
            let rule = made.rule(way);
            let mark = (rule.place(rule.rate(&look.target)), is_right);
            if random.contains(&row.id) {
                marks.push(mark);
            }
            if check.contains(&row.id) && rule.known(&look.target).is_some() {
                checked.push(mark);
            }
        }
        drop(reader);
        if !rest(started.elapsed()) {
            return Ok(None);
        }
    }
    let [context, packet] = of_way;
    let marked = |way: Way, marks: Vec<(f64, bool)>, checked: Vec<(f64, bool)>| {
        let rule = made.rule(way);
        let own = rule.cut.map_or(0.0, |_| rule.know);
        let (share, expected) = match marks.len() {
            0..FEWEST_MARKS => (0.0, 0.0),
            _ => best_share(&marks, own),
        };
        let right = |marks: &[(f64, bool)]| marks.iter().filter(|(_, right)| *right).count();
        let is_silent = own > 0.0
            && match (checked.len(), marks.len()) {
                (FEWEST_CHECKED.., _) => chance_of(&checked, own, GOOD_ENOUGH) < SURE_OF_ESTIMATE,
                (_, FEWEST_MARKS..) => chance_of(&marks, own, GOOD_ENOUGH) < HARDLY,
                _ => false,
            };
        Marked {
            counted: marks.len(),
            right: right(&marks),
            checked: checked.len(),
            checked_right: right(&checked),
            is_silent,
            share,
            is_own_cut: share > 0.0 && share == own,
            expected,
        }
    };
    Ok(Some(Marks {
        made_from,
        lapsed,
        context: marked(Way::Context, context.0, context.1),
        packet: marked(Way::Packet, packet.0, packet.1),
    }))
}

/// Of the drawn questions the newest whose draw was marked as a whole.
fn counting(rows: &[Row], draw: Draw) -> Vec<&Row> {
    let is_untouched = |row: &&Row| !row.was_marked;
    let unfinished: HashSet<i64> = rows
        .iter()
        .filter(is_untouched)
        .filter_map(|r| r.batch_of(draw))
        .collect();
    let mut rows: Vec<&Row> = rows
        .iter()
        .filter(|row| {
            let batch = row.batch_of(draw);
            batch.is_some_and(|batch| !unfinished.contains(&batch))
        })
        .collect();
    rows.sort_by_key(|row| std::cmp::Reverse((row.batch_of(draw), row.id)));
    rows.truncate(MOST_MARKS);
    rows
}

/// Moves when a mark does, and when a document that somebody named is gone.
fn fingerprint(conn: &Connection, rows: &[&Row]) -> Result<String, StoreError> {
    let sql =
        "SELECT EXISTS (SELECT 1 FROM genes WHERE gene_id = ? AND COALESCE(chromatin, 0) < 2)";
    let mut find = conn.prepare_cached(sql)?;
    let mut all = Vec::new();
    for row in rows {
        let is_there = |id: &String| find.query_row([id], |found| found.get::<_, bool>(0));
        let there: Vec<bool> = row
            .documents
            .iter()
            .map(is_there)
            .collect::<Result<_, _>>()?;
        all.push(json!([row.id, row.changes, there]));
    }
    Ok(sha256_hex(&Value::from(all).to_string()))
}

// -- The marks themselves ----------------------------------------------------------------

/// Why nothing was drawn or marked.
#[derive(Debug)]
pub enum NotMarked {
    /// The store must not change.
    Frozen,
    /// A mark counts for the whole store, of which the caller may see a part.
    Limited,
    /// The request makes no sense.
    Refused(String),
    Failed(StoreError),
}

impl fmt::Display for NotMarked {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Frozen => f.write_str("this store is read-only or frozen, so it takes no marks"),
            Self::Limited => {
                f.write_str("marks are about the whole store, of which you may see a part")
            }
            Self::Refused(why) => f.write_str(why),
            Self::Failed(e) => e.fmt(f),
        }
    }
}

impl From<StoreError> for NotMarked {
    fn from(e: StoreError) -> Self {
        Self::Failed(e)
    }
}

/// From what questions are drawn. A question can be in both, with one mark.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Draw {
    /// All in the log, for the strict rule.
    Random,
    /// Those whose answers the store calls known, to check its estimate. They
    /// say nothing about the others, so the strict rule must not see them.
    Check,
}

impl Draw {
    fn column(self) -> &'static str {
        match self {
            Self::Random => "batch",
            Self::Check => "check_batch",
        }
    }
}

/// A question, and what somebody said about the answers to it.
#[derive(Debug, Clone)]
pub(crate) struct Row {
    pub id: i64,
    pub question: String,
    /// The draw it came with. `None`: somebody picked it, so it says nothing
    /// about other questions.
    batch: Option<i64>,
    /// The same for a check.
    check_batch: Option<i64>,
    /// The documents that were there to judge.
    shown: Vec<String>,
    /// `right`, `wrong` or `unsure`; `None` while it is open.
    verdict: Option<String>,
    /// The right ones among them.
    documents: Vec<String>,
    /// It had a mark at some time.
    was_marked: bool,
    changes: i64,
}

/// Made with the first mark, so that a store nobody marks stays as it was.
const TABLE: &str = "CREATE TABLE IF NOT EXISTS know_marks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    question   TEXT NOT NULL UNIQUE,
    batch      INTEGER,
    check_batch INTEGER,
    shown      TEXT NOT NULL,
    verdict    TEXT,
    documents  TEXT NOT NULL DEFAULT '[]',
    was_marked INTEGER NOT NULL DEFAULT 0,
    changes    INTEGER NOT NULL DEFAULT 0,
    marked_at  REAL
)";

pub(crate) fn rows(conn: &Connection) -> Result<Vec<Row>, StoreError> {
    let sql = "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'know_marks')";
    if !conn.query_row(sql, [], |row| row.get::<_, bool>(0))? {
        return Ok(Vec::new());
    }
    let ids = |text: String| serde_json::from_str::<Vec<String>>(&text).unwrap_or_default();
    let sql = "SELECT id, question, batch, shown, verdict, documents, was_marked, changes, \
               check_batch FROM know_marks ORDER BY id";
    let mut find = conn.prepare(sql)?;
    let found = find.query_map([], |row| {
        Ok(Row {
            id: row.get(0)?,
            question: row.get(1)?,
            batch: row.get(2)?,
            shown: ids(row.get(3)?),
            verdict: row.get(4)?,
            documents: ids(row.get(5)?),
            was_marked: row.get(6)?,
            changes: row.get(7)?,
            check_batch: row.get(8)?,
        })
    })?;
    Ok(found.collect::<rusqlite::Result<_>>()?)
}

/// The drawn questions that somebody has to mark, the oldest first.
pub(crate) fn open<'r>(rows: &'r [Row], marks: Option<&Marks>, draw: Draw) -> Vec<&'r Row> {
    let again = |row: &Row| marks.is_some_and(|marks| marks.is_open_again(row));
    rows.iter()
        .filter(|row| row.batch_of(draw).is_some())
        .filter(|row| row.verdict.is_none() || again(row))
        .collect()
}

/// The newest questions of the log, each once, that were not drawn yet, in
/// random order.
pub(crate) fn undrawn(
    conn: &Connection,
    rows: &[Row],
    draw: Draw,
) -> Result<Vec<String>, StoreError> {
    let drawn = rows.iter().filter(|row| row.batch_of(draw).is_some());
    let drawn: HashSet<&str> = drawn.map(|row| row.question.as_str()).collect();
    let sql = "SELECT query FROM health_log WHERE query != '' GROUP BY query \
               ORDER BY MAX(id) DESC LIMIT ?";
    let mut find = conn.prepare(sql)?;
    let mut found: Vec<String> = find
        .query_map([MOST_QUESTIONS as i64], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    found.retain(|question| !drawn.contains(question.as_str()));
    for last in (1..found.len()).rev() {
        let mut random = [0; 8];
        getrandom::fill(&mut random)
            .map_err(|e| StoreError::Write(format!("nothing can be drawn at random: {e}")))?;
        let at = (u64::from_le_bytes(random) % (last as u64 + 1)) as usize;
        found.swap(last, at);
    }
    Ok(found)
}

/// Without it no answer can be rated, so a mark would never count.
pub(crate) fn check_index(reader: &Reader<'_>, config: &Config) -> Result<(), NotMarked> {
    match sidecars::text_index(reader, config)? {
        Some(_) => Ok(()),
        None => {
            let why = "this store has no full-text index yet, which marks need; try again later";
            Err(NotMarked::Refused(why.into()))
        }
    }
}

/// What both kinds of answers to a question hold, for somebody to judge.
/// `None` when they hold nothing, or when `known_by` calls neither known.
pub(crate) fn shown(
    reader: &Reader<'_>,
    config: &Config,
    known_by: Option<&Calibration>,
    question: &str,
    now: f64,
) -> Result<Option<Vec<Value>>, StoreError> {
    let mut ids: Vec<String> = Vec::new();
    let mut is_known = false;
    for way in [Way::Context, Way::Packet] {
        let Some((look, delivered)) = answer_to(reader, config, way, question, now)? else {
            continue;
        };
        is_known |= known_by.is_none_or(|made| made.rule(way).known(&look.target).is_some());
        for id in delivered {
            if !ids.contains(&id) {
                ids.push(id);
            }
        }
    }
    if !is_known {
        return Ok(None);
    }
    let documents = reader.documents(&ids, now)?;
    let show = |id: &String| {
        let document = documents.get(id)?;
        Some(json!({
            "gene_id": id,
            "source_id": document.source_id,
            "preview": char_prefix(&document.content, SHOWN_CHARS),
        }))
    };
    let shown: Vec<Value> = ids.iter().filter_map(show).collect();
    Ok((!shown.is_empty()).then_some(shown))
}

fn ids_of(shown: &[Value]) -> String {
    let ids: Vec<&Value> = shown.iter().map(|document| &document["gene_id"]).collect();
    json!(ids).to_string()
}

/// Writes down a draw, unless another one is unfinished by now.
pub(crate) fn add_draw(
    tx: &Transaction<'_>,
    drawn: &[(String, Vec<Value>)],
    draw: Draw,
) -> Result<(), StoreError> {
    tx.execute_batch(TABLE)?;
    let column = draw.column();
    let sql = format!(
        "SELECT EXISTS (SELECT 1 FROM know_marks WHERE {column} IS NOT NULL AND NOT was_marked)"
    );
    if tx.query_row(&sql, [], |row| row.get(0))? {
        return Ok(());
    }
    let sql = format!("SELECT COALESCE(MAX({column}), 0) + 1 FROM know_marks");
    let batch: i64 = tx.query_row(&sql, [], |row| row.get(0))?;
    for (question, shown) in drawn {
        // A mark that is there already was about what was shown then.
        tx.execute(
            &format!(
                "INSERT INTO know_marks (question, {column}, shown) VALUES (?1, ?2, ?3) \
                 ON CONFLICT (question) DO UPDATE SET {column} = ?2"
            ),
            params![question, batch, ids_of(shown)],
        )?;
    }
    Ok(())
}

/// Notes what somebody is about to judge. A mark from before is gone with it.
pub(crate) fn offer(tx: &Transaction<'_>, id: i64, shown: &[Value]) -> Result<(), StoreError> {
    tx.execute(
        "UPDATE know_marks SET shown = ?2, documents = '[]', verdict = NULL, \
         changes = changes + (verdict IS NOT NULL) WHERE id = ?1",
        params![id, ids_of(shown)],
    )?;
    Ok(())
}

/// Adds a question that somebody picked. Returns its number.
pub(crate) fn add_picked(
    tx: &Transaction<'_>,
    question: &str,
    shown: &[Value],
) -> Result<i64, StoreError> {
    tx.execute_batch(TABLE)?;
    let sql = "INSERT OR IGNORE INTO know_marks (question, shown) VALUES (?, ?)";
    tx.execute(sql, params![question, ids_of(shown)])?;
    let sql = "SELECT id FROM know_marks WHERE question = ?";
    Ok(tx.query_row(sql, [question], |row| row.get(0))?)
}

pub(crate) fn is_logged(conn: &Connection, question: &str) -> Result<bool, StoreError> {
    let sql = "SELECT 1 FROM health_log WHERE query = ? LIMIT 1";
    Ok(conn
        .query_row(sql, [question], |_| Ok(()))
        .optional()?
        .is_some())
}

/// What a request says about one question.
#[derive(Debug, Clone)]
pub(crate) struct Mark {
    pub about: About,
    /// `None` takes the mark back.
    verdict: Option<String>,
    documents: Vec<String>,
}

#[derive(Debug, Clone)]
pub(crate) enum About {
    Id(i64),
    Question(String),
}

impl Mark {
    pub fn read(fields: &Map<String, Value>) -> Result<Self, NotMarked> {
        const KNOWN: [&str; 4] = ["id", "question", "verdict", "gene_ids"];
        let refuse = |why: &str| Err(NotMarked::Refused(why.into()));
        if let Some(name) = fields.keys().find(|name| !KNOWN.contains(&name.as_str())) {
            return refuse(&format!("unknown field {name}"));
        }
        let about = match (fields.get("id"), fields.get("question")) {
            (Some(id), None) => match id.as_i64() {
                Some(id) => About::Id(id),
                None => return refuse("id must be a whole number"),
            },
            (None, Some(Value::String(question))) => About::Question(question.clone()),
            _ => return refuse("name either the id of a question or the question"),
        };
        let verdict = match fields.get("verdict") {
            Some(Value::Null) => None,
            Some(Value::String(v)) if ["right", "wrong", "unsure"].contains(&v.as_str()) => {
                Some(v.clone())
            }
            _ => return refuse("verdict must be right, wrong, unsure or null"),
        };
        let documents: Vec<String> = match fields.get("gene_ids") {
            None => Vec::new(),
            Some(ids) => match serde_json::from_value(ids.clone()) {
                Ok(ids) => ids,
                Err(_) => return refuse("gene_ids must be a list of texts"),
            },
        };
        match (verdict.as_deref() == Some("right"), documents.is_empty()) {
            (true, true) => refuse("right needs gene_ids: the documents that hold the answer"),
            (false, false) => refuse("gene_ids go with the verdict right"),
            _ => Ok(Self {
                about,
                verdict,
                documents,
            }),
        }
    }

    pub fn check(&self, shown: &[String]) -> Result<(), NotMarked> {
        match self.documents.iter().find(|id| !shown.contains(id)) {
            Some(id) => {
                let why = format!("the answer to this question does not hold {id}");
                Err(NotMarked::Refused(why))
            }
            None => Ok(()),
        }
    }

    pub fn write(&self, tx: &Transaction<'_>, id: i64, now: f64) -> Result<(), StoreError> {
        if self.verdict.is_none() {
            let picked = "DELETE FROM know_marks \
                          WHERE id = ? AND batch IS NULL AND check_batch IS NULL";
            if tx.execute(picked, [id])? > 0 {
                return Ok(());
            }
        }
        tx.execute(
            "UPDATE know_marks SET verdict = ?2, documents = ?3, changes = changes + 1, \
             was_marked = was_marked OR ?2 IS NOT NULL, marked_at = ?4 WHERE id = ?1",
            params![id, self.verdict, json!(self.documents).to_string(), now],
        )?;
        Ok(())
    }
}

impl Row {
    fn batch_of(&self, draw: Draw) -> Option<i64> {
        match draw {
            Draw::Random => self.batch,
            Draw::Check => self.check_batch,
        }
    }

    pub fn shown(&self) -> &[String] {
        &self.shown
    }

    pub fn as_json(&self, shown: &[Value]) -> Value {
        json!({"id": self.id, "question": self.question, "documents": shown})
    }
}

/// How far the marks are.
pub(crate) fn status(rows: &[Row], config: &Config) -> Map<String, Value> {
    let made = config.know.own.get();
    let marks = made.as_deref().and_then(|made| made.marks.as_ref());
    let count = |draw| {
        let drawn = rows.iter().filter(|row| row.batch_of(draw).is_some());
        (drawn.count(), open(rows, marks, draw).len())
    };
    let (drawn, open) = count(Draw::Random);
    let check = count(Draw::Check);
    let is_picked = |row: &&Row| row.batch.is_none() && row.check_batch.is_none();
    let mut status = Map::new();
    status.insert("required".into(), config.know.require_marks.into());
    status.insert("needed".into(), FEWEST_MARKS.into());
    status.insert("target".into(), TARGET.into());
    status.insert("drawn".into(), drawn.into());
    status.insert("open".into(), open.into());
    status.insert(
        "picked".into(),
        rows.iter().filter(is_picked).count().into(),
    );
    let check = json!({"needed": CHECKS, "drawn": check.0, "open": check.1});
    status.insert("check".into(), check);
    // What the last look at them gave; `null` before that.
    status.insert("context".into(), json!(marks.map(|m| m.of(Way::Context))));
    status.insert("packet".into(), json!(marks.map(|m| m.of(Way::Packet))));
    status
}
