# Configuration reference

Every setting of `cymatix.toml`, with the value it has when the file does not name it. The `cymatix.toml` in this
repository sets some of them otherwise.

The file is the one that `CYMATIX_CONFIG` names, else `cymatix.toml` in the working folder. `cymatix config show`
prints the settings in use. A file that is not valid TOML stops the program; an unknown setting is ignored with a
warning. How the settings work together is in [the wiki](../wiki/Configuration.md).

This page is written by the program. Change the text in `rust/cymatix-core/src/config.rs`, then run
`cymatix config reference > docs/config-reference.md`.

## `[server]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `host` | text | `"127.0.0.1"` | Address to listen on. |
| `port` | whole number | `11437` | Port to listen on. |
| `upstream` | text | `"http://localhost:11434"` | The model server that `/v1/chat/completions` passes chats on to. |
| `bench_enabled` | on or off | `false` | The launcher also runs a server for benchmarks, as the lane `bench`. |
| `bench_port` | whole number | `11439` | Port of that server. |
| `bench_genome_path` | text | `"genomes/bench/bench.genome.db"` | Knowledge store of that server. |
| `upstream_timeout` | number | `180.0` | Seconds to wait for the model server. |
| `admin_token` | text | `""` | Password for changes: `/admin`, `/ingest` and `/consolidate`. Empty asks for none. |
| `swap_db_roots` | list | `[]` | Folders whose stores `/admin/swap-db` may open. Empty allows all. |
| `require_auth` | on or off | `false` | Every request but `/health` has to sign in. |
| `max_request_bytes` | whole number | `0` | The largest request. 0 sets no limit. |
| `rate_limit_rpm` | whole number | `0` | Requests per minute for each caller. 0 sets no limit. |
| `cors_allowed_origins` | list | `[]` | Web pages that may ask this server. |
| `trusted_hosts` | list | `[]` | Names under which the server may be asked. Empty allows all. |
| `trust_proxy_headers` | on or off | `false` | Believe the headers of a proxy in front of the server. |

## `[genome]` or `[knowledge_store]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `path` | text | `"genomes/main/genome.db"` | The knowledge store. `CYMATIX_STORE_PATH` goes before it. |
| `compact_interval` | number | `3600.0` | Seconds between looks for source files that have changed. |
| `cold_start_threshold` | whole number | `10` | With fewer documents a chat keeps its whole history. |
| `replicas` | list | `[]` | No effect. |
| `replica_sync_interval` | whole number | `100` | No effect. |
| `synchronous` | text | `"NORMAL"` | How safely SQLite writes: `OFF`, `NORMAL`, `FULL` or `EXTRA`. |
| `cover_index_autobuild` | on or off | `true` | Build two missing indexes in the background on a store of 50,000 documents or more. |

## `[budget]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `ribosome_tokens` | whole number | `3000` | Tokens set aside for the instructions that come with the context. |
| `expression_tokens` | whole number | `7000` | Tokens the documents of one answer may take. |
| `full_text_delivery` | on or off | `false` | Give whole documents and neighbouring parts of the same file instead of trimmed ones. |
| `matching_parts` | on or off | `true` | Put each file together again and give the parts of it that match the question, in `/context`. `full_text_delivery` switches it off. |
| `companion_chunks` | whole number | `4` | With `full_text_delivery`: how many more parts of the same file to add. |
| `context_max_chars` | whole number | `100000` | With `full_text_delivery`: the most characters of one answer. |
| `max_genes_per_turn` | whole number | `12` | The most documents of one answer. |
| `max_fingerprints_per_turn` | whole number | `40` | The most entries `/fingerprint` gives when the caller names no number. |
| `splice_aggressiveness` | number | `0.3` | Width of the spectrum's peaks while `[cymatics] peak_width` is unset. |
| `decoder_mode` | text | `"condensed"` | How long the instructions to the model are: `full`, `condensed`, `minimal` or `none`. |
| `wire_format` | text | `"legacy"` | Names in answers: `legacy` (gene, genome) or `canonical` (document, knowledge store). |
| `decoder_mode_overrides` | table | `{}` | Part of a model's name to `moe`, `small` or `large`, where the built-in list is wrong. |
| `legibility_enabled` | on or off | `true` | A line above each document that says how it was found. |
| `slate_char_budget` | whole number | `1500` | The most characters of the short list of facts for small models. |
| `session_delivery_enabled` | on or off | `true` | Give a document only once per session, and a pointer after that. |
| `neutralize_control_tags` | on or off | `true` | Escape Cymatix's own tags where a document contains them, so that none can be forged. |
| `min_delivered_docs` | whole number | `12` | At least so many documents are given if they were found. 0 leaves the number to the class of the question. |
| `tier_seat_floor_enabled` | on or off | `true` | `min_delivered_docs` also holds when one result stands out. |
| `tight_packet_enabled` | on or off | `false` | One or two documents when they answer the question for sure. Not in this version: `true` is refused. |
| `tier_tight_chars` | whole number | `0` | Characters given when one result stands out clearly. 0 means three documents. |
| `tier_focused_chars` | whole number | `0` | Characters given when some results stand out. 0 means six documents. |
| `classifier_cap_ref_chars` | whole number | `0` | Characters that count as one document in the limit of a question's class. 0 counts documents. |
| `abstain_enabled` | on or off | `true` | Say that nothing was found instead of giving weak results. |
| `foveated_enabled` | on or off | `false` | Trim later documents more than earlier ones. Not in this version: `true` is refused. |
| `foveated_alpha` | number | `1.0` | No effect. |
| `foveated_c_min` | number | `0.15` | No effect. |
| `foveated_base_chars` | whole number | `1000` | No effect. |
| `splice_target_chars` | whole number | `0` | Characters a document is trimmed to. 0 shares out the budget. |
| `tier_tight_ratio` | number | `3.0` | Best score over the mean from which one result stands out clearly. |
| `tier_focused_ratio` | number | `1.8` | Best score over the mean from which some results stand out. |
| `tier_hard_floor_frac` | number | `0.15` | Results below this part of the best score are dropped. |
| `tier_lagrange_frac` | number | `0.7` | A dropped result comes back if its own score is at least this part of the lowest that was kept. |

