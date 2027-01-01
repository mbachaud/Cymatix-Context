# Coming from Python

Up to 0.15.0 Cymatix was a Python package. From 0.16.0 it is one program,
`cymatix`, written in Rust. Your stores and your `cymatix.toml` stay as they are,
and with the settings of 0.15.0 the program gave the same answer as Python to all
13,095 test questions. Three defaults are different now: [see below](#answers-that-differ).

## What to do, once

1. **Stop the old version:** quit the tray icon or `cymatix-launcher`, and end
   `cymatix-server`.
2. **Install the new one.** With pip it takes the place of the old:

   ```bash
   pip install -U cymatix-context
   ```

   Or remove the old one (`pip uninstall cymatix-context`) and use the script on
   [Getting Started](Getting-Started). Then nothing of Python is needed.
3. **Look at the settings:** `cymatix status` in your usual folder. If
   `cymatix.toml` turns on something that is gone, `cymatix serve` does not start
   and names the setting. Take it out.
4. **Connect your chat programs again,** since they still start Python:

   ```bash
   cymatix mcp install --host claude-code     # and the others you use
   ```

   `cymatix status` lists those that still start the old version, with the
   command for each.

You do not have to ingest anything again. A copy of the store before the first
start does no harm: it is one file, `genomes/main/genome.db`, plus those beside it.

## Commands with another name

| Before | Now |
|---|---|
| `cymatix-server`, `python -m uvicorn cymatix_context._asgi:app` | `cymatix serve` |
| `cymatix-launcher` | `cymatix launcher` |
| `cymatix-status` | `cymatix status` |
| `python -m cymatix_context.mcp_server` | `cymatix mcp serve` |
| `pip install "cymatix-context[mcp,launcher,…]"` | `pip install cymatix-context`; there are no extras |

## Answers that differ

| What | From 0.16.0 | As before |
|---|---|---|
| Learning from questions | Asking no longer changes later answers. Python noted which documents a question found and ranked them differently next time. What a store learned before still counts | `[retrieval] learn_from_questions = true` |
| The text in `/context` | Each found file comes once, with the parts that match the question. Before, every piece was cut at the same length. The documents found are the same | `[budget] matching_parts = false` |
| A text sent again to `/ingest` with the same `metadata.path` | From the version after 0.16.0: the earlier text of that path is hidden from searches and kept; only the new one is found. Before, both were found. A text with only a `source_id` stays beside the earlier ones unless the request says `"supersede": true` | `[ingestion] supersede_same_path = false` |
| The order in packets (`/context/packet`) | Boosts for a word in the path, for tags and for recent use only decide between nearly equal matches, as in `/context` | `[retrieval] packet_combinator = "additive"` |

More about them: [Configuration](Configuration).

## What is gone

| Gone | What you can do |
|---|---|
| `import cymatix_context` | Ask the server over [HTTP](HTTP-API) or MCP |
| Plugins written in Python | A plugin is a program of its own now: [`docs/plugins.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/plugins.md) |
| Language models inside Cymatix (`[ribosome]`, `[compressor]`, `[system_one]`), and re-ranking by a model (`[encoder_daemon]`, a cross-encoder in `rerank_model`) | Trimming and re-ranking work without a model. The agent that asks is the only model needed |
| The spaCy tagger (`tagger_impl = "spacy"`) | The `rules` tagger. Stores built with spaCy still work |
| Sharded stores (`CYMATIX_USE_SHARDS`) | One store. `scripts/shard_to_blob.py` in the repository joins the shards |
| Obsidian vault export, `cymatix-vault` | Nothing. What was exported stays |
| Import of Open Knowledge Format bundles (`--okf`) | `cymatix ingest FOLDER --recursive` reads the Markdown files as such |
| `[ingestion] symbol_graph`, `[mem_sync]`, `[headroom]`, `/consolidate`, `/bridge/*` | For `[mem_sync]`: [`[sync]`](Configuration) keeps folders up to date |
| `cymatix neighbors`, `cymatix bench` and the Bench page | |
| The window and the tray icon of the launcher (`--native`, `--tray`) | The desktop app has both |
| `scripts/setup-grafana-telem`, traces and logs over OpenTelemetry | Metrics, with Docker: [Observability](Observability) |
| `cymatix-status --host` | `cymatix status` asks the servers your settings name. For another computer: its `/health` |
| Parquet files from `cymatix trace export` | The JSONL file |
| The scripts that fit `[know]` to your store | `cymatix marks` and `[know] require_marks`, or `self_calibrate`: [Configuration](Configuration) |

The complete list, also of what is stricter now, is in
[`rust/ACCEPTED_DIFFERENCES.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/rust/ACCEPTED_DIFFERENCES.md).

## Stay on Python for now

0.15.0 stays on PyPI. It is not developed any further.

```bash
pip install "cymatix-context[mcp]==0.15.0"
```

You can go back to it with the same store.

**Known issue in 0.14.1 to 0.15.0, which will not be fixed:** a question can find
documents of another party. Before a search, Python looks whether another party
owns documents. If SQLite reports an error at that moment, such as "database is
locked", it takes that for "nobody owns any" and searches without the filter. This
should be rare, because a running server's store can normally be read while it is
written to. It only matters if one store holds documents of several parties. If
those must not see each other's documents, use 0.16.0 or one store for each party.
From 0.16.0 the question fails with an error instead.

## The code of the Python version

It is in the tag [`v0.15.0`](https://github.com/mbachaud/Cymatix-Context/tree/v0.15.0).
Its documents are in
[`docs/archive/python`](https://github.com/mbachaud/Cymatix-Context/tree/master/docs/archive/python).
