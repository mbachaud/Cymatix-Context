# Plugins for the Rust version

**Protocol 1.** The launcher and the server of the Rust version run plugins this way. The Python version still loads
Python plugins.

A plugin is a program of its own, in any language. Cymatix starts it, asks it questions over HTTP on this computer, and
ends it. A plugin that crashes or hangs cannot take Cymatix with it. A working one is in
[`examples/plugin`](../examples/plugin).

## The folder

```
<data folder>/plugins/hello/
  plugin.json      what it is and offers
  plugin.sig       signature: 64 bytes, Ed25519, over the bytes of plugin.json
  bin/hello.exe
```

```json
{
  "protocol": 1,
  "name": "hello",
  "version": "1.0.0",
  "publisher": "Example",
  "requires_core": ">=1.0,<2",
  "programs": {
    "windows-x64": "bin/hello.exe",
    "linux-x64": "bin/hello",
    "macos-arm64": "bin/hello-mac"
  },
  "provides": ["status", "menu", "action", "panels", "command"],
  "files": {"bin/hello.exe": "<sha256>", "bin/hello": "<sha256>", "bin/hello-mac": "<sha256>"}
}
```

- The folder has the name of the plugin: lowercase letters, digits and `-`.
- `files` lists every file except `plugin.json` and `plugin.sig`. A missing, changed or extra file, a link, or a path that
  leads out of the folder means the plugin is not started.
- Unsigned plugins run only with `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1`. If `[plugins] dir` names their folder,
  `CYMATIX_CONFIG` must hold the full path of the settings file: a downloaded project must not bring its own.
- A relative `[plugins] dir` lies beside the settings file.
- A plugin without `"protocol": 1` is listed as "needs a new version".
- Everything is checked again whenever the plugin is started.

## Starting and ending

| Environment | Holds |
|---|---|
| `CYMATIX_PLUGIN_TOKEN` | a new secret for each start; Cymatix sends it with every question |
| `CYMATIX_PLUGIN_ROLE` | `launcher`, `server` or `command` |
| `CYMATIX_PLUGIN_DATA` | a folder for its own files. It survives updates |
| `CYMATIX_URL` | the Cymatix server it belongs to |
| `CYMATIX_PROGRAM` | the full path of `cymatix-rs` |
| `CYMATIX_PLUGIN_SETTINGS` | the full path of the settings file, if there is one |
| `CYMATIX_LANE` | for role `server`: the lane, `stable` if it has no name |

A plugin that starts `cymatix-rs mcp serve` hands the settings on to it as `CYMATIX_CONFIG`, and to nothing else: a full
path there also allows unsigned plugins. With `--http --until-stdin-closes` that server ends together with the plugin.

1. The plugin listens on a free port of `127.0.0.1` and prints `CYMATIX_PLUGIN_READY {"port": 12345}` within 10 seconds.
   What it prints to stderr goes to the log.
2. It answers `401` to every request without `Authorization: Bearer <token>`.
3. It ends when its standard input is closed. That also happens when Cymatix is killed. After 5 seconds it is ended.
4. If it ends by itself, it is started again after 1, 2, 4 … 60 seconds.

The launcher starts plugins that offer parts for the dashboard, and each server those that control access. A plugin that
offers both runs once for each and can tell by its role.

## Questions

Every question is `POST /v1/<part>` with JSON both ways. An answer takes at most 5 seconds and 1 MB. An unknown field is
ignored on both sides, so later versions can add some.

### Parts for everyone

| Part | Question | Answer |
|---|---|---|
| `status` | `{}` | `{"level": "ok", "text": "Connected"}`; or `warn`, `error` |
| `menu` | `{}` | `{"items": [{"id": "pair", "label": "Pair a phone", "enabled": true}]}` |
| `action` | `{"id": "pair"}` | `{"message": "Scan the code", "open": "https://…", "show": "main"}`, all optional; `show` leads to one of its panels |
| `panels` | `{}` | `{"panels": [{"id": "main", "title": "Mobile", "items": […]}]}` |

A panel is data, not HTML. The dashboard asks again every 2 seconds, so a plugin shows progress by answering differently.

