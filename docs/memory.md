# Agent memory

Agents forget everything between sessions, and what one agent learned never
reaches another. Memory here is ordinary pages of the graph, written through the
same tools as everything else, plus two small mechanisms: a **pin** list per
agent and a **context** the agent gets when a session starts. It works with any
harness that can run a command at session start or read MCP server instructions:
Claude Code, Codex, OpenCode, Pi, DeepSeek Harness.

Needs `[worklog]` enabled: its agent registry (`_agents/<runtime>/<name>`) is who
may sign and pin.

## The model

- **The journal is progress, memory is what stays true.** The worklog
  (`add_journal_note`) says what an agent did and when. Memory says how something
  works, why X was chosen over Y, what the user corrected or prefers, where things
  live. Status and progress never go to memory.
- **A topic page per feature or important part**, under the agents' write
  prefix, with subpages for its parts: `byAgent/acme/models`,
  `byAgent/acme/models/ranker v2`. The **first block** is a short summary — it is
  the line agents get at session start, so it is kept current. The other blocks
  are decisions and details, one each, with the why.
- **Signatures.** Every write tool takes `agent=<runtime>/<name>` (`create_task`:
  `author`, since its `agent` is the executor). The server checks it against the
  registry, stamps `agent:: [[_agents/<runtime>/<name>]]` on the top-level blocks
  it writes (an edit re-signs the block), and names the agent in the journal's
  audit line: `09:15 [[_agents/claude/x]] wrote [[byAgent/…]]`. The server cannot
  authenticate a caller (one bearer token for all), so a signature tells readers
  whose words a block holds; it is not an identity. During rollout signing is
  optional: an unsigned write works and its answer says how to sign.
- **Pins.** Every page linked in the body of an agent's registry page is pinned
  for it. The owner links pages there by hand, any number. An agent pins with
  `write_note(subpath, agent=…, pin=true)`: the server appends a block holding only
  `[[page]]` and the agent's signature to the agent's **own** registry page — the
  one write it makes in the registry. `[memory].max_pins` (default 10) caps an
  agent's own pins (the error lists them); `pin=false` removes the agent's own pin;
  the owner's links are the owner's to remove. The registry page's properties
  block is never touched.

## Getting it to the agent

Two channels, both from the server:

1. **Server instructions** (MCP `initialize`): the same short text for every
   agent — when to write memory, how pages are shaped, how to sign and pin, how to
   look at other agents' work. Its first line stands alone, since some clients
   (Pi) show only that and Codex weighs the first 512 characters. `[memory].notes`
   appends deployment rules that do not belong in this repository;
   `[memory].shared_page` names a page of notes for all agents (added to only after
   the user says yes).
2. **`GET /context/<runtime>/<name>?event=start|compact|precompact`** on the MCP
   port, behind the same bearer token: who the agent is, then the shared page
   (`[memory].shared_page`, for every agent, no pin needed) and every pinned page as
   `[[title]]: first block`, with the names of its direct subpages, within
   `[memory].context_chars` (default 6000). `compact` adds "save the decisions the
   summary holds"; `precompact` returns an instruction for the compaction summary.
   404 for an unregistered agent, 503 when Logseq does not answer.

When an agent writes memory is the hard part. Besides the instructions, the
answer to `set_task_status(…, "DONE")` carries one line asking whether a decision
or correction should be kept, and the `compact` context asks to save what the
summary holds. A worklog note under a DONE or CANCELED task is refused: the agent
asks which task the work belongs to.

## The hook

[`memory-hook`](../src/mcp_server_logseq/memory-hook) is one POSIX script for
every harness, served whole by `get_logseq_guide(topic="setup")` together with the
install steps — so a session told "set yourself up" installs it, in any harness: `memory-hook start|compact|precompact` prints the context and
never fails the session (2 s timeout, nothing printed on any error). It finds the
agent in `$LOGSEQ_AGENT`, else by the working directory in
`~/.config/logseq-memory/agents` (`<dir> <runtime>/<name>` per line, longest
prefix wins — environment variables do not reach every harness's hooks); the
server URL and token come from the environment or files next to that map. The
second argument is the harness's runtime (`memory-hook start codex`): only lines
of that runtime count, so one folder can hold a Claude Code agent and a Codex
agent. Without it any line counts (older installs).

Claude Code (`~/.claude/settings.json`; hooks run once the folder is trusted):

```json
{"hooks": {
  "SessionStart": [
    {"matcher": "startup|resume|clear", "hooks": [{"type": "command", "command": "~/bin/memory-hook start claude", "timeout": 5}]},
    {"matcher": "compact", "hooks": [{"type": "command", "command": "~/bin/memory-hook compact claude", "timeout": 5}]}],
  "PreCompact": [{"hooks": [{"type": "command", "command": "~/bin/memory-hook precompact claude", "timeout": 5}]}]}}
```

Codex (`~/.codex/config.toml`; trust each hook once in `/hooks`). Checked with
Codex 0.179: hooks run in the session's folder, through a shell (`~` and `$HOME`
expand), and `SessionStart` output reaches the model as a developer message:

```toml
[[hooks.SessionStart]]
matcher = "startup|resume|clear"
[[hooks.SessionStart.hooks]]
type = "command"
command = "~/bin/memory-hook start codex"
timeout = 5

[[hooks.SessionStart]]
matcher = "^compact$"
[[hooks.SessionStart.hooks]]
type = "command"
command = "~/bin/memory-hook compact codex"
timeout = 5
```

OpenCode (a plugin's `context` and `compaction` hooks), Pi (an extension on
`session_start` / `session_compact`) and DeepSeek Harness (its Claude Code hooks
bridge, start only) call the same URL; a harness with no hooks gets the server
instructions alone.
