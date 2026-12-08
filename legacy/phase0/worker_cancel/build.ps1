param(
    [string] $OpusPython,
    [string] $OpusPybindDirectory,
    [string] $BuildRoot,
    [string] $WheelSdk,
    [string] $OcctSource
)

$ErrorActionPreference = 'Stop'
$opusRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
if (-not $OpusPython) { $OpusPython = Join-Path $opusRoot '.venv\Scripts\python.exe' }
if (-not $OpusPybindDirectory) { $OpusPybindDirectory = Join-Path $opusRoot '.cache\pybind11-2.13.6\pybind11\share\cmake\pybind11' }
if (-not $BuildRoot) { $BuildRoot = Join-Path $opusRoot '.cache\opus-worker-cancellation' }
if (-not $WheelSdk) { $WheelSdk = Join-Path $opusRoot '.cache\occt-sdk' }
if (-not $OcctSource) { $OcctSource = Join-Path $opusRoot '.cache\occt-source\OCCT-8_0_1\src\ModelingAlgorithms\TKTopAlgo\BRepCheck' }
$OpusPython = (Resolve-Path -LiteralPath $OpusPython).Path
$OpusPybindDirectory = (Resolve-Path -LiteralPath $OpusPybindDirectory).Path
$WheelSdk = (Resolve-Path -LiteralPath $WheelSdk).Path
$OcctSource = (Resolve-Path -LiteralPath $OcctSource).Path
$opusVsWhere = Join-Path ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) 'Microsoft Visual Studio\Installer\vswhere.exe'
$opusVisualStudio = & $opusVsWhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $opusVisualStudio) { throw 'MSVC x64 is nodig om de annuleringshelper te bouwen.' }
& (Join-Path $opusVisualStudio 'Common7\Tools\Launch-VsDevShell.ps1') -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
$opusCmake = Join-Path $opusVisualStudio 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe'
$opusNinja = Join-Path $opusVisualStudio 'Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja\ninja.exe'
& $opusCmake -S $PSScriptRoot -B $BuildRoot -G Ninja '-DCMAKE_BUILD_TYPE=Release' '-DCMAKE_TRY_COMPILE_CONFIGURATION=Release' `
    "-DCMAKE_MAKE_PROGRAM=$opusNinja" "-DPython_EXECUTABLE=$OpusPython" "-Dpybind11_DIR=$OpusPybindDirectory" `
    "-DOPUS_OCCT_WHEEL_SDK=$WheelSdk" "-DOPUS_OCCT_SOURCE=$OcctSource"
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& $opusCmake --build $BuildRoot
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& $opusCmake --install $BuildRoot --prefix (Split-Path -Parent $OpusPython)
exit $LASTEXITCODE