| Item | Shows |
|---|---|
| `{"text": "Waiting", "tone": "muted"}` | a line; tone `normal`, `muted`, `ok`, `warn` or `error` |
| `{"label": "Computer", "value": "desk"}` | a name and a value |
| `{"button": "Unpair", "action": "unpair", "confirm": "Really?"}` | a button that sends the action; `confirm` asks first |
| `{"image": "<base64 PNG>", "alt": "Pairing code"}` | a picture, such as a QR code; up to 256 KB |
| `{"link": "Your account", "url": "https://…"}` | a link; `https` only |

Everything is shown as text. An item that breaks these rules is left out. A plugin that gives a bad answer is not asked
for the same part again for 30 seconds.

`command` has no question. `cymatix <name> …` starts the program with the words that follow, role `command`, in the
user's terminal, and ends with its exit code.

`pages` and `server_pages` pass requests of any method to `/plugins/<name>/…` of the launcher or the server on to the
plugin, for webhooks and the like. The plugin gets no sign-in token. A page is kept apart from the dashboard: it cannot
use the dashboard's cookies or read from it.

```
POST /v1/pages  {"method": "GET", "path": "/a", "query": "b=c", "content_type": null, "body": ""}
             →  {"status": 200, "content_type": "text/html; charset=utf-8", "body": "…"}
```

A body that is no text is in `body_base64` instead, both ways. An answer has at most 1 MB, so an export goes page by page.

`server_pages` also gets the `principal`, or `null`. Who may see a page is decided as for any other address, by the action
`plugin.<name>`. Its answer may hold `"audit": {"action": "enterprise.invite", "resource_ids": ["7"]}`, which is recorded
instead of that.

### Parts that control access

They run for the server only. If the plugin does not answer, answers nonsense or refuses, the request is refused, and only
`/health` still answers, with nothing but that the server is there. No request is answered before they are ready, or have
had twelve seconds for it.

| Part | Question | Answer |
|---|---|---|
| `authenticate` | `{"method", "path", "headers", "client_ip"}` | `{"principal": {"subject": "ann", …}}`, or `{"principal": null}` if unknown |
| `authorize` | `{"principal", "action": "context.query", "path", "method"}` | `{"allowed": false, "reason": "…"}` |
| `retrieval_scope` | the same | `{"scope": {"party_id": "team", "allow_unattributed": false}}`, or `{"scope": null}` for no limit |
| `ingest_policy` | `{"principal", "content", "content_type", "metadata"}` | `{"allowed": true, "content": "…", "metadata_patch": {}}`; without `content` it stays as it is |
| `audit` | `{"events": [{…}]}` | `{}` |

**Principal.** `subject`, `org_id`, `party_id`, `participant_id`, `agent_id`, `roles`, `scopes`, `auth_method`, and
`attributes`, an object of up to 16 KB. Only `subject` is needed. Every later question holds it as it was. The holder of
`[server] admin_token` has `"auth_method": "bearer_admin"`, which no plugin can give. The roles `admin` (everything) and
`org_admin` (their organisation) mean something to Cymatix; others are for the plugin. An `org_id` or `party_id` has at most
64 characters. Both are compared in lower case, in a scope too, and later questions hold them like that.

**Headers** are `authorization`, `cookie` and those that start with `x-`, each a list, so that one that comes twice shows.
`client_ip` is the other end of the connection, never what a header says.

**Scope.** `org_id`, `party_id`, `participant_id`, `allowed_acl_tags`, `allow_unattributed` (`true` unless said otherwise),
`denied_source_kinds` and `deny_all`. Of several plugins the narrowest counts. Here an unknown field is refused: a limit
with a wrong name would be none. A document outside the scope looks the same as one that does not exist.

**Everybody who signs in needs an `org_id`,** except an `admin`. Without one they find and store nothing. With one they
only see documents of that organisation and those that nobody owns, also without a scope, and can only act as one of its
parties. Who has no `party_id` and names none is `org:<org_id>`, one party for the whole organisation. Names that begin
with `org:`, and those of this computer and of the settings, cannot be registered by an organisation.

**What a limit does not hide.** The scores of a document depend a little on the others in the store, also on those the
caller may not see. Somebody who can store and ask at will could guess from that whether a word is in the store, but not
where. Who must not learn even that needs a store of their own.

