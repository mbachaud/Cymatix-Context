//! The bundled SQLite can do what stores need, on every platform.

use rusqlite::{limits::Limit, Connection};

#[test]
fn full_text_search_is_built_in() {
    let conn = Connection::open_in_memory().unwrap();
    conn.execute_batch(
        "CREATE VIRTUAL TABLE t USING fts5(body);
         INSERT INTO t VALUES ('the cache evicts'), ('the parser parses');",
    )
    .unwrap();
    let hits: i64 = conn
        .query_row("SELECT COUNT(*) FROM t WHERE t MATCH 'cache'", [], |r| {
            r.get(0)
        })
        .unwrap();
    assert_eq!(hits, 1);
}

#[test]
fn library_allows_at_least_the_limit_we_assume() {
    let conn = Connection::open_in_memory().unwrap();
    let allowed = conn.limit(Limit::SQLITE_LIMIT_VARIABLE_NUMBER).unwrap();
    assert!(allowed as usize >= cymatix_core::SQLITE_VARIABLE_LIMIT);
}
