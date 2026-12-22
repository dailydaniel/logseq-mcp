# Logseq MCP Server

**Turn your Logseq graph into memory and workspace for AI agents.** A
[Model Context Protocol](https://modelcontextprotocol.io) server for
[Logseq](https://logseq.com) with safety-scoped writes, an audit trail in your
daily journal, and verified queries exposed as tools. Built on **FastMCP** (the
high-level API of the official `mcp` package).

[![PyPI](https://img.shields.io/pypi/v/mcp-server-logseq)](https://pypi.org/project/mcp-server-logseq/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue)](https://pypi.org/project/mcp-server-logseq/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

<a href="https://glama.ai/mcp/servers/@dailydaniel/logseq-mcp">
  <img width="380" height="200" src="https://glama.ai/mcp/servers/@dailydaniel/logseq-mcp/badge" alt="Logseq Server MCP server" />
</a>

> Targets the **file/Markdown ("OG") version** of Logseq — and plain-text files
> are part of why a graph makes good agent memory: git-syncable, greppable,
> durable, no lock-in. The newer DB (SQLite) version changed the underlying
> schema; some methods may behave differently there.

## Why

Agents need durable memory, and you already maintain one — your graph. The
missing piece is access you can trust: an agent should read broadly and write
usefully, but never touch what it shouldn't — and never do anything you can't
see. Three design choices make that possible:

- **Namespace-scoped writes.** Agents write only under their own prefix
  (`byAgent/` by default), plus one deliberately narrow cross-namespace channel
  that can change nothing but a task's `TODO/DOING/DONE` marker. Blacklisted
  pages are hidden and redacted from every read.
- **An audit trail in your daily journal.** Every successful write appends a
  line like `22:30 [[byAgent]] wrote [[byAgent/readingList/...]]` to today's
  journal — reviewing your agents' work becomes part of a morning routine you
  already have.
- **Verified queries as tools.** Ship known-good Datalog from config as named
  tools (`query_week_plan`, …), so agents don't compose datascript by hand and
  cheaper models stay reliable.

## How I use it

I run a small fleet of Claude Code agents with this server on an always-on Mac
mini, against my live personal graph:

- **Nightly research.** A link dropped into the reading list from the phone; at
  night an agent claims it (`status:: researching`), reads the article — or
  shallow-clones and reads the repo — writes a structured summary onto the page
  and flips it to `read`.
- **Morning brief.** At 08:30 a small model assembles a one-page dashboard —
  what was read overnight, week-plan progress, current NOW/DOING tasks — and
  sends a single push notification.
- **One journal for everyone.** The human's tasks and the agents' audit lines
  interleave in the same daily note:

![A daily note: human tasks and agent audit lines side by side](https://github.com/user-attachments/assets/7af817dd-9ad5-4167-8ab9-4de2c90032f3)

The pages the researcher writes — properties, summary, relevance — link straight
into the rest of the graph:

![A research page written by the nightly agent](https://github.com/user-attachments/assets/ce6a88fa-4ce6-4887-88bd-fa3572c77fdd)

```mermaid
flowchart LR
    A[AI agents] -- MCP tools --> S[logseq-mcp]
    S -- HTTP API --> L[Logseq graph]
    S -. audit line per write .-> J[daily journal]
    Y((you)) --> L
    Y -- morning review --> J
```

## Requirements

- A running Logseq with the **local HTTP API server enabled**
  (Settings → Features → *HTTP APIs server*, then start it from the 🔌 menu).
- An **authorization token** created in the HTTP API server settings.

## Quick start

For your agents and the Kvali app, on the Mac (or Linux machine) where Logseq runs:

1. In Logseq: Settings → Features → **HTTP APIs server** on; in the 🔌 menu
   start the server, tick its auto start and add an authorization token.
2. Install the server and run the setup wizard:

```bash
uv tool install --python 3.12 git+https://github.com/dailydaniel/logseq-mcp   # no uv? brew install uv
kvali init
```

`kvali init` checks Logseq's API and token, then:

- writes `~/.config/logseq-mcp/config.toml` with the recommended setup: the
  worklog, agent memory, audit lines in the journal;
- writes `~/.config/logseq-mcp/env` (owner-only) with Logseq's token, a fresh
  MCP token and the ports;
- starts the server at login (launchd on macOS, a systemd user unit on Linux);
- gives the App API an HTTPS address: `tailscale serve` when Tailscale runs here,
  or your own address;
- shows a QR for the Kvali app;
- prints the `claude mcp add` line for your agents.

It asks before each change to the system. Run it again any time:
- it reuses the env file (ports, state, tokens);
- it fixes a refused Logseq token or a missing setting in place;
- it fills in the phone's address if it was left empty;
- it pairs another phone.

`--force` rewrites both files from scratch. The old ones are kept as timestamped
backups. The MCP token, the ports and lines you added to `env` carry over. A
backup of `env` holds the old secrets (owner-only, like `env`): delete it once
you no longer need it.

Flags:

- `--yes`: yes to every question, `tailscale serve` included;
- `--no-service`, `--no-pair`: skip the server's autostart or the pairing;
- `--public-url URL`: the App API's HTTPS address;
- `--port N`, `--app-port N`: the server's ports.

Update: run the same `uv tool install` with `--force`, then restart the server:

- macOS: `launchctl kickstart -k gui/$(id -u)/dev.kvali.logseq-mcp`;
- Linux: `systemctl --user restart logseq-mcp`.

Logseq must stay open: the server works through its HTTP API.

## Usage

### Claude Code

Local (stdio), token from the environment:

```bash
claude mcp add logseq --scope user --env LOGSEQ_API_TOKEN=<YOUR_TOKEN> -- uvx mcp-server-logseq
```

Or point it at a remote instance over Streamable HTTP (how phone and remote
sessions reach a headless host — see [Transports](#transports)):

```bash
claude mcp add logseq --scope user --transport http http://<host>:8000/mcp \
  --header "Authorization: Bearer <LOGSEQ_MCP_HTTP_TOKEN>"
```

### Claude Desktop

```json
{
  "mcpServers": {
    "logseq": {
      "command": "uvx",
      "args": ["mcp-server-logseq"],
      "env": {
        "LOGSEQ_API_TOKEN": "<YOUR_TOKEN>",
        "LOGSEQ_API_URL": "http://127.0.0.1:12315"
      }
    }
  }
}
```

## Configuration

| Source | Token | URL |
| --- | --- | --- |
| Environment | `LOGSEQ_API_TOKEN` | `LOGSEQ_API_URL` (default `http://localhost:12315`) |
| CLI flag | `--api-key` | `--url` |

The token is read from the environment or `--api-key`; it is never stored in
code. A `.env` file is supported (see `.env.example`), and so is an explicit
`--env-file PATH`: read first, variables already set win. The env file
`kvali init` writes holds every setting the server needs:
`mcp-server-logseq --env-file ~/.config/logseq-mcp/env`.

### Config file (optional)

Behaviour beyond the defaults is set in a TOML file — path from
`LOGSEQ_MCP_CONFIG` (default `~/.config/logseq-mcp/config.toml`). Custom queries
live in EDN files next to it. **The server runs fine with no config file** (safe
read-mostly defaults); see [`examples/config.toml`](examples/config.toml) for a
full annotated example.

| Section | Key options |
| --- | --- |
| `[read]` | `resolve_depth` — how deep to expand `((block refs))` |
| `[write]` | `agent_write_prefix` (default `byAgent`), `allow_agents_write_any` |
| `[search]` | `files_path` — graph folder; set it to use the ripgrep backend |
| `[blacklist]` | `pages` — pages (and subpages) to hide and redact everywhere |
| `[tasks]` | `allow_status_change` — gate for `set_task_status`; `journal_tags` — tag roots `add_journal_tasks` may add tasks under (e.g. `["_study", "_work"]`; empty = off); `category_prefix` (default `_`) — the App API groups personal tasks by tags starting with it |
| `[audit_log]` | `enabled` — log writes to today's journal |
| `[worklog]` | `enabled`, `namespace`, `root_block`, `exclude`, `agent_namespace`, `agent_exclude` — the worklog channel; `archive` (default `["archive"]`) — past projects: the app lists them last, `add_journal_tasks` adds nothing under them |
| `[memory]` | `max_pins` (default 10), `context_chars` (default 6000), `shared_page`, `notes` — agent memory, see [docs/memory.md](docs/memory.md) |
| `[app]` | `public_url`, `tailscale_tag` (default `tag:kvali-app`) — for `kvali pair`; `tabs` — the app's sections that are on (default all: `today`, `tasks`, `cards`, `agents`, `search`) |
| `[plans]` | week plans in the App API: `tag` (default `_week_plan`), `title` (default `plan for week {d}/{mm}/{yy}`; fields `{d}` `{dd}` `{m}` `{mm}` `{yy}` `{yyyy}`), `section_prefix` (default `_`) — on when the `week_plan` query is configured; without it the app shows the default plan: DOING/NOW and what is coming up within `soon_days` (default 7) |
| `[cards]` | `deck_root` — the namespace the app titles decks without (default `<agent_write_prefix>/cards`) |
| `[queries.<name>]` | a named query: `file`/inline `query`, `register_as_tool`, … |

Secrets and the API URL stay in the environment, never in this file.

## Transports

By default the server runs over **stdio** (for Claude Desktop and other local
clients). A **Streamable HTTP** transport is also available for remote/networked
use (e.g. a phone client):

```bash
LOGSEQ_MCP_HTTP_TOKEN=<client-secret> \
  mcp-server-logseq --transport streamable-http --host 0.0.0.0 --port 8000
# MCP endpoint: http://<host>:8000/mcp
```

Env vars: `LOGSEQ_MCP_TRANSPORT`, `LOGSEQ_MCP_HOST`, `LOGSEQ_MCP_PORT`,
`LOGSEQ_MCP_HTTP_TOKEN` (or `--http-token`).

### Authentication

The Streamable HTTP transport **requires** a bearer token: every request must
send `Authorization: Bearer <LOGSEQ_MCP_HTTP_TOKEN>`, or it gets `401`. The
server refuses to start in this mode without a token set. Note this is a
distinct secret from `LOGSEQ_API_TOKEN`:

| Secret | Direction |
| --- | --- |
| `LOGSEQ_API_TOKEN` | this server → Logseq |
| `LOGSEQ_MCP_HTTP_TOKEN` | client (phone) → this server |

> ⚠️ A bearer token over **plain HTTP** is only safe on an already-encrypted
> channel. Don't expose the raw port to the open internet. The easy path for a
> home/headless host is **Tailscale**: install it on the host and the client,
> and reach `http://<host>.<tailnet>.ts.net:8000/mcp` over the encrypted
> tunnel — no domains, nginx, or certificates. (`tailscale serve` can add TLS
> if you want `https://`.)

### App API (REST for the Kvali app)

An optional second listener serves a REST API for a native phone app, with
its own per-device tokens (an MCP token is not valid there, nor a device token
on `/mcp`). Contract and roadmap: [`docs/app-api-v1.md`](docs/app-api-v1.md).
So far: the listener, device tokens, pairing (`kvali pair`, `POST /app/v1/pair`),
`GET /app/v1/meta`, the read endpoints
(`today` with the week plan in its groups, `pages?q=` for page names, `pages/{name}`, `blocks/{uuid}`,
`search`, `tasks` with their project or category) and the owner's
writes (`POST journal`, `POST blocks` — at the end, as a child or next to a block —,
`PATCH blocks/{uuid}`, `DELETE blocks/{uuid}`, `POST blocks/{uuid}/move`,
`PATCH tasks/{uuid}`),
week plans (`plans/sections`, `POST plans`, `POST plans/{uuid}/groups`),
the agents overview (`agents`, `agents/{runtime}/{name}`: each agent's last
worklog line, rhythm and recent lines) and new agents (`POST agents`: the
registry page, filled like the existing ones)
and flashcards (`cards/decks`, `cards/due`, `cards/all`, `POST cards/{uuid}/review`, scheduled
with Logseq's own SM-5), behind the same blacklist as the MCP tools. Writes from
the app and from MCP tools share one lock (within this server process: agents on
their own stdio process are outside it), are read back before the answer, and
are safe to retry; they add no journal lines (`kvali audit` lists them, without
content).

```bash
mcp-server-logseq --transport streamable-http --port 8000 --app-port 8001
# App API: http://127.0.0.1:8001/app/v1 — put an HTTPS front before it (below)
kvali init                    # all of it on this computer, step by step (Quick start)
kvali pair --name "iPhone"    # prints a one-time link + QR for the app (valid 10 min)
kvali pair --name "iPhone" --no-key   # no Tailscale key even with an OAuth client set
kvali devices                 # list
kvali devices revoke <id>     # the token stops working at once; the phone's tailnet node, if any, is removed
kvali devices add "iPhone"    # by hand, for development: prints a device token once
kvali audit                   # the latest writes from the app: device, call, block, status
kvali trash                   # blocks deleted from the app; `kvali trash show ID` prints one back
```

`kvali pair` prints `kvali://pair?v=1&url=…&code=…&key=…` and its QR. The code
is single-use, stored hashed, and the app exchanges it for a device token. The
server's HTTPS address comes from the config (or `--url`):

```toml
[app]
public_url = "https://server.example.ts.net"   # or your own, e.g. https://kvali.example.com
tailscale_tag = "tag:kvali-app"                # default; used only with Tailscale keys
```

#### Reaching the App API from the phone

The app talks HTTPS only, with a certificate the phone trusts: iOS refuses plain
HTTP, and a self-signed certificate works only if you install and trust its CA
on the phone by hand. Two ways:

- **Tailscale.** `tailscale serve --bg --https=443 http://127.0.0.1:8001` on the
  server; `public_url` is its `https://<server>.<tailnet>.ts.net` name. With a
  Tailscale OAuth client (scopes `auth_keys` and `devices:core`, allowed the
  app's tag) in `KVALI_TS_CLIENT_ID` and `KVALI_TS_CLIENT_SECRET`, `key` in the
  link is a one-time, pre-approved auth key tagged for the app: the app becomes
  its own tailnet node, no Tailscale app needed on the phone. `revoke` uses the
  same client to remove that node (only the one with the phone's address and the
  app's tag, and not while another active device was paired from that address);
  without it, remove the node in the admin console. A phone re-pairs from the
  same address only after its old device is revoked. Without the OAuth client
  `kvali pair` refuses a `*.ts.net` URL (most likely the variables are missing
  in that shell); `--no-key` makes a link without a key, for a phone with the
  Tailscale app.
- **Your own HTTPS address.** A reverse proxy or tunnel with a publicly trusted
  certificate (for example Caddy with Let's Encrypt, or a Cloudflare Tunnel)
  forwarding `https://kvali.example.com` to `http://127.0.0.1:8001`; `public_url`
  is that address. No Tailscale variables: `kvali pair` puts no key in the link
  and says so. The App API is then reachable from the internet, guarded by its
  tokens: every call except `POST /app/v1/pair` needs a device token (256 random
  bits); a pairing code is single-use, 128 random bits and lives 10 minutes
  (`--ttl`); a revoked token stops working at once. Every device token is an
  owner token — full read and write of the graph — so revoke a lost phone at
  once. Forward only the App API port — never the MCP port (`8000`) or Logseq's
  own API. A tunnel that ends TLS at its provider (a Cloudflare Tunnel does)
  lets that provider see the traffic, tokens and notes included; a reverse proxy
  on your own machine does not.

Setting only one of the two Tailscale variables is an error, so a typo can't
quietly turn into a link without a key.

Env vars: `LOGSEQ_MCP_APP_PORT` (off when unset), `LOGSEQ_MCP_APP_HOST`
(default `127.0.0.1`), `LOGSEQ_MCP_STATE_DIR` (devices, pairing codes and the
write audit live in `state.sqlite3` there; default `~/.local/state/logseq-mcp`).
The server creates the state file on start; `kvali` uses the same variable and
refuses to run where no state file exists, so it never mints tokens the server
can't see. `kvali` first reads the env file `kvali init` wrote
(`~/.config/logseq-mcp/env`, or `--env-file`) when it exists, so after
`kvali init` it finds the state, the config and an OAuth client added there by
itself; variables already set win.

## Docker

An alternative to `kvali init`'s service, for a host where you run containers
anyway. Build once:

```bash
docker build -t logseq-mcp .
```

Quick try (ephemeral — `--rm` removes the container on stop):

```bash
docker run --rm -p 8000:8000 \
  -e LOGSEQ_API_TOKEN=<logseq-token> \
  -e LOGSEQ_MCP_HTTP_TOKEN=<client-secret> \
  -e TZ=Europe/Moscow \
  logseq-mcp
```

Persistent deploy (e.g. a headless Mac mini) — run once; `--restart` brings it
back after reboots:

```bash
docker run -d --name logseq-mcp --restart unless-stopped -p 8000:8000 \
  -e LOGSEQ_API_TOKEN=<logseq-token> \
  -e LOGSEQ_MCP_HTTP_TOKEN=<client-secret> \
  -e TZ=Europe/Moscow \
  -e LOGSEQ_MCP_CONFIG=/cfg/config.toml \
  -v /path/to/config-dir:/cfg:ro \
  -v "/path/to/your/graph:/graph:ro" \
  logseq-mcp
```

- `-v .../config-dir:/cfg` — folder holding your `config.toml` (+ `queries/`,
  `rules/`); set `files_path = "/graph"` in it to enable file search. Omit both
  the mount and `LOGSEQ_MCP_CONFIG` to run on defaults.
- `-v .../graph:/graph` — your Logseq graph folder (read-only), for file search.
- `-e TZ=<zone>` — local time for audit-log timestamps (image bundles `tzdata`;
  the clock is UTC otherwise).
- App API (optional): add `-e LOGSEQ_MCP_APP_PORT=8001 -e LOGSEQ_MCP_APP_HOST=0.0.0.0
  -p 127.0.0.1:8001:8001 -v /path/to/state-dir:/state`. `0.0.0.0` is inside the
  container only; the host publishes it on `127.0.0.1`. Without the `/state`
  volume, device tokens are lost when the container is recreated. Manage
  devices with `docker exec <container> uv run --no-dev kvali devices`; for
  `kvali pair`, give the container `-e KVALI_TS_CLIENT_ID -e KVALI_TS_CLIENT_SECRET`
  (or pass them to `docker exec -e`).

The container serves Streamable HTTP on port 8000 and talks to a Logseq running
on the **host**. On Docker Desktop (macOS/Windows) the default
`LOGSEQ_API_URL=http://host.docker.internal:12315` already points at the host;
on Linux add `--add-host=host.docker.internal:host-gateway` (or set
`LOGSEQ_API_URL` to the host IP). Make sure Logseq's HTTP API server is running
and listening.

## Tools

All read output is normalized to a flat JSON shape and passed through the
blacklist. A block is hidden if it references a blacklisted page or sits anywhere
under a block that does (Logseq's `:block/path-refs`), however it is fetched: a
page, `read_block`, a search hit, a query row or a `((ref))`. A `datascript_query`
that returns bare values instead of pulled blocks has every string that carries
text from a hidden block replaced with `<excluded value>`. This stops direct reads,
not a caller probing the text one predicate at a time, so keep secrets out of the
graph rather than relying on the blacklist. Reads resolve `((block refs))` non-lossily (the resolved block's
`uuid`/`status` is kept so you can act on it). Results go out as compact JSON, and a
block carries only the fields it has: empty ones are left out, and `raw_content`
appears only when it differs from `text` — on a busy journal that is a third of the
indented, fully-keyed form.

### Find
- **search** — full-text search over block content (`query`, `regex?`, `limit?`,
  `case_sensitive?`, `exclude_journals?`). Uses ripgrep over `files_path` when
  set, else a datascript content match.
- **find_tasks** — task blocks by `markers?`, `tag?`, `under_tag?` (descendant),
  `page?`, `priority?`, `limit?`.
- **list_pages** — page names under a namespace `prefix?` (`depth?` limits levels).
  Discovers a namespace's child pages, which are separate pages a parent's
  `read_page` won't show. Structure only, not block content.
- **custom_query** — run a named query from the config (`name`, `inputs?`); with
  no `name` it lists the configured queries.
- **datascript_query** — run a raw Datalog query (`query`, `inputs?`, `rules?`).

### Guide
- **get_logseq_guide** — returns the authoritative guide for querying/writing this
  graph (verified Datalog gotchas: lowercase names, prefix descendants, marker and
  journal-day types, tags vs refs, read/write scoping). A single source of truth
  co-located with the server, so agents don't re-derive (and mis-derive) behaviour.
  Split by `topic?` so a call costs what the caller needs: the core by default
  (tools, block fields, writing, editing), then `queries`, `tasks`, `worklog`, and
  `setup` — the worklog section for an agent's instructions file (below).

### Read
- **read_page** — a page as a normalized block tree (`page`, `depth?`). A date
  `YYYY-MM-DD` reads that day's journal, whatever the graph's title format; a page
  that does not exist is an error rather than an empty tree.
- **read_block** — a block and its children (`uuid`, `depth?`).

### Write (agent namespace only)
- **write_note** — create/append/replace a page under `agent_write_prefix`
  (`subpath`, `content?`, `mode?`, `properties?`, `blocks?`). `blocks` appends
  whole block trees (`{content, children}`, e.g. a flashcard with its answer) in
  one transaction, read back before success; each top-level block gets a
  persisted `id::`, and its uuid is returned.
- **set_page_properties** — set/remove page properties (`subpath`, `properties`;
  a `null` value removes one).
- **edit_blocks** — replace existing blocks' content (`edits`: a list of `{uuid,
  old_content, new_content}`; one edit is a one-item list). Read-before-write is
  enforced per item: an edit is rejected unless `old_content` matches the block's
  exact current content (`id::` lines aside). Agent namespace only. The edits that
  pass apply and are read back, the rest come back as `rejected` with the reason.
  One audit line per call.

### Tasks
- **create_task** — create a task block in the agent namespace (`title`, `agent`,
  `project?`, `marker?`, `priority?`, `tags?`, `plan_page?`, `blocks_on?`,
  `on_page?`). The only way to create tasks — `write_note` rejects content that
  starts with a task marker.
- **set_task_status** — change only a task's marker (`uuid`, `status`); gated by
  `[tasks].allow_status_change`.
- **add_journal_tasks** — add TODOs the user approved to *their* journal, under an
  existing block (`parent`, `tasks`: each a title or `{title, priority?, page?}` →
  `TODO [#P] [[page]] title`). The parent must be on a journal page and under a tag
  from `[tasks].journal_tags` (`#_study`, `#_work/…`, never `…/archive/…`) — a
  category header or a `((ref))` to a bigger task in the weekly plan. Append-only
  (only `parent` may get an `id::`, see below), one transaction, read back; a task
  already open under the same tag (same text, ignoring case, links and priority)
  is skipped and reported with its uuid.

### Block references keep working after a re-index
In a file graph a block keeps its uuid across a re-index only through an `id::`
line. Logseq's editor writes that line when you make a reference by hand; writes
through its plugin API do not. So every `((uuid))` this server writes — in a
tool's content (`write_note`, `edit_blocks`, `create_task` with `blocks_on`,
journal tasks, worklog notes), in an audit line (`edited block ((…))`, `moved
task ((…))`, `added N tasks under ((…))`), as a worklog task anchor, or from the
app — gives the block it references an `id::` when it has none, with
`upsertBlockProperty`. This writes outside the agent namespace: any block an
agent mentions as `((its uuid))`, or whose status it moves, can get the line in
your own page — the same line Logseq writes when you reference that block by hand.
A page's properties block is left alone, and so is a block hidden by the
blacklist. Best effort, after the write: a failure is logged and never
fails it.

Because that line can appear after an agent read a block, `edit_blocks` ignores
`id::` lines when it matches `old_content` and reads back the edit; Logseq adds the same line when you reference an agent's block by hand.

### Worklog (today's journal; `[worklog].enabled`)
An agent that does work should be able to say so where the rest of the work is
recorded — the journal — in the same shape a human keeps by hand:

```
#_worklog
  #_work/dynamo
    ((6a9eb940-758e-4966-a31d-f91e79c35f42))
      17:50 #_agents/claude/work-scout told how to update
```

- **list_agents** — the two closed sets a note is checked against: `agents`, the
  names it may be signed with, as `<runtime>/<name>` (the pages exactly two levels
  below the agent registry `[worklog].agent_namespace`, default `_agents`, from any
  runtime — a new one, `_agents/codex/...`, needs no config); and `projects`, the
  projects it may be filed under (the direct children of `[worklog].namespace`,
  minus `exclude`).
- **add_journal_note** — append `HH:MM #<agent> <text>` to today's journal under a
  project (`text`, `work`, `agent`, `task?`), nested under a `((ref))` when a task
  is given.
- **get_logseq_guide(topic="setup")** — sets an agent up: the worklog section for
  its instructions file (CLAUDE.md, AGENTS.md: which task to log under, when to move
  its status, what an entry looks like), and the memory hook (`memory`: the steps
  and the hook script; per agent one line, per machine and harness only what is
  missing, a harness change only after the user's yes). Fetched only when the user
  asks — "set yourself up for Logseq" in any session is enough. The template is
  [`worklog_setup.md`](src/mcp_server_logseq/worklog_setup.md).

The signature sits **inline on the note**, not as a grouping level: several agents
logging against one project would otherwise split it into parallel subtrees, each
with its own chronology. Note that the server cannot authenticate the caller — every
session presents the same bearer token — so `agent` is an honesty convention
validated against a list, not an identity. It catches a typo, not a masquerade.

What the list CAN promise is that agents cannot add themselves to it. Two rules
hold that line. The registry lives **outside** the agents' write prefix, so
`write_note` cannot create a page there — the server refuses to start if it is
configured inside. And only pages that **have a file** count: writing
`[[_agents/claude/x]]` in any note makes Logseq create a reference-only page, which
would otherwise be enough to register a name. Registering an agent therefore means
creating its page, by hand, in Logseq.

Every header is reused only while it is still the **last block at its level**: the
`root_block` among the journal's top-level blocks, a project group inside the root,
a task anchor inside its group. A journal is chronological, and a header reused
wherever it stands keeps collecting later notes: a root opened in the morning would
render an evening note above the afternoon lines that preceded it, and with two
agents on two projects a note would join its project's earlier group, above the
other project's later line. Once anything else lands after a header, the next note
opens a fresh one — so the day reads in the order things happened, at the price of
repeated headers when work interleaves.

Like `add_journal_tasks`, it writes outside `agent_write_prefix`, so it trades
path confinement for a narrow contract: **append-only** (the referenced task may
get an `id::` line, see "Block references"), **today's journal only**,
everything it creates lives under a `root_block`, `work` must come from the enum,
`task` must be an existing task block, and **the server stamps the time** (a caller
cannot pass one, so a resumed agent can't log a remembered clock). Text starting
with a task marker is rejected — use `create_task`.

### Memory (`[worklog].enabled`)
Durable knowledge lives on topic pages under `agent_write_prefix` — a page per
feature or important part, its first block a short summary, the rest decisions
with their why; the journal stays for progress. Every write tool takes
`agent=<runtime>/<name>` (`create_task`: `author`): the server stamps
`agent:: [[_agents/<runtime>/<name>]]` on what it writes and names the agent in the
audit line. `write_note(..., pin=true)` pins a page on the agent's own registry
page; at session start a hook (`GET /context/<runtime>/<name>`, same token as
`/mcp`) gives the agent each pinned page's title and first block. The server's MCP
instructions say when to write. Details, the hook script and harness configs:
[docs/memory.md](docs/memory.md).

### Dynamic
- **query_&lt;name&gt;** — each config query with `register_as_tool = true` is
  exposed as its own tool.

## Development

```bash
git clone https://github.com/dailydaniel/logseq-mcp.git
cd logseq-mcp
cp .env.example .env   # fill in LOGSEQ_API_TOKEN
uv sync
uv run mcp-server-logseq
```

Inspect with the MCP Inspector:

```bash
npx @modelcontextprotocol/inspector uv --directory . run mcp-server-logseq
```

## License

MIT
