# Configure the official headers and generate import libraries for the installed wheel.
param([Parameter(Mandatory)][string]$Destination)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$base = [IO.Path]::GetFullPath($Destination)
New-Item -ItemType Directory -Force -Path $base | Out-Null
$archive = Join-Path $base 'OCCT-V8_0_1.zip'
if (!(Test-Path -LiteralPath $archive)) {
    Invoke-WebRequest 'https://codeload.github.com/Open-Cascade-SAS/OCCT/zip/refs/tags/V8_0_1' -OutFile $archive
}
if ((Get-FileHash $archive).Hash -ne '7C033D917EE8F040C0512D289DCC5F02C148889D5BAC17C3E25639ACCB44F0DA') {
    throw 'OCCT source archive digest mismatch'
}
& 7z x -y "-o$base" $archive | Out-Null
$install = & "${env:ProgramFiles(x86)}/Microsoft Visual Studio/Installer/vswhere.exe" -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
& "$install/Common7/Tools/Launch-VsDevShell.ps1" -Arch amd64 -HostArch amd64 -SkipAutomaticLocation | Out-Null
$env:OPUS_OCCT_SDK = Join-Path $base 'sdk'
$modules = @('FoundationClasses=ON','ModelingData=ON','ModelingAlgorithms=ON','Visualization=OFF','ApplicationFramework=OFF','DataExchange=OFF','Draw=OFF') | ForEach-Object { "-DBUILD_MODULE_$_" }
cmake -S "$base/OCCT-8_0_1" -B $env:OPUS_OCCT_SDK -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release -DINSTALL_DIR_INCLUDE=include @modules -DUSE_FREETYPE=OFF -DUSE_TBB=OFF -DUSE_OPENGL=OFF -DUSE_VTK=OFF
$dlls = python -c "import sysconfig; from pathlib import Path; print(Path(sysconfig.get_paths()['purelib'])/'cadquery_ocp_novtk.libs')"
python -B "$PSScriptRoot/phase0/native_threads/wheel_imports.py" $dlls "$env:OPUS_OCCT_SDK/lib" --lib-exe (Get-Command lib.exe).Source
$env:PATH = "$dlls;$env:PATH"
