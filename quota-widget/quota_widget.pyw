#!/usr/bin/env pythonw
# -*- coding: utf-8 -*-
"""
Claude Quota Widget — a small always-on-top, draggable desktop panel that shows
the Claude.ai (Max/Pro) usage windows: 5-hour, 7-day, and per-model weekly limits,
plus live countdowns to each reset.

Data source: GET https://api.anthropic.com/api/oauth/usage  (FREE metadata read,
zero tokens, no model call — the same endpoint Claude Code's /usage uses).

UI features:
  * DPI-aware (crisp text on scaled displays).
  * Adjustable transparency; settings slide out in an expander (⚙ button).
  * Auto-opaque on mouse hover, back to the configured alpha when the mouse leaves.
  * No taskbar / alt-tab entry — tray icon only (right-click: Reset to center / Close).
  * An "esoul" row when ExternalSoul's My Computer agent is installed: whether
    esoul is using this machine right now (terminal / command / Claude), with
    every period of use written to esoul_usage.log.

No third-party dependencies — standard library only (tkinter + urllib + ctypes).
"""

import json
import os
import ssl
import time
import queue
import random
import shutil
import socket
import subprocess
import threading
import datetime
import traceback
import urllib.request
import urllib.error
import ctypes
from ctypes import wintypes

# ---------------------------------------------------------------------------
# Avast/AVG TLS inspection injects SSLKEYLOGFILE into every process, pointing
# at its own device object (\\.\aswMonFltProxy\<id>).  Python's ssl module
# opens that path for writing while building *any* SSLContext; once the Avast
# service restarts, the injected handle goes stale and context creation fails
# with PermissionError: [Errno 13] forever, so the widget shows
# "no connection (PermissionError)" until it is restarted.  The variable is a
# TLS-debugging aid this widget never needs, so drop it unconditionally.
# ---------------------------------------------------------------------------
os.environ.pop("SSLKEYLOGFILE", None)

# ---------------------------------------------------------------------------
# DPI awareness — MUST run before any Tk window is created, otherwise Windows
# bitmap-stretches the window on scaled displays and the text looks blurry.
# ---------------------------------------------------------------------------
def _enable_dpi_awareness():
    try:
        # Per-Monitor v2 (Win10 1703+): crispest, handles per-monitor scaling.
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor (Win8.1+)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()         # system DPI (Vista+)
    except Exception:
        pass


def _system_scale():
    try:
        return ctypes.windll.user32.GetDpiForSystem() / 96.0
    except Exception:
        try:
            dc = ctypes.windll.user32.GetDC(0)
            dpi = ctypes.windll.gdi32.GetDeviceCaps(dc, 88)  # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, dc)
            return (dpi or 96) / 96.0
        except Exception:
            return 1.0


import tkinter as tk  # noqa: E402  (after DPI helpers; Tk imported, root made in main)

# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
USAGE_URL   = "https://api.anthropic.com/api/oauth/usage"
# OAuth token refresh — the same grant Claude Code itself uses, so the widget can
# renew an expired access token instead of nagging the user to open Claude Code.
TOKEN_URLS  = ("https://console.anthropic.com/v1/oauth/token",
               "https://platform.claude.com/v1/oauth/token")
CLIENT_ID   = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"   # public Claude Code client id
REFRESH_SKEW = 60                     # treat a token expiring within 60s as dead
LOCK_STALE   = 60                     # a lock file older than this is abandoned
REFRESH_SEC = 600                     # base re-fetch interval — 10 min (gentle)
JITTER_SEC  = 90                      # random spread so refreshes don't align
MAX_BACKOFF = 1800                    # cap for backoff after 429 / errors — 30 min
NET_BACKOFF = 30                      # first retry after a connectivity failure:
                                      # nobody is being nagged, we never reached
                                      # the server, and the outage is often over
                                      # seconds later (resume from sleep)
WAKE_GAP    = 30                      # wall clock jumping this far ahead between
                                      # 1s ticks means we were suspended
WAKE_DELAY  = 5                       # ...then wait this long for the NIC/DNS
LOCK_PORT   = 50573                   # single-instance guard (loopback bind)
_HERE       = os.path.dirname(os.path.abspath(__file__))
POS_FILE    = os.path.join(_HERE, "widget_pos.json")
ICON_FILE   = os.path.join(_HERE, "claude_quota.ico")
ERR_LOG     = os.path.join(_HERE, "fetch_errors.log")
ERR_LOG_MAX = 64 * 1024               # keep the tail, never grow without bound

DEFAULT_ALPHA = 0.85                  # configured (mouse-away) opacity

BG      = "#1e1f22"
BG_BAR  = "#34363b"
FG      = "#e6e6e6"
FG_DIM  = "#9aa0a6"
GREEN   = "#3fb950"
ORANGE  = "#d29922"
RED     = "#f85149"

# windows we show, in order: (json_key, label)
ROWS = [
    ("five_hour",      "5h"),
    ("seven_day",      "7d all"),
    ("seven_day_opus", "7d Opus"),
    ("seven_day_fable", "7d Fable"),   # synthesized by add_fable(); own weekly quota
]

TOPMOST_TICK_MS  = 800                # how often we verify the topmost ex-style
TOPMOST_FORCE_MS = 3000               # how often we re-assert the z-order outright


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------
def cred_path():
    for p in (
        os.path.join(os.environ.get("USERPROFILE", ""), ".claude", ".credentials.json"),
        os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json"),
    ):
        if p and os.path.isfile(p):
            return p
    return None


class AuthError(RuntimeError):
    """Credentials are unusable and only the user can fix it (re-login)."""


class TransientError(RuntimeError):
    """Refresh didn't happen for a reason that may well pass by itself
    (offline, rate-limited, server error). The stored credentials are intact."""

    def __init__(self, msg, retry_after=0, net=False):
        super().__init__(msg)
        self.retry_after = retry_after
        self.net = net                    # never reached the server (offline/DNS/TLS)


def _open(req, timeout=15):
    """urlopen that survives a TLS-inspecting AV (Avast) by retrying unverified."""
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as r:
            return json.load(r)
    except urllib.error.HTTPError:
        raise
    except (ssl.SSLError, urllib.error.URLError, OSError):
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl._create_unverified_context()) as r:
            return json.load(r)


