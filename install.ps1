# Installs or updates creality-live-mcp on Windows, for the current user only:
#   irm https://raw.githubusercontent.com/radzki/creality-live-mcp/main/install.ps1 | iex
# It installs uv if missing, installs the server with it, and adds the server to Claude Code if present.
# Set $env:CREALITY_LIVE_REF to install a branch other than main.

# This runs inside the user's own session: no "exit", and no variables or settings left behind.
& {
    # Not 'Stop': Windows PowerShell can treat a program's progress messages as errors. Results are checked below.
    $ErrorActionPreference = 'Continue'
    $repo = 'https://github.com/radzki/creality-live-mcp'
    $ref = if ($env:CREALITY_LIVE_REF) { $env:CREALITY_LIVE_REF } else { 'main' }

    function Find-Program([string[]]$Names, [string[]]$Folders) {
        $found = Get-Command $Names -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.Source }
        foreach ($folder in $Folders) {
            foreach ($name in $Names) {
                if ($folder -and (Test-Path (Join-Path $folder $name))) { return Join-Path $folder $name }
            }
        }
    }

    if ($env:OS -ne 'Windows_NT') { throw 'This installer is for Windows. See the README for Linux.' }

    # Creality Print
    $app = Get-ItemProperty -ErrorAction SilentlyContinue -Path @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
    ) | Where-Object { $_.DisplayName -like 'Creality Print*' } |
        Sort-Object { $_.DisplayVersion -as [version] } -Descending | Select-Object -First 1
    if (-not $app) {
        Write-Warning 'Creality Print was not found. Install version 7.3, or set CREALITY_LIVE_APP to its path.'
    } elseif ($app.DisplayVersion -notlike '7.3*') {
        Write-Warning "Found Creality Print $($app.DisplayVersion). This server was only tested with 7.3."
    } else {
        Write-Host "Found Creality Print $($app.DisplayVersion)."
    }

    # uv, in a separate process because its installer may call "exit"
    $uvFolders = @($env:UV_INSTALL_DIR, $env:XDG_BIN_HOME, "$env:USERPROFILE\.local\bin")
    $uv = Find-Program 'uv.exe' $uvFolders
    if (-not $uv) {
        Write-Host 'Installing uv from https://astral.sh/uv ...'
        & "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex' | Out-Host
        $uv = Find-Program 'uv.exe' $uvFolders
        if (-not $uv) { throw 'uv could not be installed. See https://docs.astral.sh/uv/getting-started/installation/' }
    }

    # The server, from GitHub's zip so that Git is not needed
    $server = Join-Path (& $uv tool dir --bin) 'creality-live-mcp.exe'
    if (Get-Process 'creality-live-mcp' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $server }) {
        throw 'The server is running, and Windows cannot replace a running program. Close your MCP clients (such as Claude Code) and run this again. Nothing was changed.'
    }
    Write-Host "Installing creality-live-mcp ($ref) ..."
    & $uv tool install --force --reinstall "creality-live-mcp @ $repo/archive/refs/heads/$ref.zip" | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw 'The server could not be installed; see the messages above.'
    }
    if (-not (Test-Path $server)) { throw "The server was installed but $server is missing." }

    # Claude Code. An existing entry is kept, since it may hold the user's own settings.
    $claude = Find-Program @('claude.exe', 'claude.cmd') @("$env:USERPROFILE\.local\bin")
    $registered = $false
    $otherEntry = $false
    if ($claude) {
        $entry = (& $claude mcp get creality-live 2>$null | Out-String)
        if ($LASTEXITCODE -eq 0) {
            if ($entry.Contains($server)) {
                $registered = $true
                Write-Host 'Claude Code already uses this server.'
            } else {
                $otherEntry = $true
                Write-Warning "Claude Code already has a creality-live server with another command, and it was left as is. To use this one, remove that entry with 'claude mcp remove creality-live' and run this installer again."
            }
        } else {
            & $claude mcp add --scope user creality-live -- $server | Out-Host
            $registered = $LASTEXITCODE -eq 0
            if (-not $registered) { Write-Warning 'The server could not be added to Claude Code; see the messages above.' }
        }
    }

    Write-Host ''
    Write-Host "Installed: $server"
    if ($registered) {
        Write-Host 'Restart Claude Code, then ask it to launch Creality Print.'
    } elseif (-not $otherEntry) {
        Write-Host 'Add this to the configuration of your MCP client:'
        Write-Host (@{ mcpServers = @{ 'creality-live' = @{ command = $server } } } | ConvertTo-Json -Depth 4)
    }
}
