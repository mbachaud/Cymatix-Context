//! Three made-up graphs that describe their parts and makers in quite different
//! ways, share no number for a firm, and mark every triple by itself. What is
//! true of them is kept apart, so that answers can be graded.
//!
//! - `bom`: a tree of assemblies, for the program Kestrel.
//! - `awards`: a list of contracts with subcontracts, for Heron.
//! - `depot`: repairs and orders, for Osprey. Name and town of a shop are one text.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write;

use crate::graphs::{Graphs, Problem};
use crate::policy::Policy;
use crate::shape::{Pattern, Shape};

pub const POLICY: &str = include_str!("sample_policy.json");
pub const MARKINGS: [&str; 5] = ["open", "engineering", "contracts", "us-only", "special"];
/// Of 100 triples. The first is for everybody.
const SHARES: [u64; 5] = [60, 14, 12, 9, 5];

const FIRST: [&str; 40] = [
    "Apex",
    "Northfield",
    "Summit",
    "Harbor",
    "Ridgeline",
    "Keystone",
    "Pioneer",
    "Sterling",
    "Cascade",
    "Beacon",
    "Granite",
    "Ironwood",
    "Lakeside",
    "Meridian",
    "Patriot",
    "Redstone",
    "Silverton",
    "Titan",
    "Union",
    "Vanguard",
    "Westbrook",
    "Allegheny",
    "Bluewater",
    "Crescent",
    "Delmar",
    "Eastgate",
    "Foxglove",
    "Grandview",
    "Hawthorne",
    "Juniper",
    "Kingsley",
    "Laurel",
    "Monarch",
    "Oakmont",
    "Piedmont",
    "Quarry",
    "Rockford",
    "Shoreline",
    "Thornton",
    "Wolverine",
];
const SECOND: [&str; 12] = [
    "Precision",
    "Aerospace",
    "Industrial",
    "Metal",
    "Hydraulic",
    "Electronics",
    "Composite",
    "Bearing",
    "Thermal",
    "Engineering",
    "Controls",
    "Fastener",
];
const KIND: [&str; 8] = [
    "Castings",
    "Machining",
    "Systems",
    "Products",
    "Technologies",
    "Manufacturing",
    "Components",
    "Industries",
];
const FORM: [&str; 6] = ["Inc.", "LLC", "Corp.", "Company", "Ltd.", ""];
const TOWNS: [(&str, &str); 24] = [
    ("Dayton", "OH"),
    ("Dayton", "TN"),
    ("Springfield", "OH"),
    ("Springfield", "MO"),
    ("Wichita", "KS"),
    ("Tulsa", "OK"),
    ("Ogden", "UT"),
    ("Macon", "GA"),
    ("Rockford", "IL"),
    ("Hartford", "CT"),
    ("Salem", "OR"),
    ("Salem", "VA"),
    ("Mesa", "AZ"),
    ("Erie", "PA"),
    ("Mobile", "AL"),
    ("Everett", "WA"),
    ("Lima", "OH"),
    ("Muncie", "IN"),
    ("Elgin", "IL"),
    ("Reading", "PA"),
    ("Fresno", "CA"),
    ("Waco", "TX"),
    ("Duluth", "MN"),
    ("Bristol", "CT"),
];
const STREETS: [&str; 10] = [
    "Mill Street",
    "Foundry Road",
    "Airport Road",
    "Industrial Avenue",
    "Commerce Drive",
    "Second Street",
    "Railroad Avenue",
    "Union Street",
    "Technology Parkway",
    "River Road",
];
const PARTS: [&str; 12] = [
    "valve, solenoid",
    "bearing, roller",
    "actuator, linear",
    "seal, shaft",
    "pump, fuel",
    "bracket, mounting",
    "blade, turbine",
    "duct, bleed air",
    "connector, electrical",
    "gear, spur",
    "sensor, pressure",
    "housing, gearbox",
];

/// The same row of numbers for the same seed, on every computer.
pub struct Dice(u64);

impl Dice {
    pub fn new(seed: u64) -> Self {
        Self(seed)
    }

    pub fn roll(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    pub fn below(&mut self, end: u64) -> u64 {
        self.roll() % end.max(1)
    }

    pub fn of_100(&mut self, chance: u64) -> bool {
        self.below(100) < chance
    }

    pub fn pick<'a, T>(&mut self, all: &'a [T]) -> &'a T {
        &all[self.below(all.len() as u64) as usize]
    }
}

struct Real {
    first: usize,
    second: usize,
    kind: usize,
    form: usize,
    town: usize,
    street: String,
}

