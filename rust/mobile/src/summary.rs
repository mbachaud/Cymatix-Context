//! The text about the readings of one hour or one day.

use cymatix_core::clock::utc;

/// How the readings of one kind are put into words.
pub struct Kind {
    pub name: &'static str,
    title: &'static str,
    unit: &'static str,
    /// Counts since the last reading, to be added up.
    adds_up: bool,
    decimals: usize,
}

const fn level(
    name: &'static str,
    title: &'static str,
    unit: &'static str,
    decimals: usize,
) -> Kind {
    Kind {
        name,
        title,
        unit,
        adds_up: false,
        decimals,
    }
}

const fn count(name: &'static str, title: &'static str, unit: &'static str) -> Kind {
    Kind {
        name,
        title,
        unit,
        adds_up: true,
        decimals: 0,
    }
}

const KINDS: &[Kind] = &[
    level("heart_rate", "Heart rate", "beats per minute", 0),
    count("steps", "Steps", "steps"),
    count("floors", "Floors climbed", "floors"),
    count("calories", "Energy used", "kcal"),
    level("pressure", "Air pressure", "hPa", 1),
    level("light", "Brightness", "lux", 0),
    level("battery", "Battery", "percent", 0),
];

pub fn kind(name: &str) -> Option<&'static Kind> {
    KINDS.iter().find(|kind| kind.name == name)
}

const DAYS: [&str; 7] = [
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
];
const MONTHS: [&str; 12] = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
];

/// `Friday 1 January 2027 (2027-01-01)`; `local` is seconds since 1970 by the
/// clock on the wall.
pub fn day(local: i64) -> String {
    let text = utc(local as f64);
    let (date, _) = text.split_once(' ').unwrap_or((&text, ""));
    let mut parts = date.split('-');
    let year = parts.next().unwrap_or_default();
    let mut number = || {
        parts
            .next()
            .and_then(|p| p.parse::<usize>().ok())
            .unwrap_or(1)
    };
    let (month, day) = (number(), number());
    let weekday = DAYS[local.div_euclid(86_400).rem_euclid(7) as usize];
    format!(
        "{weekday} {day} {} {year} ({date})",
        MONTHS[(month - 1) % 12]
    )
}

/// `3:40 PM`
fn time(local: i64) -> String {
    let (hour, minute) = (local.rem_euclid(86_400) / 3600, local.rem_euclid(3600) / 60);
    let half = if hour < 12 { "AM" } else { "PM" };
    format!("{}:{minute:02} {half}", (hour + 11) % 12 + 1)
}

pub enum Span {
    Hour,
    Day,
}

/// `readings` are (kind, seconds since 1970, value) in the order of time.
/// `start` and `offset` are in seconds; `offset` is what local time is ahead.
pub fn text(
    device: &str,
    span: &Span,
    start: i64,
    offset: i64,
    readings: &[(String, f64, f64)],
) -> Option<String> {
    let local = start + offset;
    let when = match span {
        Span::Hour => format!("{}, {} to {}", day(local), time(local), time(local + 3600)),
        Span::Day => format!("the whole day, {}", day(local)),
    };
    let mut lines = Vec::new();
    for kind in KINDS {
        let of_kind = || readings.iter().filter(|(name, ..)| name == kind.name);
        let Some((_, first_at, first)) = of_kind().next() else {
            continue;
        };
        let (mut sum, mut many) = (0.0, 0u32);
        let (mut low, mut high) = ((*first_at, *first), (*first_at, *first));
        for (_, at, value) in of_kind() {
            sum += value;
            many += 1;
            if *value < low.1 {
                low = (*at, *value);
            }
            if *value > high.1 {
                high = (*at, *value);
            }
        }
        let Kind {
            title,
            unit,
            decimals,
            ..
        } = *kind;
        let clock = |at: f64| time(at as i64 + offset);
        lines.push(if kind.adds_up {
            format!("{title}: {sum:.0} {unit} in total.")
        } else if many == 1 {
            format!("{title}: {sum:.decimals$} {unit} at {}.", clock(low.0))
        } else {
            format!(
                "{title}: average {:.decimals$} {unit}, lowest {:.decimals$} at {}, \
                 highest {:.decimals$} at {}, from {many} readings.",
                sum / f64::from(many),
                low.1,
                clock(low.0),
                high.1,
                clock(high.0),
            )
        });
    }
    (!lines.is_empty()).then(|| {
        format!(
            "Sensor summary from the {device} for {when}.\n\n{}\n",
            lines.join("\n")
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn days_and_times_read_as_on_the_wall() {
        // 2027-01-01 23:21:56 UTC, eight hours ahead of California.
        let local = 1_798_845_716 - 8 * 3600;
        assert_eq!(day(local), "Friday 1 January 2027 (2027-01-01)");
        assert_eq!(time(local), "3:21 PM");
        assert_eq!(time(0), "12:00 AM");
        assert_eq!(time(12 * 3600), "12:00 PM");
    }

    #[test]
    fn levels_are_averaged_and_counts_added() {
        let start = 1_798_844_400; // 23:00 UTC
        let at = |minute: i64| (start + minute * 60) as f64;
        let readings = [
            ("heart_rate".to_string(), at(5), 60.0),
            ("steps".to_string(), at(6), 40.0),
            ("heart_rate".to_string(), at(40), 110.0),
            ("steps".to_string(), at(41), 2.0),
        ];
        let text = text("watch", &Span::Hour, start, -8 * 3600, &readings).unwrap();
        assert!(
            text.contains("Friday 1 January 2027 (2027-01-01), 3:00 PM to 4:00 PM"),
            "{text}"
        );
        assert!(
            text.contains(
                "average 85 beats per minute, lowest 60 at 3:05 PM, highest 110 at 3:40 PM"
            ),
            "{text}"
        );
        assert!(text.contains("Steps: 42 steps in total."), "{text}");
    }

    #[test]
    fn nothing_known_makes_no_text() {
        let readings = [("unheard_of".to_string(), 0.0, 1.0)];
        assert!(text("watch", &Span::Hour, 0, 0, &readings).is_none());
    }
}