def _read_creds(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _oauth(data):
    return data.get("claudeAiOauth") or {}


def _token_alive(node):
    if not node.get("accessToken"):
        return False
    exp = node.get("expiresAt")
    if not exp:
        return True                       # no expiry recorded -> assume usable
    return (exp / 1000.0) - time.time() > REFRESH_SKEW


def _acquire_lock(path, timeout=8):
    """Best-effort cross-process lock around the refresh+write pair.

    Claude Code doesn't honour it, so it can't fully prevent a simultaneous
    refresh — it only stops US from racing ourselves and shrinks the window."""
    lock = path + ".lock"
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > LOCK_STALE:
                    os.unlink(lock)       # left behind by a crashed process
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                return None
            time.sleep(0.2)
        except OSError:
            return None                   # can't lock -> caller decides


def _release_lock(lock):
    if lock:
        try:
            os.unlink(lock)
        except OSError:
            pass


def _write_creds(path, data):
    """Atomic replace, so a crash mid-write can never leave a truncated file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _post_refresh(refresh_token):
    body = json.dumps({
        "grant_type":    "refresh_token",
        "refresh_token": refresh_token,
        "client_id":     CLIENT_ID,
    }).encode("utf-8")
    last = "unknown error"
    retry_after = 0
    transient = True                      # nothing has told us the creds are bad yet
    net = False                           # last failure was "never reached the server"
    for url in TOKEN_URLS:
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "content-type": "application/json",
            "accept":       "application/json",
            "user-agent":   "anthropic",
        })
        try:
            out = _open(req, timeout=20)
            if out.get("access_token"):
                return out
            last, transient, net = "no access_token in response", False, False
        except urllib.error.HTTPError as ex:
            if ex.code in (400, 401):     # refresh token itself is dead
                raise AuthError("login expired — run `claude` to sign in again")
            if ex.code == 429 or ex.code >= 500:
                # e.g. refreshing a token that is still comfortably valid gets
                # 429 — passes on its own, so never nag the user about it
                last = "refresh rate-limited" if ex.code == 429 else f"server {ex.code}"
                retry_after = max(retry_after, retry_after_secs(ex))
                net = False               # the server answered, so we are online
            else:
                last, transient, net = f"HTTP {ex.code}", False, False
        except Exception as ex:
            last, net = type(ex).__name__, True   # offline / DNS / TLS
    if transient:
        raise TransientError(f"token refresh: {last}", retry_after, net=net)
    raise AuthError(f"token refresh failed ({last})")


def refresh_token(path, force=False, stale=None):
    """Exchange the stored refresh token for a fresh pair and persist it.

    The refresh token ROTATES on every use: the old one dies the moment the
    server answers. So the new pair MUST be written back, or Claude Code would
    be left holding a dead token. Hence: lock, re-check, refresh, write.

    `force` means the server rejected a token our clock still called valid, so
    "it looks alive" is no longer a reason to skip the exchange — unless the
    file meanwhile holds a DIFFERENT token (`stale` is the one that failed),
    which means another process already fixed things for us."""
    lock = _acquire_lock(path)
    try:
        data = _read_creds(path)
        node = _oauth(data)
        usable = _token_alive(node) and (not force or
                                         (stale is not None and
                                          node.get("accessToken") != stale))
        if usable:
            return node["accessToken"]    # Claude Code beat us to it — just use it
        if lock is None:
            raise TransientError("token refresh already in progress", 15)
        if not node.get("refreshToken"):
            raise AuthError("no refresh token — run `claude` to sign in")

        fresh = _post_refresh(node["refreshToken"])

        node["accessToken"] = fresh["access_token"]
        if fresh.get("refresh_token"):
            node["refreshToken"] = fresh["refresh_token"]
        if fresh.get("expires_in"):
            node["expiresAt"] = int((time.time() + int(fresh["expires_in"])) * 1000)
        if fresh.get("refresh_token_expires_in"):
            node["refreshTokenExpiresAt"] = int(
                (time.time() + int(fresh["refresh_token_expires_in"])) * 1000)
        data["claudeAiOauth"] = node      # every other key (mcpOAuth, …) untouched

        try:
            shutil.copy2(path, path + ".bak")
        except OSError:
            pass
        _write_creds(path, data)
        return node["accessToken"]
    finally:
        _release_lock(lock)


def get_token(force=False, stale=None):
    p = cred_path()
    if not p:
        raise AuthError("no .credentials.json — run `claude` once to sign in")
    node = _oauth(_read_creds(p))
    if not force and _token_alive(node):
        return node["accessToken"]
    return refresh_token(p, force=force, stale=stale)


def fetch_usage():
    def _hit(token):
        return _open(urllib.request.Request(USAGE_URL, headers={
            "authorization":     "Bearer " + token,
            "anthropic-version": "2023-06-01",
            "anthropic-beta":    "oauth-2025-04-20",
            "accept":            "application/json",
        }))

    token = get_token()
    try:
        return _hit(token)
    except urllib.error.HTTPError as ex:
        if ex.code not in (401, 403):
            raise
        # the server disagrees with our expiry arithmetic — refresh and retry once
        return _hit(get_token(force=True, stale=token))


def retry_after_secs(http_error):
    try:
        v = http_error.headers.get("retry-after") if http_error.headers else None
        return max(0, int(v)) if v and v.isdigit() else 0
    except Exception:
        return 0


def log_fetch_error(note, detail=None):
    """Append one line per failed fetch (plus a traceback for unexpected ones).

    The widget has no console: a .pyw has nowhere to print, so without this file
    a stuck widget can only be diagnosed by re-running the code by hand. Failures
    are rare and the file is trimmed, so this stays tiny."""
    try:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(ERR_LOG, "a", encoding="utf-8") as f:
            f.write(f"{stamp}  {note}\n")
            if detail:
                f.write("".join(f"    {l}\n" for l in
                                str(detail).rstrip().splitlines()))
        if os.path.getsize(ERR_LOG) > ERR_LOG_MAX:
            with open(ERR_LOG, "r", encoding="utf-8", errors="replace") as f:
                tail = f.read()[-ERR_LOG_MAX // 2:]
            with open(ERR_LOG, "w", encoding="utf-8") as f:
                f.write(tail)
    except OSError:
        pass                              # logging must never break the widget


def single_instance_lock():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def parse_reset(ts):
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def fmt_eta(dt):
    if not dt:
        return ""
    delta = dt - datetime.datetime.now(datetime.timezone.utc)
    secs = int(delta.total_seconds())
    if secs <= 0:
        return "now"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def fmt_clock(dt):
    if not dt:
        return "?"
    return dt.astimezone().strftime("%H:%M")


def color_for(pct, severity):
    if severity and severity.lower() in ("warning", "critical", "exceeded", "blocked"):
        return RED if pct >= 90 else ORANGE
    if pct >= 90:
        return RED
    if pct >= 70:
        return ORANGE
    return GREEN


def add_fable(data):
    """Fable has its own weekly quota, separate from "7d all". The API has no
    top-level field for it: it exists only as a limits[] entry
    {kind: weekly_scoped, scope.model.display_name: "Fable", percent, resets_at}.
    Expose it as data["seven_day_fable"] in the same shape as the other windows
    so the normal row rendering works. No such entry (plan without Fable) = no key."""
    for l in (data.get("limits") or []):
        model = ((l.get("scope") or {}).get("model") or {}).get("display_name")
        if (l.get("kind") == "weekly_scoped" and model == "Fable"
                and l.get("percent") is not None):
            data["seven_day_fable"] = {"utilization": float(l["percent"]),
                                       "resets_at": l.get("resets_at"),
                                       "severity": l.get("severity")}
            break
    return data


# ---------------------------------------------------------------------------
# esoul agent probe — is ExternalSoul's "My Computer" agent on this machine
# alive, and is esoul USING it right now?  Read-only, local, no network:
#   * alive    : the agent rewrites ~/.esoul-computer/terminal-state on every
#                60 s heartbeat, so a fresh mtime means it is running.
#   * commands : files in ~/.esoul-computer/running are the agent's in-flight
#                command / file-op markers (helpers carry a dot: x.done, x.out).
#   * viewers  : a browser terminal is a websocket from cloudflared to the
#                terminal host's loopback port. Tunnel health checks (the
#                agent's and esoul's) also connect there but close within a
#                few seconds, so only a connection that lasts counts.
#   * claude   : claude.exe whose ancestry runs through the terminal host or
#                anything under ~/.esoul-computer (Claude started by esoul —
#                the part that spends this very quota).
# ---------------------------------------------------------------------------
ESOUL_DIR      = os.path.join(os.path.expanduser("~"), ".esoul-computer")
ESOUL_POLL_SEC = 3
ESOUL_HB_STALE = 150                  # 2.5 heartbeats without a beat = not running
ESOUL_LOG      = os.path.join(_HERE, "esoul_usage.log")
ESOUL_VIEWER_MIN = 10                 # seconds a connection must last to be a viewer
                                      # (tunnel health checks hold one for ~3 s)
CLAUDE_BUSY_CPU  = 0.08               # share of one core that means "working"
                                      # (an idle one peaks at ~2.6 % over 3 s)
CLAUDE_BUSY_HOLD = 20               # seconds "working" outlives the last burst
BLUE           = "#58a6ff"
BLUE_DIM       = "#2f6fb8"

# dock fix (Lenovo ThinkPad TB4 Dock 40B0): the button and tray item exist only
# where the fix-dock skill is installed, so the published widget stays generic
_CLAUDE_HOME = os.path.join(os.path.expanduser("~"), ".claude")
DOCK_FIX     = os.path.join(_CLAUDE_HOME, "skills", "fix-dock", "scripts", "fix-ghost-routers.ps1")
DOCK_ELEVATE = os.path.join(_CLAUDE_HOME, "helpers", "run-elevated.ps1")
# the laptop's own panel: Windows can report it active while it shows nothing; a refresh
# rate change and back (a modeset) revives it. No admin rights needed.
DISPLAY_KICK = os.path.join(_CLAUDE_HOME, "skills", "fix-dock", "scripts", "kick-internal-display.ps1")
KICK_SKIPPED = 3                              # exit code: no internal panel on the desktop
DOCK_ROUTER  = r"USB4\VID_8087&PID_0B26*"    # the dock's own USB4 router (Goshen Ridge)
DOCK_USB     = r"USB\VID_17EF&PID_30B5*"      # the dock itself, visible even on USB 2.0
DOCK_REPLUG  = "replug, power off 30 s\nthen press ⚓ again"
DOCK_SHOW_MS = 90_000                         # how long the result stays on screen
DOCK_AVAILABLE = os.path.exists(DOCK_FIX) and os.path.exists(DOCK_ELEVATE)
_NO_WINDOW   = 0x08000000                     # CREATE_NO_WINDOW


def _pwsh():
    return shutil.which("pwsh") or "powershell.exe"


def _pnp_present(pattern):
    """Plain PnP read, no admin needed — so these checks never cost a UAC prompt."""
    cmd = ("@(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
           f"Where-Object {{ $_.InstanceId -like '{pattern}' }}).Count")
    r = subprocess.run([_pwsh(), "-NoProfile", "-Command", cmd], capture_output=True,
                       text=True, timeout=60, creationflags=_NO_WINDOW)
    return int((r.stdout or "0").strip() or 0) > 0


def dock_router_present():
    """True while the dock's USB4 router is attached, i.e. the tunnel is up."""
    return _pnp_present(DOCK_ROUTER)


def dock_usb_present():
    """True while the laptop sees the dock at all. With a broken tunnel its USB 2.0
    part stays visible; without even that, the fix script has nothing to work on."""
    return _pnp_present(DOCK_USB)


def dock_fix_outcome(router_present, usb_present, run_fix, notify, kick_display=None):
    """What the dock button does. Returns the final (dot colour, text) to show.

    The laptop's own screen is reset last, whatever the dock result was: it does not
    depend on the dock, and the dock rescan may reconfigure the displays first."""
    color, text = _dock_only_outcome(router_present, usb_present, run_fix, notify)
    if kick_display is None:
        return color, text
    notify(BLUE, "resetting laptop screen…")
    try:
        rc = kick_display()
    except Exception:
        rc = -1
    if rc == KICK_SKIPPED:
        return color, text
    sep = "\n" if "\n" in text else " · "
    if rc == 0:
        return color, text + sep + "laptop screen reset"
    return (ORANGE if color == GREEN else color), text + sep + "screen reset failed"


def _dock_only_outcome(router_present, usb_present, run_fix, notify):
    if router_present():
        return GREEN, "tunnel up, nothing to fix"
    if not usb_present():
        return RED, "no dock · " + DOCK_REPLUG
    notify(ORANGE, "tunnel down · confirm UAC…")
    rc = run_fix()
    if rc != 0:
        return ORANGE, f"not run (exit {rc}, UAC declined?)"
    if router_present():
        return GREEN, "fixed · monitor back in ~30 s"
    return RED, "still down · " + DOCK_REPLUG


def run_dock_fix():
    """Runs fix-ghost-routers.ps1 elevated (one UAC prompt) and waits for it.
    Returns the exit code; non-zero also when UAC was declined."""
    r = subprocess.run([_pwsh(), "-NoProfile", "-File", DOCK_ELEVATE, "-Script", DOCK_FIX],
                       capture_output=True, timeout=600, creationflags=_NO_WINDOW)
    return r.returncode


def run_display_kick():
    """Refresh-rate change and back on the laptop's own panel (kick-internal-display.ps1).
    Returns its exit code: 0 done, 3 skipped (no panel on the desktop), else failure."""
    r = subprocess.run([_pwsh(), "-NoProfile", "-File", DISPLAY_KICK], capture_output=True,
                       timeout=60, creationflags=_NO_WINDOW)
    return r.returncode

_TH32CS_SNAPPROCESS = 0x2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TCP_TABLE_OWNER_PID_ALL = 5
_MIB_TCP_STATE_ESTAB = 5


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260)]


