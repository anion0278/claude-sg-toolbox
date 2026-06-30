#!/usr/bin/env bash
# Read remaining Claude usage quota (5h + 7d + per-model weekly windows).
#
# PRIMARY (free):  GET /api/oauth/usage  -> pure metadata read, ZERO tokens, no model call.
# FALLBACK (paid): POST /v1/messages max_tokens=1 on Haiku, parse ratelimit headers.
#                  Only used if the free endpoint fails; it LOUDLY warns when it does.
set -euo pipefail

CRED="${CLAUDE_CRED:-$HOME/.claude/.credentials.json}"
[ -f "$CRED" ] || CRED="C:/Users/$USER/.claude/.credentials.json"
[ -f "$CRED" ] || CRED="$USERPROFILE/.claude/.credentials.json"

TOKEN=$(python -c "import json,sys;print(json.load(open(sys.argv[1]))['claudeAiOauth']['accessToken'])" "$CRED")
[ -n "$TOKEN" ] || { echo "ERROR: no OAuth access token in $CRED" >&2; exit 1; }

COMMON_HEADERS=(-H "authorization: Bearer $TOKEN" -H "anthropic-version: 2023-06-01" -H "anthropic-beta: oauth-2025-04-20")

# ---------------------------------------------------------------------------
# PRIMARY: free usage endpoint
# ---------------------------------------------------------------------------
USAGE_JSON=$(curl -sS --ssl-no-revoke -w $'\n%{http_code}' \
  https://api.anthropic.com/api/oauth/usage "${COMMON_HEADERS[@]}" 2>/dev/null || true)

HTTP_CODE=$(printf '%s' "$USAGE_JSON" | tail -n1)
BODY=$(printf '%s' "$USAGE_JSON" | sed '$d')

if [ "$HTTP_CODE" = "200" ] && printf '%s' "$BODY" | python -c '
import sys,json,datetime
d=json.load(sys.stdin)
if not isinstance(d,dict) or "five_hour" not in d: sys.exit(2)

def loc(ts):
    if not ts: return "?"
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z","+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts

def sev(kind):
    for l in d.get("limits") or []:
        if l.get("kind")==kind: return l.get("severity","?")
    return "-"

def row(label, node, kind):
    if not node: return
    u=node.get("utilization")
    if u is None: return
    r=loc(node.get("resets_at"))
    print(f"{label:>10}: {u:5.1f}% used | {100-u:5.1f}% left | {sev(kind):<8} | resets {r}")

print("Claude usage quota  (source: free /api/oauth/usage)")
row("5h",        d.get("five_hour"),        "session")
row("7d",        d.get("seven_day"),        "weekly_all")
row("7d Sonnet", d.get("seven_day_sonnet"), "weekly_scoped")
row("7d Opus",   d.get("seven_day_opus"),   "weekly_scoped")

sp=d.get("spend") or {}
if sp.get("enabled"):
    used=(sp.get("used") or {}).get("amount_minor",0)/100.0
    pct=sp.get("percent",0)
    print(f"extra credits: enabled | used ${used:.2f} | {pct}%")
' 2>/dev/null
then
  exit 0
fi

# ---------------------------------------------------------------------------
# FALLBACK: paid Haiku ping (with a LOUD warning, per user instruction)
# ---------------------------------------------------------------------------
echo "!! WARNING: free /api/oauth/usage failed (HTTP ${HTTP_CODE:-?}) — falling back to a" >&2
echo "!! BILLED Haiku request (max_tokens=1) to read ratelimit headers instead." >&2

HEADERS=$(curl -sS --ssl-no-revoke -D - -o /dev/null https://api.anthropic.com/v1/messages \
  "${COMMON_HEADERS[@]}" -H "content-type: application/json" \
  -d '{"model":"claude-haiku-4-5-20251001","max_tokens":1,"messages":[{"role":"user","content":"hi"}]}')

echo "$HEADERS" | grep -qi "401\|invalid_token\|authentication" && {
  echo "ERROR: token rejected (expired?). Open Claude Code once to refresh, then retry." >&2; exit 1; }

echo "$HEADERS" | python -c '
import sys,re,datetime
h={}
for line in sys.stdin:
    m=re.match(r"(anthropic-ratelimit-unified-[\w-]+):\s*(.+)",line.strip(),re.I)
    if m: h[m.group(1).lower()]=m.group(2).strip()
def row(w):
    u=h.get(f"anthropic-ratelimit-unified-{w}-utilization")
    r=h.get(f"anthropic-ratelimit-unified-{w}-reset")
    s=h.get(f"anthropic-ratelimit-unified-{w}-status","?")
    if u is None: return
    used=float(u)*100
    when=datetime.datetime.fromtimestamp(int(r)).strftime("%Y-%m-%d %H:%M:%S") if r else "?"
    print(f"{w:>3}: {used:5.1f}% used | {100-used:5.1f}% left | {s:<8} | resets {when}")
print("Claude usage quota  (source: PAID fallback header ping)")
row("5h"); row("7d")
b=h.get("anthropic-ratelimit-unified-representative-claim")
if b: print(f"binding window: {b}")
'