## `[retrieval]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `sr_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `sr_gamma` | number | `0.85` | How far `/context/expand` spreads over links, 0 to 1. |
| `sr_k_steps` | whole number | `4` | How many steps `/context/expand` takes. |
| `sr_weight` | number | `1.5` | No effect. |
| `sr_cap` | number | `3.0` | No effect. |
| `ray_trace_theta` | on or off | `false` | Not in this version: `true` is refused. |
| `theta_weight` | number | `1.0` | No effect. |
| `seeded_edges_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `symbol_expansion_cap` | whole number | `8` | The most definitions added for a store that has links between functions. 0 adds none. |
| `filename_anchor_enabled` | on or off | `true` | A file whose name is in the question counts more. |
| `filename_anchor_weight` | number | `4.0` | How much more. |
| `bm25_shortlist_enabled` | on or off | `true` | Keep only what the text search ranks high. |
| `bm25_shortlist_size` | whole number | `50` | How many of it. |
| `bm25_prefilter_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `bm25_prefilter_size` | whole number | `200` | No effect. |
| `fts5_candidate_depth` | whole number | `0` | How many results of the text search are looked at. 0 goes by the number of documents wanted. |
| `entity_graph_retrieval_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `dense_embedding_enabled` | on or off | `false` | Removed; `true` is ignored. |
| `fusion_mode` | text | `"rrf"` | `rrf`. The other one, `additive`, was removed and is ignored. |
| `rrf_k` | whole number | `20` | How rankings are merged: a smaller number favours the top of each. |
| `rrf_gate_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `rrf_gate_top_m` | whole number | `0` | No effect. |
| `rrf_gate_min_score` | number | `0.0` | No effect. |
| `cover_walk_enabled` | on or off | `false` | Removed; `true` is ignored. |
| `rerank_combinator` | text | `"additive"` | How reranking changes the order: `additive`, `fused_tier`, `eps_band`, `eps_band_coverage` or `off`. |
| `rerank_band_delta` | number | `0.05` | `eps_band`: results this close to the best count as equal. |
| `rerank_tier_weight` | number | `1.0` | `fused_tier`: how much reranking counts. |
| `rerank_combinator_by_class` | table | `{arithmetic = "eps_band", factual = "eps_band", procedural = "eps_band", multi_hop = "eps_band", default = "eps_band"}` | `rerank_combinator` for each class of question. |
| `blend_mode` | text | `"scale_relative"` | `scale_relative` or `off`. |
| `fts5_weight` | number | `12.0` | How much the text search counts. |
| `tag_exact_weight` | number | `1.0` | How much a tag counts that is in the question. |
| `tag_prefix_weight` | number | `0.5` | How much a tag counts that begins like a word of the question. |
| `tag_idf_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `tag_df_cap` | number | `0.0` | Not in this version: anything but 0 is refused. |
| `lex_anchor_weight` | number | `0.75` | How much rare words of the question count. |
| `harmonic_weight` | number | `1.0` | How much links between results count. |
| `harmonic_batching_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `entity_graph_weight` | number | `0.5` | No effect. |
| `pki_enabled` | on or off | `false` | Removed; `true` is ignored. |
| `shard_fetch_multiplier` | number | `2.0` | No effect. |
| `shard_fetch_scale_with_shards` | on or off | `false` | No effect. |
| `coact_reserved_slots` | whole number | `0` | No effect. |
| `coact_link_boost` | number | `0.5` | No effect. |
| `doc_type_boost_mode` | text | `"additive"` | No effect. |
| `authority_path_selectivity` | on or off | `false` | Not in this version: `true` is refused. |
| `rerank_enabled` | on or off | `true` | Reorder the first results by how much of the question they cover. |
| `rerank_depth` | whole number | `50` | How many results are reordered. |
| `rerank_model` | text | `"coverage"` | `coverage`. A model's name is refused. |
| `rerank_cascade_depths` | list | `[]` | Not in this version: anything but `[]` is refused. |
| `rerank_cascade_tau` | number | `3.6` | No effect. |
| `rerank_pair_text` | text | `"summary"` | No effect. |
| `filing_scope_enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `long_query_fts5_min_terms` | whole number | `10` | From how many words a question is long for `long_query_fts5_fallback`. |
| `long_query_fts5_fallback` | on or off | `false` | Ask SQLite instead of the search index for long questions. Slower. |
| `query_title_weight` | number | `3.0` | How much the first line of a long text counts on top. 0 is off. |
| `query_title_min_terms` | whole number | `24` | From how many different words a text is long for `query_title_weight`. |
| `fiscal_year_terms` | on or off | `false` | Also search for `2018` when a question says `FY2018`, `FY'18` or `FY18`. |
| `packet_combinator` | text | `"eps_band"` | How packets are ranked: `eps_band`, `additive` (the order up to 0.15.0), or empty for that of `rerank_combinator`. |
| `filing_search_enabled` | on or off | `false` | Look inside the report a question names by owner and year. |
| `learn_from_questions` | on or off | `false` | A question marks the documents it found as used and links them, which changes later answers. |
| `tantivy_schema` | text | `"v2"` | Form of the search index: `v2`, or `v1` for that of older versions. Counts when it is built. |
| `tantivy_exact_boost` | number | `1.0` | How much a word counts as it is written. |
| `tantivy_stem_boost` | number | `1.0` | How much another form of the word counts. |
| `tantivy_meta_boost` | number | `1.0` | How much a word in the path counts. |
| `rerank_enabled_by_class` | table | `{}` | `rerank_enabled` for each class of question. |