class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwState", wintypes.DWORD), ("dwLocalAddr", wintypes.DWORD),
                ("dwLocalPort", wintypes.DWORD), ("dwRemoteAddr", wintypes.DWORD),
                ("dwRemotePort", wintypes.DWORD), ("dwOwningPid", wintypes.DWORD)]


_esoul_api_ready = False


def _setup_esoul_api():
    """argtypes for every handle-passing call (64-bit handles must not be
    truncated to int — the same trap the tray icon fell into)."""
    global _esoul_api_ready
    if _esoul_api_ready:
        return
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                               wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    ip = ctypes.windll.iphlpapi
    ip.GetExtendedTcpTable.restype = wintypes.DWORD
    ip.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                                       wintypes.BOOL, wintypes.ULONG, ctypes.c_int,
                                       wintypes.ULONG]
    _esoul_api_ready = True


def _process_table():
    """{pid: (ppid, exe_name_lower)} from a Toolhelp snapshot."""
    _setup_esoul_api()
    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return {}
    procs = {}
    try:
        e = _PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            procs[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile.lower())
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return procs


def _image_path(pid):
    _setup_esoul_api()
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value.lower()
        return ""
    finally:
        k32.CloseHandle(h)


def _cpu_seconds(pid):
    """Kernel + user CPU time of a process, or None if it can't be read."""
    _setup_esoul_api()
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        t = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *[ctypes.byref(x) for x in t]):
            return None
        ft = lambda f: (f.dwHighDateTime << 32 | f.dwLowDateTime) / 1e7
        return ft(t[2]) + ft(t[3])
    finally:
        k32.CloseHandle(h)


def _established_to(port, owner_pid):
    """Client ports of ESTABLISHED IPv4 connections into `port` owned by
    `owner_pid` (the server side of each connection)."""
    _setup_esoul_api()
    ip = ctypes.windll.iphlpapi
    size = wintypes.DWORD(0)
    ip.GetExtendedTcpTable(None, ctypes.byref(size), False, socket.AF_INET,
                           _TCP_TABLE_OWNER_PID_ALL, 0)
    buf = ctypes.create_string_buffer(size.value + 4096)
    size = wintypes.DWORD(len(buf))
    if ip.GetExtendedTcpTable(buf, ctypes.byref(size), False, socket.AF_INET,
                              _TCP_TABLE_OWNER_PID_ALL, 0) != 0:
        return set()
    n = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0]
    rows = ctypes.cast(ctypes.addressof(buf) + ctypes.sizeof(wintypes.DWORD),
                       ctypes.POINTER(_MIB_TCPROW_OWNER_PID * n)).contents
    out = set()
    for r in rows:
        if (r.dwState == _MIB_TCP_STATE_ESTAB and r.dwOwningPid == owner_pid
                and socket.ntohs(r.dwLocalPort & 0xFFFF) == port):
            out.add(socket.ntohs(r.dwRemotePort & 0xFFFF))
    return out


