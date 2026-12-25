//! Changes one entry in a TOML file and leaves the rest as it was written,
//! with its comments.

use serde_json::{Map, Value};
use toml_edit::{Array, DocumentMut, InlineTable, Item, Table, TableLike};

/// What the file says, without how it says it. A date becomes a text.
pub fn read(text: &str) -> Result<Map<String, Value>, String> {
    let document: DocumentMut = text.parse().map_err(|e: toml_edit::TomlError| {
        // The rest of the message shows a line of the file, and what it holds.
        e.message().to_string()
    })?;
    Ok(table(document.as_table()))
}

fn table(from: &dyn TableLike) -> Map<String, Value> {
    let fields = from.iter();
    fields
        .map(|(name, item)| (name.into(), plain(item)))
        .collect()
}

fn plain(item: &Item) -> Value {
    match item {
        Item::None => Value::Null,
        Item::Value(value) => plain_value(value),
        Item::Table(fields) => table(fields).into(),
        Item::ArrayOfTables(items) => items.iter().map(|t| Value::from(table(t))).collect(),
    }
}

fn plain_value(value: &toml_edit::Value) -> Value {
    use toml_edit::Value as Toml;
    match value {
        Toml::String(text) => text.value().as_str().into(),
        Toml::Integer(n) => (*n.value()).into(),
        // JSON has no number for `nan` and `inf`.
        Toml::Float(x) => match serde_json::Number::from_f64(*x.value()) {
            Some(x) => x.into(),
            None => x.value().to_string().into(),
        },
        Toml::Boolean(b) => (*b.value()).into(),
        Toml::Datetime(at) => at.value().to_string().into(),
        Toml::Array(items) => items.iter().map(plain_value).collect(),
        Toml::InlineTable(fields) => table(fields).into(),
    }
}

/// `text` with the table at `path` changed from `old` to `new`. Only what
/// differs is touched.
pub fn update(
    text: &str,
    path: &[&str],
    old: &Map<String, Value>,
    new: &Map<String, Value>,
) -> Result<String, String> {
    let mut document: DocumentMut = text.parse().map_err(|e: toml_edit::TomlError| {
        let message = e.message();
        message.to_string()
    })?;
    let mut node: &mut dyn TableLike = document.as_table_mut();
    for (depth, name) in path.iter().enumerate() {
        if node.get(name).is_none() {
            let mut made = Table::new();
            // `[a.b]` needs no line for `[a]`.
            made.set_implicit(depth + 1 < path.len());
            node.insert(name, Item::Table(made));
        }
        let item = node.get_mut(name).expect("it was just made");
        node = item
            .as_table_like_mut()
            .ok_or_else(|| format!("{name} is not a table"))?;
    }
    change(node, old, new);
    let changed = document.to_string();
    // New lines end like the others.
    Ok(match text.contains("\r\n") {
        true => changed.replace("\r\n", "\n").replace('\n', "\r\n"),
        false => changed,
    })
}

fn change(node: &mut dyn TableLike, old: &Map<String, Value>, new: &Map<String, Value>) {
    let nothing = Map::new();
    for (name, value) in new {
        if old.get(name) == Some(value) {
            continue;
        }
        if let Value::Object(fields) = value {
            let before = old.get(name).and_then(Value::as_object);
            if before.is_none() {
                node.insert(name, Item::Table(Table::new()));
            }
            let inner = node.get_mut(name).and_then(Item::as_table_like_mut);
            if let Some(inner) = inner {
                change(inner, before.unwrap_or(&nothing), fields);
            }
            continue;
        }
        let mut value = written(value);
        match node.get_mut(name).and_then(Item::as_value_mut) {
            Some(there) => {
                // A comment behind it stays.
                *value.decor_mut() = there.decor().clone();
                *there = value;
            }
            None => {
                node.insert(name, Item::Value(value));
            }
        }
    }
}

fn written(value: &Value) -> toml_edit::Value {
    match value {
        Value::Bool(b) => (*b).into(),
        Value::Number(n) => match n.as_i64() {
            Some(n) => n.into(),
            None => n.as_f64().unwrap_or_default().into(),
        },
        Value::String(text) => text.into(),
        Value::Array(items) => Array::from_iter(items.iter().map(written)).into(),
        Value::Object(fields) => {
            let fields = fields
                .iter()
                .map(|(name, value)| (name.as_str(), written(value)));
            InlineTable::from_iter(fields).into()
        }
        // An entry of ours holds none, and TOML has none.
        Value::Null => "".into(),
    }
}

// -- Taking a table out --------------------------------------------------------

