param([string]$AppRoot, [string]$BuildRoot, [string]$Scenario)
$ErrorActionPreference = 'Stop'
$env:STREAMCLIP_BUILD_FIXTURE = $BuildRoot
$env:STREAMCLIP_BUILD_SCENARIO = $Scenario
$env:LIVECLIP_TEST_FFMPEG = 'offline'
$fakePython = Join-Path $BuildRoot 'fake-python.ps1'
@'
$values = [string[]]$args
if ($values[0] -like '*history.py') {
    & $env:STREAMCLIP_TEST_PYTHON @values
    return
}
if ($values[0] -eq '-m' -and $values[1] -eq 'PyInstaller') {
    $values | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $env:STREAMCLIP_BUILD_FIXTURE 'args.json')
    $name = $values[[Array]::IndexOf($values, '--name') + 1]
    $dist = $values[[Array]::IndexOf($values, '--distpath') + 1]
    [IO.File]::WriteAllText((Join-Path $dist ($name + '.exe')), 'candidate')
}
$global:LASTEXITCODE = if ($env:STREAMCLIP_BUILD_SCENARIO -eq 'builder-failed' -and $values[0] -eq '-m') { 23 }
    elseif ($env:STREAMCLIP_BUILD_SCENARIO -eq 'archive-failed' -and $values[1] -like '*Packaged QML*') { 21 }
    elseif ($env:STREAMCLIP_BUILD_SCENARIO -eq 'runtime-failed' -and $values[1] -like '*_runtime_ok*') { 22 }
    elseif ($env:STREAMCLIP_BUILD_SCENARIO -eq 'dll-failed' -and $values[1] -like '*transcribe.dll*') { 24 }
    elseif ($env:STREAMCLIP_BUILD_SCENARIO -eq 'updater-failed' -and $values[0] -eq '-c' -and $values[-1] -like '*install-update.ps1') { 19 }
    else { 0 }
'@ | Set-Content -LiteralPath $fakePython
function Get-Command([string]$Name) {
    if ($Name -ne 'python') { throw "Unexpected command lookup $Name" }
    [PSCustomObject]@{Source=$fakePython}
}
function Get-Process {
    if ($Scenario -eq 'running') { [PSCustomObject]@{Path=(Join-Path $AppRoot 'StreamClip.exe')} }
}
function Stop-Process { throw 'Unexpected attempt to terminate the running app' }
function Start-Process([string]$FilePath, [string]$ArgumentList, [string]$WindowStyle, [switch]$PassThru) {
    if (!$PassThru -or $WindowStyle -ne 'Hidden' -or $FilePath -ne (Join-Path $BuildRoot 'dist/StreamClip.exe')) {
        throw 'Incorrect smoke executable or window mode'
    }
    if ([IO.File]::ReadAllText((Join-Path $AppRoot 'StreamClip.exe')) -ne 'previous') {
        throw 'Existing application was replaced before its candidate passed smoke tests'
    }
    Add-Content -LiteralPath (Join-Path $BuildRoot 'smokes.txt') -Value $ArgumentList
    $failed = ($Scenario -eq 'exe-failed' -and $ArgumentList -eq '--self-test') -or
              ($Scenario -eq 'song-failed' -and $ArgumentList.StartsWith('--song-self-test ')) -or
              ($Scenario -eq 'ui-failed' -and $ArgumentList -eq '--ui-self-test')
    $timeout = ($Scenario -eq 'exe-timeout' -and $ArgumentList -eq '--self-test') -or
               ($Scenario -eq 'song-timeout' -and $ArgumentList.StartsWith('--song-self-test ')) -or
               ($Scenario -eq 'ui-timeout' -and $ArgumentList -eq '--ui-self-test')
    $process = [PSCustomObject]@{ExitCode=if ($failed) { 17 } else { 0 }; TimedOut=$timeout}
    $process | Add-Member ScriptMethod WaitForExit { param($milliseconds) return $milliseconds -gt 0 -and !$this.TimedOut }
    $process | Add-Member ScriptMethod Kill { param($wholeTree)
        if (!$wholeTree -or !$this.TimedOut) { throw 'Unexpected kill scope' }
        [IO.File]::WriteAllText((Join-Path $env:STREAMCLIP_BUILD_FIXTURE 'timed-out'), 'candidate')
    }
    $process
}
# Exercise the relative build-root option and the script's actual staging,
# backup and replacement operations, all under the isolated fixture directory.
Push-Location (Split-Path -Parent $BuildRoot)
try {
    & (Join-Path $AppRoot 'build.ps1') -BuildRoot (Split-Path -Leaf $BuildRoot) | Out-Null
} finally {
    Pop-Location
}
