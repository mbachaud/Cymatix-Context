<#
.SYNOPSIS
Installs the Rust version of Cymatix (cymatix-rs) for this user.

.DESCRIPTION
Downloads the program, checks its hash, puts it into
%LOCALAPPDATA%\Programs\Cymatix and adds that folder to the PATH of the user.
It never asks for admin rights. "cymatix-rs update" updates it.
#>
param(
    [string]$Version = "",
    [string]$Dir = "",
    [switch]$NoPath
)

# Everything is in a function, so that half a download does nothing.
function Install-Cymatix([string]$Version, [string]$Dir, [bool]$NoPath) {
    $ErrorActionPreference = "Stop"
    # Else each download draws a slow progress bar.
    $ProgressPreference = "SilentlyContinue"
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    if ($Version -and $Version -notmatch '^[0-9][0-9A-Za-z.+-]*$') { throw "$Version is no version" }
    if (-not [Environment]::Is64BitOperatingSystem) { throw "there is no program for 32-bit Windows" }
    # Windows on ARM runs this one, too.
    $system = "windows-x64"

    $base = $env:CYMATIX_RELEASES_URL
    if (-not $base) { $base = "https://github.com/mbachaud/Cymatix-Context/releases" }
    if ($base -notmatch '^(https://|http://(127\.0\.0\.1|localhost):)') { throw "$base is not a safe address" }
    $from = if ($Version) { "$base/download/v$Version" } else { "$base/latest/download" }

    if (-not $Dir) { $Dir = Join-Path $env:LOCALAPPDATA "Programs\Cymatix" }
    $null = New-Item -ItemType Directory -Force -Path $Dir
    $Dir = (Resolve-Path -LiteralPath $Dir).ProviderPath
    # On the same disk, so that the last step is only a new name.
    $work = Join-Path $Dir (".install-" + [Guid]::NewGuid().ToString("N"))
    $null = New-Item -ItemType Directory -Path $work
    try {
        $list = Join-Path $work "manifest.json"
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 60 -Uri "$from/manifest.json" -OutFile $list
        $one = (Get-Content -LiteralPath $list -Raw | ConvertFrom-Json).archives.$system
        if (-not $one -or $one.file -notmatch '^[0-9A-Za-z.+-]+\.zip$') { throw "this release has no program for $system" }

        Write-Output "Downloading $($one.file)"
        $archive = Join-Path $work $one.file
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 1200 -Uri "$from/$($one.file)" -OutFile $archive
        $hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
        if ($hash -ne $one.sha256) { throw "$($one.file) has another hash than the release says" }
        Expand-Archive -LiteralPath $archive -DestinationPath $work
        $new = Join-Path $work (Join-Path ($one.file -replace '\.zip$', '') "cymatix-rs.exe")
        $is = & $new --version
        if ($LASTEXITCODE -ne 0) { throw "the program does not run on this computer" }

        $program = Join-Path $Dir "cymatix-rs.exe"
        $old = $null
        if (Test-Path -LiteralPath $program) {
            # A program that runs cannot be written over, but it can be renamed.
            $old = Join-Path $Dir ("cymatix-rs.old-" + [Guid]::NewGuid().ToString("N").Substring(0, 8) + ".exe")
            Move-Item -LiteralPath $program -Destination $old
        }
        try {
            Move-Item -LiteralPath $new -Destination $program
        } catch {
            if ($old) { Move-Item -LiteralPath $old -Destination $program }
            throw
        }
        if ($old) { Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }
        [IO.File]::WriteAllText((Join-Path $Dir ".cymatix-rs-install.json"), "{`"installed_by`": `"install.ps1`"}`n")
        Write-Output "Installed $is in $Dir"
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }

    if ($NoPath) { return }
    # As it is written: what is in % signs must stay.
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
    try {
        $path = [string]$key.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $parts = $path -split ';' | Where-Object { $_ }
        if (($parts | ForEach-Object { [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') }) -notcontains $Dir.TrimEnd('\')) {
            $key.SetValue("Path", ((@($parts) + $Dir) -join ';'), [Microsoft.Win32.RegistryValueKind]::ExpandString)
            # Tells programs that run that a variable changed.
            [Environment]::SetEnvironmentVariable("CYMATIX_INSTALL_NOTE", $null, "User")
        }
    } finally {
        $key.Close()
    }
    Write-Output "Open a new terminal and start it with: cymatix-rs launcher"
}

Install-Cymatix -Version $Version -Dir $Dir -NoPath $NoPath.IsPresent
