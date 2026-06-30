---
name: quota
description: >
  Read how much Claude usage quota is left — the rolling 5-hour window, the 7-day window,
  and per-model weekly windows — for a Claude.ai subscription (Max/Pro) session. Use
  whenever the user asks "how much quota / limit is left", "am I close to the 5h cap",
  "when does my limit reset", "how much usage have I burned", or similar. Primary path is
  FREE (a metadata GET, zero tokens); only falls back to a tiny billed request if that fails.
---

# Read remaining Claude quota

There is **no local file** caching the quota — it lives server-side. This skill reads it
via a free account-metadata endpoint, and only falls back to a billed request if that
endpoint is unavailable.

## How to run

Run the helper script (uses the Bash tool). It lives next to this skill, so reference it
through the plugin root:

```bash
bash "${CLAUDE_PLUGIN_ROOT}/skills/quota/check_quota.sh"
```

(If `CLAUDE_PLUGIN_ROOT` is unset because you copied the skill in manually, run the script
by its path on disk instead.)

It prints all active windows, e.g.:

```
Claude usage quota  (source: free /api/oauth/usage)
        5h:  81.0% used |  19.0% left | warning  | resets 2026-06-28 20:49:59
        7d:  17.0% used |  83.0% left | normal   | resets 2026-07-05 05:59:59
 7d Sonnet:  20.0% used |  80.0% left | normal   | resets 2026-07-05 06:00:00
```

Reset times are shown in **local** time. Then report the numbers to the user in plain
language. Lead with the **5h** window (the one users usually mean) and its reset time;
mention 7d / per-model only if relevant or asked. The `severity` column (`normal` /
`warning` / etc.) is a useful "are we close?" signal.

## How it works / key facts

- **Primary (free):** `GET https://api.anthropic.com/api/oauth/usage` — a pure metadata
  read, **zero tokens, no model call**. This is the same endpoint Claude Code's own
  `/usage` uses. Returns `five_hour`, `seven_day`, `seven_day_sonnet`, `seven_day_opus`,
  a `limits[]` array with `severity`/`resets_at`, and a `spend` block (extra credits).
  Utilization is already a percent (e.g. `81.0` = 81%); `resets_at` is ISO-8601 UTC.
- **Fallback (paid):** if the free endpoint returns non-200 or unparseable JSON, the
  script does the old trick — a `claude-haiku-4-5` request with `max_tokens:1` and parses
  the `anthropic-ratelimit-unified-*` response headers. **The fallback prints a loud
  `!! WARNING` to stderr** so it's always obvious when the free path failed and a billed
  request was made. If you see that warning, relay it to the user.
- Auth: the Claude.ai OAuth access token in `~/.claude/.credentials.json`
  (`claudeAiOauth.accessToken`) + header `anthropic-beta: oauth-2025-04-20`. Not an API key.
- `--ssl-no-revoke` is required on some Windows machines (schannel can't reach the cert
  revocation endpoint); it is harmless elsewhere.
- The OAuth token expires (`expiresAt` in the same file). Claude Code refreshes it
  automatically while running; if the script reports a 401/expired token, tell the user
  to open Claude Code once to refresh, then retry.

## Endpoint reference

`GET /api/oauth/usage` (primary) — notable fields:

| Field | Meaning |
|---|---|
| `five_hour.utilization` / `.resets_at` | 5h window percent used + reset time |
| `seven_day.utilization` / `.resets_at` | weekly (all-model) percent + reset |
| `seven_day_sonnet` / `seven_day_opus` | per-model weekly windows (may be null) |
| `limits[].severity` | `normal` / `warning` / … per window |
| `limits[].is_active` | whether that window is currently the binding one |
| `spend.enabled` / `.used.amount_minor` / `.percent` | extra purchased credits |

Fallback headers (only if the paid path runs): `anthropic-ratelimit-unified-{5h,7d}-{utilization,reset,status}`
and `...-representative-claim` (which window is binding).

## Why a skill, not a subagent

This is a deterministic script — no reasoning to offload. A subagent would add cold-start
context cost for zero benefit. The primary path is free; the fallback self-announces when
it has to spend.
