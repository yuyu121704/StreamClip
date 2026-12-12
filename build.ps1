param(
    [string]$BuildRoot = (Join-Path ([IO.Path]::GetTempPath()) 'StreamClip-build')
)

$ErrorActionPreference = 'Stop'
$appRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$buildRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BuildRoot)
$distRoot = Join-Path $buildRoot 'dist'
$appName = 'StreamClip'
$outputName = $appName + '.exe'
$outputPath = Join-Path $appRoot $outputName
New-Item -ItemType Directory -Force -Path $buildRoot, $distRoot | Out-Null
$taskTemp = Join-Path $buildRoot 'tmp'
New-Item -ItemType Directory -Force -Path $taskTemp | Out-Null
$env:PYINSTALLER_CONFIG_DIR = Join-Path $buildRoot 'cache'
$env:TEMP = $taskTemp
$env:TMP = $taskTemp
$env:TMPDIR = $taskTemp
$env:LIVECLIP_UI_TEST_OUTPUT = Join-Path $buildRoot 'ui-check'

& (Join-Path $appRoot 'tools/prepare_song_recognizer.ps1') -VerifyOnly | Out-Null

# Build first. Never stop an active recorder or remove unrelated executables.

# 避免构建工具 PATH 中的 Poppler ICU 覆盖 Qt 使用的 Windows ICU。
$taskPython = (Get-Command python).Source
$taskPythonRoot = Split-Path -Parent $taskPython
$taskOriginalPath = $env:PATH
try {
$env:PATH = "$taskPythonRoot;$taskPythonRoot\Scripts;$env:SystemRoot\System32;$env:SystemRoot"
$localHistory = Join-Path $buildRoot 'local_history.json'
& $taskPython (Join-Path $appRoot 'streamclip/history.py') (Join-Path $appRoot 'CHANGELOG.md') $localHistory
if ($LASTEXITCODE -ne 0) { throw 'Invalid release history' }
& $taskPython -c "import sys; sys.path.insert(0,sys.argv[1]); from streamclip.asr.moss_models import _runtime_ok; sys.exit(0 if _runtime_ok(True) else 1)" $appRoot
if ($LASTEXITCODE -ne 0) { throw 'Missing or incorrect MOSS runtime. See tools/moss-runtime/build.py and docs/development.md.' }
& $taskPython -m PyInstaller `
  --noconfirm `
  --clean `
  --onefile `
  --windowed `
  --name $appName `
  --exclude-module 'tkinter' `
  --exclude-module 'ttkbootstrap' `
  --exclude-module 'legacy' `
  --collect-binaries 'sherpa_onnx' `
  --add-binary ((Join-Path $appRoot 'tools\ncmrecognize.exe') + ';tools') `
  --upx-exclude 'transcribe.dll' `
  --add-binary ((Join-Path $appRoot 'tools\moss-runtime\transcribe.dll') + ';tools/moss-runtime') `
  --hidden-import 'PySide6.QtMultimedia' `
  --icon (Join-Path $appRoot 'assets\ui\app-icon.ico') `
  --add-data ((Join-Path $appRoot 'assets\ui') + ';assets/ui') `
  --add-data ((Join-Path $appRoot 'recordings.qml') + ';.') `
  --add-data ($localHistory + ';.') `
  --add-data ((Join-Path $appRoot 'prompts') + ';prompts') `
  --add-data ((Join-Path $appRoot 'WorkspacePages.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'SongCutsPage.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'GlossaryDialog.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'FormFields.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'ChoiceBox.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'ActionButton.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'ListEntry.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'PageTab.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'MediaFilters.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'LibraryEmpty.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'AppDialog.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'ClipEditor.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'translations\ui-test.qm') + ';translations') `
  --add-data ((Join-Path $appRoot 'RoundedField.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'RoundedImage.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'SegmentedBar.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'ToggleSwitch.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'SkinTransition.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'VersionPage.qml') + ';.') `
  --add-data ((Join-Path $appRoot 'install-update.ps1') + ';.') `
  --add-data ((Join-Path $appRoot 'THIRD_PARTY_NOTICES.md') + ';.') `
  --add-data ((Join-Path $appRoot 'licenses\hikami-go-LICENSE') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\qt-LGPL-3.0.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\ffmpeg-LGPL-2.1.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\pyav-LICENSE.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\lucide-LICENSE') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\ncmrecognize-LICENSES.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\sherpa-onnx-LICENSE.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\onnxruntime-LICENSE.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\onnxruntime-ThirdPartyNotices.txt') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\song-audio-models.md') + ';licenses') `
  --add-data ((Join-Path $appRoot 'licenses\moss-runtime.txt') + ';licenses') `
  --workpath (Join-Path $buildRoot 'build') `
  --specpath $buildRoot `
  --distpath $distRoot `
  (Join-Path $appRoot 'app.py')
} finally {
    $env:PATH = $taskOriginalPath
}

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$built = Join-Path $distRoot $outputName
# Verify every shipped visual resource, including absence of retired artwork.
& $taskPython -c "import sys; from pathlib import Path; from PyInstaller.archive.readers import CArchiveReader; archive = CArchiveReader(sys.argv[1]); root = Path(sys.argv[2]); sources = [*root.glob('*.qml'), *(p for p in (root / 'assets/ui').rglob('*') if p.is_file())]; expected = {str(p.relative_to(root)).replace('/', '\\') for p in sources}; actual = {n.replace('/', '\\') for n in archive.toc if n.replace('\\', '/').startswith('assets/ui/') or n.endswith('.qml') and '/' not in n.replace('\\', '/')}; assert expected == actual, (expected - actual, actual - expected); [None if archive.extract(str(p.relative_to(root))) == p.read_bytes() else sys.exit('Packaged resource differs: ' + p.name) for p in sources]; print('Packaged QML and artwork match source')" $built $appRoot
if ($LASTEXITCODE -ne 0) { throw 'Executable QML verification failed.' }
& $taskPython -c "import sys; from pathlib import Path; from PyInstaller.archive.readers import CArchiveReader; assert CArchiveReader(sys.argv[1]).extract('install-update.ps1') == Path(sys.argv[2]).read_bytes(); print('Packaged update helper matches source')" $built (Join-Path $appRoot 'install-update.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Executable update helper verification failed.' }
& $taskPython -c "import sys; from pathlib import Path; from PyInstaller.archive.readers import CArchiveReader; name = r'tools\moss-runtime\transcribe.dll'; sys.exit(0 if CArchiveReader(sys.argv[1]).extract(name) == (Path(sys.argv[2]) / name).read_bytes() else 1)" $built $appRoot
if ($LASTEXITCODE -ne 0) { throw 'Packaged MOSS runtime differs from source.' }
$check = Start-Process -FilePath $built -ArgumentList '--self-test' -WindowStyle Hidden -PassThru
if (-not $check.WaitForExit(120000)) { $check.Kill($true); throw 'Executable self-test timed out.' }
if ($check.ExitCode -ne 0) { throw "Executable self-test failed: $($check.ExitCode)" }
$modelDir = Join-Path $appRoot 'tools\song-models'
$songCheck = Start-Process -FilePath $built -ArgumentList ('--song-self-test "' + $modelDir + '"') -WindowStyle Hidden -PassThru
if (-not $songCheck.WaitForExit(120000)) { $songCheck.Kill($true); throw 'Executable song self-test timed out.' }
if ($songCheck.ExitCode -ne 0) { throw "Executable song self-test failed: $($songCheck.ExitCode)" }
if (-not $env:LIVECLIP_TEST_FFMPEG) {
    $bundledFfmpeg = Join-Path $appRoot 'tools\ffmpeg.exe'
    if (Test-Path -LiteralPath $bundledFfmpeg) {
        $env:LIVECLIP_TEST_FFMPEG = $bundledFfmpeg
    } else {
        $env:LIVECLIP_TEST_FFMPEG = (Get-Command ffmpeg -ErrorAction Stop).Source
    }
}
$uiCheck = Start-Process -FilePath $built -ArgumentList '--ui-self-test' -WindowStyle Hidden -PassThru
if (-not $uiCheck.WaitForExit(180000)) { $uiCheck.Kill($true); throw 'Executable Qt UI self-test timed out.' }
if ($uiCheck.ExitCode -ne 0) { throw "Executable Qt UI self-test failed: $($uiCheck.ExitCode)" }
$running = Get-Process -ErrorAction SilentlyContinue | Where-Object {
    try { $_.Path -eq $outputPath } catch { $false }
}
if ($running) { throw 'The app is still running. The verified new executable remains in the build directory.' }
$staged = Join-Path $appRoot ($appName + '.update.exe')
Copy-Item -LiteralPath $built -Destination $staged -Force
if (Test-Path -LiteralPath $outputPath) {
    $backup = Join-Path $buildRoot ($appName + '.before-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.exe')
    [System.IO.File]::Replace($staged, $outputPath, $backup)
} else {
    Move-Item -LiteralPath $staged -Destination $outputPath
}
# SHCNE_ASSOCCHANGED invalidates cached icons; UPDATEITEM alone can retain the old EXE icon.
& $taskPython -c "import ctypes; notify = ctypes.windll.shell32.SHChangeNotify; notify.argtypes = [ctypes.c_long, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]; notify.restype = None; notify(0x08000000, 0x1000, None, None)"
if ($LASTEXITCODE -ne 0) { throw 'Executable updated, but Shell icon cache refresh failed.' }
Write-Output ('Updated: ' + $outputPath)
Get-FileHash -LiteralPath $outputPath -Algorithm SHA256
