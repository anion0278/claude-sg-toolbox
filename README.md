# claude-sg-toolbox — a Claude Code plugin marketplace

Stefan's personal [Claude Code](https://claude.com/claude-code) **plugin marketplace** — a
toolbox of handy utility plugins. Right now it ships one plugin, **`quota`**, which tells
you how much Claude usage you have left
(5-hour, 7-day, and per-model weekly windows) — straight from your terminal, for free.

## Install (for friends — two commands)

In any Claude Code session:

```text
/plugin marketplace add anion0278/claude-sg-toolbox
/plugin install quota@claude-sg-toolbox
```

That's it. Now just ask Claude things like **"how much quota do I have left?"** or
**"am I close to the 5h limit?"** and the `quota` skill runs automatically.

> To remove it later: `/plugin uninstall quota@claude-sg-toolbox`.

## What the `quota` plugin does

It reads `GET https://api.anthropic.com/api/oauth/usage` — the same **free** metadata
endpoint Claude Code's own `/usage` uses (zero tokens, no model call). Example output:

```text
Claude usage quota  (source: free /api/oauth/usage)
        5h:  81.0% used |  19.0% left | warning  | resets 2026-06-28 20:49:59
        7d:  17.0% used |  83.0% left | normal   | resets 2026-07-05 05:59:59
 7d Sonnet:  20.0% used |  80.0% left | normal   | resets 2026-07-05 06:00:00
```

- **Primary path is free.** If that endpoint is unavailable, it falls back to a tiny
  billed Haiku request to read rate-limit headers — and **loudly warns** when it does, so
  a billed call is never silent.
- **Auth:** uses your existing Claude.ai OAuth token in `~/.claude/.credentials.json`
  (no API key needed). If it says the token expired, open Claude Code once to refresh it.

## Requirements

- Claude Code, signed in with a Claude.ai (Max/Pro) account.
- `bash`, `curl`, and `python` available on `PATH` (standard on macOS/Linux; on Windows
  the Git Bash that ships with Git works).

## Repo layout

```text
.claude-plugin/marketplace.json     # marketplace manifest (lists the plugins)
plugins/quota/
  .claude-plugin/plugin.json        # plugin manifest
  skills/quota/SKILL.md             # when to trigger + how to run
  skills/quota/check_quota.sh       # the actual quota reader
```

## License

MIT — see [LICENSE](LICENSE).