/// The keys of a `[table]` or `[[table]]` line.
fn header(line: &str) -> Option<Vec<String>> {
    if !line.trim_start().starts_with('[') {
        return None;
    }
    let mut node = Value::Object(read(line.trim()).ok()?);
    let mut keys = Vec::new();
    loop {
        node = match node {
            Value::Array(mut items) if !items.is_empty() => items.swap_remove(0),
            Value::Object(fields) => match fields.into_iter().next() {
                Some((key, inner)) => {
                    keys.push(key);
                    inner
                }
                None => return Some(keys),
            },
            _ => return Some(keys),
        };
    }
}

/// `data` without what is at `path`, and without the tables that leaves empty.
fn without(mut data: Map<String, Value>, path: &[&str]) -> Map<String, Value> {
    fn take(fields: &mut Map<String, Value>, path: &[&str]) {
        let Some((first, rest)) = path.split_first() else {
            return;
        };
        if rest.is_empty() {
            fields.shift_remove(*first);
        } else if let Some(Value::Object(inner)) = fields.get_mut(*first) {
            take(inner, rest);
            if inner.is_empty() {
                fields.shift_remove(*first);
            }
        }
    }
    take(&mut data, path);
    data
}

/// `text` without the table at `path` and the tables under it. All else stays
/// to the byte, also comments behind our last key. Refuses when that would
/// change anything else, as for an entry on one line.
pub fn cut(text: &str, path: &[&str]) -> Result<String, String> {
    let shown = path.join(".");
    let (mut kept, mut ours) = (String::with_capacity(text.len()), Vec::new());
    let mut is_ours = false;
    for line in text.split_inclusive('\n') {
        if let Some(keys) = header(line) {
            let was_ours = is_ours;
            is_ours = keys.len() >= path.len() && keys.iter().zip(path).all(|(a, b)| a == b);
            if was_ours && !is_ours {
                kept.extend(rest_of(&ours));
                ours.clear();
            }
        }
        match is_ours {
            true => ours.push(line),
            false => kept.push_str(line),
        }
    }
    kept.extend(rest_of(&ours));

    let after = read(&kept).map_err(|e| format!("cutting {shown} would break the file: {e}"))?;
    let before = read(text)?;
    let mut left = Some(&after);
    let (last, chain) = path.split_last().expect("a path has a key");
    for key in chain {
        left = left.and_then(|fields| fields.get(*key)?.as_object());
    }
    if left.is_some_and(|fields| fields.contains_key(*last)) {
        return Err(format!("{shown} is not a plain [table]"));
    }
    if without(after, path) != without(before, path) {
        return Err(format!("cutting {shown} would change other settings"));
    }
    Ok(kept)
}

/// The comments behind the last key belong to whoever wrote them.
fn rest_of<'a>(lines: &[&'a str]) -> Vec<&'a str> {
    let is_empty = |line: &&str| line.trim().is_empty();
    let is_note = |line: &&str| is_empty(line) || line.trim_start().starts_with('#');
    let keys = lines.iter().rposition(|line| !is_note(line));
    let notes = &lines[keys.map_or(0, |at| at + 1)..];
    let first = notes.iter().position(|line| !is_empty(line));
    notes[first.unwrap_or(notes.len())..].to_vec()
}

#[cfg(test)]
mod tests {
    use super::*;

    const PATH: [&str; 2] = ["servers", "ours"];

    #[test]
    fn a_table_is_cut_out_and_comments_stay() {
        let text = "# top\na = 1\n\n# about ours\n[servers.ours]\nx = 1\n\n[servers.ours.env]\n\
                    y = 2\n\n# not ours\n[servers.other]\nz = '[servers.ours]'\n";
        let left =
            "# top\na = 1\n\n# about ours\n# not ours\n[servers.other]\nz = '[servers.ours]'\n";
        assert_eq!(cut(text, &PATH).unwrap(), left);
        let ends = "a = 1\r\n[servers.ours]\r\nx = 1\r\n";
        assert_eq!(cut(ends, &PATH).unwrap(), "a = 1\r\n");
    }

    #[test]
    fn what_cannot_be_cut_cleanly_is_refused() {
        for text in [
            "[servers]\nours = { x = 1 }\n",
            "servers.ours.x = 1\n",
            "[servers.ours]\nx = '''\n[other]\n'''\n",
        ] {
            assert!(cut(text, &PATH).is_err(), "{text}");
        }
    }

    #[test]
    fn only_what_differs_is_written() {
        let text = "[servers]\nours = { x = 1, env = { a = 'b' } } # mine\n";
        let old = read(text).unwrap()["servers"]["ours"].clone();
        let mut new = old.clone();
        new["env"]["c"] = "d".into();
        let (old, new) = (old.as_object().unwrap(), new.as_object().unwrap());
        let changed = update(text, &PATH, old, new).unwrap();
        assert!(
            changed.contains("a = 'b'") && changed.contains("# mine"),
            "{changed}"
        );
        assert_eq!(
            read(&changed).unwrap()["servers"]["ours"],
            Value::from(new.clone())
        );
    }
}