**Ingest policy.** It is asked for everything that is stored: ingests, saved chats (`"content_type": "chat"`, question and
answer apart), notes about who does what, and files of synced folders, with `"principal": null`. A synced file that is not
allowed is not stored, and what it held before is hidden. `cymatix-rs ingest` writes to the store itself, without a server,
and asks nobody.

**Audit.** An event has `event_id`, `ts`, `action`, `outcome` (`allow`, `deny`, `error`), `method`, `path`, `status_code`,
`subject`, `org_id`, `party_id`, `agent_id`, `auth_method`, `request_id`, `client_ip`, `resource_ids` (at most 1,000) and
`reason`. It never holds a question or the text of a document. Events come in order and again until they are answered, so
one can come twice. An answer goes out only once its event has arrived. While events do not arrive, requests are refused.
If several at once are refused, they come one at a time. Looking at `/health` without an `Authorization` header is not recorded.

**Whole store.** `/stats`, `/metrics/tokens`, `/debug/pipeline/recent` and `/sync/status` tell about all documents. Somebody
with a limit gets them only if a plugin authorizes requests and allows it, and so does the number of documents in `/health`.

**Actions** are `context.query`, `context.packet`, `document.read`, `ingest.write`, `session.read`, `session.write`,
`trace.read`, `trace.write`, `stats.read`, `metrics.read`, `debug.read`, `health.read`, `sync.read`, `sync.admin`,
`documents.delete`, `admin.read`, `admin.write`, `admin.tombstone`, `admin.swap_db`, `admin.shutdown`, `plugin.<name>`, and
`api.read` or `api.write` for anything else.

**To erase documents,** a plugin or its user sends `POST /admin/documents/delete` with one or more of `gene_ids`, `org_id`,
`participant_id`, `source_id` and `before` (seconds since 1970). Documents have to match all of them. `"dry_run": true`
only counts. It never goes beyond what the caller may see. The store then holds nothing of them, nor the question of a saved
chat in its logs. For that the full-text index is written anew, which takes minutes for a million documents. The search
indexes beside the store drop their text when they are built again. Copies of the store are not looked for, nor are traces,
which hold questions and texts at the level `full`.

**So that nobody opens the server by deleting a folder,** `[plugins] required = ["guard"]` names plugins the server does not
start without. It does not start either beside a plugin that controls access and cannot run, or one whose `plugin.json`
cannot be read, as nobody knows then what it was for.

## Offering a plugin for download

The Plugins page of the dashboard asks the account service (`[plugins] account_base`). It signs in with a code the user
approves in the browser.

`GET /api/plugins/catalog` needs no sign-in:

```json
{"plugins": [{"name": "pro", "title": "Cymatix Pro", "summary": "…", "requires": "pro",
              "latest": {"version": "1.2.0", "minCore": "0.16", "programs": ["windows-x64", "linux-x64"]}}]}
```

`programs` names the systems it has a program for, as in the manifest. Without this one the page shows the plugin as not
available for this computer. `requires` is `null` for a free one.

`GET /api/plugins/<name>/bundle?system=windows-x64` is asked with the token of the account, if there is one. The answer is
a ZIP of the plugin folder, up to 64 MB, 256 MB unpacked. It may hold only the program for that system, with a manifest
signed for exactly these files. `X-Plugin-Version` says which version it is. `401` signs the user out; `403` with
`{"error": "no_entitlement"}` shows where to get it.

The bundle is checked beside the plugin folder as it is before every start, and moved in only then. It always needs a
signature, also with `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1`. Changes count from the next start of the launcher.

## What a plugin may do

It runs with the rights of the user. The signature says who made it, not that it is harmless. Cymatix gives it no
password: of the `CYMATIX_…` variables that hold a token, key, secret or password it only gets its own, which begin with
its name, such as `CYMATIX_PRO_ENTERPRISE_…` for `pro-enterprise`. The log names those it does not get. A plugin keeps its
secrets in the keyring of the system.

## From Python plugins

| Python | Now |
|---|---|
| `services()` | the plugin is the process |
| `panels()` with HTML and scripts | items; buttons send actions |
| `routes()`, `server_routes()` | `pages`, `server_pages`; mostly not needed, as actions and panels do it |
| `cli_commands()` | `command` |
| `on_audit_event` | `audit` |
| `classify_route` | gone: Cymatix names the actions |
| `entry`, `requires`, `src/` | `programs`, `files` |
