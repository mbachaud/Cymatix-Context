//! Which servers one launcher looks after (`lanes.py`). A server has one
//! store, so each store has a lane of its own.

use crate::config::{Config, Lane};

/// Always there, made from `[server] port` and `[genome] path`.
pub const PRIMARY: &str = "stable";
const BENCH: &str = "bench";

/// The primary lane, then the one for measurements, if it is on, then those
/// of `[[lanes]]` in their order.
pub fn resolve(config: &Config) -> Vec<Lane> {
    let made = |name: &str, port: i64, store: &str| Lane {
        name: name.into(),
        port,
        genome_path: store.into(),
        role: name.into(),
        ..Lane::default()
    };
    let server = &config.server;
    let mut lanes = vec![made(PRIMARY, server.port, &config.genome.path)];
    let is_declared = config.lanes.iter().any(|lane| lane.name == BENCH);
    if server.bench_enabled && !is_declared {
        lanes.push(made(BENCH, server.bench_port, &server.bench_genome_path));
    }
    lanes.extend(config.lanes.iter().cloned());
    lanes
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(text: &str) -> Vec<String> {
        let (config, _) = Config::parse(Some(text), &|_| None).unwrap();
        resolve(&config).into_iter().map(|lane| lane.name).collect()
    }

    #[test]
    fn the_primary_lane_comes_first() {
        assert_eq!(names(""), ["stable"]);
        let bench = "[server]\nbench_enabled = true\n";
        assert_eq!(names(bench), ["stable", "bench"]);
        let lane =
            |name: &str| format!("[[lanes]]\nname = '{name}'\nport = 1\ngenome_path = 'x'\n");
        let all = format!("{bench}{}{}", lane("a"), lane("bench"));
        assert_eq!(names(&all), ["stable", "a", "bench"]);
    }

    #[test]
    fn an_entry_that_lacks_something_is_left_out() {
        let text = "lanes = [1, {name = 'a'}, {name = 'b', port = 'x', genome_path = 'y'}]";
        let (config, warnings) = Config::parse(Some(text), &|_| None).unwrap();
        assert!(config.lanes.is_empty());
        assert_eq!(warnings.len(), 3, "{warnings:?}");
    }
}
