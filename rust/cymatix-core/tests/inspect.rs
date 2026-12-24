//! What the recorded answers do not reach: other parties' documents at the
//! end of a link.

mod common;

use cymatix_core::inspect::{expand, search, Expand, Search};
use cymatix_core::store::{Reader, Store};
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{config, fixture, TempDir, NOW};

const CALLER: &str = "parity-caller";

/// Opens a copy of the fixture store after `change`.
fn changed(dir: &TempDir, change: impl FnOnce(&Connection)) -> Store {
    let path = dir.path("store.db");
    std::fs::copy(fixture("store"), &path).unwrap();
    let conn = Connection::open(&path).unwrap();
    // The other party has no row of its own here.
    conn.pragma_update(None, "foreign_keys", false).unwrap();
    change(&conn);
    drop(conn);
    Store::open(&path, &config()).unwrap()
}

fn give_away(conn: &Connection, id: &str) {
    let sql =
        "INSERT INTO gene_attribution (gene_id, party_id, authored_at) VALUES (?, 'other', 0)";
    conn.execute(sql, [id]).unwrap();
}

/// The documents only links lead to, for a query that finds little.
fn over_links(reader: &Reader<'_>) -> Vec<String> {
    let hint = json!({"active_project": "orbit", "active_files": ["cache/ttl.md"]});
    let request = Search {
        query: "deploy",
        session_context: Some(&hint),
        party: Some(CALLER),
        profile: "quality",
        limit: 40,
        score_floor: 0.0,
        limit_name: "max_results",
    };
    let found = search(reader, &request, &config(), NOW).unwrap();
    let rows = found["fingerprints"].as_array().unwrap();
    let linked = rows
        .iter()
        .filter(|row| row["tier_contributions"].get("sr").is_some());
    let ids = linked.map(|row| row["gene_id"].as_str().unwrap().to_string());
    ids.collect()
}

#[test]
fn links_do_not_lead_to_what_belongs_to_others() {
    let dir = TempDir::new("links-open");
    let store = changed(&dir, |_| ());
    let open = over_links(&store.reader().unwrap());
    assert!(!open.is_empty());

    let dir = TempDir::new("links-owned");
    let store = changed(&dir, |conn| give_away(conn, &open[0]));
    let left = over_links(&store.reader().unwrap());
    assert!(!left.contains(&open[0]));
}

#[test]
fn hidden_neighbours_do_not_use_up_the_places() {
    let ids = |sql: &str| -> Vec<String> {
        let conn = Connection::open(fixture("store")).unwrap();
        let mut find = conn.prepare(sql).unwrap();
        let rows = find.query_map([], |row| row.get(0)).unwrap();
        rows.map(Result::unwrap).collect()
    };
    let ids = ids(
        "SELECT gene_id FROM genes WHERE gene_id NOT IN (SELECT gene_id_a FROM harmonic_links) \
         ORDER BY gene_id LIMIT 42",
    );
    let (start, own, others) = (&ids[0], &ids[1], &ids[2..]);
    let dir = TempDir::new("links-hidden");
    let store = changed(&dir, |conn| {
        let link = "INSERT INTO harmonic_links (gene_id_a, gene_id_b, weight, updated_at) \
                    VALUES (?, ?, ?, 0)";
        for other in others {
            conn.execute(link, (start, other, 0.9)).unwrap();
            give_away(conn, other);
        }
        conn.execute(link, (start, own, 0.1)).unwrap();
    });
    let reader = store.reader().unwrap();
    let neighbours = |party: &str| -> Vec<Value> {
        let request = Expand {
            gene_id: start,
            direction: "forward",
            k: 1,
            session: None,
            party: Some(party),
        };
        let found = expand(&reader, &request, NOW).unwrap();
        found["neighbors"].as_array().unwrap().clone()
    };
    assert_eq!(neighbours(CALLER)[0]["gene_id"], own.as_str());
    assert_ne!(neighbours("other")[0]["gene_id"], own.as_str());

    // Nobody learns what somebody else's document is linked to.
    let request = Expand {
        gene_id: &others[0],
        direction: "backward",
        k: 5,
        session: None,
        party: Some(CALLER),
    };
    let found = expand(&reader, &request, NOW).unwrap();
    assert_eq!(found["count"], 0);
}