pub struct Sample {
    /// Name and N-Quads.
    pub graphs: Vec<(&'static str, String)>,
    /// Which firm each record (graph, IRI) really is.
    pub firm: BTreeMap<(String, String), usize>,
    /// Firms that programs depend on alone, and which programs.
    pub alone: BTreeMap<usize, BTreeSet<&'static str>>,
}

struct Writer {
    text: String,
    dice: Dice,
}

impl Writer {
    fn node(&mut self, s: &str, p: &str, o: &str) {
        self.line(s, p, &format!("<{o}>"));
    }

    fn words(&mut self, s: &str, p: &str, o: &str) {
        self.line(s, p, &format!("{o:?}"));
    }

    fn number(&mut self, s: &str, p: &str, o: u64) {
        let kind = "http://www.w3.org/2001/XMLSchema#integer";
        self.line(s, p, &format!("\"{o}\"^^<{kind}>"));
    }

    fn line(&mut self, s: &str, p: &str, o: &str) {
        let mut at = self.dice.below(100);
        let mut marking = 0;
        while at >= SHARES[marking] {
            at -= SHARES[marking];
            marking += 1;
        }
        let marking = MARKINGS[marking];
        let _ = writeln!(self.text, "<{s}> <{p}> {o} <urn:marking:{marking}> .");
    }
}

/// `items` parts in each graph, of which about a third are critical, or `rare`
/// of 100 if that is less.
pub fn make(seed: u64, firms: usize, items: usize, rare: u64) -> Sample {
    let mut dice = Dice::new(seed);
    let mut real: Vec<Real> = Vec::new();
    for at in 0..firms {
        let mut one = Real {
            first: dice.below(FIRST.len() as u64) as usize,
            second: dice.below(SECOND.len() as u64) as usize,
            kind: dice.below(KIND.len() as u64) as usize,
            form: dice.below(FORM.len() as u64) as usize,
            town: dice.below(TOWNS.len() as u64) as usize,
            street: format!("{} {}", 1 + dice.below(990), dice.pick(&STREETS)),
        };
        if at > 0 && dice.of_100(20) {
            let other = &real[dice.below(at as u64) as usize];
            one.first = other.first;
            if dice.of_100(50) {
                // A sister firm in the same town, with another trade.
                one.town = other.town;
            } else {
                // A firm of the same name somewhere else.
                (one.second, one.kind) = (other.second, other.kind);
            }
        }
        real.push(one);
    }
    // Two firms with one name in one town cannot be told apart by anybody.
    let mut taken = BTreeSet::new();
    for one in &mut real {
        while !taken.insert((one.first, one.second, one.kind, one.town)) {
            one.town = dice.below(TOWNS.len() as u64) as usize;
            one.kind = dice.below(KIND.len() as u64) as usize;
            one.second = dice.below(SECOND.len() as u64) as usize;
        }
    }

    let mut sample = Sample {
        graphs: Vec::new(),
        firm: BTreeMap::new(),
        alone: BTreeMap::new(),
    };
    for (graph, program) in [("bom", "Kestrel"), ("awards", "Heron"), ("depot", "Osprey")] {
        let mut w = Writer {
            text: String::new(),
            dice: Dice::new(dice.roll()),
        };
        let mut records: BTreeMap<usize, Vec<String>> = BTreeMap::new();
        for item in 0..items {
            let what = format!(
                "{}, {}-{}",
                dice.pick(&PARTS),
                100 + dice.below(900),
                dice.below(100)
            );
            let critical = dice.of_100(rare.min(33));
            let makers = |dice: &mut Dice| -> Vec<usize> {
                // Some firms are asked far more often than others.
                let mut one = || {
                    (dice.below(firms as u64) * dice.below(firms as u64) / firms as u64) as usize
                };
                let first = one();
                let second = one();
                let has_second = second != first && dice.of_100(30);
                [first]
                    .into_iter()
                    .chain(has_second.then_some(second))
                    .collect()
            };
            let (makers, below) = (makers(&mut dice), makers(&mut dice));
            let mut record = |w: &mut Writer, who: usize| -> String {
                let known = records.entry(who).or_default();
                if known.is_empty() || dice.of_100(2) {
                    let iri = format!("urn:{graph}:firm:{who}-{}", known.len());
                    // The number would give the firm away; it says nothing here.
                    let iri = format!("urn:{graph}:firm:{:x}", hash(&iri));
                    write_firm(w, graph, &iri, &real[who], &mut dice);
                    sample.firm.insert((graph.into(), iri.clone()), who);
                    known.push(iri);
                }
                known[dice.below(known.len() as u64) as usize].clone()
            };
            let makers_at: Vec<String> = makers.iter().map(|who| record(&mut w, *who)).collect();
            let below_at: Vec<String> = below.iter().map(|who| record(&mut w, *who)).collect();
            write_item(
                &mut w, graph, program, item, &what, critical, &makers_at, &below_at,
            );
            for level in [&makers, &below] {
                if let ([one], true) = (level.as_slice(), critical) {
                    sample.alone.entry(*one).or_default().insert(program);
                }
            }
        }
        sample.graphs.push((graph, w.text));
    }
    sample
}

fn hash(text: &str) -> u64 {
    let start = 0xcbf2_9ce4_8422_2325_u64;
    text.bytes().fold(start, |h, b| {
        (h ^ u64::from(b)).wrapping_mul(0x0100_0000_01b3)
    })
}

/// A record of a firm as somebody typed it: other forms, short words, slips,
/// gaps, now and then an old address.
fn write_firm(w: &mut Writer, graph: &str, iri: &str, real: &Real, dice: &mut Dice) {
    let mut words = vec![FIRST[real.first], SECOND[real.second], KIND[real.kind]];
    let form = if dice.of_100(70) {
        real.form
    } else {
        dice.below(FORM.len() as u64) as usize
    };
    let mut name = if dice.of_100(3) {
        words
            .iter()
            .filter_map(|word| word.chars().next())
            .collect()
    } else {
        if dice.of_100(4) {
            words.pop();
        }
        let mut all: Vec<String> = words.iter().map(|word| word.to_string()).collect();
        for word in &mut all {
            // Some of these the matching knows, others it does not.
            let short = match word.as_str() {
                "Precision" => "Prec.",
                "Aerospace" => "Aero",
                "Manufacturing" => "Mfg.",
                "Industries" => "Ind.",
                "Systems" => "Sys.",
                "Technologies" => "Tech",
                "Castings" => "Cstg",
                "Hydraulic" => "Hydr.",
                "Components" => "Cmpnts",
                _ => continue,
            };
            if dice.of_100(20) {
                *word = short.into();
            }
        }
        if dice.of_100(5) {
            let word = dice.below(all.len() as u64) as usize;
            let at = 1 + dice.below(all[word].len() as u64 - 1) as usize;
            all[word].remove(at);
        }
        all.join(" ")
    };
    if !FORM[form].is_empty() {
        name = format!("{name} {}", FORM[form]);
    }
    if dice.of_100(30) {
        name = name.to_uppercase();
    }
    let town = if dice.of_100(2) {
        dice.pick(&TOWNS)
    } else {
        &TOWNS[real.town]
    };
    let has_town = dice.of_100(95);
    let street = if dice.of_100(50) {
        let short = [
            ("Street", "St."),
            ("Road", "Rd"),
            ("Avenue", "Ave."),
            ("Drive", "Dr"),
        ];
        short
            .iter()
            .fold(real.street.clone(), |s, (a, b)| s.replace(a, b))
    } else {
        real.street.clone()
    };
    let has_street = dice.of_100(75);
    let wait = 10 + dice.below(500);
    match graph {
        "bom" => {
            w.words(iri, "urn:bom:title", &name);
            if has_town {
                w.words(iri, "urn:bom:site", &format!("{}, {}", town.0, town.1));
            }
            if has_street {
                w.words(iri, "urn:bom:line1", &street);
            }
        }
        "awards" => {
            let place = format!("{iri}:address");
            w.words(iri, "urn:awards:legalName", &name);
            w.node(iri, "urn:awards:registeredAt", &place);
            if has_town {
                w.words(&place, "urn:awards:city", town.0);
                w.words(&place, "urn:awards:state", town.1);
            }
            if has_street {
                w.words(&place, "urn:awards:street", &street);
            }
        }
        _ => {
            let label = if has_town {
                format!("{name} ({}, {})", town.0, town.1)
            } else {
                name
            };
            w.words(iri, "http://www.w3.org/2000/01/rdf-schema#label", &label);
            w.number(iri, "urn:depot:daysWaiting", wait);
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn write_item(
    w: &mut Writer,
    graph: &str,
    program: &str,
    item: usize,
    what: &str,
    critical: bool,
    makers: &[String],
    below: &[String],
) {
    let id = |kind: &str| format!("urn:{graph}:{kind}:{item}");
    match graph {
        "bom" => {
            let (part, use_, stock) = (id("part"), id("use"), id("stock"));
            w.words(&part, "urn:bom:nomenclature", &what.to_uppercase());
            w.words(&part, "urn:bom:forProgram", program);
            w.words(
                &part,
                "urn:bom:class",
                if critical {
                    "flight critical"
                } else {
                    "standard"
                },
            );
            w.node(
                &use_,
                "urn:bom:assembly",
                &format!("urn:bom:part:{}", item / 6),
            );
            w.node(&use_, "urn:bom:component", &part);
            w.number(&use_, "urn:bom:quantity", 1 + item as u64 % 7);
            for maker in makers {
                w.node(&part, "urn:bom:source", maker);
            }
            w.node(&part, "urn:bom:madeFrom", &stock);
            for maker in below {
                w.node(&stock, "urn:bom:source", maker);
            }
        }
        "awards" => {
            let award = id("award");
            w.words(&award, "urn:awards:lineItem", what);
            w.words(&award, "urn:awards:programName", program);
            w.words(&award, "urn:awards:csi", if critical { "Y" } else { "N" });
            w.number(&award, "urn:awards:value", 1000 + item as u64 * 37 % 90000);
            for (at, maker) in makers.iter().enumerate() {
                let held = ["urn:awards:awardee", "urn:awards:secondAwardee"][at];
                w.node(&award, held, maker);
            }
            for (at, maker) in below.iter().enumerate() {
                let sub = format!("{award}:sub{at}");
                w.node(&sub, "urn:awards:under", &award);
                w.node(&sub, "urn:awards:recipient", maker);
            }
        }
        _ => {
            let (kind, repair) = (id("material"), id("repair"));
            w.words(&kind, "urn:depot:describedAs", what);
            w.words(&kind, "urn:depot:keepsFlying", program);
            w.words(
                &kind,
                "urn:depot:urgency",
                if critical { "grounding" } else { "routine" },
            );
            w.node(&repair, "urn:depot:used", &kind);
            w.number(&repair, "urn:depot:hours", 1 + item as u64 % 40);
            for (level, all) in [("shop", makers), ("mill", below)] {
                for (at, maker) in all.iter().enumerate() {
                    let order = format!("{kind}:{level}{at}");
                    w.node(&order, "urn:depot:orders", &kind);
                    w.words(&order, "urn:depot:step", level);
                    w.node(&order, "urn:depot:from", maker);
                }
            }
        }
    }
}

fn patterns(all: &[[&str; 3]]) -> Vec<Pattern> {
    all.iter().map(|one| one.map(String::from)).collect()
}

/// How each of the three says who makes what.
pub fn shape(graph: &str) -> Shape {
    let label = "http://www.w3.org/2000/01/rdf-schema#label";
    match graph {
        "bom" => Shape {
            firms: (
                "SELECT ?firm ?name ?street ?place { ?firm <urn:bom:title> ?name \
                 OPTIONAL { ?firm <urn:bom:line1> ?street } \
                 OPTIONAL { ?firm <urn:bom:site> ?place } }"
                    .into(),
                patterns(&[
                    ["?firm", "urn:bom:title", "?name"],
                    ["?firm", "urn:bom:line1", "?street"],
                    ["?firm", "urn:bom:site", "?place"],
                ]),
            ),
            supplies: vec![
                (
                    "SELECT ?item ?words ?program ?class ?firm (1 AS ?depth) { \
                     VALUES ?class { \"flight critical\" } ?item <urn:bom:class> ?class ; \
                     <urn:bom:nomenclature> ?words ; <urn:bom:forProgram> ?program ; \
                     <urn:bom:source> ?firm }"
                        .into(),
                    patterns(&[
                        ["?item", "urn:bom:class", "?class"],
                        ["?item", "urn:bom:nomenclature", "?words"],
                        ["?item", "urn:bom:forProgram", "?program"],
                        ["?item", "urn:bom:source", "?firm"],
                    ]),
                ),
                (
                    "SELECT ?item ?words ?program ?class ?stock ?firm (2 AS ?depth) { \
                     VALUES ?class { \"flight critical\" } ?item <urn:bom:class> ?class ; \
                     <urn:bom:nomenclature> ?words ; <urn:bom:forProgram> ?program ; \
                     <urn:bom:madeFrom> ?stock . ?stock <urn:bom:source> ?firm }"
                        .into(),
                    patterns(&[
                        ["?item", "urn:bom:class", "?class"],
                        ["?item", "urn:bom:nomenclature", "?words"],
                        ["?item", "urn:bom:forProgram", "?program"],
                        ["?item", "urn:bom:madeFrom", "?stock"],
                        ["?stock", "urn:bom:source", "?firm"],
                    ]),
                ),
            ],
            waits: None,
        },
        "awards" => Shape {
            firms: (
                "SELECT ?firm ?name ?at ?street ?city ?state ?place { \
                 ?firm <urn:awards:legalName> ?name \
                 OPTIONAL { ?firm <urn:awards:registeredAt> ?at . ?at <urn:awards:street> ?street } \
                 OPTIONAL { ?firm <urn:awards:registeredAt> ?at . ?at <urn:awards:city> ?city ; \
                 <urn:awards:state> ?state } \
                 BIND(CONCAT(?city, \", \", ?state) AS ?place) }"
                    .into(),
                patterns(&[
                    ["?firm", "urn:awards:legalName", "?name"],
                    ["?firm", "urn:awards:registeredAt", "?at"],
                    ["?at", "urn:awards:street", "?street"],
                    ["?at", "urn:awards:city", "?city"],
                    ["?at", "urn:awards:state", "?state"],
                ]),
            ),
            supplies: vec![
                (
                    "SELECT ?item ?words ?program ?csi ?held ?firm (1 AS ?depth) { \
                     VALUES ?csi { \"Y\" } \
                     VALUES ?held { <urn:awards:awardee> <urn:awards:secondAwardee> } \
                     ?item <urn:awards:csi> ?csi ; <urn:awards:lineItem> ?words ; \
                     <urn:awards:programName> ?program ; ?held ?firm }"
                        .into(),
                    patterns(&[
                        ["?item", "urn:awards:csi", "?csi"],
                        ["?item", "urn:awards:lineItem", "?words"],
                        ["?item", "urn:awards:programName", "?program"],
                        ["?item", "?held", "?firm"],
                    ]),
                ),
                (
                    "SELECT ?item ?words ?program ?csi ?sub ?firm (2 AS ?depth) { \
                     VALUES ?csi { \"Y\" } ?item <urn:awards:csi> ?csi ; \
                     <urn:awards:lineItem> ?words ; <urn:awards:programName> ?program . \
                     ?sub <urn:awards:under> ?item ; <urn:awards:recipient> ?firm }"
                        .into(),
                    patterns(&[
                        ["?item", "urn:awards:csi", "?csi"],
                        ["?item", "urn:awards:lineItem", "?words"],
                        ["?item", "urn:awards:programName", "?program"],
                        ["?sub", "urn:awards:under", "?item"],
                        ["?sub", "urn:awards:recipient", "?firm"],
                    ]),
                ),
            ],
            waits: None,
        },
        _ => {
            let step = |level: &str, depth: u8| {
                (
                    format!(
                        "SELECT ?item ?words ?program ?urgency ?order ?step ?firm ({depth} AS ?depth) \
                         {{ VALUES ?urgency {{ \"grounding\" }} VALUES ?step {{ \"{level}\" }} \
                         ?item <urn:depot:urgency> ?urgency ; <urn:depot:describedAs> ?words ; \
                         <urn:depot:keepsFlying> ?program . ?order <urn:depot:orders> ?item ; \
                         <urn:depot:step> ?step ; <urn:depot:from> ?firm }}"
                    ),
                    patterns(&[
                        ["?item", "urn:depot:urgency", "?urgency"],
                        ["?item", "urn:depot:describedAs", "?words"],
                        ["?item", "urn:depot:keepsFlying", "?program"],
                        ["?order", "urn:depot:orders", "?item"],
                        ["?order", "urn:depot:step", "?step"],
                        ["?order", "urn:depot:from", "?firm"],
                    ]),
                )
            };
            Shape {
                firms: (
                    format!(
                        "SELECT ?firm ?label ?name ?place {{ ?firm <{label}> ?label \
                         BIND(IF(CONTAINS(?label, \" (\"), STRBEFORE(?label, \" (\"), ?label) AS ?name) \
                         BIND(STRBEFORE(STRAFTER(?label, \" (\"), \")\") AS ?place) }}"
                    ),
                    patterns(&[["?firm", label, "?label"]]),
                ),
                supplies: vec![step("shop", 1), step("mill", 2)],
                waits: Some((
                    "SELECT ?firm ?days { ?firm <urn:depot:daysWaiting> ?days }".into(),
                    patterns(&[["?firm", "urn:depot:daysWaiting", "?days"]]),
                )),
            }
        }
    }
}

impl Sample {
    /// The three graphs with these lines in place of their own.
    pub fn open(&self, lines: impl Fn(&str, &str) -> String) -> Result<Graphs, Problem> {
        let mut graphs = Graphs::new(Policy::read(POLICY).map_err(Problem)?);
        for (name, text) in &self.graphs {
            graphs.read(name, shape(name), lines(name, text).as_bytes())?;
        }
        Ok(graphs)
    }
}
