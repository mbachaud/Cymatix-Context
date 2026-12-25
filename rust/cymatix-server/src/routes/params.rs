//! Values after the `?` of an address, read and refused as FastAPI does.

use axum::extract::Query;
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::pytext::{parse_float, parse_int};
use serde_json::{json, Value};

pub type RawParams = Query<Vec<(String, String)>>;

pub struct Params(Vec<(String, String)>);

impl From<RawParams> for Params {
    fn from(Query(pairs): RawParams) -> Self {
        Self(pairs)
    }
}

/// What the caller gets for a value that cannot be read.
pub type Refused = Box<Response>;

fn refuse(problem: Value) -> Refused {
    let body = Json(json!({ "detail": [problem] }));
    Box::new((StatusCode::UNPROCESSABLE_ENTITY, body).into_response())
}

impl Params {
    /// The last value given wins.
    pub fn text(&self, name: &str) -> Option<&str> {
        let mut found = self.0.iter().rev().filter(|(key, _)| key == name);
        found.next().map(|(_, value)| value.as_str())
    }

    pub fn owned(&self, name: &str) -> Option<String> {
        self.text(name).map(String::from)
    }

    pub fn whole(&self, name: &str, default: i64) -> Result<i64, Refused> {
        let Some(text) = self.text(name) else {
            return Ok(default);
        };
        let is_whole = |x: &f64| x.fract() == 0.0 && x.abs() < 9e15;
        let read = parse_int(text).or_else(|| {
            let number = parse_float(text).filter(is_whole)?;
            Some(number as i64)
        });
        read.ok_or_else(|| {
            refuse(json!({
                "type": "int_parsing",
                "loc": ["query", name],
                "msg": "Input should be a valid integer, unable to parse string as an integer",
                "input": text,
            }))
        })
    }

    pub fn flag(&self, name: &str, default: bool) -> Result<bool, Refused> {
        let Some(text) = self.text(name) else {
            return Ok(default);
        };
        match text.to_lowercase().as_str() {
            "1" | "true" | "t" | "yes" | "y" | "on" => Ok(true),
            "0" | "false" | "f" | "no" | "n" | "off" => Ok(false),
            _ => Err(refuse(json!({
                "type": "bool_parsing",
                "loc": ["query", name],
                "msg": "Input should be a valid boolean, unable to interpret input",
                "input": text,
            }))),
        }
    }

    pub fn number(&self, name: &str) -> Result<Option<f64>, Refused> {
        let Some(text) = self.text(name) else {
            return Ok(None);
        };
        parse_float(text).map(Some).ok_or_else(|| {
            refuse(json!({
                "type": "float_parsing",
                "loc": ["query", name],
                "msg": "Input should be a valid number, unable to parse string as a number",
                "input": text,
            }))
        })
    }

    pub fn required(&self, name: &str) -> Result<String, Refused> {
        self.owned(name).ok_or_else(|| {
            refuse(json!({
                "type": "missing",
                "loc": ["query", name],
                "msg": "Field required",
                "input": null,
            }))
        })
    }
}
