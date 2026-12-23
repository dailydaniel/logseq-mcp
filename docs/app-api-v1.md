# App API v1 (REST for the Kvali iOS app)

**Status: design contract, implemented** (steps 2–5 of §7: the listener,
device tokens, `kvali devices`, `kvali pair`, `POST /pair`, `GET /meta`, the
read endpoints, the owner's writes, flashcards, week plans, the agents
overview and new agents, the app's config, the default plan; server 0.27.0). It
describes the REST layer next to the MCP endpoint so a native phone app
(Kvali) can read and edit the graph. Implementation lands in small steps, each
in its own PR; this file changes with them.

Nothing here changes the MCP tools. Agents keep using `/mcp` exactly as today.

## 1. Shape

- One Python process, two listeners:
  - **MCP** (`/mcp`) on its current port, shared agent token, unchanged.
  - **REST** (`/app/v1`) on a separate port, per-device tokens.
- Both share the same rules: blacklist, write lock, read-back after writes.
- REST binds to `127.0.0.1` only (`--app-host`; in Docker it listens on
  `0.0.0.0` inside the container and is published on the host's `127.0.0.1`).
  Clients reach it through an HTTPS front with a publicly trusted certificate,
  so the app needs no ATS exception and the port is never exposed directly.
  Either:
  - **Tailscale:** `tailscale serve` (`https://<host>.<tailnet>.ts.net` on
    port 443 → `http://127.0.0.1:<rest-port>`). The tailnet ACL lets the app's
    tag reach only port 443 on the server, so a phone cannot talk to `/mcp`.
  - **The owner's own address:** a reverse proxy or tunnel
    (`https://kvali.example.com` → `http://127.0.0.1:<rest-port>`). Only the
    REST port goes through it, never `/mcp` or Logseq's API. REST is then on the
    internet, guarded by its tokens: every call except `POST /app/v1/pair`
    needs a device token (§2), and every device is an `owner` (§3). A tunnel
    that ends TLS at its provider lets the provider see the traffic.

  An agent token is not valid on REST either way.
- Backend: any Logseq HTTP API (Logseq desktop today, a headless Logseq later).
  The app never talks to Logseq directly.
- Logseq reports many errors as HTTP 200 with `{"error": "..."}`. REST checks
  that field on every call and maps it to `502 backend_error`.

## 2. Pairing and devices

With a Tailscale key in the link the app is its own tailnet node (TailscaleKit
inside the app, no system VPN); without one it reaches `url` by itself (the
owner's own HTTPS address, or the Tailscale app on the phone).

`kvali init` (README, Quick start) sets the server up and ends with a pairing
like the one below: without an OAuth client it pairs with `--no-key`, a
`*.ts.net` address included, and says the phone needs the Tailscale app.

`kvali pair --name NAME [--platform ios] [--ttl 600] [--url URL] [--no-key]`
(the `kvali` command ships with this package; run it where the server runs):
1. Mints a one-time, pre-approved, non-ephemeral node auth key tagged
   `[app] tailscale_tag` (default `tag:kvali-app`), valid `--ttl` seconds
   (60–3600, default 600), through a Tailscale OAuth client. The client has
   only the scopes it needs (`auth_keys`, `devices:core`) and may use that tag;
   its id and secret come from the environment (`KVALI_TS_CLIENT_ID`,
   `KVALI_TS_CLIENT_SECRET`), never from the repo or config. Without the client
   (neither variable set) there is no key and the command says so on stderr,
   except for a `*.ts.net` URL: that is refused (exit 1, nothing stored) as a
   likely shell without the variables. `--no-key` skips the key in every case,
   for a phone with the Tailscale app or an address of its own. Only one of the
   two variables set is an error (exit 1, nothing stored).
2. Creates a one-time pairing code: 128 random bits, valid as long as the key.
   The server stores only its SHA-256, with the device name, platform, expiry
   and, once used, the device it made.
3. Prints on stdout the link and a QR of it:
   `kvali://pair?v=1&url=<server-url>&code=<code>&key=<auth-key>`. Values are
   URL-encoded; `key` is absent when there is none (step 1). `url` is the
   server's HTTPS address alone (`https://<host>.<tailnet>.ts.net` or
   `https://kvali.example.com`, from `--url` or `[app] public_url`); the app
   adds `/app/v1`. `v` is the link format's
   version. The device name and the expiry (local time) go to stderr.
4. The app shows a confirmation screen (the server's host, "Connect").
   Without it, a foreign QR could silently bind the phone to someone else's
   server.
5. The app brings up its node with the key, if there is one, and calls
   `POST /app/v1/pair`, gets
   a device token and stores it in the Keychain (this device only, available
   after first unlock — background Siri intents need it).
6. A paired app refuses a new QR until the user disconnects it in settings.

Both secrets in the QR are single-use and short-lived.

**`POST /app/v1/pair`** is the only call without a device token (only `POST`:
any other method on that path still needs one). Body
`{code, platform?, tailnet_ip?}`, at most 1 KiB, checked like every body
(unknown fields, wrong types, too large → 400). A valid code — known, unused,
not expired — creates an `owner` device named as in `kvali pair` and marks the
code used, in one transaction (two exchanges of one code cannot both win) →
`201 {token, device: {id, name, role, platform}}`. `platform` overrides the
one given to `kvali pair`. `tailnet_ip` is the phone's tailnet address
(IPv4 or IPv6; anything else is a 400); the server keeps it so revoke can
remove the node. An address an active (not revoked) device was paired from is
refused with `400 tailnet_ip_taken` and the code stays unused: revoke the old
device first. An unknown, expired or used code all answer the same
`410 pair_code_invalid`. The code is checked first, so a valid one always
works; after 10 failed exchanges within 10 minutes, further failed ones answer
`429 rate_limited` (with `Retry-After`) instead of 410 until the oldest of
those 10 is 10 minutes old (429s do not count). This does not slow guessing
(the 128-bit code is what makes guessing hopeless); it marks a flood, and a
flood cannot lock the owner out. The count lives in the server process's
memory; a restart clears it.

Revocation is server-side only: `kvali devices` lists devices,
`kvali devices revoke <id>` kills the token at once. For a phone that joined
the tailnet with a key it then removes the phone's node when it can: the OAuth
client is set and the phone sent its `tailnet_ip` (a device paired without a
key, or added by hand, has no node, and the command says nothing more). It removes only the node that has that address **and** the
app's tag, and nothing if several match. It leaves the node alone if another
active device was paired from the same address (the phone was re-paired), so
revoking an old device never cuts off the new one. Otherwise, or when
Tailscale fails (the token stays revoked; the command says so and exits 1),
the node is removed by hand in the admin console. There is no revoke endpoint: a stolen
phone must not be able to revoke the other devices.

`kvali devices add <name>` mints a token by hand, for development and manual
setups. It prints the token once, alone on stdout.

## 3. Roles

| Role | Credentials | Can |
| --- | --- | --- |
| `owner` (the owner's app) | device token, REST port | read everything except the blacklist; write as the owner: journal, new blocks, block edits, task fields, card reviews |
| `agent` | shared MCP token, MCP port | unchanged |

- One token per device. The server stores only its SHA-256 hash plus id, name,
  role, created, last seen, revoked.
- **Owner writes go straight into the graph**, as if typed in Logseq, and sync
  like any other edit. REST writes add **no** lines to the journal (the
  `[audit_log]` journal lines stay for agent writes only). The server keeps a
  technical audit in its own SQLite database: device, time, endpoint, block
  uuid and HTTP status — no content. `kvali audit` lists it. The audit table
  is added without a schema bump, so an older server still opens the file.
- **Blacklist on writes.** Agents are fenced by their write namespace; the
  owner role has no such fence, so every REST write first checks the target
  block's page, the insertion point (`parent`, `under`) and blacklist
  "contamination" through path refs — with the same code reads use. Hidden
  things answer **404**, not 403 (403 would reveal they exist).
- Write responses (`{block}`, `current` in a 409) go through the same filter.
- Server state (devices, pairing codes, audit) is a SQLite file
  (`state.sqlite3`, owner-only) in its own writable directory
  (`LOGSEQ_MCP_STATE_DIR`), separate from the read-only config. Tokens are
  `kvali_` + 256 random bits.

## 4. Common rules

- JSON, UTF-8. Dates `YYYY-MM-DD`, times `HH:MM`. Dates and times the server
  computes (`today`, card schedules) use the server's time zone (`TZ`). Dates
  and times the app sends (journal `date`/`time`) are the owner's wall clock
  and are taken as is. Card properties keep Logseq's own format (§6).
- `Authorization: Bearer <device token>` on every call except `POST /pair`.
  The token is checked before routing: without one, every other request answers 401,
  so a stranger cannot map the API.
- **One write at a time.** A single lock covers all writes (REST and the MCP
  write tools), from the first check to the read-back. After writing, the
  server waits for Logseq to settle (1.5 s), reads the block back through the
  read filter and compares it with what it wrote. A write that did not land
  answers `502 backend_error` ("retry it") and is safe to retry; one that
  Logseq saved with other text answers 502 too ("re-read it": a retry would
  only meet 422 or 409). Rapid single writes on a live graph have been seen to
  lose blocks, which is why writes wait and read back (`writes.py`). The app
  sends its queue one write at a time. The lock lives in the server process:
  an agent running its own stdio `logseq-mcp` is outside it, so in a
  deployment with the App API every agent uses the one Streamable HTTP server.
- **Retries never duplicate.**
  - New block: `client_id` *is* the future block's UUID (any UUID; the server
    lowercases it — Swift's `uuidString` is upper case). The server creates
    the block with that uuid (`customUUID`, written as `id::`) and answers
    201. If a block with that uuid already exists: same content → 200 with it;
    different → 422. A dropped connection between write and response can no
    longer create a second block.
  - Edit: if the block already equals the requested content → 200, no write.
    This check comes before the `base` and marker checks, or a retry of an
    applied edit would get 409.
  - So an offline queue can create a block and edit it right away: the uuid is
    known in advance.
- **"The same content"** (retries, `base`, the read-back) ignores what Logseq
  manages itself: hidden properties (`id::`, `collapsed::` and the rest of
  Logseq's hidden built-ins, which `updateBlock` keeps whatever the new text
  says) and the `:LOGBOOK:` drawer (time tracking adds CLOCK lines when a
  marker changes; only a closed drawer counts — a `:LOGBOOK:` line with no
  `:END:` is the owner's text). Property and date lines compare as sets: on
  save Logseq moves them (`id::` up, `SCHEDULED` below the properties). Other
  lines are compared in order, without trailing spaces. So an edit that only
  touches a hidden property is a no-op, as it would be in Logseq.
- **Editing an existing block** takes `base`: the raw block content (`content`,
  not `text`) as the app last saw it, compared as above — so an `id::` Logseq
  appended meanwhile (someone linked the block) is not a conflict. Mismatch →
  409 with the current block.
- **Errors:** `{"error": {"code": "...", "message": "...", "current": {...}?}}`

| HTTP | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | invalid fields |
| 400 | `tailnet_ip_taken` | pairing: an active device was paired from that tailnet address (§2) |
| 401 | `unauthorized` | missing, unknown or revoked token |
| 404 | `not_found` | no such page/block, or hidden by the blacklist; a review of a block that is not a card |
| 409 | `conflict` | `base` or expected marker differs (`current` = the block now); card reviewed elsewhere meanwhile (`current` = the card now) |
| 405 | `method_not_allowed` | known path, wrong method |
| 410 | `pair_code_invalid` | pairing code unknown, expired or used (one answer for all three) |
| 422 | `client_id_reused` | same `client_id`, different content |
| 422 | `hidden_ref` | (0.31) the new text links to a page hidden from the app (a link, a tag, a property name or value): its block would vanish at once. Was a 404 before 0.31 |
| 422 | `unsupported` | e.g. moving the date of a repeating task (`.+1w`), or a first review of a card whose first line is not text — not in v1 |
| 429 | `rate_limited` | too many failed pairing attempts (§2) |
| 500 | `internal_error` | a server bug; details only in the server log |
| 502 | `backend_error` | Logseq returned an error |
| 503 | `backend_down` | Logseq is unreachable |

## 5. Types

Every field is always present: empty is `null` or `[]`. Unlike the MCP output
(which drops empty fields to save tokens), these are stable types for Swift
`Codable`.

```
Block {
  uuid:       string
  content:    string            // raw, as in the file: marker, priority, properties, dates
  text:       string            // for display: without marker, priority, properties, dates, LOGBOOK;
                                //   ((uuid)) refs stay in it — render them from `resolved`
  marker:     "TODO"|"DOING"|"NOW"|"LATER"|"WAITING"|"DONE"|"CANCELED"|... | null
  priority:   "A"|"B"|"C" | null  // right after the marker, or leading the block
  scheduled:  "YYYY-MM-DD" | null
  deadline:   "YYYY-MM-DD" | null
  repeats:    bool              // the date has a repeater (.+1w etc.)
  refs:       { pages: [string], tags: [string], blocks: [uuid] }
  properties: { string: string }  // the content's `key:: value` lines as written, without `id`;
                                  //   `::` needs a space or line end after it; code fences ignored
  redacted:   bool              // hidden by the blacklist: text = "<excluded block>",
                                //   content = "", no refs, properties or children
  children:   [Block]
}

Page {
  name:        string           // as in Logseq, original case
  journal_day: "YYYY-MM-DD" | null
  properties:  { string: string }  // the page's first (properties-only) block;
  blocks:      [Block]           //   that block itself is not in `blocks`
  resolved:    { uuid: { text, marker, page } }   // to render ((refs)); hidden ones are left out
}

Task = Block + { page: string, journal_day: "YYYY-MM-DD" | null }   // no children

Plan {                          // a week plan as written: groups of tasks, in page order
  uuid:        string           // the block tagged #_week_plan
  text:        string
  page:        string
  journal_day: "YYYY-MM-DD" | null
  items:       [PlanItem]       // tasks right under the plan, outside any group
  groups:      [{ uuid, text, tags: [string], items: [PlanItem] }]   // `#_work/dynamo`, `#_study`
}
PlanItem { uuid: string,        // the line in the plan
           task: Task }         // that line itself, or the task its lone ((ref)) points to

Card {
  block:   Block                // question = text (the #card tag stays in it), answer = children
  page:    string               // the card's page = its deck
  state:   { interval: number|null,      // card-last-interval in days (-1 after "forgotten")
             repeats: int,               // card-repeats, 0 if none
             ease: number,               // card-ease-factor, 2.5 if none
             next: string|null,          // card-next-schedule as written (UTC ISO-8601), null if none or unreadable
             last_reviewed: string|null, // card-last-reviewed as written; send it back as seen_last_reviewed
             last_score: int|null }      // card-last-score: 1, 3 or 5
  is_new:  bool                 // never reviewed (repeats < 1)
}
```

`scheduled`, `deadline` and `repeats` are parsed by the App API only; the MCP
output is unchanged.

Every response that carries blocks also carries
`resolved: { uuid: { text, marker, page } }` for their `((refs))`, followed
`[read].resolve_depth` levels deep (a Page keeps its own). Hidden or missing
refs are left out; the app shows a placeholder for them.

## 6. Endpoints

### Service

| Call | Does |
| --- | --- |
| `GET /app/v1/meta` | `{api: 1, server: "<version>", timezone, today, config}` — `config` (0.25) below |
| `POST /app/v1/pair` | no token. `{code, platform?, tailnet_ip?}` (≤ 1 KiB) → 201 `{token, device: {id, name, role, platform}}`; 400 `tailnet_ip_taken`, 410, 429 (§2) |

### Read

| Call | Does |
| --- | --- |
| `GET /app/v1/today?date=` | `{date, journal: Page\|null, week_plan: [Task], plans: [Plan], now: [Task], soon?: [Task], cards_due: int, resolved}`; `date` defaults to the server's today. `week_plan` and `now` are the blocks with a marker from the configured `week_plan` and `now` queries (`week_plan` is `[]` if its query is not configured). **The default plan (0.27):** without the `now` query, `now` is the open tasks marked `DOING` or `NOW` (by priority, then date); without the `week_plan` query, `soon` is sent — open tasks other than those, first the ones scheduled or due within `[plans].soon_days` (7) days or overdue, earliest first, then undated ones written on a journal page of the last `soon_days` days, newest day first; never a task already in `now`. Both are counted from `date`. At most 50: past that the oldest overdue tasks are left out first, and up to 15 written ones always stay. Undated tasks kept on other pages are not "soon" (the Tasks tab has them). Tasks of the default plan come from the same list as `GET /tasks`, so they also carry `area`, `project` and `category`. With the `week_plan` query there is no `soon` key, and `/today` is as before 0.27. `plans` is the latest week plan as written (0.18), only when the `week_plan` query is configured: the newest journal days (up to 4) with a block tagged `#_week_plan` are tried in turn and the first with a plan that has tasks wins, so a later mere mention of the tag does not hide the plan. The day is read like any page, behind the blacklist; each block tagged `#_week_plan` (not inside another one) is a plan, its children are groups or tasks (a plan line that is itself a task is its own item, with its subtasks), a group's items are its descendants that are tasks or only a `((ref))` to a visible task elsewhere (nested groups flatten into the top one). Plain notes, hidden tasks, empty groups and empty plans are left out; `[]` if none. `cards_due` counts `#card` blocks due now by Logseq's own rule: never reviewed, an unparseable schedule, or a schedule already past |
| `GET /app/v1/pages?q=&limit=` | `{pages: [{name, journal_day}]}` (0.19) — pages whose name contains `q` (1–200 chars, plain text, case-insensitive), for completing a `[[link]]`: the name itself first, then names that start with `q`, then names with a word or namespace part that does, then the rest; within each, pages before journals, shorter names first. Hidden pages are left out; `limit` 1–100, default 20 |
| `GET /app/v1/pages/{name}` | a whole Page; the name may contain `/` (namespaces) or be URL-encoded; `YYYY-MM-DD` means that day's journal (400 if not a real date) |
| `GET /app/v1/blocks/{uuid}` | `{block, page, path: [{uuid, text}], resolved}` — the block with children; `path` runs from the top-level ancestor down to the parent |
| `GET /app/v1/search?q=&limit=` | `{hits: [{block, page, journal_day}], resolved}` — `q` (2–200 chars) is plain text, matched case-insensitively against block content; newest journals first, then pages by name; `limit` 1–200, default 50; hits come without children |
| `GET /app/v1/tasks?marker=TODO,DOING&priority=&project=&area=work\|personal` | `{tasks: [Task], resolved}` — all matches at once. Default markers: `TODO,DOING,NOW,LATER,WAITING`. `area=work`: the task, an ancestor or its page references the worklog namespace page (`[worklog].namespace`, default `_work`) or a page under it; `area=personal`: the rest. `project=<slug>`: the same test for `<namespace>/<slug>`. Each task here also carries `area` (`work`\|`personal`), `project` (the slug, the first one if several; `null` outside work) and, outside work, `category` (0.18: the alphabetically first `_<name>` page among the task's path refs (its tags, its ancestors' and its page) — `#_study`, `#_life/health` → `study`, `life` — leaving out the worklog namespace, the agents' namespace, the worklog root tag and `_week_plan`; `null` if none, and for work tasks) for grouping. Sorted by priority, then the earliest of scheduled/deadline, then page |

Blacklist on reads: a hidden page, or a block that is tainted (it, an ancestor
or its page references a blacklisted page), answers **404** when asked for
directly; inside a page such blocks are placeholders (`redacted: true`); in
lists (tasks, hits, query results) they are left out. A Logseq error answer
anywhere — including the blacklist's own queries — fails the call with 502
rather than returning less.

No ETags or cursors in v1: an ETag would only save bandwidth — every read
still asks Logseq about each blacklisted page and each ref — and `find_tasks`
already fetches everything and filters afterwards.

### Write (role `owner`)

| Call | Body → response |
| --- | --- |
| `POST /app/v1/journal` | `{client_id, date, time, text, under?}` → 201 / 200. The app always sends date and time, so a note taken offline at 23:59 lands on its own day. The block is `HH:MM text`, as the owner writes timed notes; a text that starts with a task marker is written as is (`TODO buy milk` — Logseq reads a marker only at the very start). Missing journal page → the server creates it and checks `journal-day`. `under` must be a block in that same journal (400 if it is elsewhere); the note becomes its last child |
| `POST /app/v1/blocks` | `{client_id, content, parent? \| after? \| before?, page?, time?}` → 201 / 200. The place: the last child of `parent`, the end of `page`, or (0.30) right `after` / `before` a block, on that block's level (nothing goes before a page's properties block, nor under it: 422 `unsupported`). At most one of `parent`, `after`, `before`; with one of them, `page` (0.30) is where the block goes instead when that block is gone or hidden by now — a note queued offline next to a block deleted meanwhile still lands. The page must exist (`YYYY-MM-DD` = that day's journal); only `/journal` creates pages. `time` (0.30, `HH:MM`) writes the text as `/journal` does (`HH:MM text`, a task as is). A block next to another is read back right there, else 502 |
| `DELETE /app/v1/blocks/{uuid}` | (0.30) `{base, descendants, digest, refs_ok?}` → 200 `{deleted, descendants}`. The block goes with everything nested in it. Only what the app showed: `base` is its text, `descendants` the number of blocks nested in it at any depth, and `digest` the SHA-256 (hex) of it all as `GET /blocks/{uuid}` gave it — for the block and each nested block in reading order, `depth:uuid:<UTF-8 byte length of content>:content` and a newline (the block's depth is 0) — else 409 `conflict` with `current`. Before it goes, the server keeps it (`kvali trash`: list, and print one back as Logseq text to paste). Other blocks that refer to it (or to a block nested in it) by `((uuid))` → 409 `referenced` with `count`, unless `refs_ok: true`. A nested block hidden from the app → 422 `hidden_blocks` (delete it in Logseq); a page's properties block → 422 `unsupported`. A block already gone → 404: the app takes that as done |
| `POST /app/v1/blocks/{uuid}/move` | (0.30) `{parent? \| after? \| before?}` → 200 with the block. Moves it with everything nested in it, within its page only (400 otherwise, and into itself): the last child of `parent`, or right `after` / `before` a block on that block's level. Logseq's own move: the uuids stay, so references stay intact. Already there → 200 without a write (a retry); not where asked after the move → 502 (nothing is lost; re-read the page) |
| `PATCH /app/v1/blocks/{uuid}` | `{base, content}` → 200 or 409. The `:LOGBOOK:` drawer is Logseq's: whatever the request carries, the block keeps its current one |
| `PATCH /app/v1/tasks/{uuid}` | `{expect_marker, marker?, priority?, scheduled?, deadline?}` → 200, 409 or 422. Only the marker is compared, not the whole content — otherwise ticking a task would often 409; `expect_marker: null` means "no marker". At least one field to change. The server rewrites the marker, `[#A]` and date lines and keeps properties, LOGBOOK and the rest; dates go under the title and its properties, where Logseq keeps them, and keep the old stamp's time of day. `null` removes a field. Repeating tasks → 422 `unsupported`, whatever the change; so is a block whose first line is not text (a page's properties block, code, a drawer) or whose date line the server cannot read |

Every write answers with the block as `GET /app/v1/blocks/{uuid}` does:
`{block, page, path, resolved}` — 201 for a new block, 200 for a retry or an
edit. Bodies are checked strictly: an unknown or missing field, a wrong type,
a body over 256 KB or a text over 64 K characters is a 400. An `id::` line in
a text must name the block itself, and a text may not `((ref))` its own block
(Logseq deletes such a ref on save).

Block references (0.19): after a `POST /journal`, `POST /blocks` or `PATCH
/blocks` (and on its retry), every block the new text references as
`((uuid))` that the app may see and that has no `id::` yet gets one, as
Logseq's own editor does when a reference is made by hand — through the plugin
API Logseq does not, and the block would get a new uuid on a re-index, breaking
the reference. Hidden and missing blocks and a page's properties block are left
alone. This is best effort: a failure is logged and the write still answers as
written; a retry of the write tries again.

Blacklist on writes: the target block, its page and every ancestor; the
insertion point (`parent`, `under`, `page`, `after`, `before`; for a move, the
block and its target); and the new text itself — a text
that would reference a hidden page (a link, a tag, a property name or value)
would hide its own block from the app, so it is refused. The check counts
generously (nested links, a tag without trailing punctuation, every
comma-separated value) rather than miss a ref Logseq would make. A hidden target
or insertion point answers 404; such a text answers 422 `hidden_ref` (0.31; a
404 before), so the app can tell the owner why. Neither writes anything. When
both apply, a new block or note checks its text first (422), an edit its block
first (404). If Logseq hides the block by the time it is read back (an edit
on the desktop meanwhile), the block stays written and the answer is 404, as a
read would be.

Deletes and moves (0.30) are not queued by the app: it sends them online only,
since a block may have changed meanwhile (`base`, `descendants`). New blocks
next to another (`after`, `before`) are queued like any create: their place is
named by a block the app knows, and their own uuid is the app's `client_id`.

`config` (0.25) is what the app takes from the server's config file instead of
its own literals, so one app fits graphs organised differently. Every value
defaults to what the server did before 0.25; an older server sends none, and the
app then uses the same defaults.

```
{ tabs: ["today", "tasks", "cards", "agents", "search"],  // [app].tabs: the sections that are on
  features: { plans: bool,    // the `week_plan` query is configured: /today has plans, /plans works
              now: bool,      // the `now` query is configured (else /today's now is DOING/NOW, 0.27)
              worklog: bool,  // [worklog].enabled
              soon: bool },   // 0.27: no week plan, /today sends `soon` (the default plan)
  work:   { namespace: "_work", archive: ["archive"], exclude: [] },  // [worklog]
  agents: { namespace: "_agents", write_prefix: "byAgent" },          // [worklog], [write]
  plans:  { tag: "_week_plan", section_prefix: "_", soon_days: 7 },  // [plans]
  tasks:  { category_prefix: "_" },                                   // [tasks]
  cards:  { deck_root: "byAgent/cards" } }                            // [cards], or <write_prefix>/cards
```

The plan tag, the title of a new plan (`[plans].title`, `plan for week {d}/{mm}/{yy}`
by default, then `#<tag>`) and the section prefix are the server's own rules too:
`/today`, `/plans/sections` and the plan writes follow them. Personal tasks'
`category` follows `[tasks].category_prefix`. Prefixes are made of what a `#tag`
is made of (letters, digits, `_`, `.`, `-`); the config is refused at start
otherwise.

### Week plans (0.20)

The owner builds the week's plan in the app the way plans are written by hand
(and read by `/today`): a journal block `plan for week D/MM/YY #_week_plan`,
under it one group per section (`#_work/dynamo`, `#_study`), and under a group
its tasks — a line that is only `((ref))` to a task kept elsewhere, or a new
task `TODO [#P] text`. The app only adds: nothing that exists is edited, moved
or removed.

| Call | Body → response |
| --- | --- |
| `GET /app/v1/plans/sections` | `{sections: [{name, used, last_used}]}` — the pages a plan may group by: every visible page whose name starts with `_`, except the meta tags and the pages under them (`_week_plan`, the agents' registry `[worklog].agent_namespace`, the worklog root tag). `used` counts the visible plan lines (groups, as a rule) whose text links or tags it — not its namespace children's — and `last_used` is the newest such plan's day (`null` if never). Most recently used first, then most used, then by name |
| `POST /app/v1/plans` | `{id, date, groups: [Group]}` → 201 / 200 `{plan: Plan, resolved}`. A new plan at the end of `date`'s journal (created if missing), titled after that day. `id` is the plan block's uuid, minted by the app like a `client_id`. 409 if the day already has a week plan (`current`: its block) — add to it instead; a task line tagged `#_week_plan` does not count, it takes no groups |
| `POST /app/v1/plans/{uuid}/groups` | `{groups: [Group]}` → 200 `{plan, resolved}`. A group whose section the plan already has gets its items at that group's end; any other group goes at the plan's end. `{uuid}` must be a block tagged `#_week_plan` that is not itself a task (400) |

```
Group = { section: string,  // a name from /plans/sections; written as `#section` (`#[[…]]` if needed)
          id: uuid,         // the new group block's uuid; unused when the plan has that section
          items: [Item] }   // 1–100; a name a tag word cannot hold is written `#[[…]]`
Item  = { id: uuid, ref: uuid }                                   // a line `((ref))`: a visible task
      | { id: uuid, text: string, priority?: "A"|"B"|"C"|null }   // a new task `TODO [#P] text`
```

- **Checked before anything is written** (a bad request writes nothing): 1–30
  groups, each section once; a section is an existing `_…` page that is not a
  meta tag (400), and not hidden (404); a `ref` is a visible task — a block with
  a marker (missing or hidden: 404; not a task: 400); a `text` is one line
  without a marker of its own (the server writes `TODO`), and a text that would
  reference a hidden page is a 422 `hidden_ref` (0.31; a 404 before), as for other writes; a leading `[#A]` goes
  in `priority` (400). Every new block needs its own id (400), and an id that
  another block already has is a 422 `client_id_reused` — all before the first
  write.
- **Idempotent through the ids.** On a retry, a block whose id already exists
  under the same parent with the same text is skipped; elsewhere or with other
  text → 422 `client_id_reused`. So a plan cut short by a lost connection is
  finished by sending the same request again. A `POST /plans` whose plan block
  exists answers 200 and writes what is missing. A resend with a changed body is
  not refused: what is new in it is added, like `POST /plans/{uuid}/groups`.
- **No duplicate tasks in a group:** a `ref` to a task the group already holds
  (as a `((ref))` line or as the task itself), or sent twice, is skipped.
- **Read back:** every new block must be under its parent afterwards, or the
  answer is a 502 "retry it" (safe, see above). Each referenced task gets a
  persisted `id::`, as after any write.
- The answer is the plan as `/today` reads it (`plans`), from a fresh read.

### Agents (0.21; new agents 0.22)

What each agent is and what it wrote, and a new agent's registry page. Nothing
here runs, stops or steers agents.

| Call | Does |
| --- | --- |
| `GET /app/v1/agents` | `{agents: [Agent], resolved}` — every registered agent, the latest writer first, agents with no line last (then by id). `resolved` covers the `((refs))` in the last notes |
| `GET /app/v1/agents/{runtime}/{name}?days=7` | `{agent: Agent, notes: [Note], resolved}` — one agent and its lines of the last `days` days (1–31, default 7; today counts as one), newest first. 404 for an unknown or hidden agent; the id is matched case-insensitively |
| `POST /app/v1/agents` | body `{runtime, name, tags: [page name], status?, sources?}` → 201 `{agent: Agent}` (0.22, below) |

`Agent` = `{id: "<runtime>/<name>", status, projects: [slug], tags: [page],
sources, last_note: {uuid, date, time, work, text}|null, rhythm_minutes,
notes_7d}`.
`Note` = `{uuid, date, time, work, task: {uuid, text}|null, text}`.

- **Registry:** the agent pages, as `list_agents` reads them — exactly
  `<runtime>/<name>` below `[worklog].agent_namespace` (default `_agents`),
  with a file, minus `agent_exclude`. A blacklisted agent page is no agent.
  `status` is the page's `status::` (`null` if empty or if it names a hidden
  page); `projects` are the worklog projects its `tags::` name (`_work/acme` →
  `acme`), then the other projects it logged to in the days read, newest first
  (`[worklog].exclude` applies to both). `tags` (0.22) are the page names its
  `tags::` holds, as written, once each, hidden pages left out; `sources` (0.22)
  is its `sources::` as one line of text, `null` if empty or if it names a
  hidden page. `status` and `sources` are read from the page's first,
  properties block as written (Logseq's parsed value of `sources:: see [[X]]`
  is only `X`), or from the page property when there is no such block.
- **Lines:** journal blocks signed the way `add_journal_note` writes them —
  `HH:MM #_agents/<runtime>/<name> text` (or `#[[…]]`), under the project group
  `#_work/<slug>` and, for a task, a `((task))` anchor. A line written by hand
  in that shape counts the same; a block that only mentions an agent does not.
  `text` is the line without the time and the signature; `work` is the slug of
  the enclosing project group (`null` outside one); `task` is the anchor's
  task, `null` when the anchor's block is hidden or gone. Hidden lines
  (blacklisted page, tainted block) are left out.
- `last_note` is the newest line: from the last 14 days, else from older days
  with a timed line referencing the agent, newest first (a few days at a time,
  a bounded number of reads — a day may hold only a mention or a hidden line),
  so an agent quiet for weeks still shows its last word. Lines in the same
  minute keep their order in the graph.
- **Rhythm is computed, never configured:** the median gap, in minutes,
  between the agent's consecutive lines over the last 14 days (today
  included), at least 1; fewer than 5 lines → `null`. `notes_7d` counts the lines of the
  last 7 days.
- Days are journal days in the server's zone, like `today`.
- Not here (dropped 2026-12-20): a health verdict and a link that opens the
  agent's session.

#### A new agent (0.22)

`POST /app/v1/agents` makes the registry page `_agents/<runtime>/<name>` the way
the owner's own agent pages look — one block of page properties:

```
page_type:: #_Object
tags:: [[_work/acme]], [[Acme/api]]
sources::
status:: active
```

through Logseq's `createPage` with those properties (they land on the page
itself and in its first block, so the registry and `list_agents` read them
without a re-index; a tag is written `[[name]]`, which Logseq reads like
`#name`). Until the graph is re-indexed (or read afresh, as a synced copy
is), Logseq keeps those values on the page as sent, so its own "pages tagged
with" views and `page-property` queries may not list the new agent yet; the
registry, the overview and the MCP tools do. The app's "start from an existing agent" is the app copying that
agent's `tags`, `status` and `sources` into the request.

- `runtime`, `name`: `^[a-z0-9][a-z0-9._-]{0,63}$`, else 400 `bad_name`; so is a
  runtime in `[worklog].agent_exclude`.
- `tags`: up to 30 page names (no `[`, `]`, `,` or line break), each an existing
  page — 400 `unknown_page` if not, 404 if hidden; written with the page's own
  name, once each.
- `status`: one word (letters, digits, `_`, `-`), at most 40 characters,
  default `active`. `sources`: one line, at most 500 characters, default empty;
  a link to a hidden page in it is a 422 `hidden_ref` (0.31; a 404 before); text from a hidden block in
  `sources` or `status` is a 404 (all checked before anything is written).
- A blacklisted page name is a 404.
- **The page exists:** a registered agent with the same tags, status and
  sources → 200 `{agent}` (a resend). Another registered agent, or an agent
  page not registered yet with other properties → 409
  `{error: {code: "agent_exists", message}, agent: Agent|null}`. A page that is
  only referenced (a link, a signed line; no agent properties) → 409 with code
  `page_referenced` and `agent: null`: Logseq's `createPage` would leave it as
  it is, so it has to be filled in Logseq or another name chosen.
- **Read back:** the answer waits until the registry holds the page (Logseq
  writes a new page's file within about a second, and the registry only counts
  pages with a file) and its tags, status and sources are as sent; otherwise
  502 "retry it", which is safe (see above). The wait is outside the write
  lock: other writes go on meanwhile.
- Audited as `POST /agents` (no block uuid).

### Cards

Cards are blocks tagged `#card` anywhere in the graph — every block that
references the `card` page (`#card`, `[[card]]`, `tags:: card`), as Logseq's
own query has it. Question = block text, answer = its children. A card's deck
is its page; namespace pages are separate decks (`cards/lang` and
`cards/lang/words`), the app groups them by prefix. Cloze (`{{cloze …}}`) is
not supported in v1. Hidden cards (blacklisted page, tainted block) are left
out of every list and count, and answer 404 to a review; hidden children of a
card are placeholders, as in a page.

**A card's state lives only in Logseq**, in the six block properties Logseq's
own review writes: `card-last-interval`, `card-repeats`, `card-ease-factor`,
`card-next-schedule`, `card-last-reviewed`, `card-last-score`. The server and
the app keep no card database. A review in the app looks to Logseq exactly
like a review in Logseq, and the other way round.

**The server computes the schedule with Logseq's own formula.** Logseq's API
has no call to review a card, so the server ports `next-interval` (SM-5) from
Logseq's `src/main/frontend/extensions/srs.cljs` (0.10.x) one to one
(`rest/srs.py`):
- the same ease factor update and the same optimal-factor matrix — Logseq
  keeps it per graph in `logseq/srs-of-matrix.edn`; the server reads it through
  the Logseq API (`:file/content`) on every review, never writes it, and starts
  from an empty matrix (Logseq's start) if the file is absent;
- the same `:srs/learning-fraction` (0.5) and `:srs/initial-interval` (4)
  settings from `config.edn` (commented-out lines ignored; defaults when
  missing or out of range);
- the same output: interval in days with two decimals, times as UTC ISO-8601
  with milliseconds.

Porting traps, each pinned by a test (`tests/test_rest_cards.py`); the rules
were checked against what Logseq wrote in a real graph:
- the interval is computed from the matrix **after** this review's update; the
  server applies the update in memory even though it never writes the file;
- plain doubles in the same order of operations as the JS; rounding is
  `Math.round` (half up), not Python's `round`;
- **matrix lookup** with the ease factor rounded to two decimals, like the
  stored keys. In the JS the key is the unrounded float (2.22 + 0.1 =
  2.3200000000000003), which by the code should miss and fall back, yet the
  intervals Logseq wrote in a real graph match the *hit*
  (`M[2][2.32] × M[1][2.32]`, not `2.32 × 4`); the server reproduces what
  Logseq actually writes;
- **next schedule = review time + ⌊24 × interval⌋ hours.** cljs-time adds the
  hours with `setUTCHours`, which drops the fraction: an interval of 4.2 days
  is 100 hours, not 100.8. Logseq's own schedules in a real graph show exactly
  this;
- numbers are written the JS way: `4`, not `4.0`; `-1` on forgotten; the ease
  factor is unchanged when the score is below 3;
- the string `"nil"` (written by Logseq's card reset) reads as empty;
- Logseq stores whole-number property values as numbers and fractional ones as
  strings (`3`, `"2.24"`); read both.

| Call | Does |
| --- | --- |
| `GET /app/v1/cards/decks` | `{decks: [{name, total, due, new}]}` — one entry per page that has visible cards, sorted by name (case-insensitive). `due` = due now, new cards included; `new` = never reviewed |
| `GET /app/v1/cards/due?deck=&limit=` | `{cards: [Card], resolved}` — the cards to study now. `deck` (optional) is a page name and also matches its namespace children (`deck=cards/lang` covers `cards/lang/words`, not `cards/language`; case and a trailing `/` do not matter). `limit` 1–100, default 20 |
| `GET /app/v1/cards/all?deck=&limit=&offset=` | (0.31) `{cards: [Card], total, resolved}` — every visible card of `deck` whatever its schedule, to look through without studying: `deck` matches as in `cards/due`; without it, the cards of every deck (0.32; 400 on 0.31); ordered by page, then the page's outline. `limit` 1–500, default 200, from `offset` (default 0); `total` is the count of all of them. Cards whose own text links to a hidden page are left out and not counted; hidden answers are redacted as everywhere |
| `POST /app/v1/cards/{uuid}/review` | `{score: 1\|3\|5, reviewed_at, seen_last_reviewed}` → 200 `{card, resolved}`; 400, 404, 409, 422, 502 |

**Due** is Logseq's rule (`query-scheduled`): never reviewed (`card-repeats`
missing or below 1), no readable `card-next-schedule`, or that schedule already
past. **The order is the owner's study order**, as the Cards workflow has run
it so far — not Logseq's (which sorts by schedule with new cards first):
1. forgotten cards (`card-last-score` 1), by schedule;
2. reviews, by schedule (earliest first);
3. new cards, by page name and then in outline order (new words come in the
   order they were written).

The server does not shuffle: the order is deterministic, `limit` takes the
first ones, and the app shuffles what it got for the session.

**Review.** Body checked strictly like every write (unknown or missing field,
wrong type → 400): `score` is the JSON integer 1, 3 or 5; `reviewed_at` is an
ISO-8601 time **with an offset** (`2026-01-02T20:59:00+09:00` or `…Z`);
`seen_last_reviewed` is `null` or a time.
- **Three grades, as in Logseq:** 1 = forgotten, 3 = hard, 5 = remembered.
- `reviewed_at` is when the button was pressed, sent by the app. The server
  computes from it, not from arrival time, so reviews work offline: the app
  prefetches due cards, queues the grades and sends them later with the same
  result. A `reviewed_at` more than 5 minutes in the future, or before 2000,
  → 400.
- `seen_last_reviewed` is the card's `state.last_reviewed` as the app saw it
  (`null` for a new card). A mismatch means the card was reviewed elsewhere
  meanwhile (e.g. in Logseq while the phone was offline) → 409 with
  `current` = the card now, and the queued review is dropped. Without this
  check the card would be scored twice.
- The queue is sent one write at a time, in `reviewed_at` order. The app does
  not show a card again while a review of it is still queued: it cannot know
  the next schedule, the server computes it.
- Retries: if `card-last-reviewed` already equals `reviewed_at` → 200 with the
  card, no write. **This check runs before the `seen_last_reviewed` check**,
  or every retry of an applied review would get 409. Times are compared as
  instants to the millisecond, not as strings (Swift's default ISO-8601 has no
  milliseconds); the server canonicalises to Logseq's
  `2026-01-02T03:04:05.678Z` form before writing.
- One block write, under the global write lock, with read-back (a write that
  did not land → 502, safe to retry): the server rewrites only the six
  `card-*` lines and keeps every other line byte for byte — the text, other
  properties, `id::`, the LOGBOOK; children are not touched. An existing
  `card-*` line is rewritten where it stands. A card that was never reviewed
  has no such lines yet; they go where Logseq's `insert-property` puts them:
  after the property lines under the block's first line, or right under that
  line — also in a block of several lines. A card whose first line is code, a
  drawer or a date and that has no `card-*` lines yet → 422 `unsupported`.
- Blacklist and existence: a hidden card, a missing block, or a block that is
  not a card → 404, nothing written.
- **Forgotten (1):** after scoring, Logseq's button also sets the next schedule
  to tomorrow 00:00 local time. The server uses 00:00 of the day after
  `reviewed_at`, in the server's time zone (`TZ`, as `GET /meta` reports it) —
  not "tomorrow" from arrival time, or a late replay would differ. A forgotten
  card is not repeated within the current session.
- The review is noted in the technical audit as `POST /cards/review`.

```
POST /app/v1/cards/00000000-0000-4000-8000-000000000101/review
{"score": 5, "reviewed_at": "2026-01-02T20:59:00+09:00", "seen_last_reviewed": null}

200 {"card": {"block": {"uuid": "…0101", "content": "uno #card\ncard-last-interval:: 4.2\n…",
                        "text": "uno #card", …, "children": [{"text": "one", …}]},
              "page": "cards/lang/words",
              "state": {"interval": 4.2, "repeats": 1, "ease": 2.6,
                        "next": "2026-01-06T15:59:00.000Z",
                        "last_reviewed": "2026-01-02T11:59:00.000Z", "last_score": 5},
              "is_new": false},
     "resolved": {}}
```

- **The matrix is read-only in v1.** Logseq keeps it in memory, saves it when
  a review session ends and overwrites the whole file, so a server-side write
  would just be lost. The cost: inside a Logseq session each answer nudges the
  matrix (about ±3.5% per cell), while the server always starts from the file.
  Intervals from the app may differ by a few percent from what Logseq would
  give; the matrix learns only from reviews done in Logseq.
- Open: whether the matrix's `:file/content` refreshes on the server's Logseq
  after a review elsewhere and a sync (it is present there). If not, the
  server reads the file from disk (read-only).

### Not in v1

Push notifications (APNs), ETags and cursors, habits, chat. (Deletes came in 0.30: one block at a time, online, as above.)

## 7. Implementation steps

Each step is its own PR with tests:

1. This contract.
2. REST listener on its own port (`127.0.0.1`), device tokens and roles in
   SQLite, `kvali devices`.
3. Read endpoints.
4. Writes: lock, read-back, blacklist on writes, idempotency.
5. `kvali pair` and `POST /pair` (done), cards (done), agents overview (done).
