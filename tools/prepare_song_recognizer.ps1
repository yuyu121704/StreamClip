#requires -Version 7.0
[CmdletBinding()]
param(
    [string]$DataRoot = (Join-Path ([IO.Path]::GetTempPath()) 'StreamClip-tools'),
    [string]$OutputPath = (Join-Path $PSScriptRoot 'ncmrecognize.exe'),
    [switch]$VerifyOnly
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$sourceRevision = '5d7f00f8e9029adad5ec3219b5ef0be38d703a02'
$sourceProject = 'NeteaseCloudMusic-Audio-Recognize-Reverse'
$expectedBinary = 'BF7B35A133EFC43FDCF3D782056185198AB47CE7B64210252BA8AFE035885896'
$notice = Join-Path (Split-Path -Parent $PSScriptRoot) 'licenses\ncmrecognize-LICENSES.txt'
$destination = [IO.Path]::GetFullPath($OutputPath)

if (-not (Test-Path -LiteralPath $notice -PathType Leaf)) {
    throw 'Missing ncmrecognize license and source notices.'
}
if ((Test-Path -LiteralPath $destination -PathType Leaf) -and
    (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -eq $expectedBinary) {
    Write-Output $destination
    return
}

if ($VerifyOnly) { throw 'Missing or incorrect song recognizer. Run tools/prepare_song_recognizer.ps1 first.' }

$tempRoot = [IO.Path]::GetFullPath((Join-Path $DataRoot 'tmp'))
$downloadRoot = Join-Path $DataRoot 'downloads\streamclip-ncmrecognize'
$cacheRoot = Join-Path $DataRoot 'build-cache\streamclip-ncmrecognize'
$staging = Join-Path $tempRoot ("ncmrecognize-build-" + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $staging, $downloadRoot, $cacheRoot -Force
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$env:TMPDIR = $tempRoot

function Get-VerifiedArchive([string]$Name, [string]$Url, [string]$Hash) {
    $download = Join-Path $downloadRoot $Name
    if ((Test-Path -LiteralPath $download -PathType Leaf) -and
        (Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -eq $Hash) {
        return $download
    }
    $incoming = Join-Path $staging $Name
    Invoke-WebRequest -Uri $Url -OutFile $incoming -TimeoutSec 180
    if ((Get-FileHash -LiteralPath $incoming -Algorithm SHA256).Hash -ne $Hash) {
        throw "SHA256 mismatch for $Name."
    }
    [IO.File]::Move($incoming, $download, $true)
    return $download
}

try {
    $goArchive = Get-VerifiedArchive 'go1.27.4.windows-amd64.zip' `
        'https://go.dev/dl/go1.27.4.windows-amd64.zip' `
        '178AB98950AC69AB25069307DC6ADE79F3816E414CCE95B4DA166A115CDE1E7E'
    $sourceArchive = Get-VerifiedArchive "$sourceProject-$sourceRevision.zip" `
        "https://codeload.github.com/XiaoMengXinX/$sourceProject/zip/$sourceRevision" `
        'D6786327C2A95A95498DD7F1925B82BE2912911D66349EEB68460410BBF943A1'
    [IO.Compression.ZipFile]::ExtractToDirectory($goArchive, $staging)
    [IO.Compression.ZipFile]::ExtractToDirectory($sourceArchive, $staging)
    $source = Join-Path $staging "$sourceProject-$sourceRevision"
    $go = Join-Path $staging 'go\bin\go.exe'
    $env:GOROOT = Join-Path $staging 'go'
    $env:GOCACHE = Join-Path $cacheRoot 'build'
    $env:GOPATH = Join-Path $cacheRoot 'go'
    $env:GOMODCACHE = Join-Path $cacheRoot 'modules'
    $env:GOENV = 'off'
    $env:GOWORK = 'off'
    $env:GOTOOLCHAIN = 'local'
    $env:CGO_ENABLED = '0'
    $env:GOOS = 'windows'
    $env:GOARCH = 'amd64'
    $env:GOAMD64 = 'v1'
    $env:GOFLAGS = ''
    $env:GOEXPERIMENT = ''

    $built = Join-Path $staging 'ncmrecognize.exe'
    Push-Location -LiteralPath $source
    try {
        & $go build -mod=readonly -buildvcs=false -trimpath -ldflags '-s -w' -o $built ./cmd/ncmrecognize
        if ($LASTEXITCODE -ne 0) { throw "ncmrecognize build failed (exit $LASTEXITCODE)." }
    } finally {
        Pop-Location
    }
    if ((Get-FileHash -LiteralPath $built -Algorithm SHA256).Hash -ne $expectedBinary) {
        throw 'SHA256 mismatch for the built ncmrecognize executable.'
    }
    $targetDirectory = Split-Path -Parent $destination
    $null = New-Item -ItemType Directory -Path $targetDirectory -Force
    $pending = Join-Path $targetDirectory (".ncmrecognize-" + [guid]::NewGuid().ToString('N') + '.tmp')
    try {
        Copy-Item -LiteralPath $built -Destination $pending
        [IO.File]::Move($pending, $destination, $true)
    } finally {
        if (Test-Path -LiteralPath $pending -PathType Leaf) { Remove-Item -LiteralPath $pending }
    }
    Write-Output $destination
} finally {
    $resolved = (Resolve-Path -LiteralPath $staging).ProviderPath
    if ([IO.Path]::GetDirectoryName($resolved) -eq $tempRoot -and
        [IO.Path]::GetFileName($resolved) -match '^ncmrecognize-build-[a-f0-9]{32}$') {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
