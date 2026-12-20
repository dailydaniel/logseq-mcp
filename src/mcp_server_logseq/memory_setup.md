## Memory hook — this agent gets its pinned pages when a session starts

Per agent, always:
1. Add one line to `~/.config/logseq-memory/agents` (create the folder and the
   file if missing): `<absolute path of your working folder> <runtime>/<name>`.
   The longest matching folder wins; leave the other lines alone.

Per machine and harness, once — check first, don't redo what is there:
2. `~/bin/memory-hook` exists and is executable; otherwise write `hook_script`
   there (`chmod 755`).
3. `~/.config/logseq-memory/url` holds this server's base URL: the URL of this
   MCP server in your MCP config, without the trailing `/mcp`.
4. `~/.config/logseq-memory/token` (mode 600) holds the bearer token this MCP
   connection uses. Never print it or put it in the chat; if you cannot copy it
   from the MCP config without showing it, ask the user to create the file.
5. Your harness runs the hook. This changes how every session of that harness
   starts: show the user the change and make it only after their yes.
   - Claude Code — merge into `hooks` of `~/.claude/settings.json`, keeping every
     hook already there:
     `"SessionStart": [{"matcher": "startup|resume|clear", "hooks": [{"type": "command", "command": "\"$HOME/bin/memory-hook\" start", "timeout": 5}]}, {"matcher": "compact", "hooks": [{"type": "command", "command": "\"$HOME/bin/memory-hook\" compact", "timeout": 5}]}]`
     and `"PreCompact": [{"hooks": [{"type": "command", "command": "\"$HOME/bin/memory-hook\" precompact", "timeout": 5}]}]`.
   - Codex — in `~/.codex/config.toml`, two `[[hooks.SessionStart]]` entries:
     matcher `startup|resume|clear` running `~/bin/memory-hook start`, and
     matcher `^compact$` running `~/bin/memory-hook compact` (timeout 5). The
     user then trusts them once in `/hooks`.
   - Other harnesses (OpenCode, Pi, DeepSeek Harness): docs/memory.md in
     dailydaniel/logseq-mcp. Without a hook, the server instructions still apply.
6. Test: `~/bin/memory-hook start`, run in your working folder, prints
   `Logseq memory — you are <runtime>/<name>`. Nothing printed: the line, the URL
   or the token is wrong.
