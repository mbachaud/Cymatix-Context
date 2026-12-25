//! Which versions of Cymatix a plugin works with: `>=1.0,<2`.

use std::cmp::Ordering;

/// The numbers at the start, without zeros at the end: `1.0.0rc1` is `1`.
fn numbers(version: &str) -> Option<Vec<u64>> {
    let mut out = Vec::new();
    for part in version.trim().split('.') {
        let digits: String = part.chars().take_while(char::is_ascii_digit).collect();
        if digits.is_empty() {
            break;
        }
        out.push(digits.parse().ok()?);
        if digits.len() < part.len() {
            break;
        }
    }
    let is_empty = out.is_empty();
    while out.last() == Some(&0) {
        out.pop();
    }
    (!is_empty).then_some(out)
}

/// Which of the two is newer; `None` if one is no version.
pub(crate) fn order(a: &str, b: &str) -> Option<Ordering> {
    Some(numbers(a)?.cmp(&numbers(b)?))
}

pub fn admits(rule: &str, version: &str) -> Result<bool, String> {
    let bad = || format!("invalid requires_core {rule:?}");
    let version = numbers(version).ok_or_else(bad)?;
    let mut all = true;
    for one in rule.split(',').map(str::trim) {
        let at = one.find(|c: char| c.is_ascii_digit()).ok_or_else(bad)?;
        let (sign, wanted) = one.split_at(at);
        let is_plain = wanted.split('.').all(|part| part.parse::<u64>().is_ok());
        let wanted = numbers(wanted).filter(|_| is_plain).ok_or_else(bad)?;
        let order = version.cmp(&wanted);
        all &= match sign.trim() {
            ">=" => order != Ordering::Less,
            "<=" => order != Ordering::Greater,
            ">" => order == Ordering::Greater,
            "<" => order == Ordering::Less,
            "==" => order == Ordering::Equal,
            "!=" => order != Ordering::Equal,
            _ => return Err(bad()),
        };
    }
    Ok(all)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_are_compared_by_their_numbers() {
        for (rule, version, fits) in [
            (">=1.0,<2", "1.0.0", true),
            (">=1.0,<2", "1.10", true),
            (">=1.0,<2", "2.0", false),
            (">=1.2", "1.10", true),
            (">=1.2", "1.1.9", false),
            ("==1", "1.0.0", true),
            ("!=1.1", "1.1", false),
            (">1, <=1.5", "1.5", true),
            (">=0", "0.0.1", true),
            (">=1.0", "1.0.0rc1", true),
        ] {
            assert_eq!(admits(rule, version), Ok(fits), "{rule} {version}");
        }
        for rule in ["", "1.0", "~1", ">=x", ">=1.x", ">=1,,<2", ">=1.0 or 2"] {
            assert!(admits(rule, "1").is_err(), "{rule:?}");
        }
    }
}
