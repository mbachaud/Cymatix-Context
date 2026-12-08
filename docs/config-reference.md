# Configuration Reference

This document is the canonical reference for every section and key in
`cymatix.toml`. It tracks the runtime configuration consumed by
`cymatix_context/config.py` (the TOML loader) and the post-merge state of
the 7-stage retrieval-fix initiative landed 2026-05-08 / 2026-05-10.

Every key documented below is verified against `cymatix.toml` in the
repository root (the canonical reference) and against the dataclass
definitions in `cymatix_context/config.py`. File-line citations use the
`cymatix.toml:NN` shorthand.

The configuration file is loaded at process start by
`cymatix_context.config.load_config()`. The default lookup order is:

1. Path argument supplied to `load_config(path=...)` (programmatic).
2. `CYMATIX_CONFIG` environment variable (process-level override).
3. `cymatix.toml` in the current working directory (default).

If no file is found, the loader returns the dataclass defaults baked
into `cymatix_context/config.py`. Malformed TOML is logged and falls back
to the same defaults so the server never blocks on a config typo. Keys
in a section that the loader does not recognise are surfaced as a
`WARNING` in the server log via `_warn_unknown` (`cymatix_context/config.py:500`)
but do not abort startup.

The order of sections below mirrors the file's top-to-bottom order so
operators reading along can follow each block in place.

Each section's **Keys** table lives between a
"BEGIN GENERATED: config-tables:&lt;name&gt;" /
"END GENERATED" HTML-comment marker pair and is produced by
[`scripts/gen_config_reference.py`](../scripts/gen_config_reference.py)
directly from the `cymatix_context/config.py` dataclasses (field name,
type annotation, default value, and — where a comment sits next to the
field in the source — a harvested description). **Do not hand-edit the
rows inside a marked region**: edit the field / comment in
`cymatix_context/config.py` and re-run
`python scripts/gen_config_reference.py` instead. Everything outside
the markers (this intro, each section's **Purpose**, **Example**,
**Migration notes**, and **Cross-refs** prose) stays hand-authored.
`tests/test_config_reference_sync.py` fails if a generated region ever
drifts from a fresh run of the script (issue #219 slice 4).

Two section headings are also generator-managed
(`<name>.heading` marker regions): `[ribosome]` and `[genome]` carry a
ROSETTA Tier 2 (`docs/ROSETTA.md`) canonical software-term alias —
`[compressor]` and `[knowledge_store]` respectively — sourced from
`cymatix_context.config._SECTION_ALIASES` and rendered canonical-name
primary, legacy name in parentheses:
`## [compressor] (legacy alias: [ribosome])`. Both TOML spellings work
in `cymatix.toml`; on a collision the legacy `[ribosome]` /
`[genome]` table wins and the loader logs a `WARNING` naming both. Every
other section heading below has no alias and stays fully hand-authored.

---

<!-- BEGIN GENERATED: config-tables:ribosome.heading -->
## `[compressor]` (legacy alias: `[ribosome]`)
<!-- END GENERATED -->

**Purpose.** The compressor is the optional enrichment layer that runs an
LLM (Ollama / DeBERTa / LiteLLM / Claude) for ingest-time document packing,
background persistence, and the default-off Step 0 query intent
expansion. The 12-tier `/context` retrieval pipeline is **LLM-free** —
this section configures a separate subsystem against the same knowledge store.
Leaving `enabled = false` (the design pillar: deterministic,
auditable, LLM-free retrieval) means `/context` never touches an LLM
even when other knobs in this section are populated. See
`cymatix.toml:1-19` for the design preamble.

**Keys.**

<!-- BEGIN GENERATED: config-tables:ribosome -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `false` | Master switch; false = ignore compressor config/runtime |
| `model` | `str` | `"gemma4:e2b"` | default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass): the shipped toml pins the light pack/replicate fallback model instead of "auto" (compressor auto-detect). Inert while enabled=False. |
| `base_url` | `str` | `"http://localhost:11434"` |  |
| `timeout` | `float` | `120.0` | default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) — bulk ingestion headroom |
| `keep_alive` | `str` | `"30m"` | How long Ollama keeps the compressor model loaded |
| `warmup` | `bool` | `false` | Pre-load model on server start. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `backend` | `str` | `"none"` | disabled-state placeholder; only "deberta" or "litellm" are honored when enabled. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `claude_model` | `str` | `"claude-haiku-4-5-20251001"` | Claude model when backend="claude" |
| `claude_base_url` | `str` | `""` | Proxy URL (e.g. Headroom at http://127.0.0.1:8787); "" = direct |
| `litellm_model` | `str` | `"gemini/gemini-2.5-flash"` | LiteLLM model string when backend="litellm" |
| `rerank_model_path` | `str` | `"training/models/rerank"` |  |
| `splice_model_path` | `str` | `"training/models/splice"` |  |
| `splice_threshold` | `float` | `0.5` |  |
| `nli_model_path` | `str` | `"training/models/nli"` |  |
| `nli_splice_bonus` | `float` | `0.15` | Prob bonus for entailment-linked fragments |
| `nli_splice_penalty` | `float` | `0.15` | Prob penalty for alternation-linked fragments |
| `device` | `str` | `"auto"` | "auto", "cpu", "cuda" |
| `query_expansion_enabled` | `bool` | `false` | Step 0 query-intent expansion fires ONE LLM call per novel query (LRU-cached) upstream of the 12-tone retrieval stack. Flip to false for a strictly LLM-free /context pipeline — the 12 tiers below still run on raw query text + synonym map. See context_manager _expand_query_intent. default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass): false keeps /context strictly LLM-free (the design default — docs/MISSION.md); flip on for ~2-3pp on ambiguous queries at one ribosome call per novel query. |
| `query_decomposition_enabled` | `bool` | `false` | Step 2 sub-query decomposition: decomposes broad queries into 2-4 point-fact sub-queries via one LLM call. Only fires for multi_hop/default classifier classes. Dark-shipped (default off). |
<!-- END GENERATED -->

`device` is **DEPRECATED**: a legacy device hint kept for one release.
The loader emits a `WARNING` whenever this key is set, urging the
operator to move to `[hardware] device`. When both keys are present,
`[hardware] device` wins (`cymatix_context/config.py:1267-1279`).

**Example.**

```toml
[ribosome]
enabled = false                       # design pillar — leave false for LLM-free /context
backend = "none"                      # disabled-state placeholder; only "litellm"/"deberta" honored when enabled
model = "gemma4:e2b"
base_url = "http://localhost:11434"
timeout = 120
keep_alive = "30m"
warmup = false
query_expansion_enabled = false
query_decomposition_enabled = false
```