## `[ingestion]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `backend` | text | `"cpu"` | Who tags documents: `cpu` or `hybrid`, which is the same here. |
| `tagger_impl` | text | `"rules"` | `rules`. With `spacy`, which only Python had, it still tags by rules and says so. |
| `defer_indexes` | on or off | `true` | Build most indexes at the end of a long ingest. |
| `build_sidecars_on_ingest` | on or off | `true` | Build the search indexes beside the store after an ingest. |
| `sidecar_refresh_quiet_s` | number | `30.0` | The server renews search indexes after so many seconds without a change. 0 never does. |
| `supersede_same_path` | on or off | `true` | A text sent to the server with `metadata.path` replaces the text that path held: the old one is hidden from searches and kept. `"supersede"` in the request goes before this. |
| `ingest_workers` | whole number | `0` | How many files are read at once. 0 goes by the computer. |
| `squeeze_tables` | on or off | `false` | Store tables with one space beside each cell, without the spaces that line up the columns. For text from PDF tools. |
| `splade_enabled` | on or off | `false` | Removed; `true` is ignored. |
| `rerank_model` | text | `"cross-encoder/ms-marco-MiniLM-L-6-v2"` | No effect. |
| `entity_graph` | on or off | `true` | Link documents that name the same things. |
| `entity_autolink_hub_cutoff` | whole number | `200` | A name in more documents than this links none of them. 0 sets no limit. |
| `dense_embed_on_ingest` | on or off | `false` | Removed; `true` is ignored. |
| `sema_embed_on_ingest` | on or off | `false` | Removed; `true` is ignored. |
| `symbol_graph` | on or off | `false` | Link uses of a function to where it is defined. Not in this version: `true` is refused. |
| `citation_path_anchors` | list | `["sources", "Projects"]` | Folders after which a path is short enough to show. |
| `deny_list_extra` | list | `[]` | Patterns of more paths that are kept but not searched. |
| `locale_demotion_enabled` | on or off | `true` | Translations in `locale` folders are kept but not searched. |

