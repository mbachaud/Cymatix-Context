# Accepted differences from the Python engine

The Rust engine has to give the same documents, order and text as the Python
engine (`docs/specs/2026-12-23-rust-rewrite-design.md`, section 6). This is the
complete list of exceptions. It compares with the last Python version (tag
`tombstone/python-engine`) and stays as the record of the change.

- An entry needs an example question, what each engine returns, why matching is
  not worth it, and how many of the 7,039 board questions it affects.
- **Max approves every entry.** Until then it is a bug, not a difference.
- Scores that differ by a relative 1e-9 or less are not differences.

| # | What differs | Example | Board questions affected | Why | Approved |
|---|---|---|---|---|---|
| 1 | Where ingest cuts code that is nested about a thousand levels deep | `x = [[[…'aaaa…'…]]]` with 1,200 brackets around a 4,200-character string, in a `.py` file: Python reaches its recursion limit and cuts at definitions (2 blocks); Rust cuts along the syntax tree as for any other file | 0; also 0 of 1,217 code files in four repositories | Python's limit depends on how deep it already is when it is called, and only generated files get there | Max, 2026-12-24 |

In answers there are none: at the end of phase 4 all 13,095 questions on 24 stores matched, among them the 7,039 of the
board (row `2026-12-25-rust-machine` in `docs/benchmarks/BASELINES.md`).

In ingest, row 1 is the only one: 292,882 documents from nine folders, this repository among them, gave the same rows and
indexed words, and the 8,409 questions of six of them the same answers (row `2026-12-24-rust-ingest`).

## By design, not differences in answers

Refused where Python answers 500 or lets it pass:

- A body, query, message or number of the wrong type gets 400. A reply of the model server that is no JSON gets 502.
- A request from a web page that is neither on this computer nor in `cors_allowed_origins` gets 403, as it could write to
  the store. Python answers it and leaves the browser to hide the answer.
- `serve` does not start beside a plugin that controls access and cannot run, such as one for the Python version. Python
  goes on without it. The launcher looks for such plugins among installed packages.
- `serve` listens beyond this computer only with `require_auth` and an `admin_token`. Python starts anyway and logs a
  warning.
- `serve --read-only` writes nothing, no traces and no token counts either.
- `mcp serve --http` accepts this computer only, and does not start with an API token of its own unless
  `CYMATIX_MCP_HTTP_TOKEN` is set too.

Chat programs (`cymatix mcp install` and `remove`):

- An entry starts `cymatix mcp serve` by its full path. One that started the Python version, or a `cymatix-rs`
  elsewhere, starts this one from then on. The output says so when it was the Python version. Python keeps the command that is there.
- `mcp serve` has a session of its own at every start. Python took `CYMATIX_MCP_HANDLE`, so a chat was pointed to documents
  only an earlier chat with the same handle had received.
- TOML is changed in place, so comments and the order stay. Python writes the file anew.

