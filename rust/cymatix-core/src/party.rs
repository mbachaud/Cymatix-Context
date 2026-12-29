//! Names of parties, people and agents (`identity/party.py`).

use crate::pytext::{char_prefix, lower, strip};

/// Values of `CYMATIX_DEVICE` that pick the hardware and are no party.
const HARDWARE: [&str; 5] = ["auto", "cuda", "rocm", "mps", "cpu"];

/// A name as the store keeps it: trimmed, in lower case, at most 64
/// characters. `None` when nothing is left.
pub fn name(text: &str) -> Option<String> {
    let name = lower(strip(text));
    Some(char_prefix(&name, 64).to_string()).filter(|n| !n.is_empty())
}

/// The party the environment names.
pub fn from_env(env: &dyn Fn(&str) -> Option<String>) -> Option<String> {
    ["CYMATIX_PARTY_ID", "CYMATIX_DEVICE", "CYMATIX_PARTY"]
        .into_iter()
        .find_map(|variable| {
            let party = name(&env(variable)?)?;
            let is_pin = variable == "CYMATIX_DEVICE" && HARDWARE.contains(&party.as_str());
            (!is_pin).then_some(party)
        })
}

/// This computer's name, as a party.
pub fn host() -> Option<String> {
    name(&computer())
}

/// This computer's name as the system writes it.
pub fn computer() -> String {
    gethostname::gethostname().to_string_lossy().into_owned()
}
