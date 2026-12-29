//! Which documents a caller may see at all (`QueryScope` in `plugins/api.py`,
//! `filter_gene_ids_by_scope`). A party decides what is found; a scope is a
//! limit that a plugin sets, and nothing gets around it.

use std::collections::{BTreeSet, HashMap, HashSet};

use rusqlite::{params_from_iter, Connection};
use serde::Deserialize;
use serde_json::Value;

use crate::pytext::{lower, strip};
use crate::signals::py_str;
use crate::store::{placeholders, StoreError};

#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Scope {
    pub org_id: Option<String>,
    pub party_id: Option<String>,
    pub participant_id: Option<String>,
    /// A document needs one of these tags.
    pub allowed_acl_tags: Option<BTreeSet<String>>,
    /// Documents that nobody owns.
    pub allow_unattributed: bool,
    pub denied_source_kinds: BTreeSet<String>,
    pub deny_all: bool,
}

impl Default for Scope {
    fn default() -> Self {
        Self {
            org_id: None,
            party_id: None,
            participant_id: None,
            allowed_acl_tags: None,
            allow_unattributed: true,
            denied_source_kinds: BTreeSet::new(),
            deny_all: false,
        }
    }
}

impl Scope {
    /// Nothing is guessed: a limit with a wrong name would be no limit.
    pub fn read(value: &Value) -> Result<Self, String> {
        if !value.is_object() {
            // A list would be read as the fields in order, so `[]` as no limit.
            return Err("not a scope: it is no object".into());
        }
        let mut scope = Self::deserialize(value).map_err(|e| format!("not a scope: {e}"))?;
        // As the store keeps them.
        let names = [&mut scope.org_id, &mut scope.party_id];
        for id in names.into_iter().flatten() {
            *id = lower(strip(id));
        }
        Ok(scope)
    }

    pub fn nothing() -> Self {
        Self {
            allow_unattributed: false,
            deny_all: true,
            ..Self::default()
        }
    }

    pub fn is_unrestricted(&self) -> bool {
        *self == Self::default()
    }

    /// The narrowest that keeps to both.
    pub fn intersect(&self, other: &Self) -> Self {
        let narrowed = |a: &Option<String>, b: &Option<String>| match (a, b) {
            (Some(a), Some(b)) if a != b => Err(()),
            (Some(id), _) | (None, Some(id)) => Ok(Some(id.clone())),
            (None, None) => Ok(None),
        };
        let ids = || {
            Ok::<_, ()>((
                narrowed(&self.org_id, &other.org_id)?,
                narrowed(&self.party_id, &other.party_id)?,
                narrowed(&self.participant_id, &other.participant_id)?,
            ))
        };
        let ids = ids();
        let Ok((org_id, party_id, participant_id)) = ids else {
            return Self::nothing();
        };
        if self.deny_all || other.deny_all {
            return Self::nothing();
        }
        let tags = match (&self.allowed_acl_tags, &other.allowed_acl_tags) {
            (Some(a), Some(b)) => Some(a & b),
            (a, b) => a.clone().or_else(|| b.clone()),
        };
        Self {
            org_id,
            party_id,
            participant_id,
            allowed_acl_tags: tags,
            allow_unattributed: self.allow_unattributed && other.allow_unattributed,
            denied_source_kinds: &self.denied_source_kinds | &other.denied_source_kinds,
            deny_all: false,
        }
    }

    /// Those of `ids` that may be seen. One that is not stored is judged as a
    /// document that nobody owns.
    pub fn visible(
        &self,
        conn: &Connection,
        has_owners: bool,
        ids: &[String],
    ) -> Result<HashSet<String>, StoreError> {
        if self.deny_all || (!has_owners && !self.allow_unattributed) {
            return Ok(HashSet::new());
        }
        let mut visible: HashSet<String> =
            ids.iter().filter(|id| !id.is_empty()).cloned().collect();
        if self.is_unrestricted() {
            return Ok(visible);
        }
        let all: Vec<String> = visible.iter().cloned().collect();
        let mut owners: HashMap<String, Owner> = HashMap::new();
        for batch in all.chunks(500).filter(|_| has_owners) {
            let sql = format!(
                "SELECT gene_id, org_id, party_id, participant_id FROM gene_attribution \
                 WHERE gene_id IN ({})",
                placeholders(batch.len())
            );
            let mut find = conn.prepare_cached(&sql)?;
            let mut rows = find.query(params_from_iter(batch))?;
            while let Some(row) = rows.next()? {
                owners.insert(row.get(0)?, [row.get(1)?, row.get(2)?, row.get(3)?]);
            }
        }
        visible.retain(|id| match owners.get(id) {
            Some(owner) => self.fits(owner),
            None => self.allow_unattributed,
        });
        if self.allowed_acl_tags.is_none() && self.denied_source_kinds.is_empty() {
            return Ok(visible);
        }

        let left: Vec<String> = visible.iter().cloned().collect();
        let mut about: HashMap<String, (Option<String>, Option<String>)> = HashMap::new();
        for batch in left.chunks(500) {
            let sql = format!(
                "SELECT gene_id, source_kind, promoter FROM genes WHERE gene_id IN ({})",
                placeholders(batch.len())
            );
            let mut find = conn.prepare_cached(&sql)?;
            let mut rows = find.query(params_from_iter(batch))?;
            while let Some(row) = rows.next()? {
                about.insert(row.get(0)?, (row.get(1)?, row.get(2)?));
            }
        }
        visible.retain(|id| {
            let (kind, notes) = about.get(id).cloned().unwrap_or_default();
            let is_denied = kind.is_some_and(|kind| self.denied_source_kinds.contains(&kind));
            let has_tag = |wanted: &BTreeSet<String>| {
                let tags = acl_tags(notes.as_deref().unwrap_or_default());
                tags.iter().any(|tag| wanted.contains(tag))
            };
            !is_denied && self.allowed_acl_tags.as_ref().is_none_or(has_tag)
        });
        Ok(visible)
    }

    fn fits(&self, [org, party, participant]: &Owner) -> bool {
        let is =
            |wanted: &Option<String>, held: &Option<String>| wanted.is_none() || wanted == held;
        is(&self.org_id, org) && is(&self.party_id, party) && is(&self.participant_id, participant)
    }
}

/// Organisation, party and participant.
type Owner = [Option<String>; 3];

/// The tags in a document's notes, which are JSON. Those in its metadata come
/// before its own.
fn acl_tags(notes: &str) -> Vec<String> {
    let notes: Value = serde_json::from_str(notes).unwrap_or_default();
    let own = &notes["metadata"]["acl_tags"];
    let tags = if own.is_null() {
        &notes["acl_tags"]
    } else {
        own
    };
    let tags = tags.as_array().into_iter().flatten();
    tags.filter(|tag| !tag.is_null()).map(py_str).collect()
}
