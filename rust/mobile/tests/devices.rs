//! A watch, a phone and a computer, with made-up readings.

use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use cymatix_core::clock::Clock;
use cymatix_mobile::home::{push, serve, Pairing};
use cymatix_mobile::{Node, Reading};
use serde_json::{json, Value};

/// Friday 1 January 2027, 3:00 PM in California.
const START: f64 = 1_798_844_400.0;
const PACIFIC: i64 = -8 * 3600;

struct Hand(AtomicU64);

impl Hand {
    fn at(now: f64) -> Arc<Self> {
        Arc::new(Self(AtomicU64::new(now.to_bits())))
    }
    fn set(&self, now: f64) {
        self.0.store(now.to_bits(), Ordering::SeqCst);
    }
}

impl Clock for Hand {
    fn now(&self) -> f64 {
        f64::from_bits(self.0.load(Ordering::SeqCst))
    }
}

struct Folder(PathBuf);

impl Folder {
    fn new(name: &str) -> Self {
        let path = std::env::temp_dir().join(format!("cymatix-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        Self(path)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn reading(kind: &str, minute: f64, value: f64) -> Reading {
    Reading {
        kind: kind.into(),
        at: START + minute * 60.0,
        value,
    }
}

/// A heart that beats faster at 3:40 PM, and some steps.
fn an_hour() -> Vec<Reading> {
    let heart = (0..60).map(|m| {
        let value = if m == 40 {
            131.0
        } else {
            64.0 + f64::from(m % 5)
        };
        reading("heart_rate", f64::from(m), value)
    });
    let steps = (0..60)
        .step_by(10)
        .map(|m| reading("steps", f64::from(m) + 0.5, 100.0));
    heart.chain(steps).collect()
}

fn found(node: &Node, question: &str) -> String {
    node.ask(question, PACIFIC).unwrap().to_string()
}

fn texts(batch: &Value) -> usize {
    batch["texts"].as_array().unwrap().len()
}

fn hand_over(from: &Node, to: &Node, peer: &str) -> i64 {
    let mut stored = 0;
    loop {
        let batch = from.outbox(peer).unwrap();
        if texts(&batch) == 0 {
            return stored;
        }
        let done = to.receive(&batch).unwrap();
        stored += done["stored"].as_i64().unwrap();
        from.confirm(peer, done["upto"].as_i64().unwrap()).unwrap();
    }
}

#[test]
fn an_hour_is_written_when_it_is_over_and_found() {
    let folder = Folder::new("hour");
    let clock = Hand::at(START + 1800.0);
    let node = Node::open(&folder.0, "watch", clock.clone()).unwrap();
    let hour = an_hour();
    assert_eq!(node.record(&hour[..20], PACIFIC).unwrap(), 20);
    assert_eq!(node.summarize(false).unwrap(), 0, "the hour is not over");
    clock.set(START + 3700.0);
    // What was there before counts once.
    assert_eq!(node.record(&hour, PACIFIC).unwrap(), hour.len() - 20);
    assert_eq!(node.summarize(false).unwrap(), 1);
    assert_eq!(node.summarize(false).unwrap(), 0);
    let answer = found(&node, "what was my highest heart rate on Friday afternoon?");
    assert!(answer.contains("highest 131 at 3:40 PM"), "{answer}");
    assert!(answer.contains("600 steps in total"), "{answer}");
}

#[test]
fn a_summary_written_again_replaces_the_first() {
    let folder = Folder::new("again");
    let clock = Hand::at(START + 1800.0);
    let node = Node::open(&folder.0, "watch", clock.clone()).unwrap();
    node.record(&[reading("steps", 5.0, 111.0)], PACIFIC)
        .unwrap();
    assert_eq!(node.summarize(true).unwrap(), 2, "the hour and the day");
    clock.set(START + 2400.0);
    node.record(&[reading("steps", 35.0, 222.0)], PACIFIC)
        .unwrap();
    assert_eq!(node.summarize(true).unwrap(), 2);
    let answer = found(&node, "how many steps today, Friday 1 January?");
    assert!(answer.contains("333 steps"), "{answer}");
    assert!(!answer.contains("111 steps"), "{answer}");
}

#[test]
fn yesterday_is_searched_as_a_date() {
    let folder = Folder::new("yesterday");
    let clock = Hand::at(START + 9.0 * 86_400.0);
    let node = Node::open(&folder.0, "watch", clock).unwrap();
    for day in 0..9 {
        let steps = reading("steps", f64::from(day) * 1440.0, 1000.0 + f64::from(day));
        node.record(&[steps], PACIFIC).unwrap();
    }
    node.summarize(true).unwrap();
    let answer = found(&node, "how many steps did I take yesterday?");
    assert!(answer.contains("1008 steps"), "{answer}");
}

#[test]
fn a_summary_of_every_kind_is_shown_whole() {
    let folder = Folder::new("whole");
    let node = Node::open(&folder.0, "phone", Hand::at(START + 3700.0)).unwrap();
    let kinds = [
        "heart_rate",
        "steps",
        "floors",
        "calories",
        "pressure",
        "light",
        "battery",
    ];
    for kind in kinds {
        node.record(
            &[reading(kind, 1.0, 50.0), reading(kind, 2.0, 77.0)],
            PACIFIC,
        )
        .unwrap();
    }
    node.summarize(true).unwrap();
    let answer = found(&node, "air pressure today");
    for words in [
        "Heart rate: average 64",
        "Battery: average 64",
        "from 2 readings.",
    ] {
        assert!(answer.contains(words), "{answer}");
    }
    assert!(!answer.contains("..."), "{answer}");
}

#[test]
fn nonsense_and_old_readings_are_left_out() {
    let folder = Folder::new("nonsense");
    let node = Node::open(&folder.0, "watch", Hand::at(START)).unwrap();
    let bad = [
        reading("heart_rate", 0.0, f64::NAN),
        reading("mood", 0.0, 3.0),
        reading("steps", -60.0 * 24.0 * 15.0, 5.0),
        reading("steps", 60.0, 5.0),
    ];
    assert_eq!(node.record(&bad, PACIFIC).unwrap(), 0);
    assert!(node.record(&[], 99 * 3600).is_err());
    assert!(Node::open(&folder.0, "../watch", Hand::at(START)).is_err());
}

#[test]
fn texts_go_from_the_watch_over_the_phone_to_the_computer() {
    let folders = [Folder::new("w"), Folder::new("p"), Folder::new("c")];
    let clock = Hand::at(START + 3700.0);
    let watch = Node::open(&folders[0].0, "watch", clock.clone()).unwrap();
    let phone = Node::open(&folders[1].0, "phone", clock.clone()).unwrap();
    let home = Arc::new(Node::open(&folders[2].0, "home", clock.clone()).unwrap());
    watch.record(&an_hour(), PACIFIC).unwrap();
    watch.summarize(true).unwrap();
    phone
        .record(&[reading("pressure", 10.0, 1013.2)], PACIFIC)
        .unwrap();
    phone.summarize(true).unwrap();

    // A batch whose confirmation got lost is sent again and changes nothing.
    let batch = watch.outbox("phone").unwrap();
    assert_eq!(phone.receive(&batch).unwrap()["stored"], 2);
    assert_eq!(hand_over(&watch, &phone, "phone"), 0);
    assert_eq!(texts(&watch.outbox("phone").unwrap()), 0);

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let pairing = Pairing::new(listener.local_addr().unwrap().to_string()).unwrap();
    let pairing = Pairing::read(&pairing.link()).unwrap();
    {
        let (home, pairing) = (home.clone(), pairing.clone());
        std::thread::spawn(move || serve(home, pairing, &listener, |_| ()));
    }
    let stranger = Pairing::new(pairing.address.clone()).unwrap();
    assert!(push(&phone, "home", &stranger).is_err());
    assert_eq!(home.status().unwrap()["texts"], 0);

    assert_eq!(push(&phone, "home", &pairing).unwrap(), 4);
    assert_eq!(push(&phone, "home", &pairing).unwrap(), 0);
    let answer = found(&home, "heart rate on Friday afternoon");
    assert!(answer.contains("highest 131 at 3:40 PM"), "{answer}");
    assert!(found(&home, "air pressure").contains("1013.2 hPa"));

    // The day goes on: only what changed is sent, and the old text is gone.
    clock.set(START + 2.0 * 3600.0);
    watch
        .record(&[reading("steps", 70.0, 11.0)], PACIFIC)
        .unwrap();
    watch.summarize(true).unwrap();
    assert_eq!(hand_over(&watch, &phone, "phone"), 2);
    assert_eq!(push(&phone, "home", &pairing).unwrap(), 2);
    let answer = found(&home, "how many steps in the whole day, Friday 1 January?");
    assert!(answer.contains("611 steps"), "{answer}");
    assert_eq!(home.status().unwrap()["texts"], 5);
}

#[test]
fn an_older_version_does_not_come_back() {
    let folder = Folder::new("older");
    let node = Node::open(&folder.0, "phone", Hand::at(START)).unwrap();
    let batch = |text: &str, version: i64| json!({"texts": [{"source": "watch/day/1", "text": text, "version": version}], "upto": 1});
    assert_eq!(
        node.receive(&batch("the newer text", 2)).unwrap()["stored"],
        1
    );
    assert_eq!(
        node.receive(&batch("the older text", 1)).unwrap()["stored"],
        0
    );
    let own = json!({"texts": [{"source": "phone/day/1", "text": "x", "version": 1}], "upto": 1});
    assert!(node.receive(&own).is_err());
}

#[test]
fn many_texts_go_in_several_batches() {
    let folders = [Folder::new("many-w"), Folder::new("many-p")];
    let clock = Hand::at(START + 13.0 * 86_400.0);
    let watch = Node::open(&folders[0].0, "watch", clock.clone()).unwrap();
    let phone = Node::open(&folders[1].0, "phone", clock).unwrap();
    let hours: Vec<_> = (0..300)
        .map(|h| reading("steps", f64::from(h) * 60.0, 7.0))
        .collect();
    watch.record(&hours, PACIFIC).unwrap();
    let written = watch.summarize(true).unwrap();
    assert!(written > 300);
    let first = watch.outbox("phone").unwrap();
    assert!(
        first.to_string().len() < 100 * 1024,
        "has to fit in a message to the phone"
    );
    assert_eq!(hand_over(&watch, &phone, "phone"), written as i64);
    assert_eq!(phone.status().unwrap()["texts"], written);
    // A phone that is new gets everything again.
    watch.forget("phone").unwrap();
    assert!(texts(&watch.outbox("phone").unwrap()) > 0);
}
