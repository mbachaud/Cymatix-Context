# Contributing to Cymatix Context

## Issues — open to everyone

Bug reports and feature requests are welcome from anyone, no sign-up needed.
Please use the issue forms (they capture the surface, OS, model setup, and
installed version we need to reproduce):

- [Bug report](https://github.com/mbachaud/Cymatix-Context/issues/new?template=bug_report.yml)
- [Feature request / enhancement](https://github.com/mbachaud/Cymatix-Context/issues/new?template=feature_request.yml)

## Pull requests — one-time contributor sign-up

PRs are gated on a one-time sign-up (CLA Assistant Lite). The flow:

1. Read the contributor guidelines at <https://cymatixcontext.com/contributing>.
2. Open your PR. The **Contributor sign-up** check will fail with a comment.
3. Post this exact sentence as a comment on your PR:

   > I have read the Contributor Guidelines and I hereby sign up as a Cymatix Context contributor

4. The check turns green (comment `recheck` if it needs a nudge) and applies to
   all your future PRs. Signatures are recorded on the `cla-signatures` branch.

Unsigned PRs stay blocked from merging. Maintainers are allowlisted.

## Branches and releases

- Open PRs against **`beta`**, the integration branch. It is the repository's
  default branch, so a new PR already targets it. `master` holds released code
  and tags only; the only PRs that target it are `release/vX.Y.Z` cuts and
  `hotfix/*` branches, and a `release-source` check rejects anything else.
- A default flip needs its receipt and `docs/benchmarks/BASELINES.md` row in
  the same PR, and the knob ships default-inert in a separate PR first.
- Pre-releases (`vX.Y.Z-bN`, `pip install --pre cymatix-context`) are cut from
  `beta`; final releases go through `release/vX.Y.Z` to `master`.

The full runbook, including `scripts/release.py`, is
[`docs/RELEASING.md`](docs/RELEASING.md).

## Development setup

Cymatix is written in Rust. You need the
[Rust toolchain](https://rustup.rs) and, on Linux, `build-essential`. The checks
that compare it with recorded answers, and the tools for benchmarks and releases,
are Python 3.11 or newer.

```text
cd rust
cargo build -p cymatix -p cymatix-plugins --bins
cargo test
cargo fmt -p cymatix-core -p cymatix-plugins -p cymatix-server -p cymatix
cargo clippy --workspace --all-targets --no-deps -- -D warnings
```

For the rest, in a virtual environment:

```text
python -m pip install -r tests/requirements.txt
CYMATIX_RS=$PWD/rust/target/debug/cymatix python -m pytest tests -q -rs
python scripts/parity/goldens.py check --rust rust/target/debug/cymatix
```

- Without `CYMATIX_RS`, the full path of the program, the tests that need it are
  skipped.
- **Answers are recorded.** `tests/parity/` holds questions and what the engine
  has to answer. If you change answers on purpose, say so in the pull request. What is in there and where it came from:
  [`tests/parity/ANSWER_KEY.md`](tests/parity/ANSWER_KEY.md).
- Changed a setting? Run `cymatix config reference > docs/config-reference.md`.
- [CI](.github/workflows/ci.yml) runs all of this on Linux, Windows and macOS.
  A draft runs on Linux and Windows only; macOS joins when you mark it ready.
  The label `full-ci`, set before a push, runs everything on a draft too.

## Ground rules

- **Receipts culture.** Performance or quality claims need measurements; default
  flips on the retrieval path need benchmark receipts (see
  `docs/benchmarks/BASELINES.md`).
- **Software lexicon.** Biology terms (gene, ribosome, splice) have canonical
  software equivalents on the wiki page Lexicon — new code uses the software terms.
- **Windows counts.** The primary dev bed is Windows; keep subprocess and path
  handling cross-platform.
- **Tests ship with changes.** They pass without external services.
