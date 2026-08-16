# Copy the widget from its INSTALL location into this repo.
#
# The install folder is the source of truth: shortcuts on the Desktop and in
# Startup point at it by absolute path, so the widget is edited and run there and
# never moved. This repo holds a published copy for history/distribution.
#
# Only the files below are copied. Everything else in the install folder is local
# state (saved position and opacity, __pycache__, tray_error.log, fetch_errors.log,
# .bak) and must NOT land in a public repo.

$ErrorActionPreference = 'Stop'

# Override with $env:QUOTA_WIDGET_HOME if the widget lives somewhere else.
$Install = $env:QUOTA_WIDGET_HOME
if (-not $Install) { $Install = Join-Path $HOME 'quota-widget' }
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

$Files = @(
  'quota_widget.pyw',
  'Start Quota Widget.vbs',
  'make_icon.py',
  'claude_quota.ico',
  'claude_quota_preview.png',
  'README.md'
)

if (-not (Test-Path $Install)) { throw "install folder not found: $Install" }

foreach ($f in $Files) {
  $src = Join-Path $Install $f
  if (-not (Test-Path $src)) { throw "missing in install folder: $f" }
  Copy-Item -LiteralPath $src -Destination (Join-Path $Here $f) -Force
  Write-Host "  copied  $f"
}

Write-Host "`nSynced from $Install"
Write-Host "Review with: git -C `"$(Split-Path -Parent $Here)`" status"
