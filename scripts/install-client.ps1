# Set up crunch for one engineer on Windows: bridge CLI, MCP server in Claude Code, the skill and its opt-in hook.
#   powershell -ExecutionPolicy Bypass -File scripts\install-client.ps1 http://gpu-box:8080 crk-yourkey
# Requires: uv, git and the Claude Code CLI (`claude`) on PATH.
param(
    [Parameter(Mandatory = $true)][string]$Url,
    [Parameter(Mandatory = $true)][string]$Key
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

foreach ($tool in "uv", "git", "claude") {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH" }
}

# 1. Bridge CLI (editable: `git pull` in this repo updates it).
uv tool install --force --editable "$Root\bridge"
if ($LASTEXITCODE -ne 0) { throw "uv tool install failed" }
$Crunch = (Get-Command crunch -ErrorAction SilentlyContinue).Source
if (-not $Crunch) { $Crunch = Join-Path $HOME ".local\bin\crunch.exe" }

# 2. Credentials (kept out of Claude Code's config), readable only by this user.
$CfgRoot = if ($env:XDG_CONFIG_HOME) { $env:XDG_CONFIG_HOME } else { Join-Path $HOME ".config" }
$Cfg = Join-Path $CfgRoot "crunch"
New-Item -ItemType Directory -Force -Path $Cfg | Out-Null
$CfgFile = Join-Path $Cfg "config.toml"
# UTF-8 without BOM: Python's tomllib rejects a BOM.
$content = "url = `"$Url`"`nkey = `"$Key`"`n"
if ($env:CRUNCH_UPDATE_URL) {
    $content += "update_url = `"$($env:CRUNCH_UPDATE_URL)`"`n"
}
[System.IO.File]::WriteAllText($CfgFile, $content, (New-Object System.Text.UTF8Encoding $false))
icacls $CfgFile /inheritance:r /grant:r "$($env:USERNAME):(F)" | Out-Null

# 3. MCP server for Claude Code (CLI and desktop app), available in every project.
try { claude mcp remove -s user crunch 2>$null | Out-Null } catch { }  # fine if it was not registered
claude mcp add -s user crunch -- $Crunch mcp
if ($LASTEXITCODE -ne 0) { throw "claude mcp add failed" }

# 4. Skill. A directory junction needs no admin rights or Developer Mode, unlike a symlink,
#    and still tracks the repo so updates apply.
$Skills = Join-Path $HOME ".claude\skills"
New-Item -ItemType Directory -Force -Path $Skills | Out-Null
$Link = Join-Path $Skills "crunch"
if (Test-Path $Link) { (Get-Item $Link).Delete() }   # removes the link only, never the repo's files
New-Item -ItemType Junction -Path $Link -Target (Join-Path $Root "skill\crunch") | Out-Null

# 5. SessionStart hook: tells Claude when a repo has opted in with `crunch enable`.
& $Crunch install-hook

# 6. Worktree preference: new worktree per task, or work in the branch the session is already on.
#    Override per repo later with `crunch worktree on|off`. $env:CRUNCH_WORKTREE=on|off skips the prompt.
$Ans = $env:CRUNCH_WORKTREE
if (-not $Ans -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
    $Reply = Read-Host "Should crunch always work in a new git worktree? [Y/n]"
    $Ans = if ($Reply -match '^[nN]') { "off" } else { "on" }
}
if (-not $Ans) { $Ans = "on" }
& $Crunch worktree $Ans --all-repos

& $Crunch doctor
Write-Host "Done. Restart Claude Code. crunch is off by default: run ``crunch enable`` in the root of each repo"
Write-Host "where you want it, or ask Claude to use crunch in a session."
