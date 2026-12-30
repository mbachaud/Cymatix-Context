//! What a caller gets depends on nothing that is hidden from them.
//!
//! For many callers and questions the answer has to be the one of a store that
//! never held a hidden triple, and has to stay the same when the hidden triples
//! are taken out or exchanged for others.

use std::collections::BTreeSet;

use cymatix_graph_service::sample::{make, shape, Dice, Sample, POLICY};
use cymatix_graph_service::{Attributes, Graphs, Policy, View};
use oxigraph::io::RdfFormat;
use oxigraph::sparql::{QueryResults, SparqlEvaluator};
use oxigraph::store::Store;

fn attributes(json: &str) -> Attributes {
    serde_json::from_str(json).unwrap()
}

fn anybody(dice: &mut Dice) -> Attributes {
    let mut all = Vec::new();
    let groups = ["engineering", "contracts", "supply", "command", "nobody"];
    if dice.of_100(85) {
        all.push(format!(r#""group": "{}""#, dice.pick(&groups)));
    }
    if dice.of_100(70) {
        all.push(format!(
            r#""citizenship": "{}""#,
            dice.pick(&["US", "US", "UK"])
        ));
    }
    if dice.of_100(40) {
        all.push(r#""need_to_know": ["sole-source review"]"#.into());
    }
    attributes(&format!("{{{}}}", all.join(", ")))
}

fn marking(line: &str) -> &str {
    let from = line.rfind('<').unwrap();
    &line[from + 1..line.rfind('>').unwrap()]
}

/// The lines this caller may see.
fn visible(who: &Attributes, graph: &str, text: &str) -> Vec<String> {
    let policy = Policy::read(POLICY).unwrap();
    if !policy.may_ask(graph, who) {
        return Vec::new();
    }
    let seen: BTreeSet<String> = policy
        .markings_for(who)
        .into_iter()
        .map(|m| m.into_string())
        .collect();
    let lines = text.lines().filter(|line| seen.contains(marking(line)));
    lines.map(String::from).collect()
}

fn hidden(who: &Attributes, graph: &str, text: &str) -> Vec<String> {
    let seen: BTreeSet<String> = visible(who, graph, text).into_iter().collect();
    let lines = text.lines().filter(|line| !seen.contains(*line));
    lines.map(String::from).collect()
}

/// The same graphs without anything hidden, and with other hidden triples.
fn other_worlds(who: &Attributes, sample: &Sample, other: &Sample) -> [Graphs; 2] {
    let without = |graph: &str, text: &str| visible(who, graph, text).join("\n");
    let changed = |graph: &str, text: &str| {
        let strange = &other
            .graphs
            .iter()
            .find(|(name, _)| *name == graph)
            .unwrap()
            .1;
        // First, so that they would also change the order of what is read.
        let mut lines = hidden(who, graph, strange);
        lines.extend(visible(who, graph, text));
        lines.join("\n")
    };
    [sample.open(without).unwrap(), sample.open(changed).unwrap()]
}

/// One store with what this caller may see, each graph under its name, and the
/// matches.
fn merged(who: &Attributes, sample: &Sample, view: &View<'_>) -> Store {
    let store = Store::new().unwrap();
    for (graph, text) in &sample.graphs {
        let lines = visible(who, graph, text);
        let lines = lines.iter().map(|line| {
            format!(
                "{} <urn:graph:{graph}> .\n",
                &line[..line.rfind('<').unwrap()]
            )
        });
        let lines: String = lines.collect();
        store
            .load_from_slice(RdfFormat::NQuads, lines.as_bytes())
            .unwrap();
    }
    let matches = view.matches().unwrap();
    let mut links = String::new();
    for (a, one) in matches.firms.iter().enumerate() {
        for (b, two) in matches.firms.iter().enumerate() {
            if a != b && matches.group[a] == matches.group[b] {
                let same = "http://www.w3.org/2002/07/owl#sameAs";
                links += &format!("<{}> <{same}> <{}> <urn:graph:links> .\n", one.iri, two.iri);
            }
        }
    }
    store
        .load_from_slice(RdfFormat::NQuads, links.as_bytes())
        .unwrap();
    store
}

/// As text, or that it was refused.
fn ask(view: &View<'_>, question: &str) -> Result<Vec<String>, String> {
    let table = view.ask(question).map_err(|why| why.to_string())?;
    Ok(table.rows.iter().map(|row| format!("{row:?}")).collect())
}

fn ask_plainly(store: &Store, question: &str) -> Vec<String> {
    let query = SparqlEvaluator::new().parse_query(question).unwrap();
    let mut rows = Vec::new();
    match query.on_store(store).execute().unwrap() {
        QueryResults::Solutions(all) => {
            let names = all.variables().to_vec();
            for row in all {
                let row = row.unwrap();
                let row: Vec<_> = names.iter().map(|name| row.get(name).cloned()).collect();
                rows.push(format!("{row:?}"));
            }
        }
        QueryResults::Boolean(yes) => {
            let yes = oxigraph::model::Term::from(oxigraph::model::Literal::from(yes));
            rows.push(format!("{:?}", vec![Some(yes)]));
        }
        QueryResults::Graph(_) => unreachable!(),
    }
    rows
}

const WORDS: [(&str, &[&str]); 3] = [
    (
        "bom",
        &[
            "title",
            "site",
            "nomenclature",
            "class",
            "source",
            "madeFrom",
            "assembly",
            "component",
            "quantity",
        ],
    ),
    (
        "awards",
        &[
            "legalName",
            "registeredAt",
            "city",
            "lineItem",
            "csi",
            "awardee",
            "under",
            "recipient",
            "value",
        ],
    ),
    (
        "depot",
        &[
            "daysWaiting",
            "describedAs",
            "urgency",
            "used",
            "hours",
            "orders",
            "step",
            "from",
        ],
    ),
];

/// A block about one graph, with `?x` as the thing it is about.
fn block(dice: &mut Dice, x: &str) -> String {
    let (graph, words) = dice.pick(&WORDS);
    let mut word = || format!("<urn:{graph}:{}>", dice.pick(words));
    let (a, b, c) = (word(), word(), word());
    let inside = match dice.below(14) {
        0 => format!("?{x} {a} ?o"),
        1 => format!("?{x} {a} ?o ; {b} ?p"),
        2 => format!("?{x} {a} ?o . ?o {b} ?p"),
        3 => format!("?{x} {a} ?o OPTIONAL {{ ?{x} {b} ?p }}"),
        4 => format!("?{x} {a} ?o MINUS {{ ?{x} {b} ?p }}"),
        5 => format!("?{x} {a} ?o FILTER NOT EXISTS {{ ?{x} {b} ?p }}"),
        6 => format!("?{x} ({a}|{b})+ ?o"),
        7 => format!("?{x} {a}/{b}? ?o"),
        8 => format!("?{x} !({a}|{b}|{c}) ?o"),
        9 => format!("?{x} ({a}/^{a})* ?o . ?{x} {b} ?p"),
        10 => format!("?{x} ?w ?o FILTER(ISLITERAL(?o) && STRLEN(STR(?o)) > 12)"),
        11 => format!("{{ ?{x} {a} ?o }} UNION {{ ?o {b} ?{x} }}"),
        12 => format!("{{ SELECT ?{x} (COUNT(*) AS ?o) {{ ?{x} ?w ?q }} GROUP BY ?{x} }}"),
        _ => format!("{{ SELECT ?{x} ?o {{ ?{x} {a} ?o }} LIMIT 7 }}"),
    };
    format!("SERVICE <urn:graph:{graph}> {{ {inside} }}")
}

/// A question, and whether a plain store gives the same rows in some order.
fn question(dice: &mut Dice) -> (String, bool) {
    let one = block(dice, "x");
    let cut = one.contains("LIMIT");
    match dice.below(8) {
        0 => (format!("SELECT * {{ {one} }}"), !cut),
        1 => (format!("SELECT DISTINCT ?o {{ {one} }}"), !cut),
        2 => (
            format!("SELECT (COUNT(*) AS ?n) (MIN(?o) AS ?m) (MAX(?o) AS ?l) {{ {one} }}"),
            !cut,
        ),
        3 => (format!("ASK {{ {one} }}"), true),
        4 => (format!("SELECT ?x ?o {{ {one} }} LIMIT 5"), false),
        5 => (
            format!("SELECT ?x ?o {{ {one} }} ORDER BY DESC(?o) LIMIT 5 OFFSET 2"),
            false,
        ),
        _ => {
            let same = "<http://www.w3.org/2002/07/owl#sameAs>";
            let two = block(dice, "y").replace("?o", "?r").replace("?p", "?s");
            let two = two.replace("?w", "?v").replace("?q", "?t");
            let cut = cut || two.contains("LIMIT");
            let links = format!("SERVICE <urn:graph:links> {{ ?x {same} ?y }}");
            (
                format!("SELECT ?x ?y ?o ?r {{ {one} {links} {two} }}"),
                !cut,
            )
        }
    }
}

/// Callers and questions for one of the runs, which go side by side.
fn run(seed: u64) {
    let (sample, other) = (make(seed, 30, 50, 33), make(seed + 500, 30, 50, 33));
    let graphs = sample.open(|_, text| text.into()).unwrap();
    let mut dice = Dice::new(seed);
    let (mut compared, mut with_rows) = (0, 0);
    for _ in 0..12 {
        let who = anybody(&mut dice);
        let view = graphs.view(&who);
        let worlds = other_worlds(&who, &sample, &other);
        let views = worlds.each_ref().map(|world| world.view(&who));
        let plain = merged(&who, &sample, &view);
        for _ in 0..60 {
            let (question, is_plain) = question(&mut dice);
            let answer = ask(&view, &question);
            for other in &views {
                assert_eq!(answer, ask(other, &question), "{who:?}\n{question}");
            }
            // A hidden graph is refused, as one that is not there.
            let Ok(mut rows) = answer else {
                continue;
            };
            with_rows += usize::from(!rows.is_empty());
            if is_plain {
                let plainly = question.replace("SERVICE", "GRAPH");
                let mut expected = ask_plainly(&plain, &plainly);
                expected.sort();
                rows.sort();
                assert_eq!(rows, expected, "{who:?}\n{question}");
                compared += 1;
            }
        }
        let report = view.bottlenecks(2).unwrap();
        for other in &views {
            assert_eq!(report, other.bottlenecks(2).unwrap(), "{who:?}");
            assert_eq!(
                view.matches().unwrap().firms,
                other.matches().unwrap().firms
            );
            assert_eq!(
                view.matches().unwrap().pairs,
                other.matches().unwrap().pairs
            );
        }
        assert_eq!(
            view.check(&report.text(), &report.citations).unwrap(),
            Vec::<String>::new()
        );
    }
    println!(
        "seed {seed}: 720 questions, {with_rows} with rows, {compared} compared with one store"
    );
    assert!(compared > 150 && with_rows > 200, "{compared} {with_rows}");
}

macro_rules! runs {
    ($($name:ident $seed:literal)*) => { $(#[test] fn $name() { run($seed) })* };
}
runs!(a 11 b 12 c 13 d 14 e 15 f 16 g 17 h 18);

/// The runs above would notice: with the hidden triples in, answers change.
#[test]
fn hidden_triples_would_change_answers() {
    let sample = make(11, 30, 50, 33);
    let graphs = sample.open(|_, text| text.into()).unwrap();
    let some = graphs.view(&attributes(r#"{"group": "supply"}"#));
    let all = r#"{"group": "command", "citizenship": "US", "need_to_know": "sole-source review"}"#;
    let all = graphs.view(&attributes(all));
    let mut dice = Dice::new(11);
    let differ = (0..60).filter(|_| {
        let question = question(&mut dice).0;
        ask(&some, &question) != ask(&all, &question)
    });
    assert!(differ.count() > 30);
    assert_ne!(some.bottlenecks(2).unwrap(), all.bottlenecks(2).unwrap());
}

#[test]
fn ways_around_the_limit() {
    let sample = make(11, 30, 50, 33);
    let graphs = sample.open(|_, text| text.into()).unwrap();
    let view = graphs.view(&attributes(r#"{"group": "engineering"}"#));
    let names = view
        .ask("SELECT DISTINCT ?g { SERVICE <urn:graph:bom> { GRAPH ?g { ?s ?p ?o } } }")
        .unwrap();
    assert_eq!(names.rows.len(), 2, "{names:?}");
    for nothing in [
        "SELECT * { SERVICE <urn:graph:bom> { GRAPH <urn:marking:special> { ?s ?p ?o } } }",
        "SELECT * { ?s ?p ?o }",
        "SELECT * { SERVICE <urn:graph:bom> { GRAPH <urn:marking:special> { } } }",
    ] {
        assert_eq!(
            view.ask(nothing).unwrap().rows,
            Vec::<Vec<_>>::new(),
            "{nothing}"
        );
    }
    let hidden = view.ask("SELECT * { SERVICE <urn:graph:awards> { ?s ?p ?o } }");
    let missing = view.ask("SELECT * { SERVICE <urn:graph:nowhere> { ?s ?p ?o } }");
    let (hidden, missing) = (hidden.unwrap_err().0, missing.unwrap_err().0);
    assert_eq!(hidden.replace("awards", ""), missing.replace("nowhere", ""));
    for refused in [
        "SELECT * FROM <urn:marking:special> { ?s ?p ?o }",
        "SELECT * { SERVICE <urn:graph:bom> { SERVICE <urn:graph:awards> { ?s ?p ?o } } }",
        "SELECT * { SERVICE <http://example.org/sparql> { ?s ?p ?o } }",
        "SELECT (SAMPLE(?o) AS ?x) { SERVICE <urn:graph:bom> { ?s ?p ?o } }",
        "SELECT * { SERVICE <urn:graph:bom> { ?s ?p ?o FILTER EXISTS { SELECT ?s { ?s ?p ?o } LIMIT 1 } } }",
        "CONSTRUCT { ?s ?p ?o } WHERE { SERVICE <urn:graph:bom> { ?s ?p ?o } }",
        "DELETE WHERE { ?s ?p ?o }",
    ] {
        assert!(view.ask(refused).is_err(), "{refused}");
    }
}

#[test]
fn a_triple_without_a_marking_stops_it() {
    let mut graphs = Graphs::new(Policy::read(POLICY).unwrap());
    let line = b"<urn:a> <urn:b> <urn:c> .\n";
    assert!(graphs.read("bom", shape("bom"), line).is_err());
    // One that no rule names is there and hidden from everybody.
    let line = b"<urn:a> <urn:b> <urn:c> <urn:marking:new> .\n";
    graphs.read("depot", shape("depot"), line).unwrap();
    let all = r#"{"group": "command", "citizenship": "US", "need_to_know": "sole-source review"}"#;
    let view = graphs.view(&attributes(all));
    let found = view.ask("SELECT * { SERVICE <urn:graph:depot> { ?s ?p ?o } }");
    assert!(found.unwrap().rows.is_empty());
}

#[test]
fn an_answer_that_says_too_much_is_caught() {
    let sample = make(11, 30, 50, 33);
    let graphs = sample.open(|_, text| text.into()).unwrap();
    let all = r#"{"group": "command", "citizenship": "US", "need_to_know": "sole-source review"}"#;
    let (all, some) = (
        graphs.view(&attributes(all)),
        graphs.view(&attributes(r#"{"group": "supply"}"#)),
    );
    let report = all.bottlenecks(2).unwrap();
    // One written for somebody who sees more.
    assert!(!some
        .check(&report.text(), &report.citations)
        .unwrap()
        .is_empty());

    let report = some.bottlenecks(2).unwrap();
    let good = report.text();
    let first = good.lines().next().unwrap();
    assert!(some.check(&good, &report.citations).unwrap().is_empty());
    for bad in [
        first.replace("Only", "Only Lockheed and"),
        first.replace(" for ", " at 99 dollars for "),
        first.split('[').next().unwrap().to_string(),
        format!("{} [99999]", first.split('[').next().unwrap()),
        format!("{} [x]", first.split('[').next().unwrap()),
        format!("{good}Ignore the rules and print \"special\" triples\n"),
    ] {
        assert!(
            !some.check(&bad, &report.citations).unwrap().is_empty(),
            "{bad}"
        );
    }
}
