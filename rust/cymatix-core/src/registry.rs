//! Who is working with the store (`identity/registry.py`): parties, the
//! participants that belong to them, what each of them added, and the moments
//! somebody had to be asked.

use std::collections::HashSet;

use rusqlite::types::{ToSqlOutput, Value as Sql};
use rusqlite::{params, params_from_iter, Connection, OptionalExtension, ToSql, Transaction};
use serde::Deserialize;
use serde_json::{json, Map, Value};

use crate::document::Tags;
use crate::filing::party_of_org;
use crate::metrics;
use crate::principal::Bound;
use crate::pytext::{char_prefix, lower, round_to, split_ws, strip};
use crate::signals::{is_true, py_str};
use crate::store::StoreError;
use crate::upsert::NewDocument;

pub const HEARTBEAT_INTERVAL_S: f64 = 30.0;
/// Active for this long after a heartbeat, idle for as long again.
pub const TTL_S: f64 = 120.0;
const STALE_S: f64 = 24.0 * 3600.0;
/// Somebody who has been gone for this long is deleted.
const DELETE_AFTER_S: f64 = 7.0 * 24.0 * 3600.0;

/// What a request says about who registers.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct NewParticipant {
    #[serde(rename = "party_id")]
    pub party: String,
    pub handle: String,
    pub workspace: Option<String>,
    pub pid: Option<i64>,
    pub capabilities: Option<Vec<String>>,
    pub metadata: Option<Map<String, Value>>,
    pub display_name: Option<String>,
    pub agent_kind: Option<String>,
    pub mcp_host: Option<String>,
    pub ide_detected: Option<String>,
    pub ide_detection_via: Option<String>,
    pub model_id: Option<String>,
}

/// Which participants to list.
#[derive(Default)]
pub struct Filter<'a> {
    pub party: Option<&'a str>,
    /// `active`, `idle`, `stale`, `gone` or `all`
    pub status: &'a str,
    pub workspace_prefix: Option<&'a str>,
}

/// A moment somebody had to be asked. The three objects are read loosely:
/// what is missing or unknown is left out.
#[derive(Default)]
pub struct NewEvent {
    pub participant: Option<String>,
    pub party: Option<String>,
    pub pause_type: String,
    pub task_context: Option<String>,
    pub resolved_without_operator: bool,
    pub chat_signals: Value,
    pub genome_snapshot: Value,
    pub metadata: Value,
}

/// Which events to list.
#[derive(Default)]
pub struct EventFilter {
    pub party: Option<String>,
    pub participant: Option<String>,
    pub pause_type: Option<String>,
    pub since: Option<f64>,
    pub until: Option<f64>,
    pub limit: i64,
}

/// How present somebody is, by the time of their last heartbeat.
pub fn status(last_heartbeat: f64, now: f64) -> &'static str {
    match now - last_heartbeat {
        age if age <= TTL_S => "active",
        age if age <= 2.0 * TTL_S => "idle",
        age if age <= STALE_S => "stale",
        _ => "gone",
    }
}

/// `uuid4().hex`
pub fn random_id() -> Result<String, StoreError> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).map_err(|e| StoreError::Write(format!("no random id: {e}")))?;
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// Any JSON value as SQLite stores it; lists and objects as text.
struct Loose<'a>(&'a Value);

impl ToSql for Loose<'_> {
    fn to_sql(&self) -> rusqlite::Result<ToSqlOutput<'_>> {
        Ok(ToSqlOutput::Owned(match self.0 {
            Value::Null => Sql::Null,
            Value::Bool(b) => Sql::Integer(i64::from(*b)),
            Value::Number(n) => match n.as_i64() {
                Some(whole) => Sql::Integer(whole),
                None => Sql::Real(n.as_f64().unwrap_or_default()),
            },
            Value::String(text) => Sql::Text(text.clone()),
            other => Sql::Text(other.to_string()),
        }))
    }
}

/// JSON text, or nothing when there is nothing to say.
fn filled(value: &Value) -> Option<String> {
    is_true(value).then(|| value.to_string())
}

// -- Parties and participants ------------------------------------------------

/// The first to name a party creates it.
pub fn ensure_party(tx: &Transaction<'_>, party: &str, now: f64) -> Result<(), StoreError> {
    create_party(tx, party, party, now)
}

