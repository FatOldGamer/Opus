param(
    [string] $OpusPython,
    [string] $OpusPybindDirectory
)

$ErrorActionPreference = 'Stop'
$opusRoot = Split-Path -Parent $PSScriptRoot
if (-not $OpusPython) {
    $OpusPython = Join-Path $opusRoot '.venv\Scripts\python.exe'
}
if (-not $OpusPybindDirectory) {
    $OpusPybindDirectory = Join-Path $opusRoot '.cache\pybind11-2.13.6\pybind11\share\cmake\pybind11'
}
$OpusPython = (Resolve-Path -LiteralPath $OpusPython).Path
$OpusPybindDirectory = (Resolve-Path -LiteralPath $OpusPybindDirectory).Path
$opusVsWhere = Join-Path ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) 'Microsoft Visual Studio\Installer\vswhere.exe'
$opusVisualStudio = & $opusVsWhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $opusVisualStudio) {
    throw 'Visual Studio Build Tools met MSVC x64 zijn nodig om de OCCT-helper te bouwen.'
}
& (Join-Path $opusVisualStudio 'Common7\Tools\Launch-VsDevShell.ps1') -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
$opusCmake = Join-Path $opusVisualStudio 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe'
$opusNinja = Join-Path $opusVisualStudio 'Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja\ninja.exe'
$opusBuild = Join-Path $opusRoot '.cache\opus-native-iterator'
$opusDestination = Split-Path -Parent $OpusPython
& $opusCmake -S (Join-Path $PSScriptRoot 'native_iterator') -B $opusBuild -G Ninja '-DCMAKE_BUILD_TYPE=Release' '-DCMAKE_TRY_COMPILE_CONFIGURATION=Release' "-DCMAKE_MAKE_PROGRAM=$opusNinja" "-DPython_EXECUTABLE=$OpusPython" "-Dpybind11_DIR=$OpusPybindDirectory"
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& $opusCmake --build $opusBuild
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& $opusCmake --install $opusBuild --prefix $opusDestination
exit $LASTEXITCODE
