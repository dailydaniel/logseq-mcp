## Memory hook — this agent gets its pinned pages when a session starts

Per agent:
1. In `~/.config/logseq-memory/agents` (create the folder and the file if
   missing), one line `<folder> <runtime>/<name>`, where `<folder>` is exactly what
   `pwd -P` prints in your working folder. If a line for that folder and the same
   runtime is there, replace it — one line per folder and runtime (a folder can
   hold a `claude/…` and a `codex/…` line); leave the other lines alone.

Per machine and harness, once — check first, don't redo what is there:
2. `~/bin/memory-hook` exists and is executable; otherwise write `hook_script`
   there (`chmod 755`).
3. `~/.config/logseq-memory/url` holds this server's base URL: the URL of this
   MCP server in your MCP config, without the trailing `/mcp`.
4. `~/.config/logseq-memory/token` (mode 600) holds the bearer token this MCP
   connection uses. Never print it, and never read a config file that holds it
   with a tool that shows the content: copy it with one command that prints
   nothing — for Claude Code's user config, for example,
   `umask 077; python3 -c 'import json,os;h=json.load(open(os.path.expanduser("~/.claude.json")))["mcpServers"]["<server>"]["headers"]["Authorization"];open(os.path.expanduser("~/.config/logseq-memory/token"),"w").write(h.split()[-1]+"\n")'`.
   If you can't do that unseen, ask the user to create the file.
5. Your harness runs the hook. This changes how every session of that harness
   starts: show the user the change and make it only after their yes.
   Each hook passes its runtime as the second argument, so it picks only its
   own line of a shared folder. Memory hooks run synchronously (never `async`):
   the context must be there before the first request.
   - Claude Code — merge into `hooks` of `~/.claude/settings.json`, keeping every
     hook already there:
     `"SessionStart": [{"matcher": "startup|resume|clear", "hooks": [{"type": "command", "command": "\"$HOME/bin/memory-hook\" start claude", "timeout": 5}]}, {"matcher": "compact", "hooks": [{"type": "command", "command": "\"$HOME/bin/memory-hook\" compact claude", "timeout": 5}]}]`
     and `"PreCompact": [{"hooks": [{"type": "command", "command": "\"$HOME/bin/memory-hook\" precompact claude", "timeout": 5}]}]`.
   - Codex — append to `~/.codex/config.toml` (keep everything already there;
     after the last top-level key, as these are tables):
     ```toml
     [[hooks.SessionStart]]
     matcher = "startup|resume|clear"
     [[hooks.SessionStart.hooks]]
     type = "command"
     command = "\"$HOME/bin/memory-hook\" start codex"
     timeout = 5

     [[hooks.SessionStart]]
     matcher = "^compact$"
     [[hooks.SessionStart.hooks]]
     type = "command"
     command = "\"$HOME/bin/memory-hook\" compact codex"
     timeout = 5
     ```
     The user then trusts them once (`/hooks`); until then Codex skips them.
     Codex runs hooks in the session's folder and adds their output to the
     context as a developer message.
   - Other harnesses (OpenCode, Pi, DeepSeek Harness): docs/memory.md in
     dailydaniel/logseq-mcp. Without a hook, the server instructions still apply.
6. Test: `~/bin/memory-hook start <runtime>`, run in your working folder, prints
   `Logseq memory — you are <runtime>/<name>`. Nothing printed: the line, the URL
   or the token is wrong.
