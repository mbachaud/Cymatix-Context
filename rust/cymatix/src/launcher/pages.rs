//! The pages of the dashboard. The Python launcher and this one use the same
//! files, which are a part of this program; both must give the same HTML.

use std::sync::LazyLock;

use cymatix_core::pytext::repr_f64;
use minijinja::formatting::{self, FormatStyle};
use minijinja::syntax::SyntaxConfig;
use minijinja::value::{Serde, ValueKind};
use minijinja::{AutoEscape, Environment, Error, ErrorKind, Value};

use crate::output::Style;

macro_rules! templates {
    ($($name:literal),* $(,)?) => {
        [$(($name, include_str!(concat!(
            "../../../../cymatix_context/launcher/templates/", $name
        )))),*]
    };
}

macro_rules! files {
    ($($name:literal: $kind:literal),* $(,)?) => {
        [$(($name, $kind, include_bytes!(concat!(
            "../../../../cymatix_context/launcher/static/", $name
        )).as_slice())),*]
    };
}

const TEMPLATES: [(&str, &str); 20] = templates![
    "dashboard.html",
    "layout.html",
    "components/agents_panel.html",
    "components/controls.html",
    "components/database_panel.html",
    "components/delivery_panel.html",
    "components/diagnostics_panel.html",
    "components/genes_panel.html",
    "components/graph_summary_panel.html",
    "components/host_status_panel.html",
    "components/models_panel.html",
    "components/observability_panel.html",
    "components/panels.html",
    "components/participants_panel.html",
    "components/parties_panel.html",
    "components/pipeline_panel.html",
    "components/plugins_view.html",
    "components/support_view.html",
    "components/switchboard_panel.html",
    "components/tools_panel.html",
];

const FILES: [(&str, &str, &[u8]); 5] = files![
    "launcher.css": "text/css; charset=utf-8",
    "launcher.js": "text/javascript; charset=utf-8",
    "plugins.js": "text/javascript; charset=utf-8",
    "support.js": "text/javascript; charset=utf-8",
    "icons/favicon.ico": "image/vnd.microsoft.icon",
];

/// A file under `/static/`, with its type.
pub fn file(name: &str) -> Option<(&'static str, &'static [u8])> {
    let mut files = FILES.iter();
    let found = files.find(|(known, _, _)| *known == name);
    found.map(|(_, kind, bytes)| (*kind, *bytes))
}

pub fn render(template: &str, context: &serde_json::Value) -> Result<String, String> {
    static PAGES: LazyLock<Environment<'static>> = LazyLock::new(pages);
    let page = PAGES.get_template(template);
    let html = page.and_then(|page| page.render(Value::from(Serde(context))));
    html.map_err(|e| format!("{template} cannot be shown: {e:#}"))
}

fn pages() -> Environment<'static> {
    let mut pages = Environment::new();
    let syntax = SyntaxConfig::builder()
        .trim_blocks(true)
        .lstrip_blocks(true)
        .build();
    pages.set_syntax(syntax.expect("only the spaces are set"));
    pages.set_auto_escape_callback(|_| AutoEscape::Html);
    pages.set_formatter(|out, _, value| {
        let text = shown(value);
        let html = if value.is_safe() {
            text
        } else {
            escaped(&text)
        };
        out.write_str(&html).map_err(Error::from)
    });
    pages.add_filter("forceescape", |value: &Value| {
        Value::from_safe_string(escaped(&shown(value)))
    });
    pages.add_filter("tojson", |value: Serde<serde_json::Value>| {
        Value::from_safe_string(json(&value.0))
    });
    pages.add_filter(
        "truncate",
        |text: String, most: usize, _: bool, end: String, _: usize| match text.chars().count()
            > most
        {
            true => text.chars().take(most).chain(end.chars()).collect(),
            false => text,
        },
    );
    pages.set_unknown_method_callback(|_, value, method, args| match (method, args) {
        ("format", args) if value.kind() == ValueKind::String => {
            let text = value.as_str().unwrap_or_default();
            formatting::format(FormatStyle::StrFormat, text, args).map(Value::from)
        }
        ("get", [key]) if value.kind() == ValueKind::Map => {
            let found = value.get_item(key)?;
            Ok(if found.is_undefined() {
                ().into()
            } else {
                found
            })
        }
        ("get", [key, otherwise]) if value.kind() == ValueKind::Map => {
            let found = value.get_item(key)?;
            Ok(if found.is_undefined() {
                otherwise.clone()
            } else {
                found
            })
        }
        _ => Err(ErrorKind::UnknownMethod.into()),
    });
    for (name, text) in TEMPLATES {
        // Windows checkouts have other line ends.
        let added = pages.add_template_owned(name, text.replace("\r\n", "\n"));
        added.unwrap_or_else(|e| panic!("{name} is a part of this program: {e:#}"));
    }
    pages
}

/// `str(value)`
fn shown(value: &Value) -> String {
    match value.kind() {
        ValueKind::None => "None".into(),
        ValueKind::Bool if value.is_true() => "True".into(),
        ValueKind::Bool => "False".into(),
        ValueKind::Number if !value.is_integer() => {
            let number = f64::try_from(value.clone());
            number.map_or_else(|_| value.to_string(), repr_f64)
        }
        _ => value.to_string(),
    }
}

/// As `markupsafe` writes it.
fn escaped(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '\'' => out.push_str("&#39;"),
            '"' => out.push_str("&#34;"),
            c => out.push(c),
        }
    }
    out
}

/// JSON that can stand anywhere in HTML (`htmlsafe_json_dumps`).
fn json(value: &serde_json::Value) -> String {
    let style = Style {
        sorts: true,
        indents: false,
        is_tight: false,
        is_ascii: true,
    };
    let text = style.text(value);
    let text = text.replace('<', "\\u003c").replace('>', "\\u003e");
    text.replace('&', "\\u0026").replace('\'', "\\u0027")
}
