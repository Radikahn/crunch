# Install crunch with: $env:CRUNCH_KEY='crk-...'; irm __UPDATE_URL__/install.ps1 | iex
param()

if (-not $env:CRUNCH_KEY) {
    Write-Error "Usage: \$env:CRUNCH_KEY='crk-...'; irm __UPDATE_URL__/install.ps1 | iex"
    exit 1
}

# Check prerequisites
$RequiredCommands = @("uv", "git", "tar")
foreach ($cmd in $RequiredCommands) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        Write-Error "Missing required command: $cmd"
        if ($cmd -eq "uv") {
            Write-Error "Install uv from https://docs.astral.sh/uv/"
        }
        exit 1
    }
}

# Determine data directory
if ($env:XDG_DATA_HOME) {
    $DataDir = Join-Path $env:XDG_DATA_HOME "crunch"
} else {
    $DataDir = Join-Path $HOME ".local\share\crunch"
}

# Get version info
$VersionUrl = "__UPDATE_URL__/version"
$Version = (Invoke-RestMethod -Uri $VersionUrl -UseBasicParsing).version
if (-not $Version) {
    Write-Error "Failed to fetch version"
    exit 1
}

# Download tarball to temporary location
$TempDir = New-TemporaryFile | % { Remove-Item $_; New-Item -ItemType Directory -Path $_ }
try {
    $TarballPath = Join-Path $TempDir "crunch.tar.gz"
    Invoke-WebRequest -Uri "__UPDATE_URL__/crunch.tar.gz" -OutFile $TarballPath -UseBasicParsing

    # Verify integrity
    $CalculatedVersion = (Get-FileHash -Path $TarballPath -Algorithm SHA256).Hash.Substring(0, 12)
    if ($CalculatedVersion -ne $Version) {
        Write-Error "Version mismatch: expected $Version, got $CalculatedVersion"
        exit 1
    }

    # Extract to data directory using a temporary directory first
    $ExtractDirNew = Join-Path $DataDir "src.new"
    $ExtractDir = Join-Path $DataDir "src"
    if (Test-Path $ExtractDirNew) { Remove-Item -Recurse -Force $ExtractDirNew }
    New-Item -ItemType Directory -Path $ExtractDirNew -Force | Out-Null
    tar -xzf $TarballPath -C $ExtractDirNew --strip-components=1

    # Move to final location atomically
    if (Test-Path $ExtractDir) { Remove-Item -Recurse -Force $ExtractDir }
    Move-Item -Path $ExtractDirNew -Destination $ExtractDir

    # Write version file
    $Version | Out-File -FilePath (Join-Path $ExtractDir "VERSION") -Encoding ASCII

    # Determine default CRUNCH_URL
    $UpdateUrl = "__UPDATE_URL__"
    $Uri = [uri]$UpdateUrl
    $BaseUrl = "$($Uri.Scheme)://$($Uri.Host)"
    $CrunchUrl = $env:CRUNCH_URL
    if (-not $CrunchUrl) {
        $CrunchUrl = "$BaseUrl:8080"
    }

    # Run install script
    $Env:CRUNCH_UPDATE_URL = "__UPDATE_URL__"
    & "$ExtractDir\scripts\install-client.ps1" -Url $CrunchUrl -Key $env:CRUNCH_KEY
    
    Write-Host "Installation complete! Run 'crunch doctor' to verify."
} finally {
    Remove-Item -Recurse -Force $TempDir
}