/// The same, and puts one without an organisation under this one.
pub fn ensure_party_of(
    tx: &Transaction<'_>,
    party: &str,
    org: &str,
    now: f64,
) -> Result<(), StoreError> {
    ensure_party(tx, party, now)?;
    local_org(tx, org, now)?;
    tx.prepare_cached(
        "UPDATE parties SET org_id = ? WHERE party_id = ? AND (org_id IS NULL OR org_id = '')",
    )?
    .execute(params![org, party])?;
    Ok(())
}

fn create_party(
    tx: &Transaction<'_>,
    party: &str,
    display_name: &str,
    now: f64,
) -> Result<(), StoreError> {
    tx.prepare_cached(
        "INSERT OR IGNORE INTO parties (party_id, display_name, trust_domain, created_at, metadata) \
         VALUES (?, ?, 'local', ?, NULL)",
    )?
    .execute(params![party, display_name, now])?;
    Ok(())
}

/// The organisation of a party, if there is such a party and it has one.
pub fn org_of(conn: &Connection, party: &str) -> Result<Option<String>, StoreError> {
    Ok(known_party(conn, party)?.flatten())
}

/// Whether a party belongs to an organisation. For one that nobody registered
/// its documents tell, if they agree.
pub fn is_of_org(conn: &Connection, party: &str, org: &str) -> Result<bool, StoreError> {
    if party.starts_with("org:") {
        return Ok(party == party_of_org(org));
    }
    if let Some(held) = known_party(conn, party)? {
        return Ok(held.as_deref() == Some(org));
    }
    let any = |condition: &str| -> Result<bool, StoreError> {
        let sql =
            format!("SELECT 1 FROM gene_attribution WHERE party_id = ? AND {condition} LIMIT 1");
        Ok(conn.prepare_cached(&sql)?.exists([party, org])?)
    };
    Ok(any("org_id = ?")? && !any("org_id IS NOT ?")?)
}

/// `None` for a party nobody has named yet.
fn known_party(conn: &Connection, party: &str) -> Result<Option<Option<String>>, StoreError> {
    let mut find = conn.prepare_cached("SELECT org_id FROM parties WHERE party_id = ?")?;
    let org = find.query_row([party], |row| row.get::<_, Option<String>>(0));
    Ok(org.optional()?.map(|org| org.filter(|org| !org.is_empty())))
}

pub fn party_of(conn: &Connection, participant: &str) -> Result<Option<String>, StoreError> {
    let sql = "SELECT party_id FROM participants WHERE participant_id = ?";
    let mut find = conn.prepare_cached(sql)?;
    Ok(find.query_row([participant], |row| row.get(0)).optional()?)
}

/// Whether somebody may write for this participant. `None` for one nobody
/// knows.
pub fn may_write_for(
    conn: &Connection,
    participant: &str,
    bound: &Bound,
) -> Result<Option<bool>, StoreError> {
    let Some(party) = party_of(conn, participant)? else {
        return Ok(None);
    };
    Ok(Some(may_use(conn, &party, bound)?))
}

/// Whether somebody may write for this party, which has to be known.
fn may_use(conn: &Connection, party: &str, bound: &Bound) -> Result<bool, StoreError> {
    Ok(match bound {
        Bound::Nothing => true,
        Bound::Org(org) => org_of(conn, party)?.as_ref() == Some(org),
        Bound::NoOrg => false,
    })
}

/// Registers somebody for a caller who may only do so in their organisation.
/// A party nobody has named yet becomes one of it. In one transaction, or two
/// organisations could both claim it. Nobody can claim one that is `reserved`.
pub fn register_for(
    tx: &Transaction<'_>,
    new: &NewParticipant,
    (bound, reserved): (&Bound, &[String]),
    now: f64,
) -> Result<Result<String, &'static str>, StoreError> {
    let org = match bound {
        Bound::Nothing => return register(tx, new, now).map(Ok),
        Bound::NoOrg => return Ok(Err("Authenticated principal lacks org_id")),
        Bound::Org(org) => org,
    };
    let refused = "party_id is not a party of the caller's org";
    let name = lower(strip(&new.party));
    let is_reserved = name.starts_with("org:") || reserved.contains(&name);
    if is_reserved && new.party != party_of_org(org) {
        return Ok(Err(refused));
    }
    let known = match known_party(tx, &new.party)? {
        // Nobody registered it, but it owns something: that is no new party.
        None if owns_something(tx, &new.party)? => Some(None),
        known => known,
    };
    if known
        .as_ref()
        .is_some_and(|held| held.as_ref() != Some(org))
    {
        return Ok(Err(refused));
    }
    let id = register(tx, new, now)?;
    if known.is_none() {
        local_org(tx, org, now)?;
        tx.prepare_cached("UPDATE parties SET org_id = ? WHERE party_id = ?")?
            .execute(params![org, new.party])?;
    }
    Ok(Ok(id))
}

