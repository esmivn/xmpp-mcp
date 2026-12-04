# Start the XMPP operator (a Claude Code session in channel mode) on Windows and
# keep it running.
#
# Runs in the current window: keep that window open (minimise it). To start it at
# login, put a shortcut in the Startup folder (see INSTALL.md). The script restarts
# the operator when Claude Code exits, and when xmpp-mcp stops writing its
# heartbeat (dead or hung: Claude Code doesn't restart it). Close the window or
# press Ctrl-C to stop. Activity is logged to supervisor.log in this folder.
#
# Claude Code asks to confirm "Loading development channels" on every start (and
# to trust this folder on the first). The script presses Enter for you when it
# can bring this window to the front; otherwise press Enter yourself.
#
# Lives in the operator folder, next to CLAUDE.md and routes.json.

Set-Location $PSScriptRoot
$Host.UI.RawUI.WindowTitle = "xmpp-operator"

# Started from inside another Claude Code session, the environment carries that
# session's markers, and with them channels are switched off. Channels are also
# gated by a feature flag that can't be fetched with telemetry / non-essential
# traffic disabled. Clear those for this process only.
$keep = @("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")
Get-ChildItem Env: | Where-Object {
    ($_.Name -like "CLAUDE*" -and $keep -notcontains $_.Name) -or
    $_.Name -in @("MCP_CONNECTION_NONBLOCKING", "DISABLE_TELEMETRY")
} | ForEach-Object {
    if ($_.Name -in @("DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")) {
        Write-Host "note: $($_.Name) is set; unsetting it for the operator, channels need it off"
    }
    Remove-Item "Env:$($_.Name)"
}
$env:MCP_PROTOCOL_NEGOTIATION = "legacy"

# Saved by setup when Claude Code isn't run as plain `claude` (--claude-cmd, a
# JSON array) or uses another config folder (--claude-config-dir).
$cmdFile = Join-Path $PSScriptRoot ".claude-cmd"
$launcher = if (Test-Path $cmdFile) { @(Get-Content $cmdFile -Raw | ConvertFrom-Json) } else { @("claude") }
$cfgFile = Join-Path $PSScriptRoot ".claude-config-dir"
if (Test-Path $cfgFile) { $env:CLAUDE_CONFIG_DIR = (Get-Content $cfgFile -Raw).Trim() }

$kickoff = "Start operator duty per CLAUDE.md: call whoami, read routes.json, check ListAgents, report in one line, then wait for events."
$claude = (Get-Command $launcher[0] -ErrorAction Stop).Source
function Quote([string]$a) { if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a } }
# `--` ends the channel list: Claude Code 2.1.33x reads every word after the
# option as another channel entry, the kickoff prompt included.
$argWords = @($launcher | Select-Object -Skip 1) + @("--dangerously-load-development-channels", "server:xmpp", "--", $kickoff)
$argLine = ($argWords | ForEach-Object { Quote $_ }) -join " "
$beat = Join-Path $PSScriptRoot ".xmpp-heartbeat.json"   # written every 20s by xmpp-mcp
$stale = 90         # no heartbeat for this long -> restart
$firstBeat = 600    # time allowed for the first heartbeat (first start: trust the folder)
$logFile = Join-Path $PSScriptRoot "supervisor.log"
$shell = New-Object -ComObject WScript.Shell

function Log([string]$msg) {
    Add-Content -Path $logFile -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg"
}

while ($true) {
    $started = Get-Date
    $proc = Start-Process -FilePath $claude -ArgumentList $argLine -NoNewWindow -PassThru
    Log "started (pid $($proc.Id))"

    # Answer the development-channels prompt, but only if this window really is
    # in front, so the keystroke can't land in another application.
    # First start also asks to trust this folder (setup created it); an extra
    # Enter at the normal prompt does nothing.
    # Pressed again later in case the first key came before the prompt listened.
    foreach ($wait in 8, 6, 8) {
        Start-Sleep -Seconds $wait
        if ($shell.AppActivate($PID)) { $shell.SendKeys("~") }
    }

    $reason = "claude exited"
    while (-not $proc.HasExited) {
        Start-Sleep -Seconds 15
        $last = $null
        if (Test-Path $beat) {
            $t = (Get-Item $beat).LastWriteTime
            if ($t -gt $started) { $last = $t }
        }
        $now = Get-Date
        if ($null -eq $last) {
            if (($now - $started).TotalSeconds -gt $firstBeat) {
                $reason = "no heartbeat $firstBeat s after start (is XMPP_CHANNEL=true registered in this folder?)"
                break
            }
        } elseif (($now - $last).TotalSeconds -gt $stale) {
            $reason = "heartbeat stale (xmpp-mcp dead or hung)"
            break
        }
    }
    if (-not $proc.HasExited) {
        taskkill /T /F /PID $proc.Id | Out-Null   # claude and its xmpp-mcp child
    }
    Log "restart: $reason"
    Start-Sleep -Seconds 5
}
