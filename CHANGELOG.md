# Changelog

## Unreleased

- **A text sent again replaces the earlier one.** Until now a second `POST /ingest` for
  the same `metadata.path` or `metadata.source_id` was stored beside the first and both
  were found, the old one often first. Now the documents of a `path` which the new text
  does not write again are hidden from searches. Their text stays, the new documents name
  one they replace in `supersedes`, and the answer lists the hidden ids in `superseded`.
  Only the caller's own documents are replaced. A text with only a `source_id` is
  replaced when the request says `"supersede": true`, because such a name may stand for
  many texts. `"supersede": false` in the request or `[ingestion] supersede_same_path =
  false` keeps the old behaviour. The MCP tool `cymatix_ingest` takes `supersede` too.
  To take a document away and keep its history there is `POST /admin/genes/tombstone`;
  `POST /admin/documents/delete` erases for good. **This changes answers** for callers
  that sent several different texts under one `path`.

## 0.16.0 (2026-12-29)

- **The Python version is gone. Cymatix is one program, `cymatix`, written in
  Rust.** It opens the stores of 0.14 and 0.15 as they are. With the same settings
  it gave the same answers (13,095 questions, `docs/benchmarks/BASELINES.md`); the
  entries below say what has changed since. The last commit with Python has the tag
  `tombstone/python-engine`.
  - Not carried over: sharded stores, Obsidian export, Open Knowledge Format
    import (`cymatix ingest --okf`), the symbol graph, `[mem_sync]`, the headroom
    proxy, language models and encoders inside Cymatix, `/consolidate`,
    `/bridge/*`, `cymatix neighbors`, `cymatix bench`, the Bench page, and
    plugins written in Python. The full list is in
    `rust/ACCEPTED_DIFFERENCES.md`.
  - The stack for metrics that the Python launcher installed and started
    (`scripts/setup-grafana-telem`, `tools/native-otel`) is gone too. The one with
    Docker in `deploy/otel` stays.
  - `import cymatix_context` no longer works: programs ask the server over HTTP
    or MCP.
  - **Known issue that stays in the Python version (0.14.1 to 0.15.0):** in a store
    with documents of several parties, a question can find another party's
    documents if SQLite reports an error such as "database is locked" while the
    owners are looked up. This version answers with an error there. See the wiki
    page Coming from Python.
- **Setup guide, wiki, README and the guides for chat programs describe the Rust
  program.** New wiki page: Coming from Python. The guides of the Python version
  are in `docs/archive/python`. The shipped `cymatix.toml` is much shorter and has
  the same effect; `docs/config-reference.md` lists every setting.
- **`pip install cymatix-context` installs the program and nothing else.** Wheels
  are there for Windows, macOS and Linux on x64 and ARM (not Windows on ARM), and
  there is no source package. `pip install -U` over 0.15.0 keeps the store. The
  commands `cymatix-server`, `cymatix-launcher`, `cymatix-status` and
  `cymatix-vault` are gone: they are `cymatix serve`, `cymatix launcher` and
  `cymatix status` now. Extras such as `[all]` do nothing.
- **The plugins for Claude Code, Codex, Gemini CLI, Antigravity and Perplexity
  start `cymatix mcp serve`,** not Python, so `cymatix` has to be on the `PATH`.
  The bundle for Claude Desktop (`.mcpb`) holds the program itself, one for each
  system, and needs no Python. Settings left blank there no longer reach
  Cymatix as `${user_config...}`.
- `cymatix config reference` prints every setting with its default and what it
  does. `docs/config-reference.md` is that output.
- Benchmark and migration scripts that imported the Python package are in
  `archive/`.
- `[ingestion] squeeze_tables = true` (off by default) takes out the
  spaces that line up the columns of a markdown table when a text is stored. PDF tools
  such as Docling add them: in 100 papers its tables had 1.23 million characters, 0.44
  million without. The spaces used up the room for answers. With them gone, the packets
  held the value asked for in 52 of 58 questions about tables instead of 45. A store
  built before has to be built anew to gain from it. See
  `docs/benchmarks/2026-12-28-squeeze-tables.md`.
- **Packets rank as `/context` does.** What a document gets for a word
  of the question in its path or tags, or for recent use, now decides only between nearly
  equal matches; it used to outweigh every match. On 24 benchmarks 57.7% of the packets
  hold a right piece instead of 54.4%. SWE-bench, FinanceBench and CodeRAG docs lose a
  few. BRIGHT pony loses some after heavy use, but only with `learn_from_questions = true`,
  which is off by default now. `[retrieval] packet_combinator = "additive"`
  (a new setting, for packets only) brings the old order back. `/context`,
  `/fingerprint` and `/debug/preview` answer as before. See
  `docs/benchmarks/2026-12-27-packet-ranking.md`.
- The install script for Windows tries for up to five seconds to put the program in its
  place when Windows or a virus scanner still holds it. It used to give up at once.
- **`/context` sends the matching parts of each file by default**
  (`[budget] matching_parts`, below). On 59 further EnterpriseRAG questions a model
  answered 33 right instead of 25 (+11 / -3, p = 0.057), for the same tokens. Every
  piece found before is still delivered. Answers get up to 60% longer where budget was
  left unused, 7% on average over 24 benchmarks. `matching_parts = false` brings the old
  text back. Settings with `full_text_delivery = true` keep whole documents.
  `/context/packet` is unchanged. See `docs/benchmarks/2026-12-27-matching-parts-default.md`.
- `[budget] matching_parts = true` puts each file
  that was found together again and sends the parts of it that match the question,
  instead of the first part of every piece. A file of one piece or less, such as a page
  of a filing, comes whole when it fits, and rows of a table keep its head. On 40
  EnterpriseRAG questions a model answered 30 right instead of 20, for the same tokens.
  FinanceBench and MultiHop-RAG gained nothing from it. See
  `docs/benchmarks/2026-12-26-matching-parts.md`.
- **A question can bring its own rephrasings.** `POST /context`,
  `/context/packet` and `/context/refresh-plan` take `rephrasings`, up to eight other
  wordings the caller wrote. Each is searched for, and the results are merged by
  rank. With three per question, answers on the ten release benchmarks held a right
  file for 83.5% of questions instead of 65.1%, and packets 87.9% instead of 64.2%.
  BRIGHT AoPS and LeetCode got worse. A request
  without the field is answered as before. The MCP tools `cymatix_context` and
  `cymatix_context_packet` take it too. See
  `docs/benchmarks/2026-12-26-rephrasings.md`.
- `[retrieval] filing_search_enabled = true` (off by default) looks
  inside the report a question names: when the owner and the year of a folder such as
  `BESTBUY_2024Q2_10Q` are both in the question, the pieces of that folder are ranked
  among themselves and join the result. FinanceBench with rephrasings: 134 instead of
  119 of 150.
- **The same question gets the same answer again and again.** A
  question no longer changes how later ones are ranked. Before, each one marked its
  documents as used and linked them with each other: asked five times, 28 of 92 test
  questions got other documents than at first, and 38 of 92 packets did.
  `[retrieval] learn_from_questions = true` brings that back, and `cymatix query
  --learn` still learns. Without it, `GET /context/expand` has no links to follow
  on a new store. See `docs/benchmarks/2026-12-28-learning-opt-in.md`.
- `[know] self_calibrate = true` (off by default): each store
  estimates from its own questions, without right answers, when it can say `know`.
  It aims at 85% right and does not reach that everywhere: on 34 unseen stores 6
  fell below it on `/context`, one to 5% right. Check a store before turning it on.
  Documents, order and text stay the same. With `rephrasings` the question's own
  search is judged. See `docs/benchmarks/2026-12-26-know-self-calibration.md`,
  `-round-2.md`, `-marks.md` and `-no-marks.md`.
- A `know` says what it rests on: `"basis": "estimated"` when the
  store alone vouches for it with `[know] self_calibrate`, `"checked"` when people marked
  enough answers. Agents are told not to trust an estimate unseen. `cymatix marks check`
  draws answers the store called known, and too many wrong ones silence the estimate. See
  `docs/benchmarks/2026-12-26-know-estimated.md`.
- `[know] require_marks = true` (off by default): a store says `know`
  only after people marked at least 30 of its answers. `cymatix marks` and
  `/admin/know/marks` draw the questions at random and take the marks, which stay in
  the store. It aims at 85% right. Many stores need 100 marks or more, and some never
  say it. See `docs/benchmarks/2026-12-26-know-marks.md`.
- `cymatix update` on Windows tries for up to five seconds to put the new program in
  its place when Windows or a virus scanner still holds it. It used to give up at
  once, and if the old one could not be put back either, there was no `cymatix.exe`.
- `[retrieval] fiscal_year_terms = true` (off by default) also
  searches for `2018` when a question says `FY2018`, `FY'18` or `FY18`, as filings
  print the plain year. On FinanceBench 35 of 150 questions got a right page
  instead of 25, and none lost one. Questions without a fiscal year are answered
  as before. See `docs/benchmarks/2026-12-26-fiscal-year-terms.md`.
- The optional extension `cymatix_native` for Python is no longer built from this
  repository. Its search code is part of the Rust program (`rust/cymatix-core`).
  The rerank server moved from `native/rerank-daemon` to `rust/rerank-daemon`.
- **Every download holds the licenses of the libraries inside it**
  (`THIRD-PARTY-LICENSES.txt`).
- **The Rust program is called `cymatix` now,** as the Python command is. `cymatix
  serve` takes the port of the settings, else 11437. `cymatix status` says when the
  Python version still comes first on the `PATH`, and which chats start it, with
  the command that connects them anew. The install script leaves a `cymatix` link
  of pipx or uv alone.
- **Plugins can control access to the Rust server:** who somebody is, what they
  may do, which documents exist for them, what may be stored, and the record of
  it all. If one does not answer, nobody passes. Scopes were compared with
  Python on 289 combinations and on whole answers. Organisations are kept
  apart also when a plugin only signs people in. See `docs/plugins.md`.
- `[plugins] required = ["name"]` names plugins the server does not start
  without.
- `POST /admin/documents/delete` of the Rust server erases documents by id,
  organisation, participant, source or age, with a dry run.
- `cymatix mcp serve --http` hands each caller's own sign-in on with
  `CYMATIX_MCP_FORWARD_AUTH=1`, and ends with the program that started it with
  `--until-stdin-closes`.
- **`cymatix update` puts a newer version in its place:** it checks the
  signature and the hash, starts servers again that ran, and brings the old
  version back if one does not come up. `scripts/install.sh` and
  `scripts/install.ps1` install the program for one user, without admin rights.
- **The desktop app runs on `cymatix`, without Python.** Chats it connects
  start the same program. It downloads updates in the background, checks that we
  signed them, and installs them when you agree. It can be removed completely: by
  the uninstaller on Windows, from the tray on macOS and Linux. Your stores stay
  unless you say otherwise. Python plugins do not run in it. No version of the app
  has been released yet.
- On Windows the launcher of `cymatix` has its server running two seconds
  sooner. It waited for an answer from a port where nobody listens.
- `cymatix` starts on a system without root certificates, such as a small
  container. Before, neither the server, the launcher nor a chat did. Only
  addresses with `https` need them.
- **`cymatix uninstall` takes Cymatix off a computer,** also what a Python
  version that is gone left behind: chat entries, the login service, shortcuts
  and servers that still run. Knowledge stores, traces, vaults, settings and the
  data of plugins stay unless you say `--delete-data`. If another install is
  there, its things and what both use stay. `--dry-run` only lists.
- `cymatix uninstall` recognises a running `cymatix launcher`.
- **The dashboard of `cymatix launcher` has a Support tab.** It makes a bug
  report to download, safe to share unless you ask for a private one, and turns
  the packet trace on, off or to full. Nothing is sent anywhere.
- **The dashboard of `cymatix launcher` has the Plugins page:** sign in,
  see what there is, install, update, switch off and remove. `cymatix
  plugins list` shows what is in the plugin folder and why something does not
  run. Bundles need a signature, and this version trusts no publisher yet, so
  for now every download is refused.
- **`cymatix launcher` runs plugins as programs of their own,** in any
  language, and shows their panels, buttons, menu and state. A plugin that
  crashes or hangs cannot take Cymatix with it, and is started again. Python
  plugins need a new version for it. The guide is `docs/plugins.md`, with a
  working example in `examples/plugin/`.
- **`cymatix launcher` shows the dashboard and looks after the servers
  without Python.** It looks and works as before: 112 answers, pages and files
  of both launchers were compared without a difference. The panels for the
  compressor, Headroom, Grafana and benchmarks are gone.
- The dashboard refuses requests from pages of other sites, and those that
  reach it under another name while it listens on this computer only.
- The dashboard says that a newer version is available. The notice was never
  shown.
- The login file for macOS is valid XML. A comment in it was not allowed.
- Leaving the launcher stops the servers of all lanes it started, not only the
  main one, and `/api/lanes` names the store that was switched to.
- **`cymatix report` writes one file to attach to a bug report.** Nothing is
  sent. The usual report has no question, text, path, address, key or name:
  versions, settings, the state of the store and the server, known problems from
  the logs, and trace records. `--full` adds the question, the documents, their
  scores and why others were left out. It is private and says so; keys and
  passwords are taken out as far as they look like one. It reads the traces of
  the Python server too.
- `cymatix trace on|off|full|status` turns the packet trace on or off in
  `cymatix.toml` and keeps the rest of the file. `/admin/reload` of the Rust
  server now applies `[trace]`, and its `/admin/config-dump` says whether it
  records. The trace stays on by default, without questions and texts.
- `cymatix trace` and `cymatix report` look up the settings file a server
  names only when it lies on a drive of this computer. A server on another
  computer is asked only when `--url` names it.
- `cymatix report --full` also goes by the names of fields when it takes out
  keys and passwords, and looks at a log as a whole.
- **`cymatix ingest` adds files to a store without Python,** with the flags,
  report and exit codes of `cymatix ingest`. From the same files both build the
  same store: 292,882 documents from nine folders without a difference. Rust took
  38 to 69% of the time and at most 39% of the memory (single runs, folders of
  more than 2,000 documents). Not built yet: `--okf` and `[ingestion]
  symbol_graph`.
- The Rust server takes `POST /ingest`, its MCP server offers `cymatix_ingest`,
  and it builds existing search indexes again once writes have paused, all as in
  Python.
- The Rust server keeps a store in step with folders (`[sync]`), with
  `/sync/status`, `/sync/rescan` and `/admin/genes/tombstone`. Either engine can
  take over from the other.
- The report of a folder sync counts every hidden document. Those hidden while
  another file was ingested again were left out.
- The Rust server has `/admin/refresh`, `vacuum`, `compact`, `checkpoint`,
  `kv-backfill` and `swap-db`, its MCP server `cymatix_swap_db`, and it follows
  the settings of the store it serves: a store frozen in the launcher is no
  longer written to, and its own folders are synced.
- **The text index is the same every time it is built.** Its threads shared the
  documents by chance, and that decided the order of documents with equal
  scores: of 8,409 questions, 96 got another answer after rebuilding the index
  of the same store. Now each thread takes a run of consecutive documents, and
  the runs are joined in order, whatever the number of threads. Needs the
  `cymatix_native` of this release; an index gets the fixed order when it is
  next built. Building it takes a few seconds longer (93,467 documents: 11 s
  instead of 7 s).
- The Rust server has the endpoints the dashboard asks: `/admin/components`,
  `/admin/genome`, `/debug/pipeline/recent`, `/admin/reload` and
  `/admin/shutdown`. A reload applies every setting except those it names in
  `restart_required`.
- The Python launcher goes on with a `cymatix` server it finds on its port,
  as it does with a Python one.
- `cymatix mcp install`, `install-skill`, `install-plugin`, `remove` and
  `lanes` connect and disconnect the same chat programs as `cymatix mcp`, and
  leave the same files. `mcp serve` takes `--lane`.
- `cymatix mcp install` keeps a linked settings file linked, and who may read
  it. It replaced the link by a file only its owner could read. A link in a
  project that leads out of it is refused.
- `cymatix` has the commands that read: `query`, `packet`,
  `refresh-targets`, `document` (and `gene`), `diag`, `config show`, `status`,
  `trace export` and `compare`, with the flags, output and exit codes of
  `cymatix`. `neighbors` and `bench` say that they are gone.
- `cymatix trace export` hashes the arguments and the organisation of recorded
  tool calls again too. They kept their hash, so two exports could be matched.
- `/admin/config-dump` and `cymatix config show` hide the user, password and
  query of an address in the settings.
- `cymatix config show` no longer prints the admin token, and `cymatix packet`
  and `refresh-targets` refuse a `--max-genes` below zero, which cut documents
  off the end of the list.
- The Rust server sends metrics to an OpenTelemetry collector (`[telemetry]`,
  `CYMATIX_OTEL_*`; off by default): those of the Grafana dashboards, under the
  same names and labels. A collector that is slow or gone holds nothing up.
  Traces and the log are not sent.
- `/admin/genome` shows the store that is open, also after `/admin/swap-db`, and
  `/admin/shutdown` answers and cleans up on Windows, where it ended the
  Python server on the spot.
- The Rust server has the protections of the Python server: `require_auth` with
  the `admin_token`, `rate_limit_rpm`, `trusted_hosts`, `cors_allowed_origins`
  and `trust_proxy_headers`. It serves other computers only with sign-in.
- With `require_auth`, whoever holds the `admin_token` finds the documents they
  ingest. They were filed under this device, and questions looked elsewhere.
- The Rust server reads what is left of a request before it answers. On Windows
  a client could lose the answer when it sent the body a moment after the head,
  e.g. from `/admin/refresh`. The Python server still has this.
- A hidden document stays hidden when its source file changes. The regular check
  for changed files made the old chunks of a synced file findable again.
- `cymatix serve` creates the store when there is none, as the Python server
  does, and brings a store last opened by 0.14.0 or later up to date. An older
  one it still refuses: open that once with Python.
- The `[ast]` extra installs fixed releases of the tree-sitter grammars. They
  decide where code is cut, and the Rust program uses the same ones.

- **Answers no longer say "do not answer" when nothing is wrong with them.**
  With the shipped `[know]` calibration no match reaches the confidence floor,
  so practically every response told agents not to use it. Now
  `miss.do_not_answer_from_genome` is `false` when the store has no calibration
  of its own to rate the match (`reason: "sparse"`) or the source file is gone
  (new `reason: "unverified"`, before: `"stale"`). `agent.recommendation` is
  then `"verify"`, and the hint asks to answer only what the documents state.
  The ban stays when nothing was found, the source changed or was replaced, or
  a store's own calibration rates the match too low. **Clients that treat every
  `miss` as a ban keep working; those that check the field see the difference.**
  The agent prompt fragments and `next_action` of the command line follow. Both
  engines changed alike (`docs/benchmarks/BASELINES.md`, row
  `2026-12-24-unrated-match-notice`).

- **Ingesting the same files again gives the same tags.** Topic tags that are
  equally frequent in a text were put in a random order, new for every process.
  With more than ten of them, that also decided which were stored: of 523 chunks
  of this repository, 124 got different tags on a second run. They now keep
  their order in the text. `TAGGER_VERSION` is 3. Existing stores keep working;
  a file gets its new tags when it is ingested again
  (`docs/benchmarks/BASELINES.md`, row `2026-12-24-repeatable-tags`).
- **Fixed: `POST /admin/compact` answered 500 on every call.** It passed two
  settings that `compact_genome()` no longer takes. They had no effect and are
  gone; `dry_run` stays.

- **Only a real title counts extra in a long question.** Since 0.14.2 the first
  line of a long, multi-line question is searched again with extra weight, which
  helps with pasted bug reports. It also boosted opening paragraphs and stock
  prompt lines such as "I will use the programming language pony." Now a first
  line of more than 20 words gets no extra weight, and neither does a sentence
  that starts with I, we, you, please, hi or hello and ends in a full stop. On
  the 24 release stores 37 questions gain a right document and 17 lose it;
  SWE-bench is unchanged and MULoc loses one. On questions from four stores
  that played no part in choosing the rule, it helped on two (CodeFeedback),
  made no difference on Stack Overflow and cost a little on APPS. Both engines
  changed alike (`docs/benchmarks/BASELINES.md`, row
  `2026-12-24-title-lines-only`).

## 0.15.0 (2026-12-24)

- **The Python engine is pending deprecation.** The Rust program `cymatix-rs`
  is to replace it, so that Cymatix can be installed without Python. Nothing
  changes for now: the Python package stays supported and gets fixes, but no
  new features. No removal date is set; a release will announce it first.
  Existing stores stay usable. On this release's board both engines gave the
  same documents, order and text for all 13,095 questions on 24 stores, and for
  8,409 questions on six stores newly built by this version. Rust cannot ingest
  yet, so Python is still needed (`docs/benchmarks/BASELINES.md`, row
  `2026-12-24-v0150-release-board`).
- **Ingesting or deleting a shortened document again no longer breaks text
  search.** Ingest keeps only a pointer line of low-density documents, while the
  full-text index keeps their full text. Ingesting or deleting such a document
  again left its old words in the index: a search for one of them then failed
  inside SQLite ("database disk image is malformed") or found an unrelated
  document. The old words are now removed, and `KnowledgeStore.rebuild_fts()`
  and the rebuild at open keep the full text of these documents. Nothing changes
  in a store until then. In a store that already has such leftovers,
  `rebuild_fts()` removes them.
- **Fixed: `cymatix query` crashed on Windows when its output went to a file or
  another program.** The old Windows code page has no `◇`, which the document
  headers use. The CLI now writes UTF-8 there. A console window, and an encoding
  chosen with `PYTHONIOENCODING`, are unchanged.
- **Security fix: other accounts on a Linux or macOS computer could read packet
  traces.** The files got the system's default permissions, which usually let
  every account read them. By default they hold document ids and keyed hashes;
  at `[trace] level = "full"` also questions and texts. The Python and the Rust
  server now make them readable by their owner only, and do the same with the
  files that are already there, before the next record is written. A trace
  folder that already exists keeps its permissions; in one that others can
  write to, the server does not follow links and does not write to a trace file
  that belongs to another account. If another account reads
  your traces, for example a log collector, give it a copy with
  `cymatix trace export`. Windows is unchanged.
- **A lane can run another server program (experimental).** `[[lanes]] program =
  "path/to/cymatix-rs"` starts that program on the lane's port and store instead
  of the Python server, to try the Rust version next to the stable lane.
  `cymatix uninstall` finds and stops it like any other server.
- **Packet traces no longer mix up two questions.** The trace of a question
  that matched nothing carried the pool size and search timings of the question
  before it. A `[trace]` section in `cymatix.toml` no longer logs a warning that
  the section is unknown.
- **A chat client sees why its stream failed.** When the model server refused a
  streaming chat or could not be reached, `/v1/chat/completions` answered
  `200 OK` with an empty stream that broke off. It now passes on the model
  server's status, and answers 502 when the server is missing, too slow or
  hangs up. Chats without streaming also get 502 there instead of 500. A
  character such as U+2028 inside a streamed reply no longer splits its line.
- **One damaged document no longer fails the whole answer.** When a stored
  document's metadata could not be read, `/context` and proxied chats that
  retrieved it answered with a server error and left the store's write
  transaction open. Its metadata is now left as it is, with a warning in the log.
- **The same use leaves the same links.** A document keeps up to ten links to
  documents it was found together with. Which ten depended on chance, so a new
  link could push out an old one. Existing links now stay, and new ones are
  added in ranked order while there is room. Links between documents that share
  entities now break ties by id.
- **Security fix: evidence packets and refresh plans could cross parties.**
  `POST /context/packet`, `POST /context/refresh-plan` and `POST /context` with
  `response_mode: "packet"` never told the search which party was asking, so
  they returned documents another party owns: items, `full_text_delivery`
  companions and refresh targets. They now pick the party as `/context` does (a
  verified caller's party, then `party_id` in the body, then the anonymous
  party) and return only documents that belong to it or to nobody. The MCP tools
  `cymatix_context_packet` and `cymatix_refresh_targets` now send the party
  named by `X-Cymatix-Party` or `CYMATIX_PARTY_ID`. The CLI and the Python API
  read the store directly and are unchanged. Packets also rely on the
  linked-documents fix below, which makes the search itself apply the rule to
  documents reached through a link.
- **Security fix: the retrieval preview could cross parties, and most MCP
  searches did not say who was asking.** `GET /debug/preview` never told the
  search which party was asking, so it listed other parties' documents with
  their scores and a text preview. It now takes `party_id` as a query parameter,
  picks the party as `/context` does, and lists only documents that belong to it
  or to nobody. The MCP tools `cymatix_context`, `cymatix_document_query`,
  `cymatix_fingerprint`, `cymatix_document_fingerprint`,
  `cymatix_splice_preview` and `cymatix_document_preview` now send the party
  named by `X-Cymatix-Party` or `CYMATIX_PARTY_ID`. Without it they were
  answered as the server's own party and could miss what they had ingested.
  **What changes for you:** if you set a party for an MCP client and the
  server's own party is a different one, these tools now find that client's
  documents and no longer find the server party's. With no party set, only the
  preview changes.
- **Security fix: a "superseded" miss could name another party's file.** When
  a newer document says it replaces the best match, `POST /context` answers with
  a `miss` whose `refresh_targets` holds the newer document's source path. That
  lookup did not check who owns the newer document. It now names only one that
  belongs to the asking party or to nobody, and one that is hidden no longer
  masks one that is not. Both the Python and the Rust engine are fixed. Ingest
  and the HTTP routes never set the field behind this (`supersedes`), so only
  stores filled through the Python API (`upsert_doc`, `import_genome`) could be
  affected.
- **Security fix: a "superseded" miss could name a file outside the request's
  scope.** A security plugin can limit a request to some documents. The same
  lookup ignored that limit, so `POST /context` could put the source path of a
  document outside it in `refresh_targets`. It now names only a newer document
  inside the scope, and one outside it no longer masks one inside. Requests
  without a scope are unchanged. The Rust engine has no scopes. As above, only
  stores filled through the Python API could be affected.
- **Security fix: linked documents could cross parties.** A search for one
  party skips documents another party owns, but documents added afterwards
  because a hit links to them were not checked. A shared or unowned document
  that linked to another party's document returned that document too. This
  covered co-activation links, entity-graph and symbol links, links between
  shards, and two options that are off by default (`[retrieval] sr_enabled` and
  `CYMATIX_LAYERED_FINGERPRINTS`). Linked documents now come back only if they
  belong to the asking party or to nobody. Searches without a party are
  unchanged.
- **Security fix: chat requests could cross parties.**
  `POST /v1/chat/completions` limited its search only for a verified caller with
  a party, so any other chat could get another party's documents in its prompt.
  It now picks the party as `/context` does, and uses only documents that belong
  to it or to nobody. An optional `party_id` in the body names the party; it is
  removed before the request is forwarded to the model. **What changes for
  you:** a chat client that names no party now acts as the server's own party,
  and no longer sees documents filed under another one, for example by an MCP
  client with its own `CYMATIX_PARTY_ID`. Send `party_id` to reach them. A
  verified caller without a party that sends none now sees only unowned
  documents and those of `[session] default_party_id`.
- **Security fix: anyone who knew a document's id could read it.**
  `GET /genes/{id}` (alias `/documents/{id}`) returned any party's document in
  full, and `GET /context/expand` listed the summaries and tags of any party's
  linked documents. Both now take `party_id` as a query parameter and pick the
  party as `/context` does. Another party's document answers 404, the same as one
  that does not exist, and expand lists only documents that belong to the caller's
  party or to nobody. The MCP tools `cymatix_document_get` and
  `cymatix_gene_get` send the configured party. **What changes for you:** an id
  you saved for a document filed under another party no longer opens it; send that
  party's `party_id`. The CLI and the Python API are unchanged.
- **Security fix: saved chat exchanges had no owner.** After a chat the server
  stores the question and answer as a document. It was stored unowned, so an
  answer written from one party's documents could be found by every other party.
  An exchange now belongs to the party the chat acted as, also while it is still
  being written, and it is not stored if its owner cannot be recorded.
  `POST /consolidate` now distills each party's exchanges separately and files
  the facts under that party; it used to mix them. **Not changed:** exchanges
  saved by earlier versions stay unowned and visible to every party, and so do
  those saved through the Python API or `cymatix query --learn`, which name no
  party.
- **Fixed: a query that found nothing reported the previous query's scores.**
  When a query had no usable terms ("the and of") or matched no document, the
  `miss` block of `/context` could show `top_score` and `ratio` from an earlier
  question answered on the same server thread. Both are now 0. The answer text
  and the documents found do not change. A sharded store whose search fails no
  longer keeps old scores either.
- **Security fix: ingesting a text no longer changes who owns it.** The same text was
  stored once, for whoever ingested it last. Two parties that ingest the same
  text now each keep their own copy, with their own path. A text nobody owns
  stays unowned. The document that stands for a whole file, which holds its
  first 1,024 characters, was stored without an owner, so every party could find
  it. It now has the same owner as the file's chunks; stores written before this
  are updated when opened.
  **What changes for you:** a document a party owns has an id made from the party
  and the text, not the plain hash of the text, so a party's ids do not depend on
  what other parties stored. Documents a party already owns keep their ids.
  `attributed` in the `/ingest` response can be lower
  than `count`: it leaves out texts that were already stored without an owner,
  so ingesting a document no longer claims it. Folder sync, `cymatix ingest` and
  the Python API name no party; for a text a party owns they now store an
  unowned copy beside it. If another party ingested the same text as you before
  this version, ingest it again to have your own copy. `/ingest` now fails with
  422 if the owner cannot be recorded, instead of storing the text without one.
  In a store where no document has an owner, ids and contents are unchanged.
- **Security fix: `/ingest` no longer stores a document for everyone when it
  cannot tell who you are.** A request that named an unknown `participant_id`
  and no party was stored without an owner, so every party could find it. So was
  one with `local_federation: false` that named only a handle or an agent, and
  one from a verified caller without a party. If the request has an `org_id`, the
  documents now belong to `org:{org_id}`; otherwise the answer is a 400 and
  nothing is stored. When the server fails to register the user or agent, the
  documents still belong to the caller's party. A request that names nobody and
  sends `local_federation: false` still stores unowned documents.
  **What changes for you:** a client that keeps a `participant_id` from before a
  store was replaced must register again before it can ingest.
- **Added, in development: `cymatix-rs`, the Rust server.** `cymatix-rs serve`
  answers questions from an existing store like the Python server: the same
  documents, order and text on all 7,039 board questions
  (`docs/benchmarks/BASELINES.md`, rows `2026-12-23-rust-query-path` and
  `2026-12-23-rust-daily-use`). It also learns from use, keeps sessions,
  proxies chats and saves them, and writes packet traces, and it leaves the same
  rows in the store as Python does. `cymatix-rs mcp serve` offers the MCP tools
  over stdio or, with `--http`, on this computer only. With `serve --read-only`
  it writes nothing. It cannot ingest, create or upgrade a store, has no
  sign-in, only serves the local machine, and refuses to start on settings it
  does not support yet. It is built from source and is not in the package; keep
  using the Python `cymatix`.
- **Added: tools for comparing engines, off by default.** Groundwork for the
  Rust version (`docs/specs/2026-12-23-rust-rewrite-design.md`). Three test-only
  environment variables freeze the query clock, swap numpy for portable
  arithmetic and let a request ask for every retrieval stage. With none of them
  set, answers are unchanged, with one exception: extra terms taken from
  `session_context` are now in a fixed order. It used to depend on Python's hash
  seed.
- **Added: `cymatix uninstall` and `cymatix mcp remove`.** `uninstall` lists
  what Cymatix put on the machine, asks, removes it, and checks again: chat MCP
  entries and skills, processes, the login service, shortcuts, add-ons, the
  account token, telemetry and launcher state. Knowledge stores, traces, vault
  exports and `cymatix.toml` stay unless you pass `--delete-data` and type
  `delete`. What a second install also uses is kept. It prints the command that
  removes the package instead of running it. `mcp remove` only disconnects chat
  hosts, and keeps the comments in Codex and Grok configs. `mcp install` now
  notes each file it writes in `~/.cymatix/mcp_targets.json`, so a later
  uninstall finds project-level configs.