def _read_small(name):
    try:
        with open(os.path.join(ESOUL_DIR, name), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class EsoulProbe:
    """One sample per call; remembers when each connection was first seen so
    a terminal viewer is only counted once it has lasted ESOUL_VIEWER_MIN."""

    def __init__(self):
        self._first_seen = {}             # client port -> first time seen
        self._cpu = {}                    # pid -> (wall time, cpu seconds)
        self._busy_at = {}                # pid -> last time it was seen working

    def sample(self):
        st = {"installed": os.path.isfile(os.path.join(ESOUL_DIR, "agent.sh")),
              "alive": False, "commands": 0, "viewers": 0, "sessions": 0,
              "claude": 0, "claude_busy": 0}
        if not st["installed"]:
            return st
        try:
            age = time.time() - os.path.getmtime(os.path.join(ESOUL_DIR, "terminal-state"))
            st["alive"] = age <= ESOUL_HB_STALE
        except OSError:
            pass
        try:
            st["commands"] = sum(1 for n in os.listdir(os.path.join(ESOUL_DIR, "running"))
                                 if "." not in n)
        except OSError:
            pass

        procs = _process_table()
        esoul_dir = os.path.normcase(ESOUL_DIR).lower() + os.sep
        host_pid = 0
        try:
            p = int(_read_small("host.pid") or 0)
            if p in procs and _image_path(p).startswith(esoul_dir):
                host_pid = p
        except ValueError:
            pass

        if host_pid:
            port = 0
            try:
                port = int(_read_small("host-port") or _read_small("port") or 0)
            except ValueError:
                pass
            conns = _established_to(port, host_pid) if port else set()
            now_c = time.time()
            self._first_seen = {c: self._first_seen.get(c, now_c) for c in conns}
            st["viewers"] = sum(1 for t in self._first_seen.values()
                                if now_c - t >= ESOUL_VIEWER_MIN)
            st["sessions"] = sum(1 for pid, (pp, exe) in procs.items()
                                 if pp == host_pid
                                 and exe not in ("conhost.exe", "openconsole.exe"))
        else:
            self._first_seen = {}

        # Claude processes started by esoul: count only the top claude.exe of
        # each tree (Claude Code spawns claude.exe helpers under itself).
        path_cache = {}

        def from_esoul(pid):
            seen = set()
            cur = procs.get(pid, (0, ""))[0]
            for _ in range(16):
                if not cur or cur in seen or cur not in procs:
                    return False
                if cur == host_pid:
                    return True
                seen.add(cur)
                if cur not in path_cache:
                    path_cache[cur] = _image_path(cur)
                if path_cache[cur].startswith(esoul_dir):
                    return True
                cur = procs[cur][0]
            return False

        now = time.time()
        live = set()
        for pid, (pp, exe) in procs.items():
            if exe == "claude.exe" and procs.get(pp, (0, ""))[1] != "claude.exe":
                if not from_esoul(pid):
                    continue
                live.add(pid)
                st["claude"] += 1
                # Working or just sitting at its prompt? An idle Claude Code
                # burns a few ms of CPU a second; one that is streaming an answer
                # or running tools burns far more. Hold "working" for a while
                # so a pause between two tool calls does not flicker.
                cpu = _cpu_seconds(pid)
                prev = self._cpu.get(pid)
                if cpu is not None:
                    if prev and now > prev[0] and \
                            (cpu - prev[1]) / (now - prev[0]) >= CLAUDE_BUSY_CPU:
                        self._busy_at[pid] = now
                    self._cpu[pid] = (now, cpu)
                if now - self._busy_at.get(pid, 0) <= CLAUDE_BUSY_HOLD:
                    st["claude_busy"] += 1
        for d in (self._cpu, self._busy_at):
            for pid in [p for p in d if p not in live]:
                del d[pid]
        return st


def esoul_in_use(st):
    return bool(st and (st["commands"] or st["viewers"] or st["claude_busy"]))


def _n(word, k):
    return word if k == 1 else f"{word} ×{k}"


def esoul_describe(st):
    """What esoul is doing with the agent, e.g. "terminal, Claude working"."""
    parts = []
    if st["viewers"]:
        parts.append(_n("terminal", st["viewers"]))
    if st["commands"]:
        parts.append(_n("command", st["commands"]))
    if st["claude_busy"]:
        parts.append(_n("Claude", st["claude_busy"]) + " working")
    return ", ".join(parts)


def log_esoul(line):
    try:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(ESOUL_LOG, "a", encoding="utf-8") as f:
            f.write(f"{stamp}  {line}\n")
        if os.path.getsize(ESOUL_LOG) > ERR_LOG_MAX:
            with open(ESOUL_LOG, "r", encoding="utf-8", errors="replace") as f:
                tail = f.read()[-ERR_LOG_MAX // 2:]
            with open(ESOUL_LOG, "w", encoding="utf-8") as f:
                f.write(tail[tail.find("\n") + 1:])
    except OSError:
        pass


# ---------------------------------------------------------------------------
# system tray icon (pure ctypes — no third-party deps)
# ---------------------------------------------------------------------------
_LRESULT = ctypes.c_ssize_t
_WNDPROCTYPE = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT,
                                  wintypes.WPARAM, wintypes.LPARAM)

WM_DESTROY      = 0x0002
WM_CLOSE        = 0x0010
WM_COMMAND      = 0x0111
WM_RBUTTONUP    = 0x0205
WM_LBUTTONUP    = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_CONTEXTMENU  = 0x007B
WM_TRAYICON     = 0x0400 + 1          # WM_USER + 1

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x01, 0x02, 0x04
IMAGE_ICON = 1
LR_LOADFROMFILE, LR_DEFAULTSIZE = 0x0010, 0x0040
MF_STRING, MF_SEPARATOR = 0x0000, 0x0800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x0002, 0x0100

ID_RESET, ID_CLOSE, ID_DOCK = 1001, 1002, 1003


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_byte * 8)]


class NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROCTYPE),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class TrayIcon(threading.Thread):
    """Runs a hidden window + message loop in its own thread; shows a tray icon
    with a right-click menu. Menu actions are delivered via the supplied
    callbacks (which should marshal back onto the Tk thread)."""

    def __init__(self, tip, icon_path, on_reset, on_close, on_toggle=None, on_dock=None):
        super().__init__(daemon=True)
        self.tip = tip[:127]
        self.icon_path = icon_path
        self.on_reset = on_reset
        self.on_close = on_close
        self.on_toggle = on_toggle
        self.on_dock = on_dock
        self.hwnd = None
        self._nid = None
        self._refs = []           # keep ctypes objects alive

    # -- the window procedure ---------------------------------------------
    def _wndproc_impl(self, hwnd, msg, wparam, lparam):
        u32 = ctypes.windll.user32
        if msg == WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_menu(hwnd)
            elif ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                if self.on_toggle:
                    try:
                        self.on_toggle()
                    except Exception:
                        pass
            return 0
        if msg == WM_DESTROY:
            u32.PostQuitMessage(0)
            return 0
        return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_menu(self, hwnd):
        u32 = ctypes.windll.user32
        menu = u32.CreatePopupMenu()
        u32.AppendMenuW(menu, MF_STRING, ID_RESET, "Reset position to center")
        if self.on_dock:
            u32.AppendMenuW(menu, MF_STRING, ID_DOCK, "Fix dock")
        u32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        u32.AppendMenuW(menu, MF_STRING, ID_CLOSE, "Close")
        pt = wintypes.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        u32.SetForegroundWindow(hwnd)   # so the menu closes when clicking elsewhere
        cmd = u32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD,
                                 pt.x, pt.y, 0, hwnd, None)
        u32.PostMessageW(hwnd, 0, 0, 0)
        u32.DestroyMenu(menu)
        if cmd == ID_RESET:
            self._safe(self.on_reset)
        elif cmd == ID_DOCK and self.on_dock:
            self._safe(self.on_dock)
        elif cmd == ID_CLOSE:
            self._safe(self.on_close)

    @staticmethod
    def _safe(fn):
        try:
            fn()
        except Exception:
            pass

    def run(self):
        try:
            self._run()
        except Exception:
            # tray failure must never take down the widget — but log why.
            try:
                import traceback
                with open(os.path.join(_HERE, "tray_error.log"), "w", encoding="utf-8") as f:
                    f.write(traceback.format_exc())
            except Exception:
                pass

    def _run(self):
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        shell = ctypes.windll.shell32

        # set restypes/argtypes for calls that pass or return pointers/handles.
        # CRITICAL on 64-bit: without argtypes, ctypes treats handle args as 32-bit
        # int -> the (pointer-sized) hInstance overflows -> the call raises and the
        # whole tray thread dies silently. That was why the icon never appeared.
        u32.DefWindowProcW.restype = _LRESULT
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                        wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                        wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u32.LoadImageW.restype = wintypes.HANDLE
        u32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u32.CreatePopupMenu.restype = wintypes.HMENU
        u32.TrackPopupMenu.restype = ctypes.c_int
        u32.RegisterClassW.restype = wintypes.ATOM
        ctypes.windll.shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        k32.GetModuleHandleW.restype = wintypes.HMODULE
        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

        proc = _WNDPROCTYPE(self._wndproc_impl)
        self._refs.append(proc)
        hinst = k32.GetModuleHandleW(None)

        cls = WNDCLASS()
        cls.lpfnWndProc = proc
        cls.hInstance = hinst
        cls.lpszClassName = "ClaudeQuotaWidgetTray"
        self._refs.append(cls)
        u32.RegisterClassW(ctypes.byref(cls))

        self.hwnd = u32.CreateWindowExW(0, cls.lpszClassName, "ClaudeQuotaTray",
                                        0, 0, 0, 0, 0, 0, 0, hinst, None)

        hicon = 0
        if self.icon_path and os.path.isfile(self.icon_path):
            hicon = u32.LoadImageW(None, self.icon_path, IMAGE_ICON, 0, 0,
                                   LR_LOADFROMFILE | LR_DEFAULTSIZE)

        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = self.tip
        self._nid = nid
        shell.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

        shell.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def stop(self):
        try:
            if self._nid is not None:
                ctypes.windll.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            if self.hwnd:
                ctypes.windll.user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        except Exception:
            pass