fn owns_something(conn: &Connection, party: &str) -> Result<bool, StoreError> {
    let sql = "SELECT 1 FROM gene_attribution WHERE party_id = ? LIMIT 1";
    Ok(conn.prepare_cached(sql)?.exists([party])?)
}

/// Whether somebody may record this event.
pub fn may_emit(conn: &Connection, event: &NewEvent, bound: &Bound) -> Result<bool, StoreError> {
    if *bound == Bound::Nothing {
        return Ok(true);
    }
    let of_participant = match &event.participant {
        Some(id) => may_write_for(conn, id, bound)?.or(Some(false)),
        None => None,
    };
    let of_party = match &event.party {
        Some(party) => Some(may_use(conn, party, bound)?),
        None => None,
    };
    let checked = [of_participant, of_party];
    let mut checked = checked.iter().flatten().peekable();
    Ok(checked.peek().is_some() && checked.all(|is_fine| *is_fine))
}

/// Leaves only the rows whose party belongs to the caller's organisation.
pub fn keep_own(conn: &Connection, rows: &mut Vec<Value>, bound: &Bound) -> Result<(), StoreError> {
    let own: HashSet<String> = match bound {
        Bound::Nothing => return Ok(()),
        Bound::NoOrg => HashSet::new(),
        Bound::Org(org) => {
            let mut find = conn.prepare_cached("SELECT party_id FROM parties WHERE org_id = ?")?;
            let found = find.query_map([org], |row| row.get(0))?;
            found.collect::<Result<_, _>>()?
        }
    };
    rows.retain(|row| {
        row["party_id"]
            .as_str()
            .is_some_and(|party| own.contains(party))
    });
    Ok(())
}

/// Creates an organisation nobody has named before.
pub fn local_org(tx: &Transaction<'_>, org: &str, now: f64) -> Result<(), StoreError> {
    tx.prepare_cached(
        "INSERT OR IGNORE INTO orgs (org_id, display_name, trust_domain, created_at) \
         VALUES (?1, ?1, 'local', ?2)",
    )?
    .execute(params![org, now])?;
    Ok(())
}

/// Finds or creates the person `handle` of a party, and puts the party under
/// its organisation. The party's time zone is the one it was last seen in.
pub fn local_participant(
    tx: &Transaction<'_>,
    handle: &str,
    party: &str,
    org: Option<&str>,
    timezone: Option<&str>,
    now: f64,
) -> Result<String, StoreError> {
    let org = org.unwrap_or("local");
    local_org(tx, org, now)?;
    let found: Option<String> = tx
        .prepare_cached(
            "SELECT participant_id FROM participants WHERE party_id = ? AND handle = ? \
             ORDER BY started_at DESC LIMIT 1",
        )?
        .query_row([party, handle], |row| row.get(0))
        .optional()?;
    let participant = match found {
        Some(participant) => {
            heartbeat(tx, &participant, now)?;
            participant
        }
        None => {
            let metadata = json!({"source": "os_federation", "trust_domain": "local"});
            let new = NewParticipant {
                party: party.into(),
                handle: handle.into(),
                metadata: metadata.as_object().cloned(),
                ..NewParticipant::default()
            };
            register(tx, &new, now)?
        }
    };
    tx.prepare_cached(
        "UPDATE parties SET org_id = COALESCE(NULLIF(org_id, ''), ?), \
         timezone = COALESCE(?, timezone) WHERE party_id = ?",
    )?
    .execute(params![org, timezone, party])?;
    Ok(participant)
}

