//! What every command prints: JSON as Python writes it, and one line for an
//! error (`cli/output.py`).

use std::fmt::Write as _;
use std::process::ExitCode;

use cymatix_core::pytext::repr_f64;
use cymatix_core::wire;
use serde_json::{json, Value};

/// What a command was asked for makes no sense.
pub const BAD_ARGUMENTS: u8 = 2;

/// `json.dumps`
#[derive(Clone, Copy)]
pub struct Style {
    pub sorts: bool,
    /// One value per line.
    pub indents: bool,
    /// No spaces at all.
    pub is_tight: bool,
    /// Other letters are written as `\u00fc`.
    pub is_ascii: bool,
}

/// As other programs read it: sorted and indented.
const REPORT: Style = Style {
    sorts: true,
    indents: true,
    is_tight: false,
    is_ascii: true,
};

impl Style {
    pub fn text(self, value: &Value) -> String {
        let mut out = String::new();
        self.write(value, 0, &mut out);
        out
    }

    fn write(self, value: &Value, depth: usize, out: &mut String) {
        match value {
            Value::Null => out.push_str("null"),
            Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Value::Number(n) => match n.as_f64() {
                Some(x) if n.is_f64() => out.push_str(&repr_f64(x)),
                _ => out.push_str(&n.to_string()),
            },
            Value::String(text) => quote(text, self.is_ascii, out),
            Value::Array(items) if items.is_empty() => out.push_str("[]"),
            Value::Object(fields) if fields.is_empty() => out.push_str("{}"),
            Value::Array(items) => {
                out.push('[');
                for (at, item) in items.iter().enumerate() {
                    self.next(at, depth + 1, out);
                    self.write(item, depth + 1, out);
                }
                self.end(depth, out);
                out.push(']');
            }
            Value::Object(fields) => {
                let mut fields: Vec<_> = fields.iter().collect();
                if self.sorts {
                    fields.sort_by_key(|(name, _)| *name);
                }
                out.push('{');
                for (at, (name, value)) in fields.into_iter().enumerate() {
                    self.next(at, depth + 1, out);
                    quote(name, self.is_ascii, out);
                    out.push_str(if self.is_tight { ":" } else { ": " });
                    self.write(value, depth + 1, out);
                }
                self.end(depth, out);
                out.push('}');
            }
        }
    }

    fn next(self, at: usize, depth: usize, out: &mut String) {
        if at > 0 {
            out.push(',');
        }
        if self.indents {
            self.end(depth, out);
        } else if at > 0 && !self.is_tight {
            out.push(' ');
        }
    }

    fn end(self, depth: usize, out: &mut String) {
        if self.indents {
            out.push('\n');
            out.push_str(&"  ".repeat(depth));
        }
    }
}

fn quote(text: &str, is_ascii: bool, out: &mut String) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            c if !is_ascii && c > '~' => out.push(c),
            c => {
                for unit in c.encode_utf16(&mut [0; 2]) {
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
        }
    }
    out.push('"');
}

pub fn print_json(report: &Value) {
    println!("{}", REPORT.text(report));
}

/// Under the names `[budget] wire_format` asks for.
pub fn print_wire(report: Value, wire_format: &str) {
    match wire_format {
        "canonical" => print_json(&wire::to_canonical(report.clone()).unwrap_or(report)),
        _ => print_json(&report),
    }
}

/// Says why there is no answer, where the answer would have been.
pub fn refused(error: &str, as_json: bool) -> ExitCode {
    if as_json {
        print_json(&json!({"ok": false, "error": error}));
    } else {
        eprintln!("{error}");
    }
    ExitCode::FAILURE
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_is_written_as_python_writes_it() {
        let value = json!({"b": [1, 1e-7, 2.0, []], "a": {"ü\u{7f}\n": null}, "c": "😀"});
        // json.dumps(value, indent=2, sort_keys=True)
        let report =
            "{\n  \"a\": {\n    \"\\u00fc\\u007f\\n\": null\n  },\n  \"b\": [\n    1,\n    \
                      1e-07,\n    2.0,\n    []\n  ],\n  \"c\": \"\\ud83d\\ude00\"\n}";
        assert_eq!(REPORT.text(&value), report);
        let line = Style {
            sorts: false,
            indents: false,
            is_tight: false,
            is_ascii: true,
        };
        let value = json!({"b": [1, 2], "a": true});
        assert_eq!(line.text(&value), r#"{"b": [1, 2], "a": true}"#);
        let tight = Style {
            is_tight: true,
            ..line
        };
        assert_eq!(tight.text(&value), r#"{"b":[1,2],"a":true}"#);
    }
}
