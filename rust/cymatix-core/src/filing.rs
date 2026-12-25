//! Under whose name an ingest over HTTP is filed (`server/routes_ingest.py`).
//!
//! The party decides who finds the documents. The organisation above it, and
//! the person and the agent below it, are only recorded.

use rusqlite::{Connection, OptionalExtension, Transaction};
use serde_json::{Map, Value};

use crate::ownership::Owner;
use crate::party;
use crate::pytext::{char_prefix, strip};
use crate::registry::{self, Attribution};
use crate::signals::{is_true, py_str};
use crate::store::StoreError;

/// Fields that say who is ingesting.
const IDENTITY: [&str; 6] = [
    "party_id",
    "org_id",
    "participant_id",
    "participant_handle",
    "agent_id",
    "agent_handle",
];

/// Who is meant when a request does not say
/// (`_local_attribution_defaults`, `_local_timezone`).
#[derive(Debug, Clone, Default)]
pub struct Local {
    org: Option<String>,
    party: Option<String>,
    user: Option<String>,
    agent: Option<String>,
    timezone: Option<String>,
}

impl Local {
    /// `party` is who an anonymous caller is.
    pub fn new(party: Option<String>, env: &dyn Fn(&str) -> Option<String>) -> Self {
        let set = |name: &str| env(name).filter(|value| !value.is_empty());
        let user = ["CYMATIX_USER", "LOGNAME", "USER", "LNAME", "USERNAME"];
        let user = user.into_iter().find_map(set).or_else(account);
        let timezone = match set("CYMATIX_TZ") {
            Some(zone) => Some(strip(&zone).to_string()),
            None => iana_time_zone::get_timezone().ok(),
        };
        let timezone = timezone.map(|zone| char_prefix(&zone, 64).to_string());
        Self {
            org: party::name(&set("CYMATIX_ORG").unwrap_or_else(|| "local".into())),
            party,
            user: user.and_then(|user| party::name(&user)),
            agent: set("CYMATIX_AGENT").and_then(|agent| party::name(&agent)),
            timezone: timezone.filter(|zone| !zone.is_empty()),
        }
    }
}

/// The name of the account this runs as, for services that have no `USER`.
#[cfg(unix)]
fn account() -> Option<String> {
    let id = rustix::process::getuid().as_raw().to_string();
    let accounts = std::fs::read_to_string("/etc/passwd").ok()?;
    accounts.lines().find_map(|line| {
        let mut fields = line.split(':');
        let name = fields.next()?;
        (fields.nth(1)? == id).then(|| name.to_string())
    })
}

#[cfg(not(unix))]
fn account() -> Option<String> {
    None
}

/// What a request says about who is ingesting.
pub struct Who {
    org: Option<String>,
    party: Option<String>,
    participant: Option<String>,
    agent: Option<String>,
    user: Option<String>,
    agent_name: Option<String>,
    agent_kind: Option<String>,
    timezone: Option<String>,
    /// Fill in what is not said, and create who is not known.
    is_completed: bool,
    says_who: bool,
}

/// The names it is filed under.
#[derive(Debug, Clone)]
pub struct Filing {
    party: Option<String>,
    org: Option<String>,
    participant: Option<String>,
    agent: Option<String>,
    timezone: Option<String>,
}

impl Who {
    pub fn read(fields: &Map<String, Value>) -> Self {
        let given = |name: &str| fields.get(name).filter(|value| is_true(value)).map(py_str);
        let named = |name: &str| given(name).and_then(|value| party::name(&value));
        Self {
            org: given("org_id"),
            party: named("party_id"),
            participant: given("participant_id"),
            agent: given("agent_id"),
            user: named("participant_handle"),
            agent_name: named("agent_handle"),
            agent_kind: given("agent_kind"),
            timezone: given("authored_tz"),
            is_completed: fields.get("local_federation").is_none_or(is_true),
            says_who: IDENTITY.iter().any(|name| given(name).is_some()),
        }
    }

    /// Whether [`Who::complete`] has something to do.
    pub fn is_open(&self) -> bool {
        self.is_completed && self.participant.is_none()
    }

