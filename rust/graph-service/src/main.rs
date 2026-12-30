//! `make`, `report` and `bench` over the three sample graphs.

use std::time::Instant;

use cymatix_graph_service::sample::{make, Sample};
use cymatix_graph_service::{Attributes, Graphs, Problem, View};

const USAGE: &str = "cymatix-graph-service make FOLDER [SEED]
cymatix-graph-service report [SEED] [ATTRIBUTES AS JSON]
cymatix-graph-service grade SEED [SEED ...]
cymatix-graph-service bench [ITEMS]";

const ALL: &str =
    r#"{"group": "command", "citizenship": "US", "need_to_know": "sole-source review"}"#;

fn main() {
    let words: Vec<String> = std::env::args().skip(1).collect();
    let words: Vec<&str> = words.iter().map(String::as_str).collect();
    let done = match words.as_slice() {
        ["make", folder] => write(folder, 1),
        ["make", folder, seed] => number(seed).and_then(|seed| write(folder, seed)),
        ["report"] => report(1, ALL),
        ["report", seed] => number(seed).and_then(|seed| report(seed, ALL)),
        ["report", seed, who] => number(seed).and_then(|seed| report(seed, who)),
        ["grade", seeds @ ..] if !seeds.is_empty() => seeds
            .iter()
            .try_for_each(|seed| number(seed).and_then(grade)),
        ["bench"] => bench(100_000),
        ["bench", items] => number(items).and_then(|items| bench(items as usize)),
        _ => Err(Problem(USAGE.into())),
    };
    if let Err(why) = done {
        eprintln!("{why}");
        std::process::exit(1);
    }
}

fn number(word: &str) -> Result<u64, Problem> {
    word.parse()
        .map_err(|_| Problem(format!("{word:?} is no number")))
}

fn attributes(json: &str) -> Result<Attributes, Problem> {
    serde_json::from_str(json).map_err(|why| Problem(format!("the attributes: {why}")))
}

fn whole(sample: &Sample) -> Result<Graphs, Problem> {
    sample.open(|_, text| text.into())
}

fn write(folder: &str, seed: u64) -> Result<(), Problem> {
    std::fs::create_dir_all(folder).map_err(|why| Problem(why.to_string()))?;
    for (name, text) in make(seed, 60, 300, 33).graphs {
        let path = std::path::Path::new(folder).join(format!("{name}.nq"));
        std::fs::write(&path, text).map_err(|why| Problem(why.to_string()))?;
        println!("{}", path.display());
    }
    Ok(())
}

fn report(seed: u64, who: &str) -> Result<(), Problem> {
    let graphs = whole(&make(seed, 60, 300, 33))?;
    let view = graphs.view(&attributes(who)?);
    let report = view.bottlenecks(2)?;
    let text = report.text();
    let wrong = view.check(&text, &report.citations)?;
    print!("{text}");
    for (at, one) in report.citations.iter().enumerate() {
        println!(
            "[{}] {}",
            at + 1,
            one.values().cloned().collect::<Vec<_>>().join(" | ")
        );
    }
    eprintln!(
        "{} firms; {} things wrong with the text",
        report.bottlenecks.len(),
        wrong.len()
    );
    Ok(())
}