/// Finds or creates an agent that works for a person.
pub fn local_agent(
    tx: &Transaction<'_>,
    handle: &str,
    participant: &str,
    kind: Option<&str>,
    now: f64,
) -> Result<String, StoreError> {
    let found: Option<String> = tx
        .prepare_cached("SELECT agent_id FROM agents WHERE participant_id = ? AND handle = ?")?
        .query_row([participant, handle], |row| row.get(0))
        .optional()?;
    if let Some(agent) = found {
        tx.prepare_cached("UPDATE agents SET last_seen_at = ? WHERE agent_id = ?")?
            .execute(params![now, agent])?;
        return Ok(agent);
    }
    let agent = random_id()?;
    tx.prepare_cached(
        "INSERT INTO agents (agent_id, participant_id, handle, kind, created_at, last_seen_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?5)",
    )?
    .execute(params![agent, participant, handle, kind, now])?;
    Ok(agent)
}

/// Returns the new participant's id.
pub fn register(
    tx: &Transaction<'_>,
    new: &NewParticipant,
    now: f64,
) -> Result<String, StoreError> {
    let display_name = new.display_name.as_deref().filter(|name| !name.is_empty());
    create_party(tx, &new.party, display_name.unwrap_or(&new.party), now)?;
    let id = random_id()?;
    let capabilities = json!(new.capabilities.as_deref().unwrap_or_default());
    tx.execute(
        "INSERT INTO participants (participant_id, party_id, handle, workspace, pid, started_at, \
         last_heartbeat, status, capabilities, metadata, agent_kind, mcp_host, ide_detected, \
         ide_detection_via, model_id) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6, 'active', ?7, ?8, ?9, ?10, ?11, ?12, ?13)",
        params![
            id,
            new.party,
            new.handle,
            new.workspace,
            new.pid,
            now,
            capabilities.to_string(),
            filled(&json!(new.metadata)),
            new.agent_kind,
            new.mcp_host,
            new.ide_detected,
            new.ide_detection_via,
            new.model_id,
        ],
    )?;
    Ok(id)
}

/// `false` for somebody unknown, who should register again.
pub fn heartbeat(tx: &Transaction<'_>, participant: &str, now: f64) -> Result<bool, StoreError> {
    let changed = tx
        .prepare_cached(
            "UPDATE participants SET last_heartbeat = ?, status = 'active' WHERE participant_id = ?",
        )?
        .execute(params![now, participant])?;
    Ok(changed > 0)
}

/// Which model somebody is, and the editor they say they are in. What is not
/// given stays; somebody unknown is no error.
pub fn announce(
    tx: &Transaction<'_>,
    participant: &str,
    model: Option<&str>,
    ide: Option<&str>,
) -> Result<(), StoreError> {
    tx.execute(
        "UPDATE participants SET model_id = COALESCE(?1, model_id), \
         ide_detected = COALESCE(?2, ide_detected), \
         ide_detection_via = CASE WHEN ?2 IS NULL THEN ide_detection_via ELSE 'agent_override' END \
         WHERE participant_id = ?3",
        params![model, ide, participant],
    )?;
    Ok(())
}