The name (after 0.15.0 the program is called `cymatix`, as Python's command is):

- `serve` and `launcher` take the place of `cymatix-server` and `cymatix-launcher`, and `status` names those.
- `status` says when the Python version still comes first on the `PATH`, and which chats start it, with the command that
  connects them anew.

The launcher (`cymatix launcher`):

- It is for this computer only: another `--host` is refused, and so is a request that names another host. Python serves
  any address and logs nothing about it.
- It looks for stores, and starts the servers, in the folder it was started in. Python takes the folder of its source.
- `update` is new. It looks for a newer version only when it is asked to. It replaces the program only if the install
  script put it there; for pip, pipx, uv and the desktop app it says what to do. Programs that are built without a
  release key, as all are until there is one, cannot update themselves.
- `uninstall` lists the same things as Python with the same fate (25 made-up homes), except:
  - What leads to a Cymatix that is no longer there goes too: entries, a service, a shortcut or a server the Python version
    left behind. Python keeps those of other environments, there or not.
  - More counts as another install, whose things stay together with all that both use: a `cymatix` or `cymatix-rs` command
    on the `PATH`, and a program the install script put in its usual folder.
  - It knows what only this version has: the data folders of plugins (yours, so kept without `--delete-data`), the logs of
    `update`, and all three entries in the keyring.
  - Processes of other accounts are never ended.
  - It signs out: the account service is asked to end the session before the token is deleted. Python only deletes it.
  - Settings of chat programs, skills and plugins behind a link that leads out of a project are left alone; so does
    `mcp remove`. Python follows the link.
  - If the install script put the program there, it is removed too, last and only when all else went well. Windows deletes no
    program that runs, so there it prints the command for that, and takes the folder off the `PATH`.
  - The telemetry programs and the Docker stack in a source folder of the Python version are not looked for.
- The dashboard has a Support tab with the bug report and the switch of the packet trace. Python has neither.
- `--tray` and `--native` say that the desktop app has both, and end with exit code 2.
- The file `install-service` writes starts `cymatix launcher`; on Windows the advice names it.

Plugins (`docs/plugins.md`):

- A plugin is a program of its own. Those for the Python version do not run and are listed as "needs a new version";
  Python packages are not looked at. This version trusts no publisher yet, so for now a plugin runs only with
  `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1`.
- Its panels are data that the dashboard renders, not HTML.
- A relative `[plugins] dir` lies beside the settings file. Python takes it from the working folder.
- On the Plugins page: a catalog entry without a program for this system is shown and cannot be installed. That is also
  so for those of the Python version. The account token goes only to the service that gave it, so other settings cannot
  send it elsewhere. A plugin that `[plugins] required` names cannot be disabled or uninstalled there. Before a running
  plugin is replaced or removed the launcher ends it. If the server asks for sign-in and the launcher has no token of its
  own, as in a browser, it changes no plugins and makes no private report, since it cannot tell who asks. `CYMATIX_NO_KEYRING=1` leaves the keyring alone.

Where plugins control access, this version is stricter:

- An answer goes out only once its audit event has arrived, also when the caller hangs up. Python sends events once and
  goes on when that fails.
- Somebody of an organisation sees only its documents and those nobody owns, also when no plugin sets a scope. Who has no
  party there reads and stores as `org:<organisation>`. Python uses the party of the computer for them.
- Somebody without an organisation who is no admin finds and stores nothing.
- Names of organisations and parties are compared in lower case and have at most 64 characters.
- An organisation cannot register parties that begin with `org:`, or the one of the computer or of the settings.
- Somebody of an organisation cannot name a party of another one, list what its people added, register for a party that
  owns documents though nobody registered it, or hide its documents. Python checks this only with a scope or not at all.
- The question log (`/health/history`) shows no questions to anybody with a scope or an organisation. It does not say who
  asked.
- With sign-in and no `admin_token`, `/admin/*` is for admins and those a plugin allows. Python lets in everybody who
  signed in.
- Nobody adds actions to the traced session of somebody else in their organisation by writing out its full name.
- A note about what somebody of an organisation does belongs to their party. In Python it belongs to nobody.
- The ingest policy is also asked for saved chats and synced folders. A note it would change is not stored.
- `/health` tells nobody more than that the server is there until they sign in, also when only a plugin asks for that.
  Without an `Authorization` header it is not recorded either.
- For somebody with a limit: `/stats`, `/metrics/tokens`, `/debug/pipeline/recent` and `/sync/status` need a plugin that
  allows them, a document does not name linked ones they may not see, a source file outside the synced folders counts as
  missing, and a trace leaves out hidden documents and, below the whole organisation, the question.
- A saved chat of somebody in an organisation belongs to that organisation.
- A plugin whose `plugin.json` cannot be read stops the start until it is disabled or deleted. Python goes on without it.
- Unknown fields in a scope, `"auth_method": "bearer_admin"` or `"anonymous"`, and a sign-in plugin together with
  `cors_allowed_origins = ["*"]` are refused.

Not there:

- In the dashboard: the panels for the compressor, Headroom, Grafana and benchmarks (decision 5 of the phase 4 plan),
  and the look for updates.
- `--okf`, `[ingestion] symbol_graph`, sharded stores, `/consolidate`, `/bridge/*`, and
  `/admin/*` for tables and features the design drops (`compact-pki`, `ribosome/*`). The MCP tools `cymatix_neighbors`, `cymatix_document_neighbors`,
  `cymatix_bridge_status` and `cymatix_consolidate` are not offered: nothing is behind them, or a language model.
- `/debug/pipeline/recent` has no timings per search, for the delivery log or for the question log, which is stored
  together with the rest. The dashboard shows none of them.
- `cymatix neighbors` and `bench`: they say so and end with exit code 2.
- `cymatix config show` lacks `[plr]`, `[headroom]`, `[hardware]`, `[vault]` and the `lanes_*` keys of `[know]`, as
  nothing reads them. Broken TOML is an error there, as for the server; Python shows the built-in defaults.
- `cymatix status` has no `--host` and `--port`: it asks the servers that the settings name.
- `cymatix trace export` writes no Parquet file.
- `[telemetry]` sends metrics only, those of our Grafana dashboards: no traces, no log, so the panel "Proxy call log"
  stays empty. `sampler_ratio`, `redact_query`, `logs_enabled` and `logs_level` have no effect.
  `cymatix_genome_signal_seconds` lacks six parts of a search that Rust does not do apart, and three stages are missing
  as in `/debug/pipeline/recent`. `tests/parity/metrics.json` names the metrics left out, and why.
- Timings per stage in packet traces. `replay.config_hash` compares records of one engine only.

Other:

- Which servers `https` trusts is up to the system, so a certificate of a company counts too. Python brings a list of its
  own. A system without certificates can use everything but `https` addresses.
- Who ingests from where: the time zone is always recorded by its IANA name (`Europe/Berlin`). Python writes that only
  when the `tzlocal` package is installed, else the system's own name. `CYMATIX_TZ` wins in both.
- `/admin/reload` applies every setting that a running server can change, and names all others that differ in
  `restart_required`. Python applies and names fewer; `[trace]` it reads only when it starts. If the file is broken,
  Rust goes on with the settings it has.
- Only the Rust program has the commands `report` and `trace on|off|full|status`, and only its `/admin/config-dump` says under
  `trace` whether the server records.
- Only Rust has `[retrieval] fiscal_year_terms` and `[retrieval] filing_search_enabled`. They are off, and off gives Python's answers.
- **`/context` sends other text on purpose since 2026-12-27** (`[budget] matching_parts = true`, only in Rust; Max's decision): each found
  file once, with the parts that match the question. It can name neighbours of the found pieces as delivered, and `context_health` can
  say `aligned` instead of `sparse`, as more text is sent. The documents found are the same. `matching_parts = false` gives Python's answers;
  the checks run with it. `full_text_delivery = true` switches it off.
- Only Rust has `[ingestion] squeeze_tables`. It is off, and off stores the same text as Python.
- Only Rust has `[retrieval] learn_from_questions`. It is off, so a question does not change later answers. On gives Python's
  answers, and the checks that write to a store switch it on.
- Only Rust has `[know] self_calibrate` and `require_marks`. They are off, and off gives Python's verdicts.
- Only Rust says in a `know` what it rests on (`basis`), and only with one of these two on; the advice for agents and the notes of a packet
  then differ too.
- Only Rust has `/admin/know/marks` and the command `marks`. The first draw adds the table `know_marks` to the store, which Python leaves alone.
- Only Rust reads `rephrasings` in a request, and refuses it when it is no list of at most eight texts. Python ignores it.
  The MCP tools `cymatix_context` and `cymatix_context_packet` offer it, and only they differ from Python's list.
- **Packets rank differently on purpose since 2026-12-27** (`[retrieval] packet_combinator = "eps_band"`, only in Rust; Max's decision).
  Answers to `/context/packet` and to `response_mode: "packet"` hold other documents in another order, with smaller
  `relevance_score`, and `/context/refresh-plan` can name other sources. `packet_combinator = ""` gives Python's answers; the checks
  run with it. Python gives the new ones with `rerank_combinator = "eps_band"`. All other answers are the same. A profile that sets
  `rerank_combinator` no longer reaches packets; it sets `packet_combinator`.
- Changed source files are looked for in the background every `[genome] compact_interval` seconds. Python does it within
  the first question after that time, which then waits for it.
- After `/admin/swap-db` no folder is synced: the folders belong to the store the server was started with.
- `/admin/kv-backfill` is refused for a frozen store. Python changes the store.
- Opening a store does not search all of it for damaged rows, as a document is stored completely or not at all.

Copied from Python although it looks wrong, until Max decides:

- With the shipped settings a saved chat is stored cold, and no search finds it again.
- `/context/refresh-plan` does not follow `[context] freshness_basis` and `[budget] full_text_delivery`, so it can ask
  for a source that `/context/packet` calls verified.
