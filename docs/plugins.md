# Plugins for the Rust version

**Protocol 1.** The launcher of the Rust version runs plugins this way. The parts that control access and `server_pages`
are not built yet: the server does not start beside a plugin that controls access. The Python version still loads Python
plugins.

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
| `action` | `{"id": "pair"}` | `{"message": "Scan the code", "open": "https://…"}`, both optional |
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

`pages` and `server_pages` pass requests to `/plugins/<name>/…` of the launcher or the server on to the plugin, for
webhooks and the like. The plugin gets no sign-in token. A page is kept apart from the dashboard: it cannot use the
dashboard's cookies or read from it.

```
POST /v1/pages  {"method": "GET", "path": "/a", "query": "b=c", "content_type": null, "body": ""}
             →  {"status": 200, "content_type": "text/html; charset=utf-8", "body": "…"}
```

A body that is no text is in `body_base64` instead, both ways.

### Parts that control access

They run for the server only. If the plugin does not answer, answers nonsense or refuses, the request is refused, and only
`/health` still answers. The server waits for them before it opens its port.

| Part | Question | Answer |
|---|---|---|
| `authenticate` | `{"method", "path", "headers", "client_ip"}` | `{"principal": {"subject": "ann", "org_id": …, "party_id": …, "roles": […]}}`, or `null` if unknown |
| `authorize` | `{"principal", "action": "context.query", "path", "method"}` | `{"allowed": false, "reason": "…"}` |
| `retrieval_scope` | `{"principal", "action", "path", "method"}` | `{"scope": {"party_id": "team", "allow_unattributed": false}}`, or `null` for no limit |
| `ingest_policy` | `{"principal", "content", "content_type", "metadata"}` | `{"allowed": true, "content": "…", "metadata_patch": {}}` |
| `audit` | `{"events": [{"action", "outcome", "path", "subject", …}]}` | `{}` |

- `headers` are `authorization`, `cookie` and those that start with `x-`.
- The fields of a scope are `org_id`, `party_id`, `participant_id`, `allowed_acl_tags`, `allow_unattributed`,
  `denied_source_kinds` and `deny_all`. Of several plugins the narrowest scope counts.
- Audit events never hold a question or the text of a document.

## What a plugin may do

It runs with the rights of the user, but gets none of the `CYMATIX_…` variables that hold a token or key. The signature says who made it, not that it is harmless. Cymatix gives it no
password: a plugin keeps its own secrets in the keyring of the system.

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