## `[sync]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `false` | Follow changes in these folders. |
| `roots` | list | `[]` | The folders, with all below them. |
| `include` | list | `[".txt", ".md", ".rst", ".py", ".ts", ".js", ".json", ".toml", ".yml", ".yaml"]` | Endings of the files to read. |
| `exclude` | list | `[".git", "node_modules", ".venv", "venv", "__pycache__", "genomes", ".claude", "dist", "build"]` | Names of folders to leave out. |
| `interval_s` | number | `30.0` | Seconds between looks at the folders. |
| `max_delete_fraction` | number | `0.2` | If more than this part of the files is gone at once, nothing is deleted. |
| `max_files_per_pass` | whole number | `200` | The most files read in one look; the rest waits for the next. |
| `max_file_bytes` | whole number | `2000000` | Larger files are left out. |

## `[context]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `cold_tier_enabled` | on or off | `false` | Removed; `true` is ignored. |
| `fingerprint_mode_profile` | text | `"balanced"` | Profile of `/fingerprint` when the caller names none: `fast`, `balanced` or `quality`. |
| `freshness_basis` | text | `"clock"` | What makes a document old: `clock` goes by its age, `source` by whether its file has changed. |

## `[session]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `default_party_id` | text | `"default"` | Whose documents a caller sees who does not say who it is. |
| `synthetic_session_window_s` | whole number | `300` | Requests of one caller within so many seconds are one session. |
| `synthetic_session_enabled` | on or off | `true` | Give callers a session who name none. |

## `[classifier]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `true` | Sort questions into classes, which decide how many documents are given. |

## `[cymatics]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `true` | Compare documents by their spectrum. |
| `peak_width` | number | unset | Width of a peak in the spectrum. Unset goes by `[budget] splice_aggressiveness`. |
| `harmonic_links` | on or off | `true` | Remember which documents are given together. |
| `distance_metric` | text | `"cosine"` | `cosine`. The other one, `w1`, is not in this version and refused. |

## `[abstain]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `mode` | text | `"global"` | `global`, or `per_classifier` for the scores in `[abstain.per_class]`. |
| `ratio_threshold` | number | `1.8` | No effect: it belongs to `fusion_mode = "additive"`, which was removed. |
| `ratio_threshold_rrf_norm` | number | `1.5` | Best score over the others below which nothing was found. |
| `per_class` | table | `{}` | A table like the one below for each class of question. |

## `[abstain.per_class.CLASS]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `abstain_top` | number | `2.5` | Below this best score nothing was found. |
| `focused_top` | number | `2.5` | From this score on some results can stand out. |
| `tight_top` | number | `5.0` | From this score on one result can stand out clearly. |
| `foveated_alpha` | number | `1.0` | No effect. |

## `[know]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `emit_floor` | number | `0.55` | From this confidence on an answer says "know". |
| `s_ref` | number | `1.0` | Scale of the best score. |
| `g_ref` | number | `0.5` | Scale of its distance to the next. |
| `betas` | list | `[-2.0, 2.0, 1.5, 0.7, 1.8, 1.5]` | The six numbers of the formula for the confidence. |
| `calibrated_at` | text | unset | When they were fitted to a store. |
| `calibrated_on_n` | whole number | unset | To how many questions. |
| `stale_after_days` | whole number | `30` | After so many days an answer says that the fit is old. |
| `neutral` | list | unset | Five values to use for what is not known about an answer. |
| `fitted_inputs` | list | unset | What was known when the numbers were fitted. |
| `model` | text | `"legacy"` | `legacy`. The other one, `lanes`, is not in this version and refused. |
| `self_calibrate` | on or off | `false` | The store estimates from its own questions when an answer can say "know". Check that before you trust it. |
| `require_marks` | on or off | `false` | "know" only after people marked enough answers with `cymatix marks`. |

## `[trace]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `true` | Write down for each answer how it came about, on this computer only. |
| `level` | text | `"metadata"` | `metadata` keeps hashes and ids, `full` also texts, `off` nothing. |
| `path` | text | `""` | The folder. Empty means `traces` beside the store. |
| `hash_chain` | on or off | `false` | Each record holds the hash of the one before, so that a change shows. |
| `sampler_ratio` | number | `1.0` | Part of the requests that is recorded, 0 to 1. |
| `rotate_bytes` | whole number | `67108864` | Begin a new file after so many bytes. |

