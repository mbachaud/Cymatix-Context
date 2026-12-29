//! Ingesting many texts (`ingest_many`, `storage/bulk.py`).
//!
//! Cutting and tagging run on several threads. One thread writes, in the order
//! the texts came in, so the store is the same with any number of threads.

use std::collections::VecDeque;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::mpsc::{self, Receiver};
use std::sync::{Mutex, PoisonError};

use rusqlite::{params_from_iter, Transaction};

use crate::ingest::{Ingestor, Tagged};
use crate::store::{placeholders, StoreError};
use crate::writer::Writer;

/// Indexes that a big ingest does without and builds once at the end, in this
/// order. A store that has outgrown the memory spends most of an ingest on
/// them.
const DEFERRED: [&str; 9] = [
    "idx_genes_last_seen",
    "idx_genes_id_chromatin",
    "idx_genes_authority",
    "idx_promoter_value",
    "idx_promoter_cover",
    "idx_entity_graph_entity",
    "idx_entity_graph_gene",
    "idx_filename_stem",
    "idx_filename_gene",
];

#[derive(Debug, Clone, Copy)]
pub struct Many {
    /// Threads that cut and tag; at least one.
    pub workers: usize,
    pub defer_indexes: bool,
}

/// Ingests everything `jobs` yields. `prepare` turns a job into documents, on
/// one of the worker threads. A job that fails says why in its place, and the
/// rest go on.
///
/// `jobs` may be endless in effect, like a walk through a big folder: at most
/// four times as many as there are workers are held at once.
pub fn ingest_many<J: Send>(
    writer: &Writer,
    ingestor: &Ingestor,
    jobs: impl Iterator<Item = J>,
    prepare: impl Fn(J) -> Result<Tagged, String> + Sync,
    how: Many,
) -> Result<Vec<Result<Vec<String>, String>>, StoreError> {
    let _deferred = match how.defer_indexes {
        true => Some(Deferred::drop_from(writer)?),
        false => None,
    };
    let workers = how.workers.max(1);
    let store = |tagged: Result<Tagged, String>| {
        tagged.and_then(|t| ingestor.store(writer, t, None).map_err(|e| e.to_string()))
    };
    let run = |job: J| {
        catch_unwind(AssertUnwindSafe(|| prepare(job)))
            .unwrap_or_else(|_| Err("it could not be read: the program has a fault there".into()))
    };
    let mut jobs = jobs;
    let mut results = Vec::new();
    let (work, waiting) = mpsc::channel::<(J, mpsc::SyncSender<Result<Tagged, String>>)>();
    let waiting = Mutex::new(waiting);
    std::thread::scope(|scope| {
        for _ in 0..workers {
            scope.spawn(|| {
                while let Some((job, reply)) = next(&waiting) {
                    let _ = reply.send(run(job));
                }
            });
        }
        let mut pending: VecDeque<Receiver<_>> = VecDeque::new();
        let fill = |pending: &mut VecDeque<_>, jobs: &mut dyn Iterator<Item = J>| {
            while pending.len() < 4 * workers {
                let Some(job) = jobs.next() else { break };
                let (reply, answer) = mpsc::sync_channel(1);
                work.send((job, reply)).expect("the workers are there");
                pending.push_back(answer);
            }
        };
        fill(&mut pending, &mut jobs);
        while let Some(answer) = pending.pop_front() {
            fill(&mut pending, &mut jobs);
            results.push(store(answer.recv().expect("each job is answered")));
        }
        // The workers end when there is nothing more to wait for.
        drop(work);
    });
    Ok(results)
}

fn next<T>(waiting: &Mutex<Receiver<T>>) -> Option<T> {
    let waiting = waiting.lock().unwrap_or_else(PoisonError::into_inner);
    waiting.recv().ok()
}

/// Builds the dropped indexes again when it goes, however that happens. After
/// a kill the next start does it (`schema::prepare`).
struct Deferred<'w> {
    writer: &'w Writer,
    /// `(name, sql)`
    dropped: Vec<(String, String)>,
}

impl<'w> Deferred<'w> {
    fn drop_from(writer: &'w Writer) -> Result<Self, StoreError> {
        let dropped = writer.write(drop_indexes)?;
        log::info!("{} indexes are built after the ingest", dropped.len());
        Ok(Self { writer, dropped })
    }
}

fn drop_indexes(tx: &Transaction<'_>) -> Result<Vec<(String, String)>, StoreError> {
    let sql = format!(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND name IN ({})",
        placeholders(DEFERRED.len())
    );
    let mut found: Vec<(String, String)> = tx
        .prepare(&sql)?
        .query_map(params_from_iter(DEFERRED), |row| {
            Ok((row.get(0)?, row.get(1)?))
        })?
        .collect::<Result<_, _>>()?;
    found.sort_by_key(|(name, _)| DEFERRED.iter().position(|n| n == name));
    for (name, _) in &found {
        tx.execute_batch(&format!("DROP INDEX {name}"))?;
    }
    Ok(found)
}

impl Drop for Deferred<'_> {
    fn drop(&mut self) {
        for (name, sql) in std::mem::take(&mut self.dropped) {
            // Another program may have opened the store and built it already.
            let build = sql.replacen("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1);
            if let Err(e) = self.writer.write(move |tx| Ok(tx.execute_batch(&build)?)) {
                log::warn!("the index {name} is missing until the store is opened again: {e}");
            }
        }
    }
}