    /// Finds or creates the organisation, the person and the agent.
    pub fn complete(
        &self,
        tx: &Transaction<'_>,
        local: &Local,
        now: f64,
    ) -> Result<Filing, StoreError> {
        let mut filing = self.as_said(local);
        let org = self.org.as_deref().and_then(party::name);
        filing.org = org.or_else(|| local.org.clone()).or(filing.org);
        if let Some(org) = &filing.org {
            registry::local_org(tx, org, now)?;
        }
        filing.party = self.party.clone().or_else(|| local.party.clone());
        let user = self.user.as_ref().or(local.user.as_ref());
        if let (Some(user), Some(party)) = (user, &filing.party) {
            let (org, zone) = (filing.org.as_deref(), filing.timezone.as_deref());
            let found = registry::local_participant(tx, user, party, org, zone, now)?;
            filing.participant = Some(found);
        }
        let agent = self.agent_name.as_ref().or(local.agent.as_ref());
        if let (Some(agent), Some(participant), None) = (agent, &filing.participant, &self.agent) {
            let kind = self.agent_kind.as_deref();
            filing.agent = Some(registry::local_agent(tx, agent, participant, kind, now)?);
        }
        Ok(filing)
    }

    /// Only what the request says itself.
    pub fn as_said(&self, local: &Local) -> Filing {
        Filing {
            party: self.party.clone(),
            org: self.org.clone(),
            participant: self.participant.clone(),
            agent: self.agent.clone(),
            timezone: self.timezone.clone().or_else(|| local.timezone.clone()),
        }
    }

    /// The same, for the party that an anonymous caller is.
    pub fn as_said_here(&self, local: &Local) -> Filing {
        let mut filing = self.as_said(local);
        filing.party = filing.party.or_else(|| local.party.clone());
        filing
    }

    /// Whose the documents become. Without an owner every party finds them;
    /// only somebody who says nothing about who they are may ask for that.
    pub fn owner(&self, filing: &Filing, conn: &Connection) -> Result<Option<Owner>, Unknown> {
        let party = filing.party.clone();
        let party = party.or_else(|| party_of(conn, filing.participant.as_deref()?));
        let party = party.or_else(|| Some(format!("org:{}", filing.org.as_ref()?)));
        match party {
            Some(party) => Ok(Some(Owner {
                party,
                org: filing.org.clone(),
                reads_unowned: true,
            })),
            None if self.says_who => Err(Unknown),
            None => Ok(None),
        }
    }
}

/// The request names somebody who belongs to no party.
#[derive(Debug)]
pub struct Unknown;

fn party_of(conn: &Connection, participant: &str) -> Option<String> {
    let sql = "SELECT party_id FROM participants WHERE participant_id = ?";
    let found = conn.query_row(sql, [participant], |row| row.get(0));
    found.optional().unwrap_or_else(|e| {
        log::warn!("could not look up a participant: {e}");
        None
    })
}

impl Filing {
    /// Whether the answer says how many documents were filed.
    pub fn names_anyone(&self) -> bool {
        self.participant.is_some() || self.party.is_some() || self.org.is_some()
    }

    /// Records who, for whom and when, for the documents that are the
    /// party's. A text nobody owned stays that way. Returns how many.
    pub fn record(
        &self,
        tx: &Transaction<'_>,
        owner: &Owner,
        ids: &[String],
        now: f64,
    ) -> Result<usize, StoreError> {
        let mut filed = 0;
        for id in ids {
            let held: Option<String> = tx
                .prepare_cached("SELECT party_id FROM gene_attribution WHERE gene_id = ?")?
                .query_row([id], |row| row.get(0))
                .optional()?;
            if held.as_ref() != Some(&owner.party) {
                continue;
            }
            let attribution = Attribution {
                party: &owner.party,
                participant: self.participant.as_deref(),
                org: self.org.as_deref(),
                agent: self.agent.as_deref(),
                timezone: self.timezone.as_deref(),
            };
            registry::attribute(tx, id, &attribution, now)?;
            filed += 1;
        }
        Ok(filed)
    }
}
