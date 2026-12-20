## Memory hook — this agent gets its pinned pages when a session starts

Per agent:
1. In `~/.config/logseq-memory/agents` (create the folder and the file if
   missing), one line `<folder> <runtime>/<name>`, where `<folder>` is exactly what
   `pwd -P` prints in your working folder. If a line for that folder is there,
   replace it — one line per folder; leave the other lines alone.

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