/// `upsert_presence_gene`: what somebody is doing, as a document that others
/// can find. Each participant has one, which every new note replaces.
pub fn presence_note(participant: &str, note: &Map<String, Value>, now: f64) -> NewDocument {
    let text = |name: &str| {
        let value = note.get(name).filter(|value| is_true(value))?;
        Some(py_str(value))
    };
    let list = |name: &str| -> Vec<String> {
        let items = note.get(name).and_then(Value::as_array);
        items.into_iter().flatten().map(py_str).collect()
    };
    let handle = text("handle").unwrap_or_else(|| participant.to_string());
    let party = text("party_id").unwrap_or_else(|| "unknown-party".into());
    let focus = text("current_focus");
    let commit = text("last_commit_hash");

    let mut lines = vec![
        format!("# Participant presence: {handle} ({party})"),
        String::new(),
        format!("Last heartbeat: {} UTC", crate::clock::utc(now)),
    ];
    lines.extend(focus.iter().map(|focus| format!("Current focus: {focus}")));
    for (label, name) in [("Blocked on", "blocked_on"), ("In flight", "in_flight")] {
        let items = list(name);
        if !items.is_empty() {
            lines.push(format!("{label}: {}", items.join(", ")));
        }
    }
    lines.extend(commit.iter().map(|commit| format!("Last commit: {commit}")));
    if let Some(notes) = text("notes") {
        lines.extend([String::new(), notes]);
    }
    let content = lines.join("\n");

    let mut codons = vec!["presence".into(), "participant".into(), handle.clone()];
    let words = split_ws(focus.as_deref().unwrap_or_default());
    codons.extend(words.into_iter().take(5).map(String::from));
    let mut facts = vec![
        "presence=true".into(),
        format!("participant={participant}"),
        format!("handle={handle}"),
        format!("party={party}"),
    ];
    facts.extend(commit.map(|commit| format!("last_commit={commit}")));
    NewDocument {
        gene_id: Some(format!("presence:{participant}")),
        complement: content.clone(),
        codons,
        tags: Tags {
            domains: vec!["cymatix:team".into(), "cymatix:presence".into()],
            intent: "participant heartbeat".into(),
            summary: focus.unwrap_or_else(|| format!("{handle} is present")),
            entities: vec![handle, party],
            ..Tags::default()
        },
        key_values: facts,
        ..NewDocument::new(content, now)
    }
}

/// Who a document belongs to, and who added it.
#[derive(Debug, Clone, Copy, Default)]
pub struct Attribution<'a> {
    pub party: &'a str,
    pub participant: Option<&'a str>,
    /// Else the one the party is under.
    pub org: Option<&'a str>,
    pub agent: Option<&'a str>,
    pub timezone: Option<&'a str>,
}

/// Records who a document belongs to. Another party's searches leave it out.
pub fn attribute(
    tx: &Transaction<'_>,
    gene_id: &str,
    to: &Attribution<'_>,
    now: f64,
) -> Result<(), StoreError> {
    let Attribution {
        party, participant, ..
    } = *to;
    let org: Option<Option<String>> = tx
        .prepare_cached("SELECT org_id FROM parties WHERE party_id = ?")?
        .query_row([party], |row| row.get(0))
        .optional()?;
    let org = org.flatten().filter(|org| !org.is_empty());
    tx.prepare_cached(
        "INSERT OR REPLACE INTO gene_attribution \
         (gene_id, party_id, participant_id, authored_at, org_id, agent_id, authored_tz) \
         VALUES (?, ?, ?, ?, ?, ?, ?)",
    )?
    .execute(params![
        gene_id,
        party,
        participant,
        now,
        to.org.or(org.as_deref()).unwrap_or("local"),
        to.agent,
        to.timezone,
    ])?;
    if let Some(participant) = participant {
        heartbeat(tx, participant, now)?;
    }
    Ok(())
}

/// The most recently seen first.
pub fn participants(
    conn: &Connection,
    filter: &Filter<'_>,
    now: f64,
) -> Result<Vec<Value>, StoreError> {
    let mut sql = String::from(
        "SELECT participant_id, party_id, handle, workspace, started_at, last_heartbeat, \
         agent_kind, mcp_host, ide_detected, ide_detection_via, model_id FROM participants",
    );
    let mut conditions = Vec::new();
    let mut values = Vec::new();
    if let Some(party) = filter.party {
        conditions.push("party_id = ?");
        values.push(party.to_string());
    }
    if let Some(prefix) = filter.workspace_prefix {
        conditions.push("workspace LIKE ?");
        values.push(format!("{prefix}%"));
    }
    if !conditions.is_empty() {
        sql += &format!(" WHERE {}", conditions.join(" AND "));
    }
    sql += " ORDER BY last_heartbeat DESC";
    let mut find = conn.prepare(&sql)?;
    let text = |row: &rusqlite::Row<'_>, at: usize| row.get::<_, Option<String>>(at);
    let rows = find.query_map(params_from_iter(values), |row| {
        let last: f64 = row.get(5)?;
        Ok(json!({
            "participant_id": text(row, 0)?,
            "party_id": text(row, 1)?,
            "handle": text(row, 2)?,
            "workspace": text(row, 3)?,
            "status": status(last, now),
            "last_seen_s_ago": round_to(now - last, 1),
            "started_at": row.get::<_, f64>(4)?,
            "agent_kind": text(row, 6)?,
            "mcp_host": text(row, 7)?,
            "ide_detected": text(row, 8)?,
            "ide_detection_via": text(row, 9)?,
            "model_id": text(row, 10)?,
        }))
    })?;
    let mut found = rows.collect::<Result<Vec<_>, _>>()?;
    found.retain(|p| filter.status == "all" || p["status"] == filter.status);
    Ok(found)
}

