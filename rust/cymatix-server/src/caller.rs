//! Who a request is from, as the guard found out. Every route that touches
//! the store asks here for its engine, and gets one that shows only what this
//! caller may see.

use std::collections::BTreeSet;
use std::ops::Deref;
use std::sync::Arc;

use axum::extract::FromRequestParts;
use axum::http::request::Parts;
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use cymatix_core::engine::Engine;
use cymatix_core::principal::Viewer;
use serde_json::Value;

use crate::routes::about::{has_admin_token, knows_admin_token};
use crate::routes::{detail, error};
use crate::Shared;

/// More ids than anybody reads are not recorded.
const MOST_IDS: usize = 1000;

#[derive(Debug, Clone)]
pub(crate) struct Caller {
    pub viewer: Viewer,
    /// A plugin has allowed this request.
    pub is_authorized: bool,
}

/// What a route adds to the record of its request.
#[derive(Debug, Clone, Default)]
pub(crate) struct Note {
    pub action: Option<String>,
    pub reason: Option<String>,
    pub resource_ids: Vec<String>,
}

impl<S: Sync> FromRequestParts<S> for Caller {
    type Rejection = Response;

    async fn from_request_parts(parts: &mut Parts, _: &S) -> Result<Self, Response> {
        // The guard always leaves one. Without it nobody knows who this is.
        parts.extensions.get::<Self>().cloned().ok_or_else(|| {
            log::error!("a request passed without a check");
            error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
        })
    }
}

/// An engine for one request. It keeps the store open that it reads.
pub(crate) enum View {
    Whole(Arc<Engine>),
    Limited(Box<Engine>, #[allow(dead_code)] Arc<Engine>),
}

impl Deref for View {
    type Target = Engine;

    fn deref(&self) -> &Engine {
        match self {
            Self::Whole(engine) => engine,
            Self::Limited(engine, _) => engine,
        }
    }
}

impl Caller {
    pub fn engine(&self, shared: &Shared) -> View {
        let whole = shared.whole_engine();
        let viewer = &self.viewer;
        if viewer.principal.is_none() && viewer.scope.is_none() && !viewer.has_scopes {
            return View::Whole(whole);
        }
        View::Limited(Box::new(whole.seen_by(viewer.clone())), whole)
    }

    pub fn is_signed_in(&self) -> bool {
        self.viewer.principal.is_some()
    }

    /// The session as the store knows it: two callers may use one name for it.
    pub fn session(&self, named: &str) -> String {
        match &self.viewer.principal {
            Some(principal) => principal.session(named),
            None => named.into(),
        }
    }

    /// For what changes the whole server (`build_admin_auth`): the admin
    /// token, if there is one, or somebody a plugin allowed or made an admin.
    pub fn refuse_stranger(&self, shared: &Shared, headers: &HeaderMap) -> Option<Response> {
        self.refuse_without(&["admin"], shared, headers)
    }

    /// The same for what keeps to the caller's organisation by itself.
    pub fn refuse_outsider(&self, shared: &Shared, headers: &HeaderMap) -> Option<Response> {
        self.refuse_without(&["admin", "org_admin"], shared, headers)
    }

    /// For what tells about the whole store, and not only about what this
    /// caller may see. A plugin that authorizes has allowed it by name.
    pub fn refuse_limited(&self) -> Option<Response> {
        let text = "This is about the whole store, of which you may see a part";
        self.is_limited()
            .then(|| error(StatusCode::FORBIDDEN, text))
    }

    pub fn is_limited(&self) -> bool {
        !self.is_authorized && self.viewer.limit().is_some()
    }

    fn refuse_without(
        &self,
        roles: &[&str],
        shared: &Shared,
        headers: &HeaderMap,
    ) -> Option<Response> {
        if let Some(principal) = &self.viewer.principal {
            if self.is_authorized || roles.iter().any(|role| principal.has_role(role)) {
                return None;
            }
        }
        let is_fine = match &self.viewer.principal {
            // That no token is set opens nothing to somebody known who is no
            // admin, but for what keeps to their organisation anyway.
            Some(_) if roles == ["admin"] => {
                has_admin_token(shared) && knows_admin_token(shared, headers)
            }
            _ => knows_admin_token(shared, headers),
        };
        (!is_fine).then(|| detail(StatusCode::UNAUTHORIZED, "admin token required"))
    }
}

/// The ids of all documents an answer names.
pub(crate) fn resource_ids(answer: &Value) -> Vec<String> {
    const ONE: [&str; 2] = ["gene_id", "document_id"];
    const MANY: [&str; 5] = [
        "gene_ids",
        "document_ids",
        "delivered_gene_ids",
        "delivered_document_ids",
        "file_gene_ids",
    ];
    fn look(value: &Value, found: &mut BTreeSet<String>) {
        if found.len() >= MOST_IDS {
            return;
        }
        match value {
            Value::Array(items) => items.iter().for_each(|item| look(item, found)),
            Value::Object(fields) => {
                for (name, value) in fields {
                    match value {
                        Value::String(id) if ONE.contains(&name.as_str()) => {
                            found.insert(id.clone());
                        }
                        Value::Array(ids) if MANY.contains(&name.as_str()) => {
                            let ids = ids.iter().filter_map(Value::as_str);
                            found.extend(ids.take(MOST_IDS).map(String::from));
                        }
                        other => look(other, found),
                    }
                }
            }
            _ => {}
        }
    }
    let mut found = BTreeSet::new();
    look(answer, &mut found);
    found.into_iter().take(MOST_IDS).collect()
}