**Migration notes.** `[ribosome] device` is deprecated by the
2026-05-04 hardware-detection PR (#17, merged at `f25211c`). Move to
`[hardware] device`. The loader emits a `WARNING` with both
`"deprecated"` and `"override"` substrings whenever the legacy key is
set, and the warning text is part of the test contract — see
`tests/test_hardware_overrides_ribosome_device`.

**Cross-refs.** `[hardware]` (device picker), `[budget]` (token caps
for the compressor), `cymatix_context/config.py:24-117` (`RibosomeConfig`
dataclass), `RibosomeConfig.cost_class` for the surfaced cost-class
(`local` / `api+paid` / `disabled`) consumed by `/health`.

---

## `[hardware]`

**Purpose.** Device picker and per-model batch-size policy for the
DeBERTa rerank/splice heads, the SPLADE expander, and the BGE-M3 dense
recall path. The Stage-2 hardware-detection initiative
(`docs/archive/specs/2026-05-04-hardware-detection-design.md`) replaced
ad-hoc `cuda_if_available()` probes with a single auto-picker invoked
from `hardware.init_from_config()` at server startup.

**Keys.**

<!-- BEGIN GENERATED: config-tables:hardware -->
| Key | Type | Default | Description |
|---|---|---|---|
| `device` | `str` | `"auto"` |  |
| `dense_device` | `str` | `"auto"` | 2026-08-04 per-layer device pins (CUDA A/B enablement): each encoder layer can be pinned independently — GPU for fast benchmarking, CPU for the cheaper-to-operate profile. "auto" inherits the global `device` resolution. rerank_device is consumed when the pre-cap cross-encoder rerank lands. |
| `splade_device` | `str` | `"auto"` |  |
| `sema_device` | `str` | `"auto"` |  |
| `rerank_device` | `str` | `"auto"` |  |
| `batch_sizes` | `Dict[str, int]` | `{}` |  |
| `low_vram_threshold_gb` | `float` | `4.0` |  |
| `lazy_encoders` | `bool` | `true` | #219 slice 2: when true (default), heavy encoders (ΣĒMA MiniLM, DeBERTa rerank/splice) are armed lazily and load on FIRST USE; when false, restore the pre-slice eager warmup at manager init for operators who want first-query latency paid at boot. SPLADE / BGE-M3 / spaCy were already first-use-lazy and ignore this knob. |
<!-- END GENERATED -->

`batch_sizes`'s generated default of `{}` is the runtime-equivalent of
the shipped TOML string sentinel `"auto"` — both mean "use the
auto-detected VRAM/RAM-aware table in `cymatix_context/hardware.py`".
When provided as a TOML inline table, every key is cast to `int`
(loader normalisation in `cymatix_context/config.py`).

**Example.**

```toml
[hardware]
device = "auto"
batch_sizes = "auto"             # equivalent to {}
low_vram_threshold_gb = 4.0

# Per-model override:
# batch_sizes = { rerank = 16, splice = 32, splade = 8, nli = 8 }
```

**Migration notes.** Introduced 2026-05-04 by PR #17
(`f25211c`, "Hardware detection — Stage 1"). Stage 2 of that
initiative (MPS+ROCm+CI hardening) is the next merge in flight per the
session-memory note.

**Cross-refs.** `[ribosome] device` (deprecated; this section
overrides it), `cymatix_context/config.py:432-449` (`Hardware`
dataclass), `cymatix_context/hardware.py` (auto-detection table),
`docs/archive/specs/2026-05-04-hardware-detection-design.md` (design
spec).

---

## `[budget]`

**Purpose.** Token budgets, document caps, and decoder-mode knobs for the
`/context` build pipeline. Drives both the dynamic-budget tier
selector (TIGHT / FOCUSED / BROAD / ABSTAIN) and the per-document
character cap inside the foveated splice schedule. Stage-4
calibration adds a per-classifier override path for `foveated_alpha`
(see `[abstain]`).

**Keys.** `retrieval_tokens` and `max_docs_per_turn` are ROSETTA Tier 2
(`docs/ROSETTA.md`) canonical-name aliases for the legacy
`expression_tokens` / `max_genes_per_turn` keys below — see
`cymatix_context.config._KEY_ALIASES`. Either spelling works in
`[budget]`; on a collision the legacy key wins and the loader logs a
`WARNING` naming both. The alias spellings are not separate
`BudgetConfig` dataclass fields, so the generated table (field-derived,
see the intro above) lists only the legacy names actually stored on
the dataclass.

<!-- BEGIN GENERATED: config-tables:budget -->
| Key | Type | Default | Description |
|---|---|---|---|
| `ribosome_tokens` | `int` | `3000` |  |
| `expression_tokens` | `int` | `7000` | Default promotion is separate from companion implementation. |
| `full_text_delivery` | `bool` | `false` | Opt in to complete stored bodies and same-source companions. |
| `companion_chunks` | `int` | `4` | Additional same-source chunks; 0 disables supplements. |
| `context_max_chars` | `int` | `100000` | Serialized evidence ceiling, including wrappers. |
| `max_genes_per_turn` | `int` | `12` | default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `max_fingerprints_per_turn` | `int` | `40` |  |
| `splice_aggressiveness` | `float` | `0.3` | default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `decoder_mode` | `str` | `"condensed"` | "full"\|"condensed"\|"minimal"\|"none". Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `wire_format` | `str` | `"legacy"` | "legacy" \| "canonical" |
| `decoder_mode_overrides` | `Dict[str, str]` | `{}` | Issue #207 item 6: operator override for the compressor/ribosome-model capability classification (context_manager.resolve_model_capability_class) -- NOT the same table as decoder_mode above. Maps a model-name substring (case-insensitive) to one of "moe" / "small" / "large"; checked before the hand-calibrated MOE_MODEL_FAMILIES / SMALL_MODEL_PATTERNS tables and the generic ":NNb" parameter-size fallback those tables now have. Empty by default: byte-identical to pre-#207 behavior. |
| `legibility_enabled` | `bool` | `true` | Sprint 1 legibility pack (AI-consumer roadmap): emit a one-line metadata header per document in expressed_context — fired tiers, confidence marker, short gene_id, compression ratio. See cymatix_context/legibility.py. Default on; flip off to restore the pre-Sprint-1 plain-dividers format (useful for bench A/B). |
| `slate_char_budget` | `int` | `1500` | Stage 5 (2026-05-08): char-budget for the small_moe JSON answer slate. Counts the rendered string the model actually sees, INCLUDING the <cymatix:slate>...</cymatix:slate> wrapper, JSON braces, quotes, commas, and per-KV separators. Spec §5 default is 1500. Generic and frontier branches do not consult this knob. |
| `session_delivery_enabled` | `bool` | `true` | Sprint 2 session working-set register: track delivered documents per session, elide repeats with a pointer stub so the consumer doesn't pay full token cost for content it already holds. Enabled 2026-04-19 (saves ~40% tokens on multi-turn conversations); only fires when the caller supplies a session_id. See session_delivery.py. default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `neutralize_control_tags` | `bool` | `true` | Control-tag neutralization (2026-08-08 audit). When on, the assembly loop escapes content-sourced "<cymatix:" to "&lt;cymatix:" so a document cannot forge the genuine control tags (<cymatix:no_match/>, <cymatix:slate>) that downstream agents adopting CYMATIX_NO_MATCH_FRAGMENT trust. The genuine no-match tag is emitted on a separate parts-empty branch and is never escaped. Closes tag-forgery only — general indirect prompt injection via document text remains (inherent to context injection). 2026-08-19: default flipped to true (#351 decision 2). The escape runs at ASSEMBLY time (after retrieval/fusion/rank publication), so retrieval metrics are unchangeable by construction; the 141-needle 100k-carve A/B receipt measured the delivered basis AND assembled window bytes identical across arms (141/141 windows byte-identical, genuine abstain tags untouched) — receipt: benchmarks/dogfood/erb/receipts/neutralize_ab_100k.json. Set false to opt out (documents legitimately containing literal "<cymatix:" then ship verbatim). |
| `min_delivered_docs` | `int` | `12` | W2.4 (2026-08-28): delivered-seat floor, guarding BOTH seat-losing mechanisms. (1) The classifier's per-rule assembly cap (2/5/6/8, retrieval/query_classifier.py) cuts the candidate list BEFORE splice — the measured crater cat-(b) mechanism (w1c receipts: splice_n_candidates == delivered_count on every such needle; gold at map rank 9-12 above the cap never gets a seat); the floor lifts that cap to at least N (model-class caps like small_moe=4 are a model- capability concern and stay untouched). (2) The Stage-5 budget trimmer's whole-document eviction; at the floor the trimmer switches to shrinking the LARGEST parts (tail-truncation, header-preserving, marked " ...[budget-trimmed]") until the prompt fits — and if every part is at the truncation char floor and the prompt still overflows, eviction resumes below the floor: the token budget always wins last. 0 = both mechanisms byte-identical legacy. Wave-1's 235/235 coupling attribution unlocked cap raises (phase-plan L1.2); this is the knob-gated form. GRADUATED 12 (2026-08-30, [w24-floor-flip]): receipt-gated on three corpora with zero paired delivered losses — ERB 829k .630→.668 (+18/−0, w24 arm receipt), EnronQA v2 .820→.856 (+18/−0), EnronQA padded 597k .776→.792 (+8/−0); ranking bases (r@12/fr@12) untouched in every cell. Rows: BASELINES 2026-08-30-v091-gate-sweep + 2026-08-27-ranking-under-width-wave1; revert = git revert of the [w24-floor-flip] commit. When tier_seat_floor_enabled is true, this also floors TIGHT/FOCUSED tier cuts, subject to available eligible candidates and token limits. |
| `tier_seat_floor_enabled` | `bool` | `true` | #430: extend min_delivered_docs to TIGHT/FOCUSED tier cuts while preserving tier labels. DEFAULT ON since 2026-12-02 (#469 gate, commit subject-tagged [seat-floor-flip]): paired ERB 947k ladders gained delivered needles with zero losses on four beds (board .668->.681 +6/-0; lean spaCy +7/-0; full/lean rules-tagger +11/-0), recall@12 unchanged, ~5% more characters per packet. BASELINES row 2026-12-02-seat-floor-flip; false = legacy 6-seat FOCUSED cut. |
| `tight_packet_enabled` | `bool` | `false` | Opt-in dynamic r@1..2 tight-packet pruning using zero-LLM know_fast coverage + rank-1/2 score separation (targets <1.0 invalid extra docs per query on judges that penalize extra context, e.g. ERB). Env CYMATIX_TIGHT_PACKET=1 also enables. |
| `tier_tight_chars` | `int` | `0` | Grain-size ladder: TIGHT / FOCUSED cuts in characters instead of documents (keep ranked candidates while their content fits). 0 = legacy 3 / 6 seats. 4500 / 9000 reproduce what the legacy cuts ship on 4000-char beds (2026-10-15 BEIR grain ladder); opt-in, unreceipted. |
| `tier_focused_chars` | `int` | `0` |  |
| `classifier_cap_ref_chars` | `int` | `0` | Grain-size ladder: the classifier's per-class assembly cap (2/5/6/8 seats) becomes seats x classifier_cap_ref_chars content chars, never fewer than the legacy seats. 0 = legacy seat cap. Opt-in, unreceipted (ERB c580 no-floor arms delivered exactly 8 chunks on 268/470 needles). |
| `abstain_enabled` | `bool` | `true` | NEW — see docs/specs/2026-05-02-abstain-tier-design.md |
| `foveated_enabled` | `bool` | `false` | Foveated-splice (BROAD tier only). Off by default for the measurement period — see docs/specs/2026-05-03-foveated-splice-design.md §6.3 and docs/plans/2026-05-05-foveated-splice.md. Flip to True only after the phased α-sweep bench (§9) identifies a winning configuration. |
| `foveated_alpha` | `float` | `1.0` | Power-law exponent for c_i = max(c_min, c_max · i^(-α)). α=0.5 = gentle decay, α=1.0 = harmonic-ish, α=2.0 = aggressive top-bias. |
| `foveated_c_min` | `float` | `0.15` | Rank-N floor compression ratio. Pinned at 0.15 by spec §4.1. |
| `foveated_base_chars` | `int` | `1000` | Per-document char-budget multiplier. Each document's target_chars = int(c_i · foveated_base_chars). Default 1000 matches the current uniform behavior at c_i = 1.0. The Step 4 compression loop in context_manager.py uses 1000 today; keeping this configurable lets bench cells (and a future on-by-default ship) tune the top-1 ceiling without touching code. |
| `splice_target_chars` | `int` | `0` | Splice-floor fix (J-space council kill-switch #1, 2026-07-06). Per-document char target for the Step-4 splice loop (non-foveated path). 0 (default) = budget-proportional auto: int(expression_tokens · 4 chars/token · 0.9) // n_candidates, floored at the legacy 1000 — so no document ever gets less room than the old uniform cap, and the expression budget is actually used (12 × 1000 chars ≈ 3000 tokens vs the default 7000). Any positive value pins a fixed target; 1000 restores the exact legacy query-agnostic floor. See context_manager. _compute_splice_target and encoding/headroom_bridge. _query_aware_trim (truncation keeps query-term lines either way). |
| `tier_tight_ratio` | `float` | `3.0` | Issue #207 item 4: top/mean ratio at-or-above which retrieval enters TIGHT tier (top 3 docs). Prior literal 3.0 in pipeline/tier_logic.py. |
| `tier_focused_ratio` | `float` | `1.8` | Issue #207 item 4: top/mean ratio at-or-above which retrieval enters FOCUSED tier (top 6 docs). Prior literal 1.8 in pipeline/tier_logic.py. |
| `tier_hard_floor_frac` | `float` | `0.15` | Issue #207 item 4: score-gate hard floor — drop candidates scoring below this fraction of the top score (they move to the shadow pool at 0.5x weight). Prior literal 0.15 in pipeline/tier_logic.py. |
| `tier_lagrange_frac` | `float` | `0.7` | Issue #207 item 4: Lagrange pull-back threshold — a shadow-pool doc needs standalone score >= this fraction of the winners' floor (plus <20% co-activation overlap) to be pulled back. Prior literal 0.7 in pipeline/tier_logic.py. |
<!-- END GENERATED -->

**Note:** despite sometimes appearing alongside these keys in prose,
`mode` is **not** a `[budget]` key. The token-vs-cache mode lives under
`[headroom] mode`; see that section below.

**Security (default-on since 2026-08-19, #351; 2026-08-08 audit).**
`neutralize_control_tags` closes control-tag forgery only: with the
flag on (the default), a document whose *content* contains `<cymatix:`
cannot impersonate the genuine `<cymatix:no_match/>` /
`<cymatix:slate>` control tags — the assembly loop escapes it to
`&lt;cymatix:`, while the genuine no-match tag (emitted on a separate
empty-assembly branch) is never escaped. It does NOT address general
indirect prompt injection via document text, which is inherent to
context injection. Downstream agents adopting
`CYMATIX_NO_MATCH_FRAGMENT` (see `docs/agent-sdk-fragment.md`) should
treat the tag as trustworthy only when this flag is on. The flip is
receipt-gated: the escape runs at assembly time (after retrieval /
fusion / rank publication), and the 141-needle 100k-carve A/B measured
delivered basis and assembled window bytes identical across arms
(`benchmarks/dogfood/erb/receipts/neutralize_ab_100k.json`). Opt out
with `neutralize_control_tags = false` — documents legitimately
containing the literal `<cymatix:` string then ship verbatim
(byte-identical to pre-knob behavior).

**Example.**

```toml
[budget]
ribosome_tokens = 3000
expression_tokens = 7000
max_genes_per_turn = 12
max_fingerprints_per_turn = 40
splice_aggressiveness = 0.3
decoder_mode = "condensed"
legibility_enabled = true
slate_char_budget = 1500
session_delivery_enabled = true
neutralize_control_tags = true    # escape content-sourced "<cymatix:" (tag-forgery guard; default on since 2026-08-19, #351 — set false to opt out)
abstain_enabled = true
foveated_enabled = false
foveated_alpha = 1.0
foveated_c_min = 0.15
foveated_base_chars = 1000
splice_target_chars = 0
```

**Migration notes.** `foveated_*` keys are dark on first ship; flip on
only after the phased α-sweep bench
(`docs/archive/specs/2026-05-03-foveated-splice-design.md` §6.3,
§9). Stage-4 calibration script
(`scripts/calibrate_thresholds.py`) emits per-class `foveated_alpha`
values that override `budget.foveated_alpha` when
`[abstain].mode = "per_classifier"`.

**Cross-refs.** `[abstain]` (Stage-4 per-classifier overrides),
`[cymatics] peak_width` (derives from `splice_aggressiveness` when unset),
`docs/archive/specs/2026-05-02-abstain-tier-design.md` (ABSTAIN tier
design), `docs/archive/specs/2026-05-03-foveated-splice-design.md`
(foveated schedule), `cymatix_context/config.py:120-162`
(`BudgetConfig`), `cymatix_context/legibility.py`
(`legibility_enabled`), `cymatix_context/session_delivery.py`
(`session_delivery_enabled`).

---

## `[session]`

**Purpose.** CWoLa label-logger session and party fallback. Without
these defaults, clients that omit `session_id` / `party_id` log NULL
into `cwola_log`, which causes `sweep_buckets` to treat every row as
Bucket A (no re-query detectable without a session) and breaks CWoLa
training. The synthetic fallback generates a deterministic
`session_id` from `(client_ip, time_window)` so bursts of traffic from
the same operator group into coherent sessions for bucket assignment.
Fixed 2026-04-13. See `cwola.py` and
`docs/archive/FUTURE/STATISTICAL_FUSION.md` §C2.

**Keys.**

<!-- BEGIN GENERATED: config-tables:session -->
| Key | Type | Default | Description |
|---|---|---|---|
| `default_party_id` | `str` | `"default"` | Used when the request omits party_id |
| `synthetic_session_window_s` | `int` | `300` | 5 min — close-in-time same-IP requests become one session |
| `synthetic_session_enabled` | `bool` | `true` | Flip to false to preserve prior "NULL = all A" behavior |
<!-- END GENERATED -->

**Example.**

```toml
[session]
default_party_id = "default"
synthetic_session_window_s = 300
synthetic_session_enabled = true
```

**Cross-refs.** `cymatix_context/config.py:221-236` (`SessionConfig`),
`docs/archive/FUTURE/STATISTICAL_FUSION.md` §C2 (CWoLa framework),
`cwola.py` (`sweep_buckets` consumer).

---

<!-- BEGIN GENERATED: config-tables:genome.heading -->
## `[knowledge_store]` (legacy alias: `[genome]`)
<!-- END GENERATED -->

**Purpose.** SQLite knowledge store path, compaction cadence, persistence
shape. The 2026-04-16 fresh-rebuild swapped to `genomes/main/` as the
phase-2 sharding root; future shards land at `genomes/reference/`,
`genomes/agent/`, etc. Phase-1 cutover disables replicas pending the
shard router.

**Keys.**

<!-- BEGIN GENERATED: config-tables:genome -->
| Key | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | `"genomes/main/genome.db"` | default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) — genomes/ is the phase-2 sharding root; CLAUDE.md documents this as THE default |
| `compact_interval` | `float` | `3600.0` | Seconds between source-change checks |
| `cold_start_threshold` | `int` | `10` | Fix 3: documents needed before history stripping |
| `replicas` | `List[str]` | `[]` | Read-only clone paths |
| `replica_sync_interval` | `int` | `100` | Sync replicas every N inserts |
| `synchronous` | `str` | `"NORMAL"` | Writer PRAGMA synchronous (OFF\|NORMAL\|FULL\|EXTRA). WAL-safe NORMAL skips the per-commit fsync SQLite's FULL default pays — #372 |
| `cover_index_autobuild` | `bool` | `true` | Build the genes covering indexes (idx_genes_id_chromatin, idx_genes_authority) in a background thread after a writable open of a 50k+ row store that lacks either (own connection; ~38 s + ~106 s at 947k, holds the write lock). false = never auto-build (operators can run scripts/migrate_genes_cover_index.py). Env CYMATIX_COVER_INDEX_AUTOBUILD=0 also disables. |
<!-- END GENERATED -->

`path`'s generated default (`genome.db`, the bare code-default) differs
from the **shipped** `cymatix.toml` value (`genomes/main/genome.db`,
CLAUDE.md's documented default) — see the Migration notes below.
Override via the `CYMATIX_STORE_PATH` env var (canonical alias for legacy
`CYMATIX_GENOME_PATH`), honored even when the `[genome]` section is absent
from `cymatix.toml`. If both are set, `CYMATIX_GENOME_PATH` wins with a
warning.

**Example.**

```toml
[genome]
path = "genomes/main/genome.db"
compact_interval = 3600
cold_start_threshold = 10
replicas = []
replica_sync_interval = 100
```

**Migration notes.** No time-based decay. Documents never expire.
2026-04-16 rebuild migrated from `F:/Projects/cymatix-context/genome.db`
(old master) and `C:/cymatix-cache/genome.db` (old replica with
backfill) to the new `genomes/` folder. `CYMATIX_STORE_PATH` (canonical alias
for legacy `CYMATIX_GENOME_PATH`) overrides this path so sharded vs monolithic
servers can coexist on different ports without duplicating `cymatix.toml`. If
both are set, `CYMATIX_GENOME_PATH` wins with a warning.

**Cross-refs.** `cymatix_context/config.py:165-171` (`GenomeConfig`),
`docs/archive/FUTURE/GENOME_SHARDING.md` (phase-2 sharding plan).

---

## `[server]`

**Purpose.** HTTP server and chat-upstream wiring for the
OpenAI-compatible proxy. Cymatix front-ends Ollama (or any
OpenAI-compatible upstream) at `127.0.0.1:11437` by default.

**Keys.**

<!-- BEGIN GENERATED: config-tables:server -->
| Key | Type | Default | Description |
|---|---|---|---|
| `host` | `str` | `"127.0.0.1"` |  |
| `port` | `int` | `11437` |  |
| `upstream` | `str` | `"http://localhost:11434"` |  |
| `bench_enabled` | `bool` | `false` | Dev/configuration mode (v0.7.0): run a SECOND cymatix instance on a side port bound to a bench genome, so a primary chat stays attached to the main genome while a subagent drives the bench-harness against the bench port. Default OFF — a final deployment leaves this off and gets exactly one server. The launcher reads these at boot; flip in cymatix.toml or via --bench / CYMATIX_BENCH_ENABLED=1. |
| `bench_port` | `int` | `11439` |  |
| `bench_genome_path` | `str` | `"genomes/bench/bench.genome.db"` |  |
| `upstream_timeout` | `float` | `180.0` | Timeout for proxied requests to Ollama. Bumped from 120s on 2026-05-02 — observed Proxy 500s on slow gemma4:e4b GPQA queries at ~125s; 180s gives long-tail generation room without letting truly stuck requests hang. Override per-deployment via [server] in cymatix.toml. |
| `admin_token` | `str` | `""` | Opt-in bearer token for the admin surface (/admin/*, /ingest, /consolidate). Default "" = no auth — byte-identical to pre-knob behavior. When set, those routes demand "Authorization: Bearer <token>" and 401 otherwise. Loopback bind is NOT auth: any same-host process can reach the port (2026-08-08 audit). |
| `swap_db_roots` | `List[str]` | `[]` | Opt-in allowlist of directory roots /admin/swap-db may open. Default [] = unrestricted (today's behavior). When non-empty, a swap target resolving (os.path.realpath) outside every root is rejected 403 via os.path.commonpath; a root on a different drive never matches (2026-08-08 audit). |
| `require_auth` | `bool` | `false` | Fail-closed server auth toggle. When true, every route except /health requires a valid credential (plugin auth or admin_token), and non-loopback bind without auth refuses startup. |
| `max_request_bytes` | `int` | `0` | Hard HTTP request body limit in bytes (0 = unlimited). Requests exceeding this limit are rejected with 413. |
| `rate_limit_rpm` | `int` | `0` | Sliding-window per-principal/IP HTTP rate limit in requests per minute (0 = disabled). Exceeding returns 429 with Retry-After. |
| `cors_allowed_origins` | `List[str]` | `[]` | Explicit CORS allowed origins ([] = no CORS middleware). |
| `trusted_hosts` | `List[str]` | `[]` | Explicit Host-header allowlist ([] = unrestricted). |
| `trust_proxy_headers` | `bool` | `false` | Honor X-Forwarded-For / X-Forwarded-Proto / proxy identity headers when running behind a trusted TLS reverse proxy. |
<!-- END GENERATED -->

`bench_enabled` / `bench_port` / `bench_genome_path` are the v0.7.0
dev/configuration mode: a second cymatix instance on a side port bound to
a bench knowledge store, so a primary chat session stays attached to the
main knowledge store while a subagent drives the bench harness against
the bench port. Default off; flip via `cymatix.toml`, `--bench`, or
`CYMATIX_BENCH_ENABLED=1`.

**Security & hardening (opt-in, default-inert).** The default loopback bind
is *not* authentication — any process on the same host can reach the port.
All HTTP hardening knobs are opt-in and leave untouched local configs unchanged:

- `admin_token` (`CYMATIX_ADMIN_TOKEN`): when non-empty, `/admin/*`,
  `/ingest`, and `/consolidate` demand `Authorization: Bearer <token>` and
  return `401` otherwise (deferred to `authz` / admin-role plugins when
  active). Read-only routes stay open unless `require_auth = true`.
- `require_auth` (`CYMATIX_SERVER_REQUIRE_AUTH`): when `true`, demands
  authenticated principals on all routes except `GET /health` (which returns a
  minimal `{"status": "ok"}` payload unauthenticated). Non-loopback binds
  fail closed at startup unless `admin_token` or an auth plugin is active.
- `swap_db_roots`: when non-empty, `POST /admin/swap-db` only opens `.db`
  paths under one of the listed roots (validated before existence checks,
  returning `403` otherwise; required when `require_auth = true`).
- `max_request_bytes` (`CYMATIX_SERVER_MAX_REQUEST_BYTES`): request body byte
  cap (Content-Length + streaming counter); returns `413` when exceeded.
- `rate_limit_rpm` (`CYMATIX_SERVER_RATE_LIMIT_RPM`): sliding-window requests
  per minute per principal or IP (returns `429` with `Retry-After`).
- `cors_allowed_origins` (`CYMATIX_SERVER_CORS_ALLOWED_ORIGINS`): explicit
  allowed CORS origins (`"*"` is rejected when `require_auth = true`).
- `trusted_hosts` (`CYMATIX_SERVER_TRUSTED_HOSTS`): HTTP `Host` header
  allowlist.
- `trust_proxy_headers` (`CYMATIX_SERVER_TRUST_PROXY_HEADERS`): when `true`
  on loopback/trusted-proxy peers, resolves `client_ip` from the rightmost
  `X-Forwarded-For` entry.

**Startup behavior on non-loopback binds.** When `host` is non-loopback (not
`127.0.0.1` / `localhost` / `::1`):
- If `require_auth = true` with neither `admin_token` nor an auth plugin,
  `create_app` refuses to start (`RuntimeError`, fail-closed).
- If `require_auth = false` and `admin_token` is empty, the app logs a
  `NETWORK-EXPOSED ADMIN SURFACE` warning.

**Example.**

```toml
[server]
host = "127.0.0.1"
port = 11437
upstream = "http://localhost:11434"
# upstream_timeout = 180
# require_auth = true                      # demand auth on all routes except minimal /health
# admin_token = "your-secret"              # break-glass / admin bearer token
# max_request_bytes = 2097152              # 413 over 2 MiB
# rate_limit_rpm = 600                     # 429 per minute cap
# cors_allowed_origins = ["https://app.cymatix.tech"]
# trusted_hosts = ["api.cymatix.tech", "127.0.0.1"]
# swap_db_roots = ["F:/cymatix/genomes"]   # 403s /admin/swap-db targets outside these roots
```

**Cross-refs.** `cymatix_context/config.py` (`ServerConfig`), env
overrides in `load_config()`.

---

## `[telemetry]`

**Purpose.** OpenTelemetry export defaults for the backend — traces,
metrics, and (optionally) forwarded Python logs to the native OTel
sidecar (collector + Prometheus + Tempo + Loki + Grafana; see
`docs/architecture/OBSERVABILITY.md`). Mirrors the `CYMATIX_OTEL_*` env
vars read by `telemetry/otel.py`. Precedence at setup time is
**env > toml > default** — resolved in `otel.resolve_telemetry_settings()`,
not in `load_config()`, so the default-honesty comparator
(`tests/test_config_default_honesty.py`) never sees env-dependent
values.

`enabled` defaults `false`: a bare backend (no launcher, no stack) must
not dial a dead collector. The tray launcher closes the out-of-the-box
gap the other way — once it starts (or adopts) the observability stack
it exports `CYMATIX_OTEL_ENABLED=1` into the cymatix child's env
(`launcher/app.py` `_export_otel_env_for_backend`), which wins over
this default by design.

**Keys.**

<!-- BEGIN GENERATED: config-tables:telemetry -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `false` | Master switch (CYMATIX_OTEL_ENABLED) |
| `endpoint` | `str` | `"localhost:4317"` | OTLP gRPC (CYMATIX_OTEL_ENDPOINT) |
| `insecure` | `bool` | `true` | Plain gRPC, dev-local (CYMATIX_OTEL_INSECURE) |
| `sampler_ratio` | `float` | `1.0` | Trace sampler 0.0-1.0 (CYMATIX_OTEL_SAMPLER_RATIO) |
| `redact_query` | `bool` | `true` | Hash query strings in spans (CYMATIX_OTEL_REDACT_QUERY) |
| `logs_enabled` | `bool` | `true` | Ship Python logs to OTel/Loki (CYMATIX_OTEL_LOGS_ENABLED) |
| `logs_level` | `str` | `"INFO"` | Min level forwarded (CYMATIX_OTEL_LOGS_LEVEL) |
<!-- END GENERATED -->

**Example.**

```toml
[telemetry]
enabled = false
endpoint = "localhost:4317"
insecure = true
sampler_ratio = 1.0
redact_query = true
logs_enabled = true
logs_level = "INFO"
```

**Cross-refs.** `cymatix_context/config.py` (`TelemetryConfig`),
`cymatix_context/telemetry/otel.py` (`resolve_telemetry_settings`, env >
toml > default resolution), `cymatix_context/launcher/app.py`
(`_export_otel_env_for_backend`), `docs/architecture/OBSERVABILITY.md`.

---

## `[trace]`

**Purpose.** Opt-in packet trace (experimental, issue #493 Phase 1): an
append-only JSONL record of what each `/context` call delivered, keyed by
the `packet_id` every response carries. Precedence is
**env > toml > default** (`CYMATIX_TRACE_ENABLED`, `CYMATIX_TRACE_LEVEL`,
`CYMATIX_TRACE_PATH`), resolved in `telemetry/trace.py`, not in
`load_config()`. Off by default: no file or thread is created. Schema and
levels: `docs/specs/packet-trace-v0.md`.

**Keys.**

<!-- BEGIN GENERATED: config-tables:trace -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` | Master switch (CYMATIX_TRACE_ENABLED) |
| `level` | `str` | `"metadata"` | "off" \| "metadata" \| "full" (CYMATIX_TRACE_LEVEL) |
| `path` | `str` | `""` | Trace dir (CYMATIX_TRACE_PATH). "" = <genome dir>/traces |
| `hash_chain` | `bool` | `false` | Each record carries sha256 of the previous line |
| `sampler_ratio` | `float` | `1.0` | Fraction of requests traced, 0.0-1.0 |
| `rotate_bytes` | `int` | `67108864` | Rotate packets.jsonl past this size |
<!-- END GENERATED -->

**Example.**

```toml
[trace]
enabled = false
level = "metadata"
path = ""
hash_chain = false
sampler_ratio = 1.0
rotate_bytes = 67108864
```

**Cross-refs.** `cymatix_context/config.py` (`TraceConfig`),
`cymatix_context/telemetry/trace.py`, `docs/specs/packet-trace-v0.md`.

---

## `[headroom]`

**Purpose.** Optional Headroom proxy lifecycle controls — launcher
only. Headroom (`https://github.com/chopratejas/headroom`) is a
separate process serving a compression proxy + dashboard at
`http://{host}:{port}/dashboard`. When `enabled = true`, the launcher
adopts an existing process if one is already listening on `port`
(adopted process survives launcher Quit) and otherwise spawns a fresh
child. The tray menu surfaces "Open Headroom Dashboard" and
Start/Restart/Stop entries.

Requires `pip install "cymatix-context[codec]"` (pulls
`headroom-ai[proxy]`).

**Keys.**

<!-- BEGIN GENERATED: config-tables:headroom -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` | Master switch; false = do nothing. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `autostart` | `bool` | `true` | When enabled: adopt if running, spawn if not |
| `host` | `str` | `"127.0.0.1"` |  |
| `port` | `int` | `8787` |  |
| `mode` | `str` | `"token"` | "token" \| "cache" (passed to --mode) |
| `dashboard_path` | `str` | `"/dashboard"` | Appended to http://{host}:{port} |
| `route_upstream` | `bool` | `false` | When true: launcher points cymatix's chat upstream at this proxy |
<!-- END GENERATED -->

`route_upstream` controls whether cymatix's chat upstream is rewritten to
dial this proxy — separate from `enabled` (proxy lifecycle: start /
adopt the process). You may want the proxy + dashboard running without
the chat redirect, or vice versa. Off by default so a fresh install
never silently rewrites the upstream to a proxy that isn't actually
running. The `CYMATIX_HEADROOM_ROUTE_UPSTREAM_AUTO` env var (truthy →
force on, falsy → force off, unset → defer to config) is a per-launch
override.

**Example.**

```toml
[headroom]
enabled = true
autostart = true
host = "127.0.0.1"
port = 8787
mode = "token"
dashboard_path = "/dashboard"
route_upstream = false
```

**Cross-refs.** `cymatix_context/config.py` (`HeadroomConfig`).

---

## `[ingestion]`

**Purpose.** Selects the encoder backend that turns raw content into
documents during `POST /ingest`. The phased rollout (Phase 2 SPLADE,
Phase 3 cross-encoder rerank, Phase 4 ColBERT, Phase 5 entity-graph)
is governed by per-feature flags in this section.

**Keys.**

<!-- BEGIN GENERATED: config-tables:ingestion -->
| Key | Type | Default | Description |
|---|---|---|---|
| `backend` | `str` | `"cpu"` | "ollama" \| "cpu" \| "hybrid" |
| `tagger_impl` | `str` | `"rules"` | "rules" \| "spacy" |
| `defer_indexes` | `bool` | `true` | Defer non-essential secondary SQLite indexes (storage/bulk.py) during bulk multi-file ingests and rebuild once at the end (~2.75x faster writer at depth). CYMATIX_DEFER_INDEXES=0 disables. |
| `build_sidecars_on_ingest` | `bool` | `true` | Auto-build native Rust sidecars (<db>.tagidx + <db>.tantivy) after CLI/bulk ingest when cymatix_native is available. Gracefully no-ops without the native extension or on :memory: stores. CYMATIX_BUILD_SIDECARS=0 disables. |
| `ingest_workers` | `int` | `0` | Default worker count for multi-file `cymatix ingest`: 0 = auto-size from CPU count (parallel.auto_workers()), 1 = serial, N > 1 = N workers. Single-file ingests always stay in-process. |
| `splade_enabled` | `bool` | `false` | Phase 2: SPLADE sparse expansion at index time |
| `rerank_model` | `str` | `"cross-encoder/ms-marco-MiniLM-L-6-v2"` | legacy: feeds DeBERTaRibosome only; the retrieval cross-encoder reads [retrieval] rerank_model. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `entity_graph` | `bool` | `true` | Phase 5: entity-based co-activation links (ingest-time edges). Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `entity_autolink_hub_cutoff` | `int` | `200` | Posting-count hub cutoff for ingest-time entity auto-linking (the relation=5 COVER edges). > 0 drops entities with more than this many entity_graph postings from the probe set before the per-insert GROUP BY — bounds the O(hub-posting-list) sweep that made ingest O(N^2) on the enronqa_padded bed (89.5% of writer wall time, 148.9 ms/insert vs 7.4 ms without the two MIME hubs; benchmarks/dogfood/receipts/ ingest_decay_enronqa_2026-08-30.json). Default 200 since 2026-08-31 (#411 flip, PKI_NOISE_CUTOFF precedent) — both flip conditions receipted: retrieval null on the v2/v2c cutoff twins (gene-id sets identical, 0/500 delivered flips both arms) and the post-tagger-v2 re-probe (entity_hub_cutoff_reprobe_85k_taggerv2_2026-08-31.json: natural hubs persist — enron 16,048 postings — 0.22% of entities hold 30.1% of postings at 200; link call 4.15 -> 0.42 ms at 85k). 0 = disabled = legacy unbounded probe set. |
| `dense_embed_on_ingest` | `bool` | `false` | Tier-0 PR-1 (2026-05-16): compute BGE-M3 dense vectors (genes.embedding_dense_v2) inline at ingest. This is purely the WRITE path — retrieval gates on [retrieval] dense_embedding_enabled (default false since 2026-08-15). 2026-08-19 default flip -> False (#371): at shipped retrieval defaults nothing reads embedding_dense_v2 (the sharded read path hard-wires dense off, sharding.py), so the inline ~2 GB BGE-M3 load was a dead write — structurally retrieval-neutral to drop. PR #379's harness smoke (run_ingest_throughput.py, 12 files, CPU encode): defaults 126.8 s wall / 4084 ms steady per-file / 3.47 GB peak RSS vs no_dense_ingest 20.9 s / 494 ms / 0.82 GB. Opt back in with [ingestion] dense_embed_on_ingest = true; re-enabling dense RETRIEVAL on a bed ingested while this was off additionally needs scripts/backfill_bgem3_v2.py to fill the missing vectors. |
| `sema_embed_on_ingest` | `bool` | `false` | Issue #227 knob: compute the 20D ΣĒMA embedding at ingest (writes gene.embedding; False = the MiniLM model is never materialized and the Tier-4 sema_boost block is gated off — TCM falls back to its tag-hash/ text path by design, #227). 2026-08-19 default flip -> False (#371): the consumer audit (PR #399) found the ONLY live retrieval-path consumer of gene.embedding at shipped defaults is the Tier-4 sema_boost re-rank (cymatics reads tags, cold tier is opt-in, freshness gate / packet know/PLR read no embeddings), and the deciding read-gate cell on the 829k bed at n=469, delivered basis (PR #400, benchmarks/dogfood/erb/receipts/sema_readgate_829k_n469.json) measured the flip as a wash: delivered 264/469 -> 265/469 (+1 needle), r@12 / fr@12 / median+mean rank byte-identical, 0 recall flips, 0 final-rank moves, abstain set byte-identical (16/469, all pre-existing). Riders: ~9.7 s cold start removed (the SEMA/MiniLM load was 97.7% of first-request latency, cold_start_postflip.json), ingest wall 835.9 s -> 761.5 s on the 1,181-file dogfood corpus, -0.48% bed bytes. Opt back in with [ingestion] sema_embed_on_ingest = true — new ingests then embed; docs ingested while the knob was off have NULL gene.embedding until scripts/backfill_sema.py (or re-ingest/ consolidate). |
| `symbol_graph` | `bool` | `false` | WS2 (symbol graph): at ingest, index symbol definitions and emit referencing-chunk -> defining-chunk SYMBOL_REF edges (code only). Resolution is intra-file (high precision). Off = WS1-only chunking, at zero extraction cost (the flag gates the symbol parse itself, not just emission — WS2 review FIX-3). Default False — INTENTIONAL DARK-SHIP (2026-07-20). The ContextBench held-out re-run cleared the merge gate (packet +2.8pp line / +3.8pp sym; docs/benchmarks/2026-07-20-armc-contextbench-heldout.md), so this deviates deliberately from decision rule 2's "merge default-on": SIKE 2026-07-19 showed a prose-bed regression with the current code-query gating, so default-on waits on the symbol_expansion_cap sweep {4,16} + code-gating validation. Flipping the default is #231's follow-up, not this PR's. |
| `splade_auto_enable_below_genes` | `int` | `0` | Issue #164 (size-aware SPLADE auto-toggle): SPLADE expansion's value follows a corpus-regime curve -- the v2 EnterpriseRAG-Onyx storage breakdown showed SPLADE at 21.1% of disk on the 850K-gene fixture while contributing 0 pp recall@10 vs SPLADE-off at the same scale (n=5 + 100q in-flight; see issue body). Below ~50K it's likely useful; above ~200K it's likely net-negative (disk + p95 + SQL fan-out). When BOTH thresholds are 0 (default) the toggle is disabled and the static ``splade_enabled`` value governs every upsert -- byte-identical to pre-#164 behaviour. Setting either threshold to a positive value opts the genome in: - splade_auto_enable_below_genes > 0: force SPLADE ON when the current gene_count is strictly below the threshold, even if ``splade_enabled = false``. The "sparse-corpus rescue" arm. - splade_auto_disable_above_genes > 0: force SPLADE OFF when the current gene_count is strictly above the threshold, even if ``splade_enabled = true``. The "enterprise-scale storage cliff" arm. Both default 0 (opt-in) because the scale curve in #164 is not yet empirically resolved across the 10K-100K transition band; conservative defaults will land in a follow-up once the per-fixture sweep is wired to a head-to-head SPLADE-on/off ablation across that range. |
| `splade_auto_disable_above_genes` | `int` | `0` |  |
| `splade_model` | `str` | `"naver/splade-cocondenser-ensembledistil"` | Issue #207 (de-hardcoding wave 2, items 1-3). Defaults reproduce the prior hardwired literals byte-for-byte; air-gap / mirror deployments repoint the model IDs at a local mirror, and recall-ceiling tuning raises the caps. item 1 — model IDs (were hardwired in splade_backend/sema). Dense (BAAI/bge-m3) is deferred to a fast-follow: its codec is a process-wide shared singleton (get_shared_codec) + the passage cap must stay byte-identical between inline ingest and scripts/backfill_bgem3_v2.py. |
| `sema_model` | `str` | `"all-MiniLM-L6-v2"` |  |
| `splade_content_cap` | `int` | `1000` | chars SPLADE-encoded at ingest (storage/indexes.sync_splade_index) |
| `dense_passage_char_cap` | `int` | `2000` | chars BGE-M3-encoded per passage |
| `citation_path_anchors` | `List[str]` | `["sources", "Projects"]` | item 2 — citation shortener anchors (were literal 'sources'/'Projects' in context_manager): last occurrence of each, in list order, is the strip point. Add your ingest roots here for correct <GENE src=...> shortening. |
| `deny_list_extra` | `List[str]` | `[]` | Issue #207 item 5: deny-list extensibility. The built-in structural deny list is the documented constant knowledge_store.DENY_PATTERNS (+ LOCALE_DENY_PATTERN for non-English locale/ demotion, gated by locale_demotion_enabled below). deny_list_extra entries are regex fragments ORed onto the built-in list at KnowledgeStore construction (same re.IGNORECASE, directory-boundary-anchored semantics — e.g. r"[\\/]internal_only[\\/]"). Empty by default: byte-identical to the prior hardwired behavior. |
| `locale_demotion_enabled` | `bool` | `true` | Non-English software locale/ directories (locale/de/, locale/ja/, ...) are demoted to HETEROCHROMATIN at ingest by default (high-volume, low-signal for typical English-primary retrieval workloads). Flip to False for deployments that DO want non-English locale content ingested at full tier. Default True reproduces the prior always-on behavior. |
<!-- END GENERATED -->

`splade_auto_enable_below_genes` / `splade_auto_disable_above_genes`
are the issue #164 size-aware SPLADE auto-toggle: both default `0`
(disabled — the static `splade_enabled` value governs every upsert,
byte-identical to pre-#164 behavior). `splade_model` / `sema_model` /
`splade_content_cap` / `dense_passage_char_cap` are the issue #207
de-hardcoding wave — defaults reproduce the prior hardwired literals
byte-for-byte; air-gap / mirror deployments repoint the model IDs at a
local mirror. `dense_passage_char_cap` in particular MUST stay
identical across the three BGE-M3 encode paths that read it — inline
ingest (`context_manager.ingest`), query-side store encode
(`KnowledgeStore._encode_dense_v2_blob`), and offline backfill
(`scripts/backfill_bgem3_v2.py`) — or the `embedding_dense_v2` vectors
written by each path silently diverge for long passages.

**Example.**

```toml
[ingestion]
backend = "cpu"
splade_enabled = true
rerank_model = "cross-encoder/ms-marco-MiniLM-L-6-v2"
rerank_enabled = false
# colbert_enabled REMOVED (#219 slice 5): parsed but zero readers ever shipped
entity_graph = true
entity_autolink_hub_cutoff = 200
sema_embed_on_ingest = false
dense_embed_on_ingest = false
splade_model = "naver/splade-cocondenser-ensembledistil"
sema_model = "all-MiniLM-L6-v2"
splade_content_cap = 1000
dense_passage_char_cap = 2000
```

**Cross-refs.** `cymatix_context/config.py`
(`IngestionConfig`).

---

## `[context]`

**Purpose.** Retrieval-time behavior for `context_manager`. The
cold-tier knobs were added 2026-04-10 (C.2 of the B->C migration).
Cold-tier is the opt-in retrieval path that consults cold-tier
(legacy: heterochromatin) documents via SEMA cosine similarity,
returning their preserved content (only possible after C.1 made
`compress_to_heterochromatin` non-destructive).

**Keys.**

<!-- BEGIN GENERATED: config-tables:context -->
| Key | Type | Default | Description |
|---|---|---|---|
| `cold_tier_enabled` | `bool` | `false` | Master opt-in for cold-tier fallthrough |
| `cold_tier_min_hot_genes` | `int` | `0` | Fall through when hot returns <= this many documents (0 = only on empty) |
| `cold_tier_k` | `int` | `3` | Max cold-tier documents to retrieve per query |
| `cold_tier_min_cosine` | `float` | `0.15` | SEMA cosine floor (sparse 20-dim — see Genome.query_cold_tier) |
| `fingerprint_mode_profile` | `str` | `"balanced"` | "fast" \| "balanced" \| "quality" |
| `freshness_basis` | `str` | `"clock"` | Issue #482: what decides an item's freshness. "clock" = age since last verification (legacy; a static store goes stale ~15 days after ingest). "source" = ask the source: unchanged on disk = verified, changed = needs refresh, not on this disk = unknown (not stale). |
<!-- END GENERATED -->

**Example.**

```toml
[context]
cold_tier_enabled = false
cold_tier_min_hot_genes = 0
cold_tier_k = 3
cold_tier_min_cosine = 0.15
fingerprint_mode_profile = "balanced"
```

**Cross-refs.** `cymatix_context/config.py`
(`ContextConfig`), `Genome.query_cold_tier` (consumer).

---

## `[cymatics]`

**Purpose.** Frequency-domain re-rank + splice. CPU math that
replaces LLM splice calls with spectral analysis over per-document
fingerprint vectors. Blends as a bonus (max 0.5), not a primary
ranker.

**Keys.**

<!-- BEGIN GENERATED: config-tables:cymatics -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` | Master switch |
| `peak_width` | `Optional[float]` | `None` | Explicit Gaussian peak-width override; unset (None) derives from [budget] splice_aggressiveness (1.55 at shipped 0.3) — #357 |
| `harmonic_links` | `bool` | `true` | Compute weighted co-activation edges |
| `distance_metric` | `str` | `"cosine"` | "cosine" (weighted dot) \| "w1" (Werman 1986 circular Wasserstein-1) |
<!-- END GENERATED -->

**Example.**

```toml
[cymatics]
enabled = true
# peak_width = 1.55   # optional explicit override; unset derives from [budget] splice_aggressiveness (#357)
harmonic_links = true
distance_metric = "cosine"
```

**Removed knobs (#219 slice 5, 2026-08-19).** `n_bins`,
`use_embeddings`, and `splice_threshold_scale` were parsed with zero
runtime readers — silent no-op knobs. The spectrum resolution is the
module constant `scoring/cymatics.N_BINS` (256); the splice threshold
derives from `[budget] splice_aggressiveness`; no embedding path ever
read `use_embeddings`. Configs still carrying them get a startup
warning (`_warn_unknown`), not a failure.

**Cross-refs.** `cymatix_context/config.py`
(`CymaticsConfig`).

---

## `[classifier]`

**Purpose.** Upstream rule-based query classifier and injection
router. Contributes a decoder-mode hint and an assembly-stage
document-count cap to `build_context()`. Drives the per-classifier
abstain-floor lookup when `[abstain].mode = "per_classifier"`.

**Keys.**

<!-- BEGIN GENERATED: config-tables:classifier -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` |  |
<!-- END GENERATED -->

**Example.**

```toml
[classifier]
enabled = true
```

**Cross-refs.** `cymatix_context/config.py`
(`ClassifierConfig`),
`docs/archive/specs/2026-04-29-query-classifier-injection-router-design.md`,
`[abstain]` (per-classifier floors keyed by classifier output).

---

## `[retrieval]`

**Purpose.** The big one. Configures every recall and rerank tier in
`Genome.query_genes()` and the new Stage-2 / Stage-3 / Stage-4 paths
(dense recall, RRF fusion, margin-over-random ANN threshold). Since
issue #202 the per-tier weights bind in **both** fusion modes: under
`"additive"` (the legacy pre-Stage-3 path) each weight is the tier's
coefficient/cap itself (defaults equal the old inline literals, so
untouched configs keep byte-identical rankings); under `"rrf"` (the
default since 2026-07-06) each weight is a post-multiplier applied to
`1 / (k + rank)`. The defaults preserve the implicit weights baked into
the legacy additive accumulator so `fusion_mode = "rrf"` is a clean
rank-fusion swap, not a re-tuning.

The full Stage-3 tier inventory (which tiers participate in RRF and
which stay additive) lives in
`docs/specs/2026-05-08-stage-3-rrf-fusion.md` §3.

**Keys.**

<!-- BEGIN GENERATED: config-tables:retrieval -->
| Key | Type | Default | Description |
|---|---|---|---|
| `sr_enabled` | `bool` | `false` | EXPERIMENTAL, off by default (#219 slice 5) — Successor Representation (Stachenfeld 2017): lazy on-demand SR rows via truncated power series over the co-activation graph, adding a gamma-discounted future-occupancy boost per candidate (wired: knowledge_store.query_genes via retrieval/sr.py). Off because the evidence roadmap measured SR at ZERO effect on retrieval outcomes while costing co-activation walks per query (2026-06-12 default-honesty pass; the 2026-04-22 Stage-1 toml flip to true was reverted to match). Graduates to default-on only with a fresh isolation receipt showing a delivered-recall gain on a current bed (delivered basis, both run orders — the 2026-08 receipt bar). |
| `sr_gamma` | `float` | `0.85` | Discount factor (5-10 hop horizon at 0.9) |
| `sr_k_steps` | `int` | `4` | Power-series truncation depth |
| `sr_weight` | `float` | `1.5` | Per-document contribution multiplier |
| `sr_cap` | `float` | `3.0` | Max per-document SR boost (matches harmonic cap) |
| `ray_trace_theta` | `bool` | `false` | EXPERIMENTAL, off by default (#219 slice 5) — theta alternation (Wang/Foster/Pfeiffer 2020): biases fore/aft ray_trace neighbor sampling by the current TCM velocity vector (wired: threaded into the ray-trace scorer from context_manager). Off because it requires a TCM velocity input the default pipeline does not populate (Sprint 1 item 3 never landed), so flipping it today biases on a zero vector, and no receipt has ever measured it. Graduates only after TCM velocity is populated end-to-end AND an isolation receipt shows a delivered gain. |
| `theta_weight` | `float` | `1.0` | Softmax temperature on v·document dot product |
| `seeded_edges_enabled` | `bool` | `false` | EXPERIMENTAL, off by default (#219 slice 5) — Sprint 4 seeded co-activation edges with Hebbian evidence decay: three-class edge provenance (seeded / co_retrieved / cwola_validated), Laplace-smoothed co_count vs miss_count per edge (wired: post-retrieval evidence update in knowledge_store via retrieval/seeded_edges.py; seeds inserted by scripts/backfill_seeded_edges.py). Off because flipping it starts evidence WRITES on every retrieval (write amplification on read-heavy serving) and no receipt has measured the edges improving delivered recall. Flip to start evidence accumulation; graduates only with an isolation receipt showing the edges earn their writes. |
| `symbol_expansion_cap` | `int` | `8` | WS3: cap on referenced definitions pulled in by symbol-graph expansion (SYMBOL_REF). When more than `cap` candidates reference distinct defs, keep the top-`cap` by structural-centrality PageRank. 0 disables symbol expansion; <0 keeps all (unbounded — regresses budget-fill arms). Default 8 recovers the WS2 fingerprint regression while preserving the packet gain. |
| `filename_anchor_enabled` | `bool` | `true` | Stage-1 bench flip 2026-04-22: +12pp Dewey axis-2. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `filename_anchor_weight` | `float` | `4.0` | Per-match boost (higher than Tier 1's 3.0) |
| `bm25_shortlist_enabled` | `bool` | `true` | Keep on (2026-04-22 sprint): +1/8 ans_full, clean attribution. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) |
| `bm25_shortlist_size` | `int` | `50` | BM25 top-N kept in the final ranking |
| `bm25_prefilter_enabled` | `bool` | `false` |  |
| `bm25_prefilter_size` | `int` | `200` | BM25 top-N fed into tier scoring |
| `fts5_candidate_depth` | `int` | `0` | A4 / #205 candidate-pool-depth knob (2026-07-06). Overrides the Tier-3 FTS5 content-search fetch depth (legacy default: max_genes*4 = 48 at the shipped max_genes=12). 0 = auto (legacy behavior). Widens ONLY the raw candidate pool fed into tier scoring — the returned pool (max_genes*2) and the delivery cap (max_genes) are unchanged, so a deeper pool cannot trivially inflate gold_delivered. Lets the SIKE bedsweep isolate FTS pool starvation (A4) from rank squeeze (B2) on the xl bed. |
| `entity_graph_retrieval_enabled` | `bool` | `false` | Tier 5b: entity graph co-occurrence boost (Step 3C, 2026-05-08). Documents sharing entity nodes with query terms get a score boost proportional to entity overlap. Dark ship — flip to true for A/B. |
| `dense_embedding_enabled` | `bool` | `false` | Step 4 — BGE-M3 dense vectors + ANN threshold-based dynamic document counts (2026-05-08). Tier-0 PR-3 (2026-05-16) flipped this default to true: PR-1 computes embedding_dense_v2 at ingest and PR-3 decoupled dense recall from fusion_mode, so dense recall is now a shipped retrieval signal in both additive and RRF mode. 2026-08-15 default flip -> False: four-scale isolation receipts (100k/ 250k/500k carves + 829k blob, n=469 confirm, every pair replicated) measured dense DISPLACING gold from the delivered top-k at every scale (final recall -0.20..-0.33 vs the lexical floor) while adding at most +0.02 pool recall. Opt back in per-store with [retrieval] dense_embedding_enabled = true. Receipts: docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md |
| `dense_embedding_dim` | `int` | `1024` | Stage 2 (2026-05-08): default dim raised from 256 -> 1024. Full BGE-M3 Matryoshka. dim=256 collapsed random-pair cosine to ~0.6, sabotaging threshold semantics. |
| `dense_model` | `str` | `"BAAI/bge-m3"` | #207 dense fast-follow (item 1, deferred from wave 2): the BGE-M3 model ID was hardwired across three encode paths — inline ingest (context_manager._get_dense_codec), query-side store encode (KnowledgeStore._encode_dense_v2_blob via get_shared_codec), and offline backfill (scripts/backfill_bgem3_v2.py). Default reproduces the prior literal byte-for-byte; air-gap / mirror deployments repoint at a local mirror. get_shared_codec's cache key is (model_name, dim, device), so a repointed model_name still gets its own cached singleton. |
| `ann_similarity_threshold` | `float` | `0.58` | Stage 4 / Issue #139 (2026-05-18): recalibrated 0.35 -> 0.58 for dim=1024. 0.35 was a dim-256 value. Measured over the dim-1024 BGE-M3 v2 vectors in the bench fixtures (17.5k docs, 200k random unrelated doc pairs): unrelated-pair cosine mean ~0.50, std ~0.066, p90 ~0.58. So 0.35 sat below the p1 noise floor (~0.36) and never cut; 0.58 sits just above the p90 of unrelated pairs. |
| `ann_threshold_min_genes` | `int` | `1` |  |
| `ann_threshold_max_genes` | `int` | `12` |  |
| `ann_threshold_mode` | `str` | `"absolute"` | Stage 4 (2026-05-08): margin-over-random ANN calibration. Spec docs/specs/2026-05-08-stage-4-threshold-calibration.md §3-§6. ``"absolute"`` (default) keeps Stage-3 behavior byte-for-byte; ``"margin_over_random"`` reads the persisted threshold from the ``genome_calibration`` table (populated by ``scripts/calibrate_thresholds.py``). |
| `ann_threshold_sigma_multiplier` | `float` | `3.0` |  |
| `dense_pool_floor_genes` | `int` | `8` | Issue #214 (2026-06-12): dense pool floor. The margin-over-random calibration measures mu + sigma_mult*sigma over RANDOM gene pairs; embedding anisotropy can push that bound ABOVE every real query-doc cosine. Measured twice, independently: (a) cc-exchange embedding-upgrade L1b — calibrated threshold 0.779 vs corpus max query-doc cosine ~0.713 (golds 0.46-0.68), so 0/5000 pool docs cleared the gate by dense; (b) a 480-question ERB run with 70.0% never-surfaced golds (gold absent from top-10), matching an independent 67.2% measurement. A threshold that admits ZERO dense candidates is mis-calibration by definition, and pool membership is strictly upstream of fusion ranking — no re-weighting can recover a candidate the gate already dropped. When fewer than this many dense-scored candidates survive the ANN threshold cut (but the dense leg HAD scored candidates), the top-N dense hits by cosine are admitted into the pool anyway; they then compete normally in fusion scoring. 0 disables (legacy gate-only). See knowledge_store.apply_ann_gate. |
| `dense_pool_size` | `int` | `500` | Stage 2 (2026-05-08): dense recall pool size. Decoupled from ann_threshold_max_genes (the final cut). 500 hits ~3% of an 18.9k corpus per spec §4. |
| `fusion_mode` | `str` | `"rrf"` | "rrf" \| "additive" (legacy) |
| `rrf_k` | `int` | `20` | rrf_k GRADUATED 60 → 20 (2026-08-28, wave-1 ranking-under-width, docs/archive/superpowers/plans/2026-08-27-ranking-under-width-wave1.md): with the all-classes eps_band map below, delivered_gold 0.555 → 0.630 and r@12 0.651 → 0.681 on the 829k-scale v09x bed (n=470, paired +18/−4, zero question-type regressions; receipts benchmarks/dogfood/erb/ receipts/ladder_v09x_w1c_*_2026-08-28.json). Sharper head: gold wins by tier-head spikes, noise by multi-tier-mid presence (k=240 mirror lost symmetrically). 60 restores the Cormack 2009 default. |
| `rrf_gate_enabled` | `bool` | `false` | master switch; False == byte-identical legacy RRF |
| `rrf_gate_top_m` | `int` | `0` | 0 = ungated; else a tier contributes RRF mass only for its top-M ranks |
| `rrf_gate_min_score` | `float` | `0.0` | 0.0 = ungated; else a tier's entry contributes only when its raw arm score >= this. NOTE: raw scores are non-commensurate across arms (FTS negative-bm25 vs BGE cosine vs tag {0,3}), so a single global float is only honest when the operator knows the arm mix — prefer rrf_gate_top_m on a mixed-arm store (issue #260 v1; a per-arm dict floor is deferred). |
| `cover_walk_enabled` | `bool` | `false` | W2.1 (2026-08-28): COVER-edge walk — query-time mass spread over the ingest-built gene_relations COVER graph (relation=5, entity-overlap kNN; 8.5M edges on the 947k v09x bed, previously zero query-time consumers). Grounding + pre-flight: docs/research/2026-08-28-wave2-semantic-ranking-graph-research.md (72% of static semantic gold within 2 hops of the head; 16/61 at one hop in a ~960-doc frontier). Ships INERT (enabled=False). When on, the walk runs on the RRF path only and enters ranking two ways, both confined per the wave-1 banding lesson: (a) a "cover_walk" rerank class applied ONLY when the query's effective combinator is eps_band (never a free additive), scaled by band_weight; (b) append-below-head: the top append_slots walk-rescued docs (mass >= append_min_mass, not already in the kept head) fill the LAST append_slots positions of the final top-k; displaced head docs slide below, they do not vanish. seed_m = walk seeds (top-M of the pure-fused order); degree_cap = hub guard (nodes above it are reachable but never expanded); frontier_cap bounds per-hop wavefront (SR precedent). Default flip is receipt-gated (w2_cover_walk arm). |
| `cover_walk_seed_m` | `int` | `12` |  |
| `cover_walk_hops` | `int` | `2` |  |
| `cover_walk_gamma` | `float` | `0.5` |  |
| `cover_walk_degree_cap` | `int` | `1000` |  |
| `cover_walk_frontier_cap` | `int` | `2000` |  |
| `cover_walk_append_slots` | `int` | `3` |  |
| `cover_walk_append_min_mass` | `float` | `0.0` |  |
| `cover_walk_band_weight` | `float` | `1.0` |  |
| `rerank_combinator` | `str` | `"additive"` | one of VALID_COMBINATORS: additive \| fused_tier \| eps_band \| eps_band_coverage \| off |
| `rerank_band_delta` | `float` | `0.05` | eps_band relative tie-band width δ (ratio of the leader's fused score). |
| `rerank_tier_weight` | `float` | `1.0` | fused_tier uniform per-class rank post-multiplier (single weight — a per-class weight would re-introduce hand-picked exchange rates). |
| `rerank_combinator_by_class` | `Dict[str, str]` | `{arithmetic = "eps_band", factual = "eps_band", procedural = "eps_band", multi_hop = "eps_band", default = "eps_band"}` | Issue #255 (classifier-gated combinator, 2026-07-12): per-query-class rerank combinator override map {classifier_class: combinator_name}. The stage-0 rule-based query classifier assigns each query a class (arithmetic / factual / procedural / multi_hop / default); a populated entry makes THAT class use its mapped combinator instead of the global rerank_combinator above. An empty map => every query uses the global combinator (byte-identical fallback). The design is per-class (not a global flip) because the winning combinator is CORPUS-DEPENDENT: the desk test found rerank additives are load-bearing on literal beds while eps_band/off win the semantic 10k ERB bed (docs/research/2026-07-10- rerank-combinator-desktest.md + the 2026-07-11 semantic-arm re-run). GRADUATED 2026-07-16 on the knob-graduation receipt (PR #293, docs/research/2026-07-16-knob-graduation-receipts.md / issues/255#issuecomment-5005983077): {multi_hop: eps_band, default: eps_band} vs the empty-map control replicated flat delivery (gold_delivered byte-identical) with the median gold rank halved on both semantic beds (10k 10→5, 50k 12→6); lift was confined to the mapped classes and unmapped rows (xl literal, 37/50 needles) came back byte-identical, so this is now the shipped default. Keys are validated against the classifier class set and values against VALID_COMBINATORS at load (RetrievalConfig.__post_init__); an unknown key or value is a hard config error (fail loud at load, not silently at query time). Classifier disabled => map ignored, global combinator used. Pass an explicit empty dict ({}) in TOML to restore the pre-graduation byte-identical global-combinator behavior. RE-GRADUATED 2026-08-28 to ALL FIVE classes (wave-1 ranking-under- width, docs/archive/superpowers/plans/2026-08-27-ranking-under-width-wave1.md): extending eps_band to arithmetic/factual/procedural was +3/−1 r@12 / +7/−2 delivered on the 829k v09x bed and stacks with rrf_k=20 (combo receipts ladder_v09x_w1c_*_2026-08-28.json). The band also PROTECTS paraphrastic gold: unbanded additives (w1_map_empty arm) dropped semantic r@12 0.32 → 0.16. Classifier_off still bypasses the map entirely (#255 coupling — attributed 235/235 by that same arm). |
| `blend_mode` | `str` | `"scale_relative"` | legacy (DEPRECATED-FOR-REMOVAL) \| scale_relative (default) \| off |
| `fts5_weight` | `float` | `12.0` | BM25-dominant RRF default (Probe 3b 10-bed receipt: +3.7pp macro r@12) |
| `splade_weight` | `float` | `3.5` | leading coeff == tier cap |
| `tag_exact_weight` | `float` | `1.0` | reduced under BM25-dominant RRF |
| `tag_prefix_weight` | `float` | `0.5` | reduced under BM25-dominant RRF |
| `tag_idf_enabled` | `bool` | `false` | Issue #327 (2026-07-31 tagger A/B, docs/benchmarks/2026-07-31-tagger- ab-tag-flood.md): Tier-1 scores a flat weight per matched tag with no corpus-frequency discipline, so a tag on 25%+ of the corpus ('cymatix' on 1,596/6,276 genes) floods the pool and drowns gold. When true, each matched tag's contribution is scaled by selectivity log(N/df)/log(N) (df=1 → 1.0, ubiquitous → ~0.0) — scale, don't drop. Default off pending the A/B receipt; target set by the tagger-ablation Arm D (density-only relief reached recall@12 0.833 vs flat-tag 0.667). |
| `tag_df_cap` | `float` | `0.0` | #327 second iteration (2026-07-31): IDF *scaling* measured NULL on both beds — under RRF the flood is tier MEMBERSHIP, not score magnitude (flood-tied genes stay tied when scaled uniformly). This cap EXCLUDES a tag from Tier-1 when its df exceeds this fraction of the corpus (0.0 = off). Tag-side drop is not covered by the query- side "scale, don't drop" verdict — the tag is not query signal, it is index noise above this coverage. |
| `splade_df_cap_fraction` | `float` | `0.0` | 2026-08-03 ERB step-test fix: the tag_df_cap discipline applied to SPLADE query terms — drop terms whose posting-list df exceeds this fraction of the corpus before the postings join (one real query vector touched 5.06M posting rows at 829k genes; flood terms carry score mass but no discrimination). 0.0 = off. Needs the splade_term_df counters (auto-maintained on ingest; older beds are capless until backfilled). |
| `sema_boost_weight` | `float` | `2.0` | Issue #202: warm ΣĒMA boost (Tier 4 Mode A) weight — NEW knob; the additive literal was sim·2.0·scale and the tier previously had no weight knob at all (post-fusion additive under RRF, never fused). Default == old literal, so untouched configs are bit-identical. |
| `sema_cold_weight` | `float` | `3.0` | current sim·3.0 multiplier |
| `lex_anchor_weight` | `float` | `0.75` | idf coeff; reduced under BM25-dominant RRF |
| `harmonic_weight` | `float` | `1.0` | per-link weight; cap = 3.0 × this (3.0) |
| `harmonic_batching_enabled` | `bool` | `false` | #431: execute oversized harmonic pools using temporary candidate storage. Off until paired measurements on a populated link bed pass. |
| `entity_graph_weight` | `float` | `0.5` | per-row bonus; cap = 4.0 × this (2.0) |
| `dense_weight` | `float` | `1.0` | Stage 2 dense recall, RRF participant |
| `dense_additive_weight` | `float` | `4.0` | Tier-0 PR-3 (2026-05-16): additive-mode dense merge weight. Under fusion_mode == "additive" a dense hit's cosine is scaled by this before entering the gene_scores accumulator. BM25-comparable (tag_exact_weight is 3.0). Unused under RRF. Issue #203 (closed 2026-07-03): the real-query sweep (``benchmarks/sweep_dense_additive_weight.py``, n=100 ERB queries per bed) found recall@10 monotone INCREASING in this weight — erb10k 0.58 (w=0) → 0.64 (w=6), erb50k 0.47 → 0.56, medium 0.23 → 0.40 — with zero gold evictions at any weight. The #138 H10q gold-eviction fear did not reproduce on enterprise-class queries. 4.0 stands; the raise-to-6.0 decision is deferred to the #205 per-class retrieval profiles (w=6 may become the semantic-class value rather than a global default). ``0.0`` flips dense additively-off without disabling the dense write path or RRF participation. |
| `dense_additive_min_cosine` | `float` | `0.15` | Tier-0 review fix (2026-05-16): noise floor for the additive-mode dense merge. A dense hit whose cosine is below this does not contribute to gene_scores (it is still kept as a candidate with negligible weight). Consistent with the cold tier's 0.15 min_cosine; deliberately gentle so it removes only noise-grade hits. Unused under RRF. |
| `semantic_dense_additive_weight` | `float` | `16.0` | Semantic-wiring arm (2026-06-02; PRD docs/archive/prds/2026-06-02-semantic-wiring-arm.md). When query_type=="semantic" AND env CYMATIX_SEMANTIC_ARM=1, the per-shard dense term is scaled by semantic_dense_additive_weight (instead of dense_additive_weight) AND routing broadens to all healthy shards. The two fire together or not at all. Default-off (env unset) => byte-identical baseline; lexical/tag/SPLADE tiers are never touched (additive KEEP-BOTH). |
| `semantic_broaden_routing` | `bool` | `true` |  |
| `pki_weight` | `float` | `1.0` | PKI tier, RRF participant |
| `pki_enabled` | `bool` | `false` | Tier-0 read gate; False skips path_key_index entirely |
| `shard_fetch_multiplier` | `float` | `2.0` | ── Sharded-retrieval fetch depth + co-activation budget (#222/#223) ── These bind ONLY on the sharded read path (ShardRouter); blob mode never constructs a router, so they are inert there. Threaded to the router via open_read_source -> ShardedGenomeAdapter -> ShardRouter (mirrors semantic_broaden_routing). Defaults reproduce the dark-shipped env-knob behaviour byte-for-byte and keep the sharded merge identical to today. #222 per-shard fetch depth: the router fetches max_genes * multiplier candidates per shard before the cross-shard merge. multiplier=2.0 is the legacy flat 2× cut. scale_with_shards amplifies the multiplier by sqrt(n_shards) (clamped to 10×max_genes) so populous many-shard corpora oversample each shard deeply enough that a mid-shard gold survives to the merge. CYMATIX_SHARD_FETCH_FACTOR (int) overrides. |
| `shard_fetch_scale_with_shards` | `bool` | `false` |  |
| `coact_reserved_slots` | `int` | `0` | #223 co-activation reserved budget: reserve up to N of the final 2×max_genes output slots for newly graph-promoted (co-activated) docs so a link-discounted gold isn't truncated by lexical incumbents. 0 = legacy (no reservation). CYMATIX_SHARD_COACT_RESERVE (int) overrides. coact_link_boost is the discount a linked doc enters at (× its source doc's corrected score); 0.5 == the shipped constant. |
| `coact_link_boost` | `float` | `0.5` |  |
| `doc_type_boost_mode` | `str` | `"additive"` | ── #121 doc-type boost mode (#264) ─────────────────────────────── Router-only. Controls how the README/CLAUDE/INDEX summary-doc lift (#121) is applied on the cross-shard merge. DEFAULT-INERT: "additive" reproduces the shipped fixed ×DOC_TYPE_BOOST (1.15) post-multiply on the IDF-corrected score, byte-for-byte. The 1.15× multiplier was calibrated on additive/BM25-scale per-shard margins; production per-shard Genomes now score in RRF (fusion_mode="rrf"), which compresses intra-shard margins to ~1.6% so the fixed multiplier becomes decisive on nearly every candidate pair (#264). Two honest RRF-native alternatives, both bench-gated behind this knob: "off"  — skip the boost entirely (the flip case resolves because the unboosted impl file already out-ranks the README). "rank" — apply the boost as a rank-domain tier input to the cross-shard Fuser (#264 candidate b) instead of a magnitude multiply; final merge sorts primarily by the rank-fused score so a summary doc can only reorder genuine rank near-ties, never leapfrog a doc that dominates the shard ranks. Scale-free under both fusion modes. Inert on blob/single-shard paths (no ShardRouter constructed). |
| `authority_path_selectivity` | `bool` | `false` | #327: scale the +2.0 source-authority boost by how selective the matching query term is across source paths. Off = today's behaviour byte-for-byte, where a query naming the project boosts every gene in it equally (measured: "cymatix" matches 88% of dogfood paths). |
| `rerank_enabled` | `bool` | `true` | Master switch; true with model-free "coverage" rerank by default |
| `rerank_depth` | `int` | `50` | Candidates fed through the reranker before the pool is cut back to max_genes. Must be >= 1 (enforced in __post_init__) — rerank over zero candidates is a config error, not a silent no-op. |
| `rerank_model` | `str` | `"coverage"` | Model-free Rust/Python coverage rerank by default (no neural model loaded) |
| `rerank_cascade_depths` | `List[int]` | `[]` | EXPERIMENTAL opt-in cross-encoder depth cascade (retrieval/xenc_cascade.py). Empty list = off (the single-shot rerank_depth pass above, unchanged). e.g. [24, 50, 200]: score fused ranks 1-24, widen to 25-50 and then 51-200 only while the best score is below rerank_cascade_tau; the deepest depth replaces rerank_depth as the pool width. Ignored for rerank_model "coverage". |
| `rerank_cascade_tau` | `float` | `3.6` | In the scorer's own units: raw logits from the Rust rerank daemon (3.6 = the #607 harness value for bge-reranker-v2-m3), sigmoid probabilities from the in-process rerank_backend. |
| `rerank_pair_text` | `str` | `"summary"` | Pair text the cross-encoder scores: "summary" = summary [domains] (#341 form) or "query_window" = [source_id] + query-centred body snippet. |
| `filing_scope_enabled` | `bool` | `false` | Opt-in profile-specific parent-folder entity+period pre-filter for filing/tabular corpora (e.g. FinanceBench: 0.133 -> 0.327 r@12). Keep false for multi-folder email/chat/code corpora. |
| `long_query_fts5_min_terms` | `int` | `10` | Long-query SQLite FTS5 escape when Tantivy sidecar is active: queries with >= N BM25 terms read SQLite FTS5 (OR matching over genes_fts, whose text is source_id + tags + content; default unicode61 tokenizer, NOT Porter) instead of Tantivy. Default OFF since 2026-12-06: on the lean ERB 947k bed it fired on 452/470 queries and took p50 150 -> 3,119 ms (10 workers) for a net -3 delivered needles when off (+7/-10, 0.7319 -> 0.7255). Opt in per corpus if a paired receipt shows it pays. |
| `long_query_fts5_fallback` | `bool` | `false` |  |
| `tantivy_schema` | `str` | `"v2"` | Tantivy sidecar schema (native ABI 10). "v2" (default since 2026-12-07) = body_exact (unicode61) + body_stem (split + English Porter) + meta (gene_id + source_id path parts). "v1" = the legacy single body field. Read when a sidecar is BUILT (rebuild_sidecars / build_bm25_index); at query time the schema comes from the index itself, so an existing v1 sidecar keeps serving v1 until it is rebuilt. The three boosts weight the v2 fields at query time (0 drops a field) and are ignored by v1 sidecars. v1 -> v2 at e=1.0 s=0.35 m=0.5 (escape off): delivered +160/-42 over 7,039 needles on the 10-bed board (BASELINES 2026-12-07-tantivy-v2-board). Equal weights e=s=m=1.0 since the per-bed boost sweep on the same beds: delivered +122/-33 vs 0.35/0.5, no bed net-negative, lean ERB +9/-5; raw search latency unchanged (BASELINES 2026-12-07-tantivy-v2-boosts). Meta alone above 1.0 helps code/path beds but costs ERB (meta 2.0: -36). |
| `tantivy_exact_boost` | `float` | `1.0` |  |
| `tantivy_stem_boost` | `float` | `1.0` |  |
| `tantivy_meta_boost` | `float` | `1.0` |  |
| `rerank_enabled_by_class` | `Dict[str, bool]` | `{}` | Per-query-class override, same resolution contract as rerank_combinator_by_class above (see resolve_class_flag in retrieval/rerank_combinators.py): an explicit class key wins, else "default", else None (fall back to the global rerank_enabled). Empty map (the default) is a no-op — every class uses the global flag. Validated at load: an unknown class key or non-bool value is a hard config error (fail loud at load, not silently at query time). |
<!-- END GENERATED -->

`rerank_combinator` / `rerank_band_delta` / `rerank_tier_weight` are
the issue #255 post-fusion rerank combinator (PR-2, 2026-07-10): under
`fusion_mode == "rrf"` the four rerank classes (authority / sema_boost
/ party_attr / access_rate) combine with the fused RRF score via this
operator. Default `"additive"` is byte-identical to the shipped
fused+rerank_additive block so this knob ships inert; the alternatives
(`"fused_tier"`, `"eps_band"`, `"eps_band_coverage"`, `"off"`) are
bench-gated on the 50-needle beds — see
`docs/research/2026-07-09-scoring-combinator-exploration.md`. The valid
set is `retrieval/rerank_combinators.py::VALID_COMBINATORS` (single
source of truth; `rerank_combinator_by_class` values are validated at config
load, the global `rerank_combinator` in `KnowledgeStore.__init__`).
`semantic_dense_additive_weight` / `semantic_broaden_routing` are the
2026-06-02 semantic-wiring arm (env-gated, `CYMATIX_SEMANTIC_ARM=1`) —
see `docs/archive/prds/2026-06-02-semantic-wiring-arm.md`.
`dense_pool_floor_genes` (issue #214) is a graceful-degradation floor:
when the ANN threshold gate admits zero dense candidates due to
embedding-anisotropy mis-calibration, the top-N dense hits by cosine
are admitted into the pool anyway rather than starving the dense leg
entirely.

**Stage-3 RRF tier inventory (additive vs RRF participants).** Per
`docs/specs/2026-05-08-stage-3-rrf-fusion.md` §3, recall/discovery
tiers participate in RRF; re-rank/tiebreaker/policy boosts stay
additive on top of the fused score so the operator's "is this document
authoritative?" semantics survive unchanged. The split:

| Tier | RRF participant? | Weight knob |
|---|---|---|
| `pki` (path-key compound) | yes | `pki_weight` (gate: `pki_enabled`) |
| `filename_anchor` | yes | `filename_anchor_weight` (reused) |
| `tag_exact` | yes | `tag_exact_weight` |
| `tag_prefix` | yes | `tag_prefix_weight` |
| `fts5` | yes | `fts5_weight` |
| `splade` | yes | `splade_weight` |
| `sema_cold` | yes (only when fires) | `sema_cold_weight` |
| `lex_anchor` (IDF) | yes | `lex_anchor_weight` |
| `harmonic` | yes | `harmonic_weight` (additive cap = 3.0 × weight) |
| `sr` (Successor Repr.) | yes | `sr_weight` (reused) |
| `entity_graph` | yes | `entity_graph_weight` |
| `dense` (Stage 2) | yes | `dense_weight` |
| `sema_boost` (gate-only re-rank) | **no** — tiebreaker, applied AFTER RRF | `sema_boost_weight` (#202; additive/re-rank coefficient) |
| `authority_*` (source/domain/recency) | **no** — flat boost on existing pool | n/a |
| `party_attr` | **no** — flat additive AFTER RRF | n/a |
| `access_rate` | **no** — explicit tiebreaker AFTER RRF | n/a |

**Example.**

```toml
[retrieval]
# EXPERIMENTAL, off by default — Tier 5.5 Successor Representation:
# measured zero effect on retrieval outcomes; re-flip only with a fresh
# isolation receipt (#219 slice 5)
sr_enabled = false
sr_gamma = 0.85
sr_k_steps = 4
sr_weight = 1.5
sr_cap = 3.0
# EXPERIMENTAL, off by default — theta alternation: requires a TCM velocity
# input the default pipeline does not populate; never measured (#219 slice 5)
ray_trace_theta = false
theta_weight = 1.0
# EXPERIMENTAL, off by default — seeded co-activation edges: flipping starts
# evidence writes on every retrieval; never measured (#219 slice 5).
# seeded_edge_weight REMOVED — parsed but never read (the insertion weight
# is hardcoded in scripts/backfill_seeded_edges.py)
seeded_edges_enabled = false
# Tier 0.5 filename anchor
filename_anchor_enabled = true
filename_anchor_weight = 4.0
# BM25 shortlist
bm25_shortlist_enabled = true
bm25_shortlist_size = 50
bm25_prefilter_enabled = false
bm25_prefilter_size = 200
# #205 candidate-pool-depth (0 = auto = max_genes*4)
fts5_candidate_depth = 0
# Tier 5b entity graph (dark)
entity_graph_retrieval_enabled = false
# Stage 2 dense recall — opt-in (default off since 2026-08-15); this example enables it
dense_embedding_enabled = true
dense_embedding_dim = 1024
dense_model = "BAAI/bge-m3"           # #207 dense fast-follow (2026-07-10)
ann_similarity_threshold = 0.58       # recalibrated for dim=1024 (issue #139)
ann_threshold_min_genes = 1
ann_threshold_max_genes = 12
# Stage 4 threshold mode
ann_threshold_mode = "absolute"
ann_threshold_sigma_multiplier = 3.0
dense_pool_floor_genes = 8             # issue #214 graceful-degradation floor
dense_pool_size = 500
# Stage 3 RRF fusion (default "rrf" since 2026-07-06; "additive" = legacy)
fusion_mode = "rrf"
rrf_k = 20                            # graduated 60 → 20 2026-08-28 (wave-1 ranking-under-width)
# issue #255 post-fusion rerank combinator — default inert (byte-identical)
rerank_combinator = "additive"
# all five classes → eps_band since 2026-08-28 (wave-1 re-graduation)
rerank_combinator_by_class = { arithmetic = "eps_band", factual = "eps_band", procedural = "eps_band", multi_hop = "eps_band", default = "eps_band" }
rerank_band_delta = 0.05
rerank_tier_weight = 1.0
fts5_weight = 3.0
splade_weight = 3.5
tag_exact_weight = 3.0
tag_prefix_weight = 1.5
sema_boost_weight = 2.0
sema_cold_weight = 3.0
lex_anchor_weight = 1.5
harmonic_weight = 1.0
entity_graph_weight = 0.5
dense_weight = 1.0
dense_additive_weight = 4.0            # additive-mode only; unused under rrf
dense_additive_min_cosine = 0.15       # additive-mode only; unused under rrf
# Semantic-wiring arm (env-gated CYMATIX_SEMANTIC_ARM=1)
semantic_dense_additive_weight = 16.0
semantic_broaden_routing = true
pki_weight = 1.0
pki_enabled = false                    # default off since 2026-08-17 (#370)
```

**Migration notes.**

- `fusion_mode` default flipped `"additive"` → `"rrf"` on 2026-07-06
  (this is `v(N+1)` of the `docs/specs/2026-05-08-stage-3-rrf-fusion.md`
  §7 deprecation timeline; `v(N+2)` removes the additive code path).
  Set `fusion_mode = "additive"` explicitly to restore the legacy
  accumulator until then.
- Under `"rrf"` the abstain/TIGHT/FOCUSED gates run **ratio-only**
  (`pipeline/tier_logic.py` `skip_absolute_floors`) — the Stage-3 spec
  §9 transitional bypass — because the global hard-coded floors
  (`5.0` / `2.5`) were calibrated against additive scores and become
  unreachable post-RRF. For floor-driven gates under RRF score scales,
  use `[abstain].mode = "per_classifier"` with RRF-calibrated floors.
- `dense_embedding_dim` raised from 256 → 1024 in Stage 2. Existing
  256-d embeddings on disk continue to load via the codec guard
  (`bgem3_codec.py:53-54`), but new ingest writes 1024-d vectors. Stage 4
  recalibrates `ann_similarity_threshold` against the new dim.
- `ann_threshold_mode = "margin_over_random"` only takes effect after
  `scripts/calibrate_thresholds.py` has populated the
  `genome_calibration` table. Missing row → one-time WARN, fallback to
  `ann_similarity_threshold`.

**Cross-refs.** `cymatix_context/config.py:239-320`
(`RetrievalConfig`), `cymatix_context/fusion.py` (RRF `Fuser`),
`docs/specs/2026-05-08-stage-2-dense-recall.md`,
`docs/specs/2026-05-08-stage-3-rrf-fusion.md`,
`docs/specs/2026-05-08-stage-4-threshold-calibration.md`,
`scripts/calibrate_thresholds.py` (operator runbook for
margin-over-random calibration), `[abstain]` (Stage-4 floors that
replace the global hard-coded `5.0` / `2.5` constants).

---

## `[plr]`

**Purpose.** Stacked PLR (Pairwise Logistic Ranker) query-confidence
head. Attaches a `plr_confidence` log-odds signal to
`/context/packet` responses — predicted log-odds that the user will
re-query within 60s under the training discipline (cos(q_t, q_{t+1})
filter + 60s window). Higher = more likely to re-query = lower
confidence in the retrieval.

The current artifact is a **query-quality head**, not the per-(q, g)
ranker originally described in the spec. Document ranking stays on the
fuser (additive or RRF, see `[retrieval] fusion_mode`); this signal
only feeds the packet / router. See `cymatix_context/fusion_plr.py`
docstring and `docs/archive/FUTURE/STATISTICAL_FUSION.md` §C3 addendum
for the scope trade-off.

**Keys.**

<!-- BEGIN GENERATED: config-tables:plr -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` | default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) — bench-gated #74; soft-no-op without artifact |
| `model_path` | `str` | `"training/models/stacked_plr.joblib"` |  |
| `expected_sha256` | `str` | `""` | SHA256 of the artifact — when set, load refuses to proceed unless the file's digest matches. Empty string = trust the sidecar .sha256 next to the artifact (written by the trainer). Set a pinned hex digest in cymatix.toml if you want explicit operator-level pinning. Wired through the server's get_fuser call since #219 slice 5 — before that it was parsed but never passed, so a configured pin silently did nothing (only the sidecar path was live). |
| `high_risk_threshold` | `float` | `0.5` | Threshold the fuser's `prob_B` is compared against to emit a coarse "likely-to-re-query" boolean alongside the log-odds. 0.5 is the symmetric default; tune only with bench evidence. |
<!-- END GENERATED -->

**Example.**

```toml
[plr]
enabled = false
model_path = "training/models/stacked_plr.joblib"
expected_sha256 = ""
high_risk_threshold = 0.5
```

**Migration notes.** Train a fresh artifact with:

```bash
python scripts/pwpc/sprint3.py <windowed_export.json> \
    --save-model training/models/stacked_plr.joblib \
    --save-label-set best
```

**Cross-refs.** `cymatix_context/config.py:387-410` (`PLRConfig`),
`cymatix_context/fusion_plr.py` (consumer),
`docs/archive/FUTURE/STATISTICAL_FUSION.md` §C3.

---

## `[system_one]`

**Purpose.** EXPERIMENTAL, default off. Optional "System One" packet
judge: a hosted model that answers typed questions with calibrated
probabilities instead of generated text (TypeSafe's Jev is the reference
provider). When enabled, `/context/packet` responses gain an additive
`system_one` block:

```json
{"available": true, "model": "jev-1.14.0", "question_type": "fact_lookup",
 "answers_p": 0.93, "verdict": "know", "threshold": 0.5,
 "reranked": false, "calls": 2}
```

`answers_p` is the provider's probability that some item in the packet
states the answer. With `rerank_items = true` the block also carries
`items: [{gene_id, bucket, answers_p}]` and items inside `verified` and
`stale_risk` are reordered by `answers_p` (stable; never moved across
buckets, never dropped). The `delivery` block keeps the cymatix order.
The know/miss contract is never changed. Any provider failure soft-fails
to `{"available": false, "error": "..."}`.

**Privacy.** Enabling this sends the query and each item's text (capped
at `max_item_chars`) to `url`. The key is read from the environment
variable named by `api_key_env`; it is never read from TOML.

**Cost.** Two provider calls per packet, plus one per item with
`rerank_items`. Requests are paced at `min_interval_s` or more.

**Keys.**

<!-- BEGIN GENERATED: config-tables:system_one -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `false` | Master switch. Off = no provider calls and no `system_one` block. |
| `url` | `str` | `"https://api.typesafe.ai/v1/systemone"` | Provider endpoint taking POST {model, state, questions}. |
| `model` | `str` | `"jev-latest"` | Provider model id; the response's resolved version is echoed in the block. |
| `api_key_env` | `str` | `"TYPESAFE_API_KEY"` | Name of the environment variable holding the provider key (never the key). |
| `timeout_s` | `float` | `30.0` | Per-request HTTP timeout, seconds. |
| `min_interval_s` | `float` | `0.3` | Pacing floor between provider requests (conservative workload budget). |
| `know_threshold` | `float` | `0.5` | answers_p >= know_threshold -> verdict "know". 0.5 measured accuracy 0.80 on ERB 947k; 0.7 trades recall for precision (see the receipts). |
| `rerank_items` | `bool` | `false` | Per-item calls reorder items inside verified / stale_risk by answers_p. |
| `max_item_chars` | `int` | `8000` | Per-item text cap sent to the provider (Jev's per-question budget is ~150k chars across the packet). |
<!-- END GENERATED -->

**Example.**

```toml
[system_one]
enabled = true
rerank_items = true
know_threshold = 0.7   # precision over recall
```

**Cross-refs.** `cymatix_context/backends/system_one_backend.py`,
`cymatix_context/server/routes_context.py` (`/context/packet`),
`docs/benchmarks/2026-10-23-jev-system-one-packet-judge.md` (receipts).

---

## `[know]`

**Purpose.** Stage-6 KnowBlock confidence logistic. Maps four (Stage
6) or five (Stage 7) retrieval signals to a calibrated probability
that the `/context` retrieval is ground-truth correct:

```
z = b0
  + b1 * tanh(top_score / s_ref)
  + b2 * tanh(score_gap / g_ref)
  + b3 * (1.0 if lexical_dense_agree else 0.0)
  + b4 * coordinate_confidence
  + b5 * freshness_min                  # Stage 7 (NEW)
confidence = 1 / (1 + exp(-z))
```

When `confidence >= emit_floor`, a `KnowBlock` is emitted; otherwise
the decision falls through to `MissBlock(reason="sparse")` (or
`reason="stale"` under Stage 7's freshness gate).

These are SHIP-TIME defaults. Operator action post-merge:

```bash
python scripts/calibrate_know_confidence.py \
    --input results/located_n1000.jsonl \
    --out cymatix.toml
```

Calibration requires Stage 1 (bench axis split) to land first — it
produces the bench JSONL.

**Keys.**

<!-- BEGIN GENERATED: config-tables:know -->
| Key | Type | Default | Description |
|---|---|---|---|
| `emit_floor` | `float` | `0.55` | Probability floor below which no KnowBlock is emitted (falls through to MissBlock(reason="sparse")). |
| `s_ref` | `float` | `1.0` | tanh feature-scale references for top_score / score_gap. |
| `g_ref` | `float` | `0.5` |  |
| `betas` | `List[float]` | `[-2.0, 2.0, 1.5, 0.7, 1.8, 1.5]` | (b0, b1..b5) — intercept + 5 feature coefficients (Stage 7 added b5 for freshness_min). Malformed/odd-length lists soft-fail to defaults at load time so a bad calibration write can never break retrieval. |
| `calibrated_at` | `Optional[str]` | `None` | Written by scripts/calibrate_know_confidence.py; None = uncalibrated. |
| `calibrated_on_n` | `Optional[int]` | `None` |  |
| `stale_after_days` | `int` | `30` | Stage 4 (spec §9, issue #63): age in days after which the /context response flags ``calibration_stale``. |
| `neutral` | `Optional[List[float]]` | `None` | Issue #482: per-feature value (b1..b5 order, feature space) used when an input is unavailable — no dense lane, nothing delivered, freshness unknown; normally the calibration-set means. None = legacy: unavailable inputs contribute nothing. |
| `fitted_inputs` | `Optional[List[str]]` | `None` | Issue #482: the inputs available when the betas were fit (names from top_score, score_gap, lexical_dense_agree, coordinate_confidence, freshness_min). Inputs outside it, or that the enabled lanes cannot produce, count as unavailable, and /context warns calibration_profile_mismatch. None = fit profile not recorded. |
| `model` | `str` | `"legacy"` | Issue #482: which formula produces know confidence. "legacy" = the betas above. "lanes" = dense-free logistic over what every query has (score shape, coordinate_confidence, lane agreement; scoring/know_lanes.py) using lanes_intercept + lanes_betas. The gates before confidence (abstain, freshness, supersession) are the same either way. |
| `lanes_intercept` | `float` | `0.0` | Issue #482: intercept of the "lanes" model (written by scripts/fit_know_lanes.py). |
| `lanes_betas` | `Dict[str, float]` | `{}` | Issue #482: {feature name: beta} for the "lanes" model; names from scoring/know_lanes.FEATURE_NAMES, absent names weigh 0 (written by scripts/fit_know_lanes.py). |
| `lanes_platt_a` | `float` | `1.0` | Issue #482: per-store Platt rescale of the "lanes" logit, z' = a*z + b (written by scripts/calibrate_know_store.py from this store's own labelled queries). 1.0 / 0.0 = identity. |
| `lanes_platt_b` | `float` | `0.0` | Issue #482: per-store Platt offset for the "lanes" logit (see lanes_platt_a). |
| `lanes_ce_model` | `str` | `""` | Issue #482: HF cross-encoder whose fused top-1/top-2 scores feed the "lanes" model's ce_top1/ce_margin features (e.g. "cross-encoder/ms-marco-MiniLM-L-6-v2", scored through the shared rerank backend). "" = off: no CE call per query. Needs betas fit with scripts/fit_know_lanes.py --features ce. |
<!-- END GENERATED -->

`stale_after_days` (Stage 7, spec §9 / issue #63) is the age in days
after which the `/context` response flags `calibration_stale`.
`calibrated_at` / `calibrated_on_n` are written by
`scripts/calibrate_know_confidence.py` after a fresh calibration run —
`None` means the betas are still the SHIP-TIME defaults. The shipped
`cymatix.toml` today carries the 2026-07-06 real calibration fit (ECE
0.74 → 0.04 vs the code defaults above); see
`docs/benchmarks/2026-07-06-know-logistic-calibration.md`.

**Example (post-Stage-7 calibration).**

```toml
[know]
emit_floor = 0.55
s_ref = 1.0
g_ref = 0.5
betas = [-2.0, 2.0, 1.5, 0.7, 1.8, 1.5]   # [intercept, top, gap, agree, coord, freshness]
calibrated_at = "2026-05-08T18:30:00Z"
calibrated_on_n = 800
```

**Migration notes.** Pre-Stage-7 `[know]` blocks carry a 5-element
`betas` array (missing the freshness coefficient). The loader expects
6 entries (`1 + N_FEATURES = 1 + 5`) post-Stage-7; a mismatched length
logs a `WARNING` and falls back to the 6-element code default.
Operators upgrading from a pre-Stage-7 `cymatix.toml` should either
re-run `scripts/calibrate_know_confidence.py` to refresh `[know]`, or
manually append the Stage-7 default coefficient (`+1.5`) to the array.
The shipped `cymatix.toml` has carried a real 6-element calibration fit
since the 2026-07-06 rrf-default sweep.

**Cross-refs.** `cymatix_context/scoring/know_calibration.py` (pure-function
loader; soft-fails to defaults), `cymatix_context/context_packet.py`
(`KnowBlock` / `MissBlock` emit path),
`docs/specs/2026-05-08-stage-6-know-miss-blocks.md` §3, §11,
`docs/specs/2026-05-08-stage-7-freshness-gate.md` §10,
`scripts/calibrate_know_confidence.py` (operator runbook).

---

## `[mem_sync]`

**Purpose.** Auto-memory → cymatix sync. Every `.md` file in a watched
directory becomes a document; persona / agent attribution comes from
`CYMATIX_AGENT` / `CYMATIX_USER` env vars on the syncer process. See
`scripts/run_mem_sync.py`.

**Keys.**

| Key | Type | Default | Effect |
|---|---|---|---|
| `enabled` | bool | `false` | Master switch. Set `true` and run `scripts/run_mem_sync.py`. The shipped value (`cymatix.toml:349`). |
| `cymatix_url` | str | `"http://127.0.0.1:11437"` | Cymatix server URL — must match `[server] host:port` for the local case. The shipped value (`cymatix.toml:350`). |
| `sync_interval_s` | int | `60` | Poll cadence in seconds. Human-speed writes; cheap stat+hash check per file. The shipped value (`cymatix.toml:351`). |
| `agent_kind` | str | `"claude-code"` | Stamp written on every ingest; identifies the writer tool for downstream attribution. The shipped value (`cymatix.toml:352`). |
| `watch_dirs` | array<str> | `[]` | Directories to watch. `~` is expanded automatically. Empty by default for the public release — point this at your own memory/notes directories. |

**Example.**

```toml
[mem_sync]
enabled = false
cymatix_url = "http://127.0.0.1:11437"
sync_interval_s = 60
agent_kind = "claude-code"
# watch_dirs = ["~/.claude/projects/<your-project>/memory"]
watch_dirs = []
```

**Note.** This section is **not** parsed by
`cymatix_context/config.py` directly — it is consumed by the standalone
`scripts/run_mem_sync.py` syncer. The block lives in `cymatix.toml` for
single-source-of-truth co-location; the syncer reads its own copy.

**Cross-refs.** `scripts/run_mem_sync.py` (consumer).

---

## `[synonyms]`

**Purpose.** Lightweight synonym map for tags expansion. Query
keywords map to a list of synonym tags that the retrieval layer uses
to broaden tag-exact and tag-prefix matches. Edit-and-restart only —
read once at process start.

**Schema.**

Each entry is `<query keyword> = [<synonym>, <synonym>, ...]`. There
are no nested tables. The loader builds `cfg.synonym_map` as a
`Dict[str, List[str]]` (`cymatix_context/config.py:867-870`).

**Example (excerpt from the shipped file at `cymatix.toml:357-398`).**

```toml
[synonyms]
slow = ["performance", "latency", "bottleneck", "timeout", "lag"]
fast = ["performance", "speed", "optimization", "cache"]
cache = ["redis", "ttl", "invalidation", "cdn", "caching", "eviction"]
auth = ["jwt", "login", "security", "token", "session", "oauth"]
cymatix = ["genome", "ribosome", "codons", "splice", "chromatin", "promoter", "context compression"]
db = ["database", "sqlite", "postgres", "sql", "query", "schema"]
api = ["endpoint", "route", "rest", "http", "request", "response"]
test = ["pytest", "unittest", "mock", "assert", "coverage"]
deploy = ["docker", "kubernetes", "ci", "cd", "pipeline", "helm"]
config = ["settings", "toml", "env", "environment", "dotenv"]
# ... (full set in cymatix.toml)
```

**Operator note.** The synonym map is critical. If queries return "no
relevant context", the most common cause is that query keywords don't
map to the tags the ingestion layer assigned. Add a synonym
entry and restart.

**Cross-refs.** `cymatix_context/config.py:866-870` (loader),
`cymatix.toml:357-398` (full shipped map).

---

## `[abstain]`

**Purpose.** **NEW (Stage 4, 2026-05-08)** — per-classifier
confidence floors. When `mode = "global"` (default), the
`context_manager` retains the legacy hard-coded
`TIGHT_SCORE_FLOOR = 5.0` / `FOCUSED_SCORE_FLOOR = 2.5` /
`abstain = 2.5` constants — pre-Stage-4 behavior byte-for-byte. Flip
to `"per_classifier"` after running
`scripts/calibrate_thresholds.py` to consume the emitted
`[abstain.<cls>]` blocks.

`"per_classifier"` **REQUIRES** an `[abstain.default]` block — the
loader raises `ConfigError` otherwise (`cymatix_context/config.py:751-756`).
Other classes may be omitted; runtime falls back to
`[abstain.default]` via `AbstainConfig.floors_for(cls)`.

**Top-level keys.**

<!-- BEGIN GENERATED: config-tables:abstain -->
| Key | Type | Default | Description |
|---|---|---|---|
| `mode` | `str` | `"global"` |  |
| `ratio_threshold` | `float` | `1.8` | Issue #207 item 4: ABSTAIN ratio gate under additive fusion (legacy top/mean ratio). Prior literal ABSTAIN_RATIO_THRESHOLD=1.8 in pipeline/tier_logic.py. Additive-calibrated; exposing it does not recalibrate it (#287). |
| `ratio_threshold_rrf_norm` | `float` | `1.5` | Issue #207 item 4: ABSTAIN ratio gate under RRF fusion (baseline-subtracted norm ratio, issue #115). Prior literal ABSTAIN_RATIO_THRESHOLD_RRF_NORM=1.5 in pipeline/tier_logic.py. Under RRF the absolute floors are bypassed and this gate runs alone. |
<!-- END GENERATED -->

**Sub-tables.** `[abstain.factual]`, `[abstain.multi_hop]`,
`[abstain.arithmetic]`, `[abstain.procedural]`, `[abstain.default]`.
Each takes the same four keys (calibrated from `located_n1000.json`
score distributions per Stage-4 spec §4):

<!-- BEGIN GENERATED: config-tables:abstain.subtable -->
| Key | Type | Default | Description |
|---|---|---|---|
| `abstain_top` | `float` | `2.5` | p85 of MISS scores — anything strictly below this is abstain. |
| `focused_top` | `float` | `2.5` | p25 of HIT scores — at-or-above this enters FOCUSED tier (with ratio gate). |
| `tight_top` | `float` | `5.0` | p60 of HIT scores — at-or-above this enters TIGHT tier (with ratio gate). |
| `foveated_alpha` | `float` | `1.0` | Per-class foveated splice power-law exponent. Replaces ``budget.foveated_alpha`` when ``[abstain].mode = "per_classifier"``. |
<!-- END GENERATED -->

**Example (calibrated, post-`scripts/calibrate_thresholds.py`).**

```toml
[abstain]
mode = "per_classifier"

[abstain.factual]
abstain_top = 0.42
focused_top = 0.71
tight_top = 1.18
foveated_alpha = 1.4

[abstain.multi_hop]
abstain_top = 0.38
focused_top = 0.55
tight_top = 0.92
foveated_alpha = 0.6

[abstain.arithmetic]
abstain_top = 0.30
focused_top = 0.60
tight_top = 1.00
foveated_alpha = 1.6

[abstain.procedural]
abstain_top = 0.40
focused_top = 0.65
tight_top = 1.10
foveated_alpha = 0.9

[abstain.default]
abstain_top = 0.40
focused_top = 0.65
tight_top = 1.10
foveated_alpha = 1.0
```

**Migration notes.**

- `mode = "global"` preserves Stage-3 behavior byte-for-byte.
- Flipping to `"per_classifier"` requires `[abstain.default]`; other
  classes are optional (fall back to default).
- Calibration percentiles are asymmetric by design: `abstain_top` is
  the upper tail of misses (recall-biased) while `tight_top` is the
  lower-middle of hits (precision-biased). See Stage-4 spec §4 for
  the rationale.
- Acceptance criterion (Stage-4 spec §11): per-classifier abstain
  rate on factual queries ≤ 5% (current implicit ~95% — `5.0` floor
  unreachable post-RRF).

**Cross-refs.** `cymatix_context/config.py:323-373` (`AbstainConfig`,
`AbstainClassFloors`, `floors_for`),
`docs/specs/2026-05-08-stage-4-threshold-calibration.md` §4 + §6,
`scripts/calibrate_thresholds.py` (operator runbook —
emits `[abstain.<cls>]` blocks from a `located_n1000.jsonl` bench
run), `[budget] foveated_alpha` (overridden when
`mode = "per_classifier"`),
`[retrieval] fusion_mode` (RRF requires per-class floors per
Stage-3 spec §9 transitional bypass).

---

## `[vault]` (commented-out template)

**Purpose.** Obsidian-style vault export for operators. v1 ships as a
read-only export plus diagnostic `/context` traces; curation / inbox
arrive in v1.1. Off by default; the entire block is commented out in
the shipped `cymatix.toml`.

**Keys.**

<!-- BEGIN GENERATED: config-tables:vault -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `false` |  |
| `path` | `str` | `"~/.cymatix/vault"` |  |
| `party_id` | `str` | `""` | empty = use server's primary party |
| `fan_out_threshold` | `int` | `5000` |  |
| `redact_body` | `bool` | `false` |  |
| `stale_threshold` | `float` | `0.5` |  |
<!-- END GENERATED -->

**`[vault.traces]` sub-table.**

<!-- BEGIN GENERATED: config-tables:vault.traces -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` |  |
| `retention_hours` | `int` | `48` |  |
| `max_retention_hours_hard` | `int` | `720` | 30 days; 0 disables |
| `max_count` | `int` | `10000` | v1.1: not yet enforced |
| `rollup_enabled` | `bool` | `true` |  |
| `rollup_shard` | `str` | `"hour"` | "hour" \| "daily" |
| `prune_interval_minutes` | `int` | `60` |  |
| `trigger_only` | `bool` | `false` | v1.1: not yet enforced |
<!-- END GENERATED -->

**Example (uncomment to enable).**

```toml
[vault]
enabled = false
path = "~/.cymatix/vault"
fan_out_threshold = 5000
redact_body = false
stale_threshold = 0.5

[vault.traces]
enabled = true
retention_hours = 48
max_retention_hours_hard = 720
max_count = 10000
rollup_enabled = true
rollup_shard = "hour"
prune_interval_minutes = 60
trigger_only = false
```

**Cross-refs.** `cymatix_context/config.py:452-476` (`VaultConfig`,
`VaultTracesConfig`), `cymatix.toml:399-419` (commented template).

---

## `[encoder_daemon]`

**Purpose.** Fork 1 slice 1 (`docs/design/2026-08-05-fork1-slice1-contract.md`):
an optional shared process (`cymatix_context.encoder_daemon`) that owns one
BGE-M3 + SPLADE + SEMA load behind localhost HTTP, so the dense, SPLADE, and
SEMA seams in `cymatix_context/backends/` can encode through it instead of
each holding their own weights. `url` empty (the default, and not present in
the shipped `cymatix.toml`) means "off": every seam runs in-process exactly
as before, so byte-identical-when-off holds for free. Set `url` (or export
`CYMATIX_ENCODER_URL`, which wins over the TOML value) to point at a running
daemon, e.g. `"http://127.0.0.1:11440"` (the daemon's default port; 11439 is
`[server] bench_port` — the two must not collide, see issue #376). Timeouts,
the micro-batch window,
and the circuit-breaker retry cooldown are env-tunable constants in
`encoder_client.py` for this slice, not config surface.

**Keys.**

<!-- BEGIN GENERATED: config-tables:encoder_daemon -->
| Key | Type | Default | Description |
|---|---|---|---|
| `url` | `str` | `""` |  |
<!-- END GENERATED -->

**Example.**

```toml
[encoder_daemon]
url = "http://127.0.0.1:11440"
```

**Cross-refs.** `cymatix_context/config.py` (`EncoderDaemonConfig`),
`cymatix_context/backends/encoder_client.py` (`active_url`, `configure`),
`cymatix_context/encoder_daemon.py` (`create_encoder_app`, `main`).

---

## `[sync]`

**Purpose.** Keep the knowledge store in step with folders you are editing,
so docs and code don't go stale while you work. A background pass inside the
server, every `interval_s`:

- ingests new files;
- re-ingests changed files and tombstones the chunks the change made stale;
- tombstones the chunks of deleted files.

Before this, every ingest path (`cymatix ingest`, `/ingest`, `mem_sync`)
left the old version of a changed file live beside the new one.

Tombstones are soft (`compress_to_heterochromatin`): hot-tier retrieval
stops returning the chunk, but the row and everything that references it
are kept. A file that is only touched (same sha256) is not re-ingested.
Tracking state lives in the store's own `sync_tracked` table, so it moves
with the database. A `sync_lock` lease lets only one process sync a given
store.

**Guards.**

- A root that is missing at pass time is skipped, never read as "every
  file deleted".
- If more than `max_delete_fraction` of a root's tracked files (and at
  least two) vanish in one pass, nothing in that root is touched and
  `/sync/status` counts a guard trip. Confirm a real bulk delete with
  `POST /sync/rescan` and body `{"allow_mass_delete": true}`.
- `max_files_per_pass` caps ingest work per pass, so a cold start over a
  large tree spreads across passes (`pending` in the report).

**Surface.** `GET /sync/status` (roots, tracked count, missing roots, guard
trips, last pass report); `POST /sync/rescan` runs a pass now (admin-token
gated when `[server] admin_token` is set); counter
`cymatix_sync_events_total{event=...}`.

**Overlap with `[mem_sync]`.** `mem_sync` is the older, separate daemon for
flat folders of `.md` memory files. `[sync]` supersedes it for repo
folders; both can run, but don't point both at the same folder.

**Keys.**

<!-- BEGIN GENERATED: config-tables:sync -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `false` | Opt-in. Off = no worker, no tracking table writes; /sync/status reports {"enabled": false}. |
| `roots` | `List[str]` | `[]` | Folders to track, walked recursively. Relative paths resolve against the server's working directory. A root that is missing at pass time is skipped (never read as "everything deleted"). |
| `include` | `List[str]` | `[".txt", ".md", ".rst", ".py", ".ts", ".js", ".json", ".toml", ".yml", ".yaml"]` | File extensions to track (same default set as `cymatix ingest`). Code extensions are ingested with content_type="code". |
| `exclude` | `List[str]` | `[".git", "node_modules", ".venv", "venv", "__pycache__", "genomes", ".claude", "dist", "build"]` | Directory names skipped anywhere under a root. |
| `interval_s` | `float` | `30.0` | Seconds between passes. POST /sync/rescan runs one immediately. |
| `max_delete_fraction` | `float` | `0.2` | Mass-delete guard: if more than this fraction of tracked files vanish in one pass, the pass tombstones nothing and records a guard trip (unmounted drive, typo'd root). |
| `max_files_per_pass` | `int` | `200` | Ingest budget per pass (new + changed files); the rest wait for the next pass. Throttles cold starts. |
| `max_file_bytes` | `int` | `2000000` | Files larger than this are skipped (counted in `skipped`). |
<!-- END GENERATED -->

**Example.**

```toml
[sync]
enabled = true
roots = ["F:/Projects/cymatix-context/docs", "F:/Projects/cymatix-context/cymatix_context"]
interval_s = 30
```

**Cross-refs.** `cymatix_context/sync/worker.py` (`SyncWorker`),
`cymatix_context/sync/tracker.py`, `cymatix_context/server/routes_sync.py`,
`KnowledgeStore.tombstone_genes`.

---

## `[plugins]`

**Purpose.** Optional add-ons. Installed packages advertise a plugin through
the `cymatix.plugins` entry-point group (the value is a zero-argument factory
returning the plugin object). A plugin can contribute CLI commands, services,
routes, panels and menu items. Core is fully functional with none installed;
`cymatix plugins list` shows what was discovered and each plugin's status
(`loaded`, `skipped` or `disabled`, with the reason).

A plugin whose `requires_core` specifier does not match the running version is
skipped. An exception in a plugin hook is logged and disables that plugin for
the process; it never affects core.

**Keys.**

<!-- BEGIN GENERATED: config-tables:plugins -->
| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` | False = no discovery at all; nothing is imported. |
| `disabled` | `List[str]` | `[]` | Plugin names to skip (reported as skipped, never imported past discovery). |
| `dir` | `str` | `""` | Plugin directory override. "" = <user data dir>/cymatix/plugins. |
<!-- END GENERATED -->

**Example.**

```toml
[plugins]
disabled = ["some-addon"]
```

---

## `[[lanes]]`

**Purpose.** Extra cymatix instances the launcher (`cymatix-launcher`)
supervises, each on its own port against its own knowledge store. One
server process serves exactly one store, so serving several stores at once
means one lane per store. Chats pick a lane by pointing their MCP host's
`CYMATIX_MCP_URL` at that lane's port.

Two lanes are synthesized rather than declared:

- `stable`: the primary lane, always present, from `[server] port` (or the
  launcher's `--cymatix-port`) and `[genome] path`. The name is reserved.
- `bench`: from `[server] bench_enabled` / `bench_port` /
  `bench_genome_path` (or `--bench`). A declared lane named `bench`
  replaces it.

The launcher rejects the whole lane set at startup if two lanes share a
name, a port, or a knowledge-store directory, or if a lane takes a reserved
port (11438 launcher UI, 11440 encoder daemon, 8787 Headroom). Each child
gets `CYMATIX_LANE`, `CYMATIX_SERVER_PORT` and an absolute
`CYMATIX_GENOME_PATH`; `engine_path` adds `PYTHONPATH` and sets its working
directory, and `config_path` adds `CYMATIX_CONFIG`.

A staging lane that serves a different engine build (for example a git
worktree) must not point at another lane's live store. Set
`genome_source = "snapshot:<lane>"` instead: the launcher copies that lane's
store into `genome_path` with SQLite's online backup API (consistent, safe
while the source is running) the first time the lane starts, and again on
the dashboard's "Refresh snapshot" button
(`POST /api/control/lanes/<name>/snapshot`, which stops the lane, re-copies
and restarts it). Then `cymatix compare --lanes stable,staging` diffs the
two engines on the same data.

**Keys** (per entry).

<!-- BEGIN GENERATED: config-tables:lanes -->
| Key | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | *(required)* | Lane id: lowercase letters, digits, "-" / "_". Names the child's log/state files and its CYMATIX_LANE env. "stable" is reserved for the primary lane; declaring "bench" replaces the lane synthesized from [server] bench_*. |
| `port` | `int` | *(required)* | HTTP port for this lane's server. Must be unique across lanes and not 11438 (launcher UI), 11440 (encoder daemon, #376) or 8787 (Headroom). |
| `genome_path` | `str` | *(required)* | Knowledge store for this lane. Must sit in its own directory (metrics.json is written next to the genome). Relative paths resolve against the launcher's working directory, then are passed to the child as an absolute CYMATIX_GENOME_PATH. |
| `role` | `str` | `"custom"` | Informational: "stable" / "bench" / "staging" / "custom". Shown on the dashboard; no behavior is keyed on it. |
| `python_executable` | `str` | `""` | Interpreter for this lane's child. "" = the launcher's own interpreter. Point at another venv to serve a different engine build. |
| `engine_path` | `str` | `""` | Optional source tree (e.g. a git worktree) to serve instead of the installed package: prepended to the child's PYTHONPATH and used as its working directory. "" = installed package. |
| `config_path` | `str` | `""` | Optional cymatix.toml for this lane (exported as CYMATIX_CONFIG). "" = the child reads cymatix.toml from its working directory. |
| `autostart` | `bool` | `true` | Start this lane when the launcher starts (ignored under --no-autostart). |
| `genome_source` | `str` | `""` | "snapshot:<lane>" = serve a consistent copy of that lane's store (SQLite backup API), taken when genome_path does not exist yet and on POST /api/control/lanes/<name>/snapshot. Use it for staging engines so a newer build never writes to another lane's live store. "" = genome_path is used as-is. |
<!-- END GENERATED -->

**Example.**

```toml
[[lanes]]
name = "staging"
role = "staging"
port = 11441
genome_path = "genomes/staging/genome.db"
engine_path = "F:/Projects/cymatix-context/.claude/worktrees/my-branch"
genome_source = "snapshot:stable"
autostart = false
```

**Cross-refs.** `cymatix_context/config.py` (`LaneConfig`),
`cymatix_context/lanes.py` (`resolve_lanes`, `validate_lanes`, `lane_env`),
`cymatix_context/launcher/app.py` (`main`).

---

# Configuration loading order

`cymatix_context.config.load_config()` resolves configuration in this
priority order (highest priority wins):

1. **Per-call request fields.** Endpoint-specific overrides on the
   request body (e.g., `caller_model_class` on `/context`,
   `include_cold` on `/context`, `pool_size` on the dense recall
   path). Per-call overrides do not mutate the loaded `CymatixConfig`.
2. **Process-level environment variables.** A defined set of `CYMATIX_*`
   env vars override loaded values:
   - `CYMATIX_CONFIG` — path to the TOML file (defaults to
     `cymatix.toml`). Read in
     `cymatix_context/config.py:520-521`.
   - `CYMATIX_STORE_PATH` — canonical alias; overrides `[genome] path` after
     the TOML load. Legacy `CYMATIX_GENOME_PATH` also works; if both are set,
     `CYMATIX_GENOME_PATH` wins with a warning. Read in
     `cymatix_context/config.py:611-612`.
   - `CYMATIX_SERVER_UPSTREAM` — overrides `[server] upstream`. Read in
     `cymatix_context/config.py:616-617`.
   - `CYMATIX_SERVER_UPSTREAM_TIMEOUT` — overrides `[server]
     upstream_timeout` (float, ignored on parse error with a
     `WARNING`). Read in `cymatix_context/config.py:618-625`.
   - `CYMATIX_DEVICE` — one-shot device pin. Consumed by
     `hardware.init_from_config()`, not the TOML loader directly.
   - `CYMATIX_PARTY_ID` — preferred override for `[session]
     default_party_id` (consumed by request-handling code, not the
     loader).
   - `CYMATIX_USE_SHARDS` — sharded vs monolithic knowledge store routing.
   - `CYMATIX_FILENAME_ANCHOR_ENABLED` — one-shot override for
     `[retrieval] filename_anchor_enabled`.
   - `CYMATIX_ABSTAIN_DISABLE` — one-shot override for `[budget]
     abstain_enabled`.
3. **TOML file values.** `cymatix.toml` (or the path in `CYMATIX_CONFIG`).
   Loaded once at process start.
4. **Dataclass defaults.** Every field in `cymatix_context/config.py`
   has a typed default. Returned as-is when no file is present
   (`cymatix_context/config.py:524-526`).

The loader is **soft-fail** on every section: malformed TOML, unknown
keys (`_warn_unknown` in `cymatix_context/config.py:500-512`), or
malformed values fall back to the dataclass default with a
`log.warning`. The single hard-fail is `[abstain].mode =
"per_classifier"` without an `[abstain.default]` block, which raises
`ConfigError` (`cymatix_context/config.py:751-756`).

---

# Hot-reload semantics

**Restart-required.** Most sections are read **once** at process
start. Changes take effect only after restarting the cymatix-context
process:

- `[ribosome]`, `[hardware]`, `[server]`, `[genome]`, `[ingestion]`,
  `[cymatics]`, `[classifier]`, `[plr]`, `[abstain]`, `[mem_sync]`,
  `[synonyms]`, `[vault]`, `[headroom]`.
- `[budget]` token caps and `[retrieval]` weights / mode (loaded once
  into `RetrievalConfig`; not mutated at runtime).
- `[session]` synthetic-session window.

**Hot-reloaded (per-call).** Some knobs are read on each request:

- `[budget] foveated_alpha`, `[budget] foveated_c_min`,
  `[budget] foveated_base_chars` — consulted per `/context` call by
  the foveated splice scheduler (subject to per-classifier overrides
  from `[abstain]` at query time).
- `[retrieval] ann_threshold_mode` — checked per
  `query_genes_ann` invocation; the runtime then either reads the
  legacy `ann_similarity_threshold` (absolute mode) or queries the
  `genome_calibration` table (margin-over-random mode).
- `[retrieval] fusion_mode` — checked per `query_genes` invocation
  (`fusion_mode == "rrf"` selects the `Fuser` branch; otherwise the
  legacy additive accumulator).

**Hot-reloaded via `/admin/refresh`.** The retrieval-layer cache
invalidation surface:

- The `[retrieval]` knobs that are cached at startup (e.g., the
  `_dense_pool_size` instance attribute) refresh when the
  retrieval layer reloads.
- The `genome_calibration` row consumed by `ann_threshold_mode =
  "margin_over_random"` is read on first `/context` after process
  start, then cached. **Persistence-manager rotation invalidates the
  cache** (`cymatix_context/genome.py` `_effective_ann_threshold` —
  Stage-4 spec §8).

**`[know]` hot-reload.** The `[know]` block is **hot-reloaded** via
the pure-function loader in `cymatix_context/scoring/know_calibration.py`. The
calibration table is read on first `/context` after process start and
cached thereafter; subsequent edits to `[know]` require a
`/admin/refresh` (or process restart) to invalidate the cache. The
loader is fail-soft: a missing file, missing `[know]` table, or
malformed entries log a `WARNING` and return defaults — KnowBlock
emission continues at the SHIP-TIME operating point until calibration
runs.

**Operator note.** When in doubt, restart. Hot-reload paths exist for
the highest-churn knobs (`fusion_mode`, `ann_threshold_mode`,
`[know]`) but the rest of the surface is start-once.

---

# Default `cymatix.toml`

The full current `cymatix.toml` as of 2026-05-10 (post-7-stage merge),
provided as a copy-paste baseline for new operators. Cross-reference
the per-section tables above for key-by-key behavior.

```toml
# ──────────────────────────────────────────────────────────────────────
# [ribosome] — OPTIONAL ENRICHMENT LAYER. Off the hot path.
#
# The 12-tier retrieval pipeline and /context path are LLM-free today.
# MiniLM (SEMA) and DeBERTa (rerank/splice, when enabled) are encoders/
# classifiers, not generators. Context assembly is pure Python.
#
# The ribosome is only consulted when a ribosome op is EXPLICITLY
# invoked — ingest-time `pack()`, background `replicate()`, or the
# (default-off) Step 0 query intent expansion. Leave this section
# alone and /context never touches an LLM.
#
# Think of it as a "subconscious" layer: reflective re-processing
# during idle, tighter complements, cross-document pattern noticing
# with a larger model — separate subsystem against the same knowledge
# store, not a
# dependency of the retrieval loop. Partner/vendor eval hook too —
# Anthropic / Google / etc. can plug a hosted compression model into
# this seam without forking.
# ──────────────────────────────────────────────────────────────────────
[ribosome]
enabled = false                        # Explicit opt-in. Disabled/legacy ribosome config is ignored unless you turn this on.
backend = "ollama"                      # Legacy/default placeholder. Only "litellm" and "deberta" are honored when enabled=true.
model = "gemma4:e2b"                    # Ollama model for pack + replicate (light, ~2GB VRAM)
base_url = "http://localhost:11434"
timeout = 120                            # Increased for bulk ingestion
keep_alive = "30m"                      # keep Ollama model loaded
warmup = false                          # pre-load Ollama model on server start (disabled for N=1000 bench — qwen3:4b holds VRAM)
query_expansion_enabled = false         # Step 0 LLM query-intent expansion. false = strictly LLM-free /context (the 12 retrieval tiers never need this). Flip on for an extra 2-3pp on ambiguous queries at the cost of one ribosome call per request.
# Sub-query decomposition — decomposes broad queries into 3 point-fact sub-queries.
# Only fires for multi_hop/default classifier class. Requires query_expansion_enabled = true.
query_decomposition_enabled = false

# Cloud-backend opt-in — keep commented so local stays default.
# Useful for partner/vendor eval (Anthropic, Google, etc.) plugging a
# hosted compression/extraction model into the ribosome seam without
# forking, or for freeing the local GPU during heavy bench runs.
# backend = "claude"
# claude_model = "claude-haiku-4-5-20251001"   # haiku = cost-effective bulk; swap to claude-sonnet-4-6 for higher resolution
# claude_base_url = ""                          # "" = direct Anthropic API; set to a proxy URL (e.g. http://127.0.0.1:8787) to route through a gateway
# litellm_model = "ollama/gemma4:e2b"           # LiteLLM model string — only used when backend = "litellm"

[hardware]
# Device picker. "auto" picks best-available (cuda -> rocm -> mps -> cpu).
# Explicit values fall back loudly to CPU on probe failure; cymatix never
# blocks on hardware mismatch -- see /health for fallback state.
# Override one-shot via CYMATIX_DEVICE=cpu env var.
device = "auto"        # auto | cuda | rocm | mps | cpu

# Batch-size policy. "auto" consults the VRAM/RAM-aware table in
# cymatix_context/hardware.py. Override per model when tuning:
#   batch_sizes = { rerank = 16, splice = 32, splade = 8, nli = 8 }
batch_sizes = "auto"

# Soft-warn threshold. Below this, /health returns a "low_vram" hint and
# the tray surfaces a one-time balloon. Set to 0 to disable.
low_vram_threshold_gb = 4.0

[budget]
ribosome_tokens = 3000                  # fixed decoder prompt
expression_tokens = 12000               # 1:10 ratio at 128K = ~12.8K total context budget
max_genes_per_turn = 12
max_fingerprints_per_turn = 40          # navigation-first fingerprint payload cap (final returned count, not frontier width)
splice_aggressiveness = 0.3             # 0=keep all, 1=ruthless trim (lower preserves more literal detail)
decoder_mode = "condensed"              # "full"|"condensed"|"minimal"|"none" (none saves ~750 tokens for API models)
# Sprint 1 legibility pack (AI-consumer roadmap): emit one metadata line
# per gene in expressed_context — fired tiers, confidence marker, short
# gene_id, raw→compressed chars. See cymatix_context/legibility.py + docs/
# FUTURE/AI_CONSUMER_ROADMAP_2026-04-14.md. Flip to false to restore
# plain-dividers format for bench A/B.
legibility_enabled = true
# Sprint 2 session working-set register (AI-consumer roadmap): track
# genes delivered per session so re-retrievals elide repeats with a
# pointer stub. Enabled 2026-04-19 — MVP writes to session_delivery_log
# on every /context call (synthetic session_id fallback covers callers
# that don't supply one). Set to false to restore pre-MVP dark behavior.
# See cymatix_context/session_delivery.py.
session_delivery_enabled = true
# Confidence-gated context attachment (ABSTAIN tier). When true (default),
# build_context returns a marker-only ContextWindow when post-refinement
# retrieval is weak on BOTH absolute score (top_score < 2.5) AND ratio
# (top_score/mean < 1.8) — the negative space of the TIGHT and FOCUSED
# tiers. Goal: skip the 12K-token BROAD fallback on queries where cymatix
# can't help, so the small model answers from weights instead of digesting
# irrelevant noise. Set to false to restore the legacy always-inject
# behavior (BROAD takes the negative space). CYMATIX_ABSTAIN_DISABLE=1 env
# var forces off without redeploy. See docs/specs/2026-05-02-abstain-tier-design.md.
abstain_enabled = true
# Foveated-splice (BROAD tier only). When True, the BROAD branch of the
# dynamic-budget tier replaces uniform per-gene compression with a rank-
# scaled power-law schedule and reverses the assembly order so the top-
# ranked gene lands immediately before the user query. Off by default for
# the measurement period — see docs/specs/2026-05-03-foveated-splice-
# design.md §6.3.
foveated_enabled = false

# Power-law exponent: c_i = max(c_min, c_max · i^(-α)). α=0.5 = gentle
# decay, α=1.0 (default) = harmonic-ish, α=2.0 = aggressive top-bias.
# Bench Phase 2 sweeps {0.5, 1.0, 2.0}; ship the winner.
foveated_alpha = 1.0

# Rank-N (bottom of BROAD) compression floor. Each gene's effective char
# cap = max(foveated_c_min · base, c_i · base) where c_i = c_max · i^(-α).
foveated_c_min = 0.15

# Per-gene char-budget multiplier. target_chars per gene = int(c_i · base).
# Default 1000 matches current uniform Step 4 behavior at c_i = 1.0.
foveated_base_chars = 1000

[session]
# CWoLa session / party fallback. Prior to 2026-04-13 the /context endpoint
# passed NULL to cwola.log_query when clients didn't supply session_id or
# party_id — which caused sweep_buckets to treat every row as Bucket A
# (no re-query detectable without a session), making CWoLa training
# impossible. See cwola.py + STATISTICAL_FUSION.md §C2.
# Default party_id for CWoLa / session attribution when no env var or header is set.
# Operators: set CYMATIX_PARTY_ID in your environment (preferred) or change this value.
default_party_id = "default"            # Attribution fallback when the request omits party_id
synthetic_session_window_s = 300        # 5 min — same-IP requests within this window group into one session
synthetic_session_enabled = true        # Flip to false to restore prior NULL-session behavior (not recommended)

[genome]
# 2026-04-16: swapped to fresh-rebuild clean genome. Old paths archived:
# F:/Projects/cymatix-context/genome.db   — old master (pre-rebuild)
# C:/cymatix-cache/genome.db              — old replica (had backfill)
# New genomes/ folder is the phase-2 sharding root. main/ is v1's only
# shard; future shards land as genomes/reference/, genomes/agent/, etc.
path = "genomes/main/genome.db"
compact_interval = 3600                 # seconds between source-change checks (hourly)
cold_start_threshold = 10               # genes needed before history stripping kicks in (Fix 3)
# Replicas disabled during phase-1 cutover. Will re-enable alongside
# the shard router in phase 2 (sharding changes the replication shape).
replicas = []
replica_sync_interval = 100             # sync replicas every N inserts
# No time-based decay. Genes never expire.
# Compaction only detects source file changes (mtime vs last_accessed).
# Irrelevant data is handled by splice (intron/exon) at expression time.

[server]
host = "127.0.0.1"
port = 11437
upstream = "http://localhost:11434"     # Ollama
# upstream_timeout = 180                # Default in config.py is 180s. Raise to 240+ for very slow models or large prompts; lower if you want fail-fast.

# ── [headroom] — OPTIONAL PROXY LIFECYCLE (launcher only). ─────────────
# Headroom (https://github.com/chopratejas/headroom) is a separate
# process serving a compression proxy + dashboard at
# http://{host}:{port}/dashboard. The launcher can spawn it as a child
# at boot (autostart=true) and surface it in the tray menu.
#
# When ``enabled=true`` the launcher:
#   1. Adopts an existing headroom proxy if one is already listening on
#      ``port`` — no duplicate spawn, and adopted process survives
#      launcher Quit.
#   2. Otherwise spawns a fresh headroom child (``autostart=true`` default).
# the tray gains "Open Headroom Dashboard" + Start/Restart/Stop
# Headroom menu items.
# Requires: pip install "cymatix-context[codec]" (pulls headroom-ai[proxy])
[headroom]
enabled = true                          # Master switch; true = tray wires Headroom and adopts/spawns it on launch
autostart = true                        # When enabled: adopt if running, spawn if not. Set false for menu-only mode.
host = "127.0.0.1"
port = 8787                             # Default headroom proxy port
mode = "token"                          # "token" (compression-first) | "cache" (prefix-cache-stable)
dashboard_path = "/dashboard"           # Appended to http://{host}:{port} for the tray menu link

[ingestion]
backend = "cpu"                         # "ollama" (LLM, slow) | "cpu" (spaCy+regex, fast) | "hybrid"
splade_enabled = true                   # Phase 2: SPLADE sparse expansion at index time
rerank_model = "cross-encoder/ms-marco-MiniLM-L-6-v2"
rerank_enabled = false                  # Phase 3: enable pretrained cross-encoder reranking
entity_graph = true                     # Phase 5: entity-based co-activation links
entity_autolink_hub_cutoff = 200        # posting-count hub cutoff for auto-linking (#411 flip); 0 = off = legacy
dense_passage_char_cap = 2000           # #207 dense fast-follow (2026-07-10): BGE-M3 passage char cap; must match [retrieval] dense_model's codec on all 3 encode paths

[context]
# Cold-tier retrieval (C.2 of B->C, 2026-04-10)
# Heterochromatin-tier genes are demoted by the density gate but their
# content is preserved (C.1). When this fallthrough fires, /context
# consults cold-tier genes via SEMA cosine similarity in 20-dim space.
# Per-request override: `include_cold: true` on the /context body.
# min_cosine too high (e.g. 0.25) means cold-tier returns nothing on
# real NIAH queries. 0.15 is calibrated to surface matches in the noise floor.
cold_tier_enabled = false               # master opt-in
cold_tier_min_hot_genes = 0             # fall through when hot returns <= this many genes (0 = only on empty)
cold_tier_k = 3                         # max cold-tier genes per query
cold_tier_min_cosine = 0.15             # SEMA cosine floor (sparse 20-dim — see comment above)
fingerprint_mode_profile = "balanced"   # "fast" | "balanced" | "quality" for POST /fingerprint and /debug/preview

[cymatics]
enabled = true                          # Blended as bonus (0.5 max), not used to re-sort
# peak_width = 1.55                     # #357: optional explicit override; unset (default) derives from [budget] splice_aggressiveness (1.55 at shipped 0.3)
harmonic_links = true                   # Compute weighted co-activation edges between expressed genes
distance_metric = "cosine"              # "cosine" (weighted dot) | "w1" (Werman 1986 circular Wasserstein-1; Singh 2020 CMD)

[classifier]
# Upstream rule-based query classifier / injection router.
# When enabled, contributes a decoder-mode hint and an assembly-stage
# gene-count cap to build_context(). See
# docs/specs/2026-04-29-query-classifier-injection-router-design.md.
enabled = true

[retrieval]
# EXPERIMENTAL, off by default — Tier 5.5 Successor Representation
# (Stachenfeld 2017). γ-discounted future-occupancy boost over the
# co-activation graph. Lazy. Measured at zero retrieval effect (2026-06-12
# default-honesty pass); re-flip only with a fresh isolation receipt.
sr_enabled = false
sr_gamma = 0.85                         # 5-10 hop horizon (Stachenfeld grid-cell sweet spot)
sr_k_steps = 4                          # Power-series truncation (cap runaway propagation)
sr_weight = 1.5                         # Per-gene SR contribution multiplier
sr_cap = 3.0                            # Max per-gene SR boost (matches harmonic cap)
# EXPERIMENTAL, off by default — theta alternation (Wang/Foster/Pfeiffer
# 2020): bias ray_trace neighbor direction, fore on even bounces, aft on
# odd. Requires a TCM velocity input the default pipeline does not populate
# (Sprint 1 item 3); never measured.
ray_trace_theta = false
theta_weight = 1.0                      # Softmax temperature on v·gene_input_vector
# EXPERIMENTAL, off by default — Sprint 4 seeded co-activation edges
# (Hebbian dense-rank weighting). Flipping starts co_count / miss_count
# evidence writes on every retrieval; never measured. (seeded_edge_weight
# was REMOVED in #219 slice 5 — parsed but never read.)
seeded_edges_enabled = false
# Tier 0.5 filename-anchor (2026-04-15 Dewey-pivot spike).
# Dewey bench 2026-04-14: filename-as-primary-anchor gave +24pp
# retrieval over full path-token bag. Boosts genes whose filename
# stem matches a query term. One-shot env var override:
# CYMATIX_FILENAME_ANCHOR_ENABLED=1.
filename_anchor_enabled = true          # Stage-1 bench flip (2026-04-22); +12pp on Dewey axis-2 spike
filename_anchor_weight = 4.0            # Per-match boost (Tier 1 exact-tag = 3.0 for reference)
# BM25 shortlist post-filter (2026-04-22, research-review Pareto move 1).
# When enabled, query_genes restricts final ranking to genes in BM25 top-N.
# Dark by design — flip on for Stage-2 A/B measurement.
bm25_shortlist_enabled = true           # Keep on (2026-04-22 sprint): +1/8 ans_full on cymatix_rag + cymatix_full_stack, clean attribution
bm25_shortlist_size = 50
# BM25 pre-filter — fires BEFORE tier scoring (vs the post-filter shortlist).
# Enable for A/B against bm25_shortlist. Disable shortlist when using this.
bm25_prefilter_enabled = false
bm25_prefilter_size = 200
# Tier 5b: entity graph co-occurrence boost (Step 3C, 2026-05-08).
# Genes sharing entity nodes with query terms get a score boost
# proportional to entity overlap. Dark ship — flip to true for A/B.
entity_graph_retrieval_enabled = false
# Step 4 — BGE-M3 dense vectors + ANN threshold-based dynamic gene counts
# (2026-05-08). Stage 2 (2026-05-08): dim raised to 1024 (full BGE-M3
# Matryoshka). The dim=256 truncation collapsed random-pair cosine to
# ~0.6, sabotaging the threshold. Stage 4 will recalibrate
# ann_similarity_threshold at 1024-dim. Dense pool size decouples recall
# breadth from the final cut (max_genes).
dense_embedding_enabled = false
dense_embedding_dim = 1024
dense_model = "BAAI/bge-m3"               # #207 dense fast-follow (2026-07-10): BGE-M3 model ID / local mirror path
ann_similarity_threshold = 0.35           # legacy / fallback when calibration row missing
ann_threshold_min_genes = 1
ann_threshold_max_genes = 12
# Stage 4 (2026-05-08): margin-over-random ANN threshold. Spec
# docs/specs/2026-05-08-stage-4-threshold-calibration.md §3+§6.
# "absolute" (default) keeps Stage-3 behavior byte-for-byte: query_genes_ann
# uses ann_similarity_threshold above. Flip to "margin_over_random" after
# running scripts/calibrate_thresholds.py — the runtime then reads the
# persisted threshold from genome_calibration. Falls back to
# ann_similarity_threshold (with one-time WARN) if the row is missing.
ann_threshold_mode = "absolute"           # "absolute" | "margin_over_random"
ann_threshold_sigma_multiplier = 3.0      # mu + N*sigma over random pairs
dense_pool_size = 500
# Stage 3 (2026-05-08): Reciprocal Rank Fusion. Spec
# docs/specs/2026-05-08-stage-3-rrf-fusion.md replaces the additive
# gene_scores += tier_score accumulator with rank-level RRF (Cormack 2009).
# Default "rrf" since 2026-07-06 (v(N+1)). "additive" restores the legacy
# pre-Stage-3 byte-identical path. Per-tier weights below are RRF
# post-multipliers (preserve current implicit weights).
# Deprecation timeline: v(N) shipped additive default; v(N+1) flips to rrf
# default (this release); v(N+2) removes the additive code path.
fusion_mode = "rrf"                     # "rrf" | "additive" (legacy)
rrf_k = 20                              # graduated 60 → 20 2026-08-28 (wave-1; Cormack default: 60)
fts5_weight = 3.0                       # current FTS5 cap
splade_weight = 3.5                     # current SPLADE cap
tag_exact_weight = 3.0                  # Tier 1 weight × match_count
tag_prefix_weight = 1.5                 # Tier 2 weight × match_count
sema_cold_weight = 3.0                  # ΣĒMA cold-start sim multiplier
lex_anchor_weight = 1.5                 # IDF anchor multiplier
harmonic_weight = 1.0                   # Tier 5 per-link weight
entity_graph_weight = 0.5               # Tier 5b entity boost
dense_weight = 1.0                      # Stage 2 dense recall, RRF participant
pki_weight = 1.0                        # path-key-index tier, RRF participant
pki_enabled = false                     # Tier-0 read gate; default off since 2026-08-17 (#370, delivery-null at full power); true opts in
# Note: filename_anchor_weight (above) and sr_weight (above) are reused.

[plr]
# Stacked PLR query-confidence head (STATISTICAL_FUSION.md §C3).
#
# Attaches a `plr_confidence` log-odds signal to /context/packet responses —
# predicted log-odds that the user will re-query within 60s under the
# training discipline (cos(q_t, q_{t+1}) filter + 60s window). Higher =
# more likely to re-query = lower confidence in the retrieval.
#
# The current artifact is a **query-quality head**, not the per-(q, g)
# ranker originally described in the spec. Gene ranking stays on the
# additive fuser; this signal only feeds the packet / router.
# See cymatix_context/fusion_plr.py docstring for the scope trade-off.
#
# Train a fresh artifact with:
#   python scripts/pwpc/sprint3.py <windowed_export.json> \
#       --save-model training/models/stacked_plr.joblib --save-label-set best
enabled = false                         # Dark by default; bench before flipping
model_path = "training/models/stacked_plr.joblib"
expected_sha256 = ""                    # Empty = trust the .sha256 sidecar (written by the trainer)
high_risk_threshold = 0.5               # `prob_B > this` surfaces a coarse "likely-to-re-query" boolean

[know]
# Stage 6 (2026-05-08) — KnowBlock confidence logistic.
#
# Spec: docs/specs/2026-05-08-stage-6-know-miss-blocks.md §3, §11.
#
# Maps four retrieval signals to a calibrated probability that the
# /context retrieval is ground-truth correct:
#
#   z = b0 + b1*tanh(top_score / s_ref)
#          + b2*tanh(score_gap / g_ref)
#          + b3*lexical_dense_agree
#          + b4*coordinate_confidence
#   confidence = 1 / (1 + exp(-z))
#
# When confidence >= emit_floor a KnowBlock is emitted; otherwise the
# decision falls through to MissBlock(reason="sparse").
#
# These are SHIP-TIME defaults. Operator action post-merge:
#   python scripts/calibrate_know_confidence.py \
#       --input results/located_n1000.jsonl \
#       --out cymatix.toml
# Calibration requires Stage 1 to land first (it produces the bench
# JSONL).
#
# # STAGE-7-EXT: Stage 7 will append b5 (default +1.5) for
# # freshness_min as the fifth feature; the betas list grows to 6
# # entries. The calibration script auto-detects the feature count.
emit_floor      = 0.55
s_ref           = 1.0
g_ref           = 0.5
betas           = [-2.0, 2.0, 1.5, 0.7, 1.8]

[mem_sync]
# Auto-memory → cymatix sync. Every .md file in a watched dir becomes a
# gene; persona/agent attribution comes from CYMATIX_AGENT / CYMATIX_USER
# env vars on the syncer process. See scripts/run_mem_sync.py.
enabled = false                         # Set true + run scripts/run_mem_sync.py
cymatix_url = "http://127.0.0.1:11437"
sync_interval_s = 60                    # Poll cadence; human-speed writes, cheap stat+hash
agent_kind = "claude-code"              # Stamp on every ingest; identifies writer tool
watch_dirs = [                          # Expand ~ automatically; add more as needed
  "~/.claude/projects/f--Projects-Education/memory",
]

[synonyms]
# Fix 1: lightweight synonym expansion for promoter queries
slow = ["performance", "latency", "bottleneck", "timeout", "lag"]
fast = ["performance", "speed", "optimization", "cache"]
cache = ["redis", "ttl", "invalidation", "cdn", "caching", "eviction"]
auth = ["jwt", "login", "security", "token", "session", "oauth"]
protein = ["folding", "amino", "alpha_helix", "beta_sheet", "alphafold", "biochemistry"]
tree = ["btree", "b-tree", "data_structures", "index", "binary_tree"]
cymatix = ["genome", "ribosome", "codons", "splice", "chromatin", "promoter", "context compression"]
pipeline = ["steps", "expression", "workflow", "process", "stages"]
scoring = ["scorerift", "divergence", "audit", "grades", "ratchet", "dimensions"]
compress = ["compression", "ratio", "target", "context_compression"]
ratio = ["compression", "ratio", "target", "factor"]
biged = ["biged-rs", "rust", "axum", "egui", "pyo3", "supervisor", "fleet"]
bookkeeper = ["bookkeeping", "financial", "transactions", "xero", "invoices", "tenant"]
cosmictasha = ["cosmic", "tasha", "novabridge", "biged-rs"]
error = ["exception", "crash", "failure", "bug", "traceback"]
port = ["proxy", "server", "configuration", "system_settings", "api"]
threshold = ["divergence", "scoring", "reconciliation", "configuration"]
model = ["ollama", "llm", "configuration", "deployment", "agent_frameworks"]
skills = ["fleet", "agent", "worker", "llm_systems", "systems_architecture"]
monetary = ["decimal", "financial", "data_processing", "bookkeeping"]
budget = ["tokens", "configuration", "ribosome", "expression"]
dimensions = ["audit", "scoring", "preset", "ci_cd"]
binary = ["rust", "deployment", "packaging", "compatibility"]
default = ["configuration", "system_settings", "deployment"]
db = ["database", "sqlite", "postgres", "sql", "query", "schema"]
api = ["endpoint", "route", "rest", "http", "request", "response"]
ui = ["frontend", "component", "render", "layout", "css", "style"]
test = ["pytest", "unittest", "mock", "assert", "coverage"]
deploy = ["docker", "kubernetes", "ci", "cd", "pipeline", "helm"]
config = ["settings", "toml", "env", "environment", "dotenv"]
conductor = ["llm", "agent", "orchestration", "model", "fleet"]

# Session terms (2026-04-09 SIKE / MoE decoder work)
vacuum = ["reclaim", "sqlite", "pages", "compact", "shrink", "admin"]
sike = ["scale_invariant", "benchmark", "retrieval", "sike_score"]
moe = ["mixture_of_experts", "sliding_window", "swa", "gemma4", "tissue", "answer_slate"]
slate = ["answer_slate", "kv_facts", "front_loaded", "extraction", "moe"]
decoder = ["decoder_mode", "condensed", "moe", "ribosome_prompt", "instructions"]
maintenance = ["admin", "vacuum", "refresh", "checkpoint", "compact"]

# ── Vault export (Obsidian) — opt-in, off by default ────────────────────
# Renders the genome as a browsable markdown vault for operators.
# v1: read-only export + diagnostic /context traces. Curation/inbox in v1.1.
# [vault]
# enabled = false
# path = "~/.cymatix/vault"
# party_id = ""                     # empty = server's primary party
# fan_out_threshold = 5000          # split domain folders above this count
# redact_body = false               # true → replace body with sha+excerpt
#                                   # recommended for cloud-synced setups
# stale_threshold = 0.5             # genes with live_truth_score < this go to _stale/
#
# [vault.traces]
# enabled = true                    # auto-export every /context call
# retention_hours = 48              # default; ≥720 for 30-day audit
# max_retention_hours_hard = 720    # force-deletes pinned past this; 0 disables
# max_count = 10000                 # safety cap on burst floods (v1.1: not yet enforced)
# rollup_enabled = true
# rollup_shard = "hour"             # hour | daily
# prune_interval_minutes = 60
# trigger_only = false              # emit only on threshold (v1.1: not yet enforced)

# ── Stage 4 (2026-05-08): per-classifier confidence floors ──────────────
# Spec: docs/specs/2026-05-08-stage-4-threshold-calibration.md §6.
# When mode='global' (default), context_manager uses the legacy hard-coded
# TIGHT_SCORE_FLOOR=5.0 / FOCUSED_SCORE_FLOOR=2.5 / abstain=2.5 — pre-Stage-4
# behavior byte-for-byte. Flip to 'per_classifier' after running
# scripts/calibrate_thresholds.py to consume the emitted [abstain.<cls>] blocks.
#
# 'per_classifier' REQUIRES an [abstain.default] block (loader raises
# ConfigError otherwise). Other classes may be omitted — runtime falls back
# to [abstain.default].
[abstain]
mode = "global"  # "global" | "per_classifier"

# Example calibrated blocks (commented out — populated by calibrate_thresholds.py):
# [abstain.factual]
# abstain_top = 0.42
# focused_top = 0.71
# tight_top = 1.18
# foveated_alpha = 1.4
#
# [abstain.multi_hop]
# abstain_top = 0.38
# focused_top = 0.55
# tight_top = 0.92
# foveated_alpha = 0.6
#
# [abstain.arithmetic]
# abstain_top = 0.30
# focused_top = 0.60
# tight_top = 1.00
# foveated_alpha = 1.6
#
# [abstain.procedural]
# abstain_top = 0.40
# focused_top = 0.65
# tight_top = 1.10
# foveated_alpha = 0.9
#
# [abstain.default]
# abstain_top = 0.40
# focused_top = 0.65
# tight_top = 1.10
# foveated_alpha = 1.0
```