/// How well firms are matched and bottlenecks found, by somebody who sees all.
fn grade(seed: u64) -> Result<(), Problem> {
    let sample = make(seed, 60, 300, 33);
    let graphs = whole(&sample)?;
    let view = graphs.view(&attributes(ALL)?);
    let matches = view.matches()?;
    let who = |at: usize| {
        let firm = &matches.firms[at];
        sample.firm[&(firm.source.clone(), firm.iri.clone())]
    };
    let (mut right, mut said, mut there) = (0, 0, 0);
    for a in 0..matches.firms.len() {
        for b in a + 1..matches.firms.len() {
            let (is, says) = (who(a) == who(b), matches.group[a] == matches.group[b]);
            right += usize::from(is && says);
            said += usize::from(says);
            there += usize::from(is);
        }
    }
    let report = view.bottlenecks(2)?;
    let mut found = std::collections::BTreeSet::new();
    let mut wrong = 0;
    for one in &report.bottlenecks {
        let first = &one.records[0];
        let firm = sample.firm[&(first.graph.clone(), first.iri.clone())];
        let programs = sample.alone.get(&firm);
        let is = programs.is_some_and(|all| one.programs.iter().all(|p| all.contains(p.as_str())));
        if is {
            found.insert(firm);
        } else {
            wrong += 1;
        }
    }
    let real = sample.alone.values().filter(|all| all.len() > 1).count();
    println!(
        "seed {seed}: pairs right {right} of {said} said, {there} there; bottlenecks {} of {real} \
         found, {wrong} wrong",
        found.len()
    );
    Ok(())
}

fn bench(items: usize) -> Result<(), Problem> {
    let sample = make(7, 2_000, items, 2);
    let triples: usize = sample
        .graphs
        .iter()
        .map(|(_, text)| text.lines().count())
        .sum();
    let start = Instant::now();
    let graphs = whole(&sample)?;
    println!(
        "{triples} triples in 3 graphs, read in {:.1} s",
        start.elapsed().as_secs_f64()
    );
    for (who, json) in [
        ("sees all", ALL),
        ("sees some", r#"{"group": "supply", "citizenship": "US"}"#),
    ] {
        let view = graphs.view(&attributes(json)?);
        time(who, "matching, first time", || {
            view.matches().map(|all| all.firms.len())
        })?;
        time(who, "bottleneck report", || {
            view.bottlenecks(2).map(|all| all.bottlenecks.len())
        })?;
        for (what, question) in QUESTIONS {
            time(who, what, || {
                View::ask(&view, question).map(|table| table.rows.len())
            })?;
        }
    }
    Ok(())
}

fn time(who: &str, what: &str, run: impl Fn() -> Result<usize, Problem>) -> Result<(), Problem> {
    let mut all = Vec::new();
    let mut rows = 0;
    for _ in 0..3 {
        let start = Instant::now();
        rows = run()?;
        all.push(format!("{:.3}", start.elapsed().as_secs_f64()));
    }
    println!("{who:10} {what:24} {} s, {rows} rows", all.join(" "));
    Ok(())
}

const QUESTIONS: [(&str, &str); 3] = [
    (
        "critical, two graphs",
        "SELECT ?a ?part ?b ?award {
           SERVICE <urn:graph:bom> { ?part <urn:bom:class> \"flight critical\" ; <urn:bom:source> ?a }
           SERVICE <urn:graph:links> { ?a <http://www.w3.org/2002/07/owl#sameAs> ?b }
           SERVICE <urn:graph:awards> { ?award <urn:awards:csi> \"Y\" ; <urn:awards:awardee> ?b } }",
    ),
    (
        "critical, three graphs",
        "SELECT ?a (COUNT(DISTINCT ?part) AS ?parts) (COUNT(DISTINCT ?material) AS ?materials) {
           SERVICE <urn:graph:bom> { ?part <urn:bom:class> \"flight critical\" ; <urn:bom:source> ?a }
           SERVICE <urn:graph:links> { ?a <http://www.w3.org/2002/07/owl#sameAs> ?b, ?c }
           SERVICE <urn:graph:awards> { ?award <urn:awards:csi> \"Y\" ; <urn:awards:awardee> ?b }
           SERVICE <urn:graph:depot> { ?o <urn:depot:from> ?c ; <urn:depot:orders> ?material .
             ?material <urn:depot:urgency> \"grounding\" } } GROUP BY ?a",
    ),
    (
        "all parts, one graph",
        "SELECT ?a (COUNT(?part) AS ?parts) {
           SERVICE <urn:graph:bom> { ?part <urn:bom:source> ?a } } GROUP BY ?a",
    ),
];
