//! Under whose name an ingest over HTTP is filed (`server/routes_ingest.py`).
//!
//! The party decides who finds the documents. The organisation above it, and
//! the person and the agent below it, are only recorded.

use rusqlite::{Connection, OptionalExtension, Transaction};
use serde_json::{Map, Value};

use crate::ownership::Owner;
use crate::party;
use crate::principal::{Bound, Viewer};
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
    /// The party of somebody a plugin signed in, if it did not say.
    device: Option<String>,
    user: Option<String>,
    agent: Option<String>,
    timezone: Option<String>,
}

/// The party of those in an organisation who have none of their own.
pub fn party_of_org(org: &str) -> String {
    format!("org:{org}")
}

impl Local {
    /// Those that callers act as who name none.
    pub fn parties(&self) -> impl Iterator<Item = &String> {
        self.party.iter().chain(&self.device)
    }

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
            device: party::from_env(env).or_else(party::host),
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
    /// Signed in by a plugin.
    is_verified: bool,
    /// Finds what nobody owns.
    reads_unowned: bool,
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
            is_verified: false,
            reads_unowned: true,
        }
    }

    /// The same for somebody who signed in: what they are decides, and not
    /// what they say. `org_of` finds the organisation of a party.
    pub fn read_for(
        fields: &Map<String, Value>,
        viewer: &Viewer,
        org_of: impl FnOnce(&str) -> Result<Option<String>, StoreError>,
    ) -> Result<Self, Refused> {
        let mut who = Self::read(fields);
        who.reads_unowned = !viewer.has_scopes;
        let Some(principal) = viewer.principal.as_deref() else {
            return Ok(who);
        };
        let named = |id: &Option<String>| id.as_deref().and_then(party::name);
        let (org, own_party) = (named(&principal.org_id), named(&principal.party_id));
        who.is_verified = !principal.is_operator();
        if principal.has_role("admin") {
            who.org = who.org.or(org);
            who.party = who.party.or(own_party);
            who.says_who |= who.org.is_some() || who.party.is_some();
        } else {
            let asked = who.party.take().filter(|_| principal.has_role("org_admin"));
            if let (Some(org), true) = (&org, principal.has_role("org_admin")) {
                let asked_org = who.org.as_deref().and_then(party::name);
                if asked_org.is_some_and(|asked| asked != *org) {
                    return Err(Refused("org_admin may only ingest into its own org"));
                }
                if let Some(asked) = asked
                    .as_ref()
                    .filter(|asked| Some(*asked) != own_party.as_ref())
                {
                    // One that belongs to no organisation would be taken over.
                    if org_of(asked).map_err(Refused::from)?.as_ref() != Some(org) {
                        return Err(Refused("party_id is not a party of the caller's org"));
                    }
                }
            }
            who.party = asked.filter(|_| org.is_some()).or(own_party);
            who.org = org;
            who.participant = principal.participant_id.clone();
            who.agent = principal.agent_id.clone();
            who.user = who.user.or_else(|| party::name(&principal.subject));
            who.says_who = true;
        }
        if viewer.has_scopes && who.org.is_none() {
            return Err(Refused(
                "Authenticated principal lacks org_id for scoped ingest",
            ));
        }
        if viewer.bound() == Bound::NoOrg {
            return Err(Refused("Authenticated principal lacks org_id"));
        }
        who.is_completed |= viewer.has_scopes;
        // The party of this computer would be one for all organisations.
        let is_open = who.party.is_none() && who.participant.is_none();
        if is_open && (viewer.has_scopes || !principal.has_role("admin")) {
            who.party = who.org.as_deref().map(party_of_org);
        }
        Ok(who)
    }

    /// The party of somebody who names none.
    fn default_party(&self, local: &Local) -> Option<String> {
        let party = if self.is_verified {
            &local.device
        } else {
            &local.party
        };
        party.clone()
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
        filing.party = self.party.clone().or_else(|| self.default_party(local));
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
        filing.party = filing.party.or_else(|| self.default_party(local));
        filing
    }

    /// Whose the documents become. Without an owner every party finds them;
    /// only somebody who says nothing about who they are may ask for that.
    pub fn owner(&self, filing: &Filing, conn: &Connection) -> Result<Option<Owner>, Unknown> {
        let party = filing.party.clone();
        let party = party.or_else(|| party_of(conn, filing.participant.as_deref()?));
        let party = party.or_else(|| Some(party_of_org(filing.org.as_ref()?)));
        match party {
            Some(party) => Ok(Some(Owner {
                party,
                org: filing.org.clone(),
                reads_unowned: self.reads_unowned,
            })),
            None if self.says_who => Err(Unknown),
            None => Ok(None),
        }
    }
}

/// Somebody who signed in may not store this.
#[derive(Debug)]
pub struct Refused(pub &'static str);

impl From<StoreError> for Refused {
    fn from(e: StoreError) -> Self {
        log::warn!("could not look up a party: {e}");
        Self("the party could not be looked up")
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
