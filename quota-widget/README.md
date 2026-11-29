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

By default it shows **5h** and **7d all**, plus **7d Fable**: Fable has its own weekly
quota, separate from `7d all`. The API gives it only as a `limits[]` entry
(`kind=weekly_scoped`, model `Fable`), the widget picks it from there; the row is hidden
if the account has no such entry. The **7d Opus** row is hidden (usually `n/a`
on Max plans — no separate Opus weekly bucket). To show it:

```
pythonw quota_widget.pyw --opus
```

(Edit the shortcut / `Start Quota Widget.vbs` to add `--opus` if you want it always on.)

Bar colors: green < 70 %, orange 70–90 % or `warning` severity, red ≥ 90 %.

## esoul row

If the ExternalSoul **My Computer** agent is installed (`~/.esoul-computer`), an
extra `esoul` row shows whether esoul is using this machine right now:

| Dot | Text | Meaning |
|---|---|---|
| blue, blinking | `in use · terminal, command, Claude working` | a browser terminal is open, a command or file operation is running, or a Claude started from esoul is working |
| blue, steady | `idle · Claude open` | a Claude started from esoul exists but sits at its prompt |
| green | `ready` | the agent runs, nothing is happening |
| orange | `agent not running` | no heartbeat for 2.5 minutes |

The row is hidden on machines without the agent. Everything is read locally every
3 s (the agent's heartbeat file and `running/` markers, the terminal host's TCP
connections, the process tree); nothing goes over the network. A connection counts
as a terminal only after it has lasted 10 s, because tunnel health checks also open
short ones. A Claude counts as working above 8 % of one CPU core.

Each period of use goes to `esoul_usage.log` next to the widget:

```
2026-10-10 14:02:11  in use: terminal
2026-10-10 14:02:40    + Claude working
2026-10-10 14:19:05  idle again after 16m 54s
```

## Dock fix button

Only where the `fix-dock` skill is installed (`~/.claude/skills/fix-dock` and
`~/.claude/helpers/run-elevated.ps1`); hidden everywhere else. `⚓` in the title bar
(or **Fix dock** in the tray menu) first checks, without admin, whether the Lenovo
TB4 dock's USB4 router is attached. If it is, it just says `tunnel up, nothing to
fix`. If the laptop does not see the dock at all, not even on USB 2.0, the script
cannot help: it skips UAC and asks you to replug the dock, power it off for 30 s and
press `⚓` again. Otherwise it runs `fix-ghost-routers.ps1` elevated (one UAC prompt).
The same replug request appears if the tunnel is still down afterwards. The result
stays in a `dock` row for 90 s; click the row to dismiss it.

Whatever the dock result was, the button then also resets the laptop's own screen
(`kick-internal-display.ps1` from the same skill: refresh rate to the other value and
back, about 6 s of blinking, no admin). Windows can report that panel as active while it
shows nothing, and it cannot be detected from code, so the reset is unconditional. The
row gets ` · laptop screen reset` appended; if there is no internal panel on the desktop
(lid closed) nothing is added, and a failed reset turns the dot orange.
Tests: `python -m unittest test_dock_button`.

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