## `[telemetry]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `false` | Send numbers to a collector. `CYMATIX_OTEL_ENABLED` goes before it. |
| `endpoint` | text | `"localhost:4317"` | Address of the collector. `CYMATIX_OTEL_ENDPOINT` goes before it. |
| `insecure` | on or off | `true` | The collector takes them without encryption. |
| `sampler_ratio` | number | `1.0` | No effect: this version sends no traces. |
| `redact_query` | on or off | `true` | No effect: this version sends no traces. |
| `logs_enabled` | on or off | `true` | No effect: this version sends no logs. |
| `logs_level` | text | `"INFO"` | No effect: this version sends no logs. |

## `[plugins]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `true` | Load plugins. |
| `disabled` | list | `[]` | Names of plugins to leave out. |
| `required` | list | `[]` | The server does not start without these. |
| `dir` | text | `""` | The folder of the plugins. Empty means the usual one. |
| `account_base` | text | `"https://cymatix.tech"` | Where the Plugins page of the launcher signs in and finds plugins. |

## `[[lanes]]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `name` | text | `""` | Its name: small letters, digits, `-` and `_`. `stable` is the usual server. |
| `port` | whole number | `0` | Its port, which no other server has. |
| `genome_path` | text | `""` | Its knowledge store, in a folder of its own. |
| `role` | text | `"custom"` | What it is for. Only shown. |
| `python_executable` | text | `""` | Only for lanes that run a Python version of Cymatix: which Python. |
| `engine_path` | text | `""` | Only for lanes that run a Python version of Cymatix: the folder of its source. |
| `program` | text | `""` | Another `cymatix` for this lane, such as an older or newer one. Empty means this one. |
| `config_path` | text | `""` | Its settings. Empty means `cymatix.toml` in the working folder. |
| `autostart` | on or off | `true` | Start it with the launcher. |
| `genome_source` | text | `""` | `snapshot:NAME` begins with a copy of that lane's store. Empty uses the store as it is. |

## `[ribosome]` or `[compressor]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `false` | Rewriting of documents by a language model. Not in this version: `true` is refused. |
| `model` | text | `"gemma4:e2b"` | No effect while `enabled` is off, like the rest of this section. |
| `base_url` | text | `"http://localhost:11434"` | No effect. |
| `timeout` | number | `120.0` | No effect. |
| `keep_alive` | text | `"30m"` | No effect. |
| `warmup` | on or off | `false` | No effect. |
| `backend` | text | `"none"` | No effect. |
| `claude_model` | text | `"claude-haiku-4-5-20251001"` | No effect. |
| `claude_base_url` | text | `""` | No effect. |
| `litellm_model` | text | `"gemini/gemini-2.5-flash"` | No effect. |
| `rerank_model_path` | text | `"training/models/rerank"` | No effect. |
| `splice_model_path` | text | `"training/models/splice"` | No effect. |
| `splice_threshold` | number | `0.5` | No effect. |
| `nli_model_path` | text | `"training/models/nli"` | No effect. |
| `nli_splice_bonus` | number | `0.15` | No effect. |
| `nli_splice_penalty` | number | `0.15` | No effect. |
| `device` | text | `"auto"` | No effect. |
| `query_expansion_enabled` | on or off | `false` | No effect. |
| `query_decomposition_enabled` | on or off | `false` | No effect. |

## `[system_one]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `enabled` | on or off | `false` | Not in this version: `true` is refused. |
| `url` | text | `"https://api.typesafe.ai/v1/systemone"` | No effect. |
| `model` | text | `"jev-latest"` | No effect. |
| `api_key_env` | text | `"TYPESAFE_API_KEY"` | No effect. |
| `timeout_s` | number | `30.0` | No effect. |
| `min_interval_s` | number | `0.3` | No effect. |
| `know_threshold` | number | `0.5` | No effect. |
| `rerank_items` | on or off | `false` | No effect. |
| `max_item_chars` | whole number | `8000` | No effect. |

## `[encoder_daemon]`

| Setting | Type | Default | What it does |
|---|---|---|---|
| `url` | text | `""` | A server that reranks with a model. Not in this version: an address is refused. |

## `[synonyms]`

A word and the words that are searched with it: `cache = ["redis", "ttl"]`.

## `[retrieval_profiles.NAME]`

Settings of `[retrieval]` and `[budget]` for requests that name this profile. Only settings that count when a
question is asked can be there. The name `default` is taken.

## Sections of the Python version

`[plr]`, `[headroom]`, `[hardware]`, `[vault]` and `[mem_sync]` are accepted and have no effect.
