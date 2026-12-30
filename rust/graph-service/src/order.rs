//! Makes the answer to a question depend on nothing but the triples it is about.
//!
//! `LIMIT 5` without an order takes whichever five the store finds first, and
//! that could depend on triples the caller may not see. So every cut and every
//! order gets the remaining columns as a tie-break, and functions that pick or
//! join values in no order are refused.

use spargebra::algebra::{Expression, GraphPattern, OrderExpression};
use spargebra::Query;

/// As they stand in the S-expression of a question.
const REFUSED: [(&str, &str); 7] = [
    ("(sample ", "SAMPLE"),
    ("(group_concat ", "GROUP_CONCAT"),
    ("(rand", "RAND"),
    ("(uuid", "UUID"),
    ("(struuid", "STRUUID"),
    ("(bnode", "BNODE"),
    ("(now", "NOW"),
];

/// The question with a fixed order, or why it is not asked.
pub fn settle(mut query: Query) -> Result<Query, String> {
    let text = query.to_sse().to_lowercase();
    // Such words inside a text are refused too, which is the safe side.
    if let Some((_, name)) = REFUSED.iter().find(|(sign, _)| text.contains(sign)) {
        return Err(format!(
            "{name} is not supported: its result has no fixed order or value"
        ));
    }
    let inside = text.find("(exists").map(|at| &text[at..]);
    if inside.is_some_and(|inside| inside.contains("(slice ")) {
        return Err("LIMIT and OFFSET inside EXISTS are not supported".into());
    }
    if query.dataset().is_some() {
        return Err("FROM is not supported: which graphs are read follows from the caller".into());
    }
    match &mut query {
        Query::Select { pattern, .. } => settle_pattern(pattern),
        Query::Ask { pattern, .. } => settle_pattern(pattern),
        Query::Construct { .. } | Query::Describe { .. } => {
            return Err("only SELECT and ASK are supported".into())
        }
    }
    Ok(query)
}

fn settle_pattern(pattern: &mut GraphPattern) {
    use GraphPattern::*;
    match pattern {
        Bgp { .. } | Path { .. } | Values { .. } => {}
        Join { left, right }
        | Lateral { left, right }
        | Union { left, right }
        | Minus { left, right }
        | LeftJoin { left, right, .. } => {
            settle_pattern(left);
            settle_pattern(right);
        }
        Filter { inner, .. }
        | Graph { inner, .. }
        | Extend { inner, .. }
        | OrderBy { inner, .. }
        | Distinct { inner }
        | Reduced { inner }
        | Slice { inner, .. }
        | Group { inner, .. }
        | Service { inner, .. } => settle_pattern(inner),
        Project { inner, variables } => {
            settle_pattern(inner);
            let ties = variables
                .iter()
                .map(|v| OrderExpression::Asc(Expression::Variable(v.clone())));
            if let OrderBy { expression, .. } = inner.as_mut() {
                expression.extend(ties);
            } else {
                let expression = ties.collect();
                let rest = std::mem::take(inner.as_mut());
                **inner = OrderBy {
                    inner: Box::new(rest),
                    expression,
                };
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use oxigraph::io::RdfFormat;
    use oxigraph::sparql::{QueryResults, SparqlEvaluator};
    use oxigraph::store::Store;

    use spargebra::SparqlParser;

    use super::*;

    fn ask(store: &Store, question: &str) -> Vec<String> {
        let query = settle(SparqlParser::new().parse_query(question).unwrap()).unwrap();
        let evaluator = SparqlEvaluator::new().for_query(query);
        let QueryResults::Solutions(rows) = evaluator.on_store(store).execute().unwrap() else {
            unreachable!()
        };
        rows.map(|row| row.unwrap()["o"].to_string()).collect()
    }

    #[test]
    fn a_cut_takes_the_first_in_a_fixed_order() {
        let store = Store::new().unwrap();
        for at in [7, 3, 9, 1, 8, 2, 6, 4, 5] {
            let line = format!("<urn:s> <urn:p> \"{at}\" .\n");
            let read = store.load_from_slice(RdfFormat::NQuads, line.as_bytes());
            read.unwrap();
        }
        let first = ["\"1\"", "\"2\"", "\"3\""];
        for question in [
            "SELECT ?o { ?s ?p ?o } LIMIT 3",
            "SELECT DISTINCT ?o { ?s ?p ?o } LIMIT 3",
            "SELECT ?o { ?s ?p ?o } ORDER BY STRLEN(?o) LIMIT 3",
            "SELECT ?o { { SELECT ?o { ?s ?p ?o } LIMIT 3 } }",
        ] {
            assert_eq!(ask(&store, question), first, "{question}");
        }
        assert_eq!(
            ask(&store, "SELECT ?o { ?s ?p ?o } ORDER BY DESC(?o) LIMIT 1"),
            ["\"9\""]
        );
    }
}
