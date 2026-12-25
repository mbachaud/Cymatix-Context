//! A caller who proved who they are (`Principal` in `plugins/api.py`), and
//! what follows from that for what they read and write.

use std::collections::BTreeSet;
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::pytext::{char_len, lower, strip};
use crate::scope::Scope;

/// How the holder of `[server] admin_token` signed in. No plugin may say so.
pub const OPERATOR: &str = "bearer_admin";
const ANONYMOUS: &str = "anonymous";
/// Of what a plugin wants to be told again.
const LONGEST_ATTRIBUTES: usize = 16 * 1024;
/// The store cuts longer names, and two could become one.
const LONGEST_NAME: usize = 64;

#[derive(Debug, Clone, PartialEq, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct Principal {
    pub subject: String,
    pub org_id: Option<String>,
    pub party_id: Option<String>,
    pub participant_id: Option<String>,
    pub agent_id: Option<String>,
    pub roles: BTreeSet<String>,
    pub scopes: BTreeSet<String>,
    pub auth_method: String,
    /// Handed back to plugins as it is.
    pub attributes: Map<String, Value>,
}

/// Whose records somebody may list, read and write (`caller_org_constraint`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Bound {
    Nothing,
    Org(String),
    /// Signed in, but without an organisation: nobody's.
    NoOrg,
}

impl Principal {
    /// Who holds the admin token.
    pub fn operator() -> Self {
        let texts = |all: &[&str]| all.iter().map(|text| text.to_string()).collect();
        Self {
            subject: "admin_token".into(),
            roles: texts(&["admin", "org_admin"]),
            scopes: texts(&["*"]),
            auth_method: OPERATOR.into(),
            ..Self::default()
        }
    }

    /// Whom a plugin recognised.
    pub fn read(value: &Value) -> Result<Self, String> {
        if !value.is_object() {
            return Err("the principal is no object".into());
        }
        let mut who = Self::deserialize(value).map_err(|e| format!("not a principal: {e}"))?;
        if who.subject.trim().is_empty() {
            return Err("the principal has no subject".into());
        }
        if [OPERATOR, ANONYMOUS].contains(&who.auth_method.as_str()) {
            let method = &who.auth_method;
            return Err(format!("a plugin cannot sign in anybody as {method:?}"));
        }
        if who.auth_method.is_empty() {
            who.auth_method = "plugin".into();
        }
        let length = serde_json::to_string(&who.attributes).map_or(usize::MAX, |text| text.len());
        if length > LONGEST_ATTRIBUTES {
            return Err("the attributes are longer than 16 KB".into());
        }
        // An empty name names nobody.
        for id in [
            &mut who.org_id,
            &mut who.party_id,
            &mut who.participant_id,
            &mut who.agent_id,
        ] {
            *id = id.take().filter(|id| !id.trim().is_empty());
        }
        // As the store keeps them, so that all of it means the same one.
        for id in [&mut who.org_id, &mut who.party_id].into_iter().flatten() {
            *id = lower(strip(id));
            if char_len(id) > LONGEST_NAME {
                return Err("an org_id or party_id has more than 64 characters".into());
            }
        }
        Ok(who)
    }

    pub fn is_operator(&self) -> bool {
        self.auth_method == OPERATOR
    }

    pub fn has_role(&self, role: &str) -> bool {
        self.roles.contains(role)
    }

    pub fn bound(&self) -> Bound {
        match &self.org_id {
            _ if self.has_role("admin") => Bound::Nothing,
            Some(org) => Bound::Org(org.clone()),
            None => Bound::NoOrg,
        }
    }

    /// The session as the store knows it: two callers may use one name for it.
    pub fn session(&self, named: &str) -> String {
        // Or `a` with the session `b:x` would be `a:b` with the session `x`.
        let part = |name: &str| name.replace('%', "%25").replace(':', "%3A");
        let org = part(self.org_id.as_deref().unwrap_or("default"));
        format!("{org}:{}:{named}", part(&self.subject))
    }
}

/// What a request may see, and as whom. The default is somebody at this
/// computer, who sees everything.
#[derive(Debug, Clone, Default)]
pub struct Viewer {
    pub principal: Option<Arc<Principal>>,
    pub scope: Option<Arc<Scope>>,
    /// Plugins set scopes here, for this caller or for others.
    pub has_scopes: bool,
}

impl Viewer {
    pub fn bound(&self) -> Bound {
        let principal = self.principal.as_ref();
        principal.map_or(Bound::Nothing, |principal| principal.bound())
    }

    /// The limit of the organisation, which holds without any plugin.
    fn bound_scope(&self) -> Option<Scope> {
        match self.bound() {
            Bound::Nothing => None,
            Bound::NoOrg => Some(Scope::nothing()),
            Bound::Org(org) => Some(Scope {
                org_id: Some(org),
                ..Scope::default()
            }),
        }
    }

    /// Everything that limits what this caller may see.
    pub fn limit(&self) -> Option<Arc<Scope>> {
        match (self.bound_scope(), &self.scope) {
            (Some(bound), Some(scope)) => Some(Arc::new(bound.intersect(scope))),
            (Some(bound), None) => Some(Arc::new(bound)),
            (None, scope) => scope.clone(),
        }
    }

    /// Whether they may not see all that their organisation has.
    pub fn is_narrowed(&self) -> bool {
        self.limit().is_some_and(|limit| match self.bound_scope() {
            Some(bound) => *limit != bound || bound.deny_all,
            None => !limit.is_unrestricted(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn two_callers_never_share_a_session() {
        let who = |org: Option<&str>, subject: &str| Principal {
            org_id: org.map(String::from),
            subject: subject.into(),
            ..Principal::default()
        };
        assert_eq!(who(Some("acme"), "ann").session("x"), "acme:ann:x");
        assert_eq!(who(None, "ann").session("x"), "default:ann:x");
        let clashes = [
            who(Some("acme"), "a").session("b:x"),
            who(Some("acme"), "a:b").session("x"),
            who(Some("acme:a"), "b").session("x"),
            who(Some("acme"), "a%3Ab").session("x"),
        ];
        let unique: BTreeSet<&String> = clashes.iter().collect();
        assert_eq!(unique.len(), clashes.len(), "{clashes:?}");
    }
}