- **Fixed: the setup guide's uninstall steps could delete vault exports.** They
  said deleting `~/.cymatix` loses no documents, but the default vault export
  is `~/.cymatix/vault`.
- **Fixed: store sizes in the launcher left out the `.tagidx` index.**
- **Security: checking whether a source changed no longer contacts other hosts
  on Windows.** A stored source such as `\\host\share\file` made the server
  connect to that host, which offers it the Windows login. Such a source now
  has unknown freshness. Mapped drive letters work as before.

- **Added: desktop plugins, and one-command setup for more AI apps.** The repo
  now carries plugin manifests for Claude Code, Codex / ChatGPT Desktop, Gemini
  CLI and Antigravity. `cymatix mcp install` also writes T3 Code, Grok Build,
  Pi, OpenCode, Roo Code and Cline configs. `--with-skill` adds the shared
  `SKILL.md`, now bundled in the wheel; `install-skill` writes only that, and
  `install-plugin --host antigravity` writes a self-contained plugin. A host with
  no skill path refuses `--with-skill` before anything is written.
  `cymatix-status` knows Claude Desktop, and picks it only when no other host in
  the same scope is set up. A blank `CYMATIX_MCP_URL` now means the default
  address. `scripts/release.py` bumps the manifest versions with the package.

## 0.14.2 (2026-12-22)

- **Release check: only the title fix below changes what is found.** On 10
  lean beds (7,039 questions, BASELINES row
  `2026-12-22-v0142-merged-stack-witness`) every question matches the title fix's
  own receipt exactly. Against 0.14.1 that is +152/−34 delivered
  questions, all on SWE-bench (0.593 → 0.706) and MULoc (0.407 → 0.500).
- **Fixed: the server could freeze for good when `/stats` met an ingest.** The
  commit counter was a SQLite trace callback on the write connection. SQLite
  ran it with the connection locked while it waited for Python's GIL, and any
  other thread entering that connection held the GIL while it waited for the
  lock. Seen live with folder sync (`[sync]`) running; #563 was the same
  deadlock from the cover-index build. Commits are now counted by the
  connection class, with no callback, and `/stats` and `/health/history` read
  the health log through a reader connection.