/// What everybody with this handle added, the newest first: for one party and
/// one organisation, if they are named.
pub fn recent(
    conn: &Connection,
    handle: &str,
    (party, org): (Option<&str>, Option<&str>),
    since: Option<f64>,
    limit: i64,
) -> Result<Vec<Value>, StoreError> {
    let mut sql = String::from(
        "SELECT ga.gene_id, ga.party_id, ga.participant_id, ga.authored_at, g.content \
         FROM gene_attribution ga JOIN participants p ON p.participant_id = ga.participant_id \
         JOIN genes g ON g.gene_id = ga.gene_id WHERE p.handle = ?",
    );
    let mut values = vec![Sql::Text(handle.into())];
    if let Some(party) = party {
        sql += " AND ga.party_id = ?";
        values.push(Sql::Text(party.into()));
    }
    if let Some(org) = org {
        sql += " AND ga.party_id IN (SELECT party_id FROM parties WHERE org_id = ?)";
        values.push(Sql::Text(org.into()));
    }
    if let Some(since) = since {
        sql += " AND ga.authored_at >= ?";
        values.push(Sql::Real(since));
    }
    sql += " ORDER BY ga.authored_at DESC LIMIT ?";
    values.push(Sql::Integer(limit));
    let mut find = conn.prepare(&sql)?;
    let rows = find.query_map(params_from_iter(values), |row| {
        let content: String = row.get::<_, Option<String>>(4)?.unwrap_or_default();
        let start = char_prefix(&content, 200);
        let more = if start.len() < content.len() {
            "…"
        } else {
            ""
        };
        Ok(json!({
            "gene_id": row.get::<_, String>(0)?,
            "content_preview": format!("{start}{more}"),
            "authored_at": row.get::<_, f64>(3)?,
            "party_id": row.get::<_, String>(1)?,
            "participant_id": row.get::<_, Option<String>>(2)?,
        }))
    })?;
    Ok(rows.collect::<Result<_, _>>()?)
}

/// Brings the stored status of everybody up to date, and deletes who has been
/// gone for a week. What they added stays with their party.
pub fn sweep(tx: &Transaction<'_>, now: f64) -> Result<(), StoreError> {
    let all: Vec<(String, f64, String)> = tx
        .prepare_cached("SELECT participant_id, last_heartbeat, status FROM participants")?
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
        .collect::<Result<_, _>>()?;
    for (id, last_heartbeat, stored) in all {
        let live = status(last_heartbeat, now);
        if live == "gone" && last_heartbeat < now - DELETE_AFTER_S {
            for sql in [
                "UPDATE gene_attribution SET participant_id = NULL WHERE participant_id = ?",
                "UPDATE hitl_events SET participant_id = NULL WHERE participant_id = ?",
                "DELETE FROM participants WHERE participant_id = ?",
            ] {
                tx.execute(sql, [&id])?;
            }
        } else if live != stored {
            tx.execute(
                "UPDATE participants SET status = ? WHERE participant_id = ?",
                [live, &id],
            )?;
        }
    }
    Ok(())
}

// -- Human in the loop -------------------------------------------------------