GWL_EXSTYLE      = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW  = 0x00040000
WS_EX_TOPMOST    = 0x00000008

HWND_TOPMOST  = -1
SWP_NOSIZE     = 0x0001
SWP_NOMOVE     = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200
_SWP_KEEP = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER


def window_hwnd(root):
    """The real top-level HWND of the Tk window (Tk nests its frame under a
    wrapper on some paths, so ask for the parent first)."""
    try:
        u32 = ctypes.windll.user32
        return u32.GetParent(root.winfo_id()) or root.winfo_id()
    except Exception:
        return 0


def hide_from_taskbar(root):
    """Give the toplevel the TOOLWINDOW ex-style so it never shows in the
    taskbar or alt-tab, regardless of how the app was launched."""
    try:
        u32 = ctypes.windll.user32
        hwnd = window_hwnd(root)
        style = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        u32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception:
        pass


def is_topmost(hwnd):
    try:
        return bool(ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
    except Exception:
        return True          # unknown -> don't spam SetWindowPos


def raise_topmost(hwnd):
    """Re-assert HWND_TOPMOST without stealing focus or moving/resizing.

    Tk's `-alpha`/`geometry`/`overrideredirect` calls, and any other app that
    goes topmost after us, can push the widget down; asking Windows directly is
    the only thing that reliably sticks."""
    try:
        u32 = ctypes.windll.user32
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     wintypes.UINT]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.SetWindowPos(hwnd, wintypes.HWND(HWND_TOPMOST), 0, 0, 0, 0, _SWP_KEEP)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# multi-monitor helpers — remember position per monitor (as a fraction of the
# monitor's size) so it survives display reconfiguration / new monitors.
# ---------------------------------------------------------------------------
class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]


_MONITOR_DEFAULTTONEAREST = 2
_mon_api_ready = False


def _setup_mon_api():
    global _mon_api_ready
    if _mon_api_ready:
        return
    u = ctypes.windll.user32
    u.MonitorFromWindow.restype = ctypes.c_void_p          # HMONITOR (must not truncate)
    u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    u.GetMonitorInfoW.restype = wintypes.BOOL
    u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    u.EnumDisplayMonitors.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_void_p, ctypes.c_void_p]
    _mon_api_ready = True


def monitor_of_window(hwnd):
    """Return (x, y, w, h) of the monitor the window is (mostly) on, or None."""
    try:
        _setup_mon_api()
        u = ctypes.windll.user32
        hmon = u.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        r = mi.rcMonitor
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)
    except Exception:
        return None


def all_monitor_rects():
    """List of (x, y, w, h) for every active monitor (the display signature)."""
    rects = []
    try:
        _setup_mon_api()
        u = ctypes.windll.user32
        CB = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.POINTER(_RECT), ctypes.c_void_p)

        def _cb(hmon, hdc, lprc, lp):
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcMonitor
                rects.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
            return 1

        u.EnumDisplayMonitors(None, None, CB(_cb), 0)
    except Exception:
        pass
    return rects