- **Fixed: folder sync could freeze the server for minutes.** Three causes.
  (1) On a store with the older contentful `genes_fts` (created before the
  external-content form, #338), updating or deleting a chunk scanned the whole
  full-text table. The rows are now found through the index and deleted by
  rowid. No migration is needed and search results do not change. The same
  fix stops `GenomeWriter` adding a second full-text row on each update.
  (2) `stats()`, `refresh()` and queries waited for the store's write lock,
  which a file's transaction holds for all of its chunks. On a file-backed
  store they no longer wait; they read the last committed state.
  (3) `/health`, `/context/packet`, `/fingerprint` and most other routes did
  store work on the event loop, so one waiting call stopped every request.
  That work now runs in a pool of 8 threads, and `/health` uses a different
  pool. Requests that write still wait for the file being synced.
- **Fixed: folder sync hid a file's chunks when a copy of it was deleted or
  edited.** Gene ids are content hashes and `genes.source_id` holds one
  path, so when a tracked folder held `original.md` and a copy with the same
  text, ingesting the copy moved the shared chunks' `source_id` to the copy.
  Deleting or editing the copy then tombstoned those chunks, and the
  unchanged original was never re-read, so its text stayed hidden until it
  was edited. The sync worker now records every (file, gene) pair it ingests
  in a new `sync_gene_owner` table. A chunk a deleted or edited file no
  longer holds is tombstoned only if no other tracked file holds it;
  otherwise that file is re-ingested, which restores the chunk's
  `source_id`. A chunk held only by files that all vanished in the same pass
  is still hidden, and the mass-delete guard is unchanged. Stores synced
  before this change: `sync_tracked` gains an `owned` column, and each
  tracked file is re-ingested once (throttled by `[sync]
  max_files_per_pass`) to record its owner rows; until then a chunk shared
  with that file is not known to be shared. Pass reports gain a `restored`
  count. Restoring re-ingests one remaining file per chunk, counts towards
  `max_files_per_pass`, and never reads a file that the current `roots`,
  `include`, `exclude` or `max_file_bytes` leave out.
- **Added: `/admin/config-dump` says which `cymatix.toml` was loaded.** The
  server reads `cymatix.toml` from the folder it starts in (or
  `CYMATIX_CONFIG`). With no file there it ran on the built-in defaults and
  logged that at INFO only. The defaults differ from the shipped file: on the
  AssetOpsBench sample bed, every answer packet said `know` (confidence 0.70 to
  0.94 against `emit_floor` 0.55) when started outside the repo, and `miss`
  (0.06 to 0.10 against 0.45) when started inside it. `config-dump` now has
  `config_source` (`path`, `via`, `status`: `file`, `missing` or
  `malformed`), `config.config_source()` returns the same, and a missing file
  logs one WARNING per path. Settings are unchanged.
- **Fixed: SWE-bench and MULoc found fewer answers since 0.13.2 (#620).**
  0.13.2 stopped counting a query's lead words twice in text search, so a bug
  report's long body drowned out its title. `[retrieval] query_title_weight`
  (new, default 3.0; 0 turns it off) adds the first line's own BM25 score
  back. It applies only to multi-line queries with at least
  `query_title_min_terms` (24) distinct search terms; every other query runs
  the same search as before.
  **Receipt (BASELINES row `2026-12-11-query-title-weight`, 10 lean beds,
  7,039 questions):** SWE-bench 290 → 345 of 489 (0.13.1: 312) and MULoc
  277 → 340 of 680 (0.13.1: 329); the other eight beds deliver the same gold.
  The weight was chosen on these same questions, so expect a smaller gain on
  new ones.
  Sharded stores rank the title the same way (new here; the receipt covers
  single-file stores only).
- **Fixed: bench beds built from the same corpus differed between Windows
  and Linux.** `scripts/build_fixture_matrix.py` walked corpus folders in
  filesystem order (alphabetical on NTFS, hash order on ext4). Identical
  files collapse to one document that keeps the path of the file ingested
  last, and its domain tags come from that path, so a Linux build kept
  different paths and tags for duplicated files. The builder now sorts each
  folder's subfolders and files in NTFS order, so Linux builds match
  Windows ones. Windows builds should not change, since NTFS already lists
  ASCII names in this order; no Windows rebuild was run to confirm it.
  **Receipt (cosqa, 6,271 documents, built on Linux):** documents with
  different tags from the Windows bed went from 2,236 to 8.

## 0.14.1 (2026-12-22)

- **Release check: retrieval at shipped defaults is unchanged from the last
  beta receipt.** On 10 lean beds (7,039 questions, BASELINES row
  `2026-12-22-v0141-merged-stack-witness`) there are 0 differences in first-gold
  rank, delivered ids, delivered characters and delivered gold. Against
  0.14.0, seven beds are exact; CodeRAG docs, SWE-bench and MULoc differ by
  +10/−6 delivered questions, from the long-query fix below (#631).
- **Upgrade note: rebuild `cymatix_native` if you use it.** The live-write
  fix and the sharded ranking need the new build; an older one keeps the old
  fallbacks.
- **Fixed: large sharded stores failed on Linux with "Too many open files".**
  An open shard holds about 17 file handles and Linux starts a process with a
  limit of 1,024, so a store with 101 shards failed every query. Opening a
  sharded store now raises the process's own limit to 65,536, or to the
  system's hard limit if that is lower, and logs a warning when that is still
  too low for the number of shards. Single-file stores are not affected.
- **Fixed: sharded stores (`CYMATIX_USE_SHARDS=1`) refused most queries,
  skipped shards that held the answer, and were slow.**
  - The adapter still labelled its scores "additive", which #593 removed, so
    the abstain gate held RRF scores (about 1) to a floor of 2.5.
  - Shards were picked by matching query terms to the tags in `main.db`. A
    shard whose text, but not tags, held a term was never searched. Each shard
    is now asked through its own text and tag indexes, synonyms included.
  - That tag match was an unindexed text scan of the whole table on every
    query. It is gone, and each shard's document count is cached until the
    store changes.
  - With `CYMATIX_SHARD_WORKERS` above 1, every query opened new threads and
    new connections that were never closed. The router now keeps its threads
    and always uses the same one for a shard, and a store closes the reader of
    any thread that has ended.
- **Improved: a sharded store ranks like a single store.** Each shard ranked
  its own documents, so the best match of an off-topic shard competed with
  real ones. The text tier is now scored with word statistics from every shard
  (new native function `bm25_search_shards`), and the store's fusion and
  rerank run once over all candidates. It needs the native extension and a
  current text index on every shard; otherwise the previous merge is used.
- **Fixed: a store whose path contains `#`, `?` or `%xx` could not be read.**
  Read-only connections are opened as `file:<path>?mode=ro` without escaping
  the path, so SQLite cut it at `#` or `?` and decoded `%20`, then opened a
  different file. The store, replicas, launcher snapshots, the launcher's
  store list, `cymatix diag bed` and the fixture builder now share one
  escaping helper. Ordinary paths give the same URI as before.
- **Fixed: a server's memory grew with every question.** Each read
  connection kept its last 128 distinct queries with their document ids, and
  retrieval's id lists change length every time, so almost none were reused.
  On the 947k ERB store that added about 40 MB per question on 101 shards and
  about 5 MB on a single file. Read connections now keep 8.
- **Fixed: an anonymous `/context` call never returned documents from an
  anonymous `/ingest`.** `/ingest` without a `party_id` attributes the
  document to the local device party (`CYMATIX_PARTY_ID`, `CYMATIX_DEVICE`,
  `CYMATIX_PARTY`, else the hostname), but `/context` and `/fingerprint` without one
  filtered on `[session] default_party_id`, whose shipped value is the
  literal `"default"`. The party filter then dropped the caller's own
  documents. Both sides now resolve the same party: `default_party_id`
  when it is set to anything but `"default"`, else the device party. MCP
  clients were not affected (they always send the device party).
  Authenticated callers and explicit `party_id` values are unchanged.
- **Faster: a party filter that can exclude nothing no longer turns off the
  tag fast path.** `query_docs` keeps documents attributed to the caller's
  party or to nobody. When no document belongs to another party, it now
  skips the filter clause, so the tag clean fast path, the `.tagidx`
  sidecar and (with no attribution at all) compact tiers still run. Before
  this, every anonymous HTTP `/context` call passed a party and took none
  of them. The output is identical, and the own-party +0.5 bonus is kept.
  Probe on a copy of the v0.14 SWE-bench bed (33,309 genes, 0 attribution
  rows, 60 needles, one run per arm): the tag fast path ran on 0 of 60 HTTP
  queries before and 60 of 60 after, with the same delivered ids in every
  arm. The latency change on that bed is within noise (in-process p50
  201.3 → 192.3 ms). Larger beds were not measured.
- **Fixed: `CYMATIX_PARTY_ID` now sets `[session] default_party_id`.** It
  was documented as the preferred way to set it, but the config loader never
  read it. Env wins over toml, as for the other `CYMATIX_*` overrides. It is
  also now the first source of the party name for attribution on the server
  and in the memory syncer, as it already was for MCP presence.
- **Changed: `CYMATIX_DEVICE` is no longer both the hardware pin and the
  party name.** New `CYMATIX_HARDWARE_DEVICE` is the hardware pin
  (`auto`/`cuda`/`rocm`/`mps`/`cpu`) and `CYMATIX_PARTY_ID` is the party
  name. `CYMATIX_DEVICE` is still read, by value: a hardware device name
  still pins the device, any other value is still the party name. What
  changed for it: a device name such as `cpu` is no longer also used as the
  party (attribution falls through to `CYMATIX_PARTY` or the hostname), and
  a party name no longer logs "Invalid CYMATIX_DEVICE" at startup (the MCP
  install snippets set `CYMATIX_DEVICE=<party-id>`). MCP ingest now resolves
  `CYMATIX_PARTY_ID` before `CYMATIX_DEVICE`, the same order as presence
  (one resolver, `identity/party.py`).
- **Fixed: a `party_id` is normalised the same way on every route.**
  `/context`, `/fingerprint` and the chat proxy now trim and lowercase a
  given `party_id` (and an authenticated principal's), as `/ingest` does.
  `/ingest` itself registered the lowercased party but attributed the
  document under the caller's original case, so `party_id="Alice"` could not
  find what `party_id="Alice"` ingested; it now attributes the normalised
  value. The MCP server also lowercases the party it sends, so a host whose
  name has capitals (Windows) finds what it ingested. Existing rows stored
  with capitals are not rewritten.
- **Fixed: one document write no longer turns off the native search path.**
  Any write marked `<db>.tagidx` and `<db>.tantivy` stale, and only
  `cymatix ingest` rebuilt them, so after a server `/ingest`, MCP ingest,
  folder sync or saved chat turn every query read SQLite and FTS5. On ERB
  947k one new document took p50 from 61 to 1,814 ms and delivered recall
  from .770 to .732. Now SQLite triggers log changed documents
  (`sidecar_delta`), queries keep using the existing BM25 index with those
  documents searched from memory (up to 5,000), and the server rebuilds stale
  sidecars in the background. It never creates a sidecar a store lacks. New
  key `[ingestion] sidecar_refresh_quiet_s = 30.0` (0 = never;
  `build_sidecars_on_ingest = false` also turns it off). With the fix, ERB
  after one write: .770 delivered, p50 387 ms, and 70 ms once refreshed.
  Clean stores return identical results. Needs a rebuilt `cymatix_native`;
  an older build keeps the old fallback. Receipt:
  `docs/benchmarks/2026-12-20-sidecar-live-writes.md`.
- **Fixed: text edited in place was served stale from the BM25 sidecar.** An
  `UPDATE` of a document's content (compaction does this) did not mark the
  sidecar stale.
- **Fixed: rebuilding a sidecar while this process is searching it** could
  fail on Windows with "Access is denied".

- **Removed: the Headroom Kompress splice compressors.** The splice stage
  sent any over-budget document to Headroom's Kompress model (or its log,
  diff and code compressors) whenever `headroom-ai` was importable, which
  the `codec` and `all` extras install. Every published board ran with them
  off (`CYMATIX_DISABLE_HEADROOM=1`), so the shipped path and the measured
  path could differ. The splice stage now always runs the model-free
  query-aware trim, moved unchanged to `encoding/splice_trim.py`;
  `encoding/headroom_bridge.py` re-exports it for old imports.
  `CYMATIX_DISABLE_HEADROOM` is no longer read, and `/admin/components` no
  longer lists a `headroom` decoder. The launcher's optional Headroom proxy
  (`[headroom]`) is unchanged, and the `codec` extra still installs it.
  **Receipt (BASELINES row `2026-12-10-remove-kompress`):** with
  `headroom-ai` installed and `CYMATIX_DISABLE_HEADROOM` unset, all 10 board
  beds (7,039 questions) are EXACT against beta run with Kompress off: 0
  differences in first-gold rank, delivered ids, delivered characters and
  delivered gold.
- **Docs: README refreshed for v0.14.** The tests badge reads 5,900+ and a
  v0.14 release badge replaces the LLM-free pipeline badge. The proof text
  and full board cite the v0.14.0 release board. New sections: Dependencies
  (core, native kernels, and a collapsed table of extras, opt-in retrieval
  paths and `[ingestion]` settings), a readiness checklist, and License and
  built on. The gotchas are re-checked, collapsed and extended; the pipeline
  diagram drops the removed additive fusion and, after #632, Kompress;
  "How this was built" is removed. No code or default changes.
- **Added: a Plugins page in the launcher dashboard and desktop app.** A new
  **Plugins** tab (and a **Plugins…** tray entry in the desktop app) lists
  installed plugins, enables or disables them (`[plugins] disabled` in
  `cymatix.toml`), and installs, updates and uninstalls signed directory
  plugins from a catalog. Every bundle is verified with the loader's own
  signature and file-hash checks in a staging folder before it is moved into
  the plugin directory; a refused bundle changes nothing. An optional Cymatix
  account sign-in (device flow, token kept only in the OS keyring) unlocks
  plugins that need one, such as Cymatix Pro; core works fully without
  signing in. Changes apply on restart; the desktop app restarts the engine
  from the page. New key `[plugins] account_base = "https://cymatix.tech"`,
  new launcher routes under `/api/plugin-manager/`, and `keyring` joins the
  `launcher` and `plugins` extras. Note: no plugin publisher key is trusted
  yet (`plugins/trusted_keys.py` is empty), so installs are refused until
  one is added.
- **Security: the launcher's plugin routes now check the client address, not
  only the `Host` header.** On a launcher started with a non-loopback
  `--host` and no `CYMATIX_LAUNCHER_TOKEN`, a remote client that sent `Host:
  localhost` could reach `/api/plugin-manager/*` and `/api/plugins/*` and see
  plugin panels. These now need a loopback client address as well, with or
  without a launcher token. The default `127.0.0.1` bind was not reachable
  this way. The core dashboard still serves a non-loopback `--host`.
- **Security: the launcher's benchmark routes now check the client address,
  not only the `Host` header.** `/api/bench/*` had the same gap as the plugin
  routes: on a launcher started with a non-loopback `--host` and no
  `CYMATIX_LAUNCHER_TOKEN`, a remote client that sent `Host: localhost` could
  start runs and change the connector configuration. Every bench route now
  needs a loopback client address as well, with or without a launcher token,
  and no longer accepts a missing `Host` or `Host: testserver`. The Benchmark
  tab therefore works only from the machine the launcher runs on. The default
  `127.0.0.1` bind was not reachable this way.
- **Fixed: a non-loopback MCP HTTP forward-auth listener could front an open
  upstream (#618).** With `CYMATIX_MCP_FORWARD_AUTH=1` and no
  `CYMATIX_MCP_HTTP_TOKEN`, the MCP layer accepts any non-empty bearer and
  leaves validation to the upstream cymatix server. `cymatix mcp serve
  --http` on a non-loopback address now sends an unauthenticated `GET
  /stats` to the upstream first and refuses to start unless it gets 401 or
  403; an unreachable upstream also refuses. Loopback binds, and listeners
  that set a local token, are unchanged and send no probe.
- **Fixed: long queries could return different results from one process to
  the next.** The filename anchor uses at most 64 distinct query terms and
  picked them in set order, which follows Python's per-process hash seed. It
  now keeps the first 64 in the caller's order. Results for shorter queries
  do not change.
  **Receipt (BASELINES row `2026-12-09-filename-anchor-hashseed`, 10 lean
  beds, 7,039 questions, two hash seeds):** before, the two seeds disagreed
  on the first-gold rank of 120 questions and the delivered ids of 386; now
  0 and 0. Delivered gold moves +10/−6 against either old seed, which is not
  significant (p = 0.45).

## 0.14.0 (2026-12-09)

- **Breaking: the retired encoder paths and killed retrieval arms are
  removed (#593, PRs #595, #597, #606, #611, #615, #616).** BGE-M3 dense,
  SPLADE, SEMA and the cold tier, the COVER walk, the PKI tier, additive
  fusion, the legacy blend and the Python encoder daemon are gone. All were
  off by default, and 0.13.2 deprecated their switches. Each switch still
  parses, is ignored, and warns once (`_REMOVED_KNOBS`); old stores open
  unchanged. Their tuning keys are gone and now load as unknown keys. The
  `[encoder_daemon] url` stays, rerank only, for `native/rerank-daemon`. The
  last tree with the removed code is tag `tombstone/encoders-v0.13.1`, and
  0.13.3 is the last release that ships it. The `embeddings` extra is a
  deprecated alias for the new `plr` + `rerank` extras. Entries per PR
  follow.
  **Receipt (release board, 10 lean beds, BASELINES row
  `2026-12-09-v0140-release-board`, 7,039 questions):** at shipped defaults
  0.14.0 matches beta before the removals exactly on every question of all
  10 beds (same bed copies and sidecars: 0 rank and 0 delivered-id
  differences). The opt-in accuracy arms still run on 0.14.0 and reproduce
  the 2026-12-08 sweep within ±1 delivered per bed: bge-reranker-v2-m3 with
  `query_window` delivers +527/−224 over the fast default, and with the
  cascade +643/−267 (lean ERB .770 → .826; CodeRAG docs loses,
  .309 → .262).
- **EXPERIMENTAL: per-request retrieval profiles (#625).** A caller can name
  a `[retrieval_profiles.<name>]` bundle with `retrieval_profile` on `POST
  /context`, `POST /context/packet` and the MCP context tools. That one
  request runs with the bundle's allowlisted query-time `[retrieval]` /
  `[budget]` knobs on the same store and sidecar; concurrent requests keep
  the configured values. Only `[retrieval_profiles.default]` (no knobs)
  ships. Unknown keys and keys bound at ingest, store construction or
  sidecar build fail the config load; an unknown profile name returns 400.
  Deliveries under a named profile are elided only against that profile's
  own earlier deliveries. With no profile named, lean ERB 947k is
  per-question exact against beta before the change. The allowlist dropped
  `pki_weight`, `sema_boost_weight` and `dense_weight` in this release,
  along with the tiers they weighted.
- **Saved opt-in accuracy profile and the 2026-12-08 retrieval config sweep
  (#626).** `benchmarks/dogfood/erb/configs/accuracy_bge_m3_qw_cascade.toml`
  runs bge-reranker-v2-m3 through the Rust rerank daemon with
  `rerank_pair_text = "query_window"`, the 24 → 50 → 200 cascade and a 200
  BM25 shortlist. It is not a default. Write-up:
  `docs/benchmarks/2026-12-08-retrieval-config-sweep.md`; the profile is
  regenerated from this release's `cymatix.toml`, so it sets no removed key.
- **Rust rerank daemon: opt-in `--length-sort` (#627).** Default off. It
  scores a request's pairs in length order so batches pad less, then
  restores request order. CosQA with the accuracy profile: p50 376 → 297
  ms, first-gold rank unchanged on 500 of 500 questions.
- **Fixed: know-confidence fitting on scikit-learn 1.10 (#628).** 1.10
  removed `LogisticRegression(penalty=...)`; both fit sites use the
  defaults, which give the same model on 1.9 and 1.10. CI pins
  `scikit-learn>=1.9,<1.11`.
- **Removed: additive fusion and the legacy blend (#593, PR F).** RRF has
  been the default since 2026-07-06 (SIKE Run-2: +12pp gold-document
  delivery over additive), and `scale_relative` the default blend since
  2026-07-13. This is the last #593 removal. Gone:
  - the store's `fusion_mode` argument and its additive ranking branch;
    `query_docs` always fuses by RRF
  - the `"legacy"` mode of `scoring/blend.py` (`VALID_BLEND_MODES` is now
    `scale_relative` / `off`)
  - the cross-shard global-IDF lexical splice (#182,
    `CYMATIX_SHARD_GLOBAL_IDF`): it only ran on additive per-shard scores.
    `KnowledgeStore.rescore_lexical_global_idf` and the router's
    `_compute_global_idf_map` go with it; the variable now warns once and the
    scalar per-shard IDF correction runs (owner decision)
  - `benchmarks/diag_rrf_tier_breadth.py`,
    `benchmarks/diag_global_idf_counterfactual.py` and
    `scripts/receipt_264_265_shard_rank_merge.py` (additive-only), the
    `fusion=additive` ladder arm, and the additive default arms of the
    `bench_chain` sweeps

  `[retrieval] fusion_mode = "additive"` and `blend_mode = "legacy"` still
  parse (old configs load), warn once, and serve RRF with the
  `scale_relative` blend. Any other `fusion_mode` value but `"rrf"` now fails
  at config load (it used to fail at store construction). Every #593 knob is
  now in `_REMOVED_KNOBS`; none still takes effect.

  Unchanged:
  - **The additive score-scale label.** The sharded adapter still declares
    `_fusion_mode = "additive"` for the BM25-scale scores the router
    publishes, and `pipeline/tier_logic.py` still applies its absolute floors
    to them. That is a score scale, not the removed fusion mode.
  - **`rerank_combinator = "additive"`** is a combinator name and stays.
  - **`genes_fts_vocab`** is still created on new stores (a zero-storage view).
  - The launcher switchboard shows `fusion_mode` as `rrf` whatever the config
    says, since that is what runs.

  Receipt docs: `docs/benchmarks/BASELINES.md` and the 2026-08-14 encoder
  isolation curve now point at tag `tombstone/encoders-v0.13.1` for the
  retired arms.

  Packaging: no extra pulls `sentence-transformers` any more (nothing
  imports it after #593). Two new extras name what is left: `plr` (`numpy`,
  `joblib`, `scikit-learn`: the PLR packet-confidence head, which ships on
  but used to have no extra declaring `joblib` or `scikit-learn`) and
  `rerank` (`torch`, `transformers`: the in-process cross-encoder rerank).
  `embeddings` stays one release as a deprecated alias for `plr` + `rerank`,
  so an existing `[embeddings]` install keeps numpy and torch. `all` swaps
  `sentence-transformers` for `joblib` + `scikit-learn`. The non-required
  weekly CI job no longer runs `tests/test_sema.py` (deleted in PR D) and now
  installs `rerank,nli,plr`.

- **Removed: the COVER-edge walk and the Tier-0 path-key index (PKI) (#593,
  PR E).** The W2.1 COVER walk shipped inert and was killed by its own
  receipt (PR #408: walk mass went to hubs, not gold). PKI has been off by
  default since 2026-08-17 (#370: -1 delivered needle at n=469). Gone:
  - `retrieval/cover_walk.py`, the walk's eps_band rerank class and
    append-below-head block in `query_docs`, and `last_cover_walk_diag`
  - the Tier-0 PKI read in `query_docs`, the ingest-time `path_key_index`
    writes (`sync_path_key_index`, the store's `pki_write` argument and the
    bed builder's `CYMATIX_BFM_PKI_WRITE`), and `scripts/backfill_path_key_index.py`
  - the `cymatix_pki_candidates` and `cymatix_pki_pairs_skipped_total`
    metrics, and the `pki_enabled` row on the launcher switchboard
  - the `no_pki` / `pki_on` ablation-ladder arms and the ladder's per-needle
    `cover_walk` record field

  `[retrieval] cover_walk_enabled` and `pki_enabled` still parse (old configs
  load) but are ignored and warn once. The tuning keys are deleted outright;
  an old config that sets one gets the loader's "Unknown keys" warning:
  `[retrieval] pki_weight`, `cover_walk_seed_m`, `cover_walk_hops`,
  `cover_walk_gamma`, `cover_walk_degree_cap`, `cover_walk_frontier_cap`,
  `cover_walk_append_slots`, `cover_walk_append_min_mass`,
  `cover_walk_band_weight`.

  Unchanged:
  - **Old stores.** The `path_key_index` table stays readable and new stores
    still create it (empty), so the schema is the one older builds expect.
    `POST /admin/compact-pki` keeps working as the reclaim path; it no longer
    refuses `drop=true`, since nothing reads the table (Runbook 10).
  - **COVER edges.** Ingest still builds the relation=5 `gene_relations`
    edges and the reverse-adjacency index; nothing reads them at query time.
  - **Tier labels.** `pki` stays in the PLR, CWoLa, know-decision and
    know-lane feature lists; it never fires now.
  - **Compact tag tiers.** PKI no longer blocks the compact (Rust) tag-tier
    mode. At shipped defaults it was already off; a store built directly
    with the old constructor default (PKI on) can now take the compact path.

  The last tree with all of this is tag `tombstone/encoders-v0.13.1`.

- **Removed: SEMA (MiniLM) ingest embeddings, the Tier-4 SEMA re-rank, and
  the cold tier (#593, PR D).** SEMA has been off by default since 2026-08-19
  (#371: the 829k read-gate cell was a wash, +1 delivered needle, PR
  #399/#400). The opt-in cold tier searched heterochromatin documents by
  SEMA vector, so it goes with it. Gone:
  - `backends/sema.py`, `backends/sema_codec.py` and `scripts/backfill_sema.py`
  - the ingest-time SEMA encode (in `ingest`, `ingest_many` workers, `learn`
    and `consolidate`), and the Tier-4 `sema_boost` / `sema_cold` blocks in
    `query_docs` with their vector caches and vectorless gate
  - the cold tier: `query_cold_tier`, the `_retrieve` fallthrough, and the
    Stage-7 cold peek behind `MissBlock(reason="cold")`
  - `POST /admin/sema/rebuild`, the SEMA rebuild in `/admin/reload` and
    `/admin/swap-db`, and the `sema` entry in `/admin/components`
  - the `SemaCodec`, `SemaPrime`, `PRIMES` and `PRIME_COUNT` package exports
  - `benchmarks/bench_external_retriever.py` and
    `benchmarks/dogfood/erb/sema_readgate_cell.py`

  `[ingestion] sema_embed_on_ingest` and `[context] cold_tier_enabled` still
  parse (old configs load) but are ignored and warn once. The tuning keys are
  deleted outright; an old config that sets one gets the loader's "Unknown
  keys" warning: `[ingestion] sema_model`, `[retrieval] sema_boost_weight`,
  `sema_cold_weight`, `[hardware] sema_device`, `[context]
  cold_tier_min_hot_genes`, `cold_tier_k`, `cold_tier_min_cosine`.

  Kept for compatibility, now inert:
  - **`include_cold`** is still accepted by `/context`, `/fingerprint`,
    `build_context` and `CymatixSession.query`, and ignored. The
    `cold_tier_used` / `cold_tier_count` response fields stay, always
    `false` / `0`.
  - **Neighbors.** `GET /debug/neighbors`, `cymatix neighbors`,
    `CymatixSession.neighbors` and the `cymatix_neighbors` /
    `cymatix_document_neighbors` MCP tools were a SEMA vector search; they
    keep their response shape and always return no neighbors.
    `/debug/resonance` keeps its fields; `query_sema` is null and
    `neighbors` empty.
  - **`cymatix ingest --okf --deterministic`** is accepted and has no effect:
    ingest no longer writes float embeddings at all.

  Unchanged:
  - **Old stores.** `genes.embedding` stays. Stored vectors still read back
    onto `Gene.embedding` (TCM uses them) and a re-upserted gene keeps its
    vector; nothing computes new ones. The decode moved to
    `cymatix_context/embedding_blob.py`. The `cwola_log.query_sema` /
    `top_candidate_sema` columns stay and are written NULL.
  - **Tier labels.** `sema_boost` and `sema_cold` stay in the PLR, CWoLa,
    know-decision and know-lane feature lists so recorded traces and the
    trained PLR model read the same way; they never fire now.
  - **Know inputs.** `lexical_dense_agree` can no longer be produced (no
    dense-type lane is left), so `producible_inputs` never lists it.
  - **Ray-trace theta** read its direction scores from the SEMA cache; it now
    always samples uniformly, which is what it already did on every store
    without a built cache.
  - **Compact tag tiers.** SEMA no longer blocks the compact (Rust) tag-tier
    mode; at shipped defaults it was already off, so defaults are unaffected.

  Script changes: `scripts/backfill_seeded_edges.py` uses the no-vector edge
  weight for every pair; `ablation_ladder.py` drops the `no_sema` and
  `no_cold_tier` arms; `bench_cymatix_rag_composition.py` reports its SEMA
  cell unavailable.

  The last tree with all of this is tag `tombstone/encoders-v0.13.1`.

- **Removed: SPLADE sparse expansion (#593, PR C).** Off by default since
  2026-08-16 (n=469 receipts on the 829k blob measured query-side SPLADE
  null-to-negative against the lexical floor, and the expansion index added
  nothing passively). Gone:
  - `backends/splade_backend.py`
  - the Tier 3.5 SPLADE tier in `query_docs`
  - the ingest-time SPLADE write (`storage.indexes.sync_splade_index`), the
    #164 size-aware auto-toggle (`resolve_splade_enabled`) and the
    `splade_sparse` argument of `KnowledgeStore.upsert_doc`
  - the `splade` admin component, the launcher's `splade_enabled` switchboard
    row and chip, and the `splade` batch-size key in the hardware table
  - `benchmarks/sweep_splade_scale_curve.py` and `benchmarks/cb_score_splade.py`

  `[ingestion] splade_enabled` still parses (old configs load) but is ignored
  and warns once. The SPLADE tuning keys are deleted outright; an old config
  that sets one gets the loader's "Unknown keys" warning:
  `[ingestion] splade_model`, `splade_content_cap`,
  `splade_auto_enable_below_genes`, `splade_auto_disable_above_genes`,
  `[retrieval] splade_weight`, `splade_df_cap_fraction`,
  `[hardware] splade_device`.

  Unchanged:
  - **Old stores.** They keep their `splade_terms` and `splade_term_df`
    tables and open unchanged; `delete_gene` still sweeps a deleted
    document's `splade_terms` rows. New stores no longer create the tables.
  - **Tier labels.** `splade` stays in the PLR, CWoLa and know-lane feature
    lists so recorded traces and the trained PLR model read the same way;
    it never fires now.
  - **Compact tag tiers.** SPLADE no longer blocks the compact (Rust) tag-tier
    mode; at shipped defaults it was already off, so defaults are unaffected.

  Script changes:
  - **`scripts/build_fixture_matrix.py`** drops the batched SPLADE encode and
    the `CYMATIX_BFM_SPLADE` switch (bench beds were already SPLADE-dark by
    default); `_drain_with_batched_splade` keeps its name for its callers.
  - **`ablation_ladder.py`** drops the `no_splade`, `no_splade_no_pki` and
    `splade_on` arms.

  The last tree with all of this is tag `tombstone/encoders-v0.13.1`.

- **Removed: BGE-M3 dense retrieval, dense ingest and the ANN gate (#593, PR B).**
  Off by default since 2026-08-15 (four-scale isolation receipts measured
  dense displacing gold at every scale). Gone:
  - `backends/bgem3_codec.py`
  - the dense tier in `query_docs`
  - `query_docs_ann` with its threshold gate, dense pool floor and
    margin-over-random calibration
  - the dense matrix and the ingest-time dense encode
  - the sharded stubs, the `dense_bgem3` admin component, the
    `cymatix_ingest_vram_bytes` gauge and the `gemma` extra
  - `scripts/backfill_bgem3_v2.py`, `scripts/bench_dense_recall_latency.py`
    and eleven dense-only benchmark scripts

  `[retrieval] dense_embedding_enabled` and `[ingestion] dense_embed_on_ingest`
  still parse (old configs load) but are ignored and warn once. The dense and
  ANN tuning keys are deleted outright; an old config that sets one gets the
  loader's "Unknown keys" warning: `dense_embedding_dim`, `dense_model`,
  `ann_*` (5), `dense_pool_floor_genes`, `dense_pool_size`, `dense_weight`,
  `dense_additive_weight`, `dense_additive_min_cosine`,
  `semantic_dense_additive_weight`, `semantic_broaden_routing`,
  `[ingestion] dense_passage_char_cap`, `[hardware] dense_device`.

  Unchanged:
  - **Wire fields.** `agent.ann_threshold_mode` on `/context` and
    `calibration.ann_threshold_mode` on `/health` keep their keys, frozen at
    `"absolute"` (deprecated).
  - **`query_type`.** Still accepted end to end, and inert.
  - **Old stores.** They keep their `embedding_dense_v2` column,
    `idx_genes_dense_v2_hot` index and `genome_calibration` table and open
    unchanged. New ingests leave the column NULL, as default ingest always did.
  - **`dense_cosine` histogram.** It keeps its name; only the cold-tier SEMA
    arm records to it now.

  Script changes:
  - **`scripts/calibrate_thresholds.py`** is floors-only (report `version` 2;
    `--genome` optional and recorded for provenance only).
  - **`scripts/build_fixture_matrix.py`** no longer runs a dense backfill, so
    new bench beds are smaller and carry NULL dense columns (`bed_bytes`
    changes; retrieval at defaults never read them). Its shard salvage now
    requires an explicit `<shard>.db.complete` marker instead of "100% dense
    coverage"; shards built before this change carry no marker and are
    rebuilt rather than trusted.
  - **`ablation_ladder.py`** drops the `no_dense` and `dense_on` arms.

  The last tree with all of this is tag `tombstone/encoders-v0.13.1`.

- **Removed: the Python encoder daemon and its dense, SPLADE and SEMA routes
  (#593, PR A).** `cymatix_context.encoder_daemon` is gone, along with the
  remote branches in the dense, SPLADE and SEMA seams; those encoders run
  in-process. The cross-encoder rerank seam keeps its remote branch:
  `backends/encoder_client.py` is now a rerank-only client (`/ready` and
  `/encode/rerank`), and `[encoder_daemon] url` / `CYMATIX_ENCODER_URL` point
  it at a server such as `native/rerank-daemon`. The url is not deprecated.
  The bench harnesses that only served the Python daemon
  (`encoder_daemon_capacity.py`, `check_encoder_receipts.py`, `rerank_ab.py`)
  are removed too. `ablation_ladder.py` receipts keep their remote-url field,
  always empty now. `/admin/components` keeps its `transport` field, always
  `null` now. The last tree with the Python daemon is tag
  `tombstone/encoders-v0.13.1`.

## 0.13.3 (2026-12-08)

- **No retrieval change from 0.13.2.** Shipped defaults are unchanged, and
  everything new is opt-in library code with no caller in the request path.
  Release board on the 10 lean beds (7,039 questions, v2 Tantivy sidecar,
  shipped `cymatix.toml`): lean ERB 947k, CosQA and CodeRAG solutions match
  the v0.13.2 witness exactly. On the other seven beds, 0.13.3 and the
  0.13.2 tree match exactly when run on the same sidecar. Against the
  v0.13.2 receipts they differ only in tie order from rebuilding the sidecar
  (the 0.13.2 tree rebuilt shows the same differences): at most 2 rank
  changes per bed and −1 delivered (EnronQA v2). The board also records
  r@1/3/12/50/200 and latency per bed. BASELINES row
  `2026-12-08-v0133-release-board`.
- **EXPERIMENTAL `AdaptiveNeuralPolicy`** (`retrieval/tight_packet.py`,
  #603): picks a 0–4 document packet from cross-encoder logits plus a BM25
  rank prior. No config knob and no pipeline caller. The presets were tuned
  offline on ERB 947k, and no pipeline receipt exists yet.
- **EXPERIMENTAL `run_depth_cascade`** (`retrieval/depth_cascade.py`, #607):
  an offline helper. It runs the same 24 → 50 → 200 slices as the pipeline
  cascade (`[retrieval] rerank_cascade_depths` / `rerank_cascade_tau`, #610)
  by reusing `run_cascade`, then applies the adaptive packet pick. The
  `depth_cascade_*` config keys from the original PR were removed because
  nothing read them.
- **Rust rerank daemon:** FP16-exported ONNX rerankers that emit f16 logits
  are now widened to f32 instead of failing the request (#603).

## 0.13.2 (2026-12-08)

- **Release gate: merged-stack witness against v0.13.1, shipped with two
  named regressions.** The merged stack (`ba2caa02`; this release adds only
  #619's route auth and #621's docs on top) was graded with its shipped
  `cymatix.toml` and a native extension built from the same tree (ABI 10).
  It was paired per question against the v0.13.1 release witness on the same
  bed files. **SQLite FTS5 path, 11 beds:** delivered +554/−270 over 7,509
  questions. **Fresh v2 Tantivy sidecar, 10 beds** (what `cymatix ingest` now
  builds): +587/−221 over 7,039. r@1 rises on every bed, for example LoCoMo
  .068 → .314, EnronQA v2 .246 → .662, lean ERB 947k .311 → .526. **SWE-bench
  (.638 → .585) and MULoc (.484 → .409) regress on the v2 path.** Reverting
  #602's BM25 terms plus #599's rerank and fusion weights reproduces v0.13.1
  exactly on both beds, but reverting the terms change alone nets −32 over
  the board on the v2 path. The owner shipped as is; the regressions are
  tracked in #620. BASELINES row `2026-12-07-v0132-merged-stack-witness`.
- **Needs a native rebuild:** `cymatix_native` moves to ABI 10 (v2 Tantivy
  schema). An older extension is ignored with a warning (`native.status()`
  reports the ABI mismatch). Until it is rebuilt, retrieval uses the Python
  paths and SQLite FTS5 instead of the Tantivy sidecar.
- **MCP HTTP forward-auth** (`CYMATIX_MCP_FORWARD_AUTH=1`, #613) leaves token
  checks to the upstream cymatix server. Use it on a non-loopback address
  only when that server requires auth (#618).

- **Changed default: long-query FTS5 escape off.** `[retrieval]
  long_query_fts5_fallback = false` (was true since #599). On the lean ERB
  947k bed it sent 452 of 470 questions to SQLite FTS5 and raised p50 from
  150 ms to 3,119 ms at 10 workers (470 questions in 149 s instead of 17 s).
  Turning it off moved delivered 0.7319 → 0.7255 (+7/−10 needles). FTS5 here
  does not stem: it uses SQLite's default tokenizer, and the difference from
  Tantivy is that its text also holds each document's source path and tags.
  Set it back to true to opt in. BASELINES row
  `2026-12-06-long-query-escape-off`.
- **Changed default: new Tantivy sidecars use the v2 multi-field schema
  (native ABI 10).** `[retrieval] tantivy_schema = "v2"` (default; `"v1"` is
  the legacy single field) builds the `.tantivy` sidecar with three fields: `body_exact` (unicode61, as v1),
  `body_stem` (split on punctuation and `_`, English Porter stem) and `meta`
  (gene_id + source_id path parts). `tantivy_exact_boost` /
  `tantivy_stem_boost` / `tantivy_meta_boost` (1.0 / 1.0 / 1.0) weight the
  fields at query time; v1 sidecars ignore them. The schema is read at build
  time (`rebuild_sidecars`); searches detect it from the index. Raw Tantivy on
  the lean ERB 947k bed: r@12 0.743 → 0.764, p50 61 → 37 ms, with the boosts
  tuned on those same needles. The native extension must be rebuilt
  (ABI 9 → 10). Ported from a prototype in issue #608's session, without its
  v1 stemmer, phrase boost and top-k term pruning, which measured worse.
  On the 10-bed board (long-query escape off, v1 vs v2 sidecar on the same
  bed copy) v2 delivered +160/−42 over 7,039 questions: 9 beds up or flat,
  EnronQA padded .888 → .884 (+4/−6), lean ERB 947k .726 → .762; p50 flat or
  lower everywhere (BASELINES `2026-12-07-tantivy-v2-board`). That board ran
  at boosts 1.0 / 0.35 / 0.5, picked on ERB. A per-bed sweep on the same ten
  beds (14 boost settings) then set equal weights: delivered +122/−33 and
  r@1 +86/−44 against 1.0 / 0.35 / 0.5, no bed net-negative, lean ERB
  .762 → .770 (+9/−5); interleaved raw search latency on lean ERB unchanged
  (p50 29.9 → 29.2 ms) (BASELINES `2026-12-07-tantivy-v2-boosts`). An existing
  sidecar keeps its schema until it is rebuilt; set `tantivy_schema = "v1"`
  and rebuild to go back.
- **Fixed: Tantivy sidecar builds failed on Windows for larger stores.**
  Background merge threads outlived the index writer and kept files open, so
  the swap of the finished sidecar into place raised `WinError 5` (EnronQA
  padded, 596,707 documents, failed every time). The build now waits for
  merges before returning.
- **EXPERIMENTAL opt-in: cross-encoder depth cascade.** `[retrieval]
  rerank_cascade_depths` (default `[]` = off), `rerank_cascade_tau` (3.6) and
  `rerank_pair_text` (`"summary"` default, or `"query_window"`). With a
  cross-encoder named in `rerank_model`, the rerank stage scores fused ranks
  1–24, then 25–50 and 51–200 only while the best score is below tau; only the
  scored prefix is reordered. Ignored for `rerank_model = "coverage"`.
  Defaults leave retrieval unchanged (beta vs this branch: 0 differences on
  delivered, ranked and packet text over the 470 lean ERB questions).
  Measured on lean ERB 947k with bge-reranker-v2-m3 through the Rust rerank
  daemon (`CYMATIX_ENCODER_URL`), one worker: delivered 0.732 → 0.791
  (+33/−5), r@1 0.494 → 0.615, p50 +317 ms, with `rerank_pair_text =
  "query_window"`. With the default `"summary"` text the same model loses
  (delivered 0.647, r@1 0.226), so set both. No BASELINES row yet; ERB only.

- **feat(security): enterprise plugin seams and opt-in HTTP hardening
  (#613).** New plugin types in `cymatix_context/plugins/api.py`
  (`Principal`, `AuthzDecision`, `QueryScope`, `AuditEvent`, `IngestDecision`)
  and optional hooks (`authenticate`, `authorize`, `retrieval_scope`,
  `ingest_policy`, `on_audit_event`, `classify_route`, `server_routes`).
  New `[server]` options, all off by default: `require_auth`,
  `max_request_bytes`, `rate_limit_rpm`, `cors_allowed_origins` (a wildcard
  is refused under `require_auth`), `trusted_hosts`. With a scope plugin, a
  fail-closed `QueryScope` filters every retrieval path, and `/ingest`,
  `/sessions`, `/hitl/recent` and `/trace/*` are bound to the caller's org.
  Only the global `admin` role crosses orgs. `org_admin` is held to its own
  org: it cannot ingest, register a session or emit a HITL event under
  another org's `org_id` or party, or claim an existing party with no org,
  and it does not pass the `admin_token` gate on global operations
  (`/admin/*`, `/consolidate`). An authenticated principal with no `org_id`
  sees nothing. Nothing
  changes without a plugin and with the shipped config.
  **MCP HTTP forward-auth** (`CYMATIX_MCP_FORWARD_AUTH=1`) accepts any bearer
  token at the MCP layer and leaves validation to the upstream cymatix
  server. Use it on a non-loopback address only when that server requires
  auth. A startup check is tracked in #618.
- **feat(mcp): tool annotations, more install hosts, MCPB builder (#614).**
  All 25 MCP tools carry `ToolAnnotations` (read-only, destructive,
  idempotent, open-world hints). `cymatix mcp install` adds `vscode`,
  `windsurf`, `antigravity`, `qwen-code`, `kimi-code` and `codex`.
  `scripts/build_mcpb.py` builds and validates Claude Desktop MCPB v0.3
  archives.
- **Fixed: PLR confidence was silently off on scikit-learn 1.9 (#617).** The
  shipped `training/models/stacked_plr.joblib` pickled a scikit-learn 1.8
  model and failed to load on 1.9 (`No module named '_loss'`), so
  `/context/packet` never carried `plr_confidence` although `[plr] enabled =
  true`. The artifact is now schema v2: the same fitted trees stored as plain
  data and scored with numpy (`PortableGBDT`). It is bit-exact against the
  old model on 5,001 probe vectors under scikit-learn 1.8.0. Loading no
  longer needs scikit-learn. v1 artifacts are rejected; convert them with
  `scripts/pwpc/convert_plr_v1_to_v2.py`.
- **Fixed: the Rust rerank daemon builds, and `[encoder_daemon] url` stays
  (#604).** `native/rerank-daemon` did not compile (unpinned `ort` resolved
  to an incompatible rc). `ort` is now pinned to `=2.0.0-rc.15`,
  `Cargo.lock` is committed, and CI runs `cargo check --locked` on the
  crate. Its default port moves 11438 → 11440, because 11438 is the
  launcher UI. The README names the env var `CYMATIX_ENCODER_URL`.
  `[encoder_daemon] url` is no longer a deprecated knob, since it is how
  cymatix reaches this daemon for rerank.
- **Changed defaults: BM25-dominant fusion and model-free coverage rerank
  (#599, #602).** `[retrieval] fts5_weight = 12.0` (was 3.0),
  `tag_exact_weight = 1.0` (was 3.0), `tag_prefix_weight = 0.5` (was 1.5),
  `lex_anchor_weight = 0.75` (was 1.5); `rerank_enabled = true` with
  `rerank_model = "coverage"` (the stage was off; the coverage entry below
  predates this flip and still says "Default off"); `long_query_fts5_fallback
  = true` with `long_query_fts5_min_terms = 10` (queries with 10 or more BM25
  terms skip a fresh Tantivy sidecar for SQLite FTS5). BM25 terms are now
  built from the raw query text (#602). New opt-ins, off by default:
  `[retrieval] filing_scope_enabled`, `[budget] tight_packet_enabled`.
  Rankings change on every store; set the old values to go back. The wiki
  (Configuration, Pipeline) now documents these, and
  `test_caller_model_class`'s pre-Stage-5 archive records the one archived
  miss that delivers since #602 (idx 10, two JWT documents for "Sum all
  jwt-related expenses calculated last month.").
  **Receipt (release witness, BASELINES `2026-12-07-v0132-merged-stack-witness`):**
  paired per question against the v0.13.1 witness on its 11 beds, the 0.13.2
  stack delivers +554/−270 on the SQLite FTS5 path. With a fresh v2 Tantivy
  sidecar, the path `cymatix ingest` now builds, it delivers +587/−221 over 10
  beds; r@1 rises on all of them. **Two code beds lose:** SWE-bench
  .638 → .585 and MULoc .484 → .409 on the v2 path (.616 and .416 on FTS5). A
  diagnostic traced the losses to these changes: reverting them reproduces
  v0.13.1 exactly on both beds. Reverting the BM25-terms change alone does not
  recover them on the v2 path and costs other beds (+122/−154 over 10 beds).
  Tracked in #620.

- **Deprecated: retired encoder paths and killed retrieval arms (#593).**
  Eight knobs turn on paths that are off by default, each switched off by a
  receipt, and are scheduled for removal in the next release:
  `[retrieval] dense_embedding_enabled`, `[ingestion] dense_embed_on_ingest`,
  `[ingestion] splade_enabled`, `[ingestion] sema_embed_on_ingest`,
  `[retrieval] cover_walk_enabled`, `[retrieval] pki_enabled`,
  `[retrieval] fusion_mode = "additive"` and `[retrieval] blend_mode = "legacy"`.
  `[encoder_daemon] url` (and `CYMATIX_ENCODER_URL`) is not deprecated: it
  also routes the cross-encoder rerank seam, which `native/rerank-daemon`
  serves. Its dense, SPLADE and SEMA routing goes away with those encoders.
  Setting one still works in this release. It now logs a WARNING and raises a
  `DeprecationWarning` once per key per process, and `/admin/config-dump`
  lists it under `deprecated_knobs_set`. Nothing changes at defaults or with
  the shipped `cymatix.toml`. The last tree that still has these paths is tag
  `tombstone/encoders-v0.13.1` (v0.13.1, `118dcad8`); check it out to
  reproduce receipts that cite them. Existing stores keep their embedding
  columns and keep opening unchanged.
- **feat(ingest): fast-path ingest is the default (#591).** Four new
  `[ingestion]` keys, all on by default:
  - `tagger_impl = "rules"` swaps the spaCy pipeline inside the CPU tagger for
    a regex and word-list tagger (`tagger_rules.py`). On 600 cached ERB
    chunks it packed 99.0 → 3.1 ms per chunk (32x) and needs no spaCy model.
    It tags differently: domains matched on 600/600, but mean Jaccard against
    spaCy was 0.30 for entities and 0.15 for codons. **A store built with the
    rules tagger is a different bed from a spaCy-built one:** compare beds
    only after a paired rebuild, and pin `tagger_impl` in receipts. No
    retrieval A/B receipt for this default is cited yet. Opt back in with
    `tagger_impl = "spacy"` or `CYMATIX_TAGGER_IMPL=spacy` (needs the `cpu`
    extra and `en_core_web_sm`). Any other value is an error: in TOML at
    config load; in the env var, a warning at load and then a `ValueError`
    at the first tagging.
  - The other three are read only by the `cymatix ingest` CLI. Server
    `/ingest`, MCP ingest and `[sync]` are unaffected by them.
  - `defer_indexes = true` defers the secondary SQLite indexes on a parallel
    `cymatix ingest` of 50 or more files and rebuilds them once at the end
    (~2.75x faster writer at depth). `CYMATIX_DEFER_INDEXES=0` or
    `--no-defer-indexes` disables.
  - `build_sidecars_on_ingest = true` builds the native `<db>.tagidx` and
    `<db>.tantivy` sidecars after `cymatix ingest` when `cymatix_native` is
    installed, and does nothing without it. While `.tantivy` is fresh,
    query-time BM25 reads it instead of SQLite FTS5 (the v0.13.0 board
    measured Tantivy against FTS5 per bed), so a store built this way
    retrieves like the Tantivy column. `CYMATIX_BUILD_SIDECARS=0` or
    `--no-sidecars` skips the build; `CYMATIX_TANTIVY=0` keeps queries on
    FTS5.
  - `ingest_workers = 0` auto-sizes the worker pool for multi-file
    `cymatix ingest` from the CPU count (was serial); `1` = serial. The store
    is the same as a serial ingest. Single-file ingest stays in-process.
- **feat(retrieval): native fast paths on by default (#591).**
  `CYMATIX_NATIVE_SCAN_WORKERS` now defaults to auto (up to 4 Rust workers
  for candidate pools of 4,000 or more; was serial). The Tantivy sidecar is
  used only while fresh: a sidecar built by this release carries a
  generation stamp, and any later write to the store sends queries back to
  SQLite FTS5 until the sidecar is rebuilt. Sidecars without a stamp are
  used as before.
- **fix(session): delivery elision, TCM and `clean` resets are per explicit
  `session_id` (#591).** `/context`, `/context/packet` and
  `/context/refresh-plan` scope elision, TCM drift and `clean: true` resets
  to the caller's `session_id`, so one agent no longer elides another's
  documents or wipes its state. **Behaviour change:** the synthetic
  IP-bucketed session (`[session] synthetic_session_enabled`) is now used
  only for query-log bucketing. A request without a `session_id` gets no
  delivery elision and no TCM bonus; pass a `session_id` to keep elision
  across turns. A `clean` request without a `session_id` still resets every
  session.
- **feat(trace): packet trace is on by default (#592).** `[trace] enabled`
  defaults to `true` at the `metadata` level (keyed HMAC hashes, ids, ranks
  and timings, no raw query or chunk text), measured at ~0.3 ms per request
  p50 (`docs/specs/packet-trace-v0.md`). Traces go to `<genome dir>/traces`.
  Turn it off with `[trace] enabled = false` or `CYMATIX_TRACE_ENABLED` set
  to anything but `1`. The ablation ladder still traces only with
  `--trace-dir`.
- **feat(bed): opt-in file-level tag dedup for lean beds (#592).**
  `KnowledgeStore(file_tags=True)`, or `CYMATIX_BFM_FILE_TAGS=1` in the bench
  builder, skips a `promoter_index` (kind, tag) row already indexed for the
  same source file, and works with deferred secondary indexes. A
  constructor and bench knob, not a TOML key; off by default.

- **fix(retrieval): packet order no longer depends on earlier queries.** Each
  manager held one Temporal Context Model (TCM) context, drifted by every
  `build_context` call from every caller (read-only included), and its bonus
  re-sorts the top-k after the `max_genes` cut. So the ORDER of
  `expressed_gene_ids` depended on whatever the process had run before: on
  coir_csn_ruby, 79/400 needles reordered when the same needles ran in reverse
  (adjacent swaps; set and every rank metric unchanged). TCM drift is now kept
  per `session_id` (least recently used dropped past 256 sessions); a call
  without a `session_id` gets no TCM bonus and drifts nothing, and one
  session's history no longer reorders another session's packet.
  `reset_session_state()` drops every session's context; `/fingerprint` and
  the admin refiner calls are sessionless and so TCM-free. Ladder repro after
  the fix: serial vs reversed 0/400 differ. Bench callers (ladder, witness)
  pass no session, so their delivered order changes vs earlier receipts. The
  v0.13.1 11-bed board re-run on the fix (`b2eb3e91`, same config, env and
  native extension) against the v0.13.1 witness receipts (`ba0d3819`): delivered
  SET identical on all 6,509 questions; delivered rate, r@12 and every rank
  field identical on every bed (ERB 947k delivered 0.6809); only order moved —
  722/6,509 questions (`delivered_gene_ids`), 60 of them with a different
  `delivered_gold_rank` (LoCoMo 179/2378, CodeRAG solutions 92/663, CoSQA
  90/500, CodeRAG docs 83/709, FinanceBench 15/150, EnronQA v2 84/500,
  SWE-bench 10/489, MULoc 38/680, EnronQA padded 47/500, ERB 947k 38/470,
  ERB 947k lean 46/470).

## 0.13.1 (2026-12-04)

- **Release gate: merged-stack witness PASS, exact on all 11 beds.** The
  merged stack (`ba0d3819`, the same tree as this release's beta) with its
  shipped `cymatix.toml` and a native extension built from the same tree
  reproduces the 2026-12-02 v0.13.1 candidate witness exactly on the 10 README
  board beds plus the lean ERB 947k bed: 0 differences on every ranking and
  delivered field over 6,509 questions (ERB 947k delivered 0.6809). The one
  default change in this release, the tier seat floor (below), is inside both
  witnesses; the 12-02 witness measured it against v0.13.0 (+240/−0 delivered
  over nine beds, ranking exact). BASELINES rows
  `2026-12-02-v0131-merged-stack-witness` and
  `2026-12-04-v0131-merged-stack-witness-native`.
- **docs(know): `know` needs per-store calibration at shipped settings
  (#535).** The shipped `[know]` betas predate RRF-scale scores and dense-off,
  so confidence never reaches `emit_floor` and every response is a `miss`
  (ERB 947k max 0.329; AUC 0.41 across 30 corpora). No default changes: the
  README contract note, `cymatix.toml`, `docs/api/context-endpoint.md`,
  `docs/SETUP.md` ("Confidence calibration") and a new TROUBLESHOOTING entry
  now say so and give the opt-in route (`freshness_basis = "source"`,
  `[know] model = "lanes"`, `scripts/calibrate_know_store.py`).
- **perf(retrieval): the tag fast path excludes a store's few cold documents
  instead of turning off.** The tag clean fast path, the tag index sidecar and
  the integer-ID tiers needed a store with no cold documents; five of the ten
  README beds hold 3-381 among 30k-600k, so none of it ran there. The snapshot
  now lists the cold documents (up to `CYMATIX_TAG_CLEAN_MAX_EXCLUDED`, default
  10,000) and the tag tiers exclude them; they stay in the per-term document
  counts, as on the validating path, so the output is identical. Orphan
  postings still turn the fast path off. 10 workers, shipped config, vs beta:
  MULoc 16.1 -> 4.4 s, EnronQA padded 17.2 -> 7.5 s, SWE-bench 7.3 -> 4.3 s,
  CodeRAG docs 8.1 -> 6.0 s, EnronQA v2 3.7 -> 2.2 s; delivered, ranked and
  context identical on every question of all five beds
  (`benchmarks/native/receipts/tag_clean_exclusions_2026-12-04.json`).
- **fix(deps): cap `opentelemetry-api<1.46`.** FastAPI 0.165 depends on
  `opentelemetry-api` and its request telemetry passes `get_logger` arguments
  positionally, which 1.46 made keyword-only, so on a fresh install every
  HTTP request raised `TypeError`. The cap restores it; lift it once FastAPI
  ships a fix.
- **perf(ingest): `cymatix ingest --workers N` tags files in parallel.** Pass 1
  (chunk + CPU tagger, which is ~87% spaCy) runs in a spawn process pool; Pass
  2 (the store write) stays in the main process and commits in input order, so
  the store is identical to a serial ingest — every table, rowid order
  included. `--workers 0` sizes the pool from the CPU count; default 1 keeps
  the old serial path. Python API: `CymatixSession.ingest_many(items,
  workers=N)` / `CymatixContextManager.ingest_many`, one result per item with a
  per-item `error` (a bad file does not stop the rest). Falls back to serial
  when the ingest needs the main process (non-CPU tagger backend, or the SEMA
  or dense encoders on). 2,000 CodeSearchNet Go files: 38.3 s serial -> 16.3 s
  at 8 workers (2.35x), 20/20 tables identical, on a host shared with a bench
  build.
- **perf(native): tag index tiers hold document numbers, not `gene_id`
  strings.** With the tag index sidecar, the Rust tag tiers (`NativeTier`
  handles) now carry sidecar document numbers, whose order is `gene_id` byte
  order. Scoring, RRF ranks and tie-breaks, lookups and the union count work
  on them directly, and only documents that are asked for become strings. No
  Python change; `NativeTier.kind` reports `"str"` or `"ord"`. 4 workers, 470
  ERB needles: 947k 30.9 s (sidecar with string tiers) -> 12.2 s (beta
  91.3 s); c580 (5.15M chunks) 138.2 -> 35.6 s (beta 398.7 s); delivered,
  ranked and context identical on all 470 in every arm on both beds
  (`benchmarks/native/receipts/tag_ordinal_tiers_2026-12-04.json`).
- **perf(retrieval, EXPERIMENTAL, opt-in by building it): tag index sidecar
  `<db>.tagidx`.** The tag tiers read their postings from a memory-mapped file
  (the sorted `gene_id` table, the sorted tag dictionary, each tag's postings
  as integer document numbers in `gene_id` order) instead of `promoter_index`,
  with identical output. Build with `scripts/build_tag_index.py <db>` (947k:
  31 s, 217 MB; c580: 95 s, 529 MB). It is read only on a store that passes the
  tag clean check and is unchanged since the build: `tagidx_state(gen, dirty)`
  plus six triggers mark it stale on the first document or postings write, and
  queries read SQL until the next build. The reader validates the whole file
  on open. Off with `CYMATIX_TAGIDX=0`. 4 workers, 470 ERB needles: 947k
  92.4 s (beta) / 66.1 s (tag clean fast path) -> 30.4 s; c580 (5.15M chunks)
  390.3 / 279.6 -> 130.3 s; delivered, ranked and context identical on all 470
  in every arm on both beds
  (`benchmarks/native/receipts/tag_index_sidecar_2026-12-03.json`).
- **perf(retrieval): tag tiers skip per-document validity checks on a clean
  store.** Tier 1 (tag_exact + lex_anchor) and Tier 2 (tag_prefix) checked every
  matched id against `genes` (not cold, row exists): 30k-220k ids per query at
  947k, all passing. The store now snapshots "no cold documents and no orphan
  postings" and, while that holds and the query has no party filter or
  prefilter, skips the check (Rust `skip_validation`, additive, no ABI bump).
  The snapshot is keyed on a new one-row counter `tag_clean_gen`, bumped by six
  triggers only on writes that can change the fact (document insert/delete, a
  real chromatin or id change, postings whose document row is missing), so
  per-query health_log and touch writes leave it valid. Each tier re-reads the
  key after its scan and redoes it validated if it moved. Created on the first
  writable open (a read-first check, so re-opens take no write lock); bare
  bulk-insert cost 14.3 -> 16.8 us/row. Off with `CYMATIX_TAG_CLEAN_FASTPATH=0`.
  4 workers, 470 ERB needles, vs beta 0b528d83: 947k 89.9 -> 64.5 s (CPU 550 ->
  350 s), c580 (5.15M chunks) 392 -> 277 s (CPU 2442 -> 1476 s); delivered,
  ranked and context identical on all 470 on both beds
  (`benchmarks/native/receipts/tag_clean_fastpath_2026-12-03.json`).
- **fix(rerank): the context manager no longer undoes a store-side rerank.**
  The #341 pre-cap rerank reordered the store's ranking, but the candidate
  refiners and tier cuts re-sort by `last_query_scores`, which still held the
  pre-rerank order, so the delivered documents were the fused choice
  (measured: 447/470 ERB 947k packets identical with the rerank on). The seam
  now moves the head's own score values onto the reranked order: same values,
  so ratio and abstain gates are unchanged, and the order agrees. Affects only
  stores with `[retrieval] rerank_enabled = true` (default off).
- **feat(retrieval, EXPERIMENTAL, opt-in): model-free coverage rerank,
  `[retrieval] rerank_model = "coverage"`.** The #341 seam scores its head by
  IDF-weighted query-term coverage over each candidate's full content plus a
  rank prior on the fused position (`cov + 20/(20 + pos + 1)`); no model is
  loaded. Rust kernel `coverage_features` when the native extension has it
  (`native.has()`, no ABI bump), else a bit-identical Python reference
  (`retrieval/coverage_rerank.py`). Use it at the shipped width
  (`rerank_depth = 50`, shipped `bm25_shortlist_size`). Ten-bed board,
  10 workers, gold delivered vs the shipped profile: ERB 947k .666 → .692
  (+12/−0; r@1 .326 → .466; 470 queries in 52.4 s vs 52.9 s), LoCoMo
  .509 → .534 (+70/−12), CosQA .370 → .396 (+24/−11), EnronQA v2
  .890 → .920 (+17/−2), EnronQA padded .812 → .844 (+17/−1), CodeRAG
  solutions .982 → .999 (+11/−0; not evidence: every query appears verbatim
  in its gold document, 663/663), MULoc .385 → .390 (+9/−6), SWE-bench
  .546 → .548 (+4/−3), FinanceBench .133 → .140 (+1/−0); CodeRAG docs loses,
  .260 → .250 (+9/−16). A width-200 pool lost delivered gold on LoCoMo,
  CosQA and CodeRAG docs. Receipt:
  `benchmarks/native/receipts/coverage_rerank_width50_board10_2026-12-03.json`.
  Answer A/B (gemma4:e2b reader, local judge over ERB answer facts, all 470,
  width-200 pools): 4-document packets 447 vs 281 facts supported of 2,377
  (+111/−32 needles), 3-document 408 vs 289. Default off.
- **perf(retrieval): score only what the BM25 shortlist can rank; tag tiers
  stay in Rust (native ABI 9).** Under RRF with `bm25_shortlist_enabled`
  (shipped), the final ranking is limited to the BM25 top 50, yet authority,
  access-rate and the tag tiers did their work on the whole candidate pool
  (~116k documents per ERB 947k query). Now:
  - authority and access-rate run only for pool members inside the
    shortlist; co-activation pull-ins still get their contributions, so
    `last_tier_contributions` and the legibility headers are unchanged
    (`CYMATIX_SHORTLIST_SCOPE=0` restores the whole-pool pass);
  - when nothing else reads the full pool (no party filter, PKI, SPLADE,
    ΣĒMA, dense, SR, entity-graph retrieval, harmonic batching, stage
    capture or live tier telemetry, and a pool above the SQLite bind
    limit), `tag_exact`, `tag_prefix` and `lex_anchor` stay in Rust as
    `NativeTier` handles and a new `NativeLazyRrf` computes ranks only for
    the requested ids (`CYMATIX_COMPACT_TIERS=0` turns it off).
  Outputs are identical: 0/470 differences in delivered ids, final ranking
  and delivered-context hash against beta at 1, 2, 4, 8 and 10 workers.
  ERB 947k, Kompress off, Tantivy on: 470 questions 837 → 243 s on one
  worker and 177 → 53 s on ten (51 s on twelve); CPU per run 1,532 → 420 s.
  Receipt `benchmarks/native/receipts/shortlist_scope_compact_tiers_erb947k_2026-12-03.json`.
  The extension ABI moves 8 → 9, so an ABI-8 wheel is ignored (pure Python)
  until a rebuilt wheel is installed. Widening the shortlist was re-measured
  at the same time and still dilutes the head (100: r@2 −3.6 pts; 200:
  −6.2 pts; delivered within ±3 needles), so 50 stays.

- **Default change: the tier seat floor is on (`[budget]
  tier_seat_floor_enabled = true`, #430, gate #469).** TIGHT and FOCUSED
  budget-tier cuts now honor `min_delivered_docs` (12), so a query no longer
  drops to 3 or 6 delivered documents when the score profile looks peaked.
  Ranking is untouched. Paired receipts (BASELINES row
  `2026-12-02-seat-floor-flip`): ERB 947k delivered 0.668 → 0.681 (+6/−0),
  recall@12 unchanged, no first-gold rank changes; clean-host p50 3,219 →
  3,205 ms (no measurable cost); packets about 5% larger (27.4k → 28.8k
  characters). Zero delivered losses on all eight paired beds, including
  LoCoMo +121/−0, CosQA +38/−0 and EnronQA v2 +13/−0. Set the knob to
  `false` to restore the legacy cut.

## 0.13.0 (2026-12-02)

- **feat(native): ABI v7 `tag_idf_enabled` / `tag_df_cap` in fused Rust
  `tag_exact_and_lex_scan` + ABI v8 opt-in Tantivy Block-Max WAND BM25 sidecar
  (#552, PR #560).**
  - Extended `tag_exact_and_lex_scan` to support `tag_idf_enabled`,
    `tag_df_cap`, and `corpus_size` natively in Rust with 4-way bit-for-bit
    parity against Python (`40/40` bit-identical on 947k ERB `qw2b`, `1.92×`
    replay p50, `2.53×` `tag_exact`).
  - Added an **opt-in** Tantivy 0.22 Block-Max WAND BM25 sidecar
    (`bm25_build_from_sqlite`, `bm25_search`, `clear_bm25_pool`) activated only
    when `<db_path>.tantivy` exists and `CYMATIX_TANTIVY != 0`. Uses a custom
    `Unicode61Tokenizer` + `LowerCaser`, indexes `(content, complement)` with
    positions for phrase queries, and caches mmap `IndexReader`s (released on
    `close()` and `vacuum()`).
  - Added `PRAGMA temp_store=MEMORY` on SQLite reader connections and opt-in
    `CYMATIX_FTS_DF_CAP` (default off) for dropping ultra-high-DF boilerplate
    terms from FTS5 `OR` queries.
  - **10-corpus + lean 947k ERB Tantivy board (Ryzen 7 5800X, 48 GB DDR4,
    Samsung 980 Pro 1 TB NVMe, CPU-only, shipped `cymatix.toml`, Kompress OFF,
    `w=4`):** BM25 drops to `0.2–0.8 ms` across all 10 beds (**2,353×** faster
    on 947k ERB: `1,882.5 ms → 0.8 ms`); end-to-end p50 improves `1.15×–3.88×`
    (`947k ERB`: `3.56 s → 1.56 s` / `1.47 s` on lean 11.75 GiB bed;
    `EnronQA padded 596k`: `716.8 ms → 184.5 ms`); 6/10 corpora improve in
    delivered recall while long code-issue queries (`SWE-bench -7.4 pp`,
    `MULoc -7.8 pp`) trail SQLite FTS5 due to Tantivy's `ln(1+...)` IDF and
    quantized `fieldnorm` (tracked for follow-up; shipped defaults remain
    SQLite FTS5).

## 0.12.2 (2026-12-01)

- **perf(native): Rust ABI v3–v6 parallel scans, fused tag_exact/RRF, FTS5
  shortlist dedup, and warm cache-lane pooling (#552, PR #558).**
  - Fused `access_rate` prefilter into `authority_scan` and added opt-in
    parallel batch scanning (`CYMATIX_NATIVE_SCAN_WORKERS=1..8|auto`, default
    `1`) with warm `cache_size` lane preservation and shared system
    `libsqlite3` linkage on POSIX.
  - Added Rust `tag_postings_scan`, `tag_prefix_scan`, fused inverted-parallel
    `tag_exact_and_lex_scan`, and `NativeRrfFuser` (exact output + dict key
    order identity).
  - Eliminated duplicate full-corpus `genes_fts MATCH` query in
    `bm25_shortlist` and skipped no-op OTel loops in `tier_telemetry`.
  - **947k ERB 470-question witness (Kompress OFF, `w=4`, `cover-index`):**
    exact 0/470 diffs vs Witness 557 (`r@12=0.681`, `fr@12=0.683`, delivered
    `314/470 = 0.668`), p50 **3.55 s** (4.86× vs 17.30 s), p95 **6.15 s**,
    total **29.0 min** (4.62× vs 134 min). Updated the 10-corpus README
    retrieval board with p50/p95 wall-time receipts (`benchmarks/native/receipts/`).

- **perf(retrieval): Tier-2 prefix and Tier-3 FTS fetches overlap Tier 1
  (#552).** `query_docs` starts the prefix-tag fetch and the FTS `MATCH`
  fetch on a two-worker pool, each worker with its own read-only connection,
  while Tier 1 runs on the caller's connection. Results merge in the
  original order, so ranking, ties and contributions are unchanged. A queued
  task that has not started runs inline, so a busy pool is never slower than
  before. In-memory and replica-backed stores stay serial.
  `CYMATIX_TIER_SQL_OVERLAP=0` turns it off. At 947k (40 ERB needles,
  identical outputs) `query_docs` took 17% less time single-threaded: 364 to
  303 s summed, median 8.7 to 7.4 s, 39 of 40 needles faster. Four
  concurrent threads showed no clear change. Receipt:
  `benchmarks/native/receipts/tier_sql_overlap_ab_erb947k_2026-11-30.json`.

- **feat(native): `authority_scan`, the authority read done in Rust
  (EXPERIMENTAL prototype, #552).** With the optional extension installed
  and `idx_genes_authority` present, the authority step no longer builds a
  Python row per candidate. Rust opens its own read-only SQLite connection
  (rusqlite, bundled SQLite, pooled and warm) and runs the same index-only
  query in the same batches, with the GIL released. It scores rows with the
  existing exact kernel and returns only rows with a positive boost or that
  Python must decide, tagged with their row position so the original order
  is kept. Every other case takes the unchanged Python path: no index,
  selectivity on, `:memory:`/URI/replica stores, or any scan error. Native
  ABI is now 2. Receipt:
  `benchmarks/native/receipts/authority_scan_ab_erb947k_2026-11-30.json`.

- **perf(retrieval): access-rate tiebreaker answered from the authority index
  (#552 follow-up).** The tiebreaker skips candidates whose epigenetics
  contains `"recent_accesses":[]`, and that filter read each candidate's full
  JSON. Once the authority step stopped loading those rows (the 947k witness
  measured `access_rate` going from 0.62 s to 1.45 s per query),
  `access_rate` was reading them cold. `idx_genes_authority` now also stores
  where that text occurs. Rows with an exact occurrence are dropped from the
  index alone, and only the rest are read in full and filtered exactly as
  before, in the same order. Results are unchanged. The index definition
  changed, so an index built from the earlier #554 definition must be
  dropped and rebuilt to get the saving. Receipt:
  `benchmarks/native/receipts/access_rate_index_ab_erb947k_2026-11-30.json`.

- **perf(sqlite): reader page cache sized to hold `idx_genes_authority`
  (#552 follow-up).** SQLite caps the mmap window at 2 GiB and the index sits
  past it, so with the default 64 MiB reader cache every query re-read ~800 MB
  of index pages through the OS, and concurrent workers contended on those
  reads. When the index exists, each reader connection now gets a cache that
  holds it (≈ 550 MiB at 947k, at most 2 GiB). It is bounded by a RAM guard
  across a process's readers. `CYMATIX_SQLITE_READER_CACHE_FIT=0`, the
  `conservative` memory profile or an explicit `CYMATIX_SQLITE_CACHE_SIZE`
  turn it off. `/admin/config-dump` reports it as `genome.reader_cache`.
  Results are unchanged. Receipt:
  `benchmarks/native/receipts/reader_cache_fit_ab_erb947k_2026-11-30.json`.

- **perf(authority): read the authority inputs from a narrow index (#552
  follow-up).** The authority signal now fetches each candidate's full
  `source_id` plus short heads of `promoter` (up to the end of the domains
  list) and `epigenetics` (first 48 characters) instead of the whole JSON
  columns. A new opt-in covering index, `idx_genes_authority`, holds exactly
  those heads, and the fetch names it with `INDEXED BY` when present. Rows
  whose heads cannot settle the answer (non-compact JSON, a cut-short
  `created_at`, non-text values) are re-read in full and decided by the
  unchanged reference, so results are identical with or without the index.
  The existing `cover_index_autobuild` background build and
  `scripts/migrate_genes_cover_index.py` now build it after
  `idx_genes_id_chromatin`; at 947k it takes ~106 s (write lock held) and
  adds ~336 MB. Receipt:
  `benchmarks/native/receipts/authority_head_index_ab_erb947k_2026-11-29.json`.

- **feat(native): optional Rust kernels, first kernel = authority scoring
  (EXPERIMENTAL, #552 P1).** A separate maturin/PyO3 package in `native/`
  (import name `cymatix_native`, abi3 wheel for CPython 3.11+). It is not a
  dependency: `pip install cymatix-context` stays pure Python, and nothing
  changes without the extension. When it is installed, the authority boost
  loop in `_apply_authority_boosts` runs in Rust. The kernel decides only
  rows whose result it reproduces exactly and hands the rest back to the
  Python reference (`_authority_row_boost`), so scores are identical either
  way (parity tests in `tests/test_native_authority.py`; new CI job
  `test-native` on Linux and Windows). `CYMATIX_NATIVE=0` disables it; an
  ABI mismatch disables it with a warning. `/admin/config-dump` now reports
  `engine.native`. Retrieval is unchanged. The A/B receipt is in
  `benchmarks/native/receipts/`.

## 0.12.1 (2026-11-24)

- **Hotfix: project links point at cymatix.tech.** Docs and package
  metadata only; no code or default changes, so no witness run. The README
  Website badge and the PyPI `Homepage` URL now point at
  <https://cymatix.tech>; a new PyPI `Documentation` URL points at the
  open-core docs, <https://cymatixcontext.com/wiki/>. The wiki home page and
  footer list cymatix.tech first and cymatixcontext.com as the open-core docs.

## 0.12.0 (2026-11-21)

- **Release gate: no 947k witness (owner waiver).** This release was not
  witnessed against v0.11.4 on the 947k ERB bed. Three changes in it touch
  the retrieval path: per-thread score read-back (#537), the serialized
  `:memory:` connection (#536) and `corpus_size()` memo invalidation
  (#533). Each was merged on its own test-first receipt: #537 and #536
  state single-threaded and file-backed results are unchanged, and #533
  changes only queries that run within 60 s of an in-process write. CI
  (full non-live suite on Linux, Windows and macOS) passed on the release
  head. Treat v0.12.0 retrieval numbers as unwitnessed until a witness row
  lands in `docs/benchmarks/BASELINES.md`.

- **feat(plugins): a connector for optional add-ons.** Installed packages
  (entry-point group `cymatix.plugins`) and signed directory plugins can add
  CLI commands, supervised services, launcher routes and panels, and tray
  menu items. New `[plugins]` config section (`enabled`, `disabled`, `dir`),
  `cymatix plugins list`, and launcher endpoints `GET /api/plugins` and
  `POST /api/plugins/{name}/actions/{id}` (requires header
  `X-Cymatix-Action: 1` and a loopback Host). Directory plugins load only
  when signed, unless `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1`. An exception in a
  plugin hook disables that plugin for the process and never affects core.
  The Python tray and the Electron tray both show plugin menu items, and a
  loaded plugin reporting a warn or error status turns a green tray icon
  amber (never red). Core behaves the same with no plugins installed;
  retrieval is unchanged.
- **feat(mcp): loopback streamable-HTTP transport.** `cymatix mcp serve
  --http [--port 11441] [--lane NAME] [--profile lean|full|remote-read]`
  serves the MCP tools over HTTP for remote clients. Loopback bind only
  (`--host` other than `127.0.0.1` exits 2). The new `remote-read` profile
  exposes only the eight retrieval and document-read tools. The
  `X-Cymatix-Agent`, `X-Cymatix-User` and `X-Cymatix-Party` headers set the
  request identity on this transport only; stdio is unchanged and remains
  the default. Hardening: an optional bearer token
  (`CYMATIX_MCP_HTTP_TOKEN`; when set, a request without
  `Authorization: Bearer <token>` gets 401); DNS-rebinding refusal, so a
  request whose `Host` or `Origin` is not loopback is rejected; over HTTP a
  caller's `session_id` is ignored and session delivery elision is off
  (`ignore_delivered`), so remote clients never share or touch a working
  set; and `remote-read` fails closed, refusing to start if its tools
  cannot be pruned to exactly the read set. Retrieval-inert.
- **fix(retrieval): concurrent requests no longer tier on another request's
  scores.** `query_docs` publishes its score maps on the store and
  `build_context` read them back after retrieval returned; a second thread's
  query could publish in that gap, including its intermediate
  additive-scale map. The reader then saw a flat score profile and
  abstained. On a file-backed store, 12 threads x 15 identical queries gave
  39 to 45 false `no_match` responses out of 180. Each thread now reads
  back the maps its own query published (`cymatix_context/request_scoped.py`),
  on the single-store, sharded and `/context/packet` paths. The plain
  `last_query_scores` attributes keep their meaning (most recent query, any
  thread). Single-threaded results are unchanged.

- **fix(store): concurrent use of a `:memory:` store no longer hangs**
  (issue #505). A `:memory:` store has one connection, shared by every
  thread, and concurrent `build_context` calls (or a query running while
  the packet-trace fingerprint thread counted rows) never returned. That
  connection is now serialized on the store's write lock and reads each
  result in full under it. File-backed stores were not affected and are
  unchanged: they keep their per-thread read connections. This was also the
  cause of the intermittent 60-minute `test-full-suite` timeout.

- **change(launcher): the PyPI update check is off by default** (issue
  #481). The desktop launcher no longer makes an outbound request to
  pypi.org unless you opt in with `CYMATIX_LAUNCHER_UPDATE_CHECK=1`
  (`true` / `yes` / `on` also work). Before, it was on unless set to `0`.
  If you relied on the tray's update notice, set the variable to `1`.

- **fix(store): `corpus_size()` no longer goes stale during in-process
  ingest** (PR #533). The document count was memoized for 60 s and no write
  cleared it, so the IDF lexical-anchor tier could use an old N in an
  ingest, query, ingest, query chain (one replay used N = 698 against a true
  N of up to 2,604), and fresh-ingest rebuilds did not reproduce.
  `upsert_doc`, `delete_gene` and the outermost `deferred_commits` commit now
  drop the memo; the 60 s TTL only bounds other processes' writes. Also adds
  the compaction-recall stage-1 bench (`benchmarks/compaction_recall/`).

- **fix(tray): auto-restart finds `start-cymatix-tray.bat`** (PR #540). It
  looked for `Start-cymatix-tray.bat`, which fails on case-sensitive
  filesystems. The same PR repoints stale imports in `scripts/` and
  `benchmarks/`, removes byte-identical duplicate files, and moves retired
  scripts, uncited bench data and finished design docs to `archive/` and
  `docs/archive/` (excluded from the sdist).

- **fix(bench): `resolve_bench_needles` uses native path separators** (PR
  #534), so needle resolution works on Linux. Bench-only.

## 0.11.4 (2026-10-26)

- **Release gate: 947k merged-stack witness with packet tracing on,
  EXACT_REPRODUCE** (BASELINES row
  `2026-10-26-v0114-merged-stack-witness-trace`). Beta `31ad8261` delivered
  314/470 (0.6681), with 0/470 per-needle differences from the v0.11.3
  witness. 470 packet traces were written and the hash chain verified. The
  release head adds only #513's BEIR bench files on top of the witnessed
  commit. No shipped default changed. Receipts: `cymatix-receipts`
  `e7117cb`.

- **fix(deps): exclude preshed 3.0.14** (PR #524, commit `201fa6ee`).
  preshed 3.0.14 breaks loading `en_core_web_sm` 3.8.0 on spaCy 3.8.16
  (`OverflowError` in `Tokenizer._flush_specials`), so a fresh
  `pip install "cymatix-context[cpu]==0.11.3"` resolved a CpuTagger that
  could not load its pipeline. The `cpu`, `dev` and `all` extras now
  require `preshed!=3.0.14` next to `spacy>=3.8`. It is an exclusion, not a
  cap, so a fixed preshed release is picked up automatically. Workaround on
  0.11.3: `pip install "preshed!=3.0.14"`.

- **feat(experimental): optional System One packet judge on
  `/context/packet`** (PR #522; `[system_one] enabled = false` by default).
  When enabled, the packet gains an additive `system_one` block: the
  probability that the packet states the answer (2 provider calls per
  packet), and with `rerank_items = true` a per-item probability that
  reorders items inside `verified` / `stale_risk` (1 more call per item). It
  never drops items, never moves them across buckets and never changes the
  know/miss contract. It soft-fails to `{"available": false}`. **Privacy:**
  enabling it sends the query and each item's text to `url`. The key is read
  from the env var named by `api_key_env` (default `TYPESAFE_API_KEY`), never
  from TOML. On ERB 947k, TypeSafe's Jev reached packet know/miss AUROC 0.900
  against 0.703 for cymatix `top_score`. Write-up:
  `docs/benchmarks/2026-10-23-jev-system-one-packet-judge.md`, BASELINES row
  `2026-10-23-jev-system-one-packet-judge`.

- **feat(experimental): char-basis tier caps and the grain-size ladder**
  (PR #514; all default off, nothing changes at shipped defaults).
  - `[budget] tier_tight_chars` / `tier_focused_chars` size the TIGHT /
    FOCUSED cut in content characters instead of a fixed 3 / 6 documents.
  - `[budget] classifier_cap_ref_chars` turns the classifier's per-rule seat
    cap into seats × N characters.
  - Bench builder: `CYMATIX_BFM_CHUNK_CHARS` (chunk size, stamped into the
    bed manifest) and lean bench-bed writes, which skip query-inert PKI rows,
    COVER edges and redundant indexes. The builder now ends every build with
    the genes cover index.
  - Harness: `benchmarks/dogfood/grain_ladder/`. On BEIR scifact / nfcorpus,
    580-char grains with char caps delivered +17/−13 and +16/−9 paired
    against the 4000-char control. On ERB, against the caps-only c4000
    reference, lean c580 lost (+28/−49) and c580 with classifier char caps
    gained (+46/−24, delivered 0.638). Single seed, so this is not a
    default-flip receipt.

- **fix(retrieval): the opt-in batched Tier 5 harmonic query no longer probes
  pool × pool** (#431, #454, PR #519). With
  `[retrieval] harmonic_batching_enabled = true`, SQLite planned the
  two-sided pool filter as a primary-key probe for every pair. On a SWE-bench
  c580 bed with 2.5M links that meant about 15 minutes per query. The pool is
  now joined on `gene_id_a` only and `gene_id_b` is filtered while streaming,
  as the unbatched path already did. Row order is unchanged. The default
  (`false`) never reaches this code.

- **bench(jev): Claude answers on ERB packets with Jev as judge**
  (PRs #523, #524; EXPERIMENTAL, no runtime changes).
  - Sonnet 5.5 answering from delivered c4000 packets: reordering by Jev has
    no measurable effect (96/100 paired labels identical). As a gate on
    committed answers, Jev's packet probability reaches AUROC 0.774 against
    0.535 for `top_score`.
  - On the 50 crater needles (gold not delivered), a search loop over the
    947k bed with Jev judging each `SEARCH` result answers 34/50 (Sonnet 5.5)
    and 33/50 (Opus 5.5), against 0/50 one-shot.
  - Write-ups: `docs/benchmarks/2026-10-23-sonnet-answer-jev-erb.md`,
    `2026-10-23-sonnet-crater-search-jev.md` and
    `2026-10-25-opus-crater-search-jev.md`.

- **docs:** the 2026-10-22 tech-debt audit
  (`docs/reviews/2026-10-22-tech-debt-audit.md`, PR #521: 40 findings and a
  five-phase remediation plan; its owner decisions are still open). Stale
  counts are fixed in `CLAUDE.md`, `docs/SETUP.md` and the client guides
  (17 sub-packages, 11 lean MCP tools, `/health` has no exporter field;
  PR #517).

- **ci(tests): a test still running after 10 minutes dumps every thread's
  stack** (PR #527; `faulthandler_timeout = 600` in pytest config).
  `test-full-suite` intermittently stalls just past 50% until the 60-minute
  job timeout cancels it, and re-runs pass. The next stall will name the
  test.

- **bench(beir): dense tail-lane gold-recovery tool + EmbeddingGemma 2 receipts.**
  `benchmarks/dogfood/beir/dense_tail_recovery.py` scores the wider-funnel
  "reserved tail seats" design offline: the head is the shipped pipeline's
  top-12 (ladder `--rank-dump`, untouched), the tail is a standalone dense
  ranking (brute-force cosine over the bed, encoded exactly as dense ingest
  does; bed opened read-only) with head documents removed, and it reports how
  many head-missed gold documents N tail seats recover. First receipts at
  63d69647 with `google/embeddinggemma-2` (768-d): SciFact head recall@12
  0.734 -> 0.927 with 4 tail seats (69/94 missed gold recovered), NFCorpus
  0.152 -> 0.212 with 8. Measurement only, no default changes; possible
  training-set contamination of the dense model on these BEIR sets is not
  ruled out. `stash_ladder_receipts.py` gains `--pattern`; manifest
  `ladder_receipts_gemma-tail-2026-10-14.json`.

- **fix(packet): the full-text budget trim keeps exactly one of `know` /
  `miss`.** Under the opt-in `[budget] full_text_delivery`, a packet that had
  to drop primary items to fit `context_max_chars` or the token budget cleared
  both blocks and shipped neither, breaking the agent contract. The verdict is
  now re-decided on the surviving items (trimmed documents leave the score map,
  so `know.gene_id_match` and `top_score` name a delivered document), and the
  re-decided block counts toward the cap. Dropping a companion leaves the
  verdict alone. Shipped defaults never take this path.

- **fix(storage): the writer connection keeps its PRAGMAs across a reopen.**
  `vacuum()` (so `/admin/vacuum`) and the `refresh()` fallback reopened the
  long-lived writer with only WAL / busy_timeout / journal_size_limit, so the
  writer silently fell back to SQLite's defaults: `synchronous=FULL` instead of
  the #372 `[genome] synchronous` value (NORMAL), the default 2 MB page cache,
  and no mmap, until the next restart. Boot and both reopen paths now share one
  `_open_writer_conn()`, and the memory plan resolved at boot is reused rather
  than re-read from live RAM. Query results are unaffected; boot issues the
  same PRAGMA sequence as before.

- **feat(dense): opt-in EmbeddingGemma 2 support in the dense codec.**
  `[retrieval] dense_model = "google/embeddinggemma-2"` with
  `dense_embedding_dim` 768 / 512 / 256 / 128 loads the model text-only
  (vision and audio encoders skipped), in fp32 on CPU or bf16 on capable CUDA
  (never fp16), and applies its query and document task prefixes. Defaults are
  unchanged: dense stays off and BGE-M3 stays the default model. Install the
  model's dependencies with `pip install "cymatix-context[gemma]"`; an older
  stack now fails once with an error naming the fix, and a failed dense model
  load is remembered instead of being retried on every encode.

- **perf(storage): `idx_genes_id_chromatin` is now built automatically in the
  background.** After a writable open of a store with 50k+ `genes` rows and no
  index, one daemon thread (own connection, 30 s busy_timeout with backoff
  retry) runs `CREATE INDEX IF NOT EXISTS`; open never waits. Never for
  read-only, `:memory:`, small stores, or when `[genome] cover_index_autobuild
  = false` / `CYMATIX_COVER_INDEX_AUTOBUILD=0`. One build per store path per
  process; across processes `IF NOT EXISTS` makes the loser a no-op. Writers
  wait on the write lock for the duration of the build (WAL readers do not);
  `close()` interrupts and rolls back an in-flight build. Replaces the
  "run the migration" hint line; `scripts/migrate_genes_cover_index.py` still
  works for explicit/offline builds (Runbook 11).
- **perf(tier-sql): shared tag-posting fetch; covering index is an opt-in
  migration** (PR #508). Tag tiers 1 and lex_anchor now share one posting
  fetch and probe `genes` once per distinct gene (rank-identical, ties
  included; no index needed). The covering index `idx_genes_id_chromatin` is
  **not** built when a store opens (it blocked the first open of a 947k store
  for ~38 s, +24.8 MB). Build it once on request with
  `python scripts/migrate_genes_cover_index.py --db <store>` (idempotent;
  holds the write lock while building; `--dry-run` available). Writable
  stores of 50k+ rows without it log one info line naming the command.
  Results are identical with or without the index.

## 0.11.3 (2026-10-11)

- **Release gate: 947k merged-stack witness with packet tracing on,
  EXACT_REPRODUCE** (BASELINES row
  `2026-10-11-v0113-merged-stack-witness-trace`). Candidate `00358af5`
  delivered 314/470 (0.6681), with 0/470 per-needle differences from the
  v0.11.2 witness. 470 packet traces were written and the hash chain
  verified. No shipped default changed. Receipts: `cymatix-receipts`
  `b6e9285`.

- **perf(trace): packet trace adds under 1 ms per `/context` request at
  947k** (#493, PRs #501 and #502; `[trace]` stays off by default). On
  v0.11.2 the per-request trace work cost 47 ms at p50 and 57 ms at p95 on
  the 947k ERB store. Two causes:
  - The replay fingerprint ran `SELECT COUNT(*)` over `genes` on the request
    thread whenever its 60 s cache expired. It is now refreshed by a single
    background thread, and requests read the cached value.
  - Each delivered document was re-read with `get_doc` to hash its content.
    Chunks are now built from the documents assembly already holds, with one
    batched read for any that are missing.

  Measured trace work per request, metadata level: 0.19 ms at p50 and 0.70 ms
  at p95; full level: 0.20 / 0.64 ms. The run was 150 ERB queries on a copy of
  the 947k store, timed directly on the request thread; the writer thread's
  disk I/O is not included. Recorded field values are unchanged.
- **feat(trace): packet trace phases 2-5, first wave** (#493, PR #500; all
  opt-in):
  - **Eval checks** (`telemetry/trace_checks.py`): delivery hit and rank,
    know/miss compliance, over-delivery, judge-residue routing, a seeded judge
    sample, and Cohen's kappa.
  - **`action` events**: `POST /trace/action` records an agent tool call
    joined to the session's latest packet. Arguments are HMAC-hashed on the
    server, and raw args are written only at `full`. `GET /trace/recent`
    takes an `event` filter.
  - **`label` events** with a security taxonomy: indirect prompt injection,
    control-tag forgery, RBAC leak, corpus poisoning, data exfiltration, and
    benign. The OWASP and MITRE ATLAS mappings are marked unverified, and no
    detectors ship yet.
  - **`cymatix trace export`**: refuses `full`-level records. It re-keys every
    hash and every content- or path-derived id under a fresh per-export key,
    so document ids, which are `sha256(content)[:16]`, are never exported in
    the clear. It drops raw text and the chain hash, aborts on a secret-scan
    hit, and writes a per-field keep/rekey/drop manifest.
  - **JSON Schema** for packet events: `docs/specs/packet-trace-v0.schema.json`.
  - **`trace-export` extra**: `datasets`, `pyarrow`, `jsonschema`.

  Still open on #493: harness adapters, grounding, detectors, replay.
- **feat(bench): the ERB ablation ladder can emit packet traces** (PR #503).
  - `--trace-dir` / `--trace-level` write one packet per measured query.
  - The receipt records `packets_written` and `chain_verified`.
  - The route and the ladder share a new `telemetry/trace_chunks.py` chunk
    builder.
  - Ladder packets carry no know/miss verdict.

## 0.11.2 (2026-10-09)

- **Release gate: 947k merged-stack witness, EXACT_REPRODUCE** (BASELINES row
  `2026-10-09-v0112-merged-stack-witness`). Candidate `83188261` delivered
  314/470 (0.6681) with 0/470 per-needle differences from the v0.10.0 witness
  on all 11 rank and delivery fields. No shipped default changed in this
  release. Receipts: `cymatix-receipts` `fecf47f`.
- **feat(trace): opt-in packet trace, Phase 1** (#493, PR #497; `[trace]
  enabled = false` by default). Every `/context` and `/context/packet`
  response now carries a ULID `packet_id` (body field and
  `X-Cymatix-Packet-Id` header) whether tracing is on or not; a W3C
  `traceparent` is parsed and recorded, and the OTel span gets
  `cymatix.packet_id`. With tracing on, `metadata`-level packet events
  (HMAC-keyed query/content hashes, ranks, scores, verdict, replay
  fingerprint; no raw query or chunk text) go to an append-only JSONL file
  through an async writer, with optional hash chaining and size rotation;
  `full` adds raw text for local debugging. `GET /trace/{packet_id}` and
  `GET /trace/recent` read it back behind the `[server] admin_token` guard.
  Schema: `docs/specs/packet-trace-v0.md`. Microbench (event build + enqueue,
  12 chunks): p95 215 us; end-to-end `/context` overhead is not yet receipted.
  Phases 2-5 (eval checks, harness adapters, detections, export/replay)
  remain open on #493.
- **fix(retrieval): Tier-2 `tag_prefix` survives queries with more than 500
  terms** (#482, PR #483). The per-term `UNION ALL` exceeded SQLite's
  compound-SELECT limit and raised `too many terms in compound SELECT`, which
  benchmarks scored as a miss (BEIR ArguAna 6/1,401, RepoBench-R cff-easy
  1/200). Over the limit the branches are now nested in groups of at most 500;
  at 500 terms or fewer the SQL is byte-identical to before, so ordinary
  queries cannot change rank. Published numbers on those beds are slightly
  low and need a rescore.
- **desktop: declare Node >= 22.12 and document Electron's lazy binary
  download** (PR #480). Electron 44 has no postinstall step; the binary is
  fetched on first run, so launchers that start `dist/electron.exe` directly
  need `npx install-electron --no` first. No code or dependency changes.
- **feat(stores): per-store settings and Freeze.** Each knowledge store gets an
  optional sidecar `<store>.db.cymatix.json` holding its auto-sync folders and
  a Freeze flag (`cymatix_context/store_settings.py`). Freeze means the
  knowledge content is read-only: the store opens `read_only` (documents,
  tiers, links and health records are not written, including by queries,
  compaction and tombstoning), its sync is off, and `/ingest` and
  `/consolidate` answer 409. Session, delivery-log and query-log tables still
  write, so the file is not byte-identical after use. A store's own sync block overrides the global
  `[sync]` enabled/roots/interval for that store only; with no sidecar nothing
  changes. The dashboard's Database panel shows Auto-sync, Freeze and folder
  chips per store (`POST /api/genome/settings`, restarts only when the active
  store changed), and the desktop app gets a native folder picker.
- **feat(launcher): Delivery panel.** The assemble ring entry carries
  `delivered_chunks` and `delivered_chars`; the dashboard shows chunks and
  characters per packet and packet latency (retrieval + assembly, last / avg /
  p95) in place of the Tokens panel, which keeps lifetime tokens as one line.
- **feat(launcher): Enable/Stop observability in the desktop app.** The
  headless launcher never started the OTel sidecar; the Monitoring panel now
  has an Enable/Stop button (stack first, then the backend restarts to export;
  a failed start never restarts the backend).
- **fix(launcher): the 2 s refresh no longer drops keyboard focus.** Only
  panels whose HTML changed are replaced, and focus is handed back to a
  replaced control.

- **feat(know): served cross-encoder input for the lanes model** (opt-in,
  #482). New key `[know] lanes_ce_model` (empty = off; no CE call is made). When
  it is set, the server scores the fused top-1 and top-2 through the shared
  rerank backend and feeds `ce_top1` / `ce_margin` (plus missing flags) to the
  lanes model. A failed or absent model reads as missing, never as an error.
  `fit_know_lanes --features ce` now writes a loadable `[know]` block,
  including `lanes_ce_model`, and `calibrate_know_store` honours it.
  Measured on 30-bed CE replays: pooled leave-one-corpus-out AUC 0.743 →
  0.823. ERB 947k, with the model fit without ERB and the floor calibrated on
  held-out ERB folds, reaches 0.766 precision at 16.4% coverage (target 0.75).
- **fix(know): `calibrate_know_store` Platt fit diverged.** Undamped Newton
  started at (1, 0) and reached a ≈ 8e8 on ERB's lanes logits, collapsing every
  probability to 0, so the script wrongly reported `no_usable_floor`. It now
  uses Newton with a backtracking line search from the base-rate intercept.

- **feat(know): per-store calibration for the lanes model** (opt-in, #482).
  New keys `[know] lanes_platt_a` / `lanes_platt_b` (default identity, so
  #492's behaviour is unchanged). `scripts/calibrate_know_store.py` fits them,
  plus an `emit_floor`, on one store's own labelled queries, using k-fold
  cross-validation, and writes no floor when the held-out precision misses the
  target. Measured: coderag_solutions reaches 0.80 held-out precision at 37%
  coverage. ERB 947k and most text corpora cannot support a confident know
  (about 0 coverage at precision ≥ 0.7), so the script refuses there.

- **feat(freshness): `[context] freshness_basis = "source"`** (opt-in, #482;
  default `"clock"` unchanged). Freshness is checked against the source instead
  of the clock: unchanged on disk since verification = verified, changed =
  needs refresh, not on this disk = unknown (`stale_risk` for ordinary tasks)
  instead of stale. Under `"clock"` a static store goes all-stale about 15 days
  after ingest, and `/context` treats a source this machine cannot find as
  stale: on the ERB 947k bed that forced 470/470 queries to `miss(stale)`
  before know confidence was read. No default change, so no receipt is required.
- **feat(know): `[know] model = "lanes"`** (opt-in, #482; default `"legacy"`
  unchanged). A dense-free know confidence built from inputs every query has:
  the scale-free score shape, `coordinate_confidence`, and lane agreement
  (`scoring/know_lanes.py`). Each input enters with a missing indicator, so an
  unmeasurable signal never counts as 0 evidence. The gates before confidence
  are unchanged. `scripts/fit_know_lanes.py` fits it from `know_abstain_replay`
  receipts and writes a `[know]` block; it never edits `cymatix.toml`. On the
  first fit (27 corpora, 32,299 queries) the leave-one-corpus-out pooled AUC
  is 0.751, against 0.413 for the shipped betas. Calibration does not yet
  transfer (precision 0.33 at the 0.45 floor), so the model stays opt-in until
  a per-store floor and the receipt-gated A/B exist.

## 0.11.1 (2026-10-07)

- **Release gate: 947k merged-stack witness, EXACT_REPRODUCE** (BASELINES row
  `2026-10-07-v0111-merged-stack-witness`). Beta `1f039993` delivered 314/470
  (0.6681) with 0/470 per-needle differences from the v0.10.0 witness on all
  11 rank and delivery fields; a v0.11.0 control on the same bed also
  reproduced exactly. No shipped default changed in this release. Receipts:
  `cymatix-receipts` `79b0e04`.
- **feat(launcher): dashboard UX pass, part 1** (plan: `docs/design/2026-10-05-dashboard-ux-pass.md`).
  One Start/Stop button whose label names the next action (Starting… / Stopping…
  while pending), Restart kept beside it, and a header that wraps instead of
  overlapping the metric tiles. The switchboard shows only settings in effect,
  with the rest folded behind "N switched off". "Genes" is "Chunks" in labels
  (API keys unchanged). Component rows get tooltips. Diagnostics gains
  Open folder (desktop shell) and Copy path. Agent chips and tooltips show
  exactly what the agent announced: the vendor, host and model name maps are
  gone (`model_labels.py` removed), and the Connect-a-chat host list comes from
  the CLI's install table instead of a template literal.
- **fix(store): concurrent `/context` requests no longer deadlock the server.**
  `KnowledgeStore.get_doc` read through the shared writer connection, unlocked,
  from the event loop (via the know/miss block), while another request's
  `touch_genes` held `_write_lock` mid-UPDATE on that same connection: the
  py3.14 sqlite3 shared-connection hang. The server stopped answering
  everything, `/health` included. Found by a three-lane load probe on
  2026-10-07; `get_doc` now uses the per-thread `read_conn`. Test:
  `tests/test_get_doc_reader_conn.py` (deterministic writer-SQL contract plus a
  child-process hammer that is killed if it wedges).
- **bench(beir): BEIR rounds 1-2, tag-lanes-muted diagnostic arm, dense-free
  know/miss tooling** (#482, #487). Adds BEIR corpus builders and `beir_*`
  profiles (per-profile `min_file_bytes`), `beir_ndcg.py`, ladder
  `--rank-dump`, needle/gold banks for 20 BEIR sets, and two opt-in `[know]`
  keys, `neutral` and `fitted_inputs`, both defaulting to `None` (legacy
  behaviour, no shipped-default change). Results are on #482.
- **repo: benchmark receipt trees are no longer tracked** (#484).
  `benchmarks/dogfood/**/receipts*/` is ignored. Receipts are archived in the
  private `mbachaud/cymatix-receipts` repository; the history up to `e3825e4b`
  keeps the old copies.

## 0.11.0 (2026-10-01)

**Use Cymatix while you build with it: several knowledge stores and engine
builds served at once, tracked folders kept fresh, 1:1 engine comparisons,
and an experimental desktop app. No shipped retrieval or delivery default
changes; every new behaviour is opt-in or launcher-side.**

- **release gate: no 947k witness for this release (owner decision,
  2026-10-01).** `docs/RELEASING.md` §3 asks for a merged-stack witness on the
  947k bed. This release ships without one because no retrieval or delivery
  path or default changed. The knowledge-store edits only add helpers
  (`live_gene_ids_for_source`, `tombstone_genes`), and `[sync]` is off by
  default. Evidence instead: CI on every PR, plus the full non-live suite on
  the merged `beta` head. The v0.10.0 witness remains the latest rank and
  delivery receipt.
- **Multi-lane serving ([#472](https://github.com/mbachaud/Cymatix-Context/pull/472)).**
  `[[lanes]]` declares extra launcher-supervised servers, each on its own
  port and store. The primary `stable` lane comes from `[server]` + `[genome]`
  and `bench` from `[server] bench_*`, so existing configs resolve
  unchanged.
  - Validation rejects duplicate names or ports, reserved ports and shared
    store directories.
  - Each lane gets its own shared signals/inbox, vault and OTel instance tag.
  - New: `/api/lanes`, `/api/control/lanes/{name}/{action}`, a dashboard
    Lanes panel and a tray Lanes submenu.
  - `cymatix mcp install --host … --lane …` points a chat at a lane, and
    `cymatix mcp lanes` lists them.
  - The MCP proxy now sends `$CYMATIX_ADMIN_TOKEN` (ingest through MCP used
    to get a 401 when `admin_token` was set).
  - `CYMATIX_SERVER_PORT` is now read.
- **Staging lanes and `cymatix compare` ([#474](https://github.com/mbachaud/Cymatix-Context/pull/474)).**
  `genome_source = "snapshot:<lane>"` serves a consistent SQLite-backup copy
  of another lane's store, so a newer engine build never writes to the live
  store. The copy can be refreshed from the dashboard.
  - `GET /admin/config-dump` returns the loaded runtime config (secrets
    redacted), the engine commit and the store identity.
  - `cymatix compare --lanes A,B --queries FILE` writes a per-query diff
    receipt that embeds both config dumps.
  - Live control on one snapshot with the same engine: 4/4 queries
    identical, mean Jaccard 1.000.
- **Delta sync ([#473](https://github.com/mbachaud/Cymatix-Context/pull/473)).**
  `[sync]` (default **off**) runs an in-process worker that keeps tracked
  folders in step with the store.
  - Changed files are re-ingested and their stale chunks soft-tombstoned;
    deleted files are tombstoned. Before this, every ingest path left the
    old version of a changed file live beside the new one.
  - Guards: a missing root is skipped; a mass delete touches nothing until
    `POST /sync/rescan {"allow_mass_delete": true}`; a per-pass ingest budget;
    a single-writer lease.
  - `GET /sync/status` and metric `cymatix_sync_events_total`.
- **Brand assets ([#475](https://github.com/mbachaud/Cymatix-Context/pull/475)).**
  `assets/brand/cymatix-mark.svg` is the single source for every icon,
  rendered by `scripts/build_brand_icons.py`.
  - The tray now shows the Cymatix mark (it used to be a drawn ring) and the
    dashboard has a favicon.
  - App icons for the desktop build are included.
- **Desktop app, experimental ([#476](https://github.com/mbachaud/Cymatix-Context/pull/476)).**
  `desktop/` is an Electron window and tray around the launcher, which runs
  as a headless sidecar.
  - Launcher side: `--headless --port 0`, a READY handshake, a per-launch
    token, `/api/shutdown`, a parent watchdog and an embedded dashboard
    layout.
  - Tray and badge show lane health; there is a native-actions rail.
  - `cymatix_context.desktop_entry` is a single bundled-engine entry. The
    build and signing workflow runs only on `desktop-v*` tags.
  - Packaged builds, signing and auto-update are not yet exercised
    ([#477](https://github.com/mbachaud/Cymatix-Context/issues/477)).
- **fix(launcher): a launcher now stops the cymatix it started.** The app
  lifespan's re-adopt marked the launcher's own child as adopted, so launcher
  shutdown left it running. Found live as an orphan on :11437 (#476).

- **docs: Product Hunt launch positioning.** The package summary, README
  tagline and GitHub About now read "Same query, same answer: deterministic RAG
  for agents". The README states the EnterpriseRAG-Bench leaderboard entry in
  percent (Overall 33.93%). The wiki's 0.10.0 section is dated 2026-09-30 to
  match the tag. No code or default changes. The PyPI summary updates with the
  next published release.

## 0.10.0 (2026-09-30)

_Pre-release `v0.10.0b1` tagged 2026-09-13 from `beta` (`pip install --pre cymatix-context==0.10.0b1`)._

**Opt-in full-text companion delivery, three gated migrations (#417 canonical
wire, #430 tier seat floor, #431 harmonic batching), the #453 measurement-gate
fix, and launcher status hardening (#457, #460). No shipped retrieval or
delivery default changes: every new behaviour is opt-in.**

- **release gate: merged-stack witness (2026-09-29).** The 947,531-document
  ERB bed completed all 470 queries with zero errors at
  `a5a5dbef7d30fb0dc160077288f0427c71b21137`: beta plus #460.
  **EXACT_REPRODUCE:** all 11 compared per-needle rank, delivery and
  diagnostic fields match the v0.9.2 release witness. The run delivered
  **314/470 (0.668085)**, with r@12 0.6809 and final r@12 0.6830, +0/−0
  delivered. Comparison:
  `benchmarks/dogfood/receipts/sweep_v0100_witness_947k_2026-09-29.json`;
  provenance: `benchmarks/dogfood/receipts/sweep_v0100_witness_947k_2026-09-29_manifest.json`;
  BASELINES row `2026-09-29-v0100-merged-stack-witness`. This validates ranks
  and delivery, not latency.

- **docs(bench): packet token cost on the 947k bed.** A tokenizer count
  (tiktoken `o200k_base`) of the saved ERB packets gives these per-packet
  means over 500 questions: compressed 12 seats at the shipped
  `expression_tokens = 7000`, **8,345 tokens**; full text 12 seats, **12,650**;
  the opt-in 12 + 4 companion profile, **15,917** (1.9x compressed). The
  7,000 budget is a characters/4 estimate, so a full 12-seat packet runs about
  19% over it. Companions attach only under `full_text_delivery = true`, so
  shipped defaults add none. The shipped default cuts about a third of ERB
  queries to 6 seats (#430), so its mean is at or below the 12-seat figure.
  Receipt: `benchmarks/dogfood/erb/receipts/packet_token_cost_947k_2026-09-29.json`;
  write-up: `docs/benchmarks/2026-09-29-packet-token-cost.md`.
- Add opt-in complete stored body delivery and up to four question-ranked
  chunks from already selected sources. Primary retrieval scores and ordering
  remain separate from supplement selection. No new LLM dependency is required.
- The full-text profile uses 25,000 estimated expression tokens and caps
  serialized evidence at 100,000 characters. Shipped defaults remain compressed
  with 7,000 expression tokens until the paired default-promotion gate passes.
  Oversized documents yield as whole
  items; full-text mode does not silently truncate stored bodies. This can use
  more downstream tokens. Set `full_text_delivery=false`, `companion_chunks=0`,
  and `expression_tokens=7000` to restore compressed delivery.
- Structured packets expose freshness-labeled supplements in `companions`.
  Source lookup uses a new SQLite source index and shard ownership routing,
  respects party attribution, and excludes archived chunks.
- Include the prepared #417/#430/#431 migration tools with canonical wire,
  tier-seat-floor, and harmonic-batching features still opt-in. Their benchmark
  gates remain open; #453 was not resolved in `v0.10.0b1` (fixed below).
- The historical Sol paired gain motivated the generalized rule; it is not a
  measured score for this production implementation. Stored sequence positions,
  eligibility filters, and current retrieval settings can change selections.
  See [settings and evidence](docs/research/2026-09-14-companion-release-settings.md).

- **Experimental wire vocabulary (#417).** `[budget] wire_format = "canonical"`
  selects document tags/headers, canonical decoder text and JSON response
  fields across HTTP, CLI and MCP. Legacy wire bytes remain the default;
  SQL and Python persistence fields are unchanged. Packet source and local
  identities remain separate. See `docs/ROSETTA.md`.
- **Experimental tier seat floor (#430).** With
  `[budget] tier_seat_floor_enabled = true`, TIGHT and FOCUSED cuts honor
  `min_delivered_docs` when eligible candidates are available. Tier labels,
  legacy sparse fallback and the final token-budget constraint are preserved.
- **Experimental harmonic batching (#431).** With
  `[retrieval] harmonic_batching_enabled = true`, oversized pools use
  connection-local temporary candidate storage and stream eligible links
  without exceeding SQLite's bind limit. Disabled by default pending paired
  measurements on a populated harmonic-link bed.
- **fix(bench): pool-depth admission gate matches its contract (#453).**
  `probe_pool_depth.py` now refuses a verdict on any `--limit` below the
  declared target count (the receipt records `partial_run` and
  `inconclusive_reason`), counts `post_shortlist` membership only when the
  shortlist `filter_status` is `applied`, and requires a captured `fts_raw`
  before a query counts as a measured lexical admission. All three gaps
  inflated `present`, the direction that turns a KILL into a PASS. The
  stage capture adds `filter_reason` to an unapplied shortlist
  (`disabled`, `prefilter_owns`, `fts_unavailable`, `no_candidates`,
  `no_usable_terms`) so a closed configuration gate and a query with no usable
  terms are no longer one label. Measurement-only: retrieval and ranking are
  unchanged. No committed receipt is re-graded here.
- **fix(status): launcher host status probe follow-ups (#460).** A loopback status
  probe (`cymatix-status` and the launcher's host status panel) no longer
  reads proxy environment variables: with `http_proxy` set and no
  `no_proxy` covering loopback, the loopback health probe went to the
  proxy, and a stopped server could read healthy. An explicit remote
  `--server-url` keeps the normal proxy handling.
  `CYMATIX_STATUS_TIMEOUT_S` values above 60 s are clamped to 60 s (earlier
  releases accepted parseable values above 60 s without a ceiling), and the
  warning now names the value actually used rather than the 10 s default.
  The self poll refusal now matches the launcher's host and port whatever
  the scheme, and reads a `CYMATIX_LAUNCHER_URL` written as a bare host and
  port (`localhost:11438`) as `http://` instead of denying nothing. One
  faulting or out of range wall clock reading can no longer hold the panel's
  only refresh slot for the life of the process.
- **fix(packet): zero-match queries return a miss instead of HTTP 500 (#462).**
  When a query matched no document on any tier, `PromoterMismatch` escaped the
  packet builder, so `/context/packet`, `/context/refresh-plan`, `/context`
  with `response_mode: "packet"`, `cymatix packet` and the MCP packet tools all
  failed. They now return `miss { reason: "no_promoter_match" }` with empty
  evidence, as `/context` already did. Retrieval and ranking are unchanged.
- **Benchmark preparation.** `benchmarks/dogfood/migrations/` prepares
  explicit paired arms and captures per-query identities and wire hashes.
  These changes do not claim full-scale gate receipts or promote defaults.

## 0.9.2 (2026-09-08)

**Ingest at scale and the #411 default flip (PRs #424, #425), a
default-inert W2.2 combinator with its kill receipt (#428), a never-swallow
fix on the harmonic tier (#432), and the 0.9.2 bench ledger (#426, #427,
#429). One ingestion default moves — `[ingestion] entity_autolink_hub_cutoff` — and it
supersedes the 0.9.1 entry below that shipped the same knob at `0`.**

- **release gate: final merged-stack witness (2026-09-08, #450).** The
  947,531-document ERB bed completed all 470 queries with zero errors at
  `8cab199e97ae1080b8915fe0a4536a4c5ce1aa36`, after PRs #446–#449.
  **EXACT_REPRODUCE:** all 11 compared per-needle rank, delivery, and diagnostic
  fields match the frozen floor-12 reference; **314/470 delivered (0.668085),
  r@12 0.6809, final r@12 0.6830, +0/−0 delivered**. Comparison:
  `benchmarks/dogfood/receipts/sweep_v092_witness_947k_2026-09-08.json`;
  provenance: `benchmarks/dogfood/receipts/sweep_v092_witness_947k_2026-09-08_manifest.json`;
  BASELINES row `2026-09-08-v092-merged-stack-witness`. The original DB/WAL
  metadata and Headroom inputs were preserved, and the measured worktree
  remained clean. This validates ranks and delivery, not latency. The
  September 4 receipts remain historical evidence for their own pinned stacks.

- **fix(config): recover from malformed section shapes (#447, closes #418 and
  #421).** Known top-level TOML sections with non-table values now warn and
  fall back without discarding valid settings, aliases, or environment
  overrides. Existing table-field validation remains in force. The retrieval
  dimensions guide now distinguishes implemented capabilities and historical
  results from shipped activation defaults; runtime defaults are unchanged.

- **test: restore golden, Windows, and dependency coverage (#448).** Archived
  Stage5 rendering and current default/generic caller parity run without an
  opt-in test flag; the historical golden bytes remain unchanged. Windows
  checks use native Bash via stdin and find the CLI in the active Python
  environment. Contributor dependencies declare `rank-bm25` and `httpx2`;
  CI checks its promised optional imports before running the full suite.
  Runtime behavior and retrieval defaults are unchanged.

- **fix(deploy): constrain Docker observability to the local host (#449, closes #434).**
  All seven published ports bind to `127.0.0.1`; Grafana anonymous Viewer
  access is opt-in through `CYMATIX_GRAFANA_ANON`. The initial admin password
  accepts `CYMATIX_GRAFANA_ADMIN_PASSWORD`, with the existing `admin` fallback
  retained only for trusted-host loopback setup. Existing Grafana volumes
  retain their password. The Docker and architecture guides explain the
  unauthenticated internal telemetry APIs and remote-deployment controls.
  Regression tests parse the Compose configuration; native setup scripts
  identify their trusted-host scope.

- **fix(concurrency): complete the deferred isolation fixes (#449, closes #439).**
  Serialize SPLADE's first model load and publish the fully initialized
  model last; bound the freshness mtime cache and clear it in place on
  `/admin/refresh`; publish independent score-map copies under the store
  lock while preserving request-local refinement. Retrieval score arithmetic
  and configuration defaults are unchanged. This completes the concurrency
  work described as deferred in the earlier audit-port entry below.

- **fix(bench): distinguish retrieval admission from later score-map presence (#446).**
  Opt-in ERB stage provenance records candidate counts and watched document
  membership before and after shortlist filtering, scoring, return expansion,
  and blend. Failed, skipped, and unsupported observations stay unmeasured;
  the pool-depth probe requires a complete observed cohort for an admission
  verdict. Retrieval defaults and normal response schemas are unchanged. See
  `docs/benchmarks/stage-provenance.md` for supported paths and receipt usage.
  The ladder also exports observed budget tiers; a real CLI test verifies its
  configuration-to-receipt path. The test audit closes filtering/failure gaps
  and repairs two fixtures that previously skipped their central assertions.

- **fix(scripts): `scripts/ingest_all.py` takes its sources from the command
  line.** Remove the built-in list of six source roots. The stale
  `cymatix_context.provenance` import had also stopped the script before
  argument parsing; it is repaired here (the module moved into the identity
  package in an earlier restructure). Missing `--sources` now prints usage and
  exits 2 unless `--sharded --agent-source` is supplied. Monolithic agent-only
  runs now error; sharded agent-only runs no longer also consider the removed
  corpus roots. Explicit-source parsing and selection are unchanged once the
  module is reachable. Test: `tests/test_ingest_all_sources.py`.

- **feat(launcher): graph summary panel on the Knowledge store tab.** The
  dashboard now shows how much of each graph layer the active genome actually
  holds: documents and how many of them a COVER relation touches, distinct
  undirected COVER links beside the stored row count, `CHUNK_OF` structure
  links, harmonic co-activation links, and distinct entities beside their
  membership rows. Implements
  `docs/archive/superpowers/specs/2026-07-13-launcher-graph-summary-design.md`; it is a
  ledger, not a renderer, and nothing is drawn. New
  `cymatix_context/launcher/graph_summary.py` reads the genome over a
  short-lived `mode=ro` connection with `PRAGMA query_only=ON`, does not modify
  the genome, and caches by resolved path for 30 seconds, so the 2-second poll
  costs a dict lookup. Concurrent requests share one refresh per path, with
  the 30-second TTL starting when the read finishes. The read-only URI comes
  from `Path.as_uri()`, the form
  `cymatix_context/cli/cmd_status.py` uses: it percent-encodes, so a genome
  path containing `#` cannot re-parse and drop `?mode=ro`. The
  distinct-pair count needs a temp B-tree over every COVER row (measured 1.7 s
  at 800,000 rows, ~10 s at 7.2M), so it is skipped above
  `COVER_LINKS_MAX_ROWS = 500_000` and the panel reports stored rows instead.
  An unreadable store renders the unavailable state with the reason in the log
  and never on the page. Panel omits itself when the active genome file is not
  on disk. No new dependency, endpoint, config key or client-side script.
  `tests/test_launcher_graph_summary.py`.

- **fix(launcher): the collector publishes the real active genome path.**
  `_database_panel` lowercased `active_genome_path()` before publishing it as
  `state["database"]["active_path"]`. On a case-sensitive filesystem the result
  names a file that does not exist, so anything opening that string fails; the
  graph summary hands it straight to sqlite, which is how it surfaced. The
  registry's own `is_active` still compares case-insensitively, so a Windows
  genome selected as `F:/Genomes/...` and discovered as `f:/genomes/...` is
  unaffected.

- **docs: hosted-session security, RBAC, and encryption review** lands as
  `docs/reviews/2026-09-01-hosted-session-security-review.md` — read-only
  source review of the auth/identity/retrieval-scope/encryption surface for a
  hosted multi-VM deployment, with a P0/P1/P2 roadmap; pointers re-verified
  against `beta` (drift noted in-doc) and the top finding filed as #434
  (`deploy/otel` compose publishes all ports with Grafana `admin/admin` +
  anonymous Viewer at review time; fixed in #449). The review itself
  changed no code or defaults.
- **DEFAULT FLIP: `[ingestion] entity_autolink_hub_cutoff` `0` → `200`
  (#425, closes #411).** The 0.9.1 entry below ("default `0` = off = legacy,
  byte-identical; flip proposal tracked in #411") is superseded — a fresh
  install now drops entities with more than 200 `entity_graph` postings from
  the auto-link probe set. Both #411 flip conditions are receipted:
  (1) **retrieval null** —
  `benchmarks/dogfood/receipts/entity_hub_cutoff_retrieval_ab_enronqa_2026-08-30.json`,
  the `enronqa_bed_v2` / `v2c` cutoff twins (0 vs 200, gene-id-set digests
  identical `158fa8a3…` = content-equality proof, n=500): delivered / r@12 /
  fr@12 / median rank identical to full precision, **0/500 per-needle
  delivered flips in both the 0.9.0 and 0.9.1 configs**; (2) **post-tagger-v2
  re-measure** —
  `benchmarks/dogfood/receipts/entity_hub_cutoff_reprobe_85k_taggerv1_2026-08-30.json`
  and `…_reprobe_85k_taggerv2_2026-08-31.json`, paired 500-document read-only
  replays on content-identical 84,677-gene beds (v2 = tagger v1, v3 = tagger
  v2): tagger v2 removes 15.2% of distinct entities (239,302 → 202,844) but the
  natural hub population persists and grows slightly (`enron` 15,397 → 16,048
  postings — junk removal frees slots in the 15-entity cap); at cutoff 200,
  **0.22% of entities (441) still hold 30.1% of postings**, and the mean
  per-link call falls **4.15 → 0.42 ms** at 85k (~340× in the #412 padded-bed
  receipt). What changes on disk: which relation=5
  COVER edges form (v3 replay sample: 4,548 → 2,984 edges, 2,746 lost / 1,182
  gained) — query-inert at shipped defaults (W2.1 cover-walk kill receipt,
  #408), and the padded 597k bed built at cutoff 200 is the same bed the 0.9.1
  gate sweep certified. [BASELINES](docs/benchmarks/BASELINES.md) rows:
  `2026-08-30-entity-hub-cutoff-retrieval-ab` and
  `2026-08-31-entity-hub-cutoff-reprobe-85k`. Scope: `IngestionConfig`, shipped
  `cymatix.toml`, and `docs/config-reference.md` move to `200`; the bare
  `KnowledgeStore` kwarg
  default stays `0` (non-config constructors keep byte-identical legacy
  linking — the `rrf_k` flip pattern); the bench builder is unchanged and reads
  the cutoff only from `CYMATIX_BFM_HUB_CUTOFF`. **Opt back in to legacy
  linking: `entity_autolink_hub_cutoff = 0`.** Tests:
  `tests/test_entity_autolink_hub_cutoff.py` (default assertion flipped),
  `tests/test_config_default_honesty.py` ratchet.

- **perf(storage): `idx_filename_gene` index on `filename_index(gene_id)` +
  `KnowledgeStore(entity_autolink=False)` scheduling knob (#424) — the
  residual >150k-document ingest decay is closed.** The per-upsert
  `DELETE FROM filename_index WHERE gene_id = ?`
  (`storage/indexes.py::sync_filename_index`) was a full-table scan (`EXPLAIN`
  = `SCAN filename_index`; 571,999 rows on the finished bed), i.e. O(N) per
  insert: **42.7 ms warm scan at 572k rows vs 0.002 ms indexed (~20,000×)**.
  Receipt
  `benchmarks/dogfood/receipts/ingest_residual_decay_enronqa_2026-08-30.json`
  (the cutoff-200 full rebuild, 596,707 documents in 4h58m against a ~26h
  uncapped trajectory): the O(N²) signature is gone, worker tagging throughput
  is flat ~50 docs/s to 580k, and the writer's residual decay is linear in N
  (38.4 → 32.7 docs/s over 479k → 656k processed) — it reconciles exactly with
  the unindexed DELETE; FTS5 stays refuted (0.07% of writer wall). The index
  is content-neutral (no document, tag, or edge changes); **existing stores
  gain it on their next writable open** (the DDL pass calls
  `filename_anchor.ensure_schema`). With it, bulk builds become tagging-bound
  (~3.3 h projected for the 517k-file bed). The scheduling knob —
  `KnowledgeStore(entity_autolink=False)`, and `--no-entity-autolink` /
  `CYMATIX_BFM_ENTITY_AUTOLINK=0` on `scripts/build_fixture_matrix.py` — skips
  COVER-edge formation while still writing `entity_graph` rows (equivalence
  receipt: only default-inert relation=5 edges differ); `sync_entity_graph`
  threads it with the hub cutoff as **off > cutoff > legacy**. Default
  unchanged (auto-link on). Narrative:
  `docs/benchmarks/2026-08-30-enronqa-ingest-decay.md`. Tests:
  `tests/test_entity_autolink_schedule.py`.

- **perf(ingest): `bed_provenance` table + `cymatix diag bed`, the
  `bulk_load` SQLite memory profile, and the bench-builder commit batcher —
  port of the never-committed 2026-08-24..27 perf/ingest lane (#438;
  worktree `claude/v0-9-0-planning-dc7564`, base `5f5c677`).** Every
  writable open
  now creates the append-only `bed_provenance` table (`CREATE TABLE IF NOT
  EXISTS`; content-neutral — no document, tag, or edge changes) so a bed
  carries its own history: `scripts/stamp_bed_provenance.py` and
  `scripts/build_erb_blob_v09x.py` append build / ingest / stamp rows
  (cymatix version, git sha + dirty flag, `ingest_c`, the ingest-affecting
  config subset, gene/FTS counts, optional gene-id digest), and
  `cymatix diag bed [--db PATH] [--identity] [--json]` reads them back over a
  `mode=ro` connection with config drift between rows — the bed-identity /
  `ingest_c` house rule in `docs/benchmarks/BASELINES.md` now has code behind
  it. The snapshotted knob set includes `[ingestion]
  entity_autolink_hub_cutoff` (#411/#425, added to `beta` after this lane's
  base), since it decides which `gene_relations` relation=5 COVER edges a bed
  carries. `CYMATIX_MEM_PROFILE=bulk_load` (single-writer ingest only; NOT for the
  server) gives the writer a page cache up to 4 GiB: 64 MiB vs 4 GiB measured
  **6.47 vs 16.16 genes/s** on the 22.7 GiB ERB bed with identical write
  volume, i.e. the whole 2.5× is upsert-path lookups
  (`benchmarks/dogfood/receipts/ingest_commit_batch_ab.json`,
  `…_cache64.json`). This closes two latent breaks in beta's already-shipped
  `scripts/build_erb_blob_v09x.py`, which imports
  `cymatix_context.storage.provenance` unconditionally (ImportError after the
  multi-hour build) and defaults `--mem-profile bulk_load` (silently fell
  back to the 64 MiB `auto` cache via `_MEM_PROFILES.get(profile, auto)`).
  Bench builder `scripts/build_fixture_matrix.py` (env knobs, no
  `cymatix.toml` surface): `CYMATIX_BFM_COMMIT_BATCH` (default `0` = inert
  commit-per-gene; `K` = one durable commit per K genes with
  `CYMATIX_BFM_WAL_VALVE_MB` / `CYMATIX_BFM_RAM_FLOOR_MB` early-flush valves;
  1.234 → 0.929 write MB/gene at 5000, content-equivalent across arms),
  `CYMATIX_BFM_MAX_FILES` (deterministic prefix cap for scale curves),
  **blob-mode `--rebuild` now honoured under `--parallel`** — a killed
  parallel blob build resumes into the existing `.db` (`_filter_to_unseen`
  drops only files with durable `bfm_completed_files` markers)
  instead of losing every gene; before, blob mode always rebuilt and silently
  ignored the flag. Completion markers commit with the file's final successful
  gene, so both blob and sharded resume retry files interrupted mid-chunk-batch
  by a pause or crash. Legacy beds without markers replay through idempotent
  upserts once instead of assuming any `source_id` proves the file complete.
  The **sequential** blob path is unchanged: it walks roots
  through `ingest_tree` and never materialises a file list, so there is
  nothing for `_filter_to_unseen` to filter and `build_profile` keeps the
  historical delete-and-rebuild there (with a warning naming `--parallel`)
  rather than re-ingesting every root into a bed that already holds them.
  So `--mode blob` with no flags behaves exactly as it did before this
  entry. Parallel drains are
  **ordered** by default (`imap` rather than `imap_unordered`) so
  `gene_relations` matches the sequential path (28,767 vs 28,765 rows
  observed; `ingest_equivalence_erb.json`: content_equal=true, 4.85× at
  workers=6). Also ships `scripts/ingest_commit_batch_ab.py`,
  `scripts/sqlite_cache_ab.py`, and the `ingest_write_path_ab.json`
  (deferred-index arm: negative, 0.05×), `ingest_scale_100k_curve.csv` /
  `_250k_curve.csv` receipts. Shipped server and CLI defaults unchanged.
  Tests: `tests/test_bed_provenance.py` (17), `tests/test_mem_budget.py`
  (+2), `tests/test_build_fixture_matrix.py` (+25).

- **feat(retrieval): `eps_band_coverage` combinator — opt-in, default-inert
  (#428; W2.2-narrow, KILLED by its own receipt, kept as an arm).** Identical
  ε-band walk to `eps_band`; inside a band, distinct-query-term coverage breaks
  the tie first (then rerank, then fused, then id). Coverage is computed only
  when a query's effective combinator selects it (top-60 fused head, one
  SELECT, `coverage_tiebreak` signal), so the shipped map (all five classes →
  `eps_band`) pays nothing. `retrieval/rerank_combinators.py::VALID_COMBINATORS`
  is now the single source of truth for the combinator names (validated at
  config load and in `KnowledgeStore.__init__`, replacing a drifted literal
  tuple). The evidence for it —
  `benchmarks/dogfood/erb/receipts/semantic_above_gold_947k_2026-08-31.json`,
  gold out-covers the interloper majority on 16/21 rank-reachable ERB semantic
  misses — and the kill —
  `benchmarks/dogfood/erb/receipts/w22_coverage_kill_2026-08-31.json`, full
  470-needle arm on the 947k bed vs the floor-12 reference: **delivered 0.6681
  → 0.6681, +0/−0 paired in every class**, 0/21 audit targets converted, fr@12
  +1 needle, 67/470 final-rank moves (the mechanism ran as designed). Cause of
  death is band geometry, not signal validity: at `rrf_k = 20` the fused head
  decays ~36% relative by rank 13, so rank-13+ gold never shares an ε band with
  the top-12, and widening δ reintroduces the unbanded-additive failure wave-1
  measured (semantic r@12 0.32 → 0.16). Opt in per class with
  `rerank_combinator_by_class = { <class> = "eps_band_coverage" }`. Tests: 8
  new in the combinator suite; `tests/test_sharded_adapter_parity.py`
  whitelists `_coverage_for` (per-shard `query_docs` helper, same convention
  as `_rerank_effective` / `_score_rerank`).

- **fix(retrieval): the harmonic tier warns and skips over
  `SQLITE_LIMIT_VARIABLE_NUMBER` instead of silently failing (#432, closes
  #431 tier 1).** Tier 5 binds the whole pre-shortlist candidate pool twice
  (`gene_id_a IN (...) AND gene_id_b IN (...)`). On bulk beds that pool comes
  off the unbounded tag lanes — receipt
  `benchmarks/dogfood/erb/receipts/harmonic_off_dilution_2026-09-01.json`
  (`harmonic_tier_liveness`, PR #429): ERB 947k median 171,745 candidates, max
  550,202, i.e. ~343k bound parameters against `SQLITE_LIMIT_VARIABLE_NUMBER`
  = 32,766 — so SQLite raised `OperationalError: too many SQL variables` and
  the bare `except Exception:` swallowed it at DEBUG; the tier never fired on
  any large bed and nobody was told (a never-swallow-rule violation).
  `query_docs` now probes `connection.getlimit(SQLITE_LIMIT_VARIABLE_NUMBER)`
  (new `_sqlite_variable_limit` helper, fallback 999 where `getlimit` is
  unavailable), skips the harmonic query with **one `log.warning` per store
  instance** when `2 × len(candidate_ids)` exceeds it, and the bare except now
  logs at WARNING with `exc_info`. **Ranking is byte-identical below the
  limit** — same SQL, same bonus arithmetic, same `fuser.add_tier` call, pinned
  by `tests/test_harmonic_tier_limit.py` (dict-equal `last_query_scores` /
  `last_tier_contributions` against a never-skip run). `harmonic_links` holds 0
  rows on every current bench bed, so shipped ranking is unaffected either way;
  the behavior-changing variant (bound or batch the list so Tier 5 can fire on
  large populated beds) stays open on #431.

- **fix(retrieval): the ΣĒMA vectorless auto-gate now arms by a one-shot
  probe on full-pool queries, not only on the undersized-pool cycle (port of
  campaign-branch `2259cbf`; default-inert).** The gate (`_sema_vectorless`)
  was armed exclusively from `_build_sema_cache()`, which runs only when the
  lexical tiers leave the candidate pool undersized (`len(gene_scores) <
  limit // 2`) — so on a vectorless bed whose queries always fill the pool
  (100k / 829k) it never armed and every query paid the Tier-4
  `codec.encode()` RTT for a tier that cannot produce a candidate.
  `KnowledgeStore._probe_sema_vectorless()` closes that with a single
  `SELECT 1 FROM genes WHERE embedding IS NOT NULL LIMIT 1`, memoized per
  store lifetime by `_sema_probe_done` and re-armed by
  `invalidate_sema_cache()`; a failing probe degrades to the pre-gate
  behaviour. Beds with vectors are byte-identical (the probe finds a row and
  arms nothing). **At shipped defaults this is unreachable**: `[ingestion]
  sema_embed_on_ingest = false` (#371) leaves `_sema_codec` `None`, so only
  opt-in ΣĒMA beds are affected. `ShardedGenomeAdapter` gets the matching
  no-op shim. Tests: `tests/test_sema_vectorless_gate.py` (4 new; 3 were
  red on beta before the port), plus two entity-graph delivered-set
  blast-radius regression tests in `tests/test_d8_entity_graph.py` (port of
  `cf101bc`; already green on beta, pure coverage).

- **docs: the 2026-08-09 A/B data campaign's analysis and plan are ported
  from `claude/ab-data-cymatics-pki-dff9c6`** —
  `docs/benchmarks/2026-08-09-candidate-cascade-map.md` (`daaa6af`, "PKI
  admits zero gold") and `docs/archive/superpowers/plans/2026-08-09-ab-data-campaign.md`
  (`fe2ef73`/`b164be4`), each with a port-provenance block; their ~5.4 MB of
  wave0a/wave3b/wave3d ladder receipts are archived in the `cymatix-receipts`
  repository (`mirror-branches/claude__ab-data-cymatics-pki-dff9c6/`), not
  ported, and ledger Addendum 7's receipt pointer now cites that mirror.

- **bench (no default moves):**
  - **#427 — 947k `min_delivered_docs` width curve, 12 confirmed:** delivered
    **0.6298 → 0.6447 → 0.6681** at floor 0 / 6 / 12, delivered sets strictly
    nested (+7/−0, then +11/−0), map + final ranks byte-identical across all
    three arms; floor 6 forfeits 11 needles because the classifier's 8-cap
    class is never lifted (BASELINES row `2026-08-31-floor-width-curve-947k`,
    receipt `benchmarks/dogfood/erb/receipts/floor_width_curve_947k_2026-08-31.json`).
    The EnronQA paraphrase crater is closed as a lane — lexical anchor loss on
    25/31 orig-hit/rephrase-miss pairs, coverage discrimination killed for
    that corpus (`docs/benchmarks/2026-08-30-enronqa-paraphrase-crater.md`);
    the ERB semantic-cap decomposition (`semantic_vocab_gap_947k` /
    `semantic_above_gold_947k` receipts) is what revived W2.2 for #428.
  - **#426 — semantic-portfolio lane: LoCoMo(+Plus), MULocBench, and
    FinanceBench adapters + baselines** (emitter → profile → resolver → ladder,
    the EnronQA pattern; all beds tagger-v2). Baselines on shipped v0.9.1
    defaults: LoCoMo delivered 0.4348 / r@12 0.4857 (n=2,378; the cognitive
    split is a 3/401 blackout that the paper's own dense baselines fail
    identically), MULocBench delivered 0.4485 / r@12 0.4824 cold-gated (the 0.444 / 0.481 warm run is marked deprecated in `muloc_budget_ab_2026-08-31.json`; n=680; exact-commit
    subset n=70: 0.500 / 0.571), FinanceBench delivered 0.153 (n=150;
    metrics-generated 0/50 — a doc-routing blackout). **New-corpus rows, NOT
    comparable to any ERB or EnronQA row.** Receipts under
    `benchmarks/dogfood/{locomo,muloc,financebench}/receipts/`; campaign doc
    `docs/research/2026-08-31-semantic-portfolio-lane.md`; the
    `expression_tokens` 7000 → 14000 cell is NULL on both corpus families.
  - **#429 — ERB 947k Phase-1/2 admission campaign, verdict doc
    `docs/research/2026-09-01-erb-phase2-admission-verdict.md`:** the
    admission thesis LIVES with corrections — 66 of the 109 pool-absent misses
    have gold at candidate depth 1000 (pre-registered kill under 30), but depth
    never improves gold's fused rank (0 better / 38 same / 69 worse of 107) and
    a bare depth-1000 flip projects **0.634 [0.572, 0.661] vs 0.668 shipped**;
    no default moves. Receipts
    `benchmarks/dogfood/erb/receipts/pool_depth_forensics_2026-09-01.json`,
    `pool_depth_addendum_2026-09-01.json` (+ `.NOTE.md`), and the four
    `verify_a1_*_2026-09-01.json` lenses.

- **Known (0.9.2):** `[budget] min_delivered_docs` does not floor the
  TIGHT/FOCUSED budget-tier cuts (`pipeline/tier_logic.py` `candidates[:3]` /
  `candidates[:6]`, applied before the floored classifier cap): **152 of 470
  ERB 947k needles deliver 6 seats at floor 12**, including 119 of the 314
  hits, and the seat count flips 6 ↔ 12 on 33/216 needles when only admission
  knobs move — every delivery-based A/B on that bed is confounded until the
  floor reaches the tier cut. Receipt
  `benchmarks/dogfood/erb/receipts/verify_a1_completeness_2026-09-01.json`.
  The fix (extend the same knob to the tier cuts) changes shipped seat counts
  on ~32% of ERB needles, so it is receipt-gated and tracked in #430, not
  patched here.

**ROSETTA Tier 2 — software-lexicon aliases (spec:
`docs/archive/superpowers/specs/2026-08-30-v091-readme-wiki-rosetta-design.md`).**
Additive-only canonical-name aliases across the config, CLI, HTTP, and MCP
surfaces — every legacy bio-named surface keeps working unchanged. On the
config/env surfaces, collision (both names present) resolves legacy-wins
with a warning naming both, so no default or shipped behavior changes; the
CLI is deliberately exempt from that rule (see the `feat(cli)` entry
below — explicit dual-flag CLI input gets argparse's native last-wins
instead). Tier 3 — the wire-surface rename (`<GENE>` assembly blocks,
decoder prompts, response field names, `/stats` keys) — is out of scope
here because it alters delivered bytes; deferred to its own byte-level A/B
gate and tracked as issue #417.

- **feat(config): `[compressor]`/`[knowledge_store]` section aliases,
  `[budget]` key aliases, `CYMATIX_STORE_PATH` env alias, unknown-section
  warning (Task A1).** `cymatix_context/config.py` gains
  `_SECTION_ALIASES` (`compressor` → `ribosome`, `knowledge_store` →
  `genome`) and `_KEY_ALIASES` (`[budget] retrieval_tokens` →
  `expression_tokens`, `max_docs_per_turn` → `max_genes_per_turn`);
  `CYMATIX_STORE_PATH` aliases legacy `CYMATIX_GENOME_PATH`. Any
  top-level `cymatix.toml` section this loader doesn't recognize now
  warns via `_warn_unknown_sections` instead of vanishing silently —
  closes the sharpest pre-existing gap (an unrecognized `[compressor]`
  used to produce no signal at all). Collision rule: legacy name wins, a
  warning names both, so no default or shipped behavior changes. Review
  round 1 fixed two follow-on bugs: a `[budget]` alias/legacy collision
  was leaking a spurious "Unknown keys in [budget]" warning alongside the
  intended collision warning (the alias key is now always popped once
  handled, not only on the non-collision path), and a non-table alias
  value (e.g. `compressor = "notadict"`) was crashing `load_config` with
  `AttributeError` inside `RibosomeConfig` construction because the
  section-alias loop lacked the `isinstance` guard the key-alias loop
  already had — it now warns and leaves the section alone. That guard
  only covers the alias names; the same crash reproduces today for
  *legacy* section values (`ribosome = "notadict"`) on unmodified master
  with no Tier-2 code involved — filed separately as issue #418. Tests:
  `tests/test_lexicon_aliases_config.py`.

- **fix(api): `StatsResult` tier counts read the keys `stats()` actually
  emits (Task A2).** `CymatixSession`'s `StatsResult` construction read
  `chromatin_open`/`chromatin_euchromatin`/`chromatin_heterochromatin`,
  but `knowledge_store.stats()` emits `open`/`euchromatin`/
  `heterochromatin` — every tier count in `cymatix diag corpus` printed 0
  regardless of corpus state. Now reads the new keys with the old ones as
  fallback. Tests: `tests/test_stats_result_tiers.py`.

- **feat(cli): `cymatix document get|preview` alias, `--max-docs` flag
  alias (Task A3).** `document` is a first-class top-level subcommand in
  `dispatcher.py`, resolved to the same `cmd_gene.run` function object as
  legacy `gene` (identity-asserted in tests, not just behaviorally
  equivalent). `--max-docs` shares the `max_genes` argparse dest on
  `packet` and `refresh-targets`. CLI flags are deliberately exempt from
  the config/env legacy-wins collision rule: passing both `--max-genes`
  and `--max-docs` in one invocation is explicit user input, so
  argparse's native last-flag-wins applies as-is — pinned by
  `test_flag_alias_collision_last_wins_is_intentional_cli_exemption` plus
  a comment at each shared-dest `add_argument()` call, so the exemption
  is deliberate rather than an oversight. Tests:
  `tests/test_cli_document_alias.py`.

- **feat(server): `GET /documents/{id}` alias of `/genes/{id}` (Task
  A4).** Registered via `add_api_route` against the same handler with a
  distinct operation id, so there's no OpenAPI collision; JSON responses
  are byte-identical to `/genes/{gene_id}` for both the 200 and 404
  cases. `/genes/{gene_id}` itself is untouched. Tests:
  `tests/test_http_documents_alias.py`.

- **feat(mcp): `cymatix_document_*` tools join the lean core set, new
  `cymatix_document_neighbors`, R4 deprecation nudges (#87, Task A5).**
  `_MCP_CORE_TOOLS` grows to 11 — the five `cymatix_document_*`
  tools (`get`, `query`, `preview`, `fingerprint`, and the new
  `neighbors`) now ship in the default MCP surface alongside the
  original agent-loop five and `cymatix_announce` (added to the core set
  by the 0.9.1 model-contract work); the legacy bio-named tools stay registered
  only under `CYMATIX_MCP_FULL=1`. `cymatix_document_neighbors` is a
  pass-through-equivalent alias of `cymatix_neighbors` (same `query`/`k`
  params, same `/debug/neighbors` call). `cymatix_document_preview`'s own
  parameter is renamed `max_genes` → `max_docs` (still forwarded as
  `max_genes` on the wire) — safe since it has no prior callers pinning
  the old name; `cymatix_splice_preview` keeps `max_genes` untouched. R4
  (#87) soft-deprecation nudges added to the first docstring line of
  `cymatix_gene_get`, `cymatix_splice_preview`, and `cymatix_neighbors`,
  each naming its `cymatix_document_*` replacement — no removals. Tests:
  `tests/test_mcp_document_aliases.py`;
  `tests/test_mcp_tool_names.py`/`tests/test_mcp_server.py` updated for
  the 11-tool core. `cymatix_document_query` tracks its canonical
  original's 0.9.1 signature (`model` / `caller_model_class`, replacing
  `downstream_model`) so the alias stays signature-identical to
  `cymatix_context`.

- **docs: `mcp-tools.md` rewrite (document_* primary), alias-aware
  config-reference headings (Task A6).** `docs/api/mcp-tools.md` replaces
  a stale 1.8KB stub with the full 11-tool core (canonical names
  primary), a legacy-name back-compat table noting the R4 nudge policy,
  the 15 full-surface-only tools grouped by category, env vars (flagging
  that `CYMATIX_MCP_COMPAT` is documented but dead code), and a note that
  Tier 3 wire fields stay legacy-named for now (issue #417).
  `scripts/gen_config_reference.py` learns a canonical-heading map for
  sections with a Tier 2 alias — importing
  `cymatix_context.config._SECTION_ALIASES` off the loaded module rather
  than duplicating it — emitting `[compressor] (legacy alias:
  [ribosome])` and `[knowledge_store] (legacy alias: [genome])` headings;
  `docs/config-reference.md` regenerated, plus hand-authored prose for
  the `[budget]` key aliases (not separate dataclass fields, so the
  generated table can't express them).

- **docs(wiki): `wiki/` becomes the source of truth for both the GitHub
  wiki and cymatixcontext.com/wiki.** 15 pages (`Home`, `Getting-Started`,
  `Architecture-Map`, `Pipeline`, `Retrieval-Dimensions`, `Configuration`,
  `HTTP-API`, `CLI`, `MCP-and-IDE-Integration`, `Agent-Contract`,
  `Observability`, `Benchmarks-and-Receipts`, `Roadmap-and-Releases`,
  `Troubleshooting`, `Lexicon`) plus `_Sidebar`/`_Footer` and 4 shared SVG
  diagrams (pipeline flow, surfaces, token economics, defaults
  switchboard), all in engineering vocabulary with legacy biology terms
  called out inline. Two consumers render from the same Markdown:
  `scripts/sync_github_wiki.py` mirrors it verbatim into the
  `*.wiki` GitHub wiki repo (`--dry-run` supported), and
  `scripts/build_wiki_site.py` renders it into chrome-wrapped static HTML
  for `cymatixcontext.com/wiki/` (tag-scoped href/img-src rewrites so
  wiki-relative links and the shared SVGs resolve under the site's own
  path prefix). 14 new tests in `tests/test_build_wiki_site.py` cover the
  site-render path, including the Home-link and asset-src rewrites.
  The site render also builds a navigation sidebar from `wiki/_Sidebar.md`
  (the same file GitHub uses): a sticky desktop rail with the current page
  highlighted, collapsing to a `<details>` "Pages" block on mobile — JS-free.
- **readme: README.md rewritten 503 → 124 lines as a minimal landing
  page.** Install/quickstart/pipeline-summary/links only; the
  configuration tables, endpoint catalogue, gotchas, and lexicon detail
  that used to live in the README now live on the wiki (`Configuration`,
  `HTTP-API`, `CLI`, `Lexicon`, ...) instead of being duplicated — one
  place to keep current instead of two drifting copies.
- **docs: ROSETTA Tier-1 sweep — software-term prose pass across current
  (non-dated) docs.** Seven commits swapping biology-metaphor prose
  (gene/genome/ribosome/chromatin/splice, ...) for the canonical
  software vocabulary in `CLAUDE.md`, `docs/SETUP.md`,
  `docs/TROUBLESHOOTING.md`, `docs/api/context-endpoint.md`,
  `docs/api/endpoints.md`, `docs/architecture/{DIMENSIONS,
  KNOWLEDGE_GRAPH,OBSERVABILITY,PIPELINE_LANES,SESSION_REGISTRY}.md`,
  `docs/benchmarks/BASELINES.md`, `docs/clients/cli.md`,
  `docs/config-reference.md`, `docs/operations/DENSE_VRAM.md`,
  `docs/operator-runbooks.md`, the launcher
  dashboard/database-panel templates, and `cymatix_context/mcp/server.py`'s
  tool-description strings. Dated docs (benchmarks, council verdicts,
  dated plans, `docs/archive/`) are deliberately left in their
  point-in-time vocabulary. Notable fixes carried in the same sweep
  (found while touching the surrounding prose, not a separate audit):
  - `CLAUDE.md`: `pki_enabled` default-flip date corrected
    2026-08-19 → 2026-08-17 (matches issue #370).
  - `docs/TROUBLESHOOTING.md`: issues URL corrected to
    `github.com/mbachaud/Cymatix-Context/issues` (was pointing at a
    stale fork).
  - `docs/api/endpoints.md`: `/context/packet` response shape corrected
    to the actual `ContextPacket` (`verified`/`stale_risk` buckets, not
    a per-item `verdict` field), `GET /fingerprint` corrected to
    `POST`, the non-existent `/replicate` and top-level `/compact`
    routes corrected to `/consolidate` and `/admin/compact`, `/stats`
    tier keys corrected from `chromatin_*`-prefixed to bare
    (`open`/`euchromatin`/`heterochromatin`), and the
    `ANTHROPIC_BASE_URL` example removed (cymatix registers no
    `/v1/messages` route — OpenAI-chat-completions-shaped only).
  - `docs/architecture/OBSERVABILITY.md`: dashboard count corrected
    6 → 7 (stale since a dashboard was added).
  - `docs/api/context-endpoint.md`: `know_decision.py` /
    `know_calibration.py` source links repointed to their current
    `cymatix_context/scoring/` location (post-restructure dead links).
  - `docs/benchmarks/BASELINES.md`: de-duplicated a repeated
    `sema-readgate-decider` row.
  - `docs/architecture/KNOWLEDGE_GRAPH.md`: ASCII diagrams translated
    to engineering vocabulary (padding/headings preserved).
  - `docs/operator-runbooks.md`: a chromatin SQL literal (an actual
    column value, not prose) restored after an earlier pass
    over-translated it.
- **docs: `docs/ROSETTA.md` retires to a stub.** The full
  biology-to-software lexicon table moves to the wiki's `Lexicon` page
  (mirrored to both `github.com/mbachaud/Cymatix-Context/wiki/Lexicon`
  and `cymatixcontext.com/wiki/lexicon/`); the stub links there, links
  the Agentome paper (<https://mbachaud.substack.com/p/agentome>) for
  the "why biology in the first place" backstory, and tracks the
  remaining un-renamed wire/SQL surface (`gene_id`, the `genes` table,
  `/stats` keys, the legacy `<GENE .../>` inline tag — intentionally
  not renamed to avoid an on-the-wire break) on issue #417. `CLAUDE.md`
  pointers updated to match.
- **docs:** the wiki pages treat PR #419's canonical spellings as primary;
  that branch is merged into this one, so the two land in either order.
- **process: beta-branch release flow.** `beta` is the standing integration
  branch and, since 2026-09-01, the repository's **default branch** — new pull
  requests and fresh clones land on it. `master` holds released code and tags
  only; releases are `release/vX.Y.Z` cuts from `beta` merged to `master` by
  PR, hotfixes are `hotfix/*` from `master` back-merged into `beta`. CI runs on
  pushes to `beta` and `release/**` and on PRs targeting `beta` (master
  unchanged); `cla.yml` was already unfiltered. A sixth CI job,
  `release-source`, fails a pull request to `master` whose head is not
  `release/**` or `hotfix/**`, and is scoped by a job-level `if` to PRs against
  `master` so `beta` pushes and `beta` PRs skip it. **Branch protection is
  applied** on both branches (classic, `enforce_admins` false, no force-push,
  no deletion): `beta` requires `contributor-signup` plus the five test jobs;
  `master` requires those six plus `release-source` and a pull request with 0
  approvals. Pre-releases (`vX.Y.ZbN` on `beta`, GitHub pre-release,
  `publish.yml` to PyPI, `pip install --pre cymatix-context`) are the new way
  to ship an integration snapshot. Runbook: `docs/RELEASING.md` (branch model,
  receipt gate, exact commands, and the applied protection JSON as the reapply
  record); helper: `scripts/release.py` (`check` / `pre --n N` /
  `final --version X.Y.Z` / `tag-message [--body-only]`, dry-run by default,
  never runs git itself; `tests/test_release_script.py`); PR template
  `.github/PULL_REQUEST_TEMPLATE.md`; `CONTRIBUTING.md` "Branches and
  releases".
- **ci: ruff error-gate + `[nli]` extra in the full-suite job.** New fast
  `lint` job runs `ruff check --select E9,F63,F7,F82 .` (syntax errors,
  invalid comparisons, logic errors, undefined names — deliberately not a
  style linter; the selection is pinned in `[tool.ruff.lint]` so local
  `ruff check .` and CI agree). `test-full-suite` now installs
  `.[dev,ast,mcp,nli]` so the fully-mocked transformers-gated tests (incl.
  the #341 rerank device-routing test) stop silently skipping — torch is
  already the CPU wheel, so no CUDA wheel is pulled in. The gate's only
  hits on `beta` were 4 annotation-only forward references
  (`knowledge_store.py` `BGEM3Codec`/`np`, `tagger.py` `IntentClass`,
  `tests/conftest.py` `TestClient`), fixed with `TYPE_CHECKING` imports —
  no runtime import changes. Ported from the 2026-08-08 audit branch
  (`claude/codebase-audit-weaknesses-96a7da`, c193c20 + the f2b8a06
  `knowledge_store.py` rider).
- **bench: `benchmarks/bench_cymatix_rag_composition.py` imports repaired.**
  The script still imported `cymatix_context.lexical_rescue` /
  `chunk_fetch` / `relevance_window`, which moved under `retrieval/` and
  `encoding/` in the #90 restructure — it has been import-broken since.
  Repointed at the current module locations. `bench_needle.py` and
  `bench_claude_matrix.py`: `helix-context/helix.toml` restored as the gold
  label for the 11 toml needles — the frozen bench beds predate the 0.8.5
  rename, so the codemodded `helix-context/cymatix.toml` label matched no
  bed (`docs/benchmarks/MULTI_VALID_GOLD.md`); `cymatix.toml` stays as an
  ANY-match sibling for post-rename beds. Ported from audit commit 5c12c16
  minus its `ablate_cymatics.py` "peak_width is inert" annotation (false
  since #357 wired the knob; beta already carries the #354/#357 label fix).
- **chore: dead code removed.** `scripts/codemod_cymatix_rename.py`
  (self-neutralized since the 0.8.5 clean break — `OLD_PKG == NEW_PKG`;
  working version recoverable at 2e3f90e), `scripts/_write_tcm.py` (4-line
  dead scaffold), and `filename_anchor.remove_gene` (zero callers).
  Document deletes already sweep `filename_index` via
  `KnowledgeStore.delete_gene`'s `optional_tables` loop; the new
  `tests/test_filename_index_delete.py` pins that so it cannot regress
  silently. Ported from audit commit 363f700. Initially deferred from that branch:
  **f2b8a06 (concurrency)**. Its SPLADE load lock, bounded freshness
  cache and refresh clear, and locked score-map publication were later
  hand-applied in #449 (closes #439), preserving #350's request-scoped
  scores rather than cherry-picking the older implementation. 44d0327 (docs) is
  genuinely superseded — stale claims retired by #354/#388, #357, #396 and
  865d34d — as is the README "Security" section, where the wiki
  `Configuration` and `HTTP-API` pages already carry a fuller, current
  equivalent.

- **bench: historical beta witness sweep + four new code corpora (2026-09-04).**
  `benchmarks/dogfood/sweeps/run_sweep_beta.py` re-ran every frozen v0.9.1
  receipt on the beta head `21606a0`: bit-exact on LoCoMo, FinanceBench,
  EnronQA v2 and EnronQA padded (with the 947k check: five corpora, 3,998
  paired needles, zero field diffs). MULoc's residual movement is the
  `PYTHONHASHSEED` hazard in `filename_anchor.py:164` (`list({...})[:64]`):
  139/141 movers are >64-term queries and seed 1 vs 0 alone moves 165, so the
  runner now pins and records the seed. RepoBench-R python reproduces the
  June arm; Java is measured for the first time. Four new code beds land with
  builders (`scripts/build_{coderag,cosqa,swebench}_corpus.py`), a generic
  gold resolver (`scripts/resolve_bench_needles.py`), fixture profiles, a
  document-level BM25 foil (`benchmarks/dogfood/code/bm25_doc_foil.py`) and
  their own BASELINES rows: CodeRAG-Bench solutions + docs, CoIR CosQA,
  SWE-bench Verified. Two defects surfaced and are tracked separately, no
  default moves: queries with >500 Stage-1 terms raise through
  `build_context` (Tier-2 UNION ALL vs `SQLITE_LIMIT_COMPOUND_SELECT`), and
  the Tier-1/2 tag lanes cost 12–25 NDCG@10 points on small-file code corpora
  under RRF (diagnostic arms). Write-up
  `docs/benchmarks/2026-09-04-beta-witness-sweep.md`.

## 0.9.1 (2026-08-30)

The retrieval-quality release: wave-1 ranking graduation (rrf_k 60→20 +
all-five-classes eps_band) and the W2.4 delivered-seat floor
(min_delivered_docs 0→12) ship as defaults, each receipt-gated on paired
delivered-basis evidence across ERB and the new EnronQA second-corpus
bench lane (gate receipt:
benchmarks/dogfood/receipts/sweep_v091_gate_2026-08-30.json, ALL PASS).
Ingest at scale: entity auto-link hub cutoff (default-off knob, ~340×
per-link-call, retrieval-null A/B) and tagger v2 entity hygiene
(TAGGER_VERSION=2, bed-comparability versioned). Cross-host client
unification (#406). Release gate: PRs #406–#409, #412, #413, #422.

- **tagger v2 — entity hygiene (#410), bed-comparability break.** The CPU
  tagger no longer emits email/MIME plumbing as entities: entities containing
  newlines/tabs are rejected, and standard header field names
  (`content-type`, `mime-version`, …), RFC 822 `x-*` extension headers, and
  transport artifacts (`javamail`, `quoted-printable`, …) are denylisted.
  Root cause of the EnronQA `entity_graph` hubs that made per-insert entity
  auto-linking O(N²) at build time (receipt
  `benchmarks/dogfood/receipts/ingest_decay_enronqa_2026-08-30.json`).
  Because tags are part of the bed-content digest, this ships as
  `TAGGER_VERSION = 2` (`cymatix_context/tagger.py`), recorded per bed in the
  fixture-matrix manifest; beds built at different tagger versions are not
  cross-comparable (rule added to `docs/benchmarks/BASELINES.md`). Fresh
  before/after receipt:
  `benchmarks/dogfood/receipts/tagger_v2_entity_hygiene_2026-08-30.json`.


- **perf(storage): `[ingestion] entity_autolink_hub_cutoff` — posting-count
  hub cutoff for entity auto-linking (default `0` = off = legacy,
  byte-identical; flip proposal tracked in #411).** The 2026-08-30 enronqa_padded profiling receipt
  (`benchmarks/dogfood/receipts/ingest_decay_enronqa_2026-08-30.json`)
  measured `auto_link_by_entity` at 89.5% of writer wall time — the
  per-insert GROUP BY sweeps every posting row of every probe entity, and
  MIME-header hubs (`content-type` 171k+ rows) make that O(N²) per build
  (148.9 ms/insert vs 7.4 ms without the two hubs). With the cutoff > 0,
  entities whose `entity_graph` posting count exceeds it are dropped from
  the probe set before the GROUP BY (`PKI_NOISE_CUTOFF` precedent —
  cardinality strictly greater is skipped); the count probe is
  LIMIT-bounded, so per-insert cost is O(n_entities × cutoff). This
  changes which relation=5 COVER edges form (default-inert at query time —
  W2.1 cover-walk kill receipt), so the flip proposal ships behind the
  default-off knob with an A/B edge-delta + perf receipt
  (`benchmarks/dogfood/receipts/entity_hub_cutoff_ab_enronqa_2026-08-30.json`,
  `scripts/receipt_entity_hub_cutoff.py`).


- **`[budget] min_delivered_docs` GRADUATED 0 → 12 (`[w24-floor-flip]`).**
  The W2.4 delivered-seat floor is now a shipped default: the classifier's
  per-rule assembly cap is lifted to at least 12 seats and the Stage-5
  budget trimmer truncates the largest parts instead of evicting whole
  documents (token budget still wins last — eviction resumes below the
  floor on overflow). Receipt-gated on three corpora with zero paired
  delivered losses: ERB 829k .630→.668 (+18/−0,
  `benchmarks/dogfood/erb/receipts/ladder_v09x_w24_min_delivered_2026-08-28.json`),
  EnronQA v2 .820→.856 (+18/−0) and EnronQA padded 597k .776→.792
  (+8/−0) (BASELINES row `2026-08-30-v091-gate-sweep`); r@12/fr@12
  identical in every cell. `min_delivered_docs = 0` restores legacy;
  revert = `git revert` of the `[w24-floor-flip]` commit.
## 0.9.0 (2026-08-20)

The post-flip release: the shipped default retrieval path is now fully
algorithmic — `dense_embedding_enabled`, `splade_enabled`, `pki_enabled`,
`dense_embed_on_ingest`, and `sema_embed_on_ingest` all default `false`,
each flip receipt-gated (entries below). Release-gate tracker: #377.

**Release-notes disclosures:**

- **know surface:** KnowBlock never fires at shipped defaults (max confidence
  ≈0.28 vs emit_floor 0.45; the `lexical_dense_agree` calibration feature is
  structurally dead on the neural-free path) — fail-safe direction (0%
  false-KNOW); recalibration tracked as #287 in the 0.9.x backlog (receipts:
  `benchmarks/dogfood/erb/receipts/postflip_know_abstain_sanity_*.json`).
- **p50 latency:** the dense-off default carries the measured p50 regression
  disclosed under #374 (see the `dense_embedding_enabled` entry below —
  ×2.5–2.6 at 100k shrinking to ×1.09–1.38 at 829k); the mitigation (lex-branch
  candidate cap) has not landed and stays open on the retrieval-layer ledger.

**Known deferred (0.9.x):**

- Deferred work is sequenced in #377's 0.9.x deferral-ledger comment
  (2026-08-19) — #366, #349, #344, #340, #336, #287, #275, #260, #205, #373,
  #356, #355, plus the #351 knob decisions.
- entity_graph layer ships ON but has never been ablated on the delivered
  basis (ledger REMOVE-CANDIDATE); the arm is tracked in #377's 0.9.x backlog.

**Ops:**

- **ops(beds): 2026-08-20 bench-bed maintenance** — 36.6 GB reclaimed across
  the two 829k benchmark beds (`path_key_index` drop + FTS5 external-content
  migration + vacuum); receipt-comparability flag recorded on #370; new bed
  bytes and reproduction notes in `docs/benchmarks/BASELINES.md`
  (bed-state note, 2026-08-20).
- **security: `[budget] neutralize_control_tags` default flipped `false` →
  `true` (#351 decision 2).** Scope: assembly-time escaping of `<cymatix:`
  control tags in retrieved content — a document whose content contains the
  literal `<cymatix:` can no longer forge the genuine
  `<cymatix:no_match/>` / `<cymatix:slate>` control tags that downstream
  agents adopting `CYMATIX_NO_MATCH_FRAGMENT` trust (the escape rewrites it
  to `&lt;cymatix:`; the genuine no-match tag, emitted on the separate
  parts-empty branch, is never escaped). The escape runs strictly AFTER
  retrieval/fusion/tie-break/rank publication, so retrieval metrics are
  unchangeable by construction; the flip gate was the delivered basis and
  assembled bytes. Receipt
  (`benchmarks/dogfood/erb/receipts/neutralize_ab_100k.json`, 141-needle
  100k-carve replay, both arms explicit): r@12 0.6879 = 0.6879, fr@12
  0.6950 = 0.6950, delivered_gold_rate 0.6099 = 0.6099, per-needle
  ranks/delivered ids identical, **141/141 windows byte-identical**, and
  the 5 genuine abstain-tag windows untouched in both arms. The bed carries
  zero control-tag docs (receipt `bed_control_tag_scan`), so the positive
  case — the escape fires where a tag exists and only there — is carried by
  the synthetic assembly-function A/B unit tests in
  `tests/test_control_tag_neutralization.py`. Opt out with
  `neutralize_control_tags = false` (documents legitimately containing the
  literal `<cymatix:` string then ship verbatim — byte-identical to
  pre-knob behavior). Scope limit unchanged: closes tag forgery only;
  general indirect prompt injection via document text is inherent to
  context injection.
- **security: startup warning on non-loopback bind with empty
  `admin_token` (#351 decision 1).** `create_app` now logs a prominent
  `NETWORK-EXPOSED ADMIN SURFACE` warning when `[server] host` is not
  loopback (`127.0.0.1` / `localhost` / `::1`) while `[server] admin_token`
  is empty — that configuration leaves `/admin/*` (including
  `/admin/shutdown` and `/admin/swap-db`), `/ingest` and `/consolidate`
  reachable by anyone on the network with no authentication. Warning only:
  the bind is honored unchanged, loopback binds and token-set configs stay
  silent.

- **ingestion: `[ingestion] sema_embed_on_ingest` default flipped `true` →
  `false` (#371).** Ingest-time behavior change only — this completes #371's
  sema half (the dense half is the entry below). Consumer audit first
  (PR #399): at shipped defaults the ONLY live retrieval-path consumer of
  `gene.embedding` is the Tier-4 `sema_boost` re-rank — cymatics reads tags
  (`[cymatics] use_embeddings` off), cold tier is opt-in, TCM's tag-hash
  fallback is clean, and the freshness gate / packet know/PLR read no
  embeddings. Deciding cell (PR #400,
  `benchmarks/dogfood/erb/receipts/sema_readgate_829k_n469.json` — `no_sema`
  read-gate arm on the 829k bed, n=469, delivered basis, paired per-needle):
  a wash — delivered gold 264/469 → 265/469 (+1 needle), r@12/fr@12/median/
  mean rank byte-identical, 0 recall flips, 0 final-rank moves, abstain set
  byte-identical (16/469, all pre-existing). The dogfood-scale A/B (PR #399,
  n=18) had measured −2 delivered needles (one `[abstain]` floor coupling,
  one budget-boundary cut); the coupling does not reproduce at 829k. Riders:
  cold start −~9.7 s (the SEMA/MiniLM load was 97.7% of first-request
  latency, `cold_start_postflip.json`), ingest wall 835.9 s → 761.5 s on the
  1,181-file dogfood corpus, −0.48% bed bytes. Re-opt-in story: set
  `sema_embed_on_ingest = true` — new ingests embed; docs ingested while the
  knob was off have NULL `gene.embedding` until `scripts/backfill_sema.py`
  (or re-ingest/consolidate), and TCM's tag-hash fallback covers vectorless
  docs by design (#227). Explicit `sema_embed_on_ingest = true` configs keep
  their behavior. Follow-up (not a flip blocker): `[abstain]`
  floor-recalibration is tracked on #371's closing comment / the #377
  ledger — 13/16 delivered-adjacent floor abstains pre-exist at shipped
  defaults and are not moved by this knob.
- **ingestion: `[ingestion] dense_embed_on_ingest` default flipped `true` →
  `false` (#371).** Ingest-time behavior change only — retrieval is untouched:
  at shipped defaults (`[retrieval] dense_embedding_enabled = false` since
  2026-08-15) nothing reads `embedding_dense_v2`, and the sharded read path
  hard-wires dense off, so the inline BGE-M3 encode (~2 GB model load, one
  *unbatched* extra encode per multi-chunk file for the layered-fingerprint
  parent) was a dead write. PR #379's harness smoke
  (`benchmarks/dogfood/run_ingest_throughput.py`, 12 files, CPU encode):
  defaults 126.8 s wall / 4084 ms steady per-file / 3.47 GB peak RSS vs
  `no_dense_ingest` 20.9 s / 494 ms / 0.82 GB — a 6.1× wall speedup and
  −2.6 GB RSS from this knob alone. Re-opt-in story: set
  `dense_embed_on_ingest = true` to resume writing vectors at ingest; docs
  ingested while the knob was off have NULL vectors, so re-enabling dense
  RETRIEVAL on such a bed additionally requires `scripts/backfill_bgem3_v2.py`.
  Existing beds with backfilled vectors are unaffected, and explicit
  `dense_embed_on_ingest = true` configs keep their behavior. The sema half of
  #371 (`sema_embed_on_ingest`) was deliberately NOT flipped here — it
  needed its own receipt, which landed via PRs #399/#400 (see the entry
  above).
- **config: #219 slice 5 — dark-feature labels, dead-knob removal, and the
  `[plr] expected_sha256` wiring gap.** The default-honesty pass for knobs
  the loader accepted but the runtime ignored or half-honored:
  - **Removed five dead knobs** (parsed with ZERO runtime readers — verified
    repo-wide, the only Python references were `config.py`'s own parse
    lines): `[ingestion] colbert_enabled` (Phase-4 scaffold, never
    implemented), `[retrieval] seeded_edge_weight` (the seed-insertion
    weight is hardcoded `0.7 + 0.3*cos` in
    `scripts/backfill_seeded_edges.py`), and `[cymatics] n_bins` /
    `use_embeddings` / `splice_threshold_scale` (the spectrum resolution is
    the module constant `scoring/cymatics.N_BINS`; the splice threshold
    derives from `[budget] splice_aggressiveness`; no embedding path ever
    read `use_embeddings`). The loader warns-and-ignores unknown keys
    (`_warn_unknown`), so existing configs still carrying them get a startup
    WARNING, not a failure — remove the lines to silence it.
  - **Wired `[plr] expected_sha256`** (previously parsed but never passed):
    the server's `get_fuser` call now threads the configured pin through to
    `StackedPLRFuser.load`, so an operator-pinned artifact hash actually
    verifies and a mismatch refuses to load (PLR soft-fails to
    "unavailable", packets ship without `plr_confidence`). Byte-identical at
    the shipped default `""` — empty falls back to the sidecar-`.sha256`
    path exactly as before.
  - **Labeled the three dark-but-wired features EXPERIMENTAL** with evidence
    and graduation criteria instead of bare "Dark ship" comments:
    `[retrieval] sr_enabled` (measured zero retrieval effect),
    `ray_trace_theta` (requires a TCM velocity input the default pipeline
    does not populate; never measured), `seeded_edges_enabled` (starts
    evidence writes on every retrieval; never measured). All three stay
    default-off; each graduates only with a fresh isolation receipt.
  - `docs/config-reference.md` regenerated; its "Default cymatix.toml"
    appendix no longer shows `sr_enabled = true` (stale since the
    2026-06-12 honesty pass).

- **retrieval: `[retrieval] pki_enabled` default flipped `true` → `false`
  (#370).** The 829k exact-shipped-default confirm at full statistical power
  (n=469, delivered basis,
  `benchmarks/dogfood/erb/receipts/postflip_default_confirm_829k.json`)
  measured PKI on as **−1 delivered needle** vs `no_pki` (263/469 = 0.5608 vs
  264/469 = 0.5629; r@12 0.6546 vs 0.6588, fr@12 0.6588 vs 0.6631) —
  null-to-hair-negative. Honest caveat: the earlier n=30 cells were
  delivered-identical at 250k/500k/829k-probe but the 100k cell was **+1
  delivered needle for PKI** (the one positive cell, replicated in both run
  orders); the full-power n=469 cell is −1. Opt back in per store with
  `pki_enabled = true` — one config line. Note the flip does NOT reclaim the
  8.56 GB `path_key_index` on existing beds; the scorer-neutral compaction is
  #370's other checkbox and stays open. Receipts:
  `docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md`.
- **feat(mcp): migrate the MCP server to mcp 2.x and lift the #325 pin (#326).**
  `cymatix_context/mcp/mcp_server.py` now uses `mcp.server.mcpserver.MCPServer`
  (2.x home of the removed `mcp.server.fastmcp.FastMCP`); requirement is
  `mcp>=2,<3` in both the `mcp` and `all` extras. Tool surface is unchanged —
  lean 5-tool core, `CYMATIX_MCP_FULL=1` opt-in, schemas byte-identical vs 1.x.
  Spec: `docs/design/2026-08-16-mcp-2x-migration.md`.

- **ingestion: `[ingestion] splade_enabled` default flipped `true` → `false`.**
  The n=469 isolation receipts on the 829k blob measured query-side SPLADE
  over the full 147M-row expansion index as null-to-negative vs the lexical
  floor (pool −0.004, delivered −0.006, ~15% slower; both repeats identical),
  and the ingest-side bed A/B showed the expansion index contributes nothing
  passively — the all-off floor is byte-identical with and without it. With
  dense also flipped (below), **the default retrieval path is now fully
  neural-free**. Opt back in per store with `splade_enabled = true`; existing
  beds keep their expansion tables (unused until opted in). Receipts:
  `docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md`.
- **retrieval: `[retrieval] dense_embedding_enabled` default flipped `true` →
  `false`.** Four-scale isolation receipts (100k/250k/500k carves + the 829k
  blob at the full 469-needle set, every order-reversed pair replicated
  exactly) measured BGE-M3 dense recall *displacing gold documents from the
  delivered top-k* at every scale — final recall −0.20..−0.33 vs the lexical
  floor (−0.207 at n=469, ~97/469 needles) — while adding at most +0.02
  candidate-pool recall. **Disclosed cost (#374):** the same receipts measure
  a p50 latency regression from the flip — the dense-off floor is **×2.5–2.6
  slower than dense_on at 100k** (p50 10.4s/9.7s vs 3.9s/3.8s,
  `benchmarks/dogfood/erb/receipts/enc_iso_100k_run{1_fwd,2_rev}.json`),
  ×2.3–2.4 at 250k, ×1.27–1.37 at 500k, and ×1.09–1.10 at 829k on the n=30
  pairs (×1.15–1.38 on the full-power n=469
  `enc_iso_829k_dense_confirm_run{1,2}.json` pair). Mechanism (retrieval-layer
  ledger claim 1, `docs/benchmarks/2026-08-06-retrieval-layer-ledger.md`):
  dense was load-bearing as a *latency device* — its ANN gate capped the
  candidate list feeding splice, and dense-off degrades the median query to an
  uncapped lex pool. The ledger's precondition — "cap the non-ANN branch's
  candidate list before dense-skip is viable" — has **not** landed (the
  2026-08-12 refinement plan kept dense load-bearing until it did); the
  lex-branch cap stays open in the ledger's claim-1 line, alongside the
  related #336 splice char-target dynamics. Dense is now opt-in per store; beds with backfilled
  vectors are unaffected until you set the flag. Existing configs that
  explicitly set `dense_embedding_enabled = true` keep their behavior.
  Receipts + method: `docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md`.

- **perf(storage): #338 FTS5 external-content rebuild.** `genes_fts` no longer
  stores its own full copy of every document (the `genes_fts_content` shadow —
  8.67 GB / 18.5% of the 829K blob bed): new stores are created as
  external-content FTS5 backed by the `genes_fts_source` view, which reproduces
  the exact composite text the contentful table indexed, so tokenizer, BM25
  stats, and reader queries are unchanged (receipted byte-identical on the ERB
  10k bed: `benchmarks/dogfood/erb/receipts/fts5_external_content_migration_10k.json`).
  Legacy contentful stores keep working untouched;
  `scripts/migrate_fts5_external_content.py` converts them offline (idempotent,
  `--dry-run`, `--vacuum`). Write paths follow the external-content
  delete-with-prior-values discipline; `rebuild_fts` uses the FTS5 `'rebuild'`
  command on migrated stores. **Stub caveat** (cc-exchange 0017-joe §6): the
  contentful shadow accidentally retained pre-compression original text for
  stubbed genes; the migration refuses on stub-bearing stores unless
  `--allow-stub-loss` is passed — signal-neutrality is conditional on a
  stub-free store.

- **feat: query-time cross-encoder rerank, default-off (#341).** New
  `[retrieval] rerank_enabled` (default `false`), `rerank_depth` (`50`),
  `rerank_model` (`"cross-encoder/ms-marco-MiniLM-L-6-v2"`) and
  `rerank_enabled_by_class` (`{}`, the #255 per-class map). The cross-encoder
  runs **pre-cap** inside the knowledge store (`query_docs_ann` pre-gate;
  `query_docs` post-fusion on the dense-off profile) and is
  count-preserving — the store returns the same number of documents either
  way, only membership and order change. `[hardware] rerank_device` is now
  actually consumed (`resolve_layer_device("rerank")` at model load). The
  encoder daemon gained `POST /encode/rerank` with
  `EncoderClient.encode_rerank` and a `rerank_backend` remote branch at
  circuit/ready-gate/fallback parity with the SPLADE seam; `/ready` now
  waits on the rerank family too. Default-off is deliberate: it pays only on
  populations with near-cutoff rerank headroom, and costs ~270–560ms/query on
  a GPU daemon at 829k documents (~285–315ms at 100k). Receipts and the
  population caveat:
  `docs/benchmarks/2026-08-07-rerank-wiring-receipts.md`.

- **Breaking: removed `[ingestion] rerank_enabled`.** The knob was dead or
  wrong on every backend: under `deberta` the serving path looked for a
  `rerank` attribute while `DeBERTaRibosome` only defines `re_rank`, so the
  cross-encoder never ran; under `ollama`/`litellm` it misrouted to the LLM
  `Compressor.rerank`. The post-cap branch in `scoring/blend.py` is gone with
  it. **Configs that set it now get no rerank** unless they also set
  `[retrieval] rerank_enabled = true`. `[ingestion] rerank_model` is
  unchanged (still the legacy DeBERTa constructor input).

## 0.8.6 — 2026-08-05

GPU encoder daemon, executor sizing, ERB scale fixes. (This header was added
retroactively on 2026-08-14 — the tag and GitHub Release shipped 2026-08-05/06
without a changelog section.)

- **feat: `[encoder_daemon]` — shared GPU encoder daemon (fork1 slice 1).**
  New `cymatix_context.encoder_daemon` FastAPI process (default port 11439)
  with an `EncoderRegistry` + per-family micro-batcher; dense/SPLADE/SEMA
  seams route through it when `[encoder_daemon] url` (or
  `CYMATIX_ENCODER_URL`) is set, byte-identical when off. Client side ships
  `RemoteBGEM3Codec`/`RemoteSemaCodec` drop-ins with URL resolution, a circuit
  breaker, readiness gating, and text-count-scaled batch timeouts.
  `CYMATIX_ENCODER_BATCH_WINDOW_MS` default lowered 8 ms → 2 ms
  (receipt-driven).
- **perf(hardware): per-layer encoder device knobs + CUDA A/B** — BGE-M3
  22.7× batched on a 3080 Ti; deconfounded GPU-vs-CPU ladder receipts
  (−41% at dogfood scale, wash at ERB scale). GPU-daemon worker sweep found
  the x4 executor sweet spot.
- **feat(retrieval): #327 `authority_path_selectivity` knob** (default-off —
  it regresses alone; the seam landed, not the fix).
- **fix(server): #329 three-state upstream health** — an inactive ribosome no
  longer degrades `/health`.
- **bench(erb): per-layer ablation ladder + storage audit** — 7 arms survive
  gate verification (3 dropped ungateable, 3 identity); blob-scale storage
  audit receipts.

## 0.8.5 — 2026-07-25

Completes the helix → cymatix rename as a **clean break** (0.8.0 was the soft
rename; 0.8.5 removes all of its back-compat). **Breaking:** if you still use
the old names, migrate or pin `cymatix-context<0.8.5` (0.8.0 keeps the aliases).

- **rename: removed all helix back-compat.** Deleted the `helix_context` alias
  package (`import helix_context` now raises `ModuleNotFoundError`), the `helix*`
  console scripts, the `helix_*` MCP tool aliases (and the `CYMATIX_MCP_COMPAT`
  machinery), the `CYMATIX_*→HELIX_*` env mirror (internal reads are `CYMATIX_*`
  only), and the `helix.toml` config fallback (`cymatix.toml` / `$CYMATIX_CONFIG`
  only). The MCP surface is the 5 canonical `cymatix_*` core tools, no aliases.

- **rename: internal identifiers + observability.** `Helix*` classes → `Cymatix*`
  (`CymatixConfig`, `CymatixContextManager`, `CymatixError`, `CymatixSession`);
  loggers `helix.*` → `cymatix.*`; OTel metrics `helix_*` → `cymatix_*`, spans
  `helix.pipeline.*` → `cymatix.pipeline.*`, and the 7 Grafana dashboards
  (uids/titles/queries) renamed to match; agent protocol tags `<helix:…>` →
  `<cymatix:…>`; portable bundle format is now `.cymatix` /
  `cymatix_format_version` (import still accepts the legacy `helix_format_version`
  key).

- **compat: data stays readable.** Existing `genome.db` opens unchanged; new
  launcher/observability state lands under `~/.cymatix` / `cymatix-context` with
  a read-fallback to the old `~/.helix` / `helix-context` locations.

- **feat: `cymatix_context.__version__`.** Single-source version export (pinned
  to `pyproject.toml` by test); `/health` carries a `version` field.

- **ci: full offline suite job.** `pytest tests/ -m "not live"` (~3.4k tests)
  runs on every push/PR (the eager app lives only in `_asgi.py`).

- **docs: drop dangling `*_DAEMON_DESIGN.md` pointers.** References now point at
  `cymatix-server` for the long-lived HTTP surface.

## 0.8.0 — 2026-07-22

- **rename: helix-context → cymatix-context.** Canonical package is now
  `cymatix_context`; the old `helix_context` package is a live alias —
  every submodule import resolves to the identical `cymatix_context`
  module object (no copies, isinstance-safe) and emits a
  `DeprecationWarning`. CLI entry points are now `cymatix`/`cymatix-server`/
  `cymatix-launcher`/`cymatix-status`/`cymatix-vault`, with the old
  `helix*` names kept as console-script aliases. Env vars: `CYMATIX_*` is
  canonical and mirrored to `HELIX_*` unless an explicit `HELIX_*` value
  is already set (old deployments untouched). Config: `cymatix.toml` is
  canonical, `helix.toml` still loads as a fallback. MCP server identifies
  as `cymatix` (was `helix`) — a client-visible tool-namespace change.
  OTel `service.name` is now `cymatix-context`; metric names, logger
  names, and dashboard UIDs are deliberately unchanged. The wheel ships
  both packages. Knowledge-store format is unchanged — no re-ingest
  needed.

- **rename: Windows launcher surface follows the 0.8.0 cymatix rename.**
  `setup-helix.bat` → `setup-cymatix.bat`, `start-helix-tray.bat` →
  `start-cymatix-tray.bat`, `start-helix-mcpo.bat` →
  `start-cymatix-mcpo.bat`, `deploy/windows/setup-helix.ps1` →
  `setup-cymatix.ps1`; thin forwarders remain at the old .bat names for
  the deprecation window. The launchers now invoke
  `python -m cymatix_context.*` directly and set the canonical
  `CYMATIX_*` env vars (adopting any `HELIX_*` already present in the
  shell, so old-prefix deployments are untouched) — this makes the
  SETUP.md claims about which vars the tray bat sets actually true.
  Setup now creates/refreshes `Cymatix` shortcuts and retires stale
  repo-local `Helix` ones; the NSSM service recipe
  (`deploy/windows/README.md`) moves to `cymatix-launcher` /
  `CymatixLauncher`. Also adds the `*.local.bat` gitignore rule the
  launcher comments always promised.

- **rename: CLI `--help` surfaces follow the invoked alias.** Subcommand
  parsers hardcoded `prog="helix <sub>"`, so `cymatix query --help` printed
  `usage: helix query`. All nine subcommands, `cymatix-status`,
  `cymatix-vault`, and `cymatix-launcher` now derive prog from argv[0]
  (`cli.dispatcher.invoked_prog`) — the `cymatix` entry points brand
  themselves cymatix while the deprecated `helix*` aliases keep showing
  the name they were invoked as. Help descriptions drop the helix brand.

- **fix(sharding): mirror the WS2 symbol-graph + delete surface on
  `ShardedGenomeAdapter`.** `KnowledgeStore` grew `store_symbol_defs` /
  `resolve_symbol` / `_sweep_symbol_orphans` (WS2) and `delete_gene`
  without adapter counterparts, so any of those calls on a sharded store
  (`HELIX_USE_SHARDS=1`) raised `AttributeError` — caught by
  `test_adapter_covers_full_knowledgestore_surface`, which CI's
  file-scoped test selection never ran. `resolve_symbol` fans out across
  shards (soft-fail, deduped) like `term_doc_frequencies`; the three
  writes are V1 read-only-adapter no-ops, with `delete_gene` returning
  False so admin callers don't believe a hard-delete happened.

- **config: shipped `cymatix.toml` genome default back to
  `genomes/main/genome.db`.** The 2026-07-13 dogfooding commit pointed the
  shipped default at the dogfood genome (and broke
  `test_shipped_toml_matches_code_defaults`). Per-machine genome choice
  lives in the launcher's durable last-used selection
  (`~/.helix/launcher/selected_genome.json`, #286), which wins over the
  toml on every startup after the first — fresh installs get `main`,
  existing setups keep whatever they last selected.

- **fix(bench): `sweep_splade_scale_curve.py` on-arm never ran query-side
  SPLADE (#204).** The harness constructed `Genome(path=...,
  dense_embedding_enabled=False)` without threading `splade_enabled`, and
  the `KnowledgeStore` constructor default is `False` (config default is
  `True` — the #256-family layer-default disagreement biting a bench
  script). Tier 3.5 is gated on `self._splade_enabled`, so every
  "SPLADE-on vs off" delta this script ever reported — including the
  2026-07-11 overnight P9 smoke — was an A/A comparison, not a SPLADE
  ablation. The on-arm now constructs with `splade_enabled=True` and each
  arm's metrics embed a firing receipt (`splade_fire`: encode /
  query_splade call counts + hit totals) so artifacts self-certify that
  the tier engaged. Also adds `--query-shape raw|extracted` (`extracted` =
  stage-1 `extract_query_signals`, the serving shape — serving SPLADE
  encodes the extracted keyword bag, not the raw question; `raw` absolute
  levels are not serving-representative), plus
  `benchmarks/build_striptwins.py` (copy bed → `DROP TABLE splade_terms` →
  `VACUUM`, ~1 min/scale point) and the curated paraphrase gold-query
  fixture `benchmarks/_splade_curve_queries.json` (+ provenance sidecar).
  Curve results: `docs/research/2026-07-13-splade-scale-curve.md`.

- **fix(bench): seed sharded-fixture `harmonic_links` so cross-shard co-activation is reachable (#223).**
  `scripts/build_fixture_matrix.py --mode sharded` shipped every fixture
  with zero `harmonic_links` rows — `seed_edges()` existed but was
  test-only, leaving `ShardRouter._expand_cross_shard_coactivation` (#120)
  and the `coact_reserved_slots`/`coact_link_boost` knobs (#270)
  permanently unreachable in any sharded receipt. Now seeds intra-shard
  edges per shard (`seed_edges`) and cross-shard edges once across all
  shards (new `seed_cross_shard_edges`, bucketed by shared domain/entity
  token, bidirectional writes), both `ON CONFLICT DO NOTHING` and
  default-on (`HELIX_BFM_SEED_EDGES=0` to disable). `scripts/reseed_sharded_fixture.py`
  backfills an already-built fixture without a re-ingest. Re-run of the
  #223 A/B on a seeded medium fixture confirms `_apply_coact_reserve`
  now fires (previously unreachable); see issue #223 for the receipt.

- **fix(retrieval): harmonize `fusion_mode` layer defaults (#256).**
  `KnowledgeStore`/`Genome` direct construction now defaults
  `fusion_mode="rrf"`, matching `RetrievalConfig` (the #247 default flip).
  Config-built servers are unaffected (they always passed the config value
  explicitly); directly-constructed stores — including most test fixtures
  and micro-bench scripts — previously ran the legacy additive accumulator
  silently. Pass `fusion_mode="additive"` explicitly for legacy physics
  (scheduled for removal in v(N+2)). `test_layer_defaults_agree` now guards
  the two layers' equality permanently.

## 0.7.2b1 — 2026-07-06 (beta)

Efficiency + bench-validity wave. Beta cut for cross-host bench validation
(Max's box runs the trimmed local ladder; Joe's DGX Spark runs the heavy gemma4
rungs). Merge order: this bump lands **after** #241 (merged), #242, #243.

- **feat: fp32-BLOB SEMA embeddings + lean MCP surface (#241).** `genes.embedding`
  (20-d ΣĒMA) now packs as a little-endian fp32 BLOB in the same TEXT-affinity
  column — ~5x on that column, **no schema migration**, dual-decode keeps legacy
  JSON rows readable. MCP defaults to a lean 5-tool surface
  (`helix_context`/`_packet`/`_ingest`/`_health`/`_sessions_list`); set
  `HELIX_MCP_FULL=1` for the full 24 (~4–5K schema tokens/turn saved).
- **feat(server): `HELIX_DISABLE_LEARN` read-only serving (#243).** Skips Stage-6
  persist so answering a query never mutates the store — read-only / ephemeral /
  eval serving. Keystone fix for bench self-contamination (echo genes).
- **feat(bench): SIKE Run-1 validity + per-rung checkpoint/resume/pause (#243).**
  Decontaminated beds, probe A3 fixes, `SIKE_OLLAMA_MODELS` / `SIKE_SKIP_CLAUDE`
  ladder split, `sike_ctl.ps1` control, and a runner that checkpoints after every
  rung (a stop loses at most the in-flight rung).
- **fix(config): repair mojibake `helix.toml` (#242).** A UTF-8 BOM + double-encoded
  comments made the TOML parser fall back to code defaults; repaired to clean
  UTF-8 (config values unchanged).
- **docs:** efficiency/cost-reduction design memo (binary storage · algorithm-vs-model
  · MCP token cost), honesty baseline (encoder defaults are ON), root-tidy.

## 0.7.1 — 2026-06-09

- **fix(launcher): usable stdio under pythonw (#199).** The 0.7.0
  headless tray (`start-helix-tray.bat` via `pythonw`) failed to bind
  the dashboard port: detached pythonw has `sys.stdout`/`sys.stderr` =
  None and uvicorn's default loggers write to them, killing the
  launcher's server thread before bind (tray icon alive, dashboard
  dead, no traceback). `_ensure_streams()` now routes the missing
  streams into `--log-file` (or `os.devnull`) right after arg parsing.
  Caught during a live v0.7.0 install.

## 0.7.0 — 2026-06-09

Dashboard + UX release: the tray-hosted web dashboard graduates from a
read-only status page to the primary control surface, and the launcher
grows a dev/configuration dual-port mode. Driven by a live full-stack QA
session (clean-worktree boot, OTel routing verified end-to-end into
Prometheus / Tempo / Loki / Grafana).

- **feat(launcher): dev-mode dual main+bench ports (#197).**
  `[server] bench_enabled / bench_port (11439) / bench_genome_path` — the
  launcher supervises a second helix pinned to the bench genome via a
  per-instance env overlay, with its own state file, log, web controls
  (`/api/control/bench/start|stop`) and a dashboard card. Primary chat
  stays on the main genome/port; a subagent's bench-harness targets the
  bench port. Default OFF (`--bench` / `HELIX_BENCH_ENABLED=1`
  override) — final deployments get exactly one server. Verified live:
  ingest against :11439 lands only in the bench store.

- **feat(launcher): startup + first-boot UX (#197).** Alive-but-not-
  ready now renders a loading spinner ("encoders warming up") instead of
  "stopped"; when no genome exists at the active path the launcher skips
  autostart and the dashboard pops a select-or-create database dialog
  that dismisses itself once helix is up. `start-helix-tray.bat` goes
  headless via `pythonw` + new `--log-file` flag (python /B fallback).

- **feat(launcher): dashboard wiring sweep (#195).** Genome management
  from the web UI (`GET /api/genomes`, `POST /api/genome/select|create`,
  Select buttons + Create-and-switch form — heavy work on worker
  threads, 202 responses); Observability panel with per-service status
  dots + direct links to all six Grafana dashboards and Prometheus;
  `/api/state` carries the same snapshots for automation.

- **fix(store): fresh-checkout boot crash (#195).** `KnowledgeStore`
  mkdirs the genome's parent chain — a clean clone/worktree previously
  died with `sqlite3.OperationalError: unable to open database file`
  behind a silent 90s supervisor timeout.

- **feat(obs): grafana sidecar hardening (#195).** Pinned to 127.0.0.1
  with anonymous Admin for the local single-operator surface (GF_*
  overrides win) — telemetry links land on dashboards, not a login
  wall. Prometheus pinned to 127.0.0.1:9090; update/analytics
  phone-home disabled. The duplicate `helix-overview` dashboard uid is
  now a real **Helix — Overview** entry point.

## 0.6.5 — 2026-06-09

Eleven PRs landed same-day on top of 0.6.4 — the open-PR backlog merge
train (#182–#190), the full-suite QA de-flake that validated it, and the
two storage fixes that came out of the #165 fingerprint-index audit.

- **perf(storage): path_key_index Option-B compaction (#165, #193).** The
  fingerprint-routing index was 34.1% of the v2 Onyx corpus; probes
  showed the live Tier-0 lookup never uses `idx_pki_lookup` (covering
  PK scan), 38% of rows sit in pairs above `PKI_NOISE_CUTOFF` (hard-
  skipped by the scorer — zero score contribution), and the rowid
  table + 3-col-PK autoindex stored every row twice. New DBs now create
  `path_key_index` WITHOUT ROWID and skip the dead index; existing DBs
  convert via `storage.indexes.compact_path_key_index` /
  `POST /admin/compact-pki` (transactional, dry-run supported; follow
  with `/admin/vacuum`). ~21% corpus reduction on the audit fixture,
  score-invariant (40/40-query ablation). Tier-0 scoring constants
  (`PKI_BASE/FLOOR/NOISE_CUTOFF`) moved to `storage.indexes` as the
  canonical home so the scorer and compactor cannot drift.

- **fix(sharding): MAX_PATH overflow guard (#192).** The mirrored
  corpus-shard layout could exceed Windows' 260-char MAX_PATH when deep
  source roots mirror under deep `genomes_root`s. `corpus_shard_db` now
  caps at `HELIX_SHARD_PATH_MAX` (default 240) and falls back to a
  deterministic `_overflow/<label>-<sha1[:10]>.genome.db`; resume/salvage
  and routing unaffected.

- **fix(tests): full-suite de-flake (#191).** Two suite-hangers fixed:
  the sharded-parity test no longer loads SPLADE+BGE-M3 in parent + both
  spawn workers (three CUDA contexts = the #176 WDDM livelock on <=12 GB
  rigs) — lean-ingest env kill-switches `HELIX_BFM_SPLADE` /
  `HELIX_BFM_DENSE_BACKFILL` force the lean path; the metrics atomicity
  test no longer does 200K locked disk persists. Four
  `test_observability_docs` contracts re-pinned to the README-v3 layout;
  WSL-relay `bash.EXE` probed before use (skip when non-functional).

- **feat(ingest): size-aware SPLADE auto-toggle (#164, #189).**
  `splade_auto_enable_below_genes` / `splade_auto_disable_above_genes`
  knobs in `[ingestion]` (default 0 = off, byte-identical) +
  `benchmarks/sweep_splade_scale_curve.py` scaffold.

- **feat(bench): dense_additive_weight sweep harness (#138, #188).**
  `benchmarks/sweep_dense_additive_weight.py` across {0.0–6.0} with
  `gold_evicted_vs_baseline`; w=0.0 pinned as a true dense-off floor.
  Default stays 4.0 pending EnterpriseRAG-class data.

- **feat(bench): auto-subshard large source roots (#147, #186).**
  `_decompose_oversized_root` splits any single-root shard above
  ~5 GB / 100K files along top-level subdirs; silent-fail logging
  guards; `enterprise_rag_500k` profile.

- **fix(packet): preserve source-type prefix in `<GENE src=...>`
  (#146, #185).** Path shortener now anchors on the last `sources/`
  segment so `confluence/...`, `gmail/...` prefixes survive verbatim.

- **fix(bench): BenchServer import-source identity guard (#153, #184).**
  Spawn pins cwd + PYTHONPATH to the repo root, logs the resolved
  `helix_context` path at RUN START, and probes the fixture schema
  before swap — wrong-worktree mismatches fail in milliseconds, not as
  `retr=err` x 50.

- **feat(bench): file-level resume + SIGINT pause-then-resume
  (#150/#151, #183).** Partial shards resume at the file boundary
  (`_filter_to_unseen`); Ctrl+C finishes the in-flight batch, writes a
  `.paused-at-*` checkpoint, exits cleanly; `--rebuild` restores
  nuke-and-start-fresh.

- **feat(hardware): GB10 / Grace+Blackwell launch-blocking shim
  (#190).** Opt-in `HELIX_CUDA_LAUNCH_BLOCKING=1` forces synchronous
  CUDA launches before any torch import to dodge the sm_121
  async-dispatch livelock; byte-identical embeddings, default-off.
  Plus `docs/hardware/grace-blackwell.md`. (Contributed by @addiplus.)

- **docs(operations): dense ingest VRAM tuning matrix (#178, #182).**
  `docs/operations/DENSE_VRAM.md` — the <=12 GB / 16–24 GB / >=48 GB
  runbook with the confirmed failure modes and env-knob reference.

## 0.6.4 — 2026-06-09

Three landed PRs since v0.6.2. v0.6.3 remains the frozen Onyx
external-validation snapshot (tag-only, not on PyPI); 0.6.4 is the
public sibling that pulls forward the master-bound subset.

- **perf(dense): bound CUDA VRAM during batch ingest via periodic
  `empty_cache` (#177).** `BGEM3Codec.encode_batch` now releases
  torch's caching allocator every `HELIX_DENSE_VRAM_RELEASE_EVERY`
  batches (default 256, set `0` to disable). Holds dense ingest at
  ~6 GB plateau on a 12 GB 3080 Ti — previously climbed to 11.7 GB
  and spilled to shared-mem (the slow path that looked like a hang).
  Vectors are byte-identical (`empty_cache` only frees unused
  blocks). CUDA-only; CPU path untouched. Pairs well with
  `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` for
  fragmentation. Closes #176.

- **fix(config): wire `semantic_dense_additive_weight` +
  `semantic_broaden_routing` through retrieval (#180).** Two
  `RetrievalConfig` fields plus the consumer code that reads them
  — env-gated by `HELIX_SEMANTIC_ARM=1` AND `query_type ==
  "semantic"`, default-off so the stock path is byte-identical to
  v0.6.2. Lets downstreams running the v0.6.3 fixed-pipeline TOML
  compare arm-on vs arm-off on a master-derived build without the
  loader silently dropping their config keys. `query_type` is read
  from POST body on `/context` and `/fingerprint`. Backports JUST
  the semantic-arm hunks from the v0.6.3 chain — `_dense_w` swap in
  `knowledge_store`, LIKE-gate bypass in `shard_router.route()`,
  `query_type` thread through `build_context` /
  `build_context_async` / `_retrieve`. Explicitly NOT included:
  question-conditioned dense, fp16 matrix, RAM-cap PRAGMAs,
  IN-clause batching.

- **feat(launcher): Manage Database tray submenu + dashboard
  switchboard + pipeline viewer (#179).** Three connected launcher
  features:
  - System-tray "Manage Database ▸" submenu discovers genome `.db`
    files under `genomes/**` / `benchmarks/` / repo root, shows the
    active marker, per-genome sub-submenu with folder breakdown
    sampled from `source_id`, and a one-click "Use this database
    (restart helix)" action that sets `HELIX_GENOME_PATH` and
    restarts the supervised helix on a background thread so the
    pystray pump stays responsive. Win32 `MessageBoxW` confirmation
    on Windows (avoids the tkinter-on-pystray-thread deadlock);
    tkinter fallback elsewhere.
  - Dashboard **Switchboard** panel surfaces 11 operationally-
    interesting retrieval/budget/classifier/ribosome knobs from
    `load_config()` so an operator can read the live pipeline shape
    without `cat helix.toml`.
  - Dashboard **Pipeline viewer** (dev-mode toggle, default on)
    renders the last ~20 `build_context()` calls with per-stage
    timings. Backed by a `contextvars`-scoped per-request id and a
    bounded `_pipeline_events` deque in `context_manager`
    (`HELIX_PIPELINE_RING=0` disables) + new
    `GET /debug/pipeline/recent`.
  - New `GET /admin/genome` reports the `.db` the running helix
    actually opened; the dashboard cross-checks it against the
    on-disk registry so drift between "selected" and "running" is
    visible.

## 0.6.2 — 2026-05-30

Make the v0.6.1 SQLite memory posture **host-aware** instead of unconditionally
conservative. v0.6.1 hard-coded `mmap_size=0` + 2/4 MB page caches on every host
as a 100-shard fan-out commit guard — but the BGE-M3 model singleton was the
actual 120 GB → 7 GB fix, so that I/O posture only over-throttled RAM-rich hosts
(reading 46 GB of shards through a 4 MB cache with mmap off). This scales the
per-shard `mmap_size` / `cache_size` to the host.

- **perf(memory): RAM-aware SQLite budget, `HELIX_MEM_PROFILE` (default `auto`).**
  `hardware.sqlite_memory_budget(n_shards)` derives a per-connection
  `mmap_size` / `cache_size` from *available* RAM: `budget = (available − 25%
  reserve) / n_shards`, split into file-backed mmap (≤ 2 GiB/shard) + a bounded
  2–64 MB page cache. Because the budget is a fraction of free RAM, it can never
  claim more than exists, and it self-throttles when shard count is high or RAM
  is scarce (the 105-shard / 48 GB stress case falls back toward mmap-off). The
  plan is resolved once in `ShardRouter` from the registered shard count and
  threaded into each shard's `KnowledgeStore` + `main.db`; standalone stores
  resolve a single-DB budget.
  - `HELIX_MEM_PROFILE`: `auto` (default) · `aggressive` (15% reserve, 4 GiB cap)
    · `conservative` (**byte-identical to v0.6.1** — the escape hatch) · `<N>gb`
    (pin the total SQLite budget, host-independent — useful where psutil
    over-reports inside a constrained container).
  - Hard overrides: `HELIX_SQLITE_MMAP_SIZE` (bytes) and `HELIX_SQLITE_CACHE_SIZE`
    (raw pragma value) win over the profile.
  - PRD: `docs/archive/prds/2026-05-30-dynamic-ram-scaling.md`. Unit-tested (budget
    contract + plan-application through Genome / ShardRouter / main.db); the
    end-to-end 100-shard perf delta is validated separately on the bench fixture.

## 0.6.1 — 2026-05-30

Performance release: concurrent shard fan-out + a daemon RAM collapse at
100-shard scale. Both land off the EnterpriseRAG-Bench v2 work (850K genes /
100 shards) and were verified end-to-end on that fixture (resident RAM
~120 GB → 7 GB; per-query 125s → 57.6s median at `HELIX_SHARD_WORKERS=8`;
0 daemon deaths; ranked output byte-identical to the serial path).

- **perf(memory): share ONE BGE-M3 model process-wide (PR #173).**
  `KnowledgeStore._get_dense_codec()` built its own ~2 GB `BGEM3Codec` per
  instance, so a query touching ~100 shards loaded up to ~100 copies of the
  model — the dominant driver of the daemon's 47 GB-on-disk → ~120 GB-resident
  ramp (legitimate heap is only ~6 GB). `get_shared_codec()` returns one
  instance per `(model_name, dim, device)`; inference is stateless so sharing
  across concurrent fan-out workers is safe (double-checked load lock). Default
  on; `HELIX_SHARE_DENSE_CODEC=0` reverts to per-instance for an A/B.

- **perf(retrieval): concurrent shard fan-out (PR #172).** The 100-shard
  fan-out in `ShardRouter.query_genes` ran as a serial loop. It now parallelizes
  the per-shard fetch (open + `query_docs` + IDF probe) via a
  `ThreadPoolExecutor` — the dense matmul releases the GIL through BLAS, so
  threads genuinely parallelize, with BLAS pinned to 1 thread (`threadpoolctl`)
  to avoid oversubscription. Accumulation/merge/sort stays sequential in
  original shard order, so ranked output is byte-identical to serial. Gated by
  `HELIX_SHARD_WORKERS` (default 1 = serial). Pair with the BGE-M3 singleton —
  without it the per-shard model duplication thrashes the pagefile and caps the
  speedup at ~1.5x.

- **perf(memory): optional fp16 dense matrix (PR #173).**
  `HELIX_DENSE_MATRIX_DTYPE=float16` halves the resident per-shard dense matrix
  (~3.3 GB → ~1.65 GB); numpy promotes to fp32 inside the matmul so cosine
  precision is unchanged. Default `float32` = byte-identical to 0.6.0.

- **perf(memory): bound SQLite memory + guard mmap (PR #173).** Explicit
  `cache_size` caps on both per-shard connections (−2 MB writer / −4 MB reader;
  previously the unbounded 2 MB/conn default × 200 connections) and explicit
  `PRAGMA mmap_size=0` on every connection (writer/reader/main.db) as a process-
  commit guard for concurrent shard opens under fan-out.

- **fix(retrieval): WAL checkpoint on shard close (PR #172).**
  `ShardRouter.close()` now calls `genome.close()` (which runs
  `checkpoint(TRUNCATE)`) instead of closing the connections directly, which
  skipped the checkpoint and left up to 64 MB of un-truncated WAL per shard.

## 0.6.0 — 2026-05-28

Substantial release covering corpus-scale retrieval, bench rebuilding,
storage audits, and a stack of stability + portability fixes. Headline
work: EnterpriseRAG-Bench (Layer 3) shipped with 100q variant-A
results (recall@10 = 28% on the 850K-gene v2 fixture); two scaling-wall
bugs (regex ReDoS at ingest, SQL-variable cap at retrieval) fixed and
cross-validated on x86 + ARM64 hardware; ~400 lines of new bench docs.

- **fix(tagger): eliminate catastrophic backtracking in `_KV_PAIR_PATTERN`
  (PR #155 / PR #162).** Pre-fix, `(\w+(?:_\w+)*)` had redundant
  nested-quantifier ambiguity that triggered catastrophic backtracking on
  underscore-heavy content. A single worker spinning on
  `tagger.py:439`'s `_KV_PAIR_PATTERN.finditer(content[:5000])` hung the
  EnterpriseRAG-Bench-Onyx-full corpus build for 60+ minutes on a single
  google-drive shared-drives file (underscore-rich JSON keys like
  `expected_doc_ids`, `data_source_id`). The fix `(\w+)` is functionally
  identical (same match set, since `\w` includes `_`) but has no nested
  quantifier. Verified on the 3 worst-offender files from the bench corpus:
  0.40-0.52 ms each, down from >60 min hung. 200-underscore stress test:
  0.02 ms. **Cross-validated** under two independent py-spy investigations
  on different hardware classes (x86 Ryzen + RTX 3080 Ti on 2026-05-19,
  ARM64 Grace + GB10 on 2026-05-27) — same line, same root cause, same fix.

- **perf(ddl): skip FTS5 orphan cleanup when delta is < 5% of gene count
  (PR #156 / PR #162).** The previous cleanup ran
  `DELETE FROM genes_fts WHERE gene_id NOT IN (SELECT gene_id FROM genes)`
  — an O(N·M) correlated subquery that hung the daemon's first-query
  response for hours on the 850K-gene / 105-shard EnterpriseRAG-Bench
  fixture. On a single 18K-gene shard with ~40 orphans (0.2% noise) the
  `NOT IN` scan pegged a core for 5-10 minutes against a cold OS-cache
  page set. Orphan FTS5 entries are harmless at query time (downstream
  `gene_id` joins return NULL and filter out before delivery), so
  skipping cleanup for trivial deltas costs nothing in retrieval quality
  and unblocks first-query latency entirely. For the rare significant-drift
  case (delta ≥ 5%), the rewritten query uses indexed `NOT EXISTS` instead
  of `NOT IN`, turning O(N²) into O(N log N). Daemon `/health` response
  on the 850K-gene fixture went from "hangs forever" to milliseconds.

- **feat(build): salvage already-complete shards on rebuild (PR #157 /
  PR #162).** Adds `_try_salvage_complete_shard()` which opens an existing
  shard `.db` read-only, verifies the `genes` table has 100% dense
  backfill coverage and no live WAL sidecar, and returns the same
  result-dict shape that `_build_one_shard` would normally produce —
  letting the parent's `_commit_shard_result` re-register the shard via
  `INSERT OR REPLACE`. Designed for the kill+restart cycle: if
  `build_fixture_matrix.py` is interrupted (Ctrl+C, OOM, planned restart),
  fully-complete shards on disk are re-registered in seconds instead of
  rebuilt from scratch. Verified at scale: 21 of 22 already-complete
  shards re-registered into a fresh `main.genome.db` in 2 min 19 sec
  (vs ~13 hours to rebuild from scratch) during a mid-build restart of
  the EnterpriseRAG-Bench-Onyx-full 850K-gene build.

- **fix(knowledge_store): batch IN-clause queries to stay under SQLite cap
  (PR #163).** SQLite caps `WHERE col IN (?, ?, ...)` placeholders at
  `SQLITE_LIMIT_VARIABLE_NUMBER` (999 legacy, 2000 on the Python 3.12 /
  SQLite 3.50 builds we ship to, 32766 on newer compile defaults). Four
  call sites on the `gene_scores` fan-out path in `query_docs`
  (`_apply_authority_boosts`, sema-boost embedding lookup, party-attribution
  lookup, access-rate epigenetics lookup) build the IN clause from a
  caller-determined candidate set that can exceed the cap in production.
  Observed in the 2026-05-28 v2-fixture 100q bench: 3 of 29 queries had a
  per-shard query raise `OperationalError: too many SQL variables`, which
  the daemon's per-shard try/except swallowed as "shard X query failed;
  skipping" — biasing recall@K by silently dropping shards. Variants where
  SPLADE or the prefilter narrows `gene_scores` don't hit this; only the
  no-filter SPLADE-off path produces sets large enough to blow up. Adds
  `_iter_in_batches(items, batch_size=500)` helper and refactors the four
  hot sites. Includes TDD'd regression test at
  `tests/test_knowledge_store_batched_in.py` that probes the runtime cap
  via `conn.getlimit(SQLITE_LIMIT_VARIABLE_NUMBER)` and exercises at
  `cap`, `cap + 1`, and `4*cap + 7` boundaries.

- **fix(mcp): registry handshake is best-effort, don't kill subprocess on
  failure (PR #169).** On Windows, `claude -p` MCP attempts were failing
  with "Connection closed" after ~2 s even when helix was alive on
  `http://127.0.0.1:11437`. Root cause: `_register_with_registry()` was
  called synchronously before `mcp.run()` entered the stdio handshake; an
  exception from `register_participant()` (auto-heartbeat thread init,
  etc.) propagated out of `main()` and killed the MCP subprocess before
  the host could complete its handshake. The registry is not load-bearing
  for tool calls — tool calls proxy directly to the helix HTTP API.
  Registry is only used by `helix_announce` + dashboards. This patch
  wraps `_register_with_registry()` in a try/except inside `main()`:
  happy path unchanged, failure path logs the exception and continues
  to `mcp.run()` rather than exiting. Closes #167.

- **feat(bench): add `--isolated` flag to `bench_claude_matrix` for
  leak-free measurement (PR #170).** When set, the `claude -p` sub-agent
  is launched with `--tools ""` (all built-in tools disabled),
  `--strict-mcp-config`, and `--mcp-config '{"mcpServers":{}}'` (no MCP
  servers). Pair with a sterile `--cwd` (e.g. `F:/tmp/bench_sandbox`) to
  also block CLAUDE.md auto-discovery. Isolates retrieval-driven answer
  quality from filesystem-tool access. Records `isolated` + `claude_cwd`
  in the per-run JSON so post-hoc analysis can distinguish leak-free runs
  from contaminated runs. Brings shipped code into agreement with
  shipped docs (`docs/benchmarks/BENCHMARKS.md` §"Layer 3 —
  EnterpriseRAG-Bench" and `BENCHMARK_RATIONALE.md` addendum already
  described this isolation mode). Closes #168.

- **docs(benchmarks): add Layer 3 (EnterpriseRAG-Bench) + EnterpriseRAG
  fixtures (PR #166).** ~400 lines across four files. `BENCHMARKS.md`
  gets a new "Layer 3 — EnterpriseRAG-Bench" section covering the
  2026-05-20→21 bench investigation rebuild (`isolated=True` mode,
  +32.4 pp helix lift, 65% hallucination reduction), cross-corpus results
  (60% recall@10 @ 10K → 71% @ 50K → 28% @ 850K), the expression-budget
  clamp fix (4%→43% correctness), Wall-1 / Wall-2 scaling-wall framing,
  the v2 100q variant-A result table, and cross-host validation of the
  tagger fix. `GENOME_FIXTURE_MATRIX.md` gets a new EnterpriseRAG-Bench
  fixtures section (5-row fixture table, shared 9-source-root scope,
  excluded-from-ingest list, auto-subsharding behavior, path-portability
  gotcha, branch/PR routing). `BENCHMARK_RATIONALE.md` gets an addendum
  on how Layer 3 answered the rationale's NIAH-doesn't-fit problems.
  `MULTI_VALID_GOLD.md` gets an EnterpriseRAG-Bench gold-path matching
  section (schema diff, `_rel_after_sources` normalization, prefix-tolerant
  match fix).

### Prior work consolidated into this release

The following entries were already in `## Unreleased` at the start of
this release cycle and ship together as part of 0.6.0:

- **fix(launcher): `[headroom] route_upstream` is now a separate, default-off
  config knob; routing no longer happens implicitly from "upstream is remote".**
  Pre-fix, `_should_route_helix_upstream_via_headroom` returned True for any
  remote (non-loopback) upstream as long as `HELIX_HEADROOM_ROUTE_UPSTREAM_AUTO`
  wasn't explicitly set falsy. So an operator with `cfg.server.upstream =
  "https://api.openai.com/v1"` and `cfg.headroom.enabled = false` (defaults!)
  would have the launcher rewrite `HELIX_SERVER_UPSTREAM` to
  `http://127.0.0.1:8787` and start helix pointing at a Headroom proxy that
  was never started — every chat call then failed with ECONNREFUSED, with
  no clear diagnostic. `route_upstream` is now an explicit `[headroom]` bool
  (default `false`) gating the rewrite. `HELIX_HEADROOM_ROUTE_UPSTREAM_AUTO`
  remains as a per-launch override (truthy → on, falsy → off, unset →
  defer to config). The existing test
  `test_remote_upstream_routes_helix_via_headroom` (which pinned the buggy
  behavior) is replaced with four tests covering the new precedence rules.

- **fix(launcher): `POST /api/control/start` no longer reports success on a
  hung backend; returns `202 Accepted` with `started_pending=true`.** PR #68
  made `supervisor.start()` non-fatal on `/stats` timeout (proc left
  running so the tray's next poll picks it up). The REST handler still
  treated this as success and returned `{ok: true, pid}`, so external
  automation hitting `/api/control/start` directly couldn't distinguish
  ready from alive-but-not-ready. New `supervisor.last_start_pending`
  flag flips on the timeout path; REST surface returns 202 with a
  `started_pending: true` field and a hint to poll `/api/state` or
  `GET /stats`. Same treatment on `/api/control/restart`. Closes #72.
- **fix(hardware): summary `WARNING` line when explicit-device probe
  falls back to CPU.** The tray fires a balloon, but headless deployments
  (server, supervisor-managed, agents) miss that signal. `_detect()` now
  emits one `log.warning("Hardware fallback: requested=X active=cpu — ...")`
  alongside the per-candidate probe failures so operators tailing logs
  see the cause in line-of-sight. `auto`→cpu is unchanged (not noteworthy).
  Closes #65 SF2 — SF1, SF3, SF4 were already addressed on master
  (per-rewrite log.info, `cost_class` in `/health` + Prometheus info
  metric + startup WARN, and the WAL-bloat section in
  `docs/TROUBLESHOOTING.md` + `/admin/checkpoint` admin endpoint).

- **fix(api): `open_session()` now honors `HELIX_CONFIG` / `HELIX_GENOME_PATH`.**
  Pre-fix, every cold-start CLI subcommand (query, diag corpus, packet,
  gene, neighbors, refresh-targets) called `HelixConfig()` (defaults) and
  silently created/read `./genome.db` regardless of what the operator had
  configured — so `helix status` looked at the configured genome but
  `helix query` looked at an empty one. Now routes through `load_config()`
  the same way `helix status` does. Surfaced by AI-user testing on
  `93deaf2`.
- **fix(status): bump `/health` probe timeout default 1.5s → 10s, override
  via `HELIX_STATUS_TIMEOUT_S`.** Cold-start `/health` can take 5-10s
  under model warmup + manager init + WAL replay; the old 1.5s timeout
  silently reported a healthy-but-slow server as `unreachable` in
  `helix status --json`.
- **fix(mcp): unwrap the Continue list shape in `helix_context` /
  `helix_document_query` tools.** `POST /context` returns the
  Continue-IDE HTTP context-provider list (`[{name, description, content,
  ...}]`) so the FastAPI endpoint stays drop-in compatible with Continue.
  MCP hosts validate tool returns against the declared `Dict[str, Any]`
  schema and rejected the list. New `_unwrap_context_list` helper flattens
  the single-entry list, passes error envelopes through, and wraps
  unexpected shapes with a diagnostic note.
- **fix(config): auto-fallback `ingestion.backend` → `"cpu"` when
  `ribosome.enabled = false`.** The two settings contradict each other —
  ingest with the ribosome disabled raised
  `TranscriptionError: Pack failed: Ribosome is disabled` on the first
  chunk. `load_config()` now flips ingestion to the spaCy/heuristic
  CpuTagger path and logs a WARNING. Honors explicit `cpu` / `hybrid`
  settings without override.
- **feat(cli): `python -m helix_context.cli` works as a console-script
  fallback.** Adds `helix_context/cli/__main__.py` so an agent or
  operator with a broken pip-installed `helix.exe` (deleted editable
  source path, Scripts dir off PATH) always has a module-direct
  invocation. Documented in `docs/clients/cli.md`.

- **feat(cli): agent walk-aware surface — `packet` / `gene` / `neighbors` /
  `refresh-targets`.** Four new subcommands that complete the v1 CLI as a
  full agent surface — agents drive genome lookups via subprocess CLI
  calls instead of MCP-injected context. JSON shapes match the
  corresponding HTTP endpoints (`/context/packet`, `/genes/<id>`,
  `/debug/neighbors`, `/context/refresh-plan`) and MCP tools
  (`helix_context_packet`, `helix_gene_get`, `helix_neighbors`,
  `helix_refresh_targets`) so callers can swap surfaces without changing
  call logic. Read-only by default (no genome mutation from inspection).
- **feat(api): walk-aware methods on `HelixSession`.** `gene_get`,
  `packet`, `refresh_targets`, `neighbors` — previously deferred to v1.1
  per `helix_context/api.py:352-360`, now in v1 to back the CLI surface
  above. Pure in-process wrappers over `Genome.get_gene`,
  `build_context_packet`, and the existing SEMA codec; no HTTP server
  required.
- **docs: README — agent-CLI callout + benchmark sourcing.** New "Agent
  CLI surface (no server required)" section advertises the CLI as a
  first-class agent surface alongside MCP, with the full subcommand
  surface inline. The "28.7× headline / 5.4× median" claim now cites the
  reproducer at `benchmarks/bench_rag_vs_sike_tokens.py` and the
  methodology doc at `docs/benchmarks/BENCHMARKS.md`; the overnight
  result file referenced in the README-v2 spec is documented as internal.
- **docs: ROSETTA — response-types section, dead-entry fix, ChromatinState
  note.** Adds a "Response & routing types (STAYS — no biology twin)"
  section covering `ContextWindow`, `ContextPacket`, `KnowBlock`,
  `MissBlock`, `RefreshTarget`, `ContextHealth`, `ContextItem`,
  `QueryResult`, `IngestResult`, `StatsResult`. The `HGT →
  cross_store_import` row is annotated as a forward-pointer (no code under
  either name today). The `OPEN/EUCHROMATIN/HETEROCHROMATIN →
  OPEN/WARM/COLD` row notes the rename is deferred to R3 because
  `ChromatinState` in `schemas.py` still emits the bio names.

- **feat(cli): v1 cold-start CLI shipped.** `helix query`, `helix ingest`,
  `helix status`, `helix diag corpus`, `helix config show`. Mocked unit
  tests for every subcommand plus a live `@pytest.mark.live` integration
  test against an `:memory:` genome. The legacy FastAPI launcher is now
  reachable as `helix-server` (previous `helix` entry point). Daemon
  (`helix serve`) remains deferred per `docs/architecture/HELIX_DAEMON_DESIGN.md`
  — the subcommand prints a pointer and exits 4. See `docs/clients/cli.md`
  for the operator reference.
