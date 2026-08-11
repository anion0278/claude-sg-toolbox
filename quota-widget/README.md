# Claude Quota Widget

A tiny always-on-top, draggable desktop panel showing your Claude (Max/Pro) usage
windows — 5-hour, 7-day, and per-model weekly — with live countdowns to each reset.

Data comes from `GET https://api.anthropic.com/api/oauth/usage`, a **free** metadata
read (zero tokens, no model call — the same endpoint Claude Code's `/usage` uses).

### Why it refreshes slowly (every ~10 min)

That endpoint is **aggressively and opaquely rate-limited** by Anthropic — a known
Claude Code issue (#30930 / #31021 / #31637). Polling it often (30–300 s) trips a
**sticky HTTP 429** that can persist for 30+ minutes no matter how long you then wait,
and it ships no usable `Retry-After`. So this widget polls **rarely** (10 min base,
backing off to 30 min on 429) to stay out of the penalty box. The reset countdowns
tick locally every second, so the panel still feels live between fetches; hit `⟳`
for an on-demand refresh. If you see `⚠ rate-limited (429) · stale`, the last known
values stay on screen and it keeps retrying with backoff.

## Run it

- Double-click **`Start Quota Widget.vbs`** (no console window), or
- Double-click `quota_widget.pyw`, or
- From a shell: `pythonw quota_widget.pyw`

## Use

- **Move:** drag the title bar (or any row). Position is saved on every move.
- **Refresh now:** click `⟳`.
- **Close:** click `✕` (it remembers its position in `widget_pos.json`).

By default it shows **5h** and **7d all**. The **7d Opus** row is hidden (usually `n/a`
on Max plans — no separate Opus weekly bucket). To show it:

```
pythonw quota_widget.pyw --opus
```

(Edit the shortcut / `Start Quota Widget.vbs` to add `--opus` if you want it always on.)

Bar colors: green < 70 %, orange 70–90 % or `warning` severity, red ≥ 90 %.

## Auto-start at login

Press `Win+R`, type `shell:startup`, Enter, then drop a shortcut to
`Start Quota Widget.vbs` into that folder.

## Notes

- **Auth renews itself.** It uses the OAuth token in `~/.claude/.credentials.json`, and
  when that token expires it exchanges the stored refresh token for a new one on its
  own — no need to open Claude Code. Because Anthropic **rotates the refresh token on
  every use**, the new pair is written straight back to `.credentials.json` (atomically,
  under a lock, keeping every other key such as `mcpOAuth`, with a `.bak` alongside);
  skipping that write would leave Claude Code holding a dead token. If Claude Code
  happens to renew first, the widget just picks up the new token from the file and
  never calls the token endpoint at all. Only a rejected *refresh* token asks you to
  sign in again (`claude`); being offline or rate-limited is reported as a temporary
  ⚠ and retried with backoff.
- **Always on top** is enforced against Windows, not merely requested: the widget
  re-asserts `HWND_TOPMOST` (without stealing focus) every few seconds, because another
  app going topmost later would otherwise sit above it while its own flag still looked
  set. Exclusive-fullscreen games/video still win — nothing can outrank those.
- TLS verification is relaxed automatically if this machine's CA trips strict
  checks (same reason the shell tools need `--ssl-no-revoke`).