# ---------------------------------------------------------------------------
# widget
# ---------------------------------------------------------------------------
class QuotaWidget:
    def __init__(self, root, show_opus=False):
        self.root = root
        self.scale = _system_scale()
        self.S = lambda px: max(1, int(round(px * self.scale)))   # px scaler
        self.rows = [r for r in ROWS if r[0] != "seven_day_opus" or show_opus]

        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=BG)
        try:
            root.iconbitmap(ICON_FILE)
        except Exception:
            pass
        # crisp point-sized fonts at the real DPI
        try:
            root.tk.call("tk", "scaling", self.scale * 96.0 / 72.0)
        except Exception:
            pass

        self._drag = (0, 0)
        self.data = None
        self.error = None
        self.transient = None
        self.backoff = 0
        self._timer_id = None
        self._last_tick = time.time()     # wake-from-suspend detector, see _tick
        self.last_update = None

        self.cfg_alpha = DEFAULT_ALPHA       # mouse-away opacity (from settings)
        self._cur_alpha = None               # last applied alpha
        self._settings_open = False
        self.tray = None
        self._cmd_q = queue.Queue()          # thread-safe inbox for tray actions
        self._mon_sig = None                 # current display signature (set of monitor rects)

        outer = tk.Frame(root, bg=BG, highlightthickness=1, highlightbackground="#3a3d42")
        outer.pack(fill="both", expand=True)

        # ---- title bar (drag handle) -------------------------------------
        bar = tk.Frame(outer, bg=BG)
        bar.pack(fill="x", padx=self.S(8), pady=(self.S(6), self.S(2)))
        title = tk.Label(bar, text="Claude Quota", bg=BG, fg=FG,
                         font=("Segoe UI Semibold", 9))
        title.pack(side="left")

        btn_close = tk.Label(bar, text="✕", bg=BG, fg=FG_DIM,
                             font=("Segoe UI", 9), cursor="hand2")
        btn_close.pack(side="right", padx=(self.S(6), 0))
        btn_close.bind("<Button-1>", lambda e: self.quit())

        btn_cfg = tk.Label(bar, text="⚙", bg=BG, fg=FG_DIM,
                           font=("Segoe UI", 10), cursor="hand2")
        btn_cfg.pack(side="right", padx=(self.S(6), 0))
        btn_cfg.bind("<Button-1>", lambda e: self.toggle_settings())

        btn_ref = tk.Label(bar, text="⟳", bg=BG, fg=FG_DIM,
                           font=("Segoe UI", 10), cursor="hand2")
        btn_ref.pack(side="right")
        btn_ref.bind("<Button-1>", lambda e: self.refresh_async())

        btns = [btn_close, btn_ref, btn_cfg]
        if DOCK_AVAILABLE:
            btn_dock = tk.Label(bar, text="⚓", bg=BG, fg=FG_DIM,
                                font=("Segoe UI Symbol", 9), cursor="hand2")
            btn_dock.pack(side="right", padx=(0, self.S(6)))
            btn_dock.bind("<Button-1>", lambda e: self.fix_dock())
            btns.append(btn_dock)

        self._bind_drag(bar, title)
        for b in btns:
            b.bind("<Enter>", lambda e, b=b: b.config(fg=FG))
            b.bind("<Leave>", lambda e, b=b: b.config(fg=FG_DIM))

        # ---- rows --------------------------------------------------------
        self.body = tk.Frame(outer, bg=BG)
        self.body.pack(fill="both", expand=True, padx=self.S(8), pady=(self.S(2), self.S(4)))
        self.row_widgets = {}

        # ---- esoul agent indicator (hidden while no agent is installed) ---
        self.esoul_row = tk.Frame(outer, bg=BG)
        tk.Label(self.esoul_row, text="esoul", bg=BG, fg=FG_DIM, width=9, anchor="w",
                 font=("Segoe UI", 8)).pack(side="left")
        d = self.S(9)
        self.esoul_dot = tk.Canvas(self.esoul_row, width=d, height=d, bg=BG,
                                   highlightthickness=0)
        self.esoul_dot.pack(side="left", padx=(self.S(2), self.S(6)))
        self._esoul_oval = self.esoul_dot.create_oval(0, 0, d - 1, d - 1,
                                                      fill=FG_DIM, width=0)
        self.esoul_text = tk.Label(self.esoul_row, text="", bg=BG, fg=FG_DIM,
                                   font=("Segoe UI", 8), anchor="w")
        self.esoul_text.pack(side="left")
        self._bind_drag(self.esoul_row, self.esoul_text, self.esoul_dot)
        self._esoul = None                  # latest probe sample (set by the worker)
        self._esoul_shown = False
        self._esoul_pulse = False
        self._esoul_busy_since = None       # start of the current in-use period
        self._esoul_busy_what = set()       # everything seen during that period
        self._esoul_alive = None

        # ---- dock fix status (shown only while a fix runs and shortly after) --
        self.dock_row = tk.Frame(outer, bg=BG)
        tk.Label(self.dock_row, text="dock", bg=BG, fg=FG_DIM, width=9, anchor="w",
                 font=("Segoe UI", 8)).pack(side="left")
        self.dock_dot = tk.Canvas(self.dock_row, width=d, height=d, bg=BG,
                                  highlightthickness=0)
        self.dock_dot.pack(side="left", padx=(self.S(2), self.S(6)))
        self._dock_oval = self.dock_dot.create_oval(0, 0, d - 1, d - 1,
                                                    fill=FG_DIM, width=0)
        self.dock_text = tk.Label(self.dock_row, text="", bg=BG, fg=FG,
                                  font=("Segoe UI", 8), anchor="w", justify="left")
        self.dock_text.pack(side="left")
        for w in (self.dock_row, self.dock_dot, self.dock_text):
            w.bind("<Button-1>", lambda e: self._dock_hide())   # click = dismiss
        self._dock_busy = False
        self._dock_shown = False
        self._dock_hide_id = None

        # ---- settings expander (hidden until ⚙) --------------------------
        self.settings = tk.Frame(outer, bg=BG)
        srow = tk.Frame(self.settings, bg=BG)
        srow.pack(fill="x", padx=self.S(8), pady=(self.S(2), self.S(2)))
        tk.Label(srow, text="Opacity", bg=BG, fg=FG_DIM,
                 font=("Segoe UI", 8)).pack(side="left")
        tk.Label(srow, text="Min", bg=BG, fg=FG_DIM,
                 font=("Segoe UI", 7)).pack(side="left", padx=(self.S(6), self.S(2)))
        # custom slider: a visible pill thumb with the % value drawn inside it
        self._sl_w, self._sl_h, self._sl_px = self.S(150), self.S(20), self.S(20)
        self.alpha_canvas = tk.Canvas(srow, width=self._sl_w, height=self._sl_h,
                                      bg=BG, highlightthickness=0, cursor="hand2")
        self.alpha_canvas.pack(side="left")
        self.alpha_canvas.bind("<Button-1>", lambda e: self._slider_from_x(e.x))
        self.alpha_canvas.bind("<B1-Motion>", lambda e: self._slider_from_x(e.x))
        tk.Label(srow, text="Max", bg=BG, fg=FG_DIM,
                 font=("Segoe UI", 7)).pack(side="left", padx=(self.S(2), 0))
        btn_center = tk.Label(self.settings, text="Reset position to center",
                              bg=BG, fg=FG_DIM, font=("Segoe UI", 8), cursor="hand2")
        btn_center.pack(anchor="w", padx=self.S(8), pady=(0, self.S(4)))
        btn_center.bind("<Button-1>", lambda e: self.center())
        btn_center.bind("<Enter>", lambda e: btn_center.config(fg=FG))
        btn_center.bind("<Leave>", lambda e: btn_center.config(fg=FG_DIM))

        # ---- footer ------------------------------------------------------
        self.footer = tk.Label(outer, text="loading…", bg=BG, fg=FG_DIM,
                               font=("Segoe UI", 7), anchor="w")
        self.footer.pack(fill="x", padx=self.S(8), pady=(0, self.S(5)))
        self._bind_drag(self.footer)

        self._restore_pos()                 # also restores cfg_alpha
        self._draw_slider()
        self._apply_alpha(self.cfg_alpha)
        hide_from_taskbar(root)
        self._hwnd = window_hwnd(root)
        self._topmost_age = 0               # ms since the last unconditional re-assert
        self._pin_topmost(force=True)

        self._tick()                        # 1s UI tick (countdowns)
        self._hover_tick()                  # ~120ms hover/opacity poll
        self._topmost_tick()                # keeps the window genuinely on top
        self._pump_commands()               # ~80ms poll of the tray-action inbox
        self.root.after(300, self._init_monitors)   # snap to right monitor + watch changes
        self.refresh_async()
        threading.Thread(target=self._esoul_worker, daemon=True).start()

    # -- cross-thread command inbox (tray runs in another thread) ----------
    def post(self, cmd):
        """Called from the tray thread; safe (Queue is thread-safe)."""
        self._cmd_q.put(cmd)

    def _pump_commands(self):
        try:
            while True:
                cmd = self._cmd_q.get_nowait()
                if cmd == "center":
                    self.center()
                elif cmd == "quit":
                    self.quit()
                    return
                elif cmd == "dock":
                    self.fix_dock()
                elif cmd == "dock_done":
                    self._dock_busy = False
                    self._dock_hide_id = self.root.after(DOCK_SHOW_MS, self._dock_hide)
                elif isinstance(cmd, tuple) and cmd[0] == "dock_msg":
                    self._dock_show(cmd[1], cmd[2])
        except queue.Empty:
            pass
        self.root.after(80, self._pump_commands)

    # -- dock fix (Lenovo 40B0, see ~/.claude/skills/fix-dock) -------------
    def fix_dock(self):
        if self._dock_busy or not DOCK_AVAILABLE:
            return
        self._dock_busy = True
        if self._dock_hide_id:
            self.root.after_cancel(self._dock_hide_id)
            self._dock_hide_id = None
        self._dock_show(BLUE, "checking…")
        threading.Thread(target=self._dock_worker, daemon=True).start()

    def _dock_worker(self):
        """Off the Tk thread: results go back through the command inbox."""
        try:
            msg = dock_fix_outcome(dock_router_present, dock_usb_present, run_dock_fix,
                                   lambda dot, text: self.post(("dock_msg", dot, text)),
                                   kick_display=(run_display_kick
                                                 if os.path.exists(DISPLAY_KICK) else None))
        except Exception as e:
            msg = (RED, f"error: {e}"[:60])
        self.post(("dock_msg",) + msg)
        self.post("dock_done")

    def _dock_show(self, dot, text):
        if not self._dock_shown:
            self.dock_row.pack(fill="x", padx=self.S(8), pady=(0, self.S(4)),
                               before=self.footer)
            self._dock_shown = True
        self.dock_dot.itemconfig(self._dock_oval, fill=dot)
        self.dock_text.config(text=text)

    def _dock_hide(self):
        if self._dock_busy:
            return
        if self._dock_hide_id:
            self.root.after_cancel(self._dock_hide_id)
            self._dock_hide_id = None
        if self._dock_shown:
            self.dock_row.pack_forget()
            self._dock_shown = False

    # -- settings / transparency ------------------------------------------
    def toggle_settings(self):
        self._settings_open = not self._settings_open
        if self._settings_open:
            self.settings.pack(fill="x", before=self.footer)
        else:
            self.settings.pack_forget()
        self.root.update_idletasks()

    def _draw_slider(self):
        c = self.alpha_canvas
        c.delete("all")
        W, H, px = self._sl_w, self._sl_h, self._sl_px
        midy = H // 2
        val = int(round(self.cfg_alpha * 100))
        c.create_line(px, midy, W - px, midy, fill=BG_BAR,
                      width=max(2, self.S(4)), capstyle="round")
        t = (val - 30) / 70.0
        cx = px + t * (W - 2 * px)
        tw, th = self.S(34), self.S(16)
        c.create_rectangle(cx - tw / 2, midy - th / 2, cx + tw / 2, midy + th / 2,
                           fill="#c7ccd1", outline="#8a9099", width=1)
        c.create_text(cx, midy, text=str(val), fill="#1e1f22",
                      font=("Segoe UI Semibold", 8))

    def _slider_from_x(self, ex):
        W, px = self._sl_w, self._sl_px
        t = (ex - px) / max(1, (W - 2 * px))
        t = min(1.0, max(0.0, t))
        self.cfg_alpha = max(0.30, min(1.0, (30 + round(t * 70)) / 100.0))
        self._draw_slider()
        if not self._pointer_inside():      # live preview only when mouse away
            self._apply_alpha(self.cfg_alpha)
        self._save_pos()

    def _apply_alpha(self, a):
        if a == self._cur_alpha:
            return
        self._cur_alpha = a
        try:
            self.root.attributes("-alpha", a)
        except Exception:
            pass

    def _pointer_inside(self):
        try:
            x, y = self.root.winfo_pointerxy()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            return rx <= x < rx + w and ry <= y < ry + h
        except Exception:
            return False

    def _hover_tick(self):
        # hover -> fully opaque; mouse away -> configured alpha
        self._apply_alpha(1.0 if self._pointer_inside() else self.cfg_alpha)
        self.root.after(120, self._hover_tick)

    # -- staying on top ----------------------------------------------------
    def _pin_topmost(self, force=False):
        """Make sure we are still in the topmost band AND at the front of it.

        Checking the ex-style alone is not enough: another app going topmost
        later lands above us inside the same band while our style stays set,
        which is exactly how the widget kept ending up hidden. So we also
        re-assert the z-order outright every TOPMOST_FORCE_MS."""
        hwnd = getattr(self, "_hwnd", 0) or window_hwnd(self.root)
        self._hwnd = hwnd
        if not hwnd:
            return
        if force or not is_topmost(hwnd):
            raise_topmost(hwnd)
            self._topmost_age = 0
            try:
                self.root.attributes("-topmost", True)   # keep Tk's own view in sync
            except Exception:
                pass

    def _topmost_tick(self):
        self._topmost_age += TOPMOST_TICK_MS
        self._pin_topmost(force=self._topmost_age >= TOPMOST_FORCE_MS)
        self.root.after(TOPMOST_TICK_MS, self._topmost_tick)

    # -- positioning -------------------------------------------------------
    def center(self):
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = self.root.winfo_width() or self.root.winfo_reqwidth()
        h = self.root.winfo_height() or self.root.winfo_reqheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        self.root.geometry(f"+{x}+{y}")
        self.root.update_idletasks()      # commit the move BEFORE touching topmost,
        self._pin_topmost(force=True)     # otherwise overrideredirect reverts it
        self._save_pos()

    # -- dragging ----------------------------------------------------------
    def _start_drag(self, e):
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _on_drag(self, e):
        x = e.x_root - self._drag[0]
        y = e.y_root - self._drag[1]
        self.root.geometry(f"+{x}+{y}")

    def _end_drag(self, e):
        self._save_pos()

    def _bind_drag(self, *widgets):
        for w in widgets:
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._end_drag)

    def _load_settings(self):
        try:
            with open(POS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _restore_pos(self):
        data = self._load_settings()
        if "alpha" in data:
            try:
                self.cfg_alpha = max(0.30, min(1.0, float(data["alpha"])))
            except Exception:
                pass
        # initial absolute guess (last known); _init_monitors() then snaps it to
        # the correct monitor using the per-monitor fraction.
        try:
            x, y = int(data.get("x", 80)), int(data.get("y", 80))
        except Exception:
            x, y = 80, 80
        self.root.geometry(f"+{x}+{y}")

    def _save_pos(self):
        try:
            data = self._load_settings()
            winx, winy = self.root.winfo_x(), self.root.winfo_y()
            data["x"], data["y"] = winx, winy
            data["alpha"] = round(self.cfg_alpha, 3)
            mon = monitor_of_window(self.root.winfo_id())
            if mon:
                mx, my, mw, mh = mon
                if mw and mh:
                    fx = min(1.0, max(0.0, (winx - mx) / mw))
                    fy = min(1.0, max(0.0, (winy - my) / mh))
                    frac = {"fx": round(fx, 4), "fy": round(fy, 4)}
                    data.setdefault("mon", {})[f"{mx},{my},{mw},{mh}"] = frac
                    data["last"] = frac          # used to seed a brand-new monitor
            with open(POS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception:
            pass

    # -- per-monitor placement & display-change handling -------------------
    def _place_on_current_monitor(self, prefer_saved=True):
        """Position the window using the fraction saved for its current monitor;
        if that monitor is new (unseen), use the last-known fraction recomputed
        against the new monitor's size."""
        mon = monitor_of_window(self.root.winfo_id())
        if not mon:
            return
        mx, my, mw, mh = mon
        if not (mw and mh):
            return
        data = self._load_settings()
        key = f"{mx},{my},{mw},{mh}"
        frac = None
        if prefer_saved:
            frac = (data.get("mon", {}) or {}).get(key)
        if frac is None:
            frac = data.get("last")             # new monitor -> reuse relative spot
        if not frac:
            return
        self.root.update_idletasks()
        ww = self.root.winfo_width() or self.root.winfo_reqwidth()
        wh = self.root.winfo_height() or self.root.winfo_reqheight()
        x = int(round(mx + float(frac["fx"]) * mw))
        y = int(round(my + float(frac["fy"]) * mh))
        x = max(mx, min(x, mx + mw - ww))       # keep fully on this monitor
        y = max(my, min(y, my + mh - wh))
        self.root.geometry(f"+{x}+{y}")
        self.root.update_idletasks()
        self._pin_topmost(force=True)

    def _init_monitors(self):
        self._mon_sig = tuple(sorted(all_monitor_rects()))
        self._place_on_current_monitor(prefer_saved=True)
        self._save_pos()
        self._monitor_poll()

    def _monitor_poll(self):
        # React only to actual display reconfiguration (new/removed monitor,
        # resolution change). User drags don't change the signature, so they're
        # never overridden — they just update that monitor's saved fraction.
        try:
            sig = tuple(sorted(all_monitor_rects()))
            if self._mon_sig is not None and sig != self._mon_sig:
                self._mon_sig = sig
                self.root.after(400, self._on_display_changed)
            else:
                self._mon_sig = sig
        except Exception:
            pass
        self.root.after(2500, self._monitor_poll)

    def _on_display_changed(self):
        self._place_on_current_monitor(prefer_saved=True)
        self._save_pos()

    def quit(self):
        self._save_pos()
        if self.tray:
            self.tray.stop()
        self.root.destroy()

    # -- data fetch (threaded) --------------------------------------------
    def refresh_async(self):
        threading.Thread(target=self._do_fetch, daemon=True).start()

    def _do_fetch(self):
        detail = None                     # traceback, for the unexplained kind only
        try:
            result = {"data": fetch_usage()}
        except AuthError as ex:
            result = {"auth": str(ex)}
        except TransientError as ex:
            result = {"transient": str(ex), "retry_after": ex.retry_after,
                      "net": ex.net}
        except urllib.error.HTTPError as ex:
            if ex.code in (401, 403):
                # already retried with a freshly refreshed token — so this is real
                result = {"auth": "not authorized — run `claude` to sign in again"}
            elif ex.code == 429 or ex.code >= 500:
                note = "rate-limited (429)" if ex.code == 429 else f"server {ex.code}"
                result = {"transient": note, "retry_after": retry_after_secs(ex)}
            else:
                result = {"transient": f"HTTP {ex.code}", "retry_after": 0}
        except Exception as ex:
            # Naming the exception matters: "no connection" reads like the Wi-Fi
            # is down, but the very same catch-all fires when the socket is
            # blocked by something local (AV, a sandboxed parent process) or when
            # the response doesn't parse — and those need a different fix.
            detail = traceback.format_exc()
            result = {"transient": f"no connection ({type(ex).__name__})",
                      "retry_after": 0, "net": True}
        note = result.get("auth") or result.get("transient")
        if note:
            log_fetch_error(note, detail)
        self.root.after(0, lambda: self._apply_fetch(result))

    def _apply_fetch(self, result):
        if "data" in result:
            self.data = add_fable(result["data"])
            self.error = self.transient = None
            self.backoff = 0
            self.last_update = datetime.datetime.now()
            delay = REFRESH_SEC + random.randint(0, JITTER_SEC)
        elif "auth" in result:
            self.error = result["auth"]
            self.transient = None
            self.backoff = 0
            delay = REFRESH_SEC
        else:
            self.transient = result["transient"]
            # a connectivity failure never touched the server, so retrying soon
            # is polite — and the outage is often already over (resume from sleep)
            base = NET_BACKOFF if result.get("net") else REFRESH_SEC
            self.backoff = min(MAX_BACKOFF, max(self.backoff * 2, base))
            delay = max(result.get("retry_after", 0), self.backoff)
        self._render()
        self._arm_next(delay)

    def _arm_next(self, delay_sec):
        if self._timer_id is not None:
            try:
                self.root.after_cancel(self._timer_id)
            except Exception:
                pass
        self._timer_id = self.root.after(int(delay_sec * 1000), self._scheduled_fetch)

    def _scheduled_fetch(self):
        self._timer_id = None
        self.refresh_async()

    # -- rendering ---------------------------------------------------------
    def _sev_for(self, data, key):
        if key == "seven_day_fable":
            return (data.get(key) or {}).get("severity")
        kind = {"five_hour": "session", "seven_day": "weekly_all",
                "seven_day_sonnet": "weekly_scoped",
                "seven_day_opus": "weekly_scoped"}.get(key)
        for l in (data.get("limits") or []):
            if l.get("kind") == kind:
                return l.get("severity")
        return None

    def _ensure_row(self, key, label):
        if key in self.row_widgets:
            return self.row_widgets[key]
        fr = tk.Frame(self.body, bg=BG)
        fr.pack(fill="x", pady=self.S(2))
        lab = tk.Label(fr, text=label, bg=BG, fg=FG_DIM, width=9, anchor="w",
                       font=("Segoe UI", 8))
        lab.pack(side="left")
        canvas = tk.Canvas(fr, width=self.S(120), height=self.S(10), bg=BG_BAR,
                           highlightthickness=0)
        canvas.pack(side="left", padx=(self.S(2), self.S(6)))
        val = tk.Label(fr, bg=BG, fg=FG, font=("Segoe UI", 8), width=14, anchor="w")
        val.pack(side="left")
        self._bind_drag(fr, lab)
        self.row_widgets[key] = {"fr": fr, "canvas": canvas, "val": val}
        return self.row_widgets[key]

    def _render(self):
        if not self.data:
            note = self.error or self.transient or "loading…"
            warn = bool(self.error or self.transient)
            for r in self.row_widgets.values():
                r["fr"].pack_forget()
            self.footer.config(text=("⚠ " + note) if warn else note,
                               fg=ORANGE if warn else FG_DIM)
            self.root.update_idletasks()
            return

        d = self.data or {}
        for key, label in self.rows:
            node = d.get(key)
            if key == "seven_day_fable" and not node:
                # plan without a Fable quota: hide the row instead of showing n/a
                if key in self.row_widgets:
                    self.row_widgets[key]["fr"].pack_forget()
                continue
            r = self._ensure_row(key, label)
            r["fr"].pack(fill="x", pady=self.S(2))
            if not node or node.get("utilization") is None:
                r["canvas"].delete("all")
                r["val"].config(text="n/a", fg=FG_DIM)
                r.pop("_reset", None)
                continue
            pct = float(node["utilization"])
            sev = self._sev_for(d, key)
            col = color_for(pct, sev)
            c = r["canvas"]
            c.delete("all")
            w = int(self.S(120) * min(pct, 100) / 100.0)
            c.create_rectangle(0, 0, w, self.S(10), fill=col, width=0)
            reset = parse_reset(node.get("resets_at"))
            r["_reset"] = reset
            r["val"].config(text=f"{pct:.0f}%  ·  {fmt_clock(reset)}", fg=FG)
        self._update_countdowns()
        upd = self.last_update.strftime("%H:%M:%S") if self.last_update else "?"
        if self.error:
            self.footer.config(text=f"⚠ {self.error}", fg=RED)
        elif self.transient:
            self.footer.config(text=f"⚠ {self.transient} · stale, last {upd}", fg=ORANGE)
        else:
            self.footer.config(text=f"free /api/oauth/usage · {upd}", fg=FG_DIM)
        self.root.update_idletasks()

    def _update_countdowns(self):
        for key, _ in self.rows:
            r = self.row_widgets.get(key)
            if not r or "_reset" not in r or not r["fr"].winfo_ismapped():
                continue
            node = (self.data or {}).get(key) or {}
            pct = node.get("utilization")
            if pct is None:
                continue
            eta = fmt_eta(r["_reset"])
            r["val"].config(text=f"{float(pct):.0f}%  ·  in {eta}")

    # -- esoul agent indicator --------------------------------------------
    def _esoul_worker(self):
        """Samples off the Tk thread; the UI tick only reads self._esoul (a
        single attribute assignment, so no lock is needed)."""
        probe = EsoulProbe()
        while True:
            try:
                self._esoul = probe.sample()
            except Exception:
                log_fetch_error("esoul probe failed", traceback.format_exc())
                time.sleep(60)            # don't spin on a persistent failure
            time.sleep(ESOUL_POLL_SEC)

    def _esoul_render(self):
        st = self._esoul
        if not st or not st["installed"]:
            if self._esoul_shown:
                self.esoul_row.pack_forget()
                self._esoul_shown = False
            return
        if not self._esoul_shown:
            self.esoul_row.pack(fill="x", padx=self.S(8), pady=(0, self.S(4)),
                                before=self.footer)
            self._esoul_shown = True

        self._esoul_log(st)
        busy = esoul_in_use(st)
        if not st["alive"]:
            dot, text, fg = ORANGE, "agent not running", FG_DIM
        elif busy:
            self._esoul_pulse = not self._esoul_pulse
            dot = BLUE if self._esoul_pulse else BLUE_DIM
            text, fg = "in use · " + esoul_describe(st), FG
        elif st["claude"]:
            dot, text, fg = BLUE_DIM, "idle · " + _n("Claude", st["claude"]) + " open", FG_DIM
        else:
            dot, text, fg = GREEN, "ready", FG_DIM
        self.esoul_dot.itemconfig(self._esoul_oval, fill=dot)
        if self.esoul_text.cget("text") != text:
            self.esoul_text.config(text=text, fg=fg)
        elif self.esoul_text.cget("fg") != fg:
            self.esoul_text.config(fg=fg)

    def _esoul_log(self, st):
        """One line when esoul starts using the agent, one when it stops (with
        how long and what for), plus agent up/down — the answer to "when was
        it used?" that the agent itself never writes down."""
        alive = bool(st["alive"])
        if self._esoul_alive is not None and alive != self._esoul_alive:
            log_esoul("agent running" if alive else "agent stopped (no heartbeat)")
        self._esoul_alive = alive

        busy = esoul_in_use(st)
        what = esoul_describe(st)
        if busy and self._esoul_busy_since is None:
            self._esoul_busy_since = time.time()
            self._esoul_busy_what = set(what.split(", "))
            log_esoul(f"in use: {what}")
        elif busy:
            new = set(what.split(", ")) - self._esoul_busy_what
            if new:
                self._esoul_busy_what |= new
                log_esoul(f"  + {', '.join(sorted(new))}")
        elif self._esoul_busy_since is not None:
            secs = int(time.time() - self._esoul_busy_since)
            log_esoul(f"idle again after {secs // 60}m {secs % 60:02d}s")
            self._esoul_busy_since = None
            self._esoul_busy_what = set()

    def _tick(self):
        self._esoul_render()
        # Tk timers don't run while the machine is suspended, so a wall clock
        # that jumped far ahead between two 1s ticks means we just woke up. The
        # access token is likely expired AND the NIC/DNS aren't up yet, which is
        # exactly how the widget used to get stuck on "token refresh: URLError"
        # for a whole backoff period. Start over instead: clean slate, short wait.
        now = time.time()
        if now - self._last_tick > WAKE_GAP:
            self.backoff = 0
            self._arm_next(WAKE_DELAY)
        self._last_tick = now
        if self.data:
            self._update_countdowns()
        self.root.after(1000, self._tick)


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Claude quota always-on-top widget")
    ap.add_argument("--opus", action="store_true",
                    help="also show the 7d Opus row (hidden by default)")
    args = ap.parse_args()

    lock = single_instance_lock()
    if lock is None:
        return

    _enable_dpi_awareness()
    root = tk.Tk()
    root.title("Claude Quota")
    widget = QuotaWidget(root, show_opus=args.opus)

    # tray icon: actions marshal back onto the Tk thread via .after()
    tray = TrayIcon(
        "Claude Quota",
        ICON_FILE,
        on_reset=lambda: widget.post("center"),
        on_close=lambda: widget.post("quit"),
        on_toggle=None,
        on_dock=(lambda: widget.post("dock")) if DOCK_AVAILABLE else None,
    )
    widget.tray = tray
    tray.start()

    try:
        root.mainloop()
    finally:
        try:
            tray.stop()
        except Exception:
            pass
        lock.close()


if __name__ == "__main__":
    main()