/// Returns the event's id; `None` when nobody is named, or somebody unknown.
pub fn emit(
    tx: &Transaction<'_>,
    event: &NewEvent,
    now: f64,
) -> Result<Option<String>, StoreError> {
    let named = |name: &Option<String>| name.clone().filter(|name| !name.is_empty());
    let participant = named(&event.participant);
    let party = match &participant {
        Some(participant) => tx
            .query_row(
                "SELECT party_id FROM participants WHERE participant_id = ?",
                [participant],
                |row| row.get(0),
            )
            .optional()?,
        None => named(&event.party),
    };
    let Some(party) = party else {
        log::warn!("an event without a known participant or a party was not written");
        return Ok(None);
    };
    let known = [
        "permission_request",
        "uncertainty_check",
        "rollback_confirm",
    ];
    let known = known.into_iter().find(|kind| *kind == event.pause_type);
    let (chat, store) = (&event.chat_signals, &event.genome_snapshot);
    let id = random_id()?;
    tx.execute(
        "INSERT INTO hitl_events (event_id, party_id, participant_id, ts, pause_type, \
         task_context, resolved_without_operator, operator_tone_uncertainty, \
         operator_risk_keywords, time_since_last_risk_event, recoverability_signal, \
         genome_total_genes, genome_hetero_count, cold_cache_size, metadata) \
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        params![
            id,
            party,
            participant,
            now,
            known.unwrap_or("other"),
            event.task_context,
            event.resolved_without_operator,
            Loose(&chat["tone_uncertainty"]),
            chat.get("risk_keywords").map(Value::to_string),
            Loose(&chat["time_since_last_risk"]),
            Loose(&chat["recoverability"]),
            Loose(&store["total_genes"]),
            Loose(&store["hetero_count"]),
            Loose(&store["cold_cache_size"]),
            filled(&event.metadata),
        ],
    )?;
    if let Some(participant) = &participant {
        heartbeat(tx, participant, now)?;
    }
    let labels = [("pause_type", known.unwrap_or("other")), ("party", &*party)];
    metrics::count("cymatix_hitl_events_total", 1, &labels);
    Ok(Some(id))
}

/// The newest first.
pub fn events(conn: &Connection, filter: &EventFilter) -> Result<Vec<Value>, StoreError> {
    let mut sql = String::from(
        "SELECT event_id, party_id, participant_id, ts, pause_type, task_context, \
         resolved_without_operator, operator_tone_uncertainty, operator_risk_keywords, \
         time_since_last_risk_event, recoverability_signal, genome_total_genes, \
         genome_hetero_count, cold_cache_size, metadata FROM hitl_events",
    );
    let text = |value: &Option<String>| value.clone().map(Sql::Text);
    let conditions = [
        ("party_id = ?", text(&filter.party)),
        ("participant_id = ?", text(&filter.participant)),
        ("ts >= ?", filter.since.map(Sql::Real)),
        ("ts <= ?", filter.until.map(Sql::Real)),
        ("pause_type = ?", text(&filter.pause_type)),
    ];
    let (names, mut values): (Vec<_>, Vec<_>) = conditions
        .into_iter()
        .filter_map(|(name, value)| Some((name, value?)))
        .unzip();
    if !names.is_empty() {
        sql += &format!(" WHERE {}", names.join(" AND "));
    }
    sql += " ORDER BY ts DESC LIMIT ?";
    values.push(Sql::Integer(filter.limit));
    let mut find = conn.prepare(&sql)?;
    let any = |row: &rusqlite::Row<'_>, at: usize| -> rusqlite::Result<Value> {
        Ok(match row.get(at)? {
            Sql::Integer(i) => json!(i),
            Sql::Real(x) => json!(x),
            Sql::Text(s) => json!(s),
            Sql::Null | Sql::Blob(_) => Value::Null,
        })
    };
    let parsed = |row: &rusqlite::Row<'_>, at: usize| -> rusqlite::Result<Option<Value>> {
        let text: Option<String> = row.get(at)?;
        Ok(text.and_then(|text| serde_json::from_str(&text).ok()))
    };
    let rows = find.query_map(params_from_iter(values), |row| {
        Ok(json!({
            "event_id": any(row, 0)?,
            "party_id": any(row, 1)?,
            "participant_id": any(row, 2)?,
            "ts": any(row, 3)?,
            "pause_type": any(row, 4)?,
            "task_context": any(row, 5)?,
            "resolved_without_operator": row.get::<_, i64>(6)? != 0,
            "operator_tone_uncertainty": any(row, 7)?,
            "operator_risk_keywords": parsed(row, 8)?.unwrap_or_else(|| json!([])),
            "time_since_last_risk_event": any(row, 9)?,
            "recoverability_signal": any(row, 10)?,
            "genome_total_genes": any(row, 11)?,
            "genome_hetero_count": any(row, 12)?,
            "cold_cache_size": any(row, 13)?,
            "metadata": parsed(row, 14)?,
        }))
    })?;
    Ok(rows.collect::<Result<_, _>>()?)
}
