# App API v1 (REST for the Kvali iOS app)

**Status: design contract, partly implemented** (steps 2–4 of §7 and
pairing from step 5: the listener, device tokens, `kvali devices`, `kvali pair`,
`POST /pair`, `GET /meta`, the read endpoints and the owner's writes; server
0.16.0). It describes the REST layer
next to the MCP endpoint so a native phone app (Kvali) can read and edit the
graph. Implementation lands in small steps, each in its own PR; this file
changes with them.

Nothing here changes the MCP tools. Agents keep using `/mcp` exactly as today.

## 1. Shape

- One Python process, two listeners:
  - **MCP** (`/mcp`) on its current port, shared agent token, unchanged.
  - **REST** (`/app/v1`) on a separate port, per-device tokens.
- Both share the same rules: blacklist, write lock, read-back after writes.
- REST binds to `127.0.0.1` only (`--app-host`; in Docker it listens on
  `0.0.0.0` inside the container and is published on the host's `127.0.0.1`). Clients reach it through
  `tailscale serve` (`https://<host>.<tailnet>.ts.net` on port 443 →
  `http://127.0.0.1:<rest-port>`), so the app needs no ATS exception and the
  port is never exposed directly. The tailnet ACL lets the app's tag reach only
  port 443 on the server, so a phone cannot talk to `/mcp`, and an agent token
  is not valid on REST. Fallback if `serve` is unavailable: plain `http://` by
  MagicDNS name inside the tailnet (WireGuard already encrypts it) with an ATS
  exception for that domain only.
- Backend: any Logseq HTTP API (Logseq desktop today, a headless Logseq later).
  The app never talks to Logseq directly.
- Logseq reports many errors as HTTP 200 with `{"error": "..."}`. REST checks
  that field on every call and maps it to `502 backend_error`.

## 2. Pairing and devices

The app is its own tailnet node (TailscaleKit inside the app, no system VPN).

`kvali pair --name NAME [--platform ios] [--ttl 600] [--url URL] [--no-key]`
(the `kvali` command ships with this package; run it where the server runs):
1. Mints a one-time, pre-approved, non-ephemeral node auth key tagged
   `[app] tailscale_tag` (default `tag:kvali-app`), valid `--ttl` seconds
   (60–3600, default 600), through a Tailscale OAuth client. The client has
   only the scopes it needs (`auth_keys`, `devices:core`) and may use that tag;
   its id and secret come from the environment (`KVALI_TS_CLIENT_ID`,
   `KVALI_TS_CLIENT_SECRET`), never from the repo or config. `--no-key` skips
   this step, for a phone already in the tailnet through the Tailscale app.
2. Creates a one-time pairing code: 128 random bits, valid as long as the key.
   The server stores only its SHA-256, with the device name, platform, expiry
   and, once used, the device it made.
3. Prints on stdout the link and a QR of it:
   `kvali://pair?v=1&url=<server-url>&code=<code>&key=<auth-key>`. Values are
   URL-encoded; `key` is absent with `--no-key`. `url` is the server's address
   alone (`https://<host>.<tailnet>.ts.net`, from `--url` or
   `[app] public_url`); the app adds `/app/v1`. `v` is the link format's
   version. The device name and the expiry (local time) go to stderr.
4. The app shows a confirmation screen (server URL, tailnet name, "Connect").
   Without it, a foreign QR could silently bind the phone to someone else's
   server.
5. The app brings up its node with the key and calls `POST /app/v1/pair`, gets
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
`kvali devices revoke <id>` kills the token at once, then removes the phone's
node from the tailnet when it can: the OAuth client is set and the phone sent
its `tailnet_ip`. It removes only the node that has that address **and** the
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
| 404 | `not_found` | no such page/block, or hidden by the blacklist |
| 409 | `conflict` | `base` or expected marker differs (`current` = the block now); card reviewed elsewhere meanwhile (`current` = the card now) |
| 405 | `method_not_allowed` | known path, wrong method |
| 410 | `pair_code_invalid` | pairing code unknown, expired or used (one answer for all three) |
| 422 | `client_id_reused` | same `client_id`, different content |
| 422 | `unsupported` | e.g. moving the date of a repeating task (`.+1w`) — not in v1 |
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

Card {
  block:   Block                // question = text, answer = children
  page:    string               // the card's page; its namespace is the deck
  state:   { interval: number|null, repeats: int, ease: number,
             next: string|null, last_reviewed: string|null, last_score: int|null }   // the card-* properties
  is_new:  bool                 // never reviewed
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
| `GET /app/v1/meta` | `{api: 1, server: "<version>", timezone, today}` |
| `POST /app/v1/pair` | no token. `{code, platform?, tailnet_ip?}` (≤ 1 KiB) → 201 `{token, device: {id, name, role, platform}}`; 400 `tailnet_ip_taken`, 410, 429 (§2) |

### Read

| Call | Does |
| --- | --- |
| `GET /app/v1/today?date=` | `{date, journal: Page\|null, week_plan: [Task], now: [Task], cards_due: int, resolved}`; `date` defaults to the server's today. `week_plan` and `now` are the blocks with a marker from the configured `week_plan` and `now` queries (`[]` if a query is not configured). `cards_due` counts `#card` blocks due now by Logseq's own rule: never reviewed, an unparseable schedule, or a schedule already past |
| `GET /app/v1/pages/{name}` | a whole Page; the name may contain `/` (namespaces) or be URL-encoded; `YYYY-MM-DD` means that day's journal (400 if not a real date) |
| `GET /app/v1/blocks/{uuid}` | `{block, page, path: [{uuid, text}], resolved}` — the block with children; `path` runs from the top-level ancestor down to the parent |
| `GET /app/v1/search?q=&limit=` | `{hits: [{block, page, journal_day}], resolved}` — `q` (2–200 chars) is plain text, matched case-insensitively against block content; newest journals first, then pages by name; `limit` 1–200, default 50; hits come without children |
| `GET /app/v1/tasks?marker=TODO,DOING&priority=&project=&area=work\|personal` | `{tasks: [Task], resolved}` — all matches at once. Default markers: `TODO,DOING,NOW,LATER,WAITING`. `area=work`: the task, an ancestor or its page references the worklog namespace page (`[worklog].namespace`, default `_work`) or a page under it; `area=personal`: the rest. `project=<slug>`: the same test for `<namespace>/<slug>`. Each task here also carries `area` (`work`\|`personal`) and `project` (the slug, the first one if several; `null` outside work) for grouping. Sorted by priority, then the earliest of scheduled/deadline, then page |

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
| `POST /app/v1/blocks` | `{client_id, content, parent? \| page?}` → 201 / 200. Exactly one of `parent` and `page`. Appended as the last child of `parent` or at the end of `page`. The page must exist (`YYYY-MM-DD` = that day's journal); only `/journal` creates pages |
| `PATCH /app/v1/blocks/{uuid}` | `{base, content}` → 200 or 409. The `:LOGBOOK:` drawer is Logseq's: whatever the request carries, the block keeps its current one |
| `PATCH /app/v1/tasks/{uuid}` | `{expect_marker, marker?, priority?, scheduled?, deadline?}` → 200, 409 or 422. Only the marker is compared, not the whole content — otherwise ticking a task would often 409; `expect_marker: null` means "no marker". At least one field to change. The server rewrites the marker, `[#A]` and date lines and keeps properties, LOGBOOK and the rest; dates go under the title and its properties, where Logseq keeps them, and keep the old stamp's time of day. `null` removes a field. Repeating tasks → 422 `unsupported`, whatever the change; so is a block whose first line is not text (a page's properties block, code, a drawer) or whose date line the server cannot read |

Every write answers with the block as `GET /app/v1/blocks/{uuid}` does:
`{block, page, path, resolved}` — 201 for a new block, 200 for a retry or an
edit. Bodies are checked strictly: an unknown or missing field, a wrong type,
a body over 256 KB or a text over 64 K characters is a 400. An `id::` line in
a text must name the block itself, and a text may not `((ref))` its own block
(Logseq deletes such a ref on save).

Blacklist on writes: the target block, its page and every ancestor; the
insertion point (`parent`, `under`, `page`); and the new text itself — a text
that would reference a hidden page (a link, a tag, a property name or value)
would hide its own block from the app, so it is refused. The check counts
generously (nested links, a tag without trailing punctuation, every
comma-separated value) rather than miss a ref Logseq would make. All of these answer 404 and
write nothing. If Logseq hides the block by the time it is read back (an edit
on the desktop meanwhile), the block stays written and the answer is 404, as a
read would be.

No deletes in v1.

### Agents

| Call | Does |
| --- | --- |
| `GET /app/v1/agents` | `{agents: [{id: "<runtime>/<name>", status, projects, last_note: {date, time, text}\|null, rhythm_minutes, health, lag_minutes, session_url}]}` |
| `GET /app/v1/agents/{runtime}/{name}?days=7` | `{agent, notes: [{date, time, work, task?, text}]}` |

- Registry: the agent pages, as `list_agents` reads them.
- Work lines: journal blocks tagged with the agent's page (written by
  `add_journal_note`).
- **Rhythm is computed, never configured:** the median gap between an agent's
  consecutive work lines over the last 14 days; fewer than 5 lines in 14 days
  → `null`.
- `health`: `ok` — less than 1.5 × rhythm since the last line; `late` — less
  than 3 ×; `silent` — more; `unknown` — no rhythm. Display only; there are no
  push notifications in v1.
- `session_url`: a link that opens the agent's session. It will be written by
  the tool that launches agent sessions (a `session::` property on the agent
  page); format to be decided. `null` until then — the app hides the button.

### Cards

Cards are blocks tagged `#card` anywhere in the graph. Question = block text,
answer = its children. A deck is a page; `deck=` takes a page name and also
matches its namespace children (`deck=cards/lang` covers `cards/lang/words`).
Cloze (`{{cloze …}}`) is not supported in v1.

**A card's state lives only in Logseq**, in the six block properties Logseq's
own review writes: `card-last-interval`, `card-repeats`, `card-ease-factor`,
`card-next-schedule`, `card-last-reviewed`, `card-last-score`. The server and
the app keep no card database. A review in the app looks to Logseq exactly
like a review in Logseq, and the other way round.

**The server computes the schedule with Logseq's own formula.** Logseq's API
has no call to review a card, so the server ports `next-interval` (SM-5) from
Logseq's `src/main/frontend/extensions/srs.cljs` one to one:
- the same ease factor update and the same optimal-factor matrix — Logseq
  keeps it per graph in `logseq/srs-of-matrix.edn`; the server reads it through
  the Logseq API (`:file/content`);
- the same `:srs/learning-fraction` and `:srs/initial-interval` settings from
  `config.edn`;
- the same output: interval in days with two decimals, times as UTC ISO-8601
  with milliseconds, next schedule = review time + interval × 24 h.

Porting traps, each pinned by a test against values Logseq itself wrote
(same inputs → the same six properties):
- the interval is computed from the matrix **after** this review's update; the
  server applies the update in memory even though it never writes the file;
- plain doubles in the same order of operations as the JS; rounding is
  `Math.round` (half up), not Python's `round`;
- **matrix lookup.** The code looks the matrix up with the unrounded ease
  factor (e.g. 2.22 + 0.1 = 2.3200000000000003) while the stored keys are
  rounded, which by the code should miss and fall back. Intervals written by
  Logseq in a real graph, however, match a *hit* (an interval equal to
  `M[2][2.32] × M[1][2.32]`, not the fallback `2.32 × 4`). Unexplained so far
  (a different Logseq build or client is possible). The golden tests and one
  controlled review with a recorded before-state decide: the server reproduces
  what Logseq actually writes;
- numbers are written the JS way: `4`, not `4.0`; `-1` on forgotten; the ease
  factor is unchanged when the score is below 3;
- the string `"nil"` (written by Logseq's card reset) reads as empty;
- Logseq stores whole-number property values as numbers and fractional ones as
  strings (`3`, `"2.24"`); read both.

| Call | Does |
| --- | --- |
| `GET /app/v1/cards/decks` | `{decks: [{name, total, due, new}]}` — one entry per page that has cards; the app groups namespaces |
| `GET /app/v1/cards/due?deck=&limit=` | `{cards: [Card]}` — due as in Logseq: new cards and cards whose `card-next-schedule` has passed, sorted by `card-next-schedule` with new cards (no schedule) first, as Logseq's code sorts |
| `POST /app/v1/cards/{uuid}/review` | `{score: 1\|3\|5, reviewed_at, seen_last_reviewed}` → `{card}` |

- **Three grades, as in Logseq:** 1 = forgotten, 3 = hard, 5 = remembered.
- `reviewed_at` is when the button was pressed, sent by the app. The server
  computes from it, not from arrival time, so reviews work offline: the app
  prefetches due cards, queues the grades and sends them later with the same
  result. A `reviewed_at` more than 5 minutes in the future → 400.
- `seen_last_reviewed` is the card's `card-last-reviewed` as the app saw it
  (`null` for a new card). A mismatch means the card was reviewed elsewhere
  meanwhile (e.g. in Logseq while the phone was offline) → 409 with the
  current card, and the queued review is dropped. Without this check the card
  would be scored twice.
- The queue is sent one write at a time, in `reviewed_at` order. The app does
  not show a card again while a review of it is still queued: it cannot know
  the next schedule, the server computes it.
- Retries: if `card-last-reviewed` already equals `reviewed_at` → 200, no
  write. **This check runs before the `seen_last_reviewed` check**, or every
  retry of an applied review would get 409. Times are compared as instants,
  not strings (Swift's default ISO-8601 has no milliseconds); the server
  canonicalises to Logseq's `2026-01-02T03:04:05.678Z` form before writing.
- One block write, under the global write lock, with read-back: the server
  changes only the `card-*` lines and keeps the rest (as Logseq does). A card
  that was never reviewed has no such lines yet; the server inserts them where
  Logseq's `insert-properties` would — tested on multi-line blocks.
- **Forgotten (1):** after scoring, Logseq's button also sets the next schedule
  to tomorrow 00:00 local time. The server uses 00:00 of the day after
  `reviewed_at`, in the server's time zone — not "tomorrow" from arrival time,
  or a late replay would differ. A forgotten card is not repeated within the
  current session.
- **The matrix is read-only in v1.** Logseq keeps it in memory, saves it when
  a review session ends and overwrites the whole file, so a server-side write
  would just be lost. The cost: inside a Logseq session each answer nudges the
  matrix (about ±3.5% per cell), while the server always starts from the file.
  Intervals from the app may differ by a few percent from what Logseq would
  give; the matrix learns only from reviews done in Logseq.
- Open: whether the matrix's `:file/content` refreshes on the server's Logseq
  after a review elsewhere and a sync. If not, the server reads the file from
  disk (read-only).

### Not in v1

Deletes, push notifications (APNs), ETags and cursors, habits, chat.

## 7. Implementation steps

Each step is its own PR with tests:

1. This contract.
2. REST listener on its own port (`127.0.0.1`), device tokens and roles in
   SQLite, `kvali devices`.
3. Read endpoints.
4. Writes: lock, read-back, blacklist on writes, idempotency.
5. `kvali pair` and `POST /pair` (done), agents overview, cards.
