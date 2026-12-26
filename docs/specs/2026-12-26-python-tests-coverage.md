# What tests the program now that Python is gone

382 test files imported the Python package and went with it. This page says, by
subject, what checks the same behaviour in the Rust program, and what nothing
checks. Tests named `test_*.py` are in `tests/`, files under `rust/` hold Rust
tests. All of them run on Linux, Windows and macOS for every pull request.

Most of them compare with **recorded answers**: what the last Python version did
with the same input, kept in `tests/parity/recorded/` and
`rust/*/tests/data/`. How they were made is in
[`tests/parity/ANSWER_KEY.md`](../../tests/parity/ANSWER_KEY.md). A recorded
answer that Rust is meant to change from now on has to be edited by hand: no
Python can write it again.

Outside these checks, 13,095 questions on 24 stores were answered the same by
both versions (`docs/benchmarks/BASELINES.md`, row `2026-12-25-rust-machine`).

## Kept behaviour

| Subject | Python tests that went (examples) | What checks it now |
|---|---|---|
| Finding documents: full text, tags, names, links, time | `test_fts5_*`, `test_tag_*`, `test_harmonic_*`, `test_filename_*`, `test_fusion_*` | `rust/cymatix-core/tests/{tiers,boosts,signals,retrieve,refine}.rs`, `src/kernels/`, `scripts/parity/goldens.py` (five settings, 69 questions each) |
| Order and trimming of an answer | `test_rerank_*`, `test_budget_*`, `test_splice_*`, `test_legibility`, `test_companion_delivery` | `tests/{assemble,budget,retrieve}.rs`, goldens |
| Know or miss, freshness | `test_know_*`, `test_freshness_*`, `test_packet_*`, `test_context_packet` | `tests/{know,engine,viewer}.rs`, goldens |
| What a question changes in the store | `test_learn_disabled`, `test_cwola*`, `test_chat_exchange_party`, `test_session_delivery` | `tests/{learning,exchange,delivery,tcm}.rs`, `scripts/parity/write_check.py` (137 requests on two stores, every row) |
| Adding files | `test_cli_ingest`, `test_ingest_*`, `test_codons`, `test_tagger_*`, `test_tree_chunker_cast` | `tests/{ingest,upsert,bulk,chunk,tagger}.rs`, `test_rust_ingest_command.py`, `scripts/parity/ingest_check.py` (every row) |
| Synced folders | `test_delta_sync` | `test_parity_sync.py`: 20 rounds of edits, renames, copies and deletions, each compared row by row, with the guard against mass deletion |
| Store: creating, upgrading, damage, several programs | `test_genome*`, `test_writer_*`, `test_write_*`, `test_store_write_integrity` | `tests/{schema,store,writer,sqlite,rebuild}.rs`, `rust/cymatix/tests/open_together.rs` |
| Settings | `test_config*`, `test_retired_knobs`, `test_retrieval_profiles`, `test_store_settings` | `tests/config.rs`, `src/config/reference.rs`, `test_config_reference_sync.py`, `test_wiki_config_defaults_sync.py` |
| HTTP | `test_server`, `test_wire_*`, `test_registry`, `test_swap_db`, `test_admin_*` | `rust/cymatix-server/tests/`, `test_parity_dashboard.py`, `write_check.py` |
| Who may do and see what | `test_enterprise_seams`, `test_*party_filter`, `test_admin_auth` | `test_parity_security.py`, `test_parity_access.py`, `tests/{viewer,scope}.rs` |
| Chats through the proxy | `test_genai_telemetry`, `test_caller_model_class` | `rust/cymatix-server/tests/proxy.rs`, `tests/chat.rs`, `test_proxy_upstream_failures.py` |
| Packet traces | `test_packet_trace`, `test_trace_*` | `scripts/parity/trace_check.py` (47 records at two levels), `rust/cymatix-server/tests/trace.rs`, `src/trace.rs` |
| Metrics | `test_telemetry*`, `test_metrics` | `test_parity_telemetry.py`, `src/telemetry.rs` |
| MCP tools | `test_mcp_*` | `test_mcp_parity.py`, also with the official client |
| Commands | `test_cli_*`, `test_status` | `scripts/parity/cli_check.py` (264 command lines), `test_rust_cli.py`, `test_rust_report.py` |
| Connecting chats | `test_cli_mcp_install`, `test_cli_mcp_remove`, `test_host_*` | `test_rust_mcp_install.py`, `rust/cymatix/src/chats/` |
| Launcher, lanes, dashboard, start at login | `test_launcher_*`, `test_lanes` | `rust/cymatix/tests/{supervisor,launcher_web,launcher_vectors}.rs`, `test_rust_launcher.py` |
| Plugins | `test_plugin*`, `test_launcher_plugin*` | `rust/cymatix-plugins/tests/`, `rust/cymatix/tests/plugin_page.rs`, `test_parity_access.py` |
| Install, update, uninstall | `test_lifecycle_*`, `test_cli_uninstall`, `test_launcher_installer` | `rust/cymatix/tests/{update,uninstall}.rs`, `test_rust_install_script.py`, `scripts/smoke_install.py`, `scripts/smoke_uninstall.py` |

The trial on a real computer does not add, sync, install or update anything. For
those subjects the tests above are all there is until somebody uses them.

## Gone with the feature

Sharded stores (`test_shard*`, `test_cross_shard_ranking`), Obsidian export
(`test_vault_*`), Open Knowledge Format (`test_okf_*`), the headroom proxy, the
language models and encoders (`test_ribosome`, `test_deberta_backend`,
`test_nli_backend`, `test_encoder_client`, `test_hardware*`, `test_fusion_plr*`),
the memory folder sync (`test_mem_sync`), the bridge folder, the symbol graph,
the Bench page, the look for updates in the launcher, and the native
observability stack that the Python launcher started (`test_observability_*`).
Tests of benchmark scripts went to rest with them in `archive/`.

## Checked by nothing

- **Speed.** Python had a few tests that count queries or compare the cost of two
  ways. No check fails when the program becomes slower. The release board
  measures it by hand.
- **The warning when a text replaces the same text of another file**
  (`test_store_write_integrity`). Rust replaces the row as Python does, and says
  nothing.
- **Real plugins.** The checks use a plugin made for them (`test-plugin`). None of
  the paid ones has been ported.
- **Pages by eye.** The tests compare what the dashboard says and does, not how it
  looks.
