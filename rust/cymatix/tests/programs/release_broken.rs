#[path = "release.rs"]
mod release;

fn main() {
    release::run("0.0.2", false);
}